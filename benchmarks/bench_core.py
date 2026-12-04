"""Reproducible benchmark harness for QD core engine, hot-path microbenchmarks, and codebase metrics."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import platform
import re
import secrets
import sqlite3
import subprocess
from contextlib import closing
import sys
import tempfile
import time
from typing import Any, Dict, List

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Disable Windows pycurl polling delay and system proxies before config/fetcher import
os.environ.setdefault("USE_PYCURL", "False")
os.environ.setdefault("NO_PROXY", "*")


def measure_codebase_metrics() -> Dict[str, Any]:
    """Measure repository file counts, bytes, non-test LOC, and /my/ first-load assets."""
    code_exts = {".py", ".js", ".coffee", ".css", ".html", ".go", ".sh", ".ts", ".tsx"}

    total_files = 0
    total_bytes = 0
    non_test_total_loc = 0
    non_test_py_loc = 0
    non_test_frontend_loc = 0
    test_loc = 0

    manifest = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT
    )
    for filename in manifest.split(b"\0"):
        if not filename:
            continue
        rel = pathlib.Path(os.fsdecode(filename))
        p = ROOT / rel
        if not p.is_file():
            continue
        rel_posix = rel.as_posix()
        # Exclude generated benchmark reports from their own repository metrics.
        if rel_posix.startswith("benchmarks/") and p.suffix == ".json":
            continue
        sz = p.stat().st_size
        total_files += 1
        total_bytes += sz

        if p.suffix.lower() in code_exts:
            try:
                lines = len(p.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                lines = 0
            is_test = (
                rel.parts[0] == "tests"
                or rel.name.startswith("test_")
                or rel.name.endswith("_test.go")
            )
            if is_test:
                test_loc += lines
            else:
                non_test_total_loc += lines
                if p.suffix == ".py":
                    non_test_py_loc += lines
                elif rel.parts[0] == "web":
                    non_test_frontend_loc += lines

    static_dir = ROOT / "web" / "static"
    static_files = 0
    static_bytes = 0
    if static_dir.exists():
        for p in static_dir.rglob("*"):
            if p.is_file():
                static_files += 1
                static_bytes += p.stat().st_size

    # Parse static asset references in base.html + my.html (first screen for /my/)
    asset_urls: List[str] = []
    seen = set()
    for tpl_rel in ("web/tpl/base.html", "web/tpl/my.html"):
        tpl_path = ROOT / tpl_rel
        if not tpl_path.exists():
            continue
        txt = tpl_path.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"static_url\(['\"]([^'\"]+)['\"]\)", txt):
            u = m.group(1)
            if u not in seen:
                seen.add(u)
                asset_urls.append(u)
        for m in re.finditer(r'''<(?:script|link)\b[^>]+?(?:src|href)=["'](https?://[^"']+)["']''', txt):
            u = m.group(1)
            if u not in seen:
                seen.add(u)
                asset_urls.append(u)

    local_asset_bytes = 0
    external_assets = 0
    for u in asset_urls:
        if u.startswith(("http://", "https://")):
            external_assets += 1
        else:
            p = static_dir / u
            if p.is_file():
                local_asset_bytes += p.stat().st_size

    return {
        "repo_files": total_files,
        "repo_bytes": total_bytes,
        "non_test_total_loc": non_test_total_loc,
        "non_test_py_loc": non_test_py_loc,
        "non_test_frontend_loc": non_test_frontend_loc,
        "test_loc": test_loc,
        "static_files": static_files,
        "static_bytes": static_bytes,
        "my_first_load_asset_count": len(asset_urls),
        "my_first_load_local_bytes": local_asset_bytes,
        "my_first_load_external_assets": external_assets,
    }


def bench_microbenchmarks(iterations: int = 10000) -> Dict[str, Any]:
    """Run 10,000-op hot-path benchmarks for safe_eval, Jinja2 render, mcrypto, and har_redaction."""
    from libs.ai.har_redaction import redact_text, redact_url
    from libs.fetcher import Fetcher
    from libs.mcrypto import aes_decrypt, aes_encrypt
    from libs.safe_eval import safe_eval

    # Pre-generate outside the timer. Each invocation must use its own expression,
    # template source, plaintext and HAR values, and verify the computed result.
    nonces = [secrets.token_hex(12) for _ in range(iterations)]
    assert iterations > 0 and len(set(nonces)) == iterations
    ctx = {"a": 12, "items": ["x", "y", "z"]}
    fetcher = Fetcher()
    key = secrets.token_bytes(32)

    def eval_once(nonce):
        offset = int(nonce, 16)
        expr = f"a * 3 + len(items) + {offset}"
        assert safe_eval(expr, ctx) == 39 + offset

    def render_once(nonce):
        request = {
            "method": "POST",
            "url": f"https://example.invalid/{nonce}/{{{{ uid | int + 1 }}}}",
            "headers": [{"name": "X-Token", "value": "{{token | upper}}"}],
            "data": "id={{uid}}",
        }
        rendered = fetcher.render(request, {"uid": "41", "token": nonce})
        assert rendered["url"] == f"https://example.invalid/{nonce}/42"
        assert rendered["headers"][0]["value"] == nonce.upper()
        assert rendered["data"] == "id=41"

    def encrypt_once(nonce):
        payload = {"cookie": f"session={nonce}", "uid": 42, "items": [1, 2, 3]}
        assert aes_decrypt(aes_encrypt(payload, key), key) == payload

    def redact_once(nonce):
        url = f"https://example.invalid/{nonce[:8]}/login?token={nonce}"
        raw = f'Authorization: Bearer {nonce}\nCookie: sid={nonce}\n' + json.dumps({"password": nonce})
        safe_text = redact_text(raw, known=(nonce,))
        safe_url = redact_url(url, (nonce,))
        assert nonce not in safe_text and nonce not in safe_url
        assert "{{token}}" in safe_url and nonce[:8] in safe_url

    results = {}
    for name, run in (
        ("safe_eval_10k", eval_once),
        ("jinja_render_10k", render_once),
        ("mcrypto_roundtrip_10k", encrypt_once),
        ("har_redaction_10k", redact_once),
    ):
        start = time.perf_counter()
        for nonce in nonces:
            run(nonce)
        elapsed = time.perf_counter() - start
        results[name] = {"iterations": iterations, "unique_inputs": len(nonces),
                         "seconds": round(elapsed, 4), "ops_per_sec": round(iterations / elapsed, 2)}
    return results


async def _run_task_pipeline_async(num_tasks: int = 1000) -> Dict[str, Any]:
    """Run N realistic checkin tasks end-to-end through QueueWorker + SQLite + 0ms local HTTP server."""
    import queue
    import threading
    from aiohttp import web

    with tempfile.TemporaryDirectory(prefix="qd_bench_") as tmpdir:
        tmp_path = pathlib.Path(tmpdir)
        db_file = tmp_path / "bench.db"

        import config

        # Isolate persistent paths into temp directory so workspace stays spotless
        config.db_type = 'sqlite3'
        config.sqlite3.path = str(db_file)

        import db
        import db.basedb
        import libs.fetcher as fetcher_mod
        import run as run_mod
        import worker as worker_mod

        class QuietLogger:
            def info(self, *a, **kw): pass
            def warning(self, *a, **kw): pass
            def error(self, *a, **kw): pass
            def debug(self, *a, **kw): pass

        # Silence noisy per-task INFO/DEBUG logging during throughput measurement
        worker_mod.logger_worker.setLevel(40)  # ERROR
        fetcher_mod.logger_fetcher.setLevel(40)

        bound_db = db.basedb.engine.url
        if bound_db.get_backend_name() != "sqlite" or pathlib.Path(bound_db.database).resolve() != db_file.resolve():
            raise RuntimeError("Benchmark requires its own temporary SQLite engine")
        database = await run_mod._init_database(QuietLogger())

        # Local 0ms Mock HTTP Server isolated on its own daemon thread + event loop
        task_nonces = [secrets.token_hex(12) for _ in range(num_tasks)]
        expected_nonces = set(task_nonces)
        assert num_tasks > 0 and len(expected_nonces) == num_tasks
        seen_nonces = set()
        request_count = 0
        srv_ready: queue.Queue = queue.Queue()
        srv_stop_box: list = []

        def _run_mock_server():
            async def handle(req):
                nonlocal request_count
                request_count += 1
                seen_nonces.add(req.query.get('nonce'))
                return web.Response(
                    body=b'{"ok":true,"token":"tok123456","msg":"signed"}',
                    content_type="application/json",
                    charset="utf-8",
                )

            async def srv_main():
                mock_app = web.Application()
                mock_app.router.add_get("/checkin", handle)
                runner = web.AppRunner(mock_app, access_log=None)
                await runner.setup()
                site = web.TCPSite(runner, "127.0.0.1", 0)
                await site.start()
                bound_port = runner.addresses[0][1]
                stop_ev = asyncio.Event()
                loop = asyncio.get_running_loop()
                srv_stop_box.append((loop, stop_ev))
                srv_ready.put(bound_port)
                await stop_ev.wait()
                await runner.cleanup()

            asyncio.run(srv_main())

        srv_thread = threading.Thread(target=_run_mock_server, daemon=True)
        srv_thread.start()
        port = srv_ready.get(timeout=10.0)

        # Allow 127.0.0.1 ONLY inside this local synthetic benchmark while keeping SSRF validation active everywhere else
        orig_resolve_blocked = fetcher_mod.resolve_blocked_reason
        assert orig_resolve_blocked("169.254.169.254") != ""
        fetcher_mod.resolve_blocked_reason = (
            lambda host, public_only=False: "" if host == "127.0.0.1" else orig_resolve_blocked(host, public_only=public_only)
        )

        try:
            # Seed 1 user + 1 realistic template + N tasks (fixture setup only; outside timed region)
            await database.user.add("bench@example.com", "bench_password_123", "127.0.0.1")
            user_row = await database.user.get(email="bench@example.com", fields=("id",))
            userid = user_row["id"]

            tpl_rules = [
                {
                    "request": {
                        "method": "GET",
                        "url": f"http://127.0.0.1:{port}/checkin?nonce={{{{cookie}}}}",
                        "headers": [{"name": "X-Token", "value": "{{cookie}}"}],
                        "cookies": [],
                        "data": "",
                    },
                    "rule": {
                        "success_asserts": [{"re": '"ok":true', "from": "content"}],
                        "failed_asserts": [],
                        "extract_variables": [
                            {"name": "token_out", "re": '"token":"([^"]+)"', "from": "content"},
                            {"name": "__log__", "re": '"msg":"([^"]+)"', "from": "content"},
                        ],
                    },
                }
            ]
            enc_tpl = await database.user.encrypt(userid, tpl_rules)
            enc_vars = await database.user.encrypt(userid, ["cookie"])
            enc_init_env = await database.user.encrypt(userid, {"cookie": "sess_bench_001"})
            tplid = await database.tpl.add(
                userid=userid,
                har=await database.user.encrypt(userid, {}),
                tpl=enc_tpl,
                variables=enc_vars,
                init_env=enc_init_env,
                interval=86400,
            )

            now = time.time()
            newontime_val = json.dumps({"sw": True, "time": "00:10:00"})
            pushsw_val = json.dumps({"logen": False, "pushen": False})
            async with database.transaction() as sql_session:
                for nonce in task_nonces:
                    task_env = await database.user.encrypt(userid, {"cookie": nonce}, sql_session=sql_session)
                    tid = await database.task.add(tplid, userid, task_env, sql_session=sql_session)
                    await database.task.mod(
                        tid,
                        next=now - 10.0,
                        newontime=newontime_val,
                        pushsw=pushsw_val,
                        sql_session=sql_session,
                    )

            await database.flush()

            qw = worker_mod.QueueWorker(database)
            latencies: List[float] = []
            orig_do = qw.do
            done_event = asyncio.Event()

            async def observed_do(task, *, manual=False):
                t_start = time.perf_counter()
                res = await orig_do(task, manual=manual)
                latencies.append(time.perf_counter() - t_start)
                if len(latencies) >= num_tasks:
                    done_event.set()
                return res

            qw.do = observed_do

            t0 = time.perf_counter()
            producer_task = asyncio.create_task(qw.producer())
            runner_tasks = [asyncio.create_task(qw.runner(i)) for i in range(config.queue_num)]

            try:
                await asyncio.wait_for(done_event.wait(), timeout=120)
            finally:
                for job in (producer_task, *runner_tasks):
                    job.cancel()
                await asyncio.gather(producer_task, *runner_tasks, return_exceptions=True)

            # observed_do returns to runner on this loop before the event waiter resumes.
            await database.flush()
            with closing(sqlite3.connect(db_file.as_uri() + "?mode=rw", uri=True)) as writer:
                busy, frames, checkpointed = writer.execute("PRAGMA wal_checkpoint(FULL)").fetchone()
            if busy or frames < 0 or frames != checkpointed:
                raise RuntimeError(f"Incomplete WAL checkpoint: {busy=}, {frames=}, {checkpointed=}")
            with closing(sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True)) as reader:
                journal = reader.execute("PRAGMA journal_mode").fetchone()[0]
                tasklog_count, distinct_tasks, successes = reader.execute(
                    "SELECT COUNT(*), COUNT(DISTINCT t.id), SUM(l.success) "
                    "FROM tasklog l LEFT JOIN task t ON t.id = l.taskid"
                ).fetchone()
            if not (journal == "wal" and qw.failed == 0 and seen_nonces == expected_nonces
                    and qw.success == request_count == tasklog_count == distinct_tasks == successes == num_tasks):
                raise RuntimeError(
                    f"Benchmark conservation failed: {journal=}, {qw.success=}, {qw.failed=}, "
                    f"{request_count=}, {len(seen_nonces)=}, {tasklog_count=}, {distinct_tasks=}, {successes=}"
                )
            total_dt = time.perf_counter() - t0

            sorted_lat = sorted(latencies)
            p50 = sorted_lat[int(0.50 * (len(sorted_lat) - 1))] * 1000.0 if sorted_lat else 0.0
            p99 = sorted_lat[int(0.99 * (len(sorted_lat) - 1))] * 1000.0 if sorted_lat else 0.0

            return {
                "num_tasks": num_tasks,
                "success": qw.success,
                "failed": qw.failed,
                "http_requests_served": request_count,
                "unique_http_nonces": len(seen_nonces),
                "tasklog_rows": int(tasklog_count),
                "distinct_logged_tasks": distinct_tasks,
                "successful_tasklog_rows": successes,
                "journal_mode": journal,
                "wal_checkpoint": {"busy": busy, "frames": frames, "checkpointed": checkpointed},
                "verification": "full WAL checkpoint and fresh read-only SQLite connection before timer stop",
                "seconds": round(total_dt, 4),
                "tasks_per_sec": round(num_tasks / max(total_dt, 1e-9), 2),
                "task_p50_ms": round(p50, 3),
                "task_p99_ms": round(p99, 3),
            }
        finally:
            if "qw" in locals() and hasattr(qw, "fetcher") and hasattr(qw.fetcher, "close"):
                await qw.fetcher.close()
            fetcher_mod.resolve_blocked_reason = orig_resolve_blocked
            if srv_stop_box:
                srv_loop, stop_ev = srv_stop_box[0]
                srv_loop.call_soon_threadsafe(stop_ev.set)
                srv_thread.join(timeout=5.0)
            await db.basedb.engine.dispose()


def format_comparison(current: Dict[str, Any], baseline: Dict[str, Any]) -> str:
    """Format a readable comparison against a baseline JSON report."""
    lines = ["", "=== Comparison vs Baseline ==="]
    if current.get("workload") == baseline.get("workload") and baseline.get("workload"):
        cur_tp = current["task_pipeline"]
        base_tp = baseline["task_pipeline"]
        tp_speedup = cur_tp["tasks_per_sec"] / max(base_tp["tasks_per_sec"], 1e-9)
        lines.append(
            f"task_pipeline ({cur_tp['num_tasks']} tasks): "
            f"{base_tp['tasks_per_sec']} -> {cur_tp['tasks_per_sec']} tasks/s ({tp_speedup:.2f}x)"
        )

        for k, cur_m in current["microbenchmarks"].items():
            base_m = baseline["microbenchmarks"].get(k)
            if base_m:
                sp = cur_m["ops_per_sec"] / max(base_m["ops_per_sec"], 1e-9)
                lines.append(
                    f"{k}: {base_m['ops_per_sec']} -> {cur_m['ops_per_sec']} ops/s ({sp:.2f}x)"
                )
    else:
        lines.append("Workload or commit verification differs; throughput ratios are unavailable.")

    cur_cb = current["codebase"]
    base_cb = baseline["codebase"]
    for metric in (
        "repo_bytes",
        "non_test_total_loc",
        "non_test_py_loc",
        "static_bytes",
        "my_first_load_asset_count",
        "my_first_load_local_bytes",
    ):
        b_v = base_cb[metric]
        c_v = cur_cb[metric]
        delta_pct = ((c_v - b_v) / b_v * 100.0) if b_v else 0.0
        lines.append(f"{metric}: {b_v} -> {c_v} ({delta_pct:+.2f}%)")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark QD engine and codebase metrics")
    parser.add_argument("--tasks", type=int, default=1000, help="Number of tasks in pipeline benchmark")
    parser.add_argument("--iterations", type=int, default=10000, help="Microbenchmark iterations")
    parser.add_argument("--output", type=str, default="", help="Write JSON report to path")
    parser.add_argument("--compare", type=str, default="", help="Compare against baseline JSON path")
    args = parser.parse_args()

    if not __debug__ or args.tasks < 1 or args.iterations < 1:
        parser.error("positive sample sizes and unoptimized Python are required for verification")

    # Keep DB isolated BEFORE heavy imports inside microbenchmarks too
    with tempfile.TemporaryDirectory(prefix="qd_bench_init_") as tmp_init:
        import config

        config.db_type = 'sqlite3'
        config.sqlite3.path = str(pathlib.Path(tmp_init) / "init.db")
        codebase = measure_codebase_metrics()
        micro = bench_microbenchmarks(iterations=args.iterations)

    pipeline = asyncio.run(_run_task_pipeline_async(num_tasks=args.tasks))

    report = {
        "workload": "unique inputs and committed task identities verified inside the timed interval",
        "runtime": {"python": platform.python_version(), "os": platform.system(), "machine": platform.machine(),
                    "sqlite": sqlite3.sqlite_version},
        "codebase": codebase,
        "microbenchmarks": micro,
        "task_pipeline": pipeline,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))

    if args.compare:
        baseline = json.loads(pathlib.Path(args.compare).read_text(encoding="utf-8"))
        print(format_comparison(report, baseline))

    if args.output:
        out_path = pathlib.Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
