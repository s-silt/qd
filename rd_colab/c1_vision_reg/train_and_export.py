"""Train DualHeadVisionRegNet on >= 120,000 synthetic images, export FP32 + Static INT8 ONNX,
and run one-shot blind evaluation on >= 6,000 physically isolated OOD JPEG images.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
from PIL import Image
import torch
import torch.nn as nn
import torch.nn.functional as F

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rd_colab.c1_vision_reg.model import DualHeadVisionRegNet, PatchOffsetBranch, ConcentricAngleBranch, count_parameters
from rd_colab.c1_vision_reg.synth_train import (
    CALIB_SEED,
    TRAIN_SEED,
    VAL_SEED,
    generate_patch_batch,
    generate_rotation_batch,
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_rotation_convention() -> float:
    """Verify synth_train's grid_sample rotation matches PIL.Image.rotate(theta_deg) CCW convention."""
    sz = 160
    arr = np.zeros((sz, sz, 3), dtype=np.uint8)
    arr[76:84, 110:145, 0] = 255  # bright red bar at 3 o'clock
    arr[30:55, 76:84, 1] = 255    # bright green bar at 12 o'clock

    theta_deg = 37.5
    pil_rot = np.asarray(
        Image.fromarray(arr, mode="RGB").rotate(theta_deg, resample=Image.Resampling.BILINEAR),
        dtype=np.float32,
    ) / 255.0

    t_in = torch.from_numpy(arr.astype(np.float32) / 255.0).permute(2, 0, 1).unsqueeze(0)
    ys = torch.arange(sz, dtype=torch.float32).view(1, sz, 1)
    xs = torch.arange(sz, dtype=torch.float32).view(1, 1, sz)
    cx = (sz - 1) * 0.5
    cy = (sz - 1) * 0.5
    rad = math.radians(theta_deg)
    x_src = cx + (xs - cx) * math.cos(rad) - (ys - cy) * math.sin(rad)
    y_src = cy + (xs - cx) * math.sin(rad) + (ys - cy) * math.cos(rad)
    grid = torch.stack([2.0 * x_src / (sz - 1) - 1.0, 2.0 * y_src / (sz - 1) - 1.0], dim=-1)
    torch_rot = F.grid_sample(t_in, grid, mode="bilinear", padding_mode="zeros", align_corners=True)
    torch_np = torch_rot.squeeze(0).permute(1, 2, 0).numpy()

    mad = float(np.mean(np.abs(pil_rot - torch_np)))
    if mad > 0.015:
        raise RuntimeError(f"Rotation convention mismatch between PIL and Torch: MAD={mad:.5f}")
    return mad


def compute_patch_loss(
    pred: torch.Tensor,
    col_logits: torch.Tensor,
    gt_x: torch.Tensor,
    gt_w: torch.Tensor,
    has_target: torch.Tensor,
) -> torch.Tensor:
    num_bins = PatchOffsetBranch.NUM_BINS
    bins = torch.arange(num_bins, dtype=torch.float32, device=pred.device).view(1, num_bins)
    u_gt = gt_x.unsqueeze(1) * float(num_bins) - 0.5
    target_dist = torch.exp(-0.5 * ((bins - u_gt) / 0.65) ** 2)
    target_dist = target_dist / (target_dist.sum(dim=1, keepdim=True) + 1e-8)

    log_p = F.log_softmax(col_logits, dim=1)
    kl_per_row = -(target_dist * log_p).sum(dim=1)

    pos_mask = has_target > 0.5
    if pos_mask.any():
        loss_bin = kl_per_row[pos_mask].mean()
        loss_x = (
            14.0 * F.smooth_l1_loss(pred[pos_mask, 0], gt_x[pos_mask], beta=0.008)
            + 4.0 * F.l1_loss(pred[pos_mask, 0], gt_x[pos_mask])
        )
        loss_w = 3.0 * F.smooth_l1_loss(pred[pos_mask, 1], gt_w[pos_mask], beta=0.012)
    else:
        loss_bin = pred.sum() * 0.0
        loss_x = loss_bin
        loss_w = loss_bin

    with torch.no_grad():
        acc_quality = torch.clamp(1.0 - torch.abs(pred[:, 0] - gt_x) / 0.045, 0.25, 1.0)
        conf_target = has_target * acc_quality
    loss_conf = F.binary_cross_entropy(torch.clamp(pred[:, 2], 1e-6, 1.0 - 1e-6), conf_target)
    return loss_bin + loss_x + loss_w + 0.6 * loss_conf


def compute_rot_loss(
    vec_pred: torch.Tensor,
    ang_logits: torch.Tensor,
    gt_theta: torch.Tensor,
) -> torch.Tensor:
    n_phi = ConcentricAngleBranch.N_PHI
    phis = torch.arange(n_phi, dtype=torch.float32, device=vec_pred.device).view(1, n_phi) * (
        2.0 * math.pi / float(n_phi)
    )
    ang_diff = 1.0 - torch.cos(phis - gt_theta.unsqueeze(1))
    q = torch.exp(-ang_diff / 0.012)
    q = q / (q.sum(dim=1, keepdim=True) + 1e-8)
    loss_bin = -(q * F.log_softmax(ang_logits, dim=1)).sum(dim=1).mean()

    gt_sin = torch.sin(gt_theta)
    gt_cos = torch.cos(gt_theta)
    ds = vec_pred[:, 0] - gt_sin
    dc = vec_pred[:, 1] - gt_cos
    loss_vec = 8.0 * (ds * ds + dc * dc).mean() + 3.0 * (torch.abs(ds) + torch.abs(dc)).mean()
    return 1.6 * loss_bin + loss_vec


@torch.no_grad()
def evaluate_dev_val(
    model: DualHeadVisionRegNet,
    val_patch: List[Tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]],
    val_rot: List[Tuple[torch.Tensor, torch.Tensor]],
    device: torch.device,
) -> Dict[str, float]:
    model.eval()
    px_errs: List[float] = []
    ang_errs: List[float] = []

    for img_a, gx, _gw, has_t in val_patch:
        img_a = img_a.to(device)
        out_a = model.patch_branch(img_a).cpu()
        pos = has_t > 0.5
        err_300 = torch.abs(out_a[pos, 0] - gx[pos]) * 300.0
        px_errs.extend(err_300.tolist())

    for img_b, gth in val_rot:
        img_b = img_b.to(device)
        out_b = model.rot_branch(img_b).cpu()
        pred_rad = torch.atan2(out_b[:, 0], out_b[:, 1]) % (2.0 * math.pi)
        diff_deg = torch.abs((pred_rad - gth + math.pi) % (2.0 * math.pi) - math.pi) * (180.0 / math.pi)
        ang_errs.extend(diff_deg.tolist())

    px_arr = np.asarray(px_errs, dtype=np.float64)
    ang_arr = np.asarray(ang_errs, dtype=np.float64)
    hit_4px = float(np.mean(px_arr <= 4.0))
    mae_deg = float(np.mean(ang_arr))
    hit_8deg = float(np.mean(ang_arr <= 8.0))
    score = hit_4px + hit_8deg - 0.08 * mae_deg
    return {
        "patch_hit_4px": round(hit_4px, 6),
        "patch_mae_px": round(float(np.mean(px_arr)), 4),
        "rot_mae_deg": round(mae_deg, 4),
        "rot_hit_8deg": round(hit_8deg, 6),
        "composite_score": round(score, 6),
    }


def export_fp32_and_int8(
    model: DualHeadVisionRegNet,
    out_dir: Path,
    calib_device: torch.device,
) -> Tuple[Path, Path]:
    import onnx
    import onnxruntime as ort
    from onnxruntime.quantization import CalibrationDataReader, QuantFormat, QuantType, quantize_static
    from onnxruntime.quantization.shape_inference import quant_pre_process

    model_cpu = model.cpu().eval()
    raw_onnx = out_dir / "_raw_export.onnx"
    fp32_onnx = out_dir / "vision_reg_v1_fp32.onnx"
    pre_onnx = out_dir / "_quant_prep.onnx"
    int8_onnx = out_dir / "vision_reg_v1_int8.onnx"

    dummy_a = torch.zeros((1, 3, 96, 192), dtype=torch.float32)
    dummy_b = torch.zeros((1, 3, 128, 128), dtype=torch.float32)

    export_kwargs: Dict[str, Any] = dict(
        input_names=["patch_input", "rot_input"],
        output_names=["patch_out", "rot_out"],
        opset_version=17,
        do_constant_folding=True,
    )
    try:
        torch.onnx.export(model_cpu, (dummy_a, dummy_b), str(raw_onnx), dynamo=False, **export_kwargs)
    except TypeError:
        torch.onnx.export(model_cpu, (dummy_a, dummy_b), str(raw_onnx), **export_kwargs)

    # Consolidate any external tensor data into a single self-contained .onnx file
    proto = onnx.load(str(raw_onnx), load_external_data=True)
    onnx.save_model(proto, str(fp32_onnx), save_as_external_data=False)

    # Prepare & calibrate Static INT8 ONNX
    quant_pre_process(str(fp32_onnx), str(pre_onnx), skip_symbolic_shape=True)

    pre_proto = onnx.load(str(pre_onnx))
    nodes_to_exclude = [
        node.name
        for node in pre_proto.graph.node
        if any(tok in (node.name or "") for tok in ("col_head", "ang_head", "conf_head"))
    ]

    cal_gen = torch.Generator(device=calib_device)
    cal_gen.manual_seed(CALIB_SEED)
    calib_feeds: List[Dict[str, np.ndarray]] = []
    for _ in range(256):
        ca, _, _, _ = generate_patch_batch(1, cal_gen, calib_device, neg_prob=0.05)
        cb, _ = generate_rotation_batch(1, cal_gen, calib_device)
        calib_feeds.append({
            "patch_input": ca.cpu().numpy().astype(np.float32),
            "rot_input": cb.cpu().numpy().astype(np.float32),
        })

    class _DualCalibReader(CalibrationDataReader):
        def __init__(self, items: List[Dict[str, np.ndarray]]) -> None:
            self._iter = iter(items)

        def get_next(self):
            return next(self._iter, None)

    quantize_static(
        model_input=str(pre_onnx),
        model_output=str(int8_onnx),
        calibration_data_reader=_DualCalibReader(calib_feeds),
        quant_format=QuantFormat.QDQ,
        op_types_to_quantize=["Conv", "MatMul", "Gemm"],
        nodes_to_exclude=nodes_to_exclude,
        per_channel=False,
        reduce_range=False,
        activation_type=QuantType.QUInt8,
        weight_type=QuantType.QInt8,
    )
    int8_proto = onnx.load(str(int8_onnx), load_external_data=True)
    onnx.save_model(int8_proto, str(int8_onnx), save_as_external_data=False)

    from rd_colab.c1_vision_reg.export_if_graph import build_if_gated_vision_onnx

    flat_fp32 = out_dir / "_flat_fp32.onnx"
    flat_int8 = out_dir / "_flat_int8.onnx"
    fp32_onnx.replace(flat_fp32)
    int8_onnx.replace(flat_int8)
    build_if_gated_vision_onnx(flat_fp32, fp32_onnx, optimize_5d_fft=True)
    build_if_gated_vision_onnx(flat_int8, int8_onnx, optimize_5d_fft=True)

    for tmp in (raw_onnx, Path(str(raw_onnx) + ".data"), pre_onnx, flat_fp32, flat_int8):
        if tmp.exists():
            tmp.unlink()

    # Verify single-head If-gated execution in ORT
    zero_a = np.zeros((1, 3, 96, 192), dtype=np.float32)
    zero_b = np.zeros((1, 3, 128, 128), dtype=np.float32)
    flag_t = np.array(True, dtype=bool)
    flag_f = np.array(False, dtype=bool)
    for cand in (fp32_onnx, int8_onnx):
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        sess = ort.InferenceSession(cand.read_bytes(), sess_options=opts, providers=["CPUExecutionProvider"])
        pa = sess.run(["vision_out"], {"is_patch": flag_t, "patch_input": zero_a, "rot_input": zero_b})[0]
        rb = sess.run(["vision_out"], {"is_patch": flag_f, "patch_input": zero_a, "rot_input": zero_b})[0]
        assert pa.shape == (1, 3) and rb.shape == (1, 3)

    return fp32_onnx, int8_onnx


def _decode_and_resize_np(raw_bytes: bytes, target_wh: Tuple[int, int]) -> np.ndarray:
    with Image.open(io.BytesIO(raw_bytes)) as im:
        im.draft("RGB", target_wh)
        if im.mode != "RGB":
            im = im.convert("RGB")
        if im.size != target_wh:
            im = im.resize(target_wh, Image.Resampling.BILINEAR)
        arr = np.asarray(im, dtype=np.float32) * np.float32(1.0 / 255.0)
        return np.ascontiguousarray(arr.transpose(2, 0, 1))[None]


def _gen_ood_chunk(args: Tuple[int, int, int, str]) -> Tuple[List[Any], List[Any]]:
    seed_offset, n_p, n_r, root_str = args
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    from rd_colab.c1_vision_reg.synth_ood_blind import generate_ood_suite
    return generate_ood_suite(n_patch=n_p, n_rot=n_r, seed=seed_offset)


def evaluate_blind_ood_onnx(
    onnx_path: Path,
    patch_ood: List[Tuple[bytes, Dict[str, float]]],
    rot_ood: List[Tuple[bytes, Dict[str, float]]],
) -> Dict[str, Any]:
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    raw_model = onnx_path.read_bytes()
    sess = ort.InferenceSession(raw_model, sess_options=opts, providers=["CPUExecutionProvider"])
    in_names = {t.name for t in sess.get_inputs()}
    use_if = "is_patch" in in_names
    zero_a = np.zeros((1, 3, 96, 192), dtype=np.float32)
    zero_b = np.zeros((1, 3, 128, 128), dtype=np.float32)
    flag_t = np.array(True, dtype=bool)
    flag_f = np.array(False, dtype=bool)

    px_errors: List[float] = []
    confs: List[float] = []
    e2e_patch_ns: List[int] = []
    for idx, (img_bytes, meta) in enumerate(patch_ood):
        t0 = time.perf_counter_ns()
        x = _decode_and_resize_np(img_bytes, (192, 96))
        if use_if:
            (out_a,) = sess.run(["vision_out"], {"is_patch": flag_t, "patch_input": x, "rot_input": zero_b})
        else:
            (out_a,) = sess.run(["patch_out"], {"patch_input": x, "rot_input": zero_b})
        t1 = time.perf_counter_ns()
        if idx >= 10 and idx < 210:
            e2e_patch_ns.append(t1 - t0)
        pred_x_300 = float(out_a[0, 0]) * 300.0
        px_errors.append(abs(pred_x_300 - meta["x_px_300"]))
        confs.append(float(out_a[0, 2]))

    ang_errors: List[float] = []
    e2e_rot_ns: List[int] = []
    for idx, (img_bytes, meta) in enumerate(rot_ood):
        t0 = time.perf_counter_ns()
        x = _decode_and_resize_np(img_bytes, (128, 128))
        if use_if:
            (out_b,) = sess.run(["vision_out"], {"is_patch": flag_f, "patch_input": zero_a, "rot_input": x})
        else:
            (out_b,) = sess.run(["rot_out"], {"patch_input": zero_a, "rot_input": x})
        t1 = time.perf_counter_ns()
        if idx >= 10 and idx < 210:
            e2e_rot_ns.append(t1 - t0)
        pred_deg = (math.degrees(math.atan2(float(out_b[0, 0]), float(out_b[0, 1]))) + 360.0) % 360.0
        gt_deg = meta["theta_deg"]
        diff = abs(((pred_deg - gt_deg + 180.0) % 360.0) - 180.0)
        ang_errors.append(diff)

    px_arr = np.asarray(px_errors, dtype=np.float64)
    ang_arr = np.asarray(ang_errors, dtype=np.float64)
    e2e_patch_ns.sort()
    e2e_rot_ns.sort()

    def _p(ns_list: List[int], q: float) -> float:
        return round(ns_list[math.ceil(len(ns_list) * q) - 1] / 1e6, 4)

    return {
        "model_bytes": len(raw_model),
        "model_mb": round(len(raw_model) / (1024.0 * 1024.0), 4),
        "model_sha256": hashlib.sha256(raw_model).hexdigest(),
        "ood_patch_samples": len(patch_ood),
        "ood_patch_hit_4px": round(float(np.mean(px_arr <= 4.0)), 6),
        "ood_patch_hit_3px": round(float(np.mean(px_arr <= 3.0)), 6),
        "ood_patch_mae_px": round(float(np.mean(px_arr)), 4),
        "ood_patch_mean_conf": round(float(np.mean(confs)), 4),
        "ood_rot_samples": len(rot_ood),
        "ood_rot_mae_deg": round(float(np.mean(ang_arr)), 4),
        "ood_rot_hit_8deg": round(float(np.mean(ang_arr <= 8.0)), 6),
        "ood_rot_hit_5deg": round(float(np.mean(ang_arr <= 5.0)), 6),
        "cloud_cpu_200_patch_ms": {"p50": _p(e2e_patch_ns, 0.50), "p99": _p(e2e_patch_ns, 0.99)},
        "cloud_cpu_200_rot_ms": {"p50": _p(e2e_rot_ns, 0.50), "p99": _p(e2e_rot_ns, 0.99)},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("/content/c1_vision_out"))
    parser.add_argument("--epochs", type=int, default=26)
    parser.add_argument("--steps-per-epoch", type=int, default=50)
    parser.add_argument("--batch-size", type=int, default=128)
    parser.add_argument("--lr", type=float, default=3.2e-3)
    parser.add_argument("--ood-per-head", type=int, default=3200)
    args = parser.parse_args()

    args.output_dir.mkdir(parents=True, exist_ok=True)
    started_utc = datetime.now(timezone.utc).isoformat()

    mad_rot = verify_rotation_convention()
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    gpu_name = torch.cuda.get_device_name(0) if device.type == "cuda" else "CPU"

    torch.manual_seed(TRAIN_SEED)
    if device.type == "cuda":
        torch.cuda.manual_seed_all(TRAIN_SEED)
        torch.backends.cudnn.benchmark = True

    model = DualHeadVisionRegNet().to(device)
    param_count = count_parameters(model)
    if param_count >= 800_000:
        raise RuntimeError(f"Parameter budget exceeded: {param_count} >= 800,000")

    print(
        f"[C1] Device={device} ({gpu_name}) | Params={param_count:,} | "
        f"RotConventionMAD={mad_rot:.5f}",
        flush=True,
    )

    # Pre-build fixed dev validation set (domain-isolated from OOD)
    val_gen = torch.Generator(device=device)
    val_gen.manual_seed(VAL_SEED)
    val_patch = [generate_patch_batch(128, val_gen, device, neg_prob=0.06) for _ in range(16)]
    val_patch_cpu = [(a.cpu(), b.cpu(), c.cpu(), d.cpu()) for a, b, c, d in val_patch]
    val_rot = [generate_rotation_batch(128, val_gen, device) for _ in range(16)]
    val_rot_cpu = [(a.cpu(), b.cpu()) for a, b in val_rot]

    train_gen = torch.Generator(device=device)
    train_gen.manual_seed(TRAIN_SEED)

    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=1e-4)
    total_steps = args.epochs * args.steps_per_epoch
    scheduler = torch.optim.lr_scheduler.OneCycleLR(
        optimizer,
        max_lr=args.lr,
        total_steps=total_steps,
        pct_start=0.12,
        anneal_strategy="cos",
    )

    history: List[Dict[str, Any]] = []
    best_score = -1e9
    best_epoch = 0
    best_state = None
    total_patch_imgs = 0
    total_rot_imgs = 0

    t_train_start = time.perf_counter()
    for epoch in range(1, args.epochs + 1):
        model.train()
        sum_la = 0.0
        sum_lb = 0.0
        ep_t0 = time.perf_counter()

        for _step in range(args.steps_per_epoch):
            img_a, gx, gw, has_t = generate_patch_batch(args.batch_size, train_gen, device, neg_prob=0.08)
            img_b, gth = generate_rotation_batch(args.batch_size, train_gen, device)
            total_patch_imgs += args.batch_size
            total_rot_imgs += args.batch_size

            optimizer.zero_grad(set_to_none=True)
            pred_a, col_logits = model.patch_branch.forward_with_logits(img_a)
            pred_b, ang_logits = model.rot_branch.forward_with_logits(img_b)

            loss_a = compute_patch_loss(pred_a, col_logits, gx, gw, has_t)
            loss_b = compute_rot_loss(pred_b, ang_logits, gth)
            loss = loss_a + loss_b
            loss.backward()
            nn.utils.clip_grad_norm_(model.parameters(), 3.0)
            optimizer.step()
            scheduler.step()

            sum_la += float(loss_a.detach())
            sum_lb += float(loss_b.detach())

        val_metrics = evaluate_dev_val(model, val_patch_cpu, val_rot_cpu, device)
        ep_sec = time.perf_counter() - ep_t0
        row = {
            "epoch": epoch,
            "loss_patch": round(sum_la / args.steps_per_epoch, 5),
            "loss_rot": round(sum_lb / args.steps_per_epoch, 5),
            "seconds": round(ep_sec, 2),
            **val_metrics,
        }
        history.append(row)
        print(
            f"[Epoch {epoch:02d}/{args.epochs:02d}] "
            f"lossA={row['loss_patch']:.4f} lossB={row['loss_rot']:.4f} | "
            f"devA_4px={row['patch_hit_4px']*100:.2f}% devB_MAE={row['rot_mae_deg']:.2f}deg "
            f"devB_8deg={row['rot_hit_8deg']*100:.2f}% ({ep_sec:.1f}s)",
            flush=True,
        )
        if val_metrics["composite_score"] > best_score:
            best_score = val_metrics["composite_score"]
            best_epoch = epoch
            best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}

    train_wall_sec = round(time.perf_counter() - t_train_start, 2)
    assert best_state is not None
    model.load_state_dict(best_state)

    print(
        f"[C1] Best dev epoch={best_epoch} | Exporting self-contained FP32 + Static INT8 ONNX...",
        flush=True,
    )
    fp32_path, int8_path = export_fp32_and_int8(model, args.output_dir, device)

    # Generate >= 6,000 physically isolated blind OOD JPEG samples ONLY AFTER model export/freeze
    from rd_colab.c1_vision_reg.synth_ood_blind import OOD_DEFAULT_SEED, generate_ood_suite
    print(
        f"[C1] Generating blind OOD JPEG dataset ({args.ood_per_head} + {args.ood_per_head} = "
        f"{2 * args.ood_per_head} images, seed={OOD_DEFAULT_SEED})...",
        flush=True,
    )
    t_ood0 = time.perf_counter()
    patch_ood, rot_ood = [], []
    n_chunks = 8
    chunk_sz = args.ood_per_head // n_chunks
    rem = args.ood_per_head - chunk_sz * n_chunks
    for ci in range(n_chunks):
        cnt = chunk_sz + (rem if ci == 0 else 0)
        p_part, r_part = generate_ood_suite(cnt, cnt, OOD_DEFAULT_SEED + ci * 10007)
        patch_ood.extend(p_part)
        rot_ood.extend(r_part)
        print(f"  [OOD gen] {len(patch_ood) + len(rot_ood)}/{2 * args.ood_per_head} ready", flush=True)
    ood_gen_sec = round(time.perf_counter() - t_ood0, 2)

    print(f"[C1] Blind OOD generated in {ood_gen_sec:.1f}s. Evaluating FP32 and Static INT8...", flush=True)
    eval_fp32 = evaluate_blind_ood_onnx(fp32_path, patch_ood, rot_ood)
    eval_int8 = evaluate_blind_ood_onnx(int8_path, patch_ood, rot_ood)

    import onnx
    import onnxruntime as ort
    summary = {
        "started_utc": started_utc,
        "finished_utc": datetime.now(timezone.utc).isoformat(),
        "environment": {
            "python": sys.version.split()[0],
            "torch": torch.__version__,
            "cuda": torch.version.cuda,
            "gpu_name": gpu_name,
            "onnx": onnx.__version__,
            "onnxruntime": ort.__version__,
        },
        "architecture": {
            "name": "DualHeadVisionRegNet",
            "parameters": param_count,
            "parameter_limit": 800_000,
            "patch_input_shape": [1, 3, 96, 192],
            "rot_input_shape": [1, 3, 128, 128],
        },
        "training": {
            "train_seed": TRAIN_SEED,
            "val_seed": VAL_SEED,
            "calib_seed": CALIB_SEED,
            "epochs": args.epochs,
            "steps_per_epoch": args.steps_per_epoch,
            "batch_size": args.batch_size,
            "unique_patch_train_images": total_patch_imgs,
            "unique_rot_train_images": total_rot_imgs,
            "total_unique_train_images": total_patch_imgs + total_rot_imgs,
            "best_epoch": best_epoch,
            "train_wall_seconds": train_wall_sec,
            "history": history,
        },
        "ood_protocol": {
            "script": "rd_colab/c1_vision_reg/synth_ood_blind.py",
            "ood_base_seed": OOD_DEFAULT_SEED,
            "total_ood_images": len(patch_ood) + len(rot_ood),
            "jpeg_qf_range": [55, 75],
            "unseen_patch_shapes": ["trapezoid", "arch_trapezoid", "dome_capsule", "bevel_hexagon"],
            "unseen_shadow_alpha": [0.38, 0.54],
            "unseen_rim_alpha": [0.66, 0.78],
            "unseen_freq_bands": [[3.7, 5.3], [8.6, 11.4]],
            "unseen_seam_radii": [[0.39, 0.44], [0.56, 0.61]],
            "unseen_seam_feather_sigma_px": [2.1, 3.2],
        },
        "candidates": {
            "fp32": eval_fp32,
            "int8": eval_int8,
        },
    }
    report_json = args.output_dir / "cloud_training_and_ood.json"
    report_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("[C1] Summary:", json.dumps({"fp32": eval_fp32, "int8": eval_int8}, indent=2), flush=True)


if __name__ == "__main__":
    main()
