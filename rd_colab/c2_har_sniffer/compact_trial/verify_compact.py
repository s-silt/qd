"""Replay the frozen cloud holdout from the scratch tree created by prepare.py."""

import hashlib
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

import numpy as np
import onnxruntime as ort


ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "rd_colab/c2_har_sniffer"))
from compact_train import rebuild_projected_membership
from libs.ml_artifacts.compact_layout import COLUMNS
from robust_train import rebuild_membership
from synthetic import make_split
from verify_robust import metrics, site_interval


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_record(name):
    return json.loads((ROOT / f"{name}.json").read_bytes())


def unique_rows(projected, development):
    seen = set()
    keep = np.ones(len(projected), dtype=bool)
    in_development = repeats = 0
    for index, row in enumerate(projected):
        fingerprint = hashlib.blake2b(row.tobytes(), digest_size=16).digest()
        if fingerprint in development:
            keep[index] = False
            in_development += 1
        elif fingerprint in seen:
            keep[index] = False
            repeats += 1
        seen.add(fingerprint)
    return keep, in_development, repeats


def score(name, model_sha, inputs, labels, sites, masks):
    raw = (ROOT / f"{name}.onnx").read_bytes()
    if sha(raw) != model_sha or not 0 < len(raw) <= 1_500_000:
        raise ValueError(f"Unexpected model content for {name}")
    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    session = ort.InferenceSession(raw, sess_options=options, providers=["CPUExecutionProvider"])
    logits, = session.run(None, {session.get_inputs()[0].name: inputs})
    if logits.shape != (len(labels), 4) or logits.dtype != np.float32 or not np.isfinite(logits).all():
        raise ValueError(f"Invalid logits for {name}")
    predictions = logits.argmax(axis=1)
    # The synthetic generator interleaves the independent sites in row order.
    site_ids = np.arange(len(labels)) % sites
    result = {"model_sha256": model_sha, "bytes": len(raw)}
    for kind, mask in masks.items():
        site_matrices = np.zeros((sites, 4, 4), dtype=np.int64)
        np.add.at(site_matrices, (site_ids[mask], labels[mask], predictions[mask]), 1)
        result[kind] = metrics(site_matrices.sum(axis=0))
        result[kind]["site_bootstrap_95pct"] = site_interval(site_matrices)
    return result


def verify():
    protocol = read_record("protocol")
    freeze = read_record("freeze")
    training = read_record("training")
    published = read_record("ood")
    seed = published["seed_revealed_after_freeze"]
    if sha(seed.encode("ascii")) != protocol["cloud_seed_commitment_sha256"]:
        raise ValueError("The revealed cloud seed does not match its commitment")
    if not (freeze["development_gate_passed"] and freeze["cloud_cpu_gate_passed"]):
        raise ValueError("Development and cloud latency must pass before opening the holdout")
    with redirect_stdout(sys.stderr):
        full, groups = rebuild_membership(training)
        projected, projected_groups = rebuild_projected_membership(training)
    if groups != projected_groups:
        raise ValueError("Original and projected development group IDs differ")
    n, sites = protocol["rows"], protocol["sites"]
    full_count, group_count = len(full), len(groups)
    opaque = np.empty(n, dtype=bool)
    x, y, cohort = make_split("ood", n, sites, int(seed), full, groups, opaque_mask=opaque)
    if len(full) != full_count + n or len(groups) != group_count + sites:
        raise ValueError("The regenerated cohort overlaps the full-width development data")
    cohort["rng_seed"] = str(cohort["rng_seed"])
    narrow = np.ascontiguousarray(x[:, COLUMNS], dtype="<f4")
    keep, collisions, repeats = unique_rows(narrow, projected)
    masks = {"opaque": opaque, "unique_opaque": keep & opaque}
    models = {
        name: score(name, freeze["model_sha256_by_name"][name], features, y, sites, masks)
        for name, features in (("supervised", x), ("robust", x), ("compact", narrow))
    }
    regenerated = {
        "measurement_host": "Google Colab, independent post-fit evaluation job",
        "seed_revealed_after_freeze": seed,
        "seed_commitment_sha256": protocol["cloud_seed_commitment_sha256"],
        "cloud_protocol_sha256": sha((ROOT / "protocol.json").read_bytes()),
        "model_freeze_sha256": sha((ROOT / "freeze.json").read_bytes()),
        "rows": n, "sites": sites, "opaque_rows": int(opaque.sum()),
        "projected_unique_rows": int(keep.sum()),
        "projected_unique_opaque_rows": int(masks["unique_opaque"].sum()),
        "projected_development_collisions": collisions,
        "projected_within_holdout_repeat_after_excluding_development": repeats,
        "original_development_features_excluded": full_count,
        "projected_development_features_excluded": len(projected),
        "development_groups_excluded": group_count,
        "cohort": cohort, "opaque_mask_sha256": sha(opaque.tobytes()),
        "projected_unique_mask_sha256": sha(keep.tobytes()), "models": models,
        "both_quality_gates_passed": all(models["compact"][m]["positive_macro_f1"] >= .92 for m in masks),
        "real_world_false_negative_rate": None,
    }
    if regenerated != published:
        changed = [key for key in regenerated.keys() | published.keys()
                   if regenerated.get(key) != published.get(key)]
        raise ValueError(f"Holdout replay differs in {sorted(changed)}")
    return regenerated


if __name__ == "__main__":
    print(json.dumps(verify(), indent=2, allow_nan=False))
