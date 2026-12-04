"""Train a supervised CUDA teacher, distill a compact student, then score one predeclared synthetic OOD cohort."""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time

import numpy as np

from train import FEATURE_COUNT, LABELS, MODEL_NAME, export_int8, scores
from synthetic import make_split
from libs.ml_artifacts.features import encode_summary


OOD_SEED = 91753
SPLITS = {"train": (163840, 768), "validation": (12288, 64), "calibration": (4096, 32), "ood": (12288, 96)}
TEMPERATURE = 2.5
SOFT_WEIGHT = .55
BATCH_SIZE = 1024


def feature_column(name):
    base = {"method": "POST", "mime": "json"}
    zero = np.asarray(encode_summary(base))
    delta = np.flatnonzero(np.asarray(encode_summary({**base, name: 1})) != zero)
    if len(delta) != 1:
        raise ValueError(f"Expected a single numeric feature for {name}")
    return int(delta[0])


def measurement_view(x, groups, seed):
    """Apply one label-blind instrumentation convention per simulated sender group."""
    rng = np.random.default_rng(seed)
    site = np.arange(len(x)) % groups
    out = x.copy()
    byte_max = 1 << 24
    for name in ("request_bytes", "response_bytes"):
        col = feature_column(name)
        raw = np.expm1(x[:, col].astype(np.float64) * math.log1p(byte_max))
        # Different libraries measure payload size before/after content encoding.
        scale = rng.lognormal(0, .24, groups)[site]
        raw = np.clip(np.rint(raw * scale), 0, byte_max)
        out[:, col] = np.log1p(raw) / math.log1p(byte_max)
    for name, maximum in (("request_keys", 256), ("response_keys", 256), ("header_count", 128)):
        col = feature_column(name)
        scale = rng.lognormal(0, .16, groups)[site]
        out[:, col] = np.clip(np.rint(x[:, col] * maximum * scale), 0, maximum) / maximum
    return out


def make_partition(name, seed, seen, groups_seen, *, smoke=False, mask=None):
    n, g = (128, 8) if smoke else SPLITS[name]
    x, y, info = make_split(name, n, g, seed, seen, groups_seen, opaque_mask=mask)
    if x.shape != (n, FEATURE_COUNT) or not np.isfinite(x).all():
        raise ValueError(f"Invalid {name} input")
    if not smoke and min(info["non_noise_opaque_fraction"], info["positive_opaque_fraction"]) < .40:
        raise ValueError(f"Insufficient opaque coverage in {name}")
    return x, y, info


def state_hash(net):
    digest = hashlib.sha256()
    for name, value in sorted(net.state_dict().items()):
        digest.update(name.encode("utf8"))
        digest.update(value.detach().cpu().numpy().tobytes())
    return digest.hexdigest()


def fit(torch, net, train_views, train_labels, valid_views, valid_labels, epochs, *, phase, soft_targets=None):
    from torch.nn import functional as F

    lr = .0016 if phase == "teacher" else .002
    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=.001)
    schedule = torch.optim.lr_scheduler.CosineAnnealingLR(opt, epochs, eta_min=lr / 15)
    valid_targets = torch.as_tensor(valid_labels, device="cuda")
    best_score, best_epoch, best_state = -1., 0, None
    curve = []
    for epoch in range(1, epochs + 1):
        torch.cuda.synchronize()
        started = time.perf_counter()
        net.train()
        order = torch.randperm(len(train_labels), device="cuda")
        loss_totals = torch.zeros(3, device="cuda")
        for idx in order.split(BATCH_SIZE):
            # Same distribution for every kind of exchange. The choice sees no class or route.
            shift = torch.rand(len(idx), 1, device="cuda") < .5
            xb = torch.where(shift, train_views[1][idx], train_views[0][idx])
            pred = net(xb)
            hard = F.cross_entropy(pred, train_labels[idx])
            loss = hard
            soft = torch.zeros((), device="cuda")
            if soft_targets is not None:
                target = torch.where(shift, soft_targets[1][idx], soft_targets[0][idx])
                soft = F.kl_div(F.log_softmax(pred / TEMPERATURE, dim=1), target, reduction="batchmean") * TEMPERATURE**2
                loss = (1 - SOFT_WEIGHT) * hard + SOFT_WEIGHT * soft
            opt.zero_grad(set_to_none=True)
            loss.backward()
            opt.step()
            loss_totals += torch.stack((loss.detach(), hard.detach(), soft.detach())) * len(idx)
        net.eval()
        with torch.no_grad():
            validation = [net(view) for view in valid_views]
            val_loss = float(F.cross_entropy(validation[0], valid_targets))
            f1 = [scores(valid_labels, logits.argmax(1).cpu().numpy())["positive_macro_f1"] for logits in validation]
        selection_score = sum(f1) / 2
        train_loss, ce, kl = (loss_totals / len(train_labels)).cpu().tolist()
        torch.cuda.synchronize()
        row = {"epoch": epoch, "train_loss": train_loss, "train_ce": ce, "train_temperature_scaled_kl": kl,
               "validation_loss": val_loss, "validation_positive_macro_f1": f1[0],
               "validation_shifted_positive_macro_f1": f1[1], "selection_score": selection_score,
               "seconds": time.perf_counter() - started, "learning_rate": opt.param_groups[0]["lr"]}
        print(json.dumps({"phase": phase, **row}), flush=True)
        curve.append(row)
        if selection_score > best_score:
            best_epoch, best_score = epoch, selection_score
            best_state = {name: value.detach().cpu().clone() for name, value in net.state_dict().items()}
        schedule.step()
    net.load_state_dict(best_state)
    return net.eval(), best_epoch, curve


def train(args):
    import onnx
    import onnxruntime as ort
    import torch
    from torch import nn

    if not torch.cuda.is_available():
        raise RuntimeError("Distillation requires a CUDA GPU")
    torch.set_num_threads(1)
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.use_deterministic_algorithms(True)
    torch.manual_seed(args.seed)
    torch.cuda.manual_seed_all(args.seed)
    seen, group_ids, audit = set(), set(), {}
    x, y, audit["train"] = make_partition("train", args.seed, seen, group_ids)
    vx, vy, audit["validation"] = make_partition("validation", args.seed, seen, group_ids)
    calibration, _, audit["calibration"] = make_partition("calibration", args.seed, seen, group_ids)

    mean = x.mean(axis=0, dtype=np.float64).astype("float32")
    scale = np.maximum(x.std(axis=0, dtype=np.float64), .02).astype("float32")
    def views(raw, groups, seed):
        shifted = measurement_view(raw, groups, seed)
        return [torch.as_tensor((v - mean) / scale, device="cuda") for v in (raw, shifted)]

    tx = views(x, SPLITS["train"][1], args.seed + 101)
    tv = views(vx, SPLITS["validation"][1], args.seed + 203)
    ty = torch.as_tensor(y, device="cuda")
    teacher = nn.Sequential(
        nn.Linear(FEATURE_COUNT, 256), nn.LayerNorm(256), nn.SiLU(), nn.Dropout(.08),
        nn.Linear(256, 160), nn.LayerNorm(160), nn.SiLU(), nn.Dropout(.08),
        nn.Linear(160, 64), nn.SiLU(), nn.Linear(64, len(LABELS)),
    ).cuda()
    teacher, teacher_epoch, teacher_curve = fit(torch, teacher, tx, ty, tv, vy, args.teacher_epochs, phase="teacher")
    with torch.no_grad():
        targets = [torch.cat([(teacher(block) / TEMPERATURE).softmax(dim=1) for block in view.split(2048)])
                   for view in tx]
    teacher_hash = state_hash(teacher)
    student = nn.Sequential(nn.Linear(FEATURE_COUNT, 128), nn.ReLU(), nn.Linear(128, 64), nn.ReLU(),
                            nn.Linear(64, len(LABELS))).cuda()
    student, epoch, curve = fit(torch, student, tx, ty, tv, vy, args.student_epochs, phase="student", soft_targets=targets)
    student_hash = state_hash(student)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".distilling-", dir=args.output_dir) as tmp:
        temp = Path(tmp)
        model, cpu, quant = export_int8(student, mean, scale, calibration, vx[:128], temp)
        binary = model.read_bytes()
        model_hash = hashlib.sha256(binary).hexdigest()
        print(json.dumps({"int8_model_locked": model_hash, "next": "single OOD inference", "ood_seed": OOD_SEED}), flush=True)
        mask = np.empty(SPLITS["ood"][0], dtype=bool)
        ox, oy, audit["ood"] = make_partition("ood", OOD_SEED, seen, group_ids, mask=mask)
        if len(np.unique(oy[mask])) != len(LABELS):
            raise ValueError("Opaque holdout lacks a class")
        predictions = cpu.run(None, {"features": ox})[0].argmax(axis=1)
        full, opaque = scores(oy, predictions), scores(oy[mask], predictions[mask])
        mask_file = temp / "ood_opaque_mask.npy"
        np.save(mask_file, mask, allow_pickle=False)
        device = torch.cuda.get_device_properties(torch.cuda.current_device())
        metrics = {
            "seed": args.seed, "ood_seed": OOD_SEED, "labels": list(LABELS), "feature_count": FEATURE_COUNT,
            "dataset": audit, "feature_deduplication": "BLAKE2b-128 over encoded float32 features shared across four partitions",
            "selection": "best arithmetic mean of clean and label-blind shifted validation positive macro-F1",
            "second_attempt": "teacher/student training and fixed independent population draw from the same synthetic OOD generator",
            "training_config": {"teacher": [FEATURE_COUNT, 256, 160, 64, len(LABELS)], "teacher_dropout": .08,
                                "student": [FEATURE_COUNT, 128, 64, len(LABELS)], "temperature": TEMPERATURE,
                                "soft_weight": SOFT_WEIGHT, "batch_size": BATCH_SIZE, "optimizer": "AdamW with cosine decay",
                                "train_label_blind_shift_probability": .5, "train_view_seed": args.seed + 101,
                                "validation_view_seed": args.seed + 203, "teacher_epochs": args.teacher_epochs,
                                "student_epochs": args.student_epochs},
            "teacher_selected_epoch": teacher_epoch, "teacher_curve": teacher_curve,
            "teacher_weights_sha256": teacher_hash, "student_weights_sha256": student_hash,
            "selected_epoch": epoch, "curve": curve,
            "gpu": {"name": device.name, "memory_bytes": device.total_memory, "cuda": torch.version.cuda},
            "versions": {"torch": torch.__version__, "onnx": onnx.__version__, "onnxruntime": ort.__version__},
            "quantization": quant, "ood": full, "ood_opaque": opaque, "evaluation_provider": cpu.get_providers(),
            "ood_opaque_mask": {"file": mask_file.name, "rows": int(mask.size), "opaque_rows": int(mask.sum()),
                                "sha256": hashlib.sha256(mask_file.read_bytes()).hexdigest()},
            "model_bytes": len(binary), "model_sha256": model_hash,
            "real_checkin_miss_rate": None, "real_checkin_miss_rate_status": "No labeled real-world cohort",
            "synthetic_gates": {"opaque_ood_positive_macro_f1_at_least_0_92": opaque["positive_macro_f1"] >= .92,
                                "single_file_at_most_1_5_MB": len(binary) <= 1500000},
        }
        report = temp / "training_metrics.json"
        report.write_text(json.dumps(metrics, indent=2, allow_nan=False) + "\n", encoding="utf8")
        for path in (model, mask_file, report):
            os.replace(path, args.output_dir / path.name)
        print(json.dumps({"int8_bytes": len(binary), "opaque_positive_macro_f1": opaque["positive_macro_f1"]}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=6089, help="Training seed. OOD is always 91753.")
    parser.add_argument("--teacher-epochs", type=int, default=22)
    parser.add_argument("--student-epochs", type=int, default=22)
    parser.add_argument("--output-dir", type=Path, default=Path("c2-distilled-output"))
    parser.add_argument("--check-data", action="store_true", help="Exercise training-only augmentation with no GPU and no holdout access")
    args = parser.parse_args()
    if min(args.teacher_epochs, args.student_epochs) < 1:
        parser.error("Both epoch counts must be positive")
    if args.check_data:
        seen, groups = set(), set()
        for name in ("train", "validation", "calibration"):
            x, _, _ = make_partition(name, args.seed, seen, groups, smoke=True)
            before = x.copy()
            changed = measurement_view(x, 8, args.seed + 101)
            if not np.array_equal(x, before) or not np.isfinite(changed).all() or changed.shape != x.shape:
                raise ValueError("Invalid numeric perturbation")
        print("Training, validation and calibration smoke passed. OOD was not generated.")
        return
    os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")
    train(args)


if __name__ == "__main__":
    main()

