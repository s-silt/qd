"""Reconstruct the frozen 14-feature experiment outside the application checkout."""

import argparse
import hashlib
import json
import shutil
import subprocess
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
RD = Path("rd_colab/c2_har_sniffer")
ML = Path("libs/ml_artifacts")
RESULTS = ROOT / RD / "results"
WEIGHT = "har_sniffer_v1_int8.onnx"


def read_record(name):
    return json.loads((RESULTS / f"compact-{name}.json").read_bytes())


def prepare(dest):
    dest = dest.resolve()
    if dest.is_relative_to(ROOT):
        raise ValueError("Select a new directory outside the application checkout")
    dest.mkdir(parents=True, exist_ok=False)

    def copy(source, relative):
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

    base = [Path("libs/__init__.py")]
    base.extend(ML / f"{name}.py" for name in ("__init__", "features", "batch", "inference"))
    base.extend(RD / f"{name}.py" for name in (
        "robust_train", "noise_augment", "synthetic", "train", "verify_robust",
        "latency_gate", "local_eval", "cloud_cpu",
    ))
    for relative in base:
        copy(ROOT / relative, relative)
    for relative in (ML / "compact.py", ML / "compact_layout.py", RD / "compact_train.py",
                     Path("tests/check_compact.py"), Path("verify_compact.py")):
        copy(HERE / relative.name, relative)
    subprocess.run(
        ["git", "-c", "core.autocrlf=false", "apply", "--no-index", str(HERE / "runtime.patch")],
        cwd=dest, check=True,
    )

    freeze = read_record("cloud-freeze")
    for name in freeze["model_sha256_by_name"]:
        copy(ROOT / ML / "candidates" / name / WEIGHT, f"{name}.onnx")
    for name, target in (("cloud-protocol", "protocol"), ("cloud-training", "training"),
                         ("cloud-freeze", "freeze"), ("cloud-weights", "weights"),
                         ("cpu-colab", "timing"), ("cloud-ood", "ood")):
        copy(RESULTS / f"compact-{name}.json", f"{target}.json")

    expected = {
        "weights.json": freeze["weights_record_sha256"],
        "training.json": freeze["training_record_sha256"],
        "protocol.json": freeze["cloud_protocol_sha256"],
        "timing.json": freeze["cloud_timing_sha256"],
        "freeze.json": read_record("cloud-ood")["model_freeze_sha256"],
        **{f"{name}.onnx": sha for name, sha in freeze["model_sha256_by_name"].items()},
        **read_record("cloud-weights")["training_source_sha256"],
        **read_record("cpu-colab")["source_sha256"],
    }
    for relative, expected_hash in expected.items():
        if hashlib.sha256((dest / relative).read_bytes()).hexdigest() != expected_hash:
            raise ValueError(f"Frozen record or source hash differs for {relative}")
    return dest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="new scratch directory")
    print(prepare(parser.parse_args().destination))
