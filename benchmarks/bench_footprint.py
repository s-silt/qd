"""Reproducible cold-start latency, OS RSS, tracemalloc, cache-bound, and scale-to-zero benchmark."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import platform
import subprocess
import sys
import tempfile
from typing import Any, Dict

ROOT = pathlib.Path(__file__).resolve().parent.parent

_PROBE_HELPER = r"""
import json, os, socket, sys, time
if r'%s' not in sys.path:
    sys.path.insert(0, r'%s')

def _rss_mb():
    if sys.platform == 'win32':
        import ctypes, ctypes.wintypes as w
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi = ctypes.windll.psapi
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, w.DWORD]
        class PMC_EX(ctypes.Structure):
            _fields_ = [
                ('cb', w.DWORD), ('PageFaultCount', w.DWORD),
                ('PeakWorkingSetSize', ctypes.c_size_t), ('WorkingSetSize', ctypes.c_size_t),
                ('QuotaPeakPagedPoolUsage', ctypes.c_size_t), ('QuotaPagedPoolUsage', ctypes.c_size_t),
                ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t), ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                ('PagefileUsage', ctypes.c_size_t), ('PeakPagefileUsage', ctypes.c_size_t),
                ('PrivateUsage', ctypes.c_size_t),
            ]
        m = PMC_EX()
        m.cb = ctypes.sizeof(PMC_EX)
        psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(m), m.cb)
        return round(m.WorkingSetSize / 1048576.0, 2), round(m.PrivateUsage / 1048576.0, 2)
    try:
        with open('/proc/self/statm', 'r', encoding='utf-8') as f:
            pages = int(f.read().split()[1])
        mb = round(pages * os.sysconf('SC_PAGE_SIZE') / 1048576.0, 2)
        return mb, mb
    except OSError:
        import resource
        raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        div = 1048576.0 if sys.platform == 'darwin' else 1024.0
        mb = round(raw / div, 2)
        return mb, mb

use_tm = os.environ.get('QD_FOOTPRINT_TRACEMALLOC') == '1'
if use_tm:
    import tracemalloc
    tracemalloc.start()

t0 = time.perf_counter()
import config
config.use_pycurl = False
from db import DB
from web.app import Application
from tornado.httpserver import HTTPServer
import tornado.ioloop

app = Application(DB())
srv = HTTPServer(app)
sockets = tornado.netutil.bind_sockets(0, '127.0.0.1')
port = sockets[0].getsockname()[1]
srv.add_sockets(sockets)
cold_ms = round((time.perf_counter() - t0) * 1000.0, 2)

# Verify real TCP bind is accepting connections
with socket.create_connection(('127.0.0.1', port), timeout=1.0) as s:
    http_ready = s.fileno() >= 0
srv.stop()
for s in sockets:
    s.close()

rss_mb, private_mb = _rss_mb()
heavy = ('ddddocr', 'onnxruntime', 'playwright', 'faker', 'redis', 'aiohttp', 'sqlalchemy', 'requests', 'passlib')
loaded = [m for m in heavy if m in sys.modules]
out = {'cold_start_ms': cold_ms, 'idle_rss_mb': rss_mb, 'private_mb': private_mb, 'http_ready': http_ready, 'loaded_heavy': loaded}
if use_tm:
    cur, peak = tracemalloc.get_traced_memory()
    out['tracemalloc_current_mb'] = round(cur / 1048576.0, 2)
    out['tracemalloc_peak_mb'] = round(peak / 1048576.0, 2)
print(json.dumps(out))
"""


async def _verify_bounds_and_reaper() -> Dict[str, Any]:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from libs import playwright_capture, signin_sessions
    from libs.apk_workbench import AppStudioManager
    from libs.fetcher import Fetcher
    from libs.rolling_session import SingleflightAuthCoordinator
    import worker as worker_mod

    f = Fetcher()
    for i in range(650):
        f._render_str(f"{{{{'k{i}'}}}}", {}, None)
    coord = SingleflightAuthCoordinator(max_scopes=512)
    for i in range(650):
        coord._lock_for(f"scope:{i}")
    worker_mod._SHARED_GROUP_SESSIONS.clear()
    for i in range(650):
        worker_mod._put_shared_group_session((1, f"grp:{i}"), ({}, []))

    torn = {"closed": False, "stopped": False}
    class _FakeBrowser:
        async def close(self): torn["closed"] = True
    class _FakePw:
        async def stop(self): torn["stopped"] = True

    playwright_capture._browser = _FakeBrowser()
    playwright_capture._playwright_ctx = _FakePw()
    playwright_capture._initialized = True
    playwright_capture._active_contexts = 0
    playwright_capture._touch_browser_activity(now=100.0)
    mgr = AppStudioManager(ttl=60)
    sess = mgr.create(1, "demo")
    sess.last_active -= 120
    res = await signin_sessions.reap_idle_sidecars(idle_ttl=60.0, sessions={}, app_studio_mgr=mgr, now=200.0)
    return {
        "tpl_cache_len": len(f._tpl_cache),
        "auth_locks_len": len(coord._locks),
        "group_sessions_len": len(worker_mod._SHARED_GROUP_SESSIONS),
        "reaper_closed_browser": torn["closed"] and torn["stopped"] and bool(res["reaped_browser"]),
        "reaper_pruned_app": res["pruned_app_studio_sessions"],
    }


def _run_probe(use_tracemalloc: bool = False) -> Dict[str, Any]:
    env = dict(os.environ)
    env["QD_FOOTPRINT_TRACEMALLOC"] = "1" if use_tracemalloc else "0"
    code = _PROBE_HELPER % (str(ROOT), str(ROOT))
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    return json.loads(proc.stdout.strip().splitlines()[-1])


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark QD footprint and enforce Wave 5 Gate 3 thresholds.")
    parser.add_argument("--output", default=str(ROOT / "benchmarks" / "footprint.json"))
    parser.add_argument("--max-cold-ms", type=float, default=800.0)
    parser.add_argument("--max-rss-mb", type=float, default=60.0)
    args = parser.parse_args()

    clean = _run_probe(use_tracemalloc=False)
    tm = _run_probe(use_tracemalloc=True)
    reaper = asyncio.run(_verify_bounds_and_reaper())
    report = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "cold_start_ms": clean["cold_start_ms"],
        "idle_rss_mb": clean["idle_rss_mb"],
        "private_mb": clean["private_mb"],
        "http_ready": clean["http_ready"],
        "loaded_heavy_at_startup": clean["loaded_heavy"],
        "tracemalloc_current_mb": tm["tracemalloc_current_mb"],
        "tracemalloc_peak_mb": tm["tracemalloc_peak_mb"],
        "bounds_and_reaper": reaper,
        "thresholds": {"max_cold_ms": args.max_cold_ms, "max_rss_mb": args.max_rss_mb},
    }
    out_path = pathlib.Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))

    ok = (
        clean["http_ready"]
        and clean["cold_start_ms"] < args.max_cold_ms
        and clean["idle_rss_mb"] <= args.max_rss_mb
        and not clean["loaded_heavy"]
        and reaper["tpl_cache_len"] <= 512
        and reaper["auth_locks_len"] <= 512
        and reaper["group_sessions_len"] <= 512
        and reaper["reaper_closed_browser"]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
