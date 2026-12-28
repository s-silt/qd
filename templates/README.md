# QD 开箱即用模板

本目录收录可直接导入 QD 的签到模板（QD 模板 JSON 数组格式）。

## 如何导入

1. 下载对应的 `.json` 文件。
2. 登录 QD → `我的模板` 右侧 `+` → 上传该文件。
   - 文件是 QD 模板数组（不带 `log` 字段），上传时会自动转换并带上断言 / 变量提取规则。
3. 在编辑器右侧变量面板填入所需变量（通常是 `cookie`），测试通过后保存。
4. 到 `我的任务` 新建定时任务，选择该模板，填入变量与 Crontab 执行时间。

试跑会执行请求，不是预览。先确认变量和目标域名，再用自己的账号试跑。仓库文件更新不会自动替换已保存的模板。更新时请修改原模板，或先停用旧任务，再用新模板建任务，避免同一账号重复执行。

## 模板列表

| 文件 | 站点 | 说明 | 变量 | 文档 |
| --- | --- | --- | --- | --- |
| [`nodeseek-signin.json`](./nodeseek-signin.json) | [NodeSeek](https://www.nodeseek.com) | 每日签到领鸡腿（`random=true` 随机；`false` 固定 5 个） | `cookie` | [获取 Cookie](../web/docs/zh_CN/guide/how-to-use.md#获取-cookie) |
| [`right-enshan-signin.json`](./right-enshan-signin.json) | [恩山无线论坛](https://www.right.com.cn/forum/) | 先打开签到页取 `formhash`，再提交签到；无需手填 `formhash` | `cookie` | [获取 Cookie](../web/docs/zh_CN/guide/how-to-use.md#获取-cookie) |
| [`fishc-signin.json`](./fishc-signin.json) | [鱼C论坛](https://fishc.com.cn/plugin.php?id=k_misign:sign) | 仅本人未签到且按钮含本页 `formhash` 时执行 `qiandao`。回查同一用户的个人签到排名；访客页和排行榜不算回执 | `cookie` | [插件写入动作](https://github.com/Wenmoux/checkbox/blob/master/scripts/fishc.js) |
| [`linkai-signin.json`](./linkai-signin.json) | [LinkAI](https://link-ai.tech) | 登录取 token 后签到；密码只填在自己的任务变量里 | `username` `password` | [凭据安全说明](#凭据安全说明重要) |
| [`gemai-hajimi-signin.json`](./gemai-hajimi-signin.json) | [哈基米 API](https://api.gemai.cc) | 登录 → 签到 → 回查今日状态 → 查余额；区分本次奖励与历史累计额度 | `username` `password` | [New API 签到接口实现](https://github.com/QuantumNous/new-api/blob/main/controller/checkin.go) |
| [`bianjieai-signin.json`](./bianjieai-signin.json) | [边界 AI](https://ai1foo.com) | 登录须取得 token；签到须返回连续签到天数或明确已签文案；随后查询积分 | `username` `password` | [上游模板](https://github.com/qd-today/templates/blob/master/边界AI.har) |
| [`glados-signin.json`](./glados-signin.json) | [GLaDOS](https://glados.rocks) | 传统 Cookie 接口；校验业务回执后再查询积分，无法处理站点新增的验证 | `cookie` | [公开实现及响应样例](https://github.com/Devilstore/Glados-Railgun-checkin/blob/0cde8d0feaac65ebbcd9fdc285037ee10ef3dbe3/extension/test-classify.js) |
| [`rainyun-signin.json`](./rainyun-signin.json) | [雨云](https://www.rainyun.com) | 传统 API Key 模板；提交每日签到后查询积分。裸 `30011`、`40112` 和未知 `300xx` 不放行 | `apikey` | [公开签到实现](https://github.com/yesesdk/rainyun-auto-checkin/blob/ae93742dead220c5584aa12e9443765f82e345ed/rainyun_auto.py) |
| [`shadowsky-signin.json`](./shadowsky-signin.json) | [shadowsky](https://www.shadowsky.xyz) | 只接受 JSON `msg` 的明确签到或流量回执；登录跳转和未知消息失败 | `cookie` | — |
| [`linuxsb-signin.json`](./linuxsb-signin.json) | [linux.sb](https://linux.sb) | 已签只读一次；待签须有本页 CSRF，提交一次后回查同一页。仍显示待签不算成功 | `cookie` | [上游页面标记与 POST 回执](https://github.com/qd-today/templates/blob/master/Linux_SB.har) |
| [`invitesfun-signin.json`](./invitesfun-signin.json) | [invites.fun](https://invites.fun) | 首页取得当前用户 ID 和 CSRF，普通 `POST /api/checkin` 后校验返回的本人用户资源。仅记录统计，不记录原始正文 | `cookie` | [站点插件接口](https://github.com/invites-fun/flarum-ext-checkin-with-history#api-routes) |
| [`hoyolab-genshin-signin.json`](./hoyolab-genshin-signin.json) | [HoYoLAB 原神国际服](https://act.hoyolab.com/ys/event/signin-sea-v3/index.html?act_id=e202102251931481) | 查今日状态；仅待签时提交，再回查。遇验证请到官方活动页手动处理。不涉及国服云原神的免费时长 | 本人 HoYoLAB 的 `cookie` | [活动前端](https://act.hoyolab.com/ys/event/signin-sea-v3/index.2921f9d330.js) |
| [`hoyolab-starrail-signin.json`](./hoyolab-starrail-signin.json) | [崩坏：星穹铁道 · HoYoLAB 国际服](https://act.hoyolab.com/bbs/event/signin/hkrpg/index.html?act_id=e202303301540311) | 未签时提交本游戏的 `POST /event/luna/hkrpg/os/sign`，再回查本人今天已签 | 本人 HoYoLAB 的 `cookie` | [官方活动前端](https://act.hoyolab.com/bbs/event/signin/hkrpg/9d6a25b9f1.js) |
| [`hoyolab-zzz-signin.json`](./hoyolab-zzz-signin.json) | [绝区零 · HoYoLAB 国际服](https://act.hoyolab.com/bbs/event/signin/zzz/e202406031448091.html?act_id=e202406031448091) | 未签时提交本游戏的 `POST /event/luna/zzz/os/sign`，再回查本人今天已签 | 本人 HoYoLAB 的 `cookie` | [官方活动前端](https://act.hoyolab.com/bbs/event/signin/zzz/9d6a25b9f1.js) |
| [`fishpi-yesterday-reward.json`](./fishpi-yesterday-reward.json) | [摸鱼派](https://fishpi.cn/) | **每日奖励，不是签到**：已领不再提交；只领取服务器明确可领的昨日活跃积分。不会改变今日签到状态 | `access_token`（`activity.read`、`activity.write`） | [官方 API：昨日活跃度奖励](https://github.com/FishPiOffical/rhythm/blob/master/API.md#查询昨日活跃度奖励) |
| [`huayin-52cnp-signin.json`](./huayin-52cnp-signin.json) | [华印社区](https://www.52cnp.com/sign.php) | 校验本人登录态与同页 `formhash`；仅待签时执行 `k_misign` 签到并回查个人签到排名，最后汇总个人资料积分与印币 | `cookie` | [获取 Cookie](../web/docs/zh_CN/guide/how-to-use.md#获取-cookie) |
| [`cmcc-qwhd-wechat-signin.json`](./cmcc-qwhd-wechat-signin.json) | [中国移动微信签到 `1021122301`](https://wx.10086.cn/qwhdhub/qwhdmark/1021122301) | **严格限定微信渠道**（强制校验 `channel="wechat"`，禁填 App 渠道 Cookie）；仅待签时执行一次 `do/mark` 并回查 `todayMarked` | 本人微信端 `wx.10086.cn` 已授权 `cookie` | — |
| [`cmcc-starday-signin.json`](./cmcc-starday-signin.json) | [中国移动全球通星动日](https://qqt.cmicrwx.cn/2016tyjf/xhmqqthy) | **只做每日签到**（不抢购、不赠送）：首步核验合格全球通等级（`0/1/2/3/4/8`），仅待签时签到并回查日历确认无待签项 | 本人 `qqt.cmicrwx.cn` 活动域已授权 `cookie` | — |
| [`cmcc-wednesday-streak.json`](./cmcc-wednesday-streak.json) | [中国移动周三充值日](https://wx.10086.cn/hlwyxhdhub/wedrecharge/) | 连续 7 日打卡：仅自动完成纯打卡/浏览任务（`ljdk2/4/6/7`、`llym`）并回查 `isTodaySign=1`；遇第 3 天邀请 `yqyh` 或第 5 天充值 `czhf` 安全停止提示手工完成 | 本人 `wx.10086.cn` 活动域已授权 `cookie` | — |
| [`aliyundrive-signin.json`](./aliyundrive-signin.json) | [阿里云盘](https://www.alipan.com/) | 用 `refresh_token` 换取短期 `access_token`（并自动轮换保存新 `refresh_token`）；仅存在未领当日奖励时调用领奖接口并回查确认 | `refresh_token` | [Sitoi/dailycheckin](https://github.com/Sitoi/dailycheckin/blob/main/dailycheckin/aliyundrive/main.py) |
| [`quark-pan-signin.json`](./quark-pan-signin.json) | [夸克网盘](https://pan.quark.cn/) | 先查 `cap_sign.sign_daily`（已签零写请求）；未签提交容量签到并回查确认，输出本次获赠容量（MB）与连签进度 | `cookie` | [Cp0204/quark-auto-save](https://github.com/Cp0204/quark-auto-save/blob/main/quark_auto_save.py) |
| [`wps-signin.json`](./wps-signin.json) | [WPS 会员](https://vip.wps.cn/) | 先查 `get_data` 今日 `is_sign`（已签零写请求）；未签提交免验证签到并回查确认，遇人机验证直接阻断停止 | `cookie` | [Wenmoux/checkbox](https://github.com/Wenmoux/checkbox/blob/master/scripts/wps.js) |
| [`juejin-signin.json`](./juejin-signin.json) | [稀土掘金](https://juejin.cn/) | 先查 `get_today_status`（已签零写请求），未签提交并回查；再核验 `free_count>0` 时仅执行 1 次免费抽奖并回查清零，最后汇总矿石 | `cookie` | [Wenmoux/checkbox](https://github.com/Wenmoux/checkbox/blob/master/scripts/juejin.js) |
| [`bilibili-live-manga-signin.json`](./bilibili-live-manga-signin.json) | [哔哩哔哩（直播 & 漫画）](https://www.bilibili.com/) | 首步经 `nav` 校验登录态；直播与漫画各自先查当日状态，仅未签分支提交并在写后回查 `status=1` | `cookie` | [Sitoi/dailycheckin](https://github.com/Sitoi/dailycheckin/blob/main/dailycheckin/bilibili/main.py) |
| [`smzdm-signin.json`](./smzdm-signin.json) | [什么值得买](https://www.smzdm.com/) | 内置 `\| md5 \| upper` 字典序参数加盐动态签名；先查 `has_checkin`（已签零写请求），未签提交 Android 协议签到并回查确认 | 含 `sess` 的 `cookie`（可选 `sk`） | [hex-ci/smzdm_script](https://github.com/hex-ci/smzdm_script) |
| [`tieba-client-signin.json`](./tieba-client-signin.json) | [百度贴吧](https://tieba.baidu.com/) | 校验 `BDUSS` 并取 `tbs`，拉取关注吧列表仅对 `is_sign=0` 贴吧计算 `tiebaclient!!!` MD5 签名逐吧签到，随后回查确认清零 | 含 `BDUSS` 的 `cookie` | [Sitoi/dailycheckin](https://github.com/Sitoi/dailycheckin/blob/main/dailycheckin/tieba/main.py) |
| [`kurobbs-signin.json`](./kurobbs-signin.json) | [库街区（鸣潮/战双）](https://www.kurobbs.com/) | 先查库洛币与社区「用户签到」任务 `completeTimes`（已签零写请求）并回查；若同时填写 `role_id` 与 `user_id`，还将串联游戏角色 `initSignInV2`/`signIn/v2` 签到与回查 | `token`（可选 `role_id`、`user_id`、`game_id`、`server_id`） | [TomyJan/Kuro-API-Collection](https://github.com/TomyJan/Kuro-API-Collection) |
| [`jlc-signin.json`](./jlc-signin.json) | [嘉立创](https://m.jlc.com/) | 先查 `haveSignIn`（已签零写请求）；未签提交每日领金豆签到并回查确认，最后查询金豆余额 | `access_token` `secret_key` | [sudojia/AutoTaskScript](https://github.com/sudojia/AutoTaskScript) |
| [`newapi-token-signin.json`](./newapi-token-signin.json) | New-API / One-API 通用 | 免密 `Bearer` Token + `New-API-User`，强制 HTTPS `base_url`；先查 `checked_in_today`，未签提交并回查后读取余额 | `base_url` `access_token` `user_id` | [QuantumNous/new-api](https://github.com/QuantumNous/new-api/blob/main/controller/checkin.go) |
| [`sspanel-uim-signin.json`](./sspanel-uim-signin.json) | SSPanel-UIM 通用面板 | 强制 HTTPS `base_url`；先查 `/user` 签到状态（已签零写请求），仅存在可点击 `checkin` 按钮时提交并回查确认 | `base_url` `cookie` | [Anankke/SSPanel-Uim](https://github.com/Anankke/SSPanel-Uim) |
| [`discuz-paulsign-signin.json`](./discuz-paulsign-signin.json) | Discuz! `dsu_paulsign` 通用 | 强制 HTTPS `base_url`；核验本人登录态与同页 `formhash`，仅待签提交心情表单并回查确认 | `base_url` `cookie`（可选 `qdxq`、`todaysay`） | [获取 Cookie](../web/docs/zh_CN/guide/how-to-use.md#获取-cookie) |
| [`discuz-zqlj-signin.json`](./discuz-zqlj-signin.json) | Discuz! `zqlj_sign` 通用（如飞牛社区） | 强制 HTTPS `base_url`；核验本人登录态与同页 `sign` 参数，仅待打卡时提交并回查确认「今日已打卡」 | `base_url` `cookie` | [获取 Cookie](../web/docs/zh_CN/guide/how-to-use.md#获取-cookie) |
| [`xiuno-sgsign-signin.json`](./xiuno-sgsign-signin.json) | XiunoBBS `sg_sign` 通用 | 强制 HTTPS `base_url`；先查 `/sg_sign.htm` 登录态与状态，仅待签时发起 AJAX 签到并回查确认 | `base_url` `cookie` | [获取 Cookie](../web/docs/zh_CN/guide/how-to-use.md#获取-cookie) |
| [`pcbeta-signin.json`](./pcbeta-signin.json) | [远景论坛](https://i.pcbeta.com/home.php?mod=task) | 对齐内置 `signin_pcbeta` 规范：先查新任务列表，已签则只读核验已完成列表北京时间当日回执；待签先访详情再申领/领奖，并在已完成列表校验同任务 ID 当日完成时间与 PB 币奖励 | `cookie` | [内置回执规范](../libs/signin_pcbeta.py) |
| [`nexusphp-pt-signin.json`](./nexusphp-pt-signin.json) | NexusPHP 通用 PT 站 | 强制 HTTPS `base_url`；请求 `/attendance.php` 严格拦截 `login.php` 与验证盾页，提取魔力值与连签天数并在首次签到后回查确认落库 | `base_url` `cookie` | [xiaomlove/nexusphp](https://github.com/xiaomlove/nexusphp) |
| [`wp-zibll-signin.json`](./wp-zibll-signin.json) | WordPress 子比主题（Zibll）通用 | 强制 HTTPS `base_url`；先读首页核验登录态与可选 nonce（已签零写请求），待签提交 `admin-ajax.php` `action=user_checkin` 并回查首页确认 | `base_url` `cookie` | [Zibll 子比主题](https://www.zibll.com/) |
| [`flarum-generic-signin.json`](./flarum-generic-signin.json) | Flarum `flarum-ext-checkin` 通用 | 强制 HTTPS `base_url`；首页取本人 UID 与 CSRF，先查 `/api/users/{uid}` 的 `canCheckin`（已签零写请求），待签以 `X-HTTP-Method-Override: PATCH` 提交并回查 `canCheckin=false` | `base_url` `cookie` | [Ziiven/flarum-daily-check-in](https://github.com/Ziiven/flarum-daily-check-in) |
| [`skland-signin.json`](./skland-signin.json) | [森空岛（明日方舟）](https://www.skland.com/) | 使用内置 `\| hmac_sha256` + `\| md5` 链式过滤器原生计算官方 `sign` 请求头；换票并先查当日日历（已签零写请求），未签提交签到并回查确认 | `token`（可选 `uid`） | [ArkMowers/arknights-mower](https://github.com/ArkMowers/arknights-mower/blob/master/arknights_mower/utils/skland.py) |
| [`sf-express-signin.json`](./sf-express-signin.json) | [顺丰速运会员](https://mcs-mimp-web.sf-express.com/) | 使用内置 `\| md5` 计算 `MCS-MIMP-CORE` 签名头；先查积分与签到态，未签提交并回查 `hasFinishSign=1`，最后查询可用丰蜜余额（零邀请注入） | `cookie` | [chavyleung/scripts](https://github.com/chavyleung/scripts) |
| [`cmcc-lingxi-chat.json`](./cmcc-lingxi-chat.json) | [中国移动灵犀](https://h.app.coc.10086.cn/lingxi/) | **SSE 流式活跃对话**：先经 `getUserAgreementStatus` 校验本人 `authCode` 有效，再发送单轮轻量问候并校验 `text/event-stream` 非空回复帧 | `authCode`（可选 `prompt`） | [SSE 解析实现](../libs/fetcher_rules.py) |

> [编辑模板和创建定时任务](../web/docs/zh_CN/guide/how-to-use.md)。遇到人机验证，请在站点手动完成。站点未返回可识别的本人回执时不算成功；累计积分、天数和流量不能单独证明本次奖励到账。

**如何读回执。** HTTP 200 只表示请求收到响应。GLaDOS 需要 `code=0` 配合领取积分的回执；`code=1` 配合明确的重复标志或文案只算已签，`-2` 表示无权限。雨云签到接口的成功业务码是 `200`，不同于 HTTP 状态；[历史 API Key 实现](https://github.com/Silverteal/rainyun-checkin/blob/97cdd55b5455f4c74681ec368cd4dc8c40c3ed98/main.py) 把 `30011` 归入重复而非新增积分。本模板还要求明确的已签到或任务已完成文案；回环测试里的 `30011` 不证明真实账户已签到。积分资料来自[官方文档](https://api.rainyun.com/openapi.json)列出的 `GET /user/`。若站点改为验证码或交互登录，请在官方页面完成，不要把验证失败当作重复签到。

同一执行器也会检查其他模板的外部响应：即使模板断言命中，401、签到请求被导向登录页、明确的顶号或会话撤销提示仍算凭据失效。这不替代各站点的业务成功断言。

使用 `json:` 匹配范围的模板需要本仓支持该功能的版本。它读取指定 JSON 字段，不会把历史记录里的 `true` 或字符串 `"true"` 当作今天已签。星穹铁道、绝区零是两个独立活动，各建一个任务；两者都不补签、不抽奖、不调用领奖接口。提交结果不明时先到对应活动页确认，不要连续试跑。

摸鱼派填本人授权的 V3 访问令牌原值，不带 `Bearer ` 前缀，也不要填老版 `apiKey`。领取请求使用服务端返回的奖励日期；无资格、日期已变或需要验证时停止，不换键重试。

## 运营商与汽车 App：哪些能导入

**已清理的只读占位模板：**早期的移动云盘只读日历模板与摸鱼派只读状态模板均已移除。移动云盘[官方 H5 请求处理](https://img.mcloud.139.com/portal/mobilecloud/public/js/139newsignin~National_zero2025~newsignin~promotion~test.ef22aeb8.js)在签到写入接口上强制绑定私有设备风控校验，纯协议无法完成可验证的真签到；摸鱼派则仅保留实际触发积分领取的 `fishpi-yesterday-reward.json`。仓库升级不会自动删改已导入数据库的旧任务，若曾导入过旧只读模板请手动停用。

原联通营业厅和移动云盘的两份自动领取草稿已撤下：旧 H5 返回页面或 HTTP 200 不能证明签到。仓库升级**不会删除已经导入数据库的旧任务**；若先前建过，请停用相应旧任务。天翼云盘与中国电信营业厅是不同产品；[天翼云盘服务协议](https://cloud.189.cn/web/static/licence/service_agreement.html)第 2.6 条限制未经授权的第三方工具，不把历史容量签到脚本改作当前营业厅金豆模板。

中国移动营业厅“签到有礼”的[官方入口](https://wx.10086.cn/qwhdhub/qwhdmark/1021122301)未登录访问会转到 App 唤起页；本仓内置的四款中国移动纯协议模板（微信渠道签到 `1021122301`、全球通星动日签到、周三充值日连续打卡以及灵犀定时对话活跃 `cmcc-lingxi-chat.json`）**仅接收用户在官方微信、App 或活动页面完成首次短信/微信授权后的对应活动域会话 `cookie` 或 `authCode`**，严格遵守以下边界：**不代发短信验证码、不跨渠道混用 App/微信 Cookie、不调用邀请 `constId` 或自动发起支付、也不运行重型前端 WASM 风控脚本（如会员权益大转盘 `wheel_bg.wasm`）**；每次写操作后均强制回查当日业务状态（灵犀则经 `getUserAgreementStatus` 预检并断言 `text/event-stream` 有效回复帧）。中国电信的[商店介绍](https://sj.qq.com/appdetail/com.ct.client)提到“签到赢金豆”，并非账户回执。联通[官方签到页的状态逻辑](https://img.client.10010.com/SigininApp/js/chunk-835e4394.c7a592a0.js)在业务码 `0000` 下区分 `todayIsSignIn` 的 `y` / `n`，请求携带客户端设备参数，错误分支也会修改页面展示状态。不要用旧模板的 `todaySigned`、页面文字或 HTTP 200 替代当日业务回执。

**App Studio → APK 签到模板（实验版）** 已收录比亚迪汽车、网易云音乐和大众点评。管理员配置 `QD_APK_ALLOWED_SHA256` 和 `QD_APK_ARTIFACT_DIR`，上传对应安装包后，在手动操作前点击“试跑并保存”。试跑会实际点击签到，只有末步出现新的精确回执才保存私有模板。Worker 重装后重新定位控件并核对保存时的回执。登录态会随卸载清除，需要登录的版本会停止。

`apk/signin.json` 由 App Studio 自动加载。控件依据公开项目整理，当前版本控件及候选回执仍待各 App 实测。[比亚迪控件来源](https://github.com/Icathian-Rain/ai_byd_sign) · [网易云音乐和大众点评路径来源](https://github.com/gweesin/appScript-autojs/blob/HEAD/main.js)

对于没有可靠业务回执的 App，不提供“点击即成功”的宏。若活动允许自动化，可在自己的测试环境保留一次成功、一次同日已签及一次登录失效的**脱敏**样例（版本、活动名、方法、域名和路径、状态、业务码及回执字段）；不要提供 Cookie、Token、手机号、验证码、车架号、设备标识或完整 HAR。专机宏每次重新安装，不会继承个人手机上的登录态。见[设备使用条件](../services/apk-sandbox/README.md)。

**账号续期与隔离：**App Studio 新保存的模板保留签到、刷新、重登阶段。只有任务所有者在任务设置中显式允许才会自动重登；对只允许一台设备在线的网站，保留默认关闭。明确包含登录请求的旧账号密码模板也可能需要该授权。旧模板若已经丢失认证阶段，请用保留的原始 HAR 重新合成并保存。同一站点有多个账号时，将浏览器同步绑定到对应任务，不要把不同账号放入同一账户组。

## 凭据安全说明（重要）

- **模板内不得写死真实凭据。** 仓库里的模板只包含 `{{username}}` / `{{password}}` / `{{cookie}}` 等占位符（变量），真实账号、密码、Cookie、token 都由你在 QD 变量面板填入，QD 会按账号加密存储。请勿把填好凭据的模板/任务导出分享。
- **账号密码型模板**通过 HTTPS 向对应站点提交原始密码：传输有 TLS 加密，但接收站点能读取密码。边界 AI 和哈基米 API 的账号、密码直接填原值，包含引号或反斜杠时也不要自行转义。
- **优先使用站点支持的凭据。** 网页会话 token 和开放 API Key 不一定通用；只在签到接口明确接受该凭据时才改用直填方案。过期后在站点重新授权，再更新任务变量。
- **Cookie 同样敏感。** Cookie 型模板（NodeSeek、恩山）填入的是登录态 Cookie，等价于账号登录凭证，请妥善保管、勿外泄。

## 与官方模板仓库的关系

本目录的 `.json` 是**仓库内置的开箱示例**，与线上「公共模板订阅」是两条通路：

新增前请同时查本目录和[默认订阅索引](https://github.com/qd-today/templates/blob/master/tpls_history.json)，按别名、请求域名、活动 ID 和实际操作排重。例如 **V2EX 每日登录奖励**和 **DeepFlood 签到**可直接从公共订阅获取，不再造一套内置副本。订阅里的「云原神」查询国服云游戏时长，与 HoYoLAB 原神国际服的每日活动不同。

| 通路 | 来源 | 加载方式 |
| --- | --- | --- |
| 开箱示例 | `templates/*.json`（本目录） | 手动上传到模板编辑器，按顺序编辑和试跑各步请求 |
| 公共订阅 | [qd-today/templates](https://github.com/qd-today/templates) 的 `tpls_history.json` + `.har` | 管理端订阅仓库 → `pubtpl` 表 → `/har/edit?reponame=&name=` 把 `content`(base64 QD 数组) 注入 `HARDATA` → 同样走 `tpl2har` |

官方 `.har` 文件多数已是 **QD 步骤数组**（`[{request, rule}, ...]`），不是浏览器 HAR 的 `log.entries`。运行时**不需要**把官方仓做成 git submodule，也不必拷进本目录；默认订阅 URL 已是 `https://github.com/qd-today/templates`（见 `db/db_converter.py`）。
