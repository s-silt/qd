"""Compliant host architecture probe & Split-APK ADB install command builder."""

from __future__ import annotations

import json
import os
import platform
from pathlib import Path
import socket
import subprocess
import time
import sys
from typing import Any, Dict, List, Optional, Sequence


def _normalize_arch(raw: Optional[str]) -> str:
    val = (raw or platform.machine() or "").strip().lower()
    if val in ("aarch64", "arm64", "armv8", "armv8l"):
        return "aarch64"
    if val in ("x86_64", "amd64", "x64"):
        return "x86_64"
    return val or "unknown"


def detect_host_arch_plan(
    machine: Optional[str] = None,
    has_arm64_binfmt: Optional[bool] = None,
) -> Dict[str, Any]:
    """Detect host CPU arch and whether native ARM64 or translation bridge is ready."""
    arch = _normalize_arch(machine)
    if arch == "aarch64":
        return {
            "host_arch": "aarch64",
            "execution_mode": "native_arm64",
            "requires_translation": False,
            "arm64_ready": True,
        }
    if arch == "x86_64":
        if has_arm64_binfmt is None:
            try:
                has_arm64_binfmt = "enabled" in Path("/proc/sys/fs/binfmt_misc/qemu-aarch64").read_text().splitlines()
            except OSError:
                has_arm64_binfmt = False
        return {
            "host_arch": "x86_64",
            "execution_mode": "ndk_translation_bridge",
            "requires_translation": True,
            "arm64_ready": bool(has_arm64_binfmt),
        }
    return {
        "host_arch": arch,
        "execution_mode": "unsupported_arch",
        "requires_translation": False,
        "arm64_ready": False,
    }


def build_adb_install_cmd(apk_paths: Sequence[str]) -> List[str]:
    """Build single or Split-APK adb install command safely without shell interpolation."""
    clean: List[str] = []
    for item in apk_paths:
        if not isinstance(item, str):
            raise ValueError("APK 路径必须为字符串")
        stripped = item.strip()
        if not stripped or not stripped.lower().endswith(".apk"):
            raise ValueError(f"非法 APK 安装项: {item!r}")
        if "\x00" in stripped or ".." in stripped.replace("\\", "/").split("/"):
            raise ValueError(f"APK 路径包含非法片段: {item!r}")
        clean.append(stripped)
    if not clean:
        raise ValueError("至少需要一个 .apk 安装路径")
    if len(clean) == 1:
        return ["adb", "install", "-r", clean[0]]
    return ["adb", "install-multiple", "-r", *clean]


def _probe(*command: str) -> str:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=2, check=True)
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def device_status():
    serial = "127.0.0.1:5555"
    _probe("adb", "connect", serial)
    def prop(name):
        return _probe("adb", "-s", serial, "shell", "getprop", name)

    booted = prop("sys.boot_completed") == "1"
    plan = detect_host_arch_plan()
    abis = prop("ro.product.cpu.abilist").split(",") if booted else []
    bridge = prop("ro.dalvik.vm.native.bridge") if booted and plan["requires_translation"] else ""
    proxy_ready = False
    try:
        with socket.create_connection(("172.28.0.10", 8080), timeout=1):
            proxy_ready = True
    except OSError:
        pass
    try:
        guarded = subprocess.run(["/opt/qd/egress_firewall.sh", "--check"],
                                 capture_output=True, timeout=3).returncode == 0
    except (OSError, subprocess.SubprocessError):
        guarded = False
    return {"checked_at": time.time(), "android_booted": booted, "proxy_ready": proxy_ready,
            "egress_ready": guarded, "host_arch": plan["host_arch"], "native_bridge": bridge, "abis": abis,
            "arm64_ready": booted and "arm64-v8a" in abis and
            (plan["host_arch"] == "aarch64" or bridge not in ("", "0"))}


def main(argv: Sequence[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if args == ["--healthcheck"]:
        state = device_status()
        print(json.dumps(state))
        return 0 if all(state[k] for k in ("android_booted", "proxy_ready", "egress_ready")) else 1
    if len(args) == 2 and args[0] == "--monitor":
        path = Path(args[1])
        pending = path.with_suffix(".tmp")
        previous = None
        while True:
            state = device_status()
            pending.write_text(json.dumps(state), encoding="utf-8")
            os.replace(pending, path)
            flags = {k: v for k, v in state.items() if k != "checked_at"}
            if flags != previous:
                print(json.dumps(flags), flush=True)
                previous = flags
            time.sleep(5)
    print(json.dumps(detect_host_arch_plan(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
