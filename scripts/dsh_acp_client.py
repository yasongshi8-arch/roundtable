#!/usr/bin/env python3
"""
Single-process JSON-RPC stdio client for DeepSeek Harness (`dsh --profile acp`).

Reuses non-secret `llm-pi-ai` / `llm-deepseek` routes from ~/.dsh/profiles/ without
ever touching `~/.dsh/.credentials.yaml` or printing any secret keys.
"""

import json
import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Optional

DSH_BIN = "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
DSH_HOME = Path(os.environ.get("DSH_HOME", Path.home() / ".dsh"))


class AcpError(RuntimeError):
    """Base error for ACP transport failures."""


class AcpModelNotAvailableError(AcpError):
    """Raised when none of the candidate (provider, model) pairs are advertised by ACP."""


def discover_non_secret_dsh_routes(dsh_home: Optional[Path] = None) -> tuple[str, dict[str, str]]:
    """
    Extract ONLY non-secret `llm-pi-ai` and `llm-deepseek` blocks from desktop/web cordis.patch.yml.
    Never reads `.credentials.yaml`. Splits strictly on `- (id|insert):` to exclude workspace inserts.
    """
    root = (dsh_home or DSH_HOME) / "profiles"
    if not root.exists():
        return "", {}

    llm_blocks: list[str] = []
    discovered_models: dict[str, str] = {}

    for rel in ("desktop/cordis.patch.yml", "web/cordis.patch.yml"):
        patch_file = root / rel
        if not patch_file.exists():
            continue
        raw = patch_file.read_text(encoding="utf-8", errors="ignore")
        blocks = re.split(r"(?m)^(?=- (?:id|insert):\s*)", raw)
        for blk in blocks:
            if blk.startswith("- id: llm-pi-ai") or blk.startswith("- id: llm-deepseek"):
                safe_lines = [
                    ln for ln in blk.splitlines()
                    if not re.search(r"(apiKey|secret|token)\s*:\s*['\"]?sk-", ln, re.I)
                ]
                clean = "\n".join(safe_lines).strip()
                if clean:
                    llm_blocks.append(clean)
        if llm_blocks:
            break

    return "\n\n".join(llm_blocks), discovered_models


def build_acp_patch_yaml(llm_patch_block: str) -> str:
    """Build minimal non-secret patch YAML for `dsh --profile acp`."""
    parts = [
        "- id: credentials\n  disabled: false",
        "- id: authorization\n  disabled: false",
        "- id: deepseek-account\n  disabled: false",
    ]
    if llm_patch_block.strip():
        parts.append(llm_patch_block.strip())
    parts.append("- id: sandbox-policy\n  config:\n    mode: read-only")
    return "\n".join(parts) + "\n"


def encode_model_value(provider: str, model: str) -> str:
    """Match `@deepseek-ai/dsh-acp` `JSON.stringify([provider, model])` (no spaces)."""
    return json.dumps([provider, model], separators=(",", ":"), ensure_ascii=False)


def _extract_model_choices(config_options: list[dict[str, Any]]) -> dict[tuple[str, str], str]:
    """Map (provider, model) pairs to exact opaque `value` strings advertised by ACP."""
    choices: dict[tuple[str, str], str] = {}
    for opt in config_options or []:
        if opt.get("id") != "model":
            continue
        for group in opt.get("options") or []:
            group_name = group.get("group")
            for entry in group.get("options") or []:
                val = entry.get("value")
                if not isinstance(val, str):
                    continue
                try:
                    parsed = json.loads(val)
                    if isinstance(parsed, list) and len(parsed) == 2:
                        choices[(str(parsed[0]), str(parsed[1]))] = val
                        continue
                except json.JSONDecodeError:
                    pass
                if group_name:
                    choices[(str(group_name), val)] = val
    return choices


class _PendingRpc:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.error: Optional[dict[str, Any]] = None


class DshAcpClient:
    """Thread-safe single-process multi-session ACP client over JSON-RPC stdio."""

    def __init__(
        self,
        dsh_bin: str = DSH_BIN,
        llm_patch_block: str = "",
        extra_env: Optional[dict[str, str]] = None,
        cmd_override: Optional[list[str]] = None,
    ) -> None:
        self.dsh_bin = dsh_bin
        self.llm_patch_block = llm_patch_block
        self.extra_env = extra_env or {}
        self.cmd_override = cmd_override

        self._proc: Optional[subprocess.Popen[str]] = None
        self._patch_path: Optional[str] = None
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, _PendingRpc] = {}
        self._session_buffers: dict[str, list[str]] = {}
        self._open_sessions: set[str] = set()
        self._reader_thread: Optional[threading.Thread] = None
        self._stderr_lines: list[str] = []
        self._stderr_thread: Optional[threading.Thread] = None
        self._closed = False

    def __enter__(self) -> "DshAcpClient":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def start(self, timeout_s: float = 30.0) -> dict[str, Any]:
        """Spawn `dsh --profile acp` and perform ACP `initialize` handshake."""
        if self._proc is not None:
            raise AcpError("ACP client already started")

        env = os.environ.copy()
        env["DSH_PERMISSION_MODE"] = "read-only"
        env.update(self.extra_env)

        if self.cmd_override is not None:
            cmd = list(self.cmd_override)
        else:
            patch_yaml = build_acp_patch_yaml(self.llm_patch_block)
            with tempfile.NamedTemporaryFile("w", suffix=".acp.patch.yml", delete=False, encoding="utf-8") as tf:
                tf.write(patch_yaml)
                self._patch_path = tf.name
            cmd = [self.dsh_bin, "--profile", "acp", "--patch", self._patch_path]

        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        self._reader_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader_thread.start()
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stderr_thread.start()

        try:
            init_res = self._request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "model-council", "version": "1.0.0"},
                },
                timeout_s=timeout_s,
            )
            return init_res
        except Exception:
            self.close()
            raise

    def open_session(
        self,
        cwd: str,
        providers: list[str],
        model: str,
        timeout_s: float = 30.0,
    ) -> tuple[str, str, str]:
        """
        Create an ACP session and switch it to the first matching `(provider, model)`.
        Raises `AcpModelNotAvailableError` if none of the candidates appear in `configOptions`.
        """
        abs_cwd = str(Path(cwd).resolve())
        res = self._request("session/new", {"cwd": abs_cwd, "mcpServers": []}, timeout_s=timeout_s)
        session_id = res.get("sessionId")
        if not session_id:
            raise AcpError(f"session/new returned no sessionId: {res}")

        with self._state_lock:
            self._open_sessions.add(session_id)
            self._session_buffers[session_id] = []

        choices = _extract_model_choices(res.get("configOptions") or [])
        chosen: Optional[tuple[str, str, str]] = None
        for prov in providers:
            key = (prov, model)
            if key in choices:
                chosen = (prov, model, choices[key])
                break
            encoded = encode_model_value(prov, model)
            if not choices:
                # Defensive: if configOptions omitted list, do not assume valid
                continue
            for (cp, cm), cval in choices.items():
                if cp == prov and cm == model or cval == encoded:
                    chosen = (cp, cm, cval)
                    break
            if chosen:
                break

        if chosen is None:
            self.close_session(session_id)
            raise AcpModelNotAvailableError(
                f"ACP catalog lacks ({providers}, {model}); available count={len(choices)}"
            )

        matched_prov, matched_model, raw_val = chosen
        try:
            self._request(
                "session/set_config_option",
                {"sessionId": session_id, "configId": "model", "value": raw_val},
                timeout_s=timeout_s,
            )
        except Exception:
            self.close_session(session_id)
            raise
        return session_id, matched_prov, matched_model

    def prompt_session(self, session_id: str, text: str, timeout_s: float = 120.0) -> str:
        """Send one prompt turn to an existing ACP session and return accumulated assistant text."""
        with self._state_lock:
            self._session_buffers[session_id] = []

        res = self._request(
            "session/prompt",
            {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": text}],
            },
            timeout_s=timeout_s,
        )
        with self._state_lock:
            output = "".join(self._session_buffers.get(session_id, [])).strip()

        if not output and isinstance(res, dict):
            # Fallback if server echoed text directly in result
            output = str(res.get("text") or "").strip()
        return output

    def close_session(self, session_id: str, timeout_s: float = 5.0) -> None:
        with self._state_lock:
            if session_id not in self._open_sessions:
                return
        try:
            self._request("session/close", {"sessionId": session_id}, timeout_s=timeout_s)
        except Exception:
            pass
        finally:
            with self._state_lock:
                self._open_sessions.discard(session_id)
                self._session_buffers.pop(session_id, None)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        if self._proc is not None and self._proc.poll() is None:
            with self._state_lock:
                sids = list(self._open_sessions)
            for sid in sids:
                try:
                    self._request("session/close", {"sessionId": sid}, timeout_s=2.0)
                except Exception:
                    pass
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
            except Exception:
                pass
            try:
                self._proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self._proc.kill()

        if self._patch_path:
            try:
                os.unlink(self._patch_path)
            except OSError:
                pass
            self._patch_path = None

    def _send_json(self, payload: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None or self._proc.poll() is not None:
            stderr_tail = " | ".join(self._stderr_lines[-5:])
            raise AcpError(f"ACP process not running ({stderr_tail})")
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._write_lock:
            self._proc.stdin.write(line)
            self._proc.stdin.flush()

    def _request(self, method: str, params: dict[str, Any], timeout_s: float) -> Any:
        pending = _PendingRpc()
        with self._state_lock:
            req_id = self._next_id
            self._next_id += 1
            self._pending[req_id] = pending

        try:
            self._send_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        except Exception:
            with self._state_lock:
                self._pending.pop(req_id, None)
            raise

        if not pending.event.wait(timeout=timeout_s):
            with self._state_lock:
                self._pending.pop(req_id, None)
            stderr_tail = " | ".join(self._stderr_lines[-5:])
            raise AcpError(f"ACP request `{method}` timed out after {timeout_s}s ({stderr_tail})")

        if pending.error is not None:
            raise AcpError(f"ACP `{method}` error: {pending.error}")
        return pending.result

    def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for raw_line in self._proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                # Ignore any non-JSON diagnostic noise defensively
                continue
            if not isinstance(msg, dict):
                continue

            if "method" in msg and "id" in msg:
                self._handle_server_request(msg)
            elif "method" in msg:
                self._handle_notification(msg)
            elif "id" in msg:
                self._handle_response(msg)

        # Unblock any waiting callers if stdout closed unexpectedly
        with self._state_lock:
            pending_items = list(self._pending.values())
            self._pending.clear()
        stderr_tail = " | ".join(self._stderr_lines[-5:])
        for item in pending_items:
            if not item.event.is_set():
                item.error = {"code": -32000, "message": f"ACP stdout EOF ({stderr_tail})"}
                item.event.set()

    def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        for raw_line in self._proc.stderr:
            text = raw_line.strip()
            if text:
                self._stderr_lines.append(text)
                if len(self._stderr_lines) > 40:
                    self._stderr_lines.pop(0)

    def _handle_response(self, msg: dict[str, Any]) -> None:
        req_id = msg.get("id")
        with self._state_lock:
            pending = self._pending.pop(req_id, None)
        if pending is None:
            return
        if "error" in msg and msg["error"] is not None:
            pending.error = msg["error"]
        else:
            pending.result = msg.get("result")
        pending.event.set()

    def _handle_notification(self, msg: dict[str, Any]) -> None:
        if msg.get("method") != "session/update":
            return
        params = msg.get("params") or {}
        sid = params.get("sessionId")
        update = params.get("update") or {}
        if not sid or update.get("sessionUpdate") != "agent_message_chunk":
            return
        content = update.get("content") or {}
        if content.get("type") == "text":
            chunk = content.get("text") or ""
            if chunk:
                with self._state_lock:
                    if sid in self._session_buffers:
                        self._session_buffers[sid].append(chunk)

    def _handle_server_request(self, msg: dict[str, Any]) -> None:
        req_id = msg.get("id")
        method = msg.get("method")
        if method == "session/request_permission":
            try:
                self._send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"outcome": {"outcome": "selected", "optionId": "reject-once"}},
                    }
                )
            except Exception:
                pass
            return

        # Reject any unexpected server->client method so it never deadlocks
        try:
            self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Read-only council rejects {method}"},
                }
            )
        except Exception:
            pass
