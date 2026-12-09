# Global Model Council (`model-council`)

跨项目通用的 6 席只读多模型圆桌审计引擎（Antigravity Global Skill）。

- **第 1 层 · 冻结引擎**：`scripts/council.py` + `scripts/dsh_acp_client.py`（并发调度、`claude` OAuth CLI、`dsh --profile acp` 单进程多会话 + `headless` 自动降级、分歧触发 Round 2）。
- **第 2 层 · 可插拔预设**：`presets/`（`miniprogram` / `code` / `product` / `content` + `_models.yaml`）。
- **第 3 层 · 项目极简覆写**：在任意项目根目录放置 `.council.yaml`（参考 `templates/.council.yaml.example`）。

> 本仓库**不含任何 API Key、Token 或凭据文件**；运行时直接复用本机 `claude` OAuth 登录与 DeepSeek Harness GUI 已配路由。

## 安装（换机同步）

```bash
git clone https://github.com/yasongshi8-arch/roundtable.git ~/.gemini/config/skills/model-council
```

## 快速用法

```bash
# 1. 审计当前 Git diff（自动识别项目 .council.yaml）
python3 -B ~/.gemini/config/skills/model-council/scripts/council.py --diff --tier fast

# 2. 指定预设与全 6 席深度会审
python3 -B ~/.gemini/config/skills/model-council/scripts/council.py --diff origin/main --preset miniprogram --tier full --out /tmp/council_report.md

# 3. 零成本预检（校验配置合并与打包长度）
python3 -B ~/.gemini/config/skills/model-council/scripts/council.py --diff --dry-run
```
