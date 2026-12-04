"""Evaluate three frozen offline classifiers on one preregistered, group-disjoint opaque cohort."""

import argparse
import hashlib
import io
import json
import sys
from pathlib import Path

import numpy as np
import onnxruntime as ort

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from libs.ml_artifacts.features import LABELS
from synthetic import make_split


def sha(data):
    return hashlib.sha256(data).hexdigest()


def metrics(matrix):
    support, predicted = matrix.sum(axis=1), matrix.sum(axis=0)
    per_class = 2 * np.diag(matrix) / np.maximum(1, support + predicted)
    recall = np.diag(matrix) / np.maximum(1, support)
    return {
        "labels": list(LABELS), "confusion_matrix": matrix.tolist(),
        "f1_by_label": dict(zip(LABELS, per_class.tolist())),
        "recall_by_label": dict(zip(LABELS, recall.tolist())),
        "positive_macro_f1": float(per_class[2:].mean()),
        "noise_as_refresh": int(matrix[0, 2]), "noise_support": int(support[0]),
        "noise_as_refresh_rate": float(matrix[0, 2] / max(1, support[0])),
    }


def site_interval(matrices):
    # A transaction is not an independent sampling unit inside a simulated site.
    rng = np.random.default_rng(24601)
    draws = rng.integers(len(matrices), size=(1000, len(matrices)))
    sums = matrices[draws].sum(axis=1)
    denominator = sums.sum(axis=1) + sums.sum(axis=2)
    diagonal = np.diagonal(sums, axis1=1, axis2=2)
    f1 = (2 * diagonal / np.maximum(1, denominator))[:, 2:].mean(axis=1)
    return np.quantile(f1, [.025, .975]).tolist()


def run(seed_text):
    record_dir = HERE / "results"
    protocol_file = record_dir / "robust-protocol.json"
    protocol = json.loads(protocol_file.read_text("utf8"))
    frozen = json.loads((record_dir / "robust-freeze.json").read_text("utf8"))
    fitted_file = record_dir / "robust-training.json"
    if (sha(seed_text.encode("ascii")) != protocol["seed_commitment_sha256"]
            or sha(protocol_file.read_bytes()) != frozen["protocol_sha256"]
            or sha(fitted_file.read_bytes()) != frozen["training_record_sha256"]
            or sha((HERE / "synthetic.py").read_bytes()) != protocol["generator_sha256"]
            or sha((ROOT / "libs/ml_artifacts/features.py").read_bytes()) != protocol["encoding_sha256"]):
        raise ValueError("The supplied seed, protocol, training record or feature/generator source changed")
    from robust_train import rebuild_membership

    fitted = json.loads(fitted_file.read_text("utf8"))
    seen, site_ids = rebuild_membership(fitted)
    fit_rows, fit_sites = len(seen), len(site_ids)
    rows, sites = protocol["rows"], protocol["sites"]
    opaque = np.empty(rows, dtype=bool)
    x, labels, audit = make_split("ood", rows, sites, int(seed_text), seen, site_ids, opaque_mask=opaque)
    if len(seen) != fit_rows + rows or len(site_ids) != fit_sites + sites:
        raise ValueError("Holdout membership is not independent of the fitted partitions")
    audit["rng_seed"] = str(audit["rng_seed"])
    site_index = np.arange(rows) % sites
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = opts.inter_op_num_threads = 1
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    result = {}
    for name in ("supervised", "distilled", "robust"):
        model_file = ROOT / "libs/ml_artifacts/candidates" / name / "har_sniffer_v1_int8.onnx"
        blob = model_file.read_bytes()
        expected = (frozen["model_sha256"] if name == "robust" else
                    json.loads((record_dir / f"{name}.json").read_text("utf8"))["model_sha256"])
        if sha(blob) != expected or len(blob) > 1_500_000:
            raise ValueError(f"Unexpected {name} model bytes")
        session = ort.InferenceSession(blob, sess_options=opts, providers=["CPUExecutionProvider"])
        logits, = session.run(None, {"features": x})
        if logits.shape != (rows, 4) or not np.isfinite(logits).all():
            raise ValueError(f"Invalid {name} predictions")
        pred = logits.argmax(axis=1)
        per_site = np.zeros((sites, 4, 4), dtype=np.int64)
        np.add.at(per_site, (site_index[opaque], labels[opaque], pred[opaque]), 1)
        matrix = np.zeros((4, 4), dtype=np.int64)
        np.add.at(matrix, (labels, pred), 1)
        result[name] = {"model_sha256": expected, "bytes": len(blob),
                        "all": metrics(matrix), "opaque": metrics(per_site.sum(axis=0)),
                        "opaque_site_bootstrap_95pct": site_interval(per_site)}
    best_prior = min(("supervised", "distilled"), key=lambda key: result[key]["opaque"]["noise_as_refresh"])
    prior_errors = result[best_prior]["opaque"]["noise_as_refresh"]
    new_errors = result["robust"]["opaque"]["noise_as_refresh"]
    buf = io.BytesIO()
    np.save(buf, opaque, allow_pickle=False)
    return {
        "seed_revealed_after_freeze": seed_text, "seed_commitment_sha256": protocol["seed_commitment_sha256"],
        "protocol_sha256": frozen["protocol_sha256"], "rows": rows, "sites": sites,
        "fit_rows_excluded": fit_rows, "fit_groups_excluded": fit_sites, "opaque_rows": int(opaque.sum()),
        "opaque_mask_sha256": sha(buf.getvalue()), "cohort": audit, "models": result,
        "evaluation_provider": "CPUExecutionProvider", "real_world_false_negative_rate": None,
        "paired_noise_comparison": {"reference_with_fewest_errors": best_prior,
                                    "fewer_noise_as_refresh": prior_errors - new_errors,
                                    "noise_support": result["robust"]["opaque"]["noise_support"],
                                    "relative_reduction": (prior_errors - new_errors) / prior_errors if prior_errors else None},
        "quality_gate_passed": result["robust"]["opaque"]["positive_macro_f1"] >= .92,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed-file", type=Path, help="unseal the original holdout for its first evaluation")
    args = parser.parse_args()
    if args.seed_file:
        seed = args.seed_file.read_text(encoding="ascii").strip()
    else:
        seed = json.loads((HERE / "results/robust-ood.json").read_text("utf8"))["seed_revealed_after_freeze"]
    print(json.dumps(run(seed), indent=2, allow_nan=False))
