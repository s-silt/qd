"""Colab T4 entry point. Fit on the training stream, select on PIL dev, then freeze and test."""

import argparse
import copy
import hashlib
import io
import json
import os
import tempfile
import time
from collections import Counter
from pathlib import Path

import numpy as np

from metrics import OPERATING_THRESHOLD, compute_map50, modal_operating_metrics
from nms_numpy import corners, decode_and_nms
from runtime import atomic_json, cpu_session, file_identity, infer, preprocess
from synth_dev import DEV_COUNT, DEV_SEED, generate_dev_frame
from synth_train import TRAIN_SEED, BatchGenerator, benchmark

CALIBRATION_SEED = 37266109
HERE = Path(__file__).resolve().parent
AP_MAX_DETECTIONS = 100


def detection_loss(heat_logits, box_logits, classes, boxes):
    import torch
    from torch.nn import functional as F

    # Keep focal logs, tiny positive box areas and CIoU in float32 under CUDA AMP.
    heat, box_logits = heat_logits.float(), box_logits.float()
    batch, _, rows, cols = heat.shape
    valid = classes >= 0
    scale = boxes.new_tensor([cols, rows])
    centers = boxes[:, :, :2] * scale
    cells = centers.floor().long()
    col, row = cells[:, :, 0].clamp(0, cols - 1), cells[:, :, 1].clamp(0, rows - 1)
    gx = torch.arange(cols, device=heat.device, dtype=heat.dtype).view(1, 1, 1, cols)
    gy = torch.arange(rows, device=heat.device, dtype=heat.dtype).view(1, 1, rows, 1)
    sigma = (boxes[:, :, 2:] * scale * 0.28).clamp(0.92, 1.95)
    # Continuous center Gaussian relaxes boundary-straddling neighbor suppression cleanly
    cx_cont = centers[:, :, 0, None, None] - 0.5
    cy_cont = centers[:, :, 1, None, None] - 0.5
    dist = ((gx - cx_cont) / sigma[:, :, 0, None, None]).square()
    dist = dist + ((gy - cy_cont) / sigma[:, :, 1, None, None]).square()
    gaussian = torch.exp(-0.5 * dist)
    class_mask = F.one_hot(classes.clamp_min(0), num_classes=4).float() * valid[:, :, None]
    soft_target = (gaussian[:, :, None] * class_mask[:, :, :, None, None]).amax(1)
    exact_cell = (gx.long() == col[:, :, None, None]) & (gy.long() == row[:, :, None, None])
    positive = (exact_cell[:, :, None] & (class_mask[:, :, :, None, None] > 0.5)).any(1)
    prob = heat.sigmoid()
    pos_weight = heat.new_tensor([5.0, 3.8, 3.8, 3.8]).view(1, 4, 1, 1)
    focal = torch.where(
        positive,
        -pos_weight * F.logsigmoid(heat) * (1.0 - 0.25 * prob),
        -F.logsigmoid(-heat) * prob.square() * (1 - soft_target).pow(4),
    )
    count = valid.sum().clamp_min(1)

    # Suppress false peaks ONLY for classes absent from the frame (never reward wrong-cell amax!)
    cls_ids = torch.arange(4, device=heat.device).view(1, 1, 4)
    has_cls = ((classes[:, :, None] == cls_ids) & valid[:, :, None]).any(dim=1).float()
    peak_logits = heat.amax(dim=(2, 3))
    absent_loss = (-F.logsigmoid(-peak_logits) * (1.0 - has_cls)).mean()

    indices = (row * cols + col).unsqueeze(1).expand(batch, 4, -1)
    pred = box_logits.flatten(2).gather(2, indices).transpose(1, 2).sigmoid()
    grid = torch.stack((col, row), dim=-1)
    xy = (grid + pred[:, :, :2]) / scale
    wh, truth_wh = pred[:, :, 2:], boxes[:, :, 2:]
    truth_xy = boxes[:, :, :2]
    lo, hi = xy - wh / 2, xy + wh / 2
    truth_lo, truth_hi = truth_xy - truth_wh / 2, truth_xy + truth_wh / 2
    intersect = (torch.minimum(hi, truth_hi) - torch.maximum(lo, truth_lo)).clamp_min(0).prod(-1)
    iou = intersect / (wh.prod(-1) + truth_wh.prod(-1) - intersect).clamp_min(1e-7)
    diagonal = (torch.maximum(hi, truth_hi) - torch.minimum(lo, truth_lo)).square().sum(-1).clamp_min(1e-7)
    v = (4 / np.pi**2) * (
        torch.atan2(wh[:, :, 0], wh[:, :, 1])
        - torch.atan2(truth_wh[:, :, 0], truth_wh[:, :, 1].clamp_min(1e-7))
    ).square()
    alpha = (v / (1 - iou + v + 1e-7)).detach()
    ciou = iou - (xy - truth_xy).square().sum(-1) / diagonal - alpha * v
    offset_l1 = F.smooth_l1_loss(pred[:, :, :2], centers - grid, beta=0.08, reduction="none").sum(-1)
    size_l1 = F.smooth_l1_loss(wh, truth_wh, beta=0.03, reduction="none").sum(-1)
    return (focal.sum() + ((2.2 * (1 - ciou) + 1.5 * offset_l1 + 4.5 * size_l1) * valid).sum()) / count + 0.8 * absent_loss


def check_model_contract(model, device):
    import torch

    expected = {
        "stem": [24, 128, 72],
        "stage1": [40, 64, 36],
        "stage2": [64, 32, 18],
        "stage3": [96, 16, 9],
        "context": [96, 16, 9],
        "fuse": [64, 32, 18],
        "hm_head": [4, 32, 18],
        "box_head": [4, 32, 18],
    }
    seen = {}

    def capture(name):
        def record(_module, _inputs, output):
            seen[name] = list(output.shape[1:])

        return record

    hooks = [getattr(model, name).register_forward_hook(capture(name)) for name in expected]
    try:
        with torch.inference_mode():
            out = model.eval()(torch.zeros(2, 3, 256, 144, device=device))
    finally:
        for hook in hooks:
            hook.remove()
    params = sum(p.numel() for p in model.parameters())
    if seen != expected or tuple(out.shape) != (2, 8, 32, 18) or params >= 350000:
        raise RuntimeError(f"Detector contract failed: {seen}, {out.shape}, {params} parameters")
    return {"parameters": params, "stages_chw": seen}


def dev_set():
    import torch

    pixels = np.empty((DEV_COUNT, 3, 256, 144), np.float32)
    truth, flags = [], []
    for i in range(DEV_COUNT):
        encoded, gt, modal = generate_dev_frame(i)
        pixels[i] = preprocess(encoded)[0]
        truth.append(gt)
        flags.append(modal)
    return torch.from_numpy(pixels).to("cuda"), truth, flags


def dev_maps(model, images):
    import torch

    model.eval()
    with torch.inference_mode():
        return np.concatenate(
            [
                model(batch.contiguous(memory_format=torch.channels_last)).cpu().numpy()
                for batch in images.split(64)
            ]
        )


def ranked_detections(dets):
    # Full score range for AP. A deployment threshold here would bias the precision/recall curve.
    return decode_and_nms(dets, conf_threshold=0.0, top_k=AP_MAX_DETECTIONS)


def assess_dev(maps, truth, flags):
    predictions = [ranked_detections(out) for out in maps]
    result = compute_map50(predictions, truth)
    result["modal_at_threshold"] = modal_operating_metrics(predictions, truth, flags)
    return result


def fit_modal_calibration(maps, truth, flags):
    # A positive gain preserves the ranking of all modal peaks within a frame.
    idx = np.arange(len(maps))
    row, col = np.unravel_index(maps[:, 0].reshape(len(idx), -1).argmax(1), (32, 18))
    p = np.clip(maps[idx, 0, row, col].astype(np.float64), 1e-7, 1 - 1e-7)
    logits = np.log(p) - np.log1p(-p)
    cx = (col + maps[idx, 4, row, col]) / 18
    cy = (row + maps[idx, 5, row, col]) / 32
    hit = np.zeros(len(idx), bool)
    for i, targets in enumerate(truth):
        for target in targets:
            if target["cls"] == 0:
                x_min, t, r, b = corners(target["bbox"])
                hit[i] = x_min < cx[i] < r and t < cy[i] < b
    modal = np.asarray(flags, bool)
    best = None
    for gain in (0.85, 1.0, 1.15, 1.30, 1.50):
        for bias in np.arange(-1.5, 3.05, 0.15):
            scores = 1 / (1 + np.exp(-(gain * logits + bias)))
            hit82 = np.mean(hit[modal] & (scores[modal] >= 0.82))
            fpr82 = np.mean(scores[~modal] >= 0.82)
            fpr55 = np.mean(scores[~modal] >= 0.55)
            shortfall = max(0, 0.985 - hit82) + 14 * max(0, fpr82 - 0.005) + 3 * max(0, fpr55 - 0.022)
            margin = np.mean(hit[modal] & (scores[modal] >= 0.86)) - np.mean(scores[~modal] >= 0.50)
            rank = (-shortfall, hit82, -fpr82, margin, -abs(bias) - abs(gain - 1))
            if best is None or rank > best[0]:
                best = (rank, float(gain), float(bias))
    calibrated = 1 / (1 + np.exp(-(best[1] * logits + best[2])))
    return {
        "logit_gain": best[1],
        "logit_bias": best[2],
        "fit_frames": len(flags),
        "split": "dev",
        "modal_hit_at_0.85": float(np.mean(hit[modal] & (calibrated[modal] >= 0.85))),
        "normal_peak_p99": float(np.percentile(calibrated[~modal], 99)),
    }


def train(args):
    import torch
    from model import GuiDetector

    if not torch.cuda.is_available():
        raise RuntimeError("Run train_and_export.py in a Colab GPU runtime.")
    torch.manual_seed(TRAIN_SEED)
    torch.cuda.manual_seed_all(TRAIN_SEED)
    torch.backends.cudnn.benchmark = True
    render_measurement = benchmark(80000, 128)
    print("80,000-frame renderer timing", render_measurement, flush=True)
    generator = BatchGenerator()
    images, truth, flags = dev_set()
    model = GuiDetector().to(device="cuda", memory_format=torch.channels_last)
    contract = check_model_contract(model, "cuda")
    opt = torch.optim.AdamW(model.parameters(), lr=0.002, weight_decay=1e-4)
    total_steps = args.epochs * args.steps_per_epoch
    schedule = torch.optim.lr_scheduler.OneCycleLR(
        opt, max_lr=0.002, total_steps=total_steps, pct_start=0.10, div_factor=10, final_div_factor=100
    )
    scaler = torch.amp.GradScaler("cuda")
    history, best_score, best_state, best_epoch = [], -float("inf"), None, 0
    start = time.perf_counter()
    for epoch in range(1, args.epochs + 1):
        model.train()
        loss_total = torch.zeros((), device="cuda")
        for _ in range(args.steps_per_epoch):
            pixels, classes, boxes = generator.generate(args.batch_size)
            opt.zero_grad(set_to_none=True)
            with torch.autocast("cuda", dtype=torch.float16):
                hm, reg = model.forward_raw(pixels.contiguous(memory_format=torch.channels_last))
            loss = detection_loss(hm, reg, classes, boxes)
            scaler.scale(loss).backward()
            scaler.unscale_(opt)
            torch.nn.utils.clip_grad_norm_(model.parameters(), 10.0)
            scaler.step(opt)
            scaler.update()
            schedule.step()
            loss_total += loss.detach()
        mean_loss = loss_total.item() / args.steps_per_epoch
        if not np.isfinite(mean_loss):
            raise FloatingPointError(f"Non-finite loss at epoch {epoch}")
        quality = assess_dev(dev_maps(model, images), truth, flags)
        deploy = quality["modal_at_threshold"]["0.82"]
        score = quality["map50"] + 0.20 * deploy["point_in_box_hit_rate"] - 0.8 * deploy["modal_free_fpr"]
        if score > best_score:
            best_score, best_epoch, best_state = score, epoch, copy.deepcopy(model.state_dict())
        history.append({"epoch": epoch, "loss": mean_loss, **quality})
        ap_c = quality["ap50_per_class"]
        print(
            f"epoch {epoch}/{args.epochs} loss {mean_loss:.4f} dev mAP50 {quality['map50']:.4f} "
            f"[M={ap_c['MODAL_DISMISS']:.3f} N={ap_c['NAV_PROFILE_TAB']:.3f} "
            f"C={ap_c['CHECKIN_TRIGGER']:.3f} S={ap_c['SIGNED_BADGE']:.3f}] "
            f"hit82={deploy['point_in_box_hit_rate']:.3f} fpr82={deploy['modal_free_fpr']:.4f}",
            flush=True,
        )
    model.load_state_dict(best_state)
    calibration = fit_modal_calibration(dev_maps(model, images), truth, flags)
    with torch.no_grad():
        head = model.hm_head[-1]
        head.weight[0].mul_(calibration["logit_gain"])
        head.bias[0].mul_(calibration["logit_gain"]).add_(calibration["logit_bias"])
    model.eval().requires_grad_(False)
    calibration["calibrated_dev"] = assess_dev(dev_maps(model, images), truth, flags)
    calibration_images = []
    separate = BatchGenerator(seed=CALIBRATION_SEED)
    for _ in range(4):
        calibration_images.append(separate.generate(64)[0].cpu().numpy())
    coverage = generator.coverage
    if (
        coverage["textless_cross"] < 0.4 * coverage["modal"]
        or coverage["checkin_without_named_text"] < 0.4 * coverage["checkin"]
    ):
        raise RuntimeError(f"Training appearance coverage failed: {coverage}")
    info = {
        "seed": TRAIN_SEED,
        "train_frames": generator.count,
        "appearance_counts": coverage,
        "epochs": args.epochs,
        "steps_per_epoch": args.steps_per_epoch,
        "batch_size": args.batch_size,
        "dev_seed": DEV_SEED,
        "dev_frames": len(flags),
        "best_epoch": best_epoch,
        "history": history,
        "modal_calibration": calibration,
        "gpu": torch.cuda.get_device_name(),
        "torch": str(torch.__version__),
        "renderer_benchmark": render_measurement,
        "training_and_dev_seconds": time.perf_counter() - start,
        "model": contract,
    }
    return model.cpu().to(memory_format=torch.contiguous_format), np.concatenate(calibration_images), info


def standalone_graph(path, qdq):
    import onnx

    graph = onnx.load(str(path), load_external_data=False)
    if any(
        t.data_location == onnx.TensorProto.EXTERNAL or t.external_data for t in graph.graph.initializer
    ):
        raise RuntimeError(f"External initializer in {path}")
    onnx.checker.check_model(graph, full_check=True)
    opsets = {entry.domain: entry.version for entry in graph.opset_import}
    ops = {n.op_type for n in graph.graph.node}
    if opsets.get("") != 17 or (qdq and not {"QuantizeLinear", "DequantizeLinear"}.issubset(ops)):
        raise RuntimeError(f"ONNX opset/QDQ contract failed for {path}")
    return graph


def static_int8(fp32, int8, samples):
    import onnx
    from onnxruntime.quantization import CalibrationDataReader, QuantFormat, QuantType, quantize_static
    from onnxruntime.quantization.shape_inference import quant_pre_process

    if samples.shape != (256, 3, 256, 144) or samples.dtype != np.float32:
        raise ValueError("Static calibration requires 256 float32 inputs")
    graph = standalone_graph(fp32, False)
    shapes = {t.name: tuple(t.dims) for t in graph.graph.initializer}
    exclude = [
        node.name
        for node in graph.graph.node
        if node.op_type == "Conv" and shapes.get(node.input[1]) == (4, 64, 1, 1)
    ]
    if len(exclude) != 2:
        raise RuntimeError(f"Could not identify both final prediction convolutions: {exclude}")

    class Reader(CalibrationDataReader):
        def __init__(self):
            self.index = 0

        def get_next(self):
            if self.index >= len(samples):
                return None
            self.index += 1
            return {"gui_input": samples[self.index - 1 : self.index]}

    reader = Reader()
    with tempfile.TemporaryDirectory(prefix="pre-qdq-", dir=Path(int8).parent) as work:
        prepared = Path(work) / "shape_inferred.onnx"
        quant_pre_process(
            str(fp32),
            str(prepared),
            skip_optimization=True,
            skip_symbolic_shape=True,
            save_as_external_data=False,
        )
        quantize_static(
            str(prepared),
            str(int8),
            reader,
            quant_format=QuantFormat.QDQ,
            activation_type=QuantType.QUInt8,
            weight_type=QuantType.QInt8,
            per_channel=True,
            op_types_to_quantize=["Conv"],
            nodes_to_exclude=exclude,
            use_external_data_format=False,
        )
    if reader.index != 256:
        raise RuntimeError(f"Calibrator consumed {reader.index} inputs")
    graph = standalone_graph(int8, True)
    onnx.save_model(graph, str(int8), save_as_external_data=False)
    return {
        "seed": CALIBRATION_SEED,
        "frames": reader.index,
        "excluded_convs": exclude,
        "format": "static QDQ",
    }


def export_models(model, samples, output_dir):
    import onnx
    import torch

    paths = {tag: output_dir / f"app_gui_grounding_v1_{tag}.onnx" for tag in ("fp32", "int8")}
    inp = torch.from_numpy(samples[:1])
    buffer = io.BytesIO()
    with torch.inference_mode():
        expected = model(inp).numpy()
        torch.onnx.export(
            model,
            (inp,),
            buffer,
            input_names=["gui_input"],
            output_names=["dets_map"],
            opset_version=17,
            dynamo=False,
            external_data=False,
        )
    graph = onnx.load_model_from_string(buffer.getvalue())
    onnx.save_model(graph, str(paths["fp32"]), save_as_external_data=False)
    quant_info = static_int8(paths["fp32"], paths["int8"], samples)
    for tag, path in paths.items():
        session = cpu_session(path)
        (out,) = session.run(None, {"gui_input": samples[:1]})
        if not np.isfinite(out).all() or out.min() < 0 or out.max() > 1:
            raise RuntimeError(f"Invalid probability or geometry from {tag}")
        if tag == "fp32":
            np.testing.assert_allclose(out, expected, rtol=2e-4, atol=3e-5)
    return paths, {tag: file_identity(p) for tag, p in paths.items()}, quant_info


def evaluate_frozen(paths, frozen, workers):
    if set(paths) != {"fp32", "int8"} or frozen != {
        tag: file_identity(path) for tag, path in paths.items()
    }:
        raise RuntimeError("Both frozen model identities are required before opening the blind split")
    # The only blind import in the training program. All optimization and both exports have ended.
    from synth_ood_blind import OOD_COUNT, OOD_SEED, frame_spec, iter_frames

    sessions = {tag: cpu_session(path) for tag, path in paths.items()}
    ranked = {tag: [] for tag in sessions}
    timing = {tag: [] for tag in sessions}
    truth, flags = [], []
    counts = Counter()
    digest = hashlib.sha256()
    for i, (encoded, gt, modal) in enumerate(iter_frames(OOD_COUNT, workers=workers)):
        spec = frame_spec(i)
        counts["modal" if modal else "modal_free"] += 1
        counts["textless_dismiss"] += int(modal and spec.modal in ("lower_cross", "upper_cross"))
        active = any(t["cls"] == 2 for t in gt)
        counts["checkin"] += int(active)
        counts["checkin_without_named_text"] += int(active and "签到" not in spec.action_text)
        digest.update(hashlib.sha256(encoded).digest())
        digest.update(json.dumps([gt, modal], sort_keys=True, separators=(",", ":")).encode())
        truth.append(gt)
        flags.append(modal)
        inp = preprocess(encoded)
        for tag, session in sessions.items():
            if i < 115:
                t0 = time.perf_counter_ns()
                infer(session, encoded)
                elapsed = (time.perf_counter_ns() - t0) / 1e6
                if i >= 15:
                    timing[tag].append(elapsed)
            (output,) = session.run(None, {"gui_input": inp})
            ranked[tag].append(ranked_detections(output))
        if (i + 1) % 700 == 0:
            print(f"Blind evaluation {i + 1}/{OOD_COUNT}", flush=True)
    if (counts["modal"], counts["modal_free"]) != (2600, 1600):
        raise RuntimeError(f"Incomplete blind split: {counts}")
    if (
        counts["textless_dismiss"] < 0.4 * counts["modal"]
        or counts["checkin_without_named_text"] < 0.4 * counts["checkin"]
    ):
        raise RuntimeError(f"Blind appearance coverage failed: {counts}")
    result = {}
    for tag, detections in ranked.items():
        ap = compute_map50(detections, truth)
        if any(n == 0 for n in ap["ground_truth_counts"].values()):
            raise RuntimeError("Missing blind class")
        rates = modal_operating_metrics(detections, truth, flags)
        op = rates[f"{OPERATING_THRESHOLD:.2f}"]
        if file_identity(paths[tag]) != frozen[tag]:
            raise RuntimeError(f"Frozen artifact changed during evaluation: {tag}")
        result[tag] = {
            **frozen[tag],
            **ap,
            "filename": paths[tag].name,
            "ood_map50": ap["map50"],
            "modal_at_threshold": rates,
            "ood_modal_point_in_box_hit_rate": op["point_in_box_hit_rate"],
            "ood_modal_free_fpr": op["modal_free_fpr"],
            "cloud_cpu_e2e_ms": {
                "warmup": 15,
                "frames": 100,
                "p50": float(np.median(timing[tag])),
                "p99": float(np.percentile(timing[tag], 99)),
            },
        }
    split = {
        "seed": OOD_SEED,
        "frames": len(flags),
        "counts": dict(counts),
        "ordered_frames_sha256": digest.hexdigest(),
        "operating_threshold": OPERATING_THRESHOLD,
        "ap_score_floor": 0.0,
        "ap_max_detections": AP_MAX_DETECTIONS,
    }
    return result, split


def main():
    import onnxruntime as ort

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=HERE / "results")
    parser.add_argument("--epochs", type=int, default=28)
    parser.add_argument("--steps-per-epoch", type=int, default=50)
    parser.add_argument("--batch-size", type=int, default=64)
    parser.add_argument("--workers", type=int, default=min(4, os.cpu_count() or 1))
    args = parser.parse_args()
    if (
        min(args.epochs, args.steps_per_epoch, args.batch_size) < 1
        or args.epochs * args.steps_per_epoch * args.batch_size < 80000
    ):
        parser.error("The training schedule must cover at least 80,000 frames")
    model, samples, info = train(args)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    paths, frozen, quant = export_models(model, samples, args.output_dir)
    print("Frozen ONNX identities", frozen, flush=True)
    models, split = evaluate_frozen(paths, frozen, args.workers)
    report = {
        "schema": "c4_gui_grounding_v1",
        "training": info,
        "static_calibration": quant,
        "onnxruntime": ort.__version__,
        "blind_ood": split,
        "models": models,
    }
    path = args.output_dir / "cloud_training_and_ood.json"
    atomic_json(path, report)
    print(path, {tag: entry["ood_map50"] for tag, entry in models.items()}, flush=True)


if __name__ == "__main__":
    main()
