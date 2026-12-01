"""Reproducible benchmark harness for QD core engine, hot-path microbenchmarks, and codebase metrics."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import re
import socket
import statistics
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
    exclude_dirs = {
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".hypothesis",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
        ".venv",
        "venv",
    }
    code_exts = {".py", ".js", ".coffee", ".css", ".html", ".go", ".sh", ".ts", ".tsx"}

    total_files = 0
    total_bytes = 0
    non_test_total_loc = 0
    non_test_py_loc = 0
    non_test_frontend_loc = 0
    test_loc = 0

    for p in ROOT.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(ROOT)
        if any(part in exclude_dirs for part in rel.parts):
            continue
        rel_posix = rel.as_posix()
        # Exclude benchmark snapshot JSONs & planning docs so metrics measure the shipped project cleanly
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
    import libs.fetcher as fetcher_mod
    import libs.mcrypto as mcrypto_mod
    import libs.safe_eval as safe_eval_mod
    from libs.ai.har_redaction import known_credentials, redact_text, redact_url

    results: Dict[str, Any] = {}

    # 1. safe_eval (10,000 ops)
    ctx = {"a": 12, "items": ["x", "y", "z"], "ok": True}
    expr = "min(100, a * 3 + len(items)) if ok else 0"
    assert safe_eval_mod.unsafe_eval(expr, ctx) == 39
    t0 = time.perf_counter()
    for _ in range(iterations):
        safe_eval_mod.unsafe_eval(expr, ctx)
    dt = time.perf_counter() - t0
    results["safe_eval_10k"] = {
        "iterations": iterations,
        "seconds": round(dt, 4),
        "ops_per_sec": round(iterations / max(dt, 1e-9), 2),
    }

    # 2. Jinja template rendering via Fetcher.render (10,000 ops)
    fetcher = fetcher_mod.Fetcher()
    req_tpl = {
        "method": "POST",
        "url": "https://example.com/api/{{uid}}/checkin?t={{ts}}",
        "headers": [
            {"name": "Cookie", "value": "sid={{cookie}}"},
            {"name": "X-Sign", "value": "{{token | upper}}"},
        ],
        "cookies": [{"name": "csrf", "value": "{{token}}"}],
        "data": '{"id": {{uid}}, "ok": true}',
    }
    env = {
        "variables": {"uid": "1001", "ts": "1700000000", "cookie": "abc_xyz", "token": "tok_99"},
        "session": [],
    }
    fetcher.render(req_tpl, env)
    t0 = time.perf_counter()
    for _ in range(iterations):
        fetcher.render(req_tpl, env)
    dt = time.perf_counter() - t0
    results["jinja_render_10k"] = {
        "iterations": iterations,
        "seconds": round(dt, 4),
        "ops_per_sec": round(iterations / max(dt, 1e-9), 2),
    }

    # 3. mcrypto aes_encrypt + aes_decrypt roundtrip (10,000 ops)
    key = b"0123456789abcdef0123456789abcdef"  # exact 32-byte AES-256 key
    payload = {"cookie": "session=abc123xyz", "uid": 42, "items": [1, 2, 3]}
    ct = mcrypto_mod.aes_encrypt(payload, key)
    assert mcrypto_mod.aes_decrypt(ct, key) == payload
    t0 = time.perf_counter()
    for _ in range(iterations):
        c = mcrypto_mod.aes_encrypt(payload, key)
        mcrypto_mod.aes_decrypt(c, key)
    dt = time.perf_counter() - t0
    results["mcrypto_roundtrip_10k"] = {
        "iterations": iterations,
        "seconds": round(dt, 4),
        "ops_per_sec": round(iterations / max(dt, 1e-9), 2),
    }

    # 4. har_redaction (10,000 ops)
    sample_har_text = (
        'Authorization: Bearer secret_bearer_tok_12345\n'
        'Cookie: session=my_secret_cookie_val; csrf=csrf_tok_777\n'
        '{"username": "alice", "token": "api_tok_987654", "password": "pw_secret_val"}'
    )
    sample_url = "https://example.com/login?token=api_tok_987654&session=my_secret_cookie_val&next=/home"
    known = {"api_tok_987654", "my_secret_cookie_val", "secret_bearer_tok_12345"}
    t0 = time.perf_counter()
    for _ in range(iterations):
        redact_text(sample_har_text, known=known)
        redact_url(sample_url, known=known)
    dt = time.perf_counter() - t0
    results["har_redaction_10k"] = {
        "iterations": iterations,
        "seconds": round(dt, 4),
        "ops_per_sec": round(iterations / max(dt, 1e-9), 2),
    }

    return results


async def _run_task_pipeline_async(num_tasks: int = 1000) -> Dict[str, Any]:
    """Run N realistic checkin tasks end-to-end through QueueWorker + SQLite + 0ms local HTTP server."""
    import queue
    import threading
    import aiohttp
    from aiohttp import web

    with tempfile.TemporaryDirectory(prefix="qd_bench_") as tmpdir:
        tmp_path = pathlib.Path(tmpdir)
        db_file = tmp_path / "bench.db"

        import config

        # Isolate persistent paths into temp directory so workspace stays spotless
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

        database = await run_mod._init_database(QuietLogger())

        # Local 0ms Mock HTTP Server isolated on its own daemon thread + event loop
        request_count = 0
        srv_ready: queue.Queue = queue.Queue()
        srv_stop_box: list = []

        def _run_mock_server():
            async def handle(_req):
                nonlocal request_count
                request_count += 1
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
            import db.user as user_mod
            orig_pw_hash = user_mod.crypto.password_hash
            user_mod.crypto.password_hash = lambda word, salt=None, iterations=1000: orig_pw_hash(word, salt=salt, iterations=1000)
            try:
                await database.user.add("bench@example.com", "bench_password_123", "127.0.0.1")
            finally:
                user_mod.crypto.password_hash = orig_pw_hash
            user_row = await database.user.get(email="bench@example.com", fields=("id",))
            userid = user_row["id"]

            tpl_rules = [
                {
                    "request": {
                        "method": "GET",
                        "url": f"http://127.0.0.1:{port}/checkin?user={{{{cookie}}}}",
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
                for i in range(num_tasks):
                    task_env = await database.user.encrypt(userid, {"cookie": f"sess_{i}"}, sql_session=sql_session)
                    tid = await database.task.add(tplid, userid, task_env, sql_session=sql_session)
                    await database.task.mod(
                        tid,
                        next=now - 10.0,
                        newontime=newontime_val,
                        pushsw=pushsw_val,
                        sql_session=sql_session,
                    )

            if hasattr(database, "flush"):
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

            await asyncio.wait_for(done_event.wait(), timeout=120.0)
            # Wait briefly for runner bookkeeping increment / write batcher flush
            while (qw.success + qw.failed) < num_tasks:
                await asyncio.sleep(0.001)
            if hasattr(database, "flush"):
                await database.flush()
            total_dt = time.perf_counter() - t0

            for rt in runner_tasks:
                rt.cancel()
            producer_task.cancel()
            await asyncio.gather(producer_task, *runner_tasks, return_exceptions=True)

            # Verify DB tasklogs written
            logs_res = await database._execute(f"SELECT COUNT(*) FROM tasklog")
            tasklog_count = logs_res.scalar() or 0

            sorted_lat = sorted(latencies)
            p50 = sorted_lat[int(0.50 * (len(sorted_lat) - 1))] * 1000.0 if sorted_lat else 0.0
            p99 = sorted_lat[int(0.99 * (len(sorted_lat) - 1))] * 1000.0 if sorted_lat else 0.0

            return {
                "num_tasks": num_tasks,
                "success": qw.success,
                "failed": qw.failed,
                "http_requests_served": request_count,
                "tasklog_rows": int(tasklog_count),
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

    # Keep DB isolated BEFORE heavy imports inside microbenchmarks too
    with tempfile.TemporaryDirectory(prefix="qd_bench_init_") as tmp_init:
        import config

        config.sqlite3.path = str(pathlib.Path(tmp_init) / "init.db")
        codebase = measure_codebase_metrics()
        micro = bench_microbenchmarks(iterations=args.iterations)

    pipeline = asyncio.run(_run_task_pipeline_async(num_tasks=args.tasks))

    report = {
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
