"""Local CPU single-core end-to-end latency benchmark & candidate selection for C1.

Measures both FP32 and Static INT8 ONNX candidates on 200 unique blind OOD JPEG images per head
with intra_op_num_threads=1, including Pillow JPEG decode, Resize, NumPy float32 normalization,
and ORT CPU inference through the public libs.ml_artifacts.inference entrypoints.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import math
import os
import platform
import shutil
import sys
import sysconfig
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from libs.ml_artifacts import inference
from rd_colab.c1_vision_reg.synth_ood_blind import OOD_DEFAULT_SEED, generate_ood_suite


def _native_machine() -> str:
    if sys.platform == "win32":
        import ctypes
        machine, native = ctypes.c_ushort(), ctypes.c_ushort()
        check = getattr(ctypes.windll.kernel32, "IsWow64Process2", None)
        if check and check(ctypes.c_void_p(-1), ctypes.byref(machine), ctypes.byref(native)):
            return {0xAA64: "ARM64", 0x8664: "AMD64", 0x014C: "x86"}.get(native.value, hex(native.value))
    return platform.machine()


def _pin_single_core(core: int = 0) -> Dict[str, Any]:
    try:
        import psutil
        proc = psutil.Process()
        allowed = proc.cpu_affinity()
        chosen = core if core in allowed else allowed[0]
        proc.cpu_affinity([chosen])
        return {"allowed_before": allowed, "pinned_to": proc.cpu_affinity()}
    except Exception as exc:
        return {"pinned_to": None, "reason": type(exc).__name__}


def _quantiles_ms(ns_samples: List[int]) -> Dict[str, float]:
    ordered = sorted(ns_samples)
    n = len(ordered)
    return {
        "p50": round(ordered[math.ceil(0.50 * n) - 1] / 1e6, 4),
        "p95": round(ordered[math.ceil(0.95 * n) - 1] / 1e6, 4),
        "p99": round(ordered[math.ceil(0.99 * n) - 1] / 1e6, 4),
        "mean": round((sum(ordered) / n) / 1e6, 4),
        "max": round(ordered[-1] / 1e6, 4),
    }


def benchmark_candidate(
    model_path: Path,
    warmup_patch: List[bytes],
    warmup_rot: List[bytes],
    bench_patch: List[Any],
    bench_rot: List[Any],
) -> Dict[str, Any]:
    raw_blob = model_path.read_bytes()
    size_bytes = len(raw_blob)
    sha256_hex = hashlib.sha256(raw_blob).hexdigest()

    # Reset inference module cache and warm up
    inference._vision_cache = (None, None)
    inference._vision_stat_at = 0.0

    for b in warmup_patch:
        inference.estimate_patch_offset(b, conf_threshold=0.0, model_path=model_path)
    for b in warmup_rot:
        inference.estimate_rotation_angle(b, conf_threshold=0.0, model_path=model_path)

    gc.collect()
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        patch_ns: List[int] = []
        px_errs: List[float] = []
        for raw_bytes, meta in bench_patch:
            t0 = time.perf_counter_ns()
            res = inference.estimate_patch_offset(raw_bytes, width=300.0, conf_threshold=0.0, model_path=model_path)
            t1 = time.perf_counter_ns()
            if res is None:
                raise RuntimeError(f"estimate_patch_offset returned None during benchmark for {model_path.name}")
            patch_ns.append(t1 - t0)
            px_errs.append(abs(float(res["x_px"]) - meta["x_px_300"]))

        rot_ns: List[int] = []
        ang_errs: List[float] = []
        for raw_bytes, meta in bench_rot:
            t0 = time.perf_counter_ns()
            res = inference.estimate_rotation_angle(raw_bytes, conf_threshold=0.0, model_path=model_path)
            t1 = time.perf_counter_ns()
            if res is None:
                raise RuntimeError(f"estimate_rotation_angle returned None during benchmark for {model_path.name}")
            rot_ns.append(t1 - t0)
            diff = abs(((float(res["angle_deg"]) - meta["theta_deg"] + 180.0) % 360.0) - 180.0)
            ang_errs.append(diff)
    finally:
        if gc_was_enabled:
            gc.enable()

    pooled_ns = patch_ns + rot_ns
    patch_q = _quantiles_ms(patch_ns)
    rot_q = _quantiles_ms(rot_ns)
    pooled_q = _quantiles_ms(pooled_ns)

    return {
        "file": model_path.name,
        "model_bytes": size_bytes,
        "model_mb": round(size_bytes / (1024.0 * 1024.0), 4),
        "model_sha256": sha256_hex,
        "size_gate_passed": size_bytes <= inference.MAX_VISION_MODEL_BYTES,
        "patch_200_ms": patch_q,
        "rot_200_ms": rot_q,
        "pooled_400_ms": pooled_q,
        "worst_head_p99_ms": max(patch_q["p99"], rot_q["p99"]),
        "local_200_patch_hit_4px": round(sum(e <= 4.0 for e in px_errs) / len(px_errs), 6),
        "local_200_rot_mae_deg": round(sum(ang_errs) / len(ang_errs), 4),
        "local_200_rot_hit_8deg": round(sum(e <= 8.0 for e in ang_errs) / len(ang_errs), 6),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fp32", type=Path, required=True)
    parser.add_argument("--int8", type=Path, required=True)
    parser.add_argument("--cloud-report", type=Path, required=True)
    parser.add_argument("--deploy-to", type=Path, default=ROOT / "libs" / "ml_artifacts" / "vision_reg_v1.onnx")
    parser.add_argument("--output-json", type=Path, default=HERE / "results" / "local_benchmark.json")
    parser.add_argument("--pin-core", type=int, default=None, help="Optional logical core index to pin")
    args = parser.parse_args()

    for env_k in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[env_k] = "1"
    affinity = _pin_single_core(args.pin_core) if args.pin_core is not None else {"pinned_to": None, "mode": "ort_single_thread"}

    import numpy as np
    import onnxruntime as ort
    from PIL import Image

    # Generate 15 warmup + 200 unique blind OOD images per head outside the timer
    patch_all, rot_all = generate_ood_suite(n_patch=215, n_rot=215, seed=OOD_DEFAULT_SEED + 777)
    warmup_patch = [b for b, _ in patch_all[:15]]
    warmup_rot = [b for b, _ in rot_all[:15]]
    bench_patch = patch_all[15:]
    bench_rot = rot_all[15:]

    assert len({hashlib.sha256(b).hexdigest() for b, _ in bench_patch}) == 200
    assert len({hashlib.sha256(b).hexdigest() for b, _ in bench_rot}) == 200

    cloud_data = json.loads(args.cloud_report.read_text(encoding="utf-8"))
    cloud_cands = cloud_data.get("candidates", cloud_data)

    fp32_res = benchmark_candidate(args.fp32, warmup_patch, warmup_rot, bench_patch, bench_rot)
    int8_res = benchmark_candidate(args.int8, warmup_patch, warmup_rot, bench_patch, bench_rot)

    local_cands = {"fp32": fp32_res, "int8": int8_res}
    eligible = []
    for key, lres in local_cands.items():
        cres = cloud_cands[key]
        ood_ok = (
            cres["ood_patch_hit_4px"] >= 0.93
            and cres["ood_rot_mae_deg"] <= 4.0
            and cres["ood_rot_hit_8deg"] >= 0.92
        )
        size_ok = lres["model_bytes"] <= inference.MAX_VISION_MODEL_BYTES
        lat_ok = lres["worst_head_p99_ms"] < 8.0 and lres["pooled_400_ms"]["p99"] < 8.0
        lres["ood_gate_passed"] = ood_ok
        lres["latency_gate_passed"] = lat_ok
        lres["all_gates_passed"] = bool(size_ok and ood_ok and lat_ok)
        if lres["all_gates_passed"]:
            eligible.append((lres["worst_head_p99_ms"], lres["pooled_400_ms"]["p99"], key))

    selected = None
    if eligible:
        eligible.sort()
        selected = eligible[0][2]
        src = args.fp32 if selected == "fp32" else args.int8
        args.deploy_to.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, args.deploy_to)

    report = {
        "measured_utc": datetime.now(timezone.utc).isoformat(),
        "environment": {
            "python": platform.python_version(),
            "python_platform": sysconfig.get_platform(),
            "native_machine": _native_machine(),
            "os": platform.platform(),
            "logical_cpus": os.cpu_count(),
            "onnxruntime": ort.__version__,
            "numpy": np.__version__,
            "pillow": Image.__version__,
        },
        "affinity": affinity,
        "protocol": {
            "intra_op_num_threads": 1,
            "inter_op_num_threads": 1,
            "warmup_images_per_head": 15,
            "unique_blind_images_per_head": 200,
            "includes_jpeg_decode_resize_and_numpy_norm": True,
            "max_model_bytes": inference.MAX_VISION_MODEL_BYTES,
            "latency_p99_limit_ms": 8.0,
        },
        "local_candidates": local_cands,
        "cloud_ood_summary": cloud_cands,
        "selected_variant": selected,
        "deployed_path": args.deploy_to.relative_to(ROOT).as_posix() if selected else None,
        "deployed_bytes": args.deploy_to.stat().st_size if selected and args.deploy_to.exists() else None,
        "deployed_sha256": hashlib.sha256(args.deploy_to.read_bytes()).hexdigest() if selected and args.deploy_to.exists() else None,
    }
    args.output_json.parent.mkdir(parents=True, exist_ok=True)
    args.output_json.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
