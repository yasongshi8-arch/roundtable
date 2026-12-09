#!/usr/bin/env python3
"""
Global Multi-Model Council Engine (council.py)

Frozen 3-layer architecture:
  Layer 1 (this script + dsh_acp_client.py): orchestration, context packing, ACP/headless/Claude execution, Round 2 arbitration.
  Layer 2 (presets/*.yaml): pluggable domain presets + `_models.yaml` seat mapping.
  Layer 3 (.council.yaml in project root): lightweight project context & per-seat overrides.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Optional

SCRIPTS_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPTS_DIR.parent
PRESETS_DIR = SKILL_ROOT / "presets"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from dsh_acp_client import (  # noqa: E402
    DSH_BIN,
    AcpError,
    AcpModelNotAvailableError,
    DshAcpClient,
    discover_non_secret_dsh_routes,
)

CLAUDE_BIN = shutil.which("claude") or "/opt/homebrew/bin/claude"
SEAT_ORDER = ["claude", "deepseek", "minimax", "xiaomi", "kimi", "qwen"]
VERDICT_RE = re.compile(r"\[?\s*VERDICT\s*[:：]\s*(PASS|WARN|BLOCK)\s*\]?", re.I)


def load_structured_file(path: Path) -> dict[str, Any]:
    """Load YAML or JSON without external Python dependencies (falls back to macOS Ruby Psych)."""
    raw = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(raw) if raw.strip() else {}
        return data if isinstance(data, dict) else {}

    try:
        import yaml  # type: ignore

        data = yaml.safe_load(raw) or {}
        return data if isinstance(data, dict) else {}
    except ImportError:
        pass

    ruby_bin = shutil.which("ruby") or "/usr/bin/ruby"
    ruby_script = (
        "require 'yaml'; require 'json'; "
        "obj = YAML.safe_load(STDIN.read, permitted_classes: [], aliases: true); "
        "puts JSON.generate(obj.nil? ? {} : obj)"
    )
    proc = subprocess.run(
        [ruby_bin, "-e", ruby_script],
        input=raw,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to parse YAML {path}: {proc.stderr.strip()}")
    data = json.loads(proc.stdout or "{}")
    return data if isinstance(data, dict) else {}


def find_project_config(start_dir: Path, explicit_path: Optional[str]) -> Optional[Path]:
    """Walk up from `start_dir` to git root (or fs root) looking for `.council.yaml`/`.json`."""
    if explicit_path:
        p = Path(explicit_path).expanduser().resolve()
        if not p.exists():
            raise FileNotFoundError(f"Config file not found: {p}")
        return p

    cur = start_dir.resolve()
    while True:
        for name in (".council.yaml", ".council.yml", ".council.json"):
            candidate = cur / name
            if candidate.is_file():
                return candidate
        if (cur / ".git").exists() or cur.parent == cur:
            break
        cur = cur.parent
    return None


def resolve_council_config(
    cwd: Path,
    preset_override: Optional[str],
    tier_override: Optional[str],
    round2_override: Optional[str],
    seats_filter: Optional[str],
    config_path: Optional[str],
) -> dict[str, Any]:
    """Merge `_models.yaml` + `presets/<preset>.yaml` <- `.council.yaml` <- CLI flags."""
    models_cfg = load_structured_file(PRESETS_DIR / "_models.yaml").get("seats", {})
    proj_cfg_path = find_project_config(cwd, config_path)
    proj_cfg = load_structured_file(proj_cfg_path) if proj_cfg_path else {}

    preset_name = preset_override or proj_cfg.get("preset") or "code"
    preset_file = PRESETS_DIR / f"{preset_name}.yaml"
    if not preset_file.exists():
        preset_file = PRESETS_DIR / f"{preset_name}.json"
    if not preset_file.exists():
        avail = sorted(p.stem for p in PRESETS_DIR.glob("*.yaml") if not p.name.startswith("_"))
        raise FileNotFoundError(f"Unknown preset `{preset_name}`. Available: {', '.join(avail)}")

    preset_cfg = load_structured_file(preset_file)
    tier = tier_override or proj_cfg.get("tier") or preset_cfg.get("default_tier") or "fast"
    if tier not in ("fast", "full"):
        raise ValueError(f"Invalid tier `{tier}`, expected `fast` or `full`")

    round2 = round2_override or proj_cfg.get("round2") or preset_cfg.get("round2") or "auto"
    if round2 not in ("auto", "off", "force"):
        raise ValueError(f"Invalid round2 `{round2}`, expected `auto`, `off`, or `force`")

    max_chars = int(proj_cfg.get("max_chars") or preset_cfg.get("max_chars") or 200)
    output_contract = str(preset_cfg.get("output_contract") or "").format(max_chars=max_chars).strip()

    project_context_items = proj_cfg.get("context") or []
    if isinstance(project_context_items, str):
        project_context_items = [project_context_items]

    only_seats = (
        {s.strip() for s in seats_filter.split(",") if s.strip()} if seats_filter else None
    )

    preset_seats = preset_cfg.get("seats") or {}
    proj_seats = proj_cfg.get("seats") or {}

    roster: list[dict[str, Any]] = []
    ordered_keys = list(SEAT_ORDER) + [k for k in models_cfg if k not in SEAT_ORDER]
    for key in ordered_keys:
        if key not in models_cfg:
            continue
        m_cfg = dict(models_cfg[key] or {})
        p_cfg = dict(preset_seats.get(key) or {})
        u_cfg = dict(proj_seats.get(key) or {})

        if only_seats is not None:
            if key not in only_seats:
                continue
        else:
            default_in_tier = m_cfg.get("in_fast", False) if tier == "fast" else m_cfg.get("in_full", True)
            enabled = u_cfg.get("enabled", p_cfg.get("enabled", default_in_tier))
            if not enabled:
                continue

        model = u_cfg.get("model") or p_cfg.get("model") or (
            m_cfg.get("fast_model") if tier == "fast" else m_cfg.get("full_model")
        )
        provider = u_cfg.get("provider") or p_cfg.get("provider") or m_cfg.get("provider")
        fallbacks = list(m_cfg.get("fallback_providers") or [])
        title = u_cfg.get("title") or p_cfg.get("title") or key
        role_prompt = (u_cfg.get("role_prompt") or p_cfg.get("role_prompt") or "").strip()
        focus = (u_cfg.get("focus") or p_cfg.get("focus") or "").strip()

        roster.append(
            {
                "key": key,
                "seat": f"{key}_{title}",
                "title": title,
                "backend": m_cfg.get("backend", "dsh"),
                "provider": provider,
                "fallback_providers": fallbacks,
                "model": model,
                "role_prompt": role_prompt,
                "focus": focus,
            }
        )

    if not roster:
        raise ValueError("Resolved roster has 0 enabled seats.")

    return {
        "preset": preset_name,
        "preset_description": preset_cfg.get("description", ""),
        "project_config_path": str(proj_cfg_path) if proj_cfg_path else None,
        "tier": tier,
        "round2": round2,
        "max_chars": max_chars,
        "output_contract": output_contract,
        "project_context": [str(x).strip() for x in project_context_items if str(x).strip()],
        "roster": roster,
    }


def _run_git(cwd: Path, git_args: list[str]) -> str:
    proc = subprocess.run(
        ["git", *git_args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(git_args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def pack_context(
    cwd: Path,
    files: list[str],
    diff_ref: Optional[str],
    staged: bool,
    log_path: Optional[str],
    use_stdin: bool,
    max_input_chars: int,
) -> str:
    """Collect review target content from files, git diff, logs, or stdin with bounded length."""
    sections: list[str] = []

    if staged:
        staged_diff = _run_git(cwd, ["diff", "--staged"])
        if staged_diff.strip():
            sections.append(f"## git diff --staged\n```diff\n{staged_diff.strip()}\n```")
        else:
            sections.append("## git diff --staged\n(无已暂存改动)")

    if diff_ref is not None:
        args = ["diff"] if diff_ref == "__WORKTREE__" else ["diff", diff_ref]
        diff_txt = _run_git(cwd, args)
        if diff_txt.strip():
            sections.append(f"## git {' '.join(args)}\n```diff\n{diff_txt.strip()}\n```")
        else:
            # Check untracked files so user sees a helpful note instead of silent empty diff
            untracked = _run_git(cwd, ["status", "--short"]).strip()
            sections.append(f"## git {' '.join(args)}\n(工作区无 tracked diff)\n状态:\n{untracked or '(clean)'}")

    for fp_raw in files:
        fp = Path(fp_raw).expanduser()
        if not fp.is_absolute():
            fp = (cwd / fp).resolve()
        if not fp.exists():
            raise FileNotFoundError(f"Input file not found: {fp}")
        content = fp.read_text(encoding="utf-8", errors="replace")
        sections.append(f"## File: {fp.name}\n```\n{content.strip()}\n```")

    if log_path:
        lp = Path(log_path).expanduser()
        if not lp.is_absolute():
            lp = (cwd / lp).resolve()
        if not lp.exists():
            raise FileNotFoundError(f"Log file not found: {lp}")
        lines = lp.read_text(encoding="utf-8", errors="replace").splitlines()
        tail = "\n".join(lines[-150:])
        sections.append(f"## Log Tail ({lp.name}, last {min(150, len(lines))} lines)\n```\n{tail}\n```")

    if use_stdin:
        stdin_txt = sys.stdin.read().strip()
        if stdin_txt:
            sections.append(f"## Stdin Content\n```\n{stdin_txt}\n```")

    if not sections:
        raise ValueError("No review input provided. Pass file paths, `--diff`, `--staged`, `--log`, or `--stdin`.")

    combined = "\n\n".join(sections)
    if len(combined) > max_input_chars:
        half = max_input_chars - 300
        combined = (
            combined[:half]
            + f"\n\n... [TRUNCATED: 原文共 {len(combined)} 字符，已按 --max-input-chars={max_input_chars} 截断，请仅基于可见上下文给出审慎结论] ...\n"
        )
    return combined


def build_round1_prompt(cfg: dict[str, Any], seat: dict[str, Any], review_text: str) -> str:
    parts = [seat["role_prompt"]]
    if cfg["project_context"]:
        ctx_lines = "\n".join(f"- {c}" for c in cfg["project_context"])
        parts.append(f"【本项目背景与硬约束】\n{ctx_lines}")
    if seat["focus"]:
        parts.append(f"【本席位本次专项关注】\n{seat['focus']}")
    if cfg["output_contract"]:
        parts.append(f"【输出协议】\n{cfg['output_contract']}")
    parts.append(
        "请只读评审以下待审内容并直接按输出协议回复（禁止调用任何文件/终端工具，禁止修改文件）：\n"
        "---\n"
        f"{review_text}\n"
        "---"
    )
    return "\n\n".join(p for p in parts if p)


def parse_verdict(text: str) -> str:
    m = VERDICT_RE.search(text or "")
    return m.group(1).upper() if m else "UNKNOWN"


def has_disagreement(results: list[dict[str, Any]]) -> bool:
    ok_verdicts = [r["verdict"] for r in results if r["ok"] and r["verdict"] in ("PASS", "WARN", "BLOCK")]
    if len(ok_verdicts) < 2:
        return False
    uniq = set(ok_verdicts)
    if "BLOCK" in uniq and ("PASS" in uniq or "WARN" in uniq):
        return True
    return False


def run_claude_cli(seat: dict[str, Any], prompt: str, timeout_s: int = 120) -> dict[str, Any]:
    t0 = time.monotonic()
    clean_env = {
        k: v for k, v in os.environ.items()
        if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
    }
    cmd = [
        CLAUDE_BIN, "-p",
        "--model", seat["model"],
        "--tools", "",
        "--",
        prompt,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, env=clean_env, timeout=timeout_s)
        if res.returncode != 0:
            res = subprocess.run(
                [CLAUDE_BIN, "-p", "--model", seat["model"], "--", prompt],
                capture_output=True,
                text=True,
                env=clean_env,
                timeout=timeout_s,
            )
        out = res.stdout.strip() or (res.stderr or "").strip()
        ok = res.returncode == 0 and bool(res.stdout.strip())
    except Exception as exc:
        out = f"[调用失败] {exc}"
        ok = False
    return {
        "key": seat["key"],
        "seat": seat["seat"],
        "model": f"claude-cli/{seat['model']}",
        "transport": "claude_cli",
        "ok": ok,
        "output": out,
        "verdict": parse_verdict(out) if ok else "ERROR",
        "elapsed_s": round(time.monotonic() - t0, 1),
    }


def run_dsh_headless_seat(
    seat: dict[str, Any],
    prompt: str,
    llm_patch_block: str,
    timeout_s: int = 150,
    transport_label: str = "headless",
) -> dict[str, Any]:
    t0 = time.monotonic()
    providers_to_try = [seat["provider"]] + [p for p in seat["fallback_providers"] if p != seat["provider"]]
    last_err = ""
    chosen_prov = providers_to_try[0] if providers_to_try else "deepseek-official"
    model_id = seat["model"]

    for prov in providers_to_try:
        patch_yaml = (
            "- id: credentials\n"
            "  disabled: false\n"
            "- id: authorization\n"
            "  disabled: false\n"
            "- id: deepseek-account\n"
            "  disabled: false\n"
            f"{llm_patch_block}\n"
            "- id: agent-default-model\n"
            "  config:\n"
            f"    provider: {prov}\n"
            f"    model: {model_id}\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".patch.yml", delete=False, encoding="utf-8") as tf:
            tf.write(patch_yaml)
            patch_path = tf.name

        try:
            cmd = [
                DSH_BIN,
                "--profile", "headless",
                "--patch", patch_path,
                "--permission-mode", "read-only",
                prompt,
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
            if res.returncode == 0 and res.stdout.strip():
                out = res.stdout.strip()
                return {
                    "key": seat["key"],
                    "seat": seat["seat"],
                    "model": f"{prov}/{model_id}",
                    "transport": transport_label,
                    "ok": True,
                    "output": out,
                    "verdict": parse_verdict(out),
                    "elapsed_s": round(time.monotonic() - t0, 1),
                }
            last_err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()[-500:]
        except Exception as exc:
            last_err = str(exc)
        finally:
            try:
                os.unlink(patch_path)
            except OSError:
                pass

    return {
        "key": seat["key"],
        "seat": seat["seat"],
        "model": f"{chosen_prov}/{model_id}",
        "transport": transport_label,
        "ok": False,
        "output": f"[调用失败] {last_err}",
        "verdict": "ERROR",
        "elapsed_s": round(time.monotonic() - t0, 1),
    }


def _run_dsh_acp_seat(
    acp_client: DshAcpClient,
    cwd: Path,
    seat: dict[str, Any],
    prompt: str,
    llm_patch_block: str,
    allow_fallback: bool,
    timeout_s: int,
    acp_sessions: dict[str, str],
) -> dict[str, Any]:
    t0 = time.monotonic()
    providers = [seat["provider"]] + [p for p in seat["fallback_providers"] if p != seat["provider"]]
    try:
        sid, used_prov, used_model = acp_client.open_session(str(cwd), providers, seat["model"], timeout_s=30.0)
        acp_sessions[seat["key"]] = sid
        out = acp_client.prompt_session(sid, prompt, timeout_s=timeout_s)
        if not out:
            raise AcpError("empty response from ACP session")
        return {
            "key": seat["key"],
            "seat": seat["seat"],
            "model": f"{used_prov}/{used_model}",
            "transport": "acp",
            "ok": True,
            "output": out,
            "verdict": parse_verdict(out),
            "elapsed_s": round(time.monotonic() - t0, 1),
        }
    except (AcpModelNotAvailableError, AcpError) as exc:
        if allow_fallback:
            return run_dsh_headless_seat(
                seat,
                prompt,
                llm_patch_block,
                timeout_s=timeout_s,
                transport_label="headless(fallback)",
            )
        return {
            "key": seat["key"],
            "seat": seat["seat"],
            "model": f"{seat['provider']}/{seat['model']}",
            "transport": "acp",
            "ok": False,
            "output": f"[ACP失败] {exc}",
            "verdict": "ERROR",
            "elapsed_s": round(time.monotonic() - t0, 1),
        }


def build_round2_prompt(seat: dict[str, Any], r1_summary: str, own_r1: str) -> str:
    return (
        f"【第 2 轮交叉反驳（仅因席位结论存在分歧触发）】\n"
        f"你的身份：{seat['seat']}。\n"
        f"第 1 轮全体结论摘要：\n{r1_summary}\n\n"
        f"你在第 1 轮的结论：\n{own_r1}\n\n"
        "请用 ≤ 120 字直击分歧点（禁客套）：\n"
        "1. 维持或修正你的 [VERDICT: PASS|WARN|BLOCK]（第一行先写结论标签）；\n"
        "2. 指出为何反驳对立席位，或补全最关键的 1 条最小动作。"
    )


def format_report(
    cfg: dict[str, Any],
    transport_mode: str,
    total_elapsed: float,
    r1_results: list[dict[str, Any]],
    r2_results: Optional[list[dict[str, Any]]],
    r2_triggered: bool,
) -> str:
    counts = {"BLOCK": 0, "WARN": 0, "PASS": 0, "OTHER": 0}
    for r in r1_results:
        v = r["verdict"]
        counts[v if v in ("BLOCK", "WARN", "PASS") else "OTHER"] += 1

    lines = [
        f"# Model Council 审计报告 (`preset={cfg['preset']}`, `tier={cfg['tier']}`, `elapsed={total_elapsed:.1f}s`)\n",
        f"- **项目覆写**: `{cfg['project_config_path'] or '无（使用全局默认预设）'}`",
        f"- **传输模式**: `{transport_mode}` | **Round 2 仲裁**: `{'已触发（存在分歧）' if r2_triggered else '未触发'}`",
        f"- **Round 1 裁决统计**: `BLOCK: {counts['BLOCK']} | WARN: {counts['WARN']} | PASS: {counts['PASS']}`\n",
        "| 席位 | 模型 | 通道 | 裁决 | 耗时 |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for r in r1_results:
        icon = "✅" if r["ok"] else "⚠️"
        lines.append(f"| {icon} {r['seat']} | `{r['model']}` | `{r['transport']}` | **{r['verdict']}** | {r['elapsed_s']}s |")

    lines.append("\n---\n\n## Round 1 各席结构化评审\n")
    for r in r1_results:
        icon = "✅" if r["ok"] else "⚠️"
        lines.append(f"### {icon} {r['seat']} (`{r['model']}` · `{r['transport']}` · **{r['verdict']}**)\n")
        lines.append(r["output"] + "\n")

    if r2_results:
        lines.append("---\n\n## Round 2 分歧交叉反驳\n")
        for r in r2_results:
            icon = "✅" if r["ok"] else "⚠️"
            lines.append(f"### {icon} {r['seat']} (`{r['model']}` · **{r['verdict']}**)\n")
            lines.append(r["output"] + "\n")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Global Multi-Model Council CLI")
    parser.add_argument("files", nargs="*", help="Input file paths to review")
    parser.add_argument("--cwd", default=".", help="Working directory for config discovery and git diff")
    parser.add_argument("--config", default=None, help="Explicit .council.yaml/.json path")
    parser.add_argument("--preset", default=None, help="Preset name (miniprogram|code|product|content)")
    parser.add_argument("--tier", choices=["fast", "full"], default=None, help="Seat tier")
    parser.add_argument("--seats", default=None, help="Comma-separated seat keys override")
    parser.add_argument("--round2", choices=["auto", "off", "force"], default=None, help="Round 2 disagreement trigger")
    parser.add_argument("--transport", choices=["auto", "acp", "headless"], default="auto", help="DSH transport")
    parser.add_argument("--diff", nargs="?", const="__WORKTREE__", default=None, help="Include git diff [base]")
    parser.add_argument("--staged", action="store_true", help="Include git diff --staged")
    parser.add_argument("--log", default=None, help="Include tail 150 lines of error log")
    parser.add_argument("--stdin", action="store_true", help="Read additional review input from stdin")
    parser.add_argument("--max-input-chars", type=int, default=24000, help="Max packed context chars")
    parser.add_argument("--timeout", type=int, default=150, help="Per-seat timeout seconds")
    parser.add_argument("--out", default=None, help="Write Markdown report to file")
    parser.add_argument("--dry-run", action="store_true", help="Resolve config & pack context without calling APIs")
    args = parser.parse_args()

    cwd = Path(args.cwd).expanduser().resolve()
    cfg = resolve_council_config(
        cwd=cwd,
        preset_override=args.preset,
        tier_override=args.tier,
        round2_override=args.round2,
        seats_filter=args.seats,
        config_path=args.config,
    )
    review_text = pack_context(
        cwd=cwd,
        files=args.files,
        diff_ref=args.diff,
        staged=args.staged,
        log_path=args.log,
        use_stdin=args.stdin,
        max_input_chars=args.max_input_chars,
    )

    if args.dry_run:
        summary = {
            "preset": cfg["preset"],
            "tier": cfg["tier"],
            "round2": cfg["round2"],
            "transport": args.transport,
            "project_config_path": cfg["project_config_path"],
            "project_context": cfg["project_context"],
            "packed_context_chars": len(review_text),
            "seats": [
                {
                    "key": s["key"],
                    "seat": s["seat"],
                    "backend": s["backend"],
                    "provider": s["provider"],
                    "model": s["model"],
                    "focus": s["focus"],
                }
                for s in cfg["roster"]
            ],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    t_start = time.monotonic()
    llm_patch_block, _ = discover_non_secret_dsh_routes()
    roster = cfg["roster"]
    prompts_r1 = {s["key"]: build_round1_prompt(cfg, s, review_text) for s in roster}

    acp_client: Optional[DshAcpClient] = None
    acp_sessions: dict[str, str] = {}
    dsh_seats = [s for s in roster if s["backend"] != "claude_cli"]
    use_acp = bool(dsh_seats) and args.transport in ("auto", "acp")

    if use_acp:
        try:
            acp_client = DshAcpClient(llm_patch_block=llm_patch_block)
            acp_client.start(timeout_s=35.0)
        except Exception as exc:
            if args.transport == "acp":
                raise RuntimeError(f"Failed to start dsh --profile acp: {exc}") from exc
            sys.stderr.write(f"[model-council] ACP startup failed, falling back to headless: {exc}\n")
            acp_client = None

    r1_results: list[dict[str, Any]] = []
    try:
        with ThreadPoolExecutor(max_workers=len(roster)) as pool:
            futs = {}
            for s in roster:
                p = prompts_r1[s["key"]]
                if s["backend"] == "claude_cli":
                    futs[pool.submit(run_claude_cli, s, p, args.timeout)] = s["key"]
                elif acp_client is not None:
                    futs[
                        pool.submit(
                            _run_dsh_acp_seat,
                            acp_client,
                            cwd,
                            s,
                            p,
                            llm_patch_block,
                            args.transport == "auto",
                            args.timeout,
                            acp_sessions,
                        )
                    ] = s["key"]
                else:
                    futs[pool.submit(run_dsh_headless_seat, s, p, llm_patch_block, args.timeout)] = s["key"]
            for fut in as_completed(futs):
                r1_results.append(fut.result())

        order_map = {s["key"]: idx for idx, s in enumerate(roster)}
        r1_results.sort(key=lambda r: order_map.get(r["key"], 99))

        r2_results: Optional[list[dict[str, Any]]] = None
        r2_triggered = False
        if cfg["round2"] == "force" or (cfg["round2"] == "auto" and has_disagreement(r1_results)):
            r2_triggered = True
            r1_summary = "\n".join(
                f"- {r['seat']} [{r['verdict']}]: {r['output'][:160].replace(chr(10), ' ')}"
                for r in r1_results if r["ok"]
            )
            r1_by_key = {r["key"]: r for r in r1_results}
            active_r2 = [s for s in roster if r1_by_key.get(s["key"], {}).get("ok")]

            r2_results = []
            with ThreadPoolExecutor(max_workers=max(1, len(active_r2))) as pool:
                futs2 = {}
                for s in active_r2:
                    p2 = build_round2_prompt(s, r1_summary, r1_by_key[s["key"]]["output"])
                    if s["backend"] == "claude_cli":
                        futs2[pool.submit(run_claude_cli, s, p2, args.timeout)] = s["key"]
                    elif acp_client is not None and s["key"] in acp_sessions:
                        sid = acp_sessions[s["key"]]

                        def _acp_r2(seat_obj: dict[str, Any], sess_id: str, prompt2: str) -> dict[str, Any]:
                            t0 = time.monotonic()
                            try:
                                out2 = acp_client.prompt_session(sess_id, prompt2, timeout_s=args.timeout)
                                return {
                                    "key": seat_obj["key"],
                                    "seat": seat_obj["seat"],
                                    "model": r1_by_key[seat_obj["key"]]["model"],
                                    "transport": "acp(reuse)",
                                    "ok": bool(out2),
                                    "output": out2 or "[ACP空响应]",
                                    "verdict": parse_verdict(out2) if out2 else "ERROR",
                                    "elapsed_s": round(time.monotonic() - t0, 1),
                                }
                            except Exception:
                                return run_dsh_headless_seat(
                                    seat_obj, prompt2, llm_patch_block, timeout_s=args.timeout, transport_label="headless(r2-fallback)"
                                )

                        futs2[pool.submit(_acp_r2, s, sid, p2)] = s["key"]
                    else:
                        futs2[pool.submit(run_dsh_headless_seat, s, p2, llm_patch_block, args.timeout)] = s["key"]
                for fut in as_completed(futs2):
                    r2_results.append(fut.result())
            r2_results.sort(key=lambda r: order_map.get(r["key"], 99))
    finally:
        if acp_client is not None:
            acp_client.close()

    report = format_report(
        cfg=cfg,
        transport_mode=args.transport,
        total_elapsed=time.monotonic() - t_start,
        r1_results=r1_results,
        r2_results=r2_results,
        r2_triggered=r2_triggered,
    )
    if args.out:
        out_p = Path(args.out).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(report, encoding="utf-8")
        print(f"Saved council report -> {out_p}")
    else:
        print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
