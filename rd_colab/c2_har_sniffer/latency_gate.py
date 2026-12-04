"""Measure the preregistered public latency gate in three independent, single-core processes."""

import argparse
import hashlib
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys

from local_eval import quantiles

HERE = Path(__file__).resolve().parent


def measure(model):
    model = model.resolve(strict=True)
    started = datetime.now(timezone.utc).isoformat()
    protocol = json.loads((HERE / "results/robust-protocol.json").read_text("utf8"))
    digest = hashlib.sha256(model.read_bytes()).hexdigest()
    samples, rounds = [], []
    for i in range(3):
        command = [sys.executable, str(HERE / "local_eval.py"), "--model", str(model),
                   "--cpu", "0", "--runs", "150", "--record-samples"]
        result = subprocess.run(command, text=True, capture_output=True, encoding="utf8",
                                env=dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8"))
        if result.returncode:
            raise RuntimeError(result.stderr or result.stdout)
        run = json.loads(result.stdout)
        batch = run["latency_by_batch"]["500"]
        actual = batch.pop("public_wall_ns")
        run["latency_by_batch"]["1"].pop("public_wall_ns")
        if (run["model"]["sha256"] != digest or run["affinity"]["pinned_to"] != [0]
                or run["runtime"]["providers"] != ["CPUExecutionProvider"]
                or run["runtime"]["intra_op_threads"] != 1 or run["runtime"]["inter_op_threads"] != 1
                or run["runtime"]["execution"] != "sequential" or run["warmup_batches_per_size"] != 10
                or run["summary_sha256"] != protocol["timing_corpus_sha256"]
                or (sys.platform == "win32" and run["affinity"]["priority"] != "NORMAL_PRIORITY_CLASS")
                or len(actual) != 150 or min(actual) <= 0
                or sum(batch["prediction_counts"].values()) != 500 * len(actual)
                or quantiles(actual) != batch["public_class_counts_ms"]):
            raise ValueError("The public benchmark did not satisfy the registered protocol")
        samples.extend(actual)
        rounds.append({"round": i + 1, "latency_by_batch": run["latency_by_batch"],
                       "public_500_wall_ns": actual})
    if len(samples) != 450:
        raise ValueError("Missing latency measurements")
    ordered = sorted(samples)
    p99_ns = ordered[math.ceil(.99 * len(ordered)) - 1]
    host = run["environment"]
    target = (host["python_platform"] == "win-amd64" and host["native_machine"] == "ARM64"
              and host["python"].startswith("3.12."))
    root = HERE.parents[1]
    paths = [HERE / "local_eval.py", HERE / "latency_gate.py",
             *(root / "libs/ml_artifacts" / name for name in ("inference.py", "features.py", "batch.py"))]
    return {"started_utc": started, "finished_utc": datetime.now(timezone.utc).isoformat(),
            "source_sha256": {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},
            "model": run["model"], "environment": host, "affinity": run["affinity"],
            "runtime": run["runtime"], "registered_host": target,
            "input_sha256": run["summary_sha256"], "inputs": run["summary_rows"],
            "warmup_per_size_per_process": 10, "repetitions": rounds,
            "pooled_public_500_ms": quantiles(samples), "pooled_public_500_p99_ns": p99_ns,
            "percentile_method": "nearest rank on 450 warm public wall times",
            "within_15ms": p99_ns < 15_000_000,
            "latency_gate_passed": bool(target and p99_ns < 15_000_000),
            "real_world_false_negative_rate": None}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    opts = parser.parse_args()
    print(json.dumps(measure(opts.model), indent=2))
