---
name: model-council
description: >-
  Global 6-seat read-only multi-model critique council (DeepSeek Harness ACP/headless across Anthropic, DeepSeek, MiniMax, Xiaomi, Moonshot, Qwen).
  Use for WeChat Mini Program diffs, code/architecture RFCs, hard bug triage, indie product/UE/MVP pruning,
  or content script audits across any workspace, optionally customized by a project `.council.yaml`.
---

# Global Model Council (`model-council`)

跨项目通用的 6 席只读多模型圆桌审计引擎（全部 6 席统一走 DeepSeek Harness 已配 Provider，单进程 `acp` 并发 + `headless` 自动降级，无需 `claude` CLI）。

## 铁律（Read-Only Critique）

1. **单核执行 + 多核只读**：永远由单一主 Agent 写代码与跑测试；圆桌席位只输出只读结论（`[VERDICT: PASS|WARN|BLOCK]` + `Blocker / 砍冗余 / Patch`），严禁让圆桌改文件或执行命令。
2. **绝不触碰密钥**：代码严禁读取、解析或打印 `~/.dsh/.credentials.yaml` 或任何 API Key。
3. **成本与沙盒闸门**：
   - 运行真实模型会访问 `~/.dsh` 与外网，必须使用 `BypassSandbox: true`。
   - 触发外部模型 API 调用前，须告知用户触发级别与预计档位（`fast` / `full`），**经用户确认（或用户显式要求执行）后再跑**。

---

## 小程序 / 小功能日常开发审计门禁

| 门禁级别 | 触发条件（满足任一条即升档） | 执行动作 | 典型改动 |
| :--- | :--- | :--- | :--- |
| **L0 · 0 触发** | 纯 WXSS/样式/静态文案/图标；或单文件 `< 40` 行且不涉接口、状态、权限、存储 | 不跑圆桌，主 Agent 自检 + 单测交付 | 调边距、改提示文案、修 typo |
| **L1 · `fast` 审 diff** | 新增/修改单个小功能（`40–300` 行 `git diff`）；新增云函数/API；登录态/缓存/表单提交/分包配置；疑难 Bug | 提示确认后跑 `--preset miniprogram --tier fast --diff`（5 席，约 `20–40s`） | 领券页、海报分享、分页竞态修复 |
| **L2 · `full` 审架构/核心** | 涉及**钱/账/权/合规**（支付、退款、回调幂等、会员订阅、iOS 虚拟支付规则）；核心表结构/迁移；**提审前体检**；产品立项；`> 300` 行跨模块重构 | 提示确认后跑 `--preset miniprogram\|code\|product --tier full`（全 6 席 + `round2: auto`） | 支付下单与回调、首次提审扫描、定价与 MVP 裁剪 |

---

## 常用 CLI 用法

引擎入口：`~/.gemini/config/skills/model-council/scripts/council.py`

```bash
# 1. 审计当前 Git 工作区改动（自动发现项目根目录 .council.yaml）
python3 ~/.gemini/config/skills/model-council/scripts/council.py --diff --tier fast

# 2. 审计已暂存改动，或对比特定基准分支
python3 ~/.gemini/config/skills/model-council/scripts/council.py --staged --preset miniprogram --tier fast
python3 ~/.gemini/config/skills/model-council/scripts/council.py --diff origin/main --preset code --tier full

# 3. 审计设计文档 / 方案 / 报错日志，并保存报告
python3 ~/.gemini/config/skills/model-council/scripts/council.py docs/rfc.md --log logs/err.log --preset code --tier full --out /tmp/council_report.md

# 4. 零成本预检（校验 .council.yaml 合并、席位与上下文打包长度，不调模型）
python3 ~/.gemini/config/skills/model-council/scripts/council.py --diff --dry-run
```

### 关键参数速查
- `--preset`: `miniprogram` | `code` | `product` | `content`
- `--tier`: `fast`（5 席：`anthropic/claude-opus-5-5` + `deepseek-flash` + `MiniMax-M3.1-Flash` + `mimo-v2.6-flash` + `kimi-k3.1-pro-highspeed`）| `full`（全 6 席，`kimi` 升为 `kimi-k3.1-pro` 并加 `qwen4-max`）
- `--transport`: `auto`（默认，优先单进程 `dsh --profile acp` 并发，单席不可用时自动降级 `headless`）| `acp` | `headless`
- `--round2`: `auto`（默认，仅 Round 1 出现 `BLOCK` 与 `PASS/WARN` 分歧时触发交叉反驳）| `off` | `force`

---

## 项目级覆写（`.council.yaml`）

在任意项目根目录放置 `.council.yaml`（参考 [templates/.council.yaml.example](./templates/.council.yaml.example)），无需改全局代码即可覆写默认预设、项目禁忌与单席关注点。
