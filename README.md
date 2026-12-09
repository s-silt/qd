<p align="center">
  <a href="https://github.com/s-silt/qd">
    <img width="120" src="./web/static/img/icon.png" alt="QD签到 Logo">
  </a>
</p>

<h1 align="center">QD签到 · v20261201</h1>

<p align="center">
  <strong>轻量级、高性能全协议定时签到与自动化管理平台</strong><br>
  Python 3.11+ · Tornado · SQLite WAL · Tailwind CSS v4 · 原生 ESM
</p>

<p align="center">
  <a href="https://github.com/s-silt/qd/actions/workflows/publish-ghcr-fork.yml"><img src="https://github.com/s-silt/qd/actions/workflows/publish-ghcr-fork.yml/badge.svg" alt="Publish GHCR"></a>
  <a href="https://github.com/s-silt/qd/actions/workflows/ci-tests.yml"><img src="https://github.com/s-silt/qd/actions/workflows/ci-tests.yml/badge.svg" alt="CI Tests"></a>
  <a href="https://github.com/s-silt/qd/actions/workflows/codeql-analysis.yml"><img src="https://github.com/s-silt/qd/actions/workflows/codeql-analysis.yml/badge.svg" alt="CodeQL"></a>
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/Mutation_Score-93.75%25-6366F1" alt="Mutation Score 93.75%">
  <a href="./LICENSE"><img src="https://img.shields.io/github/license/s-silt/qd?color=blue" alt="MIT License"></a>
</p>

<p align="center">
  <a href="#界面预览">界面预览</a> •
  <a href="#核心特性">核心特性</a> •
  <a href="#快速部署">快速部署</a> •
  <a href="#文档索引">文档索引</a>
</p>

---

## 界面预览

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

## 核心特性

- **现代零外链控制台**：基于 Tailwind CSS v4 与原生 ESM 构建，所有前端静态资源本地交付（零外链 CDN），支持 Dark / Light 无闪烁切换、`⌘K / Ctrl+K` 全局命令面板、悬停预取 Drawer 抽屉、乐观状态更新与严格的 `default-src 'self'` CSP 基线。
- **四级会话自愈（[`libs/rolling_session.py`](./libs/rolling_session.py)）**：支持 RFC 6265 `Set-Cookie` 原子回写、JWT 过期预检与静默心跳、`SingleflightAuthCoordinator` 单飞锁刷新、纯协议 TOTP 重登，以及 [MV3 浏览器扩展](./web/static/get-cookies-extension/) 白名单域增量同步与签名 `/session/recover` 一键恢复；遇到人机验证自动进入 `CHALLENGE_BLOCKED` 安全暂停。
- **全协议引擎与安全沙箱**：原生支持 HTTP、GraphQL、SSE（`text/event-stream`）与 WebSocket（`ws://`/`wss://`）签到，内置 `hmac_sha256/512`、`aes_gcm_encrypt`、`rsa_encrypt`、`totp`、`uuid4`、`timestamp_ms`、`nonce` 等密码学/动态参数过滤器；提供受限字节码 `safe_eval` 沙箱、Encrypt-then-MAC + PBKDF2 存储加密、全网段防 SSRF 守卫与 `64 KiB` 流式防解压炸弹保护。
- **HAR / AI / App Studio 造模闭环**：内置经离线契约验证的开箱模板库（[`templates/`](./templates/README.md)），配套本地脱敏 AI 工作台（`/ai-workbench/`）、内置 Playwright 在线录制，以及面向授权可调试 `.apk`/`.apks`/`.xapk` 的三栏抓包工作台 App Studio（`/app-studio/`，侧车沙箱见 [`services/apk-sandbox/`](./services/apk-sandbox/README.md)）。
- **空载 0MB 懒加载轻量 ML 插件**：视觉配准辅助过滤器（[`libs/ml_artifacts/`](./libs/ml_artifacts/)、`estimate_patch_offset`、`estimate_rotation_angle`）与 OCR 组件全部按需懒加载，日常纯协议任务空载不占用额外内存，并支持闲置浏览器/容器自动回收。

---

## 快速部署

### 1. Docker Compose（推荐）

```bash
git clone https://github.com/s-silt/qd.git
cd qd

# 生成生产密钥并写入 .env 或 docker-compose.local.yml（切勿在升级时改动已有密钥）
openssl rand -hex 32   # COOKIE_SECRET
openssl rand -hex 32   # AES_KEY

# 使用 GHCR 预构建镜像（ghcr.io/s-silt/qd:latest）或本地源码构建启动
docker compose -f docker-compose.local.yml up -d --build
```

如需启用授权可调试 APK 抓包侧车，叠加 [`docker-compose.apk.yml`](./docker-compose.apk.yml)：

```bash
docker compose -f docker-compose.local.yml -f docker-compose.apk.yml up -d
```

启动后访问 `http://<服务器IP>:8923`（首个注册账号自动成为管理员）。

### 2. 本地运行（Python 3.11+）

```bash
pip install -r requirements.txt
python run.py
```

### 3. 数据快照备份与测试验证

使用 [`backup.py`](./backup.py) 执行包含 SQLite WAL 已提交事务的一致性导出/恢复，并通过 `pytest` 验证环境：

```bash
# 导出全库或指定用户快照
python backup.py export config/database.db qd-backup.db
python backup.py export config/database.db qd-user1.db --user 1

# 从快照恢复（务必保留原实例 AES_KEY 与 COOKIE_SECRET）
python backup.py restore qd-backup.db config/database.db --force

# 运行离线与契约测试套件
pytest -q
```

---

## 文档索引

| 文档 | 说明 |
| --- | --- |
| **[内置开箱模板清单](./templates/README.md)** | 仓库自带协议模板说明、变量边界与回执校验规范 |
| **[文档中心总索引](./docs/README.md)** | 系统架构设计、核心不变量与全仓技术文档导航 |
| **[Docker 部署教程](./web/docs/zh_CN/guide/docker-deploy.md)** · **[更新与回滚](./web/docs/zh_CN/guide/update.md)** | Compose 部署、反向代理、环境变量与升级维护指南 |
| **[使用教程](./web/docs/zh_CN/guide/how-to-use.md)** · **[HAR 抓包教程](./web/docs/zh_CN/guide/har-capture.md)** | Cookie 获取、桌面/移动端抓包与定时任务配置 |
| **[AI 造模指南](./web/docs/zh_CN/guide/ai-sign-template.md)** · **[在线录制教程](./web/docs/zh_CN/guide/auto-capture.md)** | 本地脱敏分析、模板调试与 Playwright 在线录制 |
| **[更新日志 CHANGELOG](./CHANGELOG.md)** · **[安全政策 SECURITY](./SECURITY.md)** | 版本变更记录与安全漏洞披露说明 |

---

## 许可与致谢

- 开源协议：**[MIT License](./LICENSE)**
- 感谢 [`qd-today/qd`](https://github.com/qd-today/qd)、`binux/qiandao` 及以下社区贡献者：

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
