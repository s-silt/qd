"""Real archive, durable lease and driver logic; transport substitutes a disposable guest."""

import asyncio
import hashlib
import io
import struct
import zipfile
from pathlib import Path
from typing import Any

import pytest

from libs import apk_device as driver


def bundle(**files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, value in files.items():
            z.writestr(name, value)
    return buf.getvalue()


@pytest.fixture
def guest(tmp_path, monkeypatch):
    base = bundle(**{"AndroidManifest.xml": "base"})
    arm = bundle(**{"AndroidManifest.xml": "arm", "lib/arm64-v8a/x.so": "native"})
    x86 = bundle(**{"AndroidManifest.xml": "x86", "lib/x86/x.so": "native"})
    source = tmp_path / "input"
    source.write_bytes(bundle(**{"base.apk": base, "config.arm.apk": arm, "x86.apk": x86}))
    monkeypatch.setenv("QD_APK_DEVICE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("QD_APK_ADB_SERIAL", "test-emulator")
    monkeypatch.setenv("QD_APK_ALLOWED_SHA256", driver._digest(source))
    monkeypatch.delenv("QD_APK_GUARD_STATUS", raising=False)
    pkg = "org.example.test"
    png = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(">II", 301, 601) + b"IEND\xaeB`\x82"
    g: dict[str, Any] = dict(installed={}, inputs=[], focus=pkg, offline=False, installs=0, sdk=34)

    async def run(args, *limits, **options):
        args = list(args)
        if args[0] == "aapt":
            if args[1:3] == ["dump", "xmltree"]:
                if g.get("aapt2") and args[3] != "--file":
                    return 1, b""
                return 0, g["alias_xml"].encode()
            assert args[1:3] == ["dump", "badging"]
            split = Path(args[3]).read_bytes() != base
            detail = (
                " split='config.abi'" if split else ("" if "alias_xml" in g else "\nlaunchable-activity: name='.Main' ")
            )
            return 0, (f"package: name='{pkg}'" + detail).encode()
        assert args[:3] == ["adb", "-s", "test-emulator"]
        args = args[3:]
        if g["offline"]:
            return 1, b"private device diagnostic"
        if args[0] == "install-multiple":
            if g["sdk"] >= 28:
                assert args.pop(1) == "-R"
            assert [Path(p).read_bytes() for p in args[1:]] == [base, arm]
            g["installed"] = {f"/data/app/test/{n}.apk": driver._digest(p) for n, p in enumerate(args[1:])}
            g["installs"] += 1
            return 0, b"Success\n"
        if args == ["uninstall", pkg]:
            g["installed"].clear()
            return 0, b"Success"
        if args == ["exec-out", "screencap", "-p"]:
            return 0, png
        if args[:2] == ["exec-out", "cat"]:
            if options.get("hash_output"):
                return 0, g["installed"][args[2]].encode()
            return (
                0,
                g.get(
                    "xml",
                    f'<hierarchy><node package="{pkg}" class="android.widget.TextView" text="签到完成" bounds="[0,10][110,40]"/></hierarchy>',
                ).encode(),
            )
        if args[:3] == ["shell", "rm", "-f"] or args == [
            "shell",
            "umask 077; exec uiautomator dump /data/local/tmp/qd-authorized-window.xml",
        ]:
            return 0, b""
        assert args.pop(0) == "shell"
        if args[:4] == ["am", "start", "-W", "--user"] and "alias_xml" in g:
            assert args[4:] == [
                "0",
                "-a",
                "android.intent.action.MAIN",
                "-c",
                "android.intent.category.LAUNCHER",
                "-n",
                f"'{pkg}/{pkg}.Icon'",
            ]
            return 0, f"Status: ok\nActivity: {pkg}/{g.get('reported', '.Icon')}".encode()
        if args == ["test", "-r", "/system/lib64/libndk_translation.so"]:
            return 1, b""
        if args[0] == "input":
            g["inputs"].append(args[1:])
            return 0, b""
        outputs = {
            ("getprop", "ro.kernel.qemu"): "1",
            ("getprop", "sys.boot_completed"): "1",
            ("getprop", "ro.build.version.sdk"): str(g["sdk"]),
            ("settings", "get", "secure", "android_id"): "1234567890abcdef",
            ("cmd", "user", "list"): "Users:\n UserInfo{0:Owner:13} running",
            ("dumpsys", "package", pkg): f"Packages:\n  Package [{pkg}] (aabbcc):\n    userId=10123\n    pkg=Package",
            ("am", "get-current-user"): "0",
            ("getprop", "ro.product.cpu.abilist"): g.get("abis", "arm64-v8a"),
            ("getprop", "ro.dalvik.vm.native.bridge"): g.get("bridge", "0"),
            ("cmd", "package", "list", "packages", "-u", "--user", "0", pkg): (
                "package:" + pkg if g["installed"] else ""
            ),
            ("pm", "path", pkg): "\n".join("package:" + p for p in g["installed"]),
            ("dumpsys", "window"): "mCurrentFocus=Window{aabb u0 " + g["focus"] + "/.Main}",
            ("am", "start", "-W", "--user", "0", "-n", f"'{pkg}/{pkg}.Main'"): "Status: ok\nActivity: "
            + pkg
            + "/.Main",
        }
        return 0, outputs[tuple(args)].encode()

    monkeypatch.setattr(driver, "_run", run)
    return driver.Device(), source, g


@pytest.mark.asyncio
async def test_split_session_foreground_and_cleanup(guest):
    device, source, g = guest
    peer = driver.Device()
    try:
        result = await device.install("one", source, "../../$(sh).apks")
        assert result == {"package": "org.example.test", "activity": "org.example.test.Main"}
        with pytest.raises(driver.DeviceError) as exc:
            await peer.install("two", source, "different.apks")
        assert exc.value.status == 409
        with pytest.raises(driver.DeviceError) as exc:
            await peer.close("two")
        assert exc.value.status == 403 and g["installed"]
        assert (await peer.frame("one")).startswith(b"\x89PNG")
        assert await peer.confirm("one", "签到完成")
        assert not await peer.confirm("one", "签到")
        await device.action("one", dict(type="swipe", sx=0, sy=0.5, ex=1, ey=0, duration_ms=450))
        assert g["inputs"] == [["swipe", "0", "300", "300", "0", "450"]]
        g["focus"] = "com.android.settings"
        with pytest.raises(driver.DeviceError) as exc:
            await peer.action("one", dict(type="back"))
        assert exc.value.status == 422 and not g["installed"] and len(g["inputs"]) == 1
    finally:
        for d in (device, peer):
            if d.watch:
                d.watch.cancel()


def alias_tree(*, enabled="true", exported="true", separate=False, duplicate=False, prefix="android:"):
    def attr(name, number, value):
        return f"A: {prefix}{name}(0x{number})={value}"

    block = "\n".join(
        (
            "      E: activity-alias (line=2)",
            "        " + attr("name", "01010003", '".Icon"'),
            "        " + attr("targetActivity", "01010202", '".Main"'),
            "        " + attr("enabled", "0101000e", enabled),
            "        " + attr("exported", "01010010", exported),
            "        E: intent-filter (line=3)",
            "          E: action (line=4)",
            "            " + attr("name", "01010003", '"android.intent.action.MAIN"'),
            *(("        E: intent-filter (line=5)",) if separate else ()),
            "          E: category (line=6)",
            "            " + attr("name", "01010003", '"android.intent.category.LAUNCHER"'),
        )
    )
    return (
        "  E: manifest (line=1)\n    E: application (line=2)\n"
        + block
        + ("\n" + block.replace('".Icon"', '".Other"') if duplicate else "")
    )


@pytest.mark.parametrize("aapt2", [False, True])
async def test_public_launcher_alias_uses_icon_and_checks_actual_foreground(guest, aapt2):
    device, source, g = guest
    g.update(
        aapt2=aapt2,
        alias_xml=alias_tree(
            prefix="http://schemas.android.com/apk/res/android:" if aapt2 else "android:",
            exported="true" if aapt2 else "(type 0x12)0xffffffff",
        ),
    )
    try:
        assert await device.install("alias", source, "icons.apks") == {
            "package": "org.example.test",
            "activity": "org.example.test.Main",
        }
        await device.close("alias")
        assert not g["installed"] and not device.state.exists()
    finally:
        device.watch.cancel()


@pytest.mark.parametrize(
    "options",
    [{"enabled": "false"}, {"exported": "false"}, {"enabled": "@0x7f010001"}, {"separate": True}, {"duplicate": True}],
)
async def test_alias_without_one_public_enabled_launcher_rejected_before_install(guest, options):
    device, source, g = guest
    g["alias_xml"] = alias_tree(**options)
    try:
        with pytest.raises(driver.DeviceError) as exc:
            await device.install("alias", source, "icons.apks")
        assert exc.value.status == 422 and not g["installs"] and not device.state.exists()
    finally:
        device.watch.cancel()


async def test_resolver_cannot_substitute_unrelated_same_package_activity(guest):
    device, source, g = guest
    g.update(alias_xml=alias_tree(), reported=".Unrelated")
    try:
        with pytest.raises(driver.DeviceError) as exc:
            await device.install("alias", source, "icons.apks")
        assert exc.value.status == 422 and g["installs"] == 1 and not g["installed"] and not device.state.exists()
    finally:
        device.watch.cancel()


@pytest.mark.asyncio
async def test_disconnected_close_recovers_but_never_deletes_other_app(guest):
    device, source, g = guest
    try:
        await device.install("one", source, "a.xapk")
        g["offline"] = True
        with pytest.raises(driver.DeviceError) as exc:
            await device.close("one")
        assert exc.value.status == 503 and "private" not in str(exc.value) and device.state.exists()
        g["offline"] = False
        await device.close("one")
        assert not g["installed"] and not device.state.exists()
        g["installed"]["/data/app/other.apk"] = "another owner"
        with pytest.raises(driver.DeviceError):
            await device.install("two", source, "a.xapk")
        assert g["installs"] == 1 and g["installed"] == {"/data/app/other.apk": "another owner"}
    finally:
        device.watch.cancel()


def test_hash_and_nested_traversal_denied(tmp_path):
    data = bundle(**{"../bad.apk": "x"})
    source = tmp_path / "bundle"
    source.write_bytes(data)
    for i, pin in enumerate(("0" * 64, hashlib.sha256(data).hexdigest())):
        out = tmp_path / str(i)
        out.mkdir()
        with pytest.raises(driver.DeviceError) as exc:
            driver._prepare(source, out, ".apks", pin)
        assert exc.value.status == (403 if i == 0 else 422)
    assert not (tmp_path / "bad.apk").exists()


@pytest.mark.asyncio
async def test_challenge_denies_input_and_receipts_ignore_editable_or_hidden_nodes(guest):
    device, source, g = guest
    try:
        await device.install("one", source, "a.apks")
        attrs = 'package="org.example.test" text="Done" bounds="[1,1][100,40]"'
        g["xml"] = (
            f'<hierarchy><node {attrs} class="android.widget.EditText"/><node {attrs} class="android.widget.TextView" visible-to-user="false"/></hierarchy>'
        )
        assert not await device.confirm("one", "Done")
        g["xml"] = (
            f'<hierarchy><node {attrs} class="android.widget.TextView"/>'
            '<node text="登录" bounds="[-5,0][40,50]"/></hierarchy>'
        )
        with pytest.raises(driver.DeviceError) as exc:
            await device.action("one", {"type": "tap", "nx": 0.5, "ny": 0.5})
        assert exc.value.code == "challenge_blocked" and not g["inputs"] and not g["installed"]
    finally:
        device.watch.cancel()


@pytest.mark.asyncio
async def test_expired_lease_reclaimed_and_mismatched_package_preserved(guest):
    device, source, g = guest
    try:
        await device.install("one", source, "a.apks")
        device._save(dict(device._load(), expires=1))
        await device.install("two", source, "a.apks")
        assert g["installs"] == 2
        g["installed"][next(iter(g["installed"]))] = "replacement"
        with pytest.raises(driver.DeviceError) as exc:
            await device.close("two")
        assert exc.value.status == 503 and device.state.exists() and g["installed"]
    finally:
        device.watch.cancel()


def test_exclusive_across_processes(tmp_path):
    import subprocess
    import sys

    lock = tmp_path / "lock"
    prog = "from libs.apk_device import _exclusive,DeviceError\nfrom pathlib import Path\nimport sys\ntry:\n with _exclusive(Path(sys.argv[1])): sys.exit(1)\nexcept DeviceError as exc: sys.exit(0 if exc.status==409 else 2)"
    with driver._exclusive(lock):
        subprocess.run([sys.executable, "-c", prog, str(lock)], check=True, timeout=5)
    with driver._exclusive(lock):
        pass


@pytest.mark.asyncio
async def test_concurrent_close_waits_for_inflight_capture(guest, monkeypatch):
    device, source, g = guest
    peer = driver.Device()
    entered, resume = asyncio.Event(), asyncio.Event()
    original = device._png

    async def pending_capture(pkg):
        entered.set()
        await resume.wait()
        return await original(pkg)

    try:
        await device.install("one", source, "a.apks")
        monkeypatch.setattr(device, "_png", pending_capture)
        frame = asyncio.create_task(device.frame("one"))
        await asyncio.wait_for(entered.wait(), 1)
        close = asyncio.create_task(peer.close("one"))
        await asyncio.sleep(0)
        resume.set()
        await asyncio.wait_for(asyncio.gather(frame, close), 2)
        assert not g["installed"] and not device.state.exists()
    finally:
        for d in (device, peer):
            if d.watch:
                d.watch.cancel()


def test_real_entry_ceiling_including_outer_and_split_members(tmp_path):
    def prepare(count, subdir):
        source = tmp_path / (subdir + ".apks")
        apk = bundle(**{"AndroidManifest.xml": "ok", **{f"r/{n}": "" for n in range(count)}})
        source.write_bytes(bundle(**{"base.apk": apk}))
        out = tmp_path / subdir
        out.mkdir()
        return driver._prepare(source, out, ".apks", driver._digest(source))

    assert prepare(19998, "at_limit")[0][0].is_file()
    with pytest.raises(driver.DeviceError) as exc:
        prepare(19999, "above_limit")
    assert exc.value.status == 422


@pytest.mark.parametrize("limited", ["_MAX_UPLOAD", "_MAX_EXPANDED"])
def test_archive_exact_byte_boundary_and_one_over(tmp_path, monkeypatch, limited):
    content = b"test-manifest"
    apk = bundle(**{"AndroidManifest.xml": content})
    source = tmp_path / "bundle"
    source.write_bytes(bundle(**{"base.apk": apk, "config.apk": apk}))
    ceiling = source.stat().st_size if limited == "_MAX_UPLOAD" else 2 * (len(apk) + len(content))
    assert driver._MAX_UPLOAD == 512 << 20 and driver._MAX_EXPANDED == 1536 << 20
    for delta in (0, 1):
        monkeypatch.setattr(driver, limited, ceiling - delta)
        out = tmp_path / str(delta)
        out.mkdir()
        if delta:
            with pytest.raises(driver.DeviceError) as exc:
                driver._prepare(source, out, ".apks", driver._digest(source))
            assert exc.value.status == 422
        else:
            assert len(driver._prepare(source, out, ".apks", driver._digest(source))) == 2


@pytest.mark.asyncio
async def test_tick_and_touch_same_session_queue_but_other_owner_is_refused(guest, monkeypatch):
    device, source, g = guest
    peer = driver.Device()
    entered, resume = asyncio.Event(), asyncio.Event()
    original = device._png

    async def pending(pkg):
        entered.set()
        await resume.wait()
        return await original(pkg)

    try:
        await device.install("one", source, "a.apks")
        monkeypatch.setattr(device, "_png", pending)
        frame = asyncio.create_task(device.frame("one"))
        await asyncio.wait_for(entered.wait(), 1)
        touch = asyncio.create_task(peer.action("one", {"type": "tap", "nx": 1, "ny": 0.5}))
        with pytest.raises(driver.DeviceError) as exc:
            await asyncio.wait_for(peer.frame("other"), 1)
        assert exc.value.status == 409
        resume.set()
        await asyncio.wait_for(asyncio.gather(touch, frame), 2)
        assert g["inputs"] == [["tap", "300", "300"]]
    finally:
        for d in (device, peer):
            if d.watch:
                d.watch.cancel()


@pytest.mark.asyncio
async def test_api24_install_without_replace_and_cleanup(guest):
    device, source, g = guest
    g["sdk"] = 24
    try:
        await device.install("one", source, "a.apks")
        await device.close("one")
        assert g["installs"] == 1 and not g["installed"]
    finally:
        device.watch.cancel()


@pytest.mark.asyncio
async def test_streamed_installed_package_digest_and_byte_limit():
    import sys

    args = [sys.executable, "-c", "import sys;sys.stdout.buffer.write(bytes(100000))"]
    assert await driver._run(args, limit=100000, hash_output=True) == (
        0,
        hashlib.sha256(bytes(100000)).hexdigest().encode(),
    )
    with pytest.raises(driver.DeviceError):
        await driver._run(args, limit=99999, hash_output=True)


@pytest.mark.parametrize(
    "package,selectors",
    [
        (
            "com.byd.aeri.caranywhere",
            [
                'resource-id="com.byd.aeri.caranywhere:id/btn_my"',
                'resource-id="com.byd.aeri.caranywhere:id/signButton" text="签到"',
            ],
        ),
        ("com.dianping.v1", ['text="我的"', 'text="每日福利"', 'text="签到领奖"']),
        ("com.netease.cloudmusic", ['content-desc="抽屉菜单"', 'text="签到"']),
    ],
)
async def test_builtin_preset(guest, monkeypatch, package, selectors):
    from libs.apk_presets import CATALOG, run_preset

    device, _, g = guest
    g["focus"] = package

    def page(attrs):
        return (
            f'<hierarchy><node package="{package}" enabled="true" class="android.widget.Button" '
            f'{attrs} bounds="[20,10][110,40]"/></hierarchy>'
        )

    expected = "今日已签到"
    final = 'text="今日已签到"'
    if package == "com.byd.aeri.caranywhere":
        expected = "已签到"
        final = 'resource-id="com.byd.aeri.caranywhere:id/signButton" text="已签到"'
    pages = iter([page(attrs) for attrs in selectors] + [page(final)])
    shell = device._shell

    async def navigate(*args):
        result = await shell(*args)
        if args == ["test", "-r", "/system/lib64/libndk_translation.so"]:
            return 1, b""
        if args[0] == "input":
            g["xml"] = next(pages)
        return result

    monkeypatch.setattr(device, "_shell", navigate)
    g["xml"] = next(pages)
    actions, receipt = await run_preset(device, package, CATALOG[package])
    assert receipt == expected and len(actions) == len(selectors)
    with pytest.raises(ValueError, match="已有签到回执"):
        await run_preset(device, package, CATALOG[package])
    assert g["inputs"] == [["tap", "65", "25"]] * len(selectors)


async def test_preset_rejects_ambiguous_login_and_missing_receipt(guest, monkeypatch):
    from libs.apk_presets import CATALOG

    device, source, g = guest
    pkg = "org.example.test"
    monkeypatch.setitem(CATALOG, pkg, {"steps": [{"label": "签到", "text": "签到"}], "receipts": ["已签到"]})
    await device.install("preset", source, "app.apks")
    node = f'<node package="{pkg}" text="签到" enabled="true" bounds="[0,0][100,50]"/>'
    g["xml"] = f"<hierarchy>{node}{node}</hierarchy>"
    with pytest.raises(ValueError, match="多个"):
        await device.preset("preset", pkg)
    assert not g["inputs"]
    g["xml"] = f"<hierarchy>{node}</hierarchy>"
    with pytest.raises(ValueError, match="未识别"):
        await device.preset("preset", pkg)
    assert len(g["inputs"]) == 1
    g["xml"] = f'<hierarchy>{node}<node text="需要登录" bounds="[0,0][100,50]"/></hierarchy>'
    with pytest.raises(driver.DeviceError) as error:
        await device.preset("preset", pkg)
    assert error.value.code == "challenge_blocked" and len(g["inputs"]) == 1


@pytest.mark.parametrize(
    "abis,bridge,code",
    [
        ("x86_64", "0", "abi_mismatch"),
        ("x86_64,arm64-v8a", "0", "bridge_missing"),
        ("x86_64,arm64-v8a", "libndk_translation.so", "bridge_missing"),
    ],
)
async def test_incompatible_emulator_rejected_before_install(guest, abis, bridge, code):
    device, source, g = guest
    g.update(abis=abis, bridge=bridge)
    try:
        with pytest.raises(driver.DeviceError) as error:
            await device.install("abi", source, "app.apks")
        assert error.value.code == code
        assert g["installs"] == 0 and not device.state.exists()
    finally:
        device.watch.cancel()


@pytest.mark.parametrize(
    "uid,process,reason,code",
    [
        ("10123", "org.example.test", 4, "app_crashed"),
        ("10123", "org.example.test", 5, "app_crashed"),
        ("10223", "org.example.test", 4, "launch_failed"),
        ("10123", "org.example.test:service", 4, "launch_failed"),
        ("10123", "org.example.test", 10, "launch_failed"),
    ],
)
async def test_failed_launch_checks_process_and_releases_lease(guest, monkeypatch, uid, process, reason, code):
    device, source, g = guest
    cmd = device._cmd

    async def fail_launch(*args, **options):
        if args[:3] == ("shell", "am", "start"):
            return b"Status: ok\nActivity: launcher/.Home"
        if args == ("shell", "dumpsys", "activity", "exit-info", "org.example.test"):
            return f"ApplicationExitInfo #0:\n packageUid={uid}\n process={process}\n reason={reason} (reason)".encode()
        return await cmd(*args, **options)

    monkeypatch.setattr(device, "_cmd", fail_launch)
    try:
        with pytest.raises(driver.DeviceError) as error:
            await device.install("crash", source, "app.apks")
        assert error.value.code == code
        assert not device.state.exists() and not g["installed"]
    finally:
        device.watch.cancel()
