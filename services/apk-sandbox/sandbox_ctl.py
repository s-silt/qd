"""Compliant host architecture probe & Split-APK ADB install command builder."""

from __future__ import annotations

import json
import os
import platform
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
            has_arm64_binfmt = (
                os.path.exists("/proc/sys/fs/binfmt_misc/qemu-aarch64")
                or os.getenv("REDROID_NDK_TRANSLATION", "") == "1"
            )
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


def main(argv: Sequence[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if "--healthcheck" in args:
        plan = detect_host_arch_plan()
        print(json.dumps(plan, ensure_ascii=False))
        return 0
    print(json.dumps(detect_host_arch_plan(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
