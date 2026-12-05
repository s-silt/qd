"""Measure single-core screenshot-to-detections latency and install the fastest passing model."""

import argparse
import gc
import hashlib
import json
import os
import platform
import shutil
import tempfile
import time
from pathlib import Path

import numpy as np

from metrics import OPERATING_THRESHOLD
from runtime import atomic_json, cpu_session, file_identity, infer
from synth_ood_blind import frame_spec, generate_frame

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
BENCH_SEED = 86170319
WARMUP = 15
MEASURED = 100


def _display_path(path: Path) -> str:
    resolved = Path(path).resolve()
    try:
        return resolved.relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        return resolved.name


def make_screenshots():
    frames = [generate_frame(i, seed=BENCH_SEED)[0] for i in range(WARMUP + MEASURED)]
    digests = [hashlib.sha256(frame).digest() for frame in frames]
    if len(set(digests)) != len(frames):
        raise RuntimeError("Benchmark screenshots must be unique")
    specs = [frame_spec(i, BENCH_SEED) for i in range(WARMUP, WARMUP + MEASURED)]
    if {s.height for s in specs} != {640, 780, 840} or {s.encoding for s in specs} != {"PNG", "JPEG"}:
        raise RuntimeError("Benchmark corpus is missing a required resolution or format")
    return frames, hashlib.sha256(b"".join(digests)).hexdigest()


def time_candidate(path, frames):
    session = cpu_session(path)
    for frame in frames[:WARMUP]:
        infer(session, frame)
    ms = []
    gc_was_enabled = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        for frame in frames[WARMUP:]:
            start = time.perf_counter_ns()
            infer(session, frame)
            ms.append((time.perf_counter_ns() - start) / 1e6)
    finally:
        if gc_was_enabled:
            gc.enable()
    if len(ms) != MEASURED:
        raise ValueError("Expected exactly 100 timed screenshots")
    return {
        "e2e_100_p50_ms": float(np.median(ms)),
        "e2e_100_p95_ms": float(np.percentile(ms, 95)),
        "e2e_100_p99_ms": float(np.percentile(ms, 99)),
        "e2e_samples_ms": ms,
    }


def hard_gates(entry):
    return {
        "model_bytes": 0 < entry["model_bytes"] <= 3_500_000,
        "ood_map50": 0.88 <= entry["ood_map50"] <= 1,
        "ood_modal_point_in_box_hit_rate": 0.93 <= entry["ood_modal_point_in_box_hit_rate"] <= 1,
        "ood_modal_free_fpr": 0 <= entry["ood_modal_free_fpr"] < 0.015,
        "e2e_100_p99_ms": 0 < entry["e2e_100_p99_ms"] < 12.0,
    }


def verified_quality(entry, identity, split):
    if any(entry[key] != value for key, value in identity.items()):
        raise ValueError("ONNX size or SHA-256 differs from the blind-evaluated artifact")
    op = entry["modal_at_threshold"][f"{OPERATING_THRESHOLD:.2f}"]
    if (op["modal_frames"], op["modal_free_frames"]) != (
        split["counts"]["modal"],
        split["counts"]["modal_free"],
    ):
        raise ValueError("Modal evaluation denominators disagree with the cloud split")
    quality = {
        "ood_map50": entry["ood_map50"],
        "ood_modal_point_in_box_hit_rate": entry["ood_modal_point_in_box_hit_rate"],
        "ood_modal_free_fpr": entry["ood_modal_free_fpr"],
    }
    if (
        quality["ood_map50"] != entry["map50"]
        or quality["ood_modal_point_in_box_hit_rate"] != op["point_in_box_hit_rate"]
        or quality["ood_modal_free_fpr"] != op["modal_free_fpr"]
    ):
        raise ValueError("Quality metrics disagree with the operational threshold record")
    return quality


def install_verified(source, destination, identity):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as tmp:
        staged = Path(tmp.name)
        try:
            with source.open("rb") as src:
                shutil.copyfileobj(src, tmp)
            tmp.close()
            if file_identity(staged) != identity:
                raise ValueError("Selected ONNX changed after evaluation")
            os.replace(staged, destination)
        finally:
            staged.unlink(missing_ok=True)


def run(fp32, int8, cloud_report, deploy_to, output_json):
    import onnxruntime as ort

    paths = {"fp32": Path(fp32), "int8": Path(int8)}
    deploy_to, output_json, cloud_report = map(Path, (deploy_to, output_json, cloud_report))
    protected = {p.resolve() for p in (*paths.values(), cloud_report)}
    if output_json.resolve() in protected | {deploy_to.resolve()} or deploy_to.resolve() in protected:
        raise ValueError("Choose distinct inputs, deployment destination and report path")
    cloud = json.loads(cloud_report.read_text(encoding="utf-8"))
    split = cloud["blind_ood"]
    modal, free = split["counts"]["modal"], split["counts"]["modal_free"]
    if (
        cloud["schema"] != "c4_gui_grounding_v1"
        or split["frames"] < 4000
        or modal + free != split["frames"]
        or min(modal, free) <= 0
        or split["operating_threshold"] != OPERATING_THRESHOLD
    ):
        raise ValueError("Expected a completed C4 blind evaluation at the deployment threshold")
    frames, digest = make_screenshots()
    candidates = {}
    for tag, path in paths.items():
        entry = candidates[tag] = {"path": _display_path(path), "passing": False}
        try:
            identity = file_identity(path)
            entry.update(identity)
            entry.update(verified_quality(cloud["models"][tag], identity, split))
            entry.update(time_candidate(path, frames))
            if file_identity(path) != identity:
                raise ValueError("Model changed during the benchmark")
            checks = hard_gates(entry)
            entry.update(gates=checks, passing=all(checks.values()))
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            entry["error"] = str(exc)
        except Exception as exc:
            # ORT exposes native exceptions specific to its installed version.
            if not type(exc).__module__.startswith("onnxruntime"):
                raise
            entry["error"] = str(exc)
    eligible = [tag for tag in candidates if candidates[tag]["passing"]]
    selected = min(eligible, key=lambda tag: candidates[tag]["e2e_100_p99_ms"]) if eligible else None
    report = {
        "seed": BENCH_SEED,
        "corpus_sha256": digest,
        "warmup": WARMUP,
        "unique_timed_frames": MEASURED,
        "execution": "CPUExecutionProvider / ORT_SEQUENTIAL / intra=1 / inter=1",
        "processor": platform.machine() or "x86_64",
        "onnxruntime": ort.__version__,
        "numpy": np.__version__,
        "operating_threshold": OPERATING_THRESHOLD,
        "cloud_report": _display_path(cloud_report),
        "candidates": candidates,
        "selected": selected,
        "deployed_to": None,
    }
    if selected:
        identity = {k: candidates[selected][k] for k in ("sha256", "model_bytes")}
        try:
            install_verified(paths[selected], deploy_to, identity)
        except (OSError, ValueError) as exc:
            report["deployment_error"] = str(exc)
        else:
            report["deployed_to"] = _display_path(deploy_to)
    atomic_json(output_json, report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for tag in ("fp32", "int8"):
        parser.add_argument(
            "--" + tag, type=Path, default=HERE / "results" / f"app_gui_grounding_v1_{tag}.onnx"
        )
    parser.add_argument(
        "--cloud-report", type=Path, default=HERE / "results" / "cloud_training_and_ood.json"
    )
    parser.add_argument(
        "--deploy-to", type=Path, default=HERE.parents[1] / "libs/ml_artifacts/app_gui_grounding_v1.onnx"
    )
    parser.add_argument("--output-json", type=Path, default=HERE / "results/local_benchmark.json")
    args = parser.parse_args()
    report = run(args.fp32, args.int8, args.cloud_report, args.deploy_to, args.output_json)
    for tag, entry in report["candidates"].items():
        print(tag, "P99 ms", entry.get("e2e_100_p99_ms"), entry.get("gates", entry.get("error")))
    print("Selected", report["selected"], "deployed to", report["deployed_to"], "report", args.output_json)
    return 0 if report["deployed_to"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
