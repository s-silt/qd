<p align="center">
  <a href="https://github.com/s-silt/qd">
    <img width="120" src="./web/static/img/icon.png" alt="QD签到 Logo">
  </a>
</p>

<h1 align="center">QD签到 · v20261201</h1>

<p align="center">
  <strong>新一代轻量级、高性能全协议定时签到与自动化管理平台</strong><br>
  基于 Python 3.12 · Tornado · SQLite WAL · Tailwind CSS v4 · 原生 ESM 重构，兼容 100% 历史 HAR 与官方模板
</p>

<p align="center">
  <a href="https://github.com/s-silt/qd/actions/workflows/publish-ghcr-fork.yml"><img src="https://github.com/s-silt/qd/actions/workflows/publish-ghcr-fork.yml/badge.svg" alt="Publish GHCR"></a>
  <a href="https://github.com/s-silt/qd/actions/workflows/ci-tests.yml"><img src="https://github.com/s-silt/qd/actions/workflows/ci-tests.yml/badge.svg" alt="CI Tests"></a>
  <a href="https://github.com/s-silt/qd/actions/workflows/codeql-analysis.yml"><img src="https://github.com/s-silt/qd/actions/workflows/codeql-analysis.yml/badge.svg" alt="CodeQL"></a>
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/Codebase--50.57%25-10B981" alt="Codebase -50.57%">
  <img src="https://img.shields.io/badge/Mutation_Score-93.75%25-6366F1" alt="Mutation Score 93.75%">
  <a href="./LICENSE"><img src="https://img.shields.io/github/license/s-silt/qd?color=blue" alt="MIT License"></a>
</p>

<p align="center">
  <a href="#-界面预览">界面预览</a> •
  <a href="#-核心架构与新增功能">新增功能</a> •
  <a href="#-与原版全方位提升比对表">原版提升比对</a> •
  <a href="#-快速部署与存量升级">部署与升级</a> •
  <a href="#-开箱即用模板">开箱即用模板</a> •
  <a href="./docs/README.md">文档总索引</a>
</p>

---

## 📸 界面预览

> 全新设计系统：支持 **Dark / Light** 无闪烁主题切换、等宽 `tabular-nums` 对齐、`Cmd/Ctrl + K` 全局命令面板、右侧滑出式 Drawer 抽屉与严格的 `default-src 'self'` CSP。

<table>
  <tr>
    <td width="50%" align="center">
      <img src="./docs/screenshots/dashboard-dark.webp" alt="QD签到 控制台 Dark Mode"><br>
      <sub><b>任务控制台（Dark Mode）</b> · Bento 概览卡片、状态脉动胶囊、快捷备注与乐观开关</sub>
    </td>
    <td width="50%" align="center">
      <img src="./docs/screenshots/dashboard-light-cmdk.webp" alt="QD签到 控制台 Light Mode 与全局命令面板"><br>
      <sub><b>全局命令面板（Light Mode · ⌘K / Ctrl+K）</b> · 键盘模糊检索任务、模板与工作室导航</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="./docs/screenshots/app-studio.webp" alt="App Studio 三栏云端抓包工作台"><br>
      <sub><b>App Studio 三栏工作台（/app-studio/）</b> · 手机仿真画布、WebSocket 瀑布流、40% Inspector 与 AI 合成</sub>
    </td>
    <td width="50%" align="center">
      <img src="./docs/screenshots/ai-workbench.webp" alt="AI 签到工作台"><br>
      <sub><b>AI 签到工作台（/ai-workbench/）</b> · 本地凭据脱敏提取 HAR 摘要，支持 OpenAI 兼容模型</sub>
    </td>
  </tr>
</table>

---

## ✨ 核心架构与新增功能

本仓库（[`s-silt/qd`](https://github.com/s-silt/qd)）在上游 `qd-today/qd` 基础上完成了**极限架构重构（Waves 0–5）**，在保持 100% 契约兼容的前提下删除遗留冗余双栈与前端静态化石，新增全链路会话自愈、移动抓包工作台、全协议引擎及形式化验证门禁：

### 1. ⚡ 零延迟现代控制台 & 严格安全前端
- 彻底清除 AngularJS / Bootstrap 3 / CoffeeScript / jQuery 历史包袱，采用 **Tailwind CSS v4 + 原生 ESM** 构建，`/my/` 首屏请求从 `33` 个（`1.14 MB` + 3 外链）降至 **`4` 个本地资产（`132.8 KB`，`0` 外链）**。
- **0ms 交互体验**：通过 `/task/<id>/quick` 接口实现任务启用/停用、置顶星标、行内备注与推送开关的**乐观更新与失败重试 Toast 回滚**；悬停 `120ms` 自动预取 Drawer 详情（支持 `Esc` 中断 `AbortController` 请求）；内置 `Cmd/Ctrl + K` 全局命令面板与结构化 SVG 空状态；`350px` 移动端与桌面端自适应。
- **严格 CSP 基线**：强制 `default-src 'self'`，全站 HTML 模板零内联 `<script>`、零 `on*=` 事件属性、零 `style=` 属性。

### 2. 🛡️ 四级短效 Cookie / 动态滚动 Token 保活与自愈引擎
针对小时级过期、滑动续期与单次轮换 `Refresh Token` 站点，构建持久化有状态会话罐（[`libs/rolling_session.py`](./libs/rolling_session.py)）：
- **RFC 6265 原子合并与单飞锁**：每次请求自动按 Domain / Path / Max-Age / 删除规则回写 `Set-Cookie` 与滚动 Token，并通过 `SingleflightAuthCoordinator` 防止并发刷新导致单次 `refresh_token` 被重复消耗失效。
- **Tier 1 主动预检与静默心跳**：自动解析 JWT `exp` 与 Cookie 过期时间提前刷新；支持 `keepalive_interval` 静默滑动续期（不污染任务执行日志）。
- **Tier 2 & Tier 3 纯协议刷新与 TOTP 重登**：主接口失效时单飞触发 `refresh_flow`，若无刷新接口可平滑回退至纯协议 `relogin_flow`（原生提供符合 RFC 6238 的 `{{ totp_secret | totp }}` / `totp(...)` 过滤器）。
- **Tier 4 扩展静默同步 & 安全熔断**：升级 [MV3 浏览器扩展 v2.4.0](./web/static/get-cookies-extension/)（通过 `/api/session/token` 与 `/api/session/sync` 对白名单域增量同步 Cookie）并生成带签名校验的 `/session/recover` 一键恢复链接；遇人机验证风控立即进入 `CHALLENGE_BLOCKED` 状态安全暂停，不做任何欺骗绕过。

### 3. 📱 App Studio 三栏云端抓包工作台 & 🤖 AI 签到造模
- **App Studio（`/app-studio/`）**：支持导入合规可调试构建 `.apk` / `.apks` / `.xapk` 或静态 `.har` 包，侧车沙箱（[`services/apk-sandbox/`](./services/apk-sandbox/)）内置架构探测（ARM64 原生 / x86_64 NDK 转译）、`iptables` 透明抓包前置防 SSRF 防火墙与 `UDP/443` 降级，前端三栏实时渲染流量瀑布流、Headers/Payload/Cookie Diff 检查器、AI 三段式流程拆分（登录 / 刷新 / 签到）及 UI 宏兜底记录。
- **AI 签到工作台（`/ai-workbench/`）**：对接任意 OpenAI 兼容接口（OpenAI / DeepSeek / 通义 / Ollama），先在本地深度扫描超过 8KB 响应与敏感键值并完成占位符脱敏，仅把方法、路径摘要与本地回执判定结果送交模型；同时支持内置 Playwright 浏览器在线录制。

### 4. 🔌 全协议签到引擎、懒加载精简与形式化防线
- **多协议与现代密码学过滤器**：原生支持 HTTP、**GraphQL**（结构化变量注入）、**SSE (`text/event-stream`)** 与 **`ws://`/`wss://` WebSocket** 签到；内置 `hmac_sha256`、`hmac_sha512`、`aes_gcm_encrypt`、`rsa_encrypt`、`totp`、`uuid4`、`timestamp_ms`、`nonce` 过滤器，并强制 `64 KiB` 流式分块拦截 gzip 解压炸弹。
- **极速懒加载与 Scale-to-Zero 资源管理**：将 `redis`、`faker`、`charset_normalizer`、`RSA`/`passlib`、`ddddocr`、`aiohttp` 等全面懒加载，启动阶段重型包零加载；内置闲置浏览器与沙箱实例定时收割器，进程收到 `SIGINT`/`SIGTERM` 时自动排空 `WriteBatcher` 缓冲区安全落盘。
- **形式化证明 + 变异测试**：结合 `Z3-solver`（字节码隔离、SSRF BitVec 边界）、`Hypothesis RuleBasedStateMachine`（调度与滚动会话状态机）、混沌故障注入测试以及 AST 单点变异测试验证正确性。

---

## 📊 与原版全方位提升比对表

> 基准来源：[`benchmarks/baseline.json`](./benchmarks/baseline.json)（上游结构基线 `3e2f871`）与 [`benchmarks/final.json`](./benchmarks/final.json) / [`benchmarks/footprint.json`](./benchmarks/footprint.json) / [`benchmarks/mutation_report.json`](./benchmarks/mutation_report.json) 同一环境实测数据。

| 对比维度 | 原版 QD (`qd-today/qd` 基线) | 本版 **QD签到 (`v20261201`)** | 实测提升 / 改善幅度 |
| :--- | :--- | :--- | :--- |
| **仓库总文件数 / 体积** | `402` 文件 / `6,855,898 B` (6.54 MB) | `319` 文件 / **`3,389,144 B`** (3.23 MB) | **体积净缩减 -50.57%** |
| **非测试源码行数 (LOC)** | `67,927` 行 | **`33,701` 行**（前端 `-80.14%`） | **源码净精简 -50.39%** |
| **静态资源总体积** | `135` 文件 / `3,880,493 B` | `42` 文件 / **`461,513 B`** | **静态资源 -88.11%** |
| **`/my/` 首屏请求与加载体积** | `33` 个请求 / `1,136,446 B` / `3` 外链 CDN | **`4` 个请求 / `132,812 B` / `0` 外链** | **首屏体积 -88.31%，零外链** |
| **前端技术栈与视觉体验** | Bootstrap 3 + AngularJS + jQuery + Coffee/Less，含内联脚本/样式 | **Tailwind CSS v4 + 原生 ESM**、Light/Dark 双主题、`⌘K` 命令面板、Drawer 悬停预取、乐观 UI | 彻底清除构建化石，严格 `default-src 'self'` CSP |
| **冷启动速度与空闲内存** | 启动即全量导入重型库（无闲置回收） | 冷启动 **`311.94 ms`** / 空闲 RSS **`52.35 MB`**，重型依赖 **0 预加载** | `< 800 ms` 启动，具备闲置容器/浏览器自动收割 |
| **`safe_eval` 表达式沙箱** | `2,791.51 ops/s` (`3.58s / 10k`) | **`189,322.08 ops/s`** (`0.0528s / 10k`) | 通过 `safe_eval` 正式入口计时，包含输入校验 |
| **Jinja2 模板编译渲染** | `461.45 ops/s` (`21.67s / 10k`) | **`89,546.73 ops/s`** (`0.1117s / 10k`) | **吞吐提速 194.06x**（LRU 编译缓存） |
| **1,000 任务并发流水线** | `17.49 tasks/s` (`57.18s`)，P50 `801.5ms` / P99 **`13,278.2ms`** | **`1,150.84 tasks/s`** (`0.87s`)，P50 `20.7ms` / P99 **`88.5ms`** | **吞吐提速 65.80x**，P99 尾延迟 **-99.33%** |
| **Cookie / Token 会话管理** | 静态只读变量，Token 过期或并发刷新即失效 | **4 级自愈流水线**（RFC 6265 回写、JWT 预检、单飞锁刷新、纯协议 TOTP 重登、MV3 同步与 `/session/recover`） | 支持小时级短效与单次轮换 Token 全自动保活 |
| **协议与签名过滤器** | HTTP/1.1 + 基础加密/编码过滤器 | HTTP + **GraphQL + SSE + WebSocket**；新增 `hmac_sha256/512`、`aes_gcm_encrypt`、`rsa_encrypt`、`totp`、`uuid4`/`nonce` | 覆盖现代前后端分离及移动 App 接口签名 |
| **抓包与 AI 造模能力** | 手动导出 HAR 进旧编辑器调整 | **AI 工作台 (`/ai-workbench/`) + App Studio (`/app-studio/`) + 在线浏览器录制**，本地脱敏摘要 + 三段式流程拆分 | 秒级从抓包生成可读可试跑的签到模板 |
| **安全防御与资源保护** | 历史弱 PBKDF2 轮次、部分接口缺属主校验、同步读取大响应 | **Encrypt-then-MAC + PBKDF2 60 万轮**、全网段 SSRF（含 IPv6/NAT64/Teredo/DNS Rebinding）、`64 KiB` 流式防 gzip 炸弹 | 纵深防御闭环，优雅停机排空 SQLite WAL 批次 |
| **测试覆盖与形式化验证** | `286` 条基础单测 | **`pytest` 451 passed**（Z3 + Hypothesis 状态机 + 混沌测试）+ **AST 变异测试 `93.75%`（60/64）** | 核心安全与调度不变量有机器证明与变异测试背书 |

---

## 🚀 快速部署与存量升级

### 方式一：Docker Compose 一键部署 / GHCR 免构建（推荐）

仓库已在 GitHub Actions 配置自动发布流程（[`publish-ghcr-fork.yml`](./.github/workflows/publish-ghcr-fork.yml)），每次推送 `main` 分支都会产出集成 Playwright Chromium 的 Python 3.12 精简镜像 `ghcr.io/s-silt/qd:latest`。

```bash
git clone https://github.com/s-silt/qd.git
cd qd

# 1. 生成生产环境密钥（务必妥善保存）
openssl rand -hex 32   # 写入 COOKIE_SECRET
openssl rand -hex 32   # 写入 AES_KEY
```

编辑 [`docker-compose.local.yml`](./docker-compose.local.yml)（或新建 `.env`），填入 `DOMAIN`、`COOKIE_SECRET`、`AES_KEY`，如使用免构建镜像可将 `build:` 替换为 `image: ghcr.io/s-silt/qd:latest`，随后启动：

```bash
# 免构建拉取镜像启动（若用 GHCR）
docker compose -f docker-compose.local.yml up -d

# 或基于当前源码本地构建启动
docker compose -f docker-compose.local.yml up -d --build
```

访问 `http://<服务器IP>:8923`（**首个注册账号自动成为管理员**）。详细配置与反代指南见 **[Docker 部署教程](./web/docs/zh_CN/guide/docker-deploy.md)**。

### 方式二：启用 AI 工作台与 App Studio 侧车

1. **AI 工作台**：在 `.env` 或 compose 环境变量中配置任意 OpenAI 兼容服务：
   ```dotenv
   AI_BASE_URL=https://api.openai.com/v1   # 或本地 Ollama http://host:11434/v1
   AI_MODEL=gpt-4o-mini
   AI_API_KEY=sk-xxx
   AI_WORKBENCH_BROWSER=true               # 如需使用内置 Chromium 在线录制
   ```
2. **App Studio 侧车沙箱（可选）**：仅用于授权可调试 `.apk`/`.apks`/`.xapk` 流量分析，默认挂载隔离网络与防 SSRF 出口防火墙，按 [`services/apk-sandbox/README.md`](./services/apk-sandbox/README.md) 使用 [`docker-compose.apk.yml`](./docker-compose.apk.yml) 启动：
   ```bash
   docker compose -f docker-compose.local.yml -f docker-compose.apk.yml up -d
   ```

### 方式三：存量实例（含 PVE 容器/虚拟机）无损升级必读

> [!IMPORTANT]
> 1. 升级前务必备份 `./config/`（内含 `database.db`）及 `.env` / `docker-compose*.yml`。
> 2. **严禁修改现有实例的 `AES_KEY` 与 `COOKIE_SECRET`**，否则数据库内已有任务变量与加密会话将无法解密。
> 3. 旧版 `Dockerfile.ja3`、`Dockerfile.lite` 与 `update.sh` 已物理清理，请直接使用下方命令更新：

```bash
# GHCR 镜像部署升级
tar -czf qd-config-backup-$(date +%F).tar.gz config/
docker compose -f docker-compose.local.yml pull
docker compose -f docker-compose.local.yml up -d

# 源码构建升级
tar -czf qd-config-backup-$(date +%F).tar.gz config/
git pull --ff-only origin main
docker compose -f docker-compose.local.yml up -d --build
```

更多升级方式（含 PVE LXC 原生 Python 环境）见 **[更新与回滚文档](./web/docs/zh_CN/guide/update.md)**。

---

## 📦 开箱即用模板

- **[NodeSeek 每日自动签到](./web/docs/zh_CN/guide/nodeseek-checkin.md)** —— 模板 [`templates/nodeseek-signin.json`](./templates/nodeseek-signin.json)
- **[恩山论坛每日自动签到](./web/docs/zh_CN/guide/right-enshan-checkin.md)** —— 模板 [`templates/right-enshan-signin.json`](./templates/right-enshan-signin.json)
- **[LinkAI 每日自动签到](./web/docs/zh_CN/guide/linkai-checkin.md)** —— 模板 [`templates/linkai-signin.json`](./templates/linkai-signin.json)
- 更多官方与社区兼容模板见 **[`templates/` 目录与说明](./templates/README.md)**。

---

## 📚 文档总索引

| 文档 | 说明 |
| --- | --- |
| **[文档中心总索引](./docs/README.md)** | 全仓架构审计、发布报告与开发文档导航 |
| **[Wave 0–5 发布加固报告](./docs/release-hardening-report.md)** | 性能基准、冷启动内存、AST 变异测试（93.75%）与混沌/浏览器验证明细 |
| **[系统核心不变量与形式化证明](./docs/architecture-audit-and-invariants.md)** | 五大核心域不变量定义与 Z3 / Hypothesis 约束边界 |
| **[HAR 抓包完整教程](./web/docs/zh_CN/guide/har-capture.md)** | Chrome/Edge/Firefox/Safari、Charles/mitmproxy 及移动端抓包指南 |
| **[从 HAR 编写模板](./web/docs/zh_CN/guide/ai-sign-template.md)** · **[在线录制教程](./web/docs/zh_CN/guide/auto-capture.md)** | AI 分析脱敏记录、编辑器调试与浏览器自动化录制 |
| **[更新日志 CHANGELOG](./CHANGELOG.md)** · **[安全政策 SECURITY](./SECURITY.md)** | 版本变更历史与漏洞披露规范 |

---

## 许可与致谢

- 开源协议：**[MIT License](./LICENSE)**
- 感谢上游项目 [`qd-today/qd`](https://github.com/qd-today/qd)、`binux/qiandao` 及所有社区贡献者：

<!-- ALL-CONTRIBUTORS-LIST:START - Do not remove or modify this section -->
<!-- prettier-ignore-start -->
<!-- markdownlint-disable -->
<table>
  <tbody>
    <tr>
      <td align="center" valign="top" width="12.5%"><a href="http://www.a76yyyy.cn"><img src="https://avatars.githubusercontent.com/u/56478790?v=4?s=100" width="100px;" alt="a76yyyy"/><br /><sub><b>a76yyyy</b></sub></a><br /><a href="#design-a76yyyy" title="Design">🎨</a> <a href="https://github.com/qd-today/qd/commits?author=a76yyyy" title="Code">💻</a> <a href="#maintenance-a76yyyy" title="Maintenance">🚧</a> <a href="https://github.com/qd-today/qd/commits?author=a76yyyy" title="Documentation">📖</a></td>
      <td align="center" valign="top" width="12.5%"><a href="http://binux.me/"><img src="https://avatars.githubusercontent.com/u/646451?v=4?s=100" width="100px;" alt="Roy Binux"/><br /><sub><b>Roy Binux</b></sub></a><br /><a href="#design-Binux" title="Design">🎨</a> <a href="https://github.com/qd-today/qd/commits?author=Binux" title="Code">💻</a> <a href="#maintenance-Binux" title="Maintenance">🚧</a> <a href="https://github.com/qd-today/qd/commits?author=Binux" title="Documentation">📖</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/AragonSnow"><img src="https://avatars.githubusercontent.com/u/22835918?v=4?s=100" width="100px;" alt="AragonSnow"/><br /><sub><b>AragonSnow</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=AragonSnow" title="Code">💻</a> <a href="#design-AragonSnow" title="Design">🎨</a> <a href="#maintenance-AragonSnow" title="Maintenance">🚧</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://www.quchao.net"><img src="https://avatars.githubusercontent.com/u/36469805?v=4?s=100" width="100px;" alt="Mark"/><br /><sub><b>Mark</b></sub></a><br /><a href="#design-Mark-1215" title="Design">🎨</a> <a href="#blog-Mark-1215" title="Blogposts">📝</a> <a href="https://github.com/qd-today/qd/commits?author=Mark-1215" title="Documentation">📖</a> <a href="#maintenance-Mark-1215" title="Maintenance">🚧</a> <a href="https://github.com/qd-today/qd/commits?author=Mark-1215" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/cdpidan"><img src="https://avatars.githubusercontent.com/u/8141453?v=4?s=100" width="100px;" alt="pidan"/><br /><sub><b>pidan</b></sub></a><br /><a href="#design-cdpidan" title="Design">🎨</a> <a href="https://github.com/qd-today/qd/commits?author=cdpidan" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://buzhibujue.cf"><img src="https://avatars.githubusercontent.com/u/24644841?v=4?s=100" width="100px;" alt="buzhibujue"/><br /><sub><b>buzhibujue</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=buzhibujuelb" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/billypon"><img src="https://avatars.githubusercontent.com/u/1763302?v=4?s=100" width="100px;" alt="billypon"/><br /><sub><b>billypon</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=billypon" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="http://www.lingyan8.com"><img src="https://avatars.githubusercontent.com/u/19186382?v=4?s=100" width="100px;" alt="acooler15"/><br /><sub><b>acooler15</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=acooler15" title="Code">💻</a> <a href="#maintenance-acooler15" title="Maintenance">🚧</a></td>
    </tr>
    <tr>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/aa889788"><img src="https://avatars.githubusercontent.com/u/16019986?v=4?s=100" width="100px;" alt="shxyke"/><br /><sub><b>shxyke</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=aa889788" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/gxitm"><img src="https://avatars.githubusercontent.com/u/2405087?v=4?s=100" width="100px;" alt="xiaoxiao"/><br /><sub><b>xiaoxiao</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=gxitm" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://blog.hicasper.com"><img src="https://avatars.githubusercontent.com/u/25276620?v=4?s=100" width="100px;" alt="Casper"/><br /><sub><b>Casper</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=caspershw" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/ckx000"><img src="https://avatars.githubusercontent.com/u/5800591?v=4?s=100" width="100px;" alt="旋子"/><br /><sub><b>旋子</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=ckx000" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/chen8945"><img src="https://avatars.githubusercontent.com/u/44148812?v=4?s=100" width="100px;" alt="chen8945"/><br /><sub><b>chen8945</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=chen8945" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/seiuneko"><img src="https://avatars.githubusercontent.com/u/25706824?v=4?s=100" width="100px;" alt="seiuneko"/><br /><sub><b>seiuneko</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=seiuneko" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/powersee"><img src="https://avatars.githubusercontent.com/u/38074760?v=4?s=100" width="100px;" alt="powersee"/><br /><sub><b>powersee</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=powersee" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/Cirn09"><img src="https://avatars.githubusercontent.com/u/25722111?v=4?s=100" width="100px;" alt="Cirn09"/><br /><sub><b>Cirn09</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=Cirn09" title="Code">💻</a></td>
    </tr>
    <tr>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/Ovler-Young"><img src="https://avatars.githubusercontent.com/u/44089074?v=4?s=100" width="100px;" alt="Ovler"/><br /><sub><b>Ovler</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=Ovler-Young" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://www.lshell.com"><img src="https://avatars.githubusercontent.com/u/676412?v=4?s=100" width="100px;" alt="An"/><br /><sub><b>An</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=Ansen" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/Siman8"><img src="https://avatars.githubusercontent.com/u/32073730?v=4?s=100" width="100px;" alt="Siman8"/><br /><sub><b>Siman8</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=Siman8" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/uiolee"><img src="https://avatars.githubusercontent.com/u/22849383?v=4?s=100" width="100px;" alt="Uiolee"/><br /><sub><b>Uiolee</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=uiolee" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/OwnerCM"><img src="https://avatars.githubusercontent.com/u/22722811?v=4?s=100" width="100px;" alt="OwnerCM"/><br /><sub><b>OwnerCM</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=OwnerCM" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/jionkitten"><img src="https://avatars.githubusercontent.com/u/30788097?v=4?s=100" width="100px;" alt="jionkitten"/><br /><sub><b>jionkitten</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=jionkitten" title="Code">💻</a></td>
      <td align="center" valign="top" width="12.5%"><a href="https://github.com/Patrick-Ze"><img src="https://avatars.githubusercontent.com/u/19711799?v=4?s=100" width="100px;" alt="Patrick-Ze"/><br /><sub><b>Patrick-Ze</b></sub></a><br /><a href="https://github.com/qd-today/qd/commits?author=Patrick-Ze" title="Code">💻</a></td>
    </tr>
  </tbody>
</table>

<!-- markdownlint-restore -->
<!-- prettier-ignore-end -->
<!-- ALL-CONTRIBUTORS-LIST:END -->
