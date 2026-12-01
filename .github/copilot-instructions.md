# QD签到 · 开发与协作指南

## 项目定位与技术栈

**QD签到**（`https://github.com/s-silt/qd`）是基于 Python 3.12 + Tornado 的高性能异步定时签到与自动化管理平台：

- **运行入口**：[`run.py`](../run.py)（启动 Web 服务、`QueueWorker` 与闲置资源收割器，`SIGINT`/`SIGTERM` 触发 `graceful_shutdown` 排空 WAL 写入批次）；[`qd.py`](../qd.py)（单模板命令行调试入口）。
- **任务调度与批量落盘**：[`worker.py`](../worker.py) 实现 `QueueWorker`、时间轮调度、SQLite WAL `WriteBatcher` 批量提交与 `BaseWorker.run_keepalive_once` 静默心跳。
- **协议引擎与会话自愈**：
  - [`libs/fetcher.py`](../libs/fetcher.py)：异步 HTTP、`GraphQL`、`SSE` 与 `ws://`/`wss://` WebSocket 执行器，强制流式分块限额防解压炸弹。
  - [`libs/rolling_session.py`](../libs/rolling_session.py)：有状态 `RollingSessionJar.merge_atomic`、RFC 6265 Cookie 合并、JWT `exp` 解码、单飞锁 `SingleflightAuthCoordinator`、签名恢复令牌及 5 态结果机 `SigninStatus`（遇验证码 `CHALLENGE_BLOCKED` 严格熔断）。
  - [`libs/_utils/`](../libs/_utils/)：包含 `hmac_sha256`、`hmac_sha512`、`aes_gcm_encrypt`、`rsa_encrypt`、`totp` (RFC 6238)、`uuid4`、`timestamp_ms`、`nonce` 等 Jinja2 过滤器与加密原语（由 `libs/utils.py` 兼容导出）。
- **AI 与抓包工作室**：
  - [`libs/ai/`](../libs/ai/) + [`web/handlers/ai_workbench.py`](../web/handlers/ai_workbench.py)：HAR 本地深度凭据脱敏（`har_redaction.py`）、三段式生命周期拆分（`relogin_flow` / `refresh_flow` / `signin_flow`）与浏览器在线录制。
  - [`libs/apk_workbench.py`](../libs/apk_workbench.py) + [`web/handlers/app_studio.py`](../web/handlers/app_studio.py) + [`services/apk-sandbox/`](../services/apk-sandbox/)：合规调试版 APK/APKS/XAPK 与静态 HAR 三栏抓包工作台。
- **前端栈**：无构建化石的纯原生 ESM JavaScript（`web/static/js/*.js`）+ Tailwind CSS v4 预编译样式（`web/static/css/*.css`），严格遵守 `default-src 'self'` CSP（禁止在 `web/tpl/*.html` 中写内联 `<script>`、`on*=` 或 `style=`）。

## 开发与验证门禁

- **完整单测、属性测试与形式化验证**：
  ```bash
  pytest tests/ -q
  ```
- **内部吞吐与进程内存基准**：
  ```bash
  python benchmarks/bench_core.py --output benchmarks/final.json --compare benchmarks/baseline.json
  python benchmarks/bench_footprint.py
  ```
- **AST 变异测试（核心安全与状态机模块，要求 >= 90%）**：
  ```bash
  python tests/mutation/run_mutations.py
  ```
- **严禁事项**：不得在 SSRF 校验、Encrypt-then-MAC、`safe_eval` 沙箱或 WAL 落盘路径上引入绕过或短路缓存；不得向项目提交任何越权破盾/验证码识别/TLS 指纹伪造/Frida 注入逻辑。
