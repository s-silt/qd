# QD 开箱即用模板

本目录收录可直接导入 QD 的签到模板（QD 模板 JSON 数组格式）。

## 如何导入

1. 下载对应的 `.json` 文件。
2. 登录 QD → `我的模板` 右侧 `+` → 上传该文件。
   - 文件是 QD 模板数组（不带 `log` 字段），上传时会自动转换并带上断言 / 变量提取规则。
3. 在编辑器右侧变量面板填入所需变量（通常是 `cookie`），测试通过后保存。
4. 到 `我的任务` 新建定时任务，选择该模板，填入变量与 Crontab 执行时间。

## 模板列表

| 文件 | 站点 | 说明 | 文档 |
| --- | --- | --- | --- |
| [`nodeseek-signin.json`](./nodeseek-signin.json) | [NodeSeek](https://www.nodeseek.com) | 每日签到领鸡腿（`random=true` 随机 / `false` 固定 5 个） | [NodeSeek 每日自动签到](../web/docs/zh_CN/guide/nodeseek-checkin.md) |
| [`right-enshan-signin.json`](./right-enshan-signin.json) | [恩山无线论坛](https://www.right.com.cn/forum/) | 每日签到领恩山币（Discuz 两步签到：取 formhash → 签到） | [恩山论坛每日自动签到](../web/docs/zh_CN/guide/right-enshan-checkin.md) |
| [`fishc-signin.json`](./fishc-signin.json) | [鱼C论坛](https://fishc.com.cn/plugin.php?id=k_misign:sign) | 仅本人待签且签到按钮带本页 `formhash` 时提交 `qiandao`，回查同一用户当日签到排名 | [插件写入动作](https://github.com/Wenmoux/checkbox/blob/master/scripts/fishc.js) |
| [`linkai-signin.json`](./linkai-signin.json) | [LinkAI](https://link-ai.tech) | 每日签到领积分（两步：账号密码登录取 token → 签到） | [LinkAI 每日自动签到](../web/docs/zh_CN/guide/linkai-checkin.md) |
| [`hoyolab-starrail-signin.json`](./hoyolab-starrail-signin.json) | [崩坏：星穹铁道 · 国际服](https://act.hoyolab.com/bbs/event/signin/hkrpg/index.html?act_id=e202303301540311) | 未签时提交本游戏的 `POST /event/luna/hkrpg/os/sign`，再回查本人今日状态 | [官方活动前端](https://act.hoyolab.com/bbs/event/signin/hkrpg/9d6a25b9f1.js) |
| [`hoyolab-zzz-signin.json`](./hoyolab-zzz-signin.json) | [绝区零 · 国际服](https://act.hoyolab.com/bbs/event/signin/zzz/e202406031448091.html?act_id=e202406031448091) | 未签时提交本游戏的 `POST /event/luna/zzz/os/sign`，再回查本人今日状态 | [官方活动前端](https://act.hoyolab.com/bbs/event/signin/zzz/9d6a25b9f1.js) |

> 需要的变量、Cloudflare 处理、定时设置等细节，请看每个模板对应的文档。

鱼C、星穹铁道和绝区零这三个模板只需填写本人对应站点的 `cookie`。已签到不再提交；鱼C的访客页或公共榜单不算成功。两个 HoYoLAB 活动各建一个任务，需要本仓支持 `json:` 匹配范围的版本。例如 `json:data.is_sign` 只读取该字段，区分布尔值 `true` 和字符串 `"true"`。试跑会执行普通签到，不补签、不抽奖、不调用独立领奖接口。遇验证或结果不明，请到官方页面确认，不要连续试跑。

## 凭据安全说明（重要）

- **模板内不得写死真实凭据。** 仓库里的模板只包含 `{{username}}` / `{{password}}` / `{{cookie}}` 等占位符（变量），真实账号、密码、Cookie、token 都由你在 QD 变量面板填入，QD 会按账号加密存储。请勿把填好凭据的模板/任务导出分享。
- **`password` 属敏感信息。** 账号密码型模板（如 `linkai-signin.json`）每次运行都会向站点**明文回传账号密码**。请确保你的 QD 实例只有自己能访问。
- **优先 token 方案。** 若站点提供长期有效的 token / API Key，建议改用「token 直填」：删掉账号密码登录步骤，直接把抓到的 `Bearer` token 作为变量填到签到步骤，避免反复回传密码（注意 token 可能过期，需定期更新）。
- **Cookie 同样敏感。** Cookie 型模板（NodeSeek、恩山）填入的是登录态 Cookie，等价于账号登录凭证，请妥善保管、勿外泄。

## 与官方模板仓库的关系

本目录的 `.json` 是**仓库内置的开箱示例**，与线上「公共模板订阅」是两条通路：

| 通路 | 来源 | 加载方式 |
| --- | --- | --- |
| 开箱示例 | `templates/*.json`（本目录） | 手动上传到 HAR 编辑器；无 `log` 时走 `utils.tpl2har` |
| 公共订阅 | [qd-today/templates](https://github.com/qd-today/templates) 的 `tpls_history.json` + `.har` | 管理端订阅仓库 → `pubtpl` 表 → `/har/edit?reponame=&name=` 把 `content`(base64 QD 数组) 注入 `HARDATA` → 同样走 `tpl2har` |

官方 `.har` 文件多数已是 **QD 步骤数组**（`[{request, rule}, ...]`），不是浏览器 HAR 的 `log.entries`。运行时**不需要**把官方仓做成 git submodule，也不必拷进本目录；默认订阅 URL 已是 `https://github.com/qd-today/templates`（见 `db/db_converter.py`）。
