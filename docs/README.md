# QD签到 文档总索引

欢迎查阅 **QD签到（[s-silt/qd](https://github.com/s-silt/qd)）** 技术与使用文档。

## 一、快速上手与部署指南

- **[项目主页 README](../README.md)**：核心特性、界面截图、与原版性能/能力比对表、部署入口
- **[Docker 部署教程](../web/docs/zh_CN/guide/docker-deploy.md)**：GHCR 免构建镜像部署、本地源码构建、MySQL/Nginx/HTTPS、环境变量与升级排障
- **[更新与回滚方法](../web/docs/zh_CN/guide/update.md)**：GHCR 镜像与源码更新命令、密钥保留与数据库备份规范
- **[使用教程](../web/docs/zh_CN/guide/how-to-use.md)** · **[常见问题 FAQ](../web/docs/zh_CN/guide/faq.md)** · **[推送渠道配置](../web/docs/zh_CN/toolbox/pusher.md)**

## 二、抓包、AI 造模与移动工作台

- **[HAR 抓包完全指南](../web/docs/zh_CN/guide/har-capture.md)**：桌面浏览器、Fiddler/Charles/mitmproxy 及移动端抓包方法
- **[从 HAR 编写签到模板](../web/docs/zh_CN/guide/ai-sign-template.md)**：本地脱敏摘要分析与模板编辑器试跑说明
- **[使用 QD 在线录制](../web/docs/zh_CN/guide/auto-capture.md)**：内置 Playwright 浏览器登录与事件录制工作流
- **[App Studio 侧车服务说明](../services/apk-sandbox/README.md)**：授权 Debuggable APK/APKS/XAPK 沙箱容器、防火墙防 SSRF 与透明 HTTP/2 抓包说明
- **[Go 版 Playwright 侧车说明](../services/playwright-go/README.md)**：轻量可选 `playwright-go` 容器架构说明
- **[开箱即用站点模板说明](../templates/README.md)**：NodeSeek / 恩山论坛 / LinkAI 等官方适配模板与文档

## 三、架构设计、形式化证明与发布报告

- **[Wave 0–5 发布加固与极限重构报告](./release-hardening-report.md)**：体量删减、100x 热路径优化、零延迟前端 UX、冷启动/RSS 压榨、AST 变异测试成绩单（93.75%）与混沌/浏览器实测报告
- **[架构审计与系统核心不变量](./architecture-audit-and-invariants.md)**：5 大核心域不变量定义（`safe_eval` 沙箱、SSRF IPv4/IPv6/DNS 解析、Task 调度状态机、WAL/加密原子性、HAR 脱敏与 AI 安全）
- **[历史代码与安全审计档案](./code-review-2026-04-29.md)** · **[安全专项审计 2026-05-30](./code-review-2026-05-30.md)**
- **[更新日志 CHANGELOG](../CHANGELOG.md)** · **[安全响应政策 SECURITY](../SECURITY.md)**
