# 安全政策（Security Policy）

## 支持版本

| 版本 / 分支 | 支持状态 | 说明 |
| --- | --- | --- |
| `20261201` (`main`) | ✅ 支持安全更新 | Wave 0–5 极限重构与全量加固版 |
| `<= 20261002` / 历史分支 | ❌ 不再维护 | 建议备份 `config/` 并保持原密钥升级至最新 `main` |

## 内置纵深防御基线

- **加密与口令衍生**：数据库敏感凭据（`env`、`session`、`init_env`）采用 Encrypt-then-MAC 认证加密，密钥派生默认使用 `PBKDF2_ITERATIONS=600000`；升级已有实例时请**务必保留原有 `AES_KEY` 与 `COOKIE_SECRET`**。
- **SSRF 防护**：针对 `Fetcher`（HTTP / GraphQL / SSE / WebSocket）、Playwright 录制与 App Studio 侧车出口统一收敛至 `libs/security.py`：拦截回环、私网、未指定地址、`169.254.169.254` 云元数据、非标准整数/八进制/十六进制 IP、IPv6-mapped、Teredo 与 NAT64，并在连接解析时校验 DNS Rebinding。
- **沙箱与模板求值**：`libs/safe_eval.py` 在 AST 与 Python 3.12 字节码操作码双层拦截高幂炸弹、超长序列分配（`> 100_000`）、NFKC 同形异义双下划线访问及危险内置对象。
- **严格浏览器 CSP**：所有页面统一执行 `default-src 'self'`，零内联脚本（`<script>`）、零内联 `on*` 事件属性与零内联 `style=`。
- **外部 HTTP 防爆流**：响应体强制采用 `64 KiB` 流式分块读取并校验解压后字节上限，阻断 gzip 解压炸弹与虚报 `Content-Length` 内存耗尽攻击。

## 漏洞报告渠道

如发现安全隐患或疑似绕过漏洞，请**勿直接在公开 Issue 中披露完整利用细节**：

1. 通过仓库 **GitHub Security -> Advisories -> Report a vulnerability** 提交私密报告；
2. 报告中请附带影响版本、复现步骤或最小 PoC，以及潜在影响评估。

## 响应与披露时间线（Disclosure Timeline）

- **48 小时内**：确认收到报告并开启初步核实。
- **7 天内**：完成风险定级并同步修复计划。
- **30 天内**：推送修复补丁与回归属性测试/形式化约束测试。
- **90 天内**：发布安全公告及更新版本（默认保护报告者隐私，如需署名请提前告知）。
