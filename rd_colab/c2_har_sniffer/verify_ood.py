"""Replay the published synthetic cohorts and verify the downloaded CPU graph without a GPU."""

import argparse
import hashlib
import io
import json
import sys
from pathlib import Path

import numpy as np
import onnxruntime as ort

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from synthetic import make_split


def verify(candidate):
    folder = Path(__file__).resolve().parent
    record = json.loads((folder / "results" / f"{candidate}.json").read_text(encoding="utf-8"))
    weights = (ROOT / "libs/ml_artifacts/candidates" / candidate / "har_sniffer_v1_int8.onnx").read_bytes()
    if hashlib.sha256(weights).hexdigest() != record["model_sha256"]:
        raise ValueError("Downloaded model hash differs from training record")

    seen, groups = set(), set()
    for name in ("train", "validation", "calibration", "ood"):
        spec = record["dataset"][name]
        seed = record.get("ood_seed", record["seed"]) if name == "ood" else record["seed"]
        mask = np.empty(spec["rows"], dtype=bool) if name == "ood" else None
        x, y, audit = make_split(name, spec["rows"], spec["groups"], seed, seen, groups, opaque_mask=mask)
        for field in ("feature_fingerprints_sha256", "group_ids_sha256", "class_support"):
            if audit[field] != spec[field]:
                raise ValueError(f"{name} cohort differs on {field}")
    buf = io.BytesIO()
    np.save(buf, mask, allow_pickle=False)
    if hashlib.sha256(buf.getvalue()).hexdigest() != record["ood_opaque_mask"]["sha256"]:
        raise ValueError("Opaque holdout membership differs")
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = opts.inter_op_num_threads = 1
    session = ort.InferenceSession(weights, sess_options=opts, providers=["CPUExecutionProvider"])
    predictions = session.run(None, {"features": x})[0].argmax(axis=1)
    for metric, select in (("ood", np.ones(len(y), dtype=bool)), ("ood_opaque", mask)):
        matrix = np.zeros((4, 4), dtype=np.int64)
        np.add.at(matrix, (y[select], predictions[select]), 1)
        if matrix.tolist() != record[metric]["confusion_matrix"]:
            raise ValueError(f"Different {metric} confusion matrix")
    return {"candidate": candidate, "rows_recreated": len(seen), "group_count": len(groups),
            "ood_rows": len(y), "opaque_rows": int(mask.sum()), "exact_cloud_confusions": True,
            "model_sha256": record["model_sha256"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", choices=("supervised", "distilled"))
    print(json.dumps(verify(parser.parse_args().candidate)))
