# App Studio 调试设备

Compose 启动 Redroid、设备出口防火墙和显式 HTTP 代理。在支持 Android Binder 的 Linux 主机上运行。Redroid 使用自己的 init，防火墙先在共享网络命名空间内生效，设备随后启动。[Redroid 部署说明](https://github.com/remote-android/redroid-doc)

### 采集调试包的请求元数据

1. 把自有调试服务的完整 HTTPS 路径填入环境变量 `QD_CAPTURE_URLS`。多个路径用逗号分隔，省略查询参数。例如 `https://debug.example.org/status`。空列表拒绝所有目标。
2. 在仓库根目录运行 `docker compose -f docker-compose.apk.yml up -d --build`。用 `docker compose -f docker-compose.apk.yml ps` 查看容器健康状态。运行时会在 `config/apk-sandbox/status.json` 写入实际的 Android 启动状态、代理和防火墙探测结果。
3. 使用已获授权的调试 APK。HTTPS 测试通过该应用的 `debug-overrides` 信任调试 CA。代理的公开证书位于网关的 `/home/mitmproxy/.mitmproxy/mitmproxy-ca-cert.cer`。启动后的 Redroid 已配置显式代理。在开发设备中运行目标操作。[Android 调试专用信任配置](https://developer.android.com/privacy-and-security/security-config#debug-overrides)
4. 在仓库根目录执行 `docker compose -f docker-compose.apk.yml cp mitm-gateway:/tmp/qd-session.har ./qd-device.har`。在 App Studio 选择「上传 APK / HAR」导入该文件。每条记录对应一次实际 HTTP 响应，保存配置的路径、方法、状态和时间。采集文件保留最近 1,000 条，每次网关启动时重置。

上传 APK 用于检查包的元数据。设备在线时，新会话等待实际流量。离线时返回 HTTP 503 和 `sandbox_offline`。演示数据由「加载示例 App」单独提供。

原生 ARM64 和 x86_64 设备都报告实际来宾 ABI。x86_64 的 ARM64 就绪状态取决于来宾报告的 native bridge 与 ARM64 ABI。可通过 `docker compose -f docker-compose.apk.yml logs apk-egress` 查看宿主 binfmt 和来宾探测结果。
