# magpie-codex-pool（Magpie 插件）

给 **Magpie 内置 ChatGPT（Codex）订阅** 加可视化号池页：批量导入（邮箱+密码+TOTP 走 Codex OAuth）、加密保存凭证、失效账号自动重登。

- 左侧栏页面「ChatGPT 订阅号池」（插件服务 `127.0.0.1:37987`）
- 后端：`lib/gui-service.mjs`（HTTP 页面+API+定时重登）、`lib/panel.mjs`（Magpie 面板 API：`POST /api/signin/import`、`GET /api/providers` 读 codex logins 的 lapsed）、`lib/python.mjs`（自动建 venv 跑 `python/pool_login.py`）
- 登录：`python/pool_login.py`（Codex OAuth `app_EMoam…`：authorize→密码→TOTP→consent→workspace/select→/oauth/token），凭证库 `~/.magpie-codex-pool/vault.enc`（Fernet，与命令行版 `~/Projects/magpie-codex-pool` 共用）
- 面板地址/密钥：环境变量 `MAGPIE_PANEL_URL`（默认 `http://127.0.0.1:3430`）、`MAGPIE_PANEL_KEY` 或 `~/.magpie_panel_key`

## 安装
Magpie 面板 → 插件 → 发现 → 填仓库地址（或本地目录路径）→ 安装。
