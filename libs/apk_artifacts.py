"""Content-addressed, operator-enabled local APK replay. No session keys are archived."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import secrets
import shutil
import tempfile
from pathlib import Path


def _artifact_path(digest: str, kind: str) -> Path | None:
    root = os.environ.get("QD_APK_ARTIFACT_DIR", "").strip()
    if not root:
        return None
    if not re.fullmatch("[a-f0-9]{64}", digest) or kind not in ("apk", "apks", "xapk"):
        raise ValueError("无效的安装包标识")
    return Path(root) / f"{digest}.{kind}"


def retain_approved_package(source: Path, meta: dict) -> bool:
    """Called only after the device driver has admitted and launched this exact file."""
    dest = _artifact_path(meta["sha256"], meta["bundle_kind"])
    if dest is None:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not dest.is_file():
        fd, name = tempfile.mkstemp(dir=dest.parent)
        tmp = Path(name)
        try:
            with os.fdopen(fd, "wb") as out, source.open("rb") as inp:
                shutil.copyfileobj(inp, out, 1024 * 1024)
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)
    return True


async def replay_approved_package(macro: dict, env: dict | None) -> dict:
    from libs.apk_device import get_device
    from libs.apk_workbench import APK_MACRO_MAX_STEPS, validate_ui_action

    ref = macro["device_apk"]
    path = _artifact_path(ref["sha256"], ref["bundle_kind"])
    expected = ref.get("expected_text")
    if ref["sha256"] != os.getenv("QD_APK_ALLOWED_SHA256", "").strip().lower():
        raise ValueError("设备授权的安装包摘要已改变，不能运行此宏")
    if path is None or not path.is_file():
        raise RuntimeError("缺少供回放的已批准安装包")
    if not isinstance(expected, str) or not 1 <= len(expected.strip()) <= 80:
        raise ValueError("缺少终态回执文本")
    if not 0 < len(macro.get("steps") or []) <= APK_MACRO_MAX_STEPS:
        raise ValueError("无效的回放动作数")
    steps = [validate_ui_action(s) for s in macro["steps"]]
    sid = secrets.token_urlsafe(18)
    dev = get_device()
    await dev.install(sid, path, path.name)
    try:
        if "preset" in ref:
            await dev.preset(sid, ref["preset"], expected)
        else:
            if await dev.confirm(sid, expected):
                raise RuntimeError("执行前已有相同文本，不能确认本次操作产生回执")
            for index, step in enumerate(steps):
                if index:
                    # Preserve short recorded pauses without replaying long periods of user inactivity.
                    delay = min(step["ts"] - steps[index - 1]["ts"], 5.0)
                    if delay > 0:
                        await asyncio.sleep(delay)
                await dev.action(sid, step)
        for attempt in range(3):
            if await dev.confirm(sid, expected):
                frame = await dev.frame(sid)
                return {
                    **(env or {}),
                    "variables": {
                        **((env or {}).get("variables") or {}),
                        "__log__": "设备回放完成，已核对指定终态文本",
                        "__screenshot_sha256__": hashlib.sha256(frame).hexdigest(),
                    },
                }
            if attempt < 2:
                await asyncio.sleep(0.5)
        raise RuntimeError("设备未显示指定终态文本，本次回放不算成功")
    finally:
        await dev.close(sid)
