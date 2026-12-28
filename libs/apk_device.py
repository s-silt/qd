"""Exclusive, hash-pinned Android test-device driver. No discovery or USB fallback."""

import asyncio
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import struct
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path


class DeviceError(Exception):
    def __init__(self, code, status, message):
        self.code, self.status = code, status
        super().__init__(message)


def _offline():
    return DeviceError("sandbox_offline", 503, "隔离设备未配置、未就绪或清理未完成")


def _denied():
    return DeviceError("device_denied", 403, "当前操作或安装包未经授权")


def _bad():
    return DeviceError("device_mismatch", 422, "安装包、设备前台状态或操作参数不匹配")


def _busy():
    return DeviceError("device_busy", 409, "隔离设备正在使用")


_PKG = r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+"
_CLS = r"[A-Za-z_.][A-Za-z0-9_.$]*"
# Keep the standalone device worker independent of web/database dependencies.
_MAX_UPLOAD = 512 << 20
_MAX_EXPANDED = 1536 << 20
_MAX_ENTRIES = 20000


_LAUNCH_ACTION = "android.intent.action.MAIN"
_LAUNCH_CATEGORY = "android.intent.category.LAUNCHER"
_ALIAS_CHILDREN = {
    "manifest": ("application",),
    "application": ("activity-alias",),
    "activity-alias": ("intent-filter",),
    "intent-filter": ("action", "category"),
}
_ANDROID_ATTRS = {
    "name": "0x01010003",
    "enabled": "0x0101000e",
    "exported": "0x01010010",
    "targetActivity": "0x01010202",
}
_DUMP_ATTR = re.compile(r"A: (?:android:|http://schemas\.android\.com/apk/res/android:)(\w+)\((0x[0-9a-f]+)\)=(.*)")
_TRUE_ATTR = ("true", "(type 0x12)0xffffffff", "(type 0x12)0x1")


def _class_name(pkg, name):
    if name.startswith("."):
        return pkg + name
    return name if "." in name else pkg + "." + name


def _public_launcher_alias(text, pkg):
    """aapt/aapt2 badging may omit launcher aliases. Read only their manifest subtree."""
    root = ET.Element("manifest")
    stack = []
    for line in text.splitlines():
        entry = line.lstrip(" ")
        if entry.startswith("E: "):
            depth = len(line) - len(entry)
            while stack and stack[-1][0] >= depth:
                stack.pop()
            tag = entry[3:].partition(" ")[0]
            parent = stack[-1][1] if stack else None
            node = root if not stack and tag == "manifest" else None
            if parent is not None and tag in _ALIAS_CHILDREN.get(parent.tag, ()):
                node = ET.SubElement(parent, tag)
            stack.append((depth, node))
        elif stack and stack[-1][1] is not None:
            attr = _DUMP_ATTR.fullmatch(entry)
            if attr and _ANDROID_ATTRS.get(attr[1]) == attr[2]:
                value = attr[3].partition(" (Raw:")[0]
                if attr[1] in ("name", "targetActivity"):
                    if len(value) < 3 or value[0] != '"' or value[-1] != '"':
                        continue
                    value = value[1:-1]
                stack[-1][1].set(attr[1], value)
    apps = root.findall("application")
    if len(apps) != 1 or apps[0].get("enabled", "true") not in _TRUE_ATTR:
        return None
    launcher = None
    for alias in apps[0]:
        name, target = alias.get("name", ""), alias.get("targetActivity", "")
        if (
            alias.get("exported") not in _TRUE_ATTR
            or alias.get("enabled", "true") not in _TRUE_ATTR
            or not re.fullmatch(_CLS, name)
            or not re.fullmatch(_CLS, target)
        ):
            continue
        if any(
            any(a.get("name") == _LAUNCH_ACTION for a in f.iterfind("action"))
            and any(c.get("name") == _LAUNCH_CATEGORY for c in f.iterfind("category"))
            for f in alias
        ):
            if launcher is not None:
                return None  # ambiguous icon; never choose an arbitrary component
            launcher = (_class_name(pkg, name), _class_name(pkg, target))
    return launcher


async def _base_launcher_alias(tool, path, pkg):
    for args in ((str(path), "AndroidManifest.xml"), ("--file", "AndroidManifest.xml", str(path))):
        rc, raw = await _run([tool, "dump", "xmltree", *args], timeout=10)
        if not rc:
            return _public_launcher_alias(raw.decode("utf-8", "replace"), pkg)
    return None


def _members(z):
    items = z.infolist()
    if len(items) > _MAX_ENTRIES or sum(i.file_size for i in items) > _MAX_EXPANDED:
        raise _bad()
    seen = set()
    for i in items:
        name = i.orig_filename
        if (
            name.startswith("/")
            or any(c in name for c in ("\\", ":", "\x00"))
            or any(p in (".", "..", "") for p in name.rstrip("/").split("/"))
            or name in seen
            or i.flag_bits & 1
            or i.compress_type not in (0, 8)
            or i.file_size > 1000 * max(i.compress_size, 1)
        ):
            raise _bad()
        seen.add(name)
    return items


def _prepare(source, root, suffix, pin):
    archive = root / "upload"
    digest = hashlib.sha256()
    size = 0
    with source.open("rb") as src, archive.open("xb") as dst:
        while chunk := src.read(1 << 20):
            size += len(chunk)
            if size > _MAX_UPLOAD:
                raise _bad()
            digest.update(chunk)
            dst.write(chunk)
    if digest.hexdigest() != pin:
        raise _denied()
    with zipfile.ZipFile(archive) as z:
        members = _members(z)
        if suffix == ".apk":
            paths = [root / "base.apk"]
        elif suffix in (".apks", ".xapk"):
            parts = [i for i in members if i.filename.lower().endswith(".apk")]
            if not 1 <= len(parts) <= 64:
                raise _bad()
            paths = []
            for n, part in enumerate(parts):
                path = root / f"{n}.apk"
                with z.open(part) as src, path.open("xb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                paths.append(path)
        else:
            raise _bad()
    if suffix == ".apk":
        archive.rename(paths[0])
    # The bundle container and each expanded split share the web preflight budget.
    total = 0 if suffix == ".apk" else sum(i.file_size for i in members)
    entries = 0 if suffix == ".apk" else len(members)
    result = []
    for path in paths:
        with zipfile.ZipFile(path) as z:
            items = _members(z)
            total += sum(i.file_size for i in items)
            entries += len(items)
            if total > _MAX_EXPANDED or entries > _MAX_ENTRIES or "AndroidManifest.xml" not in z.namelist():
                raise _bad()
            abis = {m[1] for i in items if (m := re.fullmatch(r"lib/([^/]+)/[^/]+\.so", i.filename))}
            result.append((path, abis))
    return result


def _digest(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


async def _run(args, timeout=8, limit=4 << 20, *, diagnostic=False, hash_output=False):
    p = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT if diagnostic else asyncio.subprocess.DEVNULL,
    )

    async def collect():
        stream = p.stdout
        assert stream is not None  # stdout=PIPE above
        if hash_output:
            digest = hashlib.sha256()
            append = digest.update

            def finish():
                return digest.hexdigest().encode()

        else:
            buffer = bytearray()
            append = buffer.extend

            def finish():
                return bytes(buffer)

        size = 0
        while chunk := await stream.read(65536):
            size += len(chunk)
            if size > limit:
                raise _bad()
            append(chunk)
        return await p.wait(), finish()

    try:
        return await asyncio.wait_for(collect(), timeout)
    finally:
        if p.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                p.kill()
            await p.communicate()


@contextlib.contextmanager
def _exclusive(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a+b") as file:
        try:
            if os.name == "nt":
                import msvcrt

                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise _busy() from None
        yield


class Device:
    def __init__(self):
        self.serial = os.getenv("QD_APK_ADB_SERIAL", "")
        self.pin = os.getenv("QD_APK_ALLOWED_SHA256", "").lower()
        self.adb = os.getenv("QD_APK_ADB", "adb")
        self.aapt = os.getenv("QD_APK_AAPT", "aapt")
        root = Path(os.getenv("QD_APK_DEVICE_STATE_DIR", "config/apk-device"))
        self.state = root / (hashlib.sha256(self.serial.encode()).hexdigest() + ".json")
        self.guard = os.getenv("QD_APK_GUARD_STATUS")
        self.watch = None

    async def _cmd(self, *args, timeout=8, limit=4 << 20):
        rc, data = await _run([self.adb, "-s", self.serial, *args], timeout, limit)
        if rc:
            raise _offline()
        return data

    async def _shell(self, *args):
        # On API 24 these commands start an app_process VM. They can be slow even after boot.
        timeout = 30 if args[0] in ("settings", "am", "pm", "input") else 8
        return (await self._cmd("shell", *args, timeout=timeout)).decode("utf-8", "replace").strip()

    async def _identity(self):
        # Serial selection alone is not sufficient: USB hardware is never eligible.
        emulator = await self._shell("getprop", "ro.kernel.qemu") == "1"
        if (
            not emulator
            and await self._shell("getprop", "ro.boot.qemu") != "1"
            and "redroid" not in (await self._shell("getprop", "ro.product.device")).lower()
        ):
            raise _denied()
        if await self._shell("getprop", "sys.boot_completed") != "1":
            raise _offline()
        identity = await self._shell("settings", "get", "secure", "android_id")
        if not re.fullmatch("[0-9a-fA-F]{16}", identity):
            raise _offline()
        return identity

    async def _exists(self, pkg):
        listing = await self._shell("cmd", "package", "list", "packages", "-u", "--user", "0", pkg)
        if any(not line.startswith("package:") for line in listing.splitlines()):
            raise _offline()
        return "package:" + pkg in listing.splitlines()

    def _load(self):
        try:
            return json.loads(self.state.read_text("utf-8"))
        except FileNotFoundError:
            return None

    def _save(self, data):
        tmp = self.state.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state)

    async def _cleanup(self, j):
        j["expires"] = 0
        await asyncio.to_thread(self._save, j)
        if await self._identity() != j["identity"]:
            raise _offline()
        pkg = j["package"]
        await self._shell("rm", "-f", "/data/local/tmp/qd-authorized-window.xml")
        if not re.fullmatch(_PKG, pkg):
            raise _offline()
        if await self._exists(pkg):
            paths = (await self._shell("pm", "path", pkg)).splitlines()
            if not paths or len(paths) != len(j["digests"]):
                raise _offline()
            installed = []
            for entry in paths:
                m = re.fullmatch(r"package:(/data/app/[A-Za-z0-9_./=~+\-]+\.apk)", entry)
                if not m:
                    raise _offline()
                # Older toybox builds lack sha256sum. Stream through ADB without
                # buffering the installed APK or trusting guest-side hash output.
                rc, digest = await _run(
                    [self.adb, "-s", self.serial, "exec-out", "cat", m[1]],
                    timeout=180,
                    limit=_MAX_EXPANDED,
                    hash_output=True,
                )
                if rc:
                    raise _offline()
                installed.append(digest.decode("ascii"))
            if sorted(installed) != j["digests"]:
                raise _offline()
            if (await self._cmd("uninstall", pkg, timeout=45)).strip() != b"Success" or await self._exists(pkg):
                raise _offline()
        await asyncio.to_thread(self.state.unlink)

    async def _focus(self, pkg):
        text = await self._shell("dumpsys", "window")
        match = re.search(r"mCurrentFocus=Window\{[^\n}]*?\bu0 (" + _PKG + ")/(" + _CLS + r")\}", text)
        if not match or match[1] != pkg:
            raise _bad()
        return pkg + match[2] if match[2].startswith(".") else match[2]

    async def _check_launch_crash(self, pkg, uid, sdk, translated):
        if sdk < 30:
            return
        # Android 11+ records process exits. Ignore other UIDs, helper processes and non-crash exits.
        try:
            history = await self._cmd("shell", "dumpsys", "activity", "exit-info", pkg, timeout=3, limit=512 << 10)
        except (TimeoutError, DeviceError):
            return
        for record in history.decode("utf-8", "replace").split("ApplicationExitInfo #")[1:]:
            fields = dict(re.findall(r"\b(packageUid|process|reason)=([^\s]+)", record))
            if fields.get("packageUid") == uid and fields.get("process") == pkg:
                if fields.get("reason") in ("4", "5"):
                    hint = "当前使用 ARM 转译，请在原生 ARM 仿真环境复测。" if translated else ""
                    raise DeviceError("app_crashed", 422, f"Android 报告应用启动崩溃。{hint}")
                return

    async def _start_app(self, intent, pkg, uid, sdk, translated):
        # am start -W can block until timeout even when Android has already reported a crash.
        launch = asyncio.create_task(self._cmd("shell", "am", "start", "-W", "--user", "0", *intent, timeout=45))
        try:
            while True:
                done, _ = await asyncio.wait({launch}, timeout=2)
                if done:
                    try:
                        start = launch.result().decode("utf-8", "replace")
                    except (TimeoutError, DeviceError) as exc:
                        await self._check_launch_crash(pkg, uid, sdk, translated)
                        if isinstance(exc, DeviceError):
                            raise
                        raise DeviceError("launch_timeout", 504, "应用启动超过 45 秒，已停止仿真") from None
                    reported = re.search(r"^Activity: " + re.escape(pkg) + "/(" + _CLS + r")\s*$", start, re.M)
                    if reported and re.search(r"^Status: ok\s*$", start, re.M):
                        return _class_name(pkg, reported[1])
                await self._check_launch_crash(pkg, uid, sdk, translated)
                if done:
                    raise DeviceError("launch_failed", 422, "Android 未能启动目标应用，请检查启动入口和系统版本")
        finally:
            if not launch.done():
                launch.cancel()
            await asyncio.gather(launch, return_exceptions=True)

    async def _install(self, sid, source, filename):
        identity = await self._identity()
        if await self._shell("am", "get-current-user") != "0":
            raise _denied()
        if re.findall(r"UserInfo\{(\d+):", await self._shell("cmd", "user", "list")) != ["0"]:
            raise _denied()
        sdk = await self._shell("getprop", "ro.build.version.sdk")
        if not re.fullmatch(r"[0-9]{2,3}", sdk) or int(sdk) < 24:
            raise _denied()
        # AOSP 24–27 default to no replacement and do not understand -R;
        # API 28+ defaults to replacement and requires the explicit opt-out.
        install_flags = ["-R"] if int(sdk) >= 28 else []
        with tempfile.TemporaryDirectory() as directory:
            parts = await asyncio.to_thread(_prepare, source, Path(directory), Path(filename).suffix.lower(), self.pin)
            abis = (await self._shell("getprop", "ro.product.cpu.abilist")).split(",")
            pkg = activity = None
            selected = []
            base = None
            available = set().union(*(a for _, a in parts))
            preferred = next((a for a in abis if a in available), None)
            if available and not preferred:
                known = {"armeabi", "armeabi-v7a", "arm64-v8a", "x86", "x86_64", "mips", "mips64", "riscv64"}
                required = ", ".join(sorted(available & known)) or "未知"
                supported = ", ".join(a for a in abis if a in known) or "未知"
                raise DeviceError(
                    "abi_mismatch", 422, f"安装包需要 {required}，当前仿真支持 {supported}。请切换到兼容的系统镜像。"
                )
            translated = abis[0] in ("x86", "x86_64") and preferred in ("arm64-v8a", "armeabi-v7a", "armeabi")
            if translated:
                bridge = await self._shell("getprop", "ro.dalvik.vm.native.bridge")
                libdir = "lib64" if preferred == "arm64-v8a" else "lib"
                if not re.fullmatch(r"[A-Za-z0-9_.+-]+\.so", bridge):
                    raise DeviceError("bridge_missing", 422, "当前 x86 仿真未配置 ARM 转译库")
                rc, _ = await _run([self.adb, "-s", self.serial, "shell", "test", "-r", f"/system/{libdir}/{bridge}"])
                if rc:
                    await self._identity()
                    raise DeviceError("bridge_missing", 422, "当前 x86 仿真缺少对应位数的 ARM 转译库")
            for path, native in parts:
                rc, raw = await _run([self.aapt, "dump", "badging", str(path)], timeout=10)
                text = raw.decode("utf-8", "replace")
                m = re.search(r"^package: name='(" + _PKG + r")'([^\n]*)", text, re.M)
                if rc or not m or pkg and m[1] != pkg:
                    raise _bad()
                pkg = m[1]
                split = re.search(r"\bsplit='([^']+)'", m[2])
                if not split:
                    if base is not None:
                        raise _bad()
                    base = path
                    act = re.search(r"^launchable-activity: name='(" + _CLS + ")'", text, re.M)
                    if act:
                        activity = act[1]
                if native and preferred not in native:
                    if not split:
                        raise _bad()
                    continue
                selected.append(str(path))
            if pkg is None or base is None or await self._exists(pkg):
                raise _bad()
            alias = None
            if activity:
                activity = _class_name(pkg, activity)
                # adb shell joins its arguments; a validated Java class may contain $.
                intent = ("-n", "'" + pkg + "/" + activity + "'")
            else:
                alias = await _base_launcher_alias(self.aapt, base, pkg)
                if not alias:
                    raise _bad()
                # A launcher filter can omit CATEGORY_DEFAULT, so package-only
                # am start may fail. Address the unique public icon, never its private target.
                intent = ("-a", _LAUNCH_ACTION, "-c", _LAUNCH_CATEGORY, "-n", f"'{pkg}/{alias[0]}'")
            digests = [await asyncio.to_thread(_digest, path) for path in selected]
            j = dict(sid=sid, package=pkg, activity=activity, identity=identity, expires=0, digests=sorted(digests))
            await asyncio.to_thread(self._save, j)
            try:
                install = "install" if len(selected) == 1 else "install-multiple"
                rc, result = await _run(
                    [self.adb, "-s", self.serial, install, *install_flags, *selected], timeout=240, diagnostic=True
                )
                if rc and b"INSTALL_FAILED_ALREADY_EXISTS" in result:
                    await asyncio.to_thread(self.state.unlink)
                    raise _busy()
                if rc and b"INSTALL_" not in result:
                    raise _offline()
                if rc or b"Success" not in result.splitlines():
                    if b"INSTALL_FAILED_NO_MATCHING_ABIS" in result:
                        raise DeviceError("abi_mismatch", 422, "Android 安装时未找到兼容的 CPU 架构")
                    raise DeviceError("install_failed", 422, "Android 安装失败，请检查安装包、系统版本和剩余空间")
                # Android 7 pm lacks -U. Match the UID only inside this exact
                # installed Package record, never an unrelated resolver/shared UID.
                dump = await self._shell("dumpsys", "package", pkg)
                block = re.search(
                    r"^  Package \[" + re.escape(pkg) + r"\] \([^\n)]*\):\s*\n((?:    [^\n]*\n?)+)", dump, re.M
                )
                uid = block and re.search(r"^    (?:userId|appId)=(1\d{4})(?:[ \t]|$)", block[1], re.M)
                if not uid:
                    raise _denied()
                actual = await self._start_app(intent, pkg, uid[1], int(sdk), translated)
                if alias and actual not in alias:
                    raise _bad()
                deadline = time.monotonic() + 4
                while True:
                    try:
                        focus = await self._focus(pkg)
                        if focus == actual or (alias and focus in alias):
                            actual = focus
                            break
                    except DeviceError as exc:
                        if exc.status != 422:
                            raise
                    if time.monotonic() >= deadline:
                        await self._check_launch_crash(pkg, uid[1], int(sdk), translated)
                        raise DeviceError("foreground_timeout", 422, "启动后未能确认目标应用进入前台")
                    await asyncio.sleep(0.2)
                j.update(activity=actual, expires=time.time() + 300)
                await asyncio.to_thread(self._save, j)
                return {"package": pkg, "activity": actual}
            except BaseException:
                if await asyncio.to_thread(self.state.exists):
                    await self._cleanup(j)
                raise

    async def _png(self, pkg):
        await self._focus(pkg)
        png = await self._cmd("exec-out", "screencap", "-p", limit=32 << 20)
        if not png.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR") or not png.endswith(b"IEND\xaeB`\x82"):
            raise _bad()
        await self._focus(pkg)
        return png

    async def _inspect(self, pkg, width, height, expected=None, *, nodes=None):
        if expected is not None and (not isinstance(expected, str) or not expected.strip() or len(expected) > 256):
            raise _bad()
        await self._focus(pkg)
        path = "/data/local/tmp/qd-authorized-window.xml"
        try:
            await self._shell("rm", "-f", path)
            await self._cmd("shell", "umask 077; exec uiautomator dump " + path, timeout=45)
            xml = await self._cmd("exec-out", "cat", path, limit=2 << 20)
        finally:
            await self._shell("rm", "-f", path)
        await self._focus(pkg)
        if b"<!" in xml:
            raise _bad()
        try:
            tree = ET.fromstring(xml)
        except ET.ParseError:
            raise _bad() from None
        if tree.tag != "hierarchy":
            raise _bad()
        challenge = re.compile(
            r"验证码|人机验证|滑块验证|登录|登陆|密码|口令|captcha|recaptcha|sign[ _-]?in|log[ _-]?in|password|passcode|verification[ _-]?code|one[ _-]?time[ _-]?(code|password)|\botp\b",
            re.I,
        )
        readable = matched = False
        for node in tree.iter("node"):
            a = node.attrib
            b = re.fullmatch(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", a.get("bounds", ""))
            if not b or a.get("visible-to-user") == "false":
                continue
            left, top, right, bottom = map(int, b.groups())
            if not (max(0, left) < min(right, width) and max(0, top) < min(bottom, height)):
                continue
            if a.get("password") == "true" or any(
                challenge.search(a.get(key, "")) for key in ("text", "content-desc", "resource-id", "class")
            ):
                raise DeviceError("challenge_blocked", 403, "设备显示登录或验证挑战，操作已停止")
            if a.get("package") != pkg:
                continue
            if nodes is not None and a.get("editable") != "true" and a.get("class") != "android.widget.EditText":
                nodes.append((a, (max(0, left), max(0, top), min(right, width), min(bottom, height))))
            readable |= bool(a.get("text") or a.get("content-desc") or a.get("resource-id"))
            if (
                expected is not None
                and a.get("text") == expected
                and a.get("editable") != "true"
                and a.get("class")
                in ("android.widget.TextView", "android.widget.Button", "android.widget.CheckedTextView")
            ):
                matched = True
        if not readable:
            raise _bad()
        return matched

    async def _operate(self, method, sid, args):
        if not self.serial or not re.fullmatch("[0-9a-f]{64}", self.pin):
            raise _offline()
        try:
            with _exclusive(self.state.with_suffix(".lock")):
                j = await asyncio.to_thread(self._load)
                if j and j["expires"] <= time.time():
                    await self._cleanup(j)
                    j = None
                if method == "reap":
                    return bool(j)
                if method == "close" and not j:
                    return
                if method == "install" and j:
                    raise _busy()
                if method != "install" and (not j or j["sid"] != sid):
                    raise _denied()
                if method == "close":
                    return await self._cleanup(j)
                try:
                    if self.guard:
                        guard = json.loads(await asyncio.to_thread(Path(self.guard).read_text, "utf-8"))
                        if not (
                            0 <= time.time() - guard["checked_at"] < 30
                            and all(guard.get(k) is True for k in ("android_booted", "proxy_ready", "egress_ready"))
                        ):
                            raise _offline()
                    if method == "install":
                        return await self._install(sid, *args)
                    assert j is not None  # Non-install operations require the matching lease.
                    if await self._identity() != j["identity"]:
                        raise _offline()
                    if method == "preset":
                        from libs.apk_presets import CATALOG, run_preset

                        package, expected = args
                        if package != j["package"] or package not in CATALOG:
                            raise _bad()
                        try:
                            result = await run_preset(self, package, CATALOG[package], expected)
                        except ValueError as exc:
                            return str(exc)
                        j["expires"] = time.time() + 300
                        await asyncio.to_thread(self._save, j)
                        return result
                    png = await self._png(j["package"])
                    width, height = struct.unpack(">II", png[16:24])
                    matched = None
                    if method == "confirm":
                        if not args or not isinstance(args[0], str):
                            raise _bad()
                        matched = await self._inspect(j["package"], width, height, args[0])
                    if method == "action":
                        await self._inspect(j["package"], width, height)
                        (step,) = args

                        def coord(key, size):
                            v = step.get(key)
                            if (
                                type(v) not in (int, float)
                                or not 0 <= v <= 1
                                or not math.isfinite(v)
                                or not 1 <= size <= 16384
                            ):
                                raise _bad()
                            return str(round(v * (size - 1)))

                        if not isinstance(step, dict):
                            raise _bad()
                        kind = step.get("type")
                        if kind == "tap":
                            cmd = ["tap", coord("nx", width), coord("ny", height)]
                        elif kind == "swipe":
                            duration = step.get("duration_ms", 300)
                            if type(duration) is not int or not 1 <= duration <= 5000:
                                raise _bad()
                            x, y, x2, y2 = ("sx", "sy", "ex", "ey") if "sx" in step else ("nx", "ny", "nx2", "ny2")
                            cmd = [
                                "swipe",
                                coord(x, width),
                                coord(y, height),
                                coord(x2, width),
                                coord(y2, height),
                                str(duration),
                            ]
                        elif kind == "back" or (kind == "keyevent" and step.get("key") == "BACK"):
                            cmd = ["keyevent", "4"]
                        else:
                            raise _bad()
                        await self._focus(j["package"])
                        await self._shell("input", *cmd)
                        await self._focus(j["package"])
                    j["expires"] = time.time() + 300
                    await asyncio.to_thread(self._save, j)
                    return png if method == "frame" else matched if method == "confirm" else None
                except BaseException:
                    if j:
                        await self._cleanup(j)
                    raise
        except DeviceError:
            raise
        except (zipfile.BadZipFile, NotImplementedError, EOFError, struct.error):
            raise _bad() from None
        except (OSError, ValueError, TimeoutError, KeyError, TypeError):
            raise _offline() from None

    async def _watch(self):
        while True:
            await asyncio.sleep(5)
            try:
                if not await self._operate("reap", "", ()):
                    return
            except DeviceError:
                pass

    async def _dispatch(self, method, sid, args):
        # A disconnect can race a still-running input or capture in another worker.
        # Wait only for the OS lock; never evict another SID's lease.
        until = time.monotonic() + 120
        while True:
            try:
                return await self._operate(method, sid, args)
            except DeviceError as exc:
                if method == "install" or exc.status != 409 or time.monotonic() >= until:
                    raise
                try:
                    lease = await asyncio.to_thread(self._load)
                except (OSError, ValueError):
                    raise _offline() from None
                if (lease and lease.get("sid") != sid) or (not lease and method != "close"):
                    raise
                await asyncio.sleep(0.05)

    async def _call(self, method, sid, *args):
        if not self.serial or not re.fullmatch("[0-9a-f]{64}", self.pin):
            raise _offline()
        if self.watch is None or self.watch.done():
            self.watch = asyncio.create_task(self._watch())
        task = asyncio.create_task(self._dispatch(method, sid, args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await task
                await self._dispatch("close", sid, ())
            raise

    async def install(self, sid: str, archive: Path, filename: str) -> dict:
        return await self._call("install", sid, archive, filename)

    async def frame(self, sid: str) -> bytes:
        return await self._call("frame", sid)

    async def action(self, sid: str, step: dict) -> None:
        await self._call("action", sid, step)

    async def preset(self, sid: str, package: str, expected=None):
        result = await self._call("preset", sid, package, expected)
        if isinstance(result, str):
            raise ValueError(result)
        return result

    async def confirm(self, sid: str, text: str) -> bool:
        return await self._call("confirm", sid, text)

    async def close(self, sid: str) -> None:
        await self._call("close", sid)


_device = None


def get_device():
    global _device
    if _device is None:
        _device = Device()
    return _device
