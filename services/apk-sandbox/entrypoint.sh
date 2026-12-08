#!/bin/sh
set -eu

case "$(uname -m)" in
    aarch64|arm64) echo "Android sandbox: native ARM64" ;;
    x86_64|amd64)
        echo "Android sandbox: x86_64; checking guest native bridge and advertised ARM ABI after boot"
        if grep -qs '^enabled' /proc/sys/fs/binfmt_misc/qemu-aarch64; then
            echo "Host qemu-aarch64 binfmt is enabled"
        else
            echo "Host qemu-aarch64 binfmt is absent; guest ABI support is probed independently"
        fi
        ;;
    *) echo "Unsupported Android host architecture: $(uname -m)" >&2; exit 1 ;;
esac
/opt/qd/egress_firewall.sh
umask 077
rm -f /run/qd-adb/server.sock
adb -L "$ADB_SERVER_SOCKET" start-server
exec python /opt/qd/sandbox_ctl.py --monitor /status/status.json
