# QD Compliant APK Capture Sandbox Sidecar

Optional Docker Compose sidecar for observing traffic and replaying UI macros for **authorized, debuggable** Android builds (`network_security_config` configured to trust user/debug CAs).

## Architecture & Split APKs
- `sandbox_ctl.py`: Detects `aarch64` native execution vs `x86_64` `binfmt_misc` / `REDROID_NDK_TRANSLATION` translation readiness, and builds safe `adb install` / `adb install-multiple` commands for `.apk`, `.apks`, and `.xapk` split bundles.
- `egress_firewall.sh`: Enforces pre-routing SSRF blocks (`127.0.0.0/8`, RFC1918, `169.254.0.0/16`, `100.64.0.0/10`, IPv6 ULA/link-local) before rejecting `UDP/443` (clean RFC fallback from HTTP/3 to TCP HTTP/2) and forwarding public TCP `80/443` traffic to `mitm-gateway`.

## Security Boundaries
- Strict egress guard (`mitm_addon.py`, `egress_firewall.sh`, and `libs/apk_workbench.py`) blocks `localhost`, private RFC 1918 networks, link-local, and cloud metadata (`169.254.169.254`) targets.
- Intentionally omits `/system` & `/apex/com.android.conscrypt` CA injection, Frida/native SSL-pinning bypass, `--ssl-insecure`, TLS JA3 impersonation, and retail device fingerprint spoofing.

## Run
```bash
docker compose -f docker-compose.apk.yml up -d
```
