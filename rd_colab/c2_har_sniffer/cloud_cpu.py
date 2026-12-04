"""Run the complete public classifier on one Colab CPU, independently of local timing."""

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from local_eval import quantiles


HERE = Path(__file__).resolve().parent


def measure(model, expected_sha, corpus_sha):
    model = model.resolve(strict=True)
    digest = hashlib.sha256(model.read_bytes()).hexdigest()
    if digest != expected_sha:
        raise ValueError("Cloud candidate does not match the frozen model")
    core = min(os.sched_getaffinity(0))
    started = datetime.now(timezone.utc).isoformat()
    all_times, repetitions = [], []
    for _ in range(3):
        command = [sys.executable, str(HERE / "local_eval.py"), "--model", str(model),
                   "--cpu", str(core), "--runs", "150", "--record-samples"]
        completed = subprocess.run(command, check=True, capture_output=True, text=True, encoding="utf8")
        run = json.loads(completed.stdout)
        batch = run["latency_by_batch"]["500"]
        times = batch.pop("public_wall_ns")
        run["latency_by_batch"]["1"].pop("public_wall_ns")
        runtime, affinity = run["runtime"], run["affinity"]
        if (len(times) != 150 or min(times) <= 0 or quantiles(times) != batch["public_class_counts_ms"]
                or sum(batch["prediction_counts"].values()) != 500 * len(times)
                or run["model"]["sha256"] != digest or run["summary_sha256"] != corpus_sha
                or run["warmup_batches_per_size"] != 10 or run["summary_rows"] != 1024
                or affinity["pinned_to"] != [core] or affinity["priority"] != "0"
                or runtime["providers"] != ["CPUExecutionProvider"]
                or runtime["execution"] != "sequential"
                or runtime["intra_op_threads"] != 1 or runtime["inter_op_threads"] != 1):
            raise ValueError("Cloud public-entry measurements did not satisfy the registered protocol")
        repetitions.append({"round": len(repetitions) + 1, "latency_by_batch": run["latency_by_batch"],
                            "public_500_wall_ns": times})
        all_times.extend(times)
    p99 = sorted(all_times)[math.ceil(.99 * len(all_times)) - 1]
    return {
        "measurement_host": "Google Colab", "started_utc": started,
        "finished_utc": datetime.now(timezone.utc).isoformat(), "environment": run["environment"],
        "model": run["model"], "feature_count": run["feature_count"], "affinity": affinity, "runtime": runtime,
        "input_sha256": corpus_sha, "inputs": run["summary_rows"], "warmup_per_size_per_process": 10,
        "percentile_method": "nearest rank on all 450 warm public wall times", "repetitions": repetitions,
        "pooled_public_500_ms": quantiles(all_times), "pooled_public_500_p99_ns": p99,
        "cloud_p99_below_15ms": p99 < 15_000_000, "real_world_false_negative_rate": None,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--model-sha256", required=True)
    parser.add_argument("--corpus-sha256", required=True)
    args = parser.parse_args()
    print(json.dumps(measure(args.model, args.model_sha256, args.corpus_sha256), indent=2))
