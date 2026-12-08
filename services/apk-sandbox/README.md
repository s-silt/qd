# App Studio 调试设备

Compose 启动 Redroid、设备出口防火墙和显式 HTTP 代理。在支持 Android Binder 的 Linux 主机上运行。Redroid 使用自己的 init，防火墙先在共享网络命名空间内生效，设备随后启动。[Redroid 部署说明](https://github.com/remote-android/redroid-doc)

### 采集调试包的请求元数据

1. 把自有调试服务的完整 HTTPS 路径填入环境变量 `QD_CAPTURE_URLS`。多个路径用逗号分隔，省略查询参数。例如 `https://debug.example.org/status`。空列表拒绝所有目标。
2. 在仓库根目录运行 `docker compose -p qd-apk -f docker-compose.apk.yml up -d --build`。用 `docker compose -p qd-apk -f docker-compose.apk.yml ps` 查看容器健康状态。运行时会在 `config/apk-sandbox/status.json` 写入实际的 Android 启动状态、代理和防火墙探测结果。
3. 使用已获授权的调试 APK。HTTPS 测试通过该应用的 `debug-overrides` 信任调试 CA。代理的公开证书位于网关的 `/home/mitmproxy/.mitmproxy/mitmproxy-ca-cert.cer`。启动后的 Redroid 已配置显式代理。在开发设备中运行目标操作。[Android 调试专用信任配置](https://developer.android.com/privacy-and-security/security-config#debug-overrides)
4. 网关只将已授权路径的请求元数据写到专用卷 `qd-apk-capture` 的 `qd-session.har`，最多保留最近 1,000 条，每次网关启动时重置。按下方配置将其只读挂给 QD 后可自动采集；手工导出用 `docker compose -p qd-apk -f docker-compose.apk.yml cp mitm-gateway:/home/mitmproxy/qd-capture/qd-session.har ./qd-device.har`。

上传本身不构成设备授权。管理员在运行 QD 之前固定单个**完整上传文件**的 SHA-256（APK、XAPK 或 APKS，不是证书摘要）。没有授权、设备离线、其他会话占用时不执行操作。不要使用真实账号、私人手机或第三方生产服务；应用须自带受授权的测试登录流程，驱动不修改证书校验，也不操作系统登录页、验证码或权限弹窗。

原生 ARM64 和 x86_64 设备都报告实际来宾 ABI。x86_64 的 ARM64 就绪状态取决于来宾报告的 native bridge 与 ARM64 ABI。可通过 `docker compose -p qd-apk -f docker-compose.apk.yml logs apk-egress` 查看宿主 binfmt 和来宾探测结果。

### 让 QD 访问设备（不发布 ADB 端口）

在受信任的专用 Linux VM 内使用 Redroid；Redroid 容器需要特权，不能与不受信工作负载共用宿主。业务容器不加入设备网络、不开特权、不挂载 Docker socket 或 `/dev`。守卫内的 ADB 服务仅监听共享 Unix socket，设备端的 5555 不映射到宿主。挂载此 socket 相当于持有整个测试设备的控制权，仅授权给 QD 后端。守卫检测 IPv4/IPv6 出口规则、真实开机状态及代理连通性；启动顺序不以尚未开机的 Android 作为防火墙先决条件。

运行 `docker compose -p qd-apk -f docker-compose.apk.yml up -d --build` 后，为现有 QD Compose 准备如下本地覆盖文件（例如 `compose.device.local.yml`）：

```yaml
services:
  qd:
    build:
      context: .
      args:
        INSTALL_APK_DEVICE: '1'
    environment:
      ADB_SERVER_SOCKET: localfilesystem:/run/qd-adb/server.sock
      QD_APK_ADB_SERIAL: 127.0.0.1:5555
      QD_APK_ALLOWED_SHA256: ${QD_APK_ALLOWED_SHA256:?set authorized archive SHA-256}
      QD_APK_GUARD_STATUS: /usr/src/app/config/apk-sandbox/status.json
      QD_APK_DEVICE_STATE_DIR: /usr/src/app/config/apk-device
      QD_CAPTURE_HAR_PATH: /run/qd-capture/qd-session.har
    volumes:
      - apk-adb:/run/qd-adb:ro
      - ./config/apk-sandbox:/usr/src/app/config/apk-sandbox:ro
      - apk-capture:/run/qd-capture:ro
volumes:
  apk-adb:
    external: true
    name: qd-apk-adb
  apk-capture:
    external: true
    name: qd-apk-capture
```

两个 Compose 项目使用不同的 `-p` 项目名以独立管理生命周期。以 `docker compose -p qd -f docker-compose.yml -f compose.device.local.yml up -d --build` 启动 QD（已有部署请沿用其项目名）。使用同一版 Debian adb 客户端/服务端及有权访问 socket 的服务 UID；不要把 socket 改成全局可写。通过 `docker compose -p qd -f docker-compose.yml -f compose.device.local.yml exec qd adb -s 127.0.0.1:5555 get-state` 检查真实连接。守卫文件和后端会话目录须位于受信本地磁盘且不能由上传者写入。

App Studio 会区分上传预检和设备启动：**安装包未通过预检**表示文件被拒绝，详细原因见页面日志；**隔离设备不可用**表示文件已通过结构预检，但未验证启动。后者请先检查专机开机状态、ADB 连接及上次会话清理，不要通过放宽 ZIP 限制或重传同一个包来处理。

**独立无网络模拟器：**管理员也可在专用无网络 VM 中预先启动单用户、已完成开机的临时 Android SDK 模拟器，以宿主防火墙拒绝其流量（包括访问宿主服务），手动建立 ADB transport，然后为同一主机的 QD 设置 `QD_APK_ADB_SERIAL`、`QD_APK_ALLOWED_SHA256`、`QD_APK_DEVICE_STATE_DIR`；不要设置 `QD_APK_GUARD_STATUS` 或指向其他服务的 `ADB_SERVER_SOCKET`。`QD_APK_ADB` / `QD_APK_AAPT` 可指定 adb、aapt 或 aapt2 的绝对路径。这些变量由服务管理员提供，不能从请求覆盖。驱动检查模拟器身份与包名；它不负责把联网的普通模拟器变为隔离环境。

每个设备只能由一个部署操作；同机各 QD 进程必须使用同一 serial 字符串和持久会话目录，不允许旁路安装包、添加 Android 用户或同时手动操作设备。驱动按实际来宾 ABI 选取同包的兼容原生 split，需要单一带 launcher Activity 的 base；不支持多个独立 APK 的商店交付全集或 OBB 旁加载。前台切换到其他包会终止会话。租约空闲五分钟后回收；断开时保留待清理记录并拒绝重用，QD 仍运行时重连自动重试，进程崩溃后下一次设备请求会回收过期记录。只有设备身份和已安装 APK 字节均匹配才卸载。不要删除状态文件以解除占用；对损坏状态、被替换设备或无法重连的设备，应销毁整个临时实例与其数据再重建。

部分应用用可切换图标的 `activity-alias` 作为桌面入口，`aapt dump badging` 可能不显示启动 Activity。此时驱动只接受主包清单中唯一明确启用且公开导出的桌面别名（同一个过滤器含 `MAIN` 和 `LAUNCHER`），再由 Android 在指定包内解析桌面启动请求，并核对实际前台是该别名或其目标。不会直接调用私有页面；缺少或无法确定入口时仍拒绝。

动作前检查当前应用的可访问 UI 树；树不可读或检测到登录、密码、验证码时不发送输入。业务回执只返回指定**完整文本**是否匹配前台应用的可见普通文本控件，编辑框、子串、正则均不能充当回执。自绘界面不可访问时不能据此断言业务成功；不使用 OCR 或后台数据代替。此回执只证明界面呈现了该文本，不等同于证明远程服务已完成操作。

**可选的宏回放工件目录：**只有管理员明确启用回放时才为 QD 设置 `QD_APK_ARTIFACT_DIR`，例如 `/usr/src/app/config/apk-artifacts`。将其放在持久的私有本地卷，限制为 QD 服务账户可写，禁止通过静态文件目录或其他容器公开；Web 和执行 Worker 应指向同一目录。已授权包按完整 SHA-256 命名保存，回放仍需当前设备与摘要授权。未启用时不要设置此变量。

### 在专用 Android 上复测

不需要第三方账号。在一次性 Linux 测试 VM 中安装 `aapt`、`android-framework-res`、`libsmali-java`、`apksigner`、JDK 及 Playwright Chromium。启动专用模拟器并配置前述 ADB 环境变量、安装 QD 的 Python 测试依赖，然后运行：

```sh
sh tests/fixtures/build_studio_apk.sh /tmp/qd-fixture.apk
export QD_STUDIO_LIVE_APK=/tmp/qd-fixture.apk
export QD_APK_ALLOWED_SHA256=$(sha256sum "$QD_STUDIO_LIVE_APK" | cut -d' ' -f1)
python -m pytest -q -s tests/test_studio_device_live.py
```

测试包没有网络权限。测试用 Chromium 上传超过 100 MiB 的签名包，点击设备按钮、拒绝错误文本、保存正确回执、关闭卸载，然后用临时数据库中的 Worker 任务重新安装并回放。未显式设置测试包时不会触碰 Android 设备。
