"""Time a local ONNX classifier on redacted summaries. No HAR or network input."""

import argparse
import gc
import hashlib
import json
import math
import os
import platform
import random
import statistics
import subprocess
import sys
import sysconfig
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SEED = 20261204
METHODS = ("GET", "POST", "HEAD", "OPTIONS", "PUT", "DELETE", "PATCH", "OTHER")
MIMES = ("json", "html", "image", "text", "binary", "other")
COUNTS = {
    "request_bytes": 2**24, "response_bytes": 2**24,
    "request_depth": 32, "response_depth": 32, "request_keys": 256, "response_keys": 256,
    "header_count": 128, "set_cookie_count": 64,
}
FIELDS = {"method", "status", "mime", "route_shape", "header_name_entropy", "cookie_changed", "redirected", *COUNTS}
IDLE_RECORD = "QD_IDLE_SAMPLE "


def synthetic_rows():
    """A fixed, shuffled mix of four types of traffic, generated outside the timers."""
    from synthetic import group_settings, sample

    rng = random.Random(SEED)
    sites = [group_settings(rng, held_out=False) for _ in range(32)]
    labels = list(range(4)) * 256
    rng.shuffle(labels)
    rows = [sample(rng, rng.choice(sites), label, held_out=False)[0] for label in labels]
    if len({json.dumps(row, sort_keys=True) for row in rows}) != len(rows):
        raise ValueError("Timing corpus contains duplicate summaries")
    return rows


def read_summaries(path):
    if path is None:
        return synthetic_rows()
    if path.stat().st_size > 32 * 1024**2:
        raise ValueError("Summary JSON exceeds 32 MiB")
    rows = json.loads(path.read_bytes())
    if not isinstance(rows, list) or len(rows) < 500:
        raise ValueError("Expected a JSON array with at least 500 redacted summaries")
    for idx, row in enumerate(rows):
        # Only these fields can cross the evaluation boundary. In particular,
        # never accept arbitrary names/values from a raw URL, header or body.
        valid = isinstance(row, dict) and bool(row) and row.keys() <= FIELDS
        if valid:
            shape = row.get("route_shape", "")
            entropy = row.get("header_name_entropy", 0)
            status = row.get("status", 200)
            valid = (
                row.get("method", "OTHER") in METHODS and row.get("mime", "other") in MIMES
                and type(status) is int and 100 <= status <= 599
                and type(shape) is str and len(shape) <= 128 and all(c in "ANXRP/.-_" for c in shape)
                and all(type(row[key]) is int and row[key] >= 0 for key in COUNTS if key in row)
                and type(entropy) in (float, int) and 0 <= entropy <= 8
                and all(type(row[k]) is bool for k in ("cookie_changed", "redirected") if k in row)
            )
        if not valid:
            raise ValueError(f"Row {idx} does not match the redacted protocol-summary schema")
    return rows


def pin_cpu(requested):
    import psutil

    process = psutil.Process()
    try:
        allowed = process.cpu_affinity()
        core = allowed[0] if requested is None else requested
        if core not in allowed:
            raise ValueError("Requested logical CPU is outside the process affinity mask")
        process.cpu_affinity([core])
        pinned = process.cpu_affinity()
        if pinned != [core]:
            raise RuntimeError("Could not verify single-CPU affinity")
    except (AttributeError, NotImplementedError, psutil.AccessDenied) as exc:
        if requested is not None:
            raise ValueError("Requested CPU affinity is unavailable") from exc
        return {"allowed_before": None, "pinned_to": None, "reason": type(exc).__name__}
    priority = process.nice()
    return {"allowed_before": allowed, "pinned_to": pinned,
            "priority": getattr(priority, "name", str(priority))}


def native_machine():
    if sys.platform == "win32":
        import ctypes
        machine, native = ctypes.c_ushort(), ctypes.c_ushort()
        check = getattr(ctypes.windll.kernel32, "IsWow64Process2", None)
        if check and check(ctypes.c_void_p(-1), ctypes.byref(machine), ctypes.byref(native)):
            return {0xAA64: "ARM64", 0x8664: "AMD64", 0x014C: "x86"}.get(native.value, hex(native.value))
    return platform.machine()


def quantiles(ns):
    samples = sorted(ns)
    return {f"p{p}": round(samples[math.ceil(len(samples) * p / 100) - 1] / 1e6, 6) for p in (50, 99)}


def time_model(path, rows, runs, *, record_samples=False):
    import numpy as np
    import onnxruntime as ort
    from libs.ml_artifacts.features import FEATURE_COUNT, LABELS, encode_summary
    from libs.ml_artifacts.inference import class_counts

    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    blob = path.read_bytes()
    session = ort.InferenceSession(blob, sess_options=options, providers=["CPUExecutionProvider"])
    if session.get_providers() != ["CPUExecutionProvider"] or len(LABELS) != 4:
        raise ValueError("Expected only CPUExecutionProvider and four output classes")
    inp, = session.get_inputs()
    out, = session.get_outputs()
    for node, width in ((inp, FEATURE_COUNT), (out, len(LABELS))):
        if (node.type != "tensor(float)" or len(node.shape) != 2 or
                isinstance(node.shape[0], int) or node.shape[1] != width):
            raise ValueError("Model must expose a dynamic batch of float features and four float logits")

    report = {}
    for size in (1, 500):
        totals, inference, public = [], [], []
        counts = np.zeros(len(LABELS), dtype=np.int64)
        for attempt in range(runs + 10):
            offset = attempt * 37 % len(rows)
            batch = [rows[(offset + i) % len(rows)] for i in range(size)]
            start = time.perf_counter_ns()
            features = np.asarray([encode_summary(row) for row in batch], dtype=np.float32)
            feed = {inp.name: features}
            infer_start = time.perf_counter_ns()
            logits, = session.run([out.name], feed)
            stop = time.perf_counter_ns()
            if logits.shape != (size, 4) or logits.dtype != np.float32 or not np.isfinite(logits).all():
                raise ValueError("Unexpected runtime output")
            expected_counts = dict(zip(LABELS, np.bincount(logits.argmax(1), minlength=len(LABELS)).tolist()))
            public_start = time.perf_counter_ns()
            aggregated = class_counts(batch, model_path=path)
            public_stop = time.perf_counter_ns()
            if aggregated != expected_counts or sum(aggregated.values()) != size:
                raise ValueError("Public classifier returned incomplete or inconsistent counts")
            if attempt >= 10:
                public.append(public_stop - public_start)
                totals.append(stop - start)
                inference.append(stop - infer_start)
                counts += np.bincount(logits.argmax(axis=1), minlength=len(LABELS))
        report[str(size)] = {
            "feature_and_inference_ms": quantiles(totals), "inference_only_ms": quantiles(inference),
            "public_class_counts_ms": quantiles(public),
            "prediction_counts": dict(zip(LABELS, counts.tolist())),
        }
        if record_samples:
            report[str(size)]["public_wall_ns"] = public
    return {
        "model": {"bytes": len(blob), "sha256": hashlib.sha256(blob).hexdigest()},
        "runtime": {"ort": ort.__version__, "numpy": np.__version__, "providers": session.get_providers(),
                    "intra_op_threads": session.get_session_options().intra_op_num_threads,
                    "inter_op_threads": session.get_session_options().inter_op_num_threads, "execution": "sequential"},
        "summary_rows": len(rows), "warmup_batches_per_size": 10, "measured_batches_per_size": runs,
        "summary_sha256": hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        "feature_count": FEATURE_COUNT, "percentile_method": "nearest rank", "latency_by_batch": report,
        "scope": "Warm single-core CPU. The public class_counts timer includes file metadata lookup, feature encoding, "
                 "float32 conversion, runtime, output validation and result aggregation. JSON I/O and initial model load are separate.",
        "real_world_false_negative_rate": None,
    }


def idle_child(root):
    import psutil
    import types

    sys.path.insert(0, str(root))
    # A Git archive has no bytecode caches; make the working checkout use
    # the same cold-source import path. The child is launched with -B.
    sys.pycache_prefix = str(Path.cwd() / "unused-pycache")
    # Apply the same instance-independent configuration to both checkouts.
    sys.modules["local_config"] = types.ModuleType("local_config")
    observed = set()
    model_opens = 0

    class ObserveImports:
        def find_spec(self, fullname, path=None, target=None):
            top = fullname.partition(".")[0]
            if top in ("onnxruntime", "torch"):
                observed.add(top)
            return None

    def audit(event, args):
        nonlocal model_opens
        if event == "open" and isinstance(args[0], (str, bytes)):
            if os.fsdecode(args[0]).lower().endswith((".onnx", ".ort")):
                model_opens += 1

    sys.meta_path.insert(0, ObserveImports())
    sys.addaudithook(audit)
    from db import DB
    from web.app import Application
    from worker import QueueWorker

    database = DB()
    application = Application(database)
    worker = QueueWorker(database)
    if application.db is not database or worker.db is not database:
        raise RuntimeError("Idle QD components failed to initialize")
    gc.collect()
    loaded = sorted(set(sys.modules).intersection(("onnxruntime", "torch")))
    return {"rss_bytes": psutil.Process().memory_info().rss, "model_open_events": model_opens,
            "ml_import_events": sorted(observed), "ml_modules_loaded": loaded}


def measure_idle(baseline, repeats):
    roots = {"current": ROOT}
    if baseline is not None:
        roots["baseline"] = baseline.resolve(strict=True)
    if len(set(roots.values())) != len(roots):
        raise ValueError("Baseline and current source directories must be different")
    for root in roots.values():
        if not (root / "worker.py").is_file() or not (root / "web/app.py").is_file():
            raise ValueError("Expected a QD source checkout")
    env = dict(os.environ, AES_KEY="local-eval-fixture", COOKIE_SECRET="local-eval-fixture",
               DB_TYPE="sqlite3", QD_DEBUG="false", AUTO_RELOAD="false", DISPLAY_IMPORT_WARNING="false")
    samples = {key: [] for key in roots}
    with tempfile.TemporaryDirectory(prefix="qd-c2-idle-") as cwd:
        for i in range(repeats):
            order = list(roots) if i % 2 == 0 else list(reversed(roots))
            for label in order:
                cmd = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--idle-child", str(roots[label])]
                proc = subprocess.run(cmd, text=True, encoding="utf-8", capture_output=True,
                                      cwd=cwd, env=env, check=True, timeout=90)
                records = [line[len(IDLE_RECORD):] for line in proc.stdout.splitlines() if line.startswith(IDLE_RECORD)]
                if len(records) != 1:
                    raise RuntimeError("Idle worker did not return exactly one measurement")
                sample = json.loads(records[0])
                if sample["model_open_events"] or sample["ml_import_events"] or sample["ml_modules_loaded"]:
                    raise RuntimeError(f"Idle ML load detected for {label}: {sample}")
                samples[label].append(sample["rss_bytes"])
    result = {label: {"samples_bytes": values, "median_bytes": statistics.median(values),
                      "model_open_events": 0, "ml_import_events": [], "ml_modules_loaded": []}
              for label, values in samples.items()}
    if baseline is not None:
        result["median_difference_bytes"] = result["current"]["median_bytes"] - result["baseline"]["median_bytes"]
    result["scope"] = "Fresh processes construct Application(DB) and QueueWorker(DB) with matched cold-source " \
                      "imports, without serving requests. " \
                      "Python open/import events and sys.modules are observed. RSS is process working set; " \
                      "between-process variance limits precision."
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record-samples", action="store_true", help="include measured public wall times for pooling across independent processes")
    parser.add_argument("--model", type=Path, help="local self-contained ONNX classifier")
    parser.add_argument("--summaries", type=Path, help="JSON array of at least 500 redacted summaries")
    parser.add_argument("--runs", type=int, default=150, help="timed repeats per batch size, minimum 100")
    parser.add_argument("--cpu", type=int, help="logical CPU, default is the first allowed CPU")
    parser.add_argument("--idle-only", action="store_true", help="run the fresh-process idle probe alone")
    parser.add_argument("--baseline-root", type=Path, help="pre-change QD checkout for the paired idle probe")
    parser.add_argument("--idle-runs", type=int, default=5, help="fresh interpreter starts per checkout")
    parser.add_argument("--idle-child", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.idle_child:
        print(IDLE_RECORD + json.dumps(idle_child(args.idle_child)))
        return
    if not args.idle_only and not args.model:
        parser.error("--model is required for inference timing")
    if args.runs < 100 or args.idle_runs < 1:
        parser.error("use at least 100 timed batches per size and one idle sample")
    sys.path.insert(0, str(ROOT))
    report = {}
    if args.idle_only or args.baseline_root:
        report["idle"] = measure_idle(args.baseline_root, args.idle_runs)
    if not args.idle_only:
        report["affinity"] = pin_cpu(args.cpu)
        for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
            os.environ[name] = "1"
        report["environment"] = {"python": platform.python_version(), "python_platform": sysconfig.get_platform(),
                                 "native_machine": native_machine(), "os": platform.platform(),
                                 "logical_cpus": os.cpu_count()}
        report["input"] = "redacted JSON summaries" if args.summaries else f"synthetic timing summaries, seed {SEED}"
        report.update(time_model(args.model, read_summaries(args.summaries), args.runs, record_samples=args.record_samples))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
