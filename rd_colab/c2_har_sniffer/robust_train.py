"""Train the synthetic summary classifier and freeze it using development partitions only."""

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from train import FEATURE_COUNT, LABELS, MODEL_NAME, export_int8, scores
from synthetic import encode_summary, make_split
from noise_augment import randomized_split


# Iteration order is part of the deduplication and membership replay contract.
PARTITIONS = (
    ("train_base", "train", 100352, 392), ("train_domains", None, 65536, 256),
    ("validation", "validation", 8192, 64), ("hard_validation", None, 8192, 64),
    ("calibration_base", "calibration", 4096, 32), ("calibration_domains", None, 4096, 32),
)
VALIDATION = ("validation", "hard_validation")
RECIPE = "robust-development-v1"
TEMPERATURE = 2.2
SOFT_WEIGHT = .35
PAIR_WEIGHT = .12
BIAS_GRID = (0., .12, .24, .40)


def build_development(seed, *, smoke=False, retain=True):
    features, group_ids, splits, audits = set(), set(), {}, {}
    for key, base, count, groups in PARTITIONS:
        if smoke:
            count, groups = 128, 8
        if base:
            x, y, info = make_split(base, count, groups, seed, features, group_ids)
        else:
            x, y, info = randomized_split(key, count, groups, seed, features, group_ids)
        if x.shape != (count, FEATURE_COUNT) or not np.isfinite(x).all() or np.any(np.bincount(y) != count // 4):
            raise ValueError(f"Invalid development rows in {key}")
        if not smoke and info["non_noise_opaque_fraction"] < .40:
            raise ValueError(f"Insufficient opaque examples in {key}")
        audits[key] = info
        if retain:
            splits[key] = x, y
    if len(features) != sum(a["rows"] for a in audits.values()) or len(group_ids) != sum(a["groups"] for a in audits.values()):
        raise ValueError("Development feature or group overlap")
    return splits, audits, features, group_ids


def membership_summary(features, groups):
    def digest(values):
        return hashlib.sha256(b"".join(sorted(values))).hexdigest()

    return {"unique_features": len(features), "unique_groups": len(groups), "features_sha256": digest(features),
            "group_ids_sha256": digest(groups), "feature_hash": "BLAKE2b-128 over little-endian float32 vector",
            "membership_hash": "SHA-256 over sorted 16-byte members"}


def rebuild_membership(metrics) -> tuple[set[bytes], set[bytes]]:
    """Rebuild and verify each development partition; return feature fingerprints and group IDs."""
    recipe = metrics["partition_recipe"]
    if recipe["version"] != RECIPE or type(recipe["seed"]) is not int or type(recipe["smoke"]) is not bool:
        raise ValueError("Unknown development partition recipe")
    _, audits, features, groups = build_development(recipe["seed"], smoke=recipe["smoke"], retain=False)
    if set(audits) != set(metrics["dataset"]):
        raise ValueError("Development partition names differ")
    for name, info in audits.items():
        if info != metrics["dataset"][name]:
            raise ValueError(f"Development partition verification failed in {name}")
    if membership_summary(features, groups) != metrics["development_membership"]:
        raise ValueError("Development membership verification failed")
    return features, groups


def validation_metrics(y, predictions, groups):
    metrics = scores(y, predictions)
    # Both generators interleave the independent site groups in row order.
    cells = (np.arange(len(y)) % groups) * 16 + y * 4 + predictions
    matrices = np.bincount(cells, minlength=16 * groups).reshape(groups, 4, 4)
    matrix = matrices.sum(axis=0)
    actual = matrices.sum(axis=2)
    predicted = matrices.sum(axis=1)
    f1 = 2 * matrices.diagonal(axis1=1, axis2=2) / np.maximum(1, actual + predicted)
    metrics.update({
        "noise_to_refresh": int(matrix[0, 2]), "noise_support": int(matrix[0].sum()),
        "noise_to_refresh_rate": float(matrix[0, 2] / max(1, matrix[0].sum())),
        "recall_by_positive_label": {LABELS[i]: float(matrix[i, i] / max(1, matrix[i].sum())) for i in (2, 3)},
        "group_q25_positive_macro_f1": float(np.quantile(f1[:, 2:].mean(axis=1), .25)),
    })
    return metrics


def selection_score(reports):
    ordinary, hard = (reports[name] for name in VALIDATION)
    return (.52 * ordinary["positive_macro_f1"] + .38 * hard["positive_macro_f1"]
            + .10 * hard["group_q25_positive_macro_f1"]
            - .22 * max(ordinary["noise_to_refresh_rate"], hard["noise_to_refresh_rate"]))


def validation_reports(logits, splits, audits, offset=0.):
    # A positive offset trades some refresh recall for fewer noise false positives.
    shift = np.asarray((offset, 0., -offset / 2, 0.), dtype=np.float32)
    return {name: validation_metrics(splits[name][1], (logits[name] + shift).argmax(axis=1), audits[name]["groups"])
            for name in VALIDATION}


def nuisance_columns():
    baseline = {"method": "OTHER", "mime": "other", "status": 200}
    original = np.asarray(encode_summary(baseline))
    fields = (("method", ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")),
              ("mime", ("json", "html", "image", "text", "binary")),
              ("set_cookie_count", (3,)), ("cookie_changed", (True,)))
    indices = []
    for field, values in fields:
        changed = np.zeros(FEATURE_COUNT, dtype=bool)
        for value in values:
            changed |= np.asarray(encode_summary({**baseline, field: value})) != original
        indices.append(np.flatnonzero(changed).tolist())
    return indices[:2] + [indices[2] + indices[3]]


def optimize(torch, net, stage, epochs, train_x, train_y, validation_x, splits, audits, soft_targets=None):
    import torch.nn.functional as F

    optimizer = torch.optim.AdamW(net.parameters(), lr=.002, weight_decay=.001)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=epochs, eta_min=.00026)
    groups = [torch.tensor(v, device="cuda") for v in nuisance_columns()]
    best, best_epoch, best_state, curve = -float("inf"), 0, None, []
    for epoch in range(1, epochs + 1):
        start = time.perf_counter()
        net.train()
        total_loss = torch.zeros((), device="cuda")
        for idx in torch.randperm(len(train_x), device="cuda").split(1024):
            # Each nuisance family is independently hidden for some examples, irrespective of label.
            examples, targets = train_x[idx], train_y[idx]
            for columns, p in zip(groups, (.10, .13, .15)):
                keep = torch.rand((len(idx), 1), device="cuda") >= p
                examples[:, columns] = examples[:, columns] * keep
            logits = net(examples)
            loss = F.cross_entropy(logits, targets)
            if soft_targets is not None:
                kl = F.kl_div(F.log_softmax(logits / TEMPERATURE, dim=1), soft_targets[idx], reduction="batchmean")
                loss = (1 - SOFT_WEIGHT) * loss + SOFT_WEIGHT * TEMPERATURE**2 * kl
            # Symmetric noise/refresh margin preserves a cost for either direction of confusion.
            sign = (targets == 0).float() - (targets == 2).float()
            pair = F.softplus(.15 - (logits[:, 0] - logits[:, 2]) * sign)
            loss = loss + PAIR_WEIGHT * (pair * sign.abs()).sum() / sign.abs().sum().clamp_min(1)
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            optimizer.step()
            total_loss += loss.detach() * len(idx)
        scheduler.step()
        net.eval()
        with torch.no_grad():
            outputs = {name: net(x).cpu().numpy() for name, x in validation_x.items()}
        reports = validation_reports(outputs, splits, audits)
        score = selection_score(reports)
        record = {"epoch": epoch, "loss": float(total_loss) / len(train_x), "selection_score": score,
                  "seconds": time.perf_counter() - start}
        for name, report in reports.items():
            record[name] = {k: report[k] for k in ("positive_macro_f1", "group_q25_positive_macro_f1", "noise_to_refresh",
                                                   "noise_support", "noise_to_refresh_rate", "recall_by_positive_label")}
        print(json.dumps({"stage": stage, **record}), flush=True)
        curve.append(record)
        if score > best:
            best, best_epoch = score, epoch
            best_state = {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}
    net.load_state_dict(best_state)
    return net.eval(), {"selected_epoch": best_epoch, "selected_score": best, "curve": curve}


def train_on_cuda(torch, splits, audits, seed, teacher_epochs, epochs):
    from torch import nn

    torch.manual_seed(seed)
    torch.cuda.manual_seed_all(seed)
    torch.use_deterministic_algorithms(True)
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False
    x = np.concatenate([splits[name][0] for name in ("train_base", "train_domains")])
    y = np.concatenate([splits[name][1] for name in ("train_base", "train_domains")])
    mean = x.mean(axis=0, dtype=np.float64).astype("float32")
    scale = np.maximum(x.std(axis=0, dtype=np.float64), .02).astype("float32")
    train_x = torch.as_tensor((x - mean) / scale, device="cuda")
    train_y = torch.as_tensor(y, device="cuda")
    validation_x = {k: torch.as_tensor((splits[k][0] - mean) / scale, device="cuda") for k in VALIDATION}
    teacher = nn.Sequential(nn.Linear(FEATURE_COUNT, 160), nn.LayerNorm(160), nn.SiLU(),
                            nn.Linear(160, 96), nn.LayerNorm(96), nn.SiLU(), nn.Dropout(.07), nn.Linear(96, 4)).cuda()
    teacher, teacher_report = optimize(torch, teacher, "teacher", teacher_epochs, train_x, train_y, validation_x, splits, audits)
    with torch.no_grad():
        soft_targets = torch.cat([torch.softmax(teacher(t) / TEMPERATURE, dim=1) for t in train_x.split(2048)])
    student = nn.Sequential(nn.Linear(FEATURE_COUNT, 64), nn.ReLU(), nn.Linear(64, 32), nn.ReLU(), nn.Linear(32, 4)).cuda()
    student, student_report = optimize(torch, student, "student", epochs, train_x, train_y, validation_x, splits, audits, soft_targets)
    with torch.no_grad():
        outputs = {name: student(t).cpu().numpy() for name, t in validation_x.items()}
    base = validation_reports(outputs, splits, audits)
    offset, highest, candidates = 0., selection_score(base), []
    for candidate in BIAS_GRID:
        reports = validation_reports(outputs, splits, audits, candidate)
        eligible = all(reports[n]["recall_by_positive_label"][k] >= base[n]["recall_by_positive_label"][k] - .02
                       for n in VALIDATION for k in LABELS[2:])
        score = selection_score(reports)
        candidates.append({"offset": candidate, "eligible": eligible, "score": score, "reports": reports})
        if eligible and score > highest:
            offset, highest = candidate, score
    with torch.no_grad():
        student[4].bias.add_(torch.tensor((offset, 0., -offset / 2, 0.), device="cuda"))
    return student, mean, scale, {"teacher": teacher_report, "student": student_report, "bias_candidates": candidates,
                                "selected_noise_offset": offset, "validation_fp32": validation_reports(outputs, splits, audits, offset)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=61289)
    parser.add_argument("--teacher-epochs", type=int, default=14)
    parser.add_argument("--epochs", type=int, default=23)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--check-data", action="store_true", help="Replay a small development-only partition recipe on CPU")
    args = parser.parse_args()
    if args.teacher_epochs <= 0 or args.epochs <= 0 or (not args.check_data and args.output_dir is None):
        parser.error("Specify a destination and positive teacher/student epoch counts")
    if not args.check_data:
        os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")
        import torch
        if not torch.cuda.is_available():
            raise SystemExit("CUDA is required for training.")
    splits, audits, features, groups = build_development(args.seed, smoke=args.check_data)
    metrics = {"partition_recipe": {"version": RECIPE, "seed": args.seed, "smoke": args.check_data},
               "dataset": audits, "development_membership": membership_summary(features, groups)}
    if args.check_data:
        if rebuild_membership(metrics) != (features, groups) or list(map(len, nuisance_columns())) != [8, 6, 2]:
            raise ValueError("Development smoke check failed")
        for name in VALIDATION:
            labels = splits[name][1]
            reference = validation_metrics(labels, labels, audits[name]["groups"])
            if reference["noise_to_refresh"] or reference["group_q25_positive_macro_f1"] != 1:
                raise ValueError("Validation metric check failed")
        print(f"Development-only replay passed: {len(features)} float32 fingerprints, {len(groups)} groups.")
        return
    del features, groups
    import onnx
    import onnxruntime
    from libs.ml_artifacts import features as shared_features

    sources = [HERE / "robust_train.py", HERE / "noise_augment.py", HERE / "train.py",
               HERE / "synthetic.py", Path(shared_features.__file__)]
    metrics.update({
        "seed": args.seed, "source_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sources},
        "gpu": torch.cuda.get_device_name(0), "versions": {"python": sys.version, "numpy": np.__version__,
        "torch": str(torch.__version__), "cuda": torch.version.cuda, "onnx": onnx.__version__, "onnxruntime": onnxruntime.__version__},
        "feature_count": FEATURE_COUNT, "labels": list(LABELS), "real_checkin_miss_rate": None,
        "real_checkin_miss_rate_status": "unverified_no_labeled_real_data",
        "configuration": {"teacher_widths": [160, 96], "student_widths": [64, 32], "teacher_epochs": args.teacher_epochs,
                          "student_epochs": args.epochs, "batch_size": 1024, "temperature": TEMPERATURE,
                          "soft_target_weight": SOFT_WEIGHT, "pairwise_margin_weight": PAIR_WEIGHT,
                          "nuisance_mask_probabilities": {"method": .10, "mime": .13, "cookie_statistics": .15},
                          "selection_score": ".52 * base F1 + .38 * hard F1 + .10 * hard group Q25 F1 - .22 * maximum noise-to-refresh rate",
                          "bias_candidates": list(BIAS_GRID), "maximum_validation_positive_recall_drop_for_bias": .02},
    })
    student, mean, scale, model_selection = train_on_cuda(torch, splits, audits, args.seed, args.teacher_epochs, args.epochs)
    metrics.update(model_selection)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    calibration = np.concatenate([splits[k][0] for k in ("calibration_base", "calibration_domains")])
    with tempfile.TemporaryDirectory(dir=args.output_dir) as tmp:
        directory = Path(tmp)
        model, cpu, quantization = export_int8(student, mean, scale, calibration, splits["validation"][0][:200], directory)
        metrics.update({"model_file": MODEL_NAME, "model_bytes": model.stat().st_size,
                        "model_sha256": hashlib.sha256(model.read_bytes()).hexdigest(),
                        "quantization": quantization, "evaluation_provider": cpu.get_providers()[0]})
        if metrics["model_bytes"] > 1_500_000:
            raise RuntimeError("Frozen model exceeds size limit")
        metrics["validation_int8"] = {}
        for name in VALIDATION:
            x, y = splits[name]
            raw = cpu.run(None, {"features": x})[0]
            if raw.shape != (len(y), 4) or not np.isfinite(raw).all():
                raise RuntimeError("Invalid CPU INT8 outputs")
            metrics["validation_int8"][name] = validation_metrics(y, raw.argmax(axis=1), audits[name]["groups"])
        report = directory / "training_metrics.json"
        report.write_text(json.dumps(metrics, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        os.replace(model, args.output_dir / MODEL_NAME)
        os.replace(report, args.output_dir / report.name)
    print(json.dumps({"frozen_model_sha256": metrics["model_sha256"], "validation_int8": metrics["validation_int8"]}), flush=True)


if __name__ == "__main__":
    main()
