"""Distill a full-width teacher into a 14-column classifier on synthetic development data."""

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
sys.path.insert(0, str(HERE))
import robust_train as robust
from libs.ml_artifacts import compact_layout, features
from train import LABELS, MODEL_NAME, scores


DATA_SEED = 61289
TRAIN_SEED = 76159
COLUMNS = compact_layout.COLUMNS
VALIDATION = robust.VALIDATION


def project(x):
    if len(COLUMNS) != 14 or len(set(COLUMNS)) != 14 or x.shape[1] != features.FEATURE_COUNT:
        raise ValueError("Unexpected compact feature layout")
    return np.ascontiguousarray(x[:, COLUMNS], dtype="<f4")


def projected_partitions(splits):
    """Count collisions on the inputs the student actually sees, retaining all training rows."""
    seen, audit, inputs, novel = set(), {}, {}, {}
    for name, (full, _) in splits.items():
        x = inputs[name] = project(full)
        digest, prior, local = hashlib.sha256(), seen, set()
        keep = np.zeros(len(x), dtype=bool)
        from_prior = repeated_here = 0
        for i, row in enumerate(x):
            fingerprint = hashlib.blake2b(row.tobytes(), digest_size=16).digest()
            digest.update(fingerprint)
            if fingerprint in prior:
                from_prior += 1
            elif fingerprint in local:
                repeated_here += 1
            else:
                keep[i] = True
            local.add(fingerprint)
        seen.update(local)
        novel[name] = keep
        audit[name] = {"rows": len(x), "new_unique": int(keep.sum()), "already_in_prior_partitions": from_prior,
                       "repeated_new_vector_in_partition": repeated_here, "ordered_fingerprints_sha256": digest.hexdigest()}
    return inputs, novel, seen, audit


def rebuild_projected_membership(metrics):
    """Check full and projected development membership before returning 14-column fingerprints and site IDs."""
    recipe = metrics["partition_recipe"]
    if (recipe["version"] != robust.RECIPE or recipe["seed"] != DATA_SEED or type(recipe["smoke"]) is not bool
            or list(COLUMNS) != metrics["columns"]):
        raise ValueError("Unrecognized compact partition recipe")
    splits, audit, rows, sites = robust.build_development(DATA_SEED, smoke=recipe["smoke"])
    if audit != metrics["dataset"] or robust.membership_summary(rows, sites) != metrics["development_membership"]:
        raise ValueError("Full-width membership mismatch")
    _, _, fingerprints, audit = projected_partitions(splits)
    if (audit != metrics["projected_partitions"] or
            robust.membership_summary(fingerprints, sites) != metrics["projected_membership"]):
        raise ValueError("Projected membership mismatch")
    return fingerprints, sites


def evaluate(y, pred, groups, keep):
    index = np.flatnonzero(keep)
    truth, guess = y[index], pred[index]
    report = scores(truth, guess)
    by_group = np.bincount((index % groups) * 16 + truth * 4 + guess, minlength=groups * 16).reshape(groups, 4, 4)
    total = by_group.sum(axis=0)
    support = total.sum(axis=1)
    denom = by_group.sum(axis=2) + by_group.sum(axis=1)
    f1 = 2 * by_group.diagonal(axis1=1, axis2=2) / np.maximum(1, denom)
    represented = (by_group.sum(axis=2)[:, 2:] > 0).all(axis=1)
    if not represented.any() or not np.all(support):
        raise ValueError("Insufficient validation support after projected duplicate filtering")
    report.update({"rows": int(len(index)), "groups_with_both_positives": int(represented.sum()),
                   "group_q25_positive_macro_f1": float(np.quantile(f1[represented, 2:].mean(axis=1), .25)),
                   "noise_to_refresh": int(total[0, 2]), "noise_support": int(support[0]),
                   "noise_to_refresh_rate": float(total[0, 2] / support[0]),
                   "recall_by_positive_label": {LABELS[i]: float(total[i, i] / support[i]) for i in (2, 3)}})
    return report


def evaluate_validation(outputs, splits, audit, masks, offset=0.):
    bias = np.array((offset, 0., -offset / 2, 0.), dtype=np.float32)
    return {k: evaluate(splits[k][1], (outputs[k] + bias).argmax(axis=1), audit[k]["groups"], masks[k]) for k in VALIDATION}


def fit(torch, net, epochs, name, x, y, valid, splits, audit, masks, nuisance, soft=None):
    from torch.nn import functional as F

    opt = torch.optim.AdamW(net.parameters(), lr=.002, weight_decay=.001)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs, eta_min=.00026)
    device = x.device
    nuisance = [torch.as_tensor(v, device=device, dtype=torch.long) for v in nuisance]
    best, state, curve = -float("inf"), None, []
    for epoch in range(1, epochs + 1):
        start = time.perf_counter()
        net.train()
        total_loss = torch.zeros((), device=device)
        for idx in torch.randperm(len(x), device=device).split(1024):
            batch, labels = x[idx], y[idx]
            for cols, p in zip(nuisance, (.10, .13, .15)):
                batch[:, cols] = batch[:, cols] * (torch.rand((len(idx), 1), device=device) >= p)
            logits = net(batch)
            loss = F.cross_entropy(logits, labels)
            if soft is not None:
                kl = F.kl_div(F.log_softmax(logits / robust.TEMPERATURE, dim=1), soft[idx], reduction="batchmean")
                loss = (1 - robust.SOFT_WEIGHT) * loss + robust.SOFT_WEIGHT * robust.TEMPERATURE**2 * kl
            sign = (labels == 0).float() - (labels == 2).float()
            margin = F.softplus(.15 - (logits[:, 0] - logits[:, 2]) * sign)
            loss += robust.PAIR_WEIGHT * (margin * sign.abs()).sum() / sign.abs().sum().clamp_min(1)
            opt.zero_grad(set_to_none=True)
            loss.backward()
            opt.step()
            total_loss += loss.detach() * len(idx)
        scheduler.step()
        net.eval()
        with torch.inference_mode():
            output = {k: net(t).cpu().numpy() for k, t in valid.items()}
        reports = evaluate_validation(output, splits, audit, masks)
        score = robust.selection_score(reports)
        record = {"epoch": epoch, "loss": float(total_loss) / len(y), "seconds": time.perf_counter() - start,
                  "selection_score": score}
        for k, report in reports.items():
            record[k] = {v: report[v] for v in ("positive_macro_f1", "group_q25_positive_macro_f1", "noise_to_refresh",
                                                "noise_to_refresh_rate", "recall_by_positive_label")}
        curve.append(record)
        print(json.dumps({"stage": name, **record}), flush=True)
        if score > best:
            best, best_epoch = score, epoch
            state = {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}
    net.load_state_dict(state)
    return net.eval(), {"selected_epoch": best_epoch, "selected_score": best, "curve": curve}


def training(torch, splits, inputs, audit, masks, teacher_epochs, student_epochs, device):
    from torch import nn

    torch.manual_seed(TRAIN_SEED)
    torch.use_deterministic_algorithms(True)
    if device.type == "cuda":
        torch.cuda.manual_seed_all(TRAIN_SEED)
        torch.backends.cuda.matmul.allow_tf32 = torch.backends.cudnn.allow_tf32 = False
    names = ("train_base", "train_domains")
    y = torch.as_tensor(np.concatenate([splits[k][1] for k in names]), device=device)
    raw = np.concatenate([splits[k][0] for k in names])
    mean = raw.mean(axis=0, dtype=np.float64).astype("float32")
    scale = np.maximum(raw.std(axis=0, dtype=np.float64), .02).astype("float32")

    def normalized_tensor(x, m, s):
        return torch.as_tensor((x - m) / s, device=device)

    x = normalized_tensor(raw, mean, scale)
    valid = {k: normalized_tensor(splits[k][0], mean, scale) for k in VALIDATION}
    teacher = nn.Sequential(nn.Linear(features.FEATURE_COUNT, 160), nn.LayerNorm(160), nn.SiLU(), nn.Linear(160, 96),
                            nn.LayerNorm(96), nn.SiLU(), nn.Dropout(.07), nn.Linear(96, len(LABELS))).to(device)
    all_nuisance = robust.nuisance_columns()
    teacher, first = fit(torch, teacher, teacher_epochs, "teacher", x, y, valid, splits, audit, masks, all_nuisance)
    with torch.no_grad():
        soft = torch.cat([torch.softmax(teacher(t) / robust.TEMPERATURE, dim=1) for t in x.split(2048)])
    del teacher, x, valid, raw
    mean, scale = mean[list(COLUMNS)], scale[list(COLUMNS)]
    x = normalized_tensor(np.concatenate([inputs[k] for k in names]), mean, scale)
    valid = {k: normalized_tensor(inputs[k], mean, scale) for k in VALIDATION}
    nuisance = [[i for i, col in enumerate(COLUMNS) if col in family] for family in all_nuisance]
    student = nn.Sequential(nn.Linear(len(COLUMNS), 24), nn.ReLU(), nn.Linear(24, 12), nn.ReLU(), nn.Linear(12, len(LABELS))).to(device)
    student, second = fit(torch, student, student_epochs, "student", x, y, valid, splits, audit, masks, nuisance, soft)
    with torch.inference_mode():
        output = {k: student(t).cpu().numpy() for k, t in valid.items()}
    baseline = evaluate_validation(output, splits, audit, masks)
    offset, highest, candidates = 0., robust.selection_score(baseline), []
    for bias in robust.BIAS_GRID:
        reports = evaluate_validation(output, splits, audit, masks, bias)
        eligible = all(reports[k]["recall_by_positive_label"][c] >= baseline[k]["recall_by_positive_label"][c] - .02
                       for k in VALIDATION for c in LABELS[2:])
        score = robust.selection_score(reports)
        candidates.append({"offset": bias, "eligible": eligible, "score": score})
        if eligible and score > highest:
            offset, highest = bias, score
    with torch.no_grad():
        student[4].bias.add_(torch.tensor((offset, 0., -offset / 2, 0.), device=device))
    return student, mean, scale, {"teacher": first, "student": second, "bias_candidates": candidates,
                                 "selected_noise_offset": offset, "validation_fp32_projection_unique":
                                     evaluate_validation(output, splits, audit, masks, offset)}


def export(torch, net, mean, scale, calibration, probe, directory):
    import onnx
    import onnxruntime as ort
    from onnx import TensorProto as T, helper, numpy_helper
    from onnxruntime.quantization import CalibrationDataReader, QuantFormat, QuantType, quantize_static

    def initializer(name, value):
        return numpy_helper.from_array(np.ascontiguousarray(value, dtype=np.float32), name)

    init = [initializer("mean", mean), initializer("inverse_scale", 1 / scale)]
    nodes = [helper.make_node("Sub", ["features", "mean"], ["centered"]),
             helper.make_node("Mul", ["centered", "inverse_scale"], ["normalized"])]
    current = "normalized"
    for i, layer in enumerate((net[0], net[2], net[4])):
        weight, bias, dot = f"weight{i}", f"bias{i}", f"dot{i}"
        new = "logits" if i == 2 else f"sum{i}"
        init.extend((initializer(weight, layer.weight.detach().cpu().numpy().T), initializer(bias, layer.bias.detach().cpu().numpy())))
        nodes.extend((helper.make_node("MatMul", [current, weight], [dot], name=f"dense{i}"),
                      helper.make_node("Add", [dot, bias], [new])))
        current = new
        if i < 2:
            current = f"relu{i}"
            nodes.append(helper.make_node("Relu", [new], [current]))
    graph = helper.make_graph(nodes, "compact_summary", [helper.make_tensor_value_info("features", T.FLOAT, ["batch", len(COLUMNS)])],
                              [helper.make_tensor_value_info("logits", T.FLOAT, ["batch", len(LABELS)])], init)
    fp = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)])
    fp.ir_version = 9
    onnx.checker.check_model(fp)
    temporary, output = directory / "temporary_fp32.onnx", directory / MODEL_NAME
    onnx.save(fp, temporary)
    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1

    def session(path):
        return ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])

    with torch.inference_mode():
        expected = net(torch.as_tensor((probe - mean) / scale, device=next(net.parameters()).device)).cpu().numpy()
    np.testing.assert_allclose(session(temporary).run(None, {"features": probe})[0], expected, rtol=.002, atol=.002)

    class Reader(CalibrationDataReader):
        used = 0

        def get_next(self):
            block = calibration[self.used:self.used + 128]
            self.used += len(block)
            return {"features": block} if len(block) else None

    reader = Reader()
    quantize_static(str(temporary), str(output), reader, quant_format=QuantFormat.QDQ, op_types_to_quantize=["MatMul"],
                    activation_type=QuantType.QInt8, weight_type=QuantType.QInt8, per_channel=True)
    packed = onnx.load(output, load_external_data=False)
    onnx.checker.check_model(packed)
    producers = {out: node for node in packed.graph.node for out in node.output}
    tensors = {t.name: t for t in packed.graph.initializer}
    layers = []
    for node in packed.graph.node:
        if node.op_type != "MatMul":
            continue
        activation, weight = (producers[v] for v in node.input)
        if (activation.op_type != "DequantizeLinear" or weight.op_type != "DequantizeLinear"
                or producers[activation.input[0]].op_type != "QuantizeLinear" or tensors[activation.input[2]].data_type != T.INT8
                or tensors[weight.input[0]].data_type != T.INT8 or activation.input[1] not in tensors):
            raise ValueError("Dense inputs must have static signed INT8 activations and weights")
        layers.append(list(tensors[weight.input[0]].dims))
    if (reader.used != len(calibration) or layers != [[14, 24], [24, 12], [12, 4]]
            or any(onnx.external_data_helper.uses_external_data(t) for t in tensors.values())):
        raise ValueError("Invalid quantized layout or incomplete calibration")
    cpu = session(output)
    if cpu.get_inputs()[0].shape != ["batch", 14] or cpu.get_outputs()[0].shape != ["batch", 4]:
        raise ValueError("Dynamic batch contract mismatch")
    for n in (1, 17, 500):
        result = cpu.run(None, {"features": calibration[:n]})[0]
        if result.shape != (n, 4) or not np.isfinite(result).all():
            raise ValueError("Quantized batch check failed")
    return output, cpu, {"format": "static QDQ, signed INT8 activations/weights", "calibration_rows_consumed": reader.used,
                         "dense_layers_with_int8_weights": len(layers), "weight_shapes": layers,
                         "external_weights": False, "verified_batches": [1, 17, 500]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, choices=[TRAIN_SEED], default=TRAIN_SEED)
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
    parser.add_argument("--teacher-epochs", type=int, default=14)
    parser.add_argument("--epochs", type=int, default=26)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--check-data", action="store_true")
    args = parser.parse_args()
    if min(args.teacher_epochs, args.epochs) < 1 or (not args.check_data and args.output_dir is None):
        parser.error("Training requires a destination and positive epoch counts")
    if not args.check_data:
        if args.device == "cuda":
            os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")
        import torch
        device = torch.device(args.device)
        if device.type == "cuda" and not torch.cuda.is_available():
            raise SystemExit("Requested CUDA training requires an available GPU.")
        if device.type == "cpu":
            torch.set_num_threads(2)
            torch.set_num_interop_threads(1)
    splits, audit, rows, groups = robust.build_development(DATA_SEED, smoke=args.check_data)
    inputs, novel, fingerprints, projected_audit = projected_partitions(splits)
    all_rows = {k: np.ones(len(inputs[k]), dtype=bool) for k in VALIDATION}
    metrics = {"seed": TRAIN_SEED, "partition_recipe": {"version": robust.RECIPE, "seed": DATA_SEED, "smoke": args.check_data},
               "dataset": audit, "development_membership": robust.membership_summary(rows, groups),
               "feature_count": len(COLUMNS), "columns": list(COLUMNS), "labels": list(LABELS),
               "projected_partitions": projected_audit, "projected_membership": robust.membership_summary(fingerprints, groups)}
    if args.check_data:
        if rebuild_projected_membership(metrics) != (fingerprints, groups) or robust.rebuild_membership(metrics) != (rows, groups):
            raise ValueError("Membership replay mismatch")
        for k in VALIDATION:
            y = splits[k][1]
            if evaluate(y, y, audit[k]["groups"], novel[k])["positive_macro_f1"] != 1:
                raise ValueError("Projection-unique score check failed")
        print(f"Compact development smoke passed: {len(rows)} full vectors, {len(fingerprints)} unique projected vectors, {len(groups)} groups.")
        return
    del rows, groups, fingerprints
    import onnx
    import onnxruntime
    sources = [Path(__file__), Path(compact_layout.__file__), Path(features.__file__),
               *(HERE / n for n in ("robust_train.py", "train.py", "noise_augment.py", "synthetic.py"))]
    metrics.update({"versions": {"python": sys.version, "numpy": np.__version__, "torch": str(torch.__version__),
                    "torch_cuda_build_version": torch.version.cuda, "cuda": torch.version.cuda if device.type == "cuda" else None,
                    "onnx": onnx.__version__, "onnxruntime": onnxruntime.__version__},
                    "source_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sources},
                    "real_checkin_miss_rate": None, "real_checkin_miss_rate_status": "unverified_no_labeled_real_data",
                    "configuration": {"teacher_widths": [51, 160, 96, 4], "student_widths": [14, 24, 12, 4],
                                      "teacher_epochs": args.teacher_epochs, "student_epochs": args.epochs, "batch_size": 1024,
                                      "temperature": robust.TEMPERATURE, "soft_target_weight": robust.SOFT_WEIGHT,
                                      "pairwise_margin_weight": robust.PAIR_WEIGHT, "loss": "cross-entropy and temperature-scaled KL with symmetric noise/refresh margin",
                                      "selection": "robust selection score on projection-unique ordinary and hard validation, group assignment preserved"}})
    net, mean, scale, model_selection = training(torch, splits, inputs, audit, novel, args.teacher_epochs, args.epochs, device)
    trained_on = next(net.parameters()).device
    if trained_on.type != args.device:
        raise RuntimeError("Requested and actual student training device differ")
    metrics.update({"training_device": trained_on.type, "gpu": torch.cuda.get_device_name(trained_on) if trained_on.type == "cuda" else None,
                    "threads": {"torch_intraop": torch.get_num_threads(), "torch_interop": torch.get_num_interop_threads()}})
    metrics.update(model_selection)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    calibration = np.concatenate([inputs["calibration_base"], inputs["calibration_domains"]])
    with tempfile.TemporaryDirectory(dir=args.output_dir) as tmp:
        directory = Path(tmp)
        output, cpu, quantization = export(torch, net, mean, scale, calibration, inputs["validation"][:200], directory)
        inference_options = cpu.get_session_options()
        metrics["threads"].update({"onnxruntime_inference_intraop": inference_options.intra_op_num_threads,
                                   "onnxruntime_inference_interop": inference_options.inter_op_num_threads})
        if output.stat().st_size > 1_500_000:
            raise RuntimeError("Model exceeds file size budget")
        scores_cpu = {k: cpu.run(None, {"features": inputs[k]})[0] for k in VALIDATION}
        if any(s.shape != (len(inputs[k]), 4) or not np.isfinite(s).all() for k, s in scores_cpu.items()):
            raise RuntimeError("Invalid CPU validation logits")
        metrics.update({"model_file": MODEL_NAME, "model_bytes": output.stat().st_size, "model_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
                        "quantization": quantization, "evaluation_provider": cpu.get_providers()[0],
                        "validation_int8": evaluate_validation(scores_cpu, splits, audit, all_rows),
                        "validation_int8_projection_unique": evaluate_validation(scores_cpu, splits, audit, novel)})
        report = directory / "training_metrics.json"
        report.write_text(json.dumps(metrics, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        os.replace(output, args.output_dir / MODEL_NAME)
        os.replace(report, args.output_dir / report.name)
    print(json.dumps({"frozen_model_sha256": metrics["model_sha256"], "validation_int8": metrics["validation_int8"]}), flush=True)


if __name__ == "__main__":
    main()
