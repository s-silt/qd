"""CPU acceptance checks for the renderers, decoder, metrics and artifact handoff."""

import argparse
import copy
import hashlib
import importlib.util
import io
import json
import platform
import tempfile
import time
import timeit
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image, __version__ as pillow_version

import local_benchmark as bench
from metrics import compute_map50, modal_operating_metrics
from nms_numpy import CLASS_NAMES, decode_and_nms
from runtime import atomic_json, cpu_session, file_identity, infer, preprocess
from synth_dev import DEV_COUNT, generate_dev_frame
from synth_ood_blind import OOD_COUNT, OOD_SEED, frame_spec, generate_frame, iter_frames
from synth_train import TRAIN_SEED, WIDE_VARIANTS, build_atlas, sample_scenes
from train_and_export import evaluate_frozen, fit_modal_calibration, static_int8

HERE = Path(__file__).resolve().parent


def oracle_map(truth, jitter=False):
    output = np.zeros((1, 8, 32, 18), np.float32)
    for target in truth:
        x, y, w, h = target["bbox"]
        if jitter:
            x, y, w, h = x + 0.04 * w, y - 0.04 * h, 0.96 * w, 1.03 * h
        gx, gy = x * 18, y * 32
        col, row = int(gx), int(gy)
        output[0, target["cls"], row, col] = 0.96
        output[0, 4:, row, col] = (gx - col, gy - row, w, h)
    return output


def inspect_frame(frame, index):
    encoded, truth, modal = frame
    spec = frame_spec(index)
    with Image.open(io.BytesIO(encoded)) as img:
        assert img.format == spec.encoding and img.size == (360, spec.height)
        img.load()
    assert modal == bool(spec.modal)
    classes = [t["cls"] for t in truth]
    assert classes == [0] if modal else (1 in classes and 0 not in classes and not {2, 3} <= set(classes))
    for target in truth:
        x, y, w, h = target["bbox"]
        assert 0 < w <= 1 and 0 < h <= 1
        assert (
            0 <= x - w / 2 + 1e-7
            and x + w / 2 <= 1 + 1e-7
            and 0 <= y - h / 2 + 1e-7
            and y + h / 2 <= 1 + 1e-7
        )
    return classes


def check_screens_and_metrics():
    frames = [generate_frame(i) for i in range(12)]
    assert len({hashlib.sha256(f[0]).digest() for f in frames}) == len(frames)
    assert frames[0] == generate_frame(0)
    counts = Counter()
    for i, frame in enumerate(frames):
        counts.update(inspect_frame(frame, i))
        tensor = preprocess(frame[0])
        assert tensor.shape == (1, 3, 256, 144) and tensor.dtype == np.float32 and tensor.flags.c_contiguous
        assert 0 <= tensor.min() < tensor.max() <= 1
    assert set(counts) == set(range(4))
    truth = [f[1] for f in frames]
    flags = [f[2] for f in frames]
    exact = [decode_and_nms(oracle_map(gt)) for gt in truth]
    noisy = [decode_and_nms(oracle_map(gt, True)) for gt in truth]
    for detections in (exact, noisy):
        ap = compute_map50(detections, truth)
        assert list(ap["ap50_per_class"].values()) == [1.0] * 4 and ap["map50"] == 1
        for rate in modal_operating_metrics(detections, truth, flags).values():
            assert rate["point_in_box_hit_rate"] == 1 and rate["modal_free_fpr"] == 0
    assert all(
        np.allclose(p["bbox"], g["bbox"], atol=1e-6)
        for ds, gs in zip(exact, truth)
        for p in ds
        for g in gs
        if p["cls"] == g["cls"]
    )
    # One higher-scoring wrong tap on a modal and one high-scoring false alarm on a free page.
    bad = {"cls": 0, "conf": 0.99, "bbox": [0.02, 0.02, 0.02, 0.02]}
    noisy[flags.index(True)].append(bad)
    noisy[flags.index(False)].append(bad)
    perturbed = compute_map50(noisy, truth)
    rate = modal_operating_metrics(noisy, truth, flags)["0.82"]
    assert (
        0 < perturbed["map50"] < 1
        and rate["point_hits"] == sum(flags) - 1
        and rate["false_positive_frames"] == 1
    )
    return {
        "frames": 12,
        "classes": {CLASS_NAMES[k]: v for k, v in sorted(counts.items())},
        "oracle_map50": 1.0,
        "jittered_boxes_map50": 1.0,
        "injected_errors_map50": perturbed["map50"],
        "injected_errors_at_0.82": rate,
        "formats": sorted({frame_spec(i).encoding for i in range(12)}),
        "native_heights": sorted({frame_spec(i).height for i in range(12)}),
    }


def check_decoder_and_ap_edges():
    a = np.zeros((8, 32, 18), np.float32)
    assert decode_and_nms(a) == []
    a[4:] = np.array([0.5, 0.5, 0.65, 0.4])[:, None, None]
    a[0, 10, 6], a[0, 10, 7], a[0, 10, 8], a[2, 10, 6] = 0.97, 0.86, 0.91, 0.93
    sparse = decode_and_nms(a)
    assert [p["cls"] for p in sparse] == [0, 2] and decode_and_nms(a, top_k=1) == sparse[:1]
    # Force the dense peak-filter path without changing the high-score ranking.
    a[3, 22:25, :] = 0.37
    assert [p for p in decode_and_nms(a) if p["conf"] > 0.8] == sparse
    a.fill(0)
    a[4:, 0, 0] = (0.05, 0.05, 0.3, 0.2)
    a[1, 0, 0] = 0.9
    assert decode_and_nms(a)[0]["xyxy"][:2] == [0.0, 0.0]
    gt = {"cls": 0, "bbox": [0.5, 0.5, 0.5, 0.5]}
    right = {**gt, "conf": 0.9}
    wrong = {**gt, "conf": 0.95, "bbox": [0.05, 0.05, 0.02, 0.02]}
    assert compute_map50([[wrong, right]], [[gt]])["map50"] == 0.5
    assert np.isclose(compute_map50([[right], []], [[gt], [gt]])["map50"], 51 / 101)
    assert np.isclose(
        compute_map50([[right, right], [{**right, "conf": 0.7}]], [[gt], [gt]])["map50"],
        (51 + 50 * 2 / 3) / 101,
    )
    # IoU exactly one half qualifies. A tap exactly on the edge does not.
    half = {**right, "bbox": [0.375, 0.5, 0.25, 0.5]}
    edge = {**right, "bbox": [0.25, 0.5, 0.1, 0.1]}
    assert compute_map50([[half]], [[gt]])["map50"] == 1
    assert (
        modal_operating_metrics([[edge, right], []], [[gt], []], [True, False])["0.82"]["point_hits"] == 0
    )
    at_threshold = {**right, "conf": 0.82}
    assert (
        modal_operating_metrics([[at_threshold], []], [[gt], []], [True, False])["0.82"]["point_hits"] == 1
    )
    assert compute_map50([[]], [[gt]])["ap50_per_class"]["MODAL_DISMISS"] == 0
    assert compute_map50([[]], [[]])["map50"] is None


def check_training_assets():
    start = time.perf_counter()
    pages, nav, sq_sprites, wide_sprites, panels = build_atlas()
    seconds = time.perf_counter() - start
    distinct_sq = len({hashlib.sha256(s).digest() for s in sq_sprites[:-1]})
    distinct_wide = len({hashlib.sha256(s).digest() for s in wide_sprites[:-1]})
    assert distinct_sq + distinct_wide >= 500
    assert pages.shape == (192, 256, 144, 3)
    assert np.all(sq_sprites[:-1, :, :, 3].max(axis=(1, 2)) > 0)
    assert np.all(wide_sprites[:-1, :, :, 3].max(axis=(1, 2)) > 0)
    assert not np.any(sq_sprites[-1]) and not np.any(wide_sprites[-1]) and not np.any(panels[-1])
    scene = sample_scenes(np.random.default_rng(TRAIN_SEED), 0, 89600, nav)
    assert scene.classes.shape == (89600, 3) and scene.boxes.shape == (89600, 3, 4)
    modal = scene.classes[:, 0] == 0
    checkin = scene.classes[:, 1] == 2
    assert np.all(scene.classes[modal, 1:] == -1) and np.all(scene.classes[~modal, 0] == 1)
    valid = scene.boxes[scene.classes >= 0]
    assert np.all(valid[:, 2:] > 0) and np.all(valid[:, :2] - valid[:, 2:] / 2 >= -1e-6)
    assert np.all(valid[:, :2] + valid[:, 2:] / 2 <= 1 + 1e-6)
    alpha = scene.color[modal, 5]
    assert np.all(
        ((alpha >= 0.16) & (alpha <= 0.40))
        | ((alpha >= 0.56) & (alpha <= 0.72))
        | ((alpha >= 0.85) & (alpha <= 0.92))
    )
    crosses = int(np.sum(modal & scene.dis_is_sq))
    named_capsule = (~scene.act_is_sq) & ((scene.act_id // WIDE_VARIANTS) % 5 == 2)
    alternatives = int(np.sum(checkin & (~named_capsule)))
    assert crosses >= 0.4 * modal.sum() and alternatives >= 0.4 * checkin.sum()
    return {
        "atlas_seconds_cpu": seconds,
        "page_textures": len(pages),
        "sq_control_sprites": len(sq_sprites) - 1,
        "wide_control_sprites": len(wide_sprites) - 1,
        "distinct_control_sprites": distinct_sq + distinct_wide,
        "panel_textures": len(panels) - 1,
        "scheduled_frames": len(modal),
        "modal": int(modal.sum()),
        "pure_cross": crosses,
        "checkin": int(checkin.sum()),
        "checkin_without_named_text": alternatives,
    }


def check_dev(count):
    maps, truth, flags = [], [], []
    for i in range(count):
        encoded, gt, modal = generate_dev_frame(i)
        assert preprocess(encoded).shape == (1, 3, 256, 144)
        assert modal == (gt[0]["cls"] == 0)
        output = oracle_map(gt)[0]
        output[0] = np.where(output[0] > 0.5, 0.6, 0.01)
        maps.append(output)
        truth.append(gt)
        flags.append(modal)
    calibrated = fit_modal_calibration(np.stack(maps), truth, flags)
    assert calibrated["modal_hit_at_0.85"] == 1 and calibrated["normal_peak_p99"] < 0.30
    return {"rendered_frames": count, "modal": sum(flags), "underconfident_fixture_calibrated": True}


def decoder_timings():
    timings = {}
    for count in (2, 12, 14):
        dets = np.zeros((1, 8, 32, 18), np.float32)
        dets[0, 4:] = np.array([0.5, 0.5, 0.07, 0.06], np.float32)[:, None, None]
        for i in range(count):
            dets[0, i % 4, 2 + i // 3 * 6, 3 + i % 3 * 5] = 0.96 - 0.015 * i
        timer = timeit.Timer(lambda: decode_and_nms(dets))
        timer.timeit(100)
        timings[str(count)] = float(np.median(timer.repeat(7, 2000)) * 1e6 / 2000)
    return {
        "median_block_mean_us_by_input_peaks": timings,
        "calls_per_block": 2000,
        "blocks": 7,
        "top_k": 12,
    }


def audit_ood(full, workers, fixture_dir):
    spec_counts = Counter()
    actual = Counter()
    split = {}
    if full:
        paths = {tag: fixture_dir / f"fixture_{tag}.onnx" for tag in ("fp32", "int8")}
        frozen = {tag: file_identity(path) for tag, path in paths.items()}

        def inspected_frames(count, workers):
            for index, frame in enumerate(iter_frames(count, workers=workers)):
                actual.update(inspect_frame(frame, index))
                yield frame

        with patch("synth_ood_blind.iter_frames", side_effect=inspected_frames):
            models, split = evaluate_frozen(paths, frozen, workers)
        for tag, record in models.items():
            bench.verified_quality(record, frozen[tag], split)
            assert set(record["ap50_per_class"]) == set(CLASS_NAMES)
            assert set(record["modal_at_threshold"]) == {"0.55", "0.82"}
    for i in range(OOD_COUNT):
        s = frame_spec(i)
        spec_counts["modal" if s.modal else "modal_free"] += 1
        if s.modal:
            assert 0.42 <= s.alpha <= 0.54 or 0.74 <= s.alpha <= 0.84
            spec_counts["textless_cross"] += int(
                not s.dismiss_text and s.modal in ("lower_cross", "upper_cross")
            )
        elif s.action and s.action != "completed":
            spec_counts["checkin"] += 1
            spec_counts["checkin_without_named_text"] += int("签到" not in s.action_text)
    assert (spec_counts["modal"], spec_counts["modal_free"]) == (2600, 1600)
    assert spec_counts["textless_cross"] >= 0.4 * spec_counts["modal"]
    assert spec_counts["checkin_without_named_text"] >= 0.4 * spec_counts["checkin"]
    if full:
        assert (
            actual[0] == 2600
            and actual[1] == 1600
            and actual[2] == spec_counts["checkin"]
            and actual[3] > 0
        )
    return {
        "seed": OOD_SEED,
        "scheduled_frames": OOD_COUNT,
        "scheduled_counts": dict(spec_counts),
        "full_rendered_frames": OOD_COUNT if full else 0,
        "paired_ort_fixture_evaluation_frames": split.get("frames", 0),
        "ordered_frames_sha256": split.get("ordered_frames_sha256"),
        "rendered_foreground_objects": {CLASS_NAMES[k]: v for k, v in sorted(actual.items())},
    }


def fixture_fp32(path):
    """A small untrained interface fixture for testing ORT plumbing on CPU."""
    import onnx
    from onnx import TensorProto, helper, numpy_helper

    rng = np.random.default_rng(16523)
    weights = []

    def weight(name, shape):
        weights.append(numpy_helper.from_array(rng.normal(0, 0.15, shape).astype(np.float32), name))
        return name

    nodes = [
        helper.make_node("AveragePool", ["gui_input"], ["small"], kernel_shape=[8, 8], strides=[8, 8]),
        helper.make_node("Conv", ["small", weight("trunk_w", (64, 3, 1, 1))], ["f"], name="trunk"),
        helper.make_node("Conv", ["f", weight("hm_w", (4, 64, 1, 1))], ["h"], name="heat_head"),
        helper.make_node("Conv", ["f", weight("box_w", (4, 64, 1, 1))], ["b"], name="box_head"),
        helper.make_node("Concat", ["h", "b"], ["head_maps"], axis=1),
        helper.make_node("Sigmoid", ["head_maps"], ["dets_map"]),
    ]
    inp = helper.make_tensor_value_info("gui_input", TensorProto.FLOAT, [1, 3, 256, 144])
    out = helper.make_tensor_value_info("dets_map", TensorProto.FLOAT, [1, 8, 32, 18])
    graph = helper.make_graph(nodes, "interface_fixture", [inp], [out], weights)
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)], ir_version=9)
    onnx.save_model(onnx.shape_inference.infer_shapes(model), path, save_as_external_data=False)


def check_ort_handoff(folder):
    fp32, int8 = folder / "fixture_fp32.onnx", folder / "fixture_int8.onnx"
    fixture_fp32(fp32)
    samples = np.random.default_rng(16524).random((256, 3, 256, 144), dtype=np.float32)
    info = static_int8(fp32, int8, samples)
    del samples
    encoded = generate_frame(0)[0]
    for path in (fp32, int8):
        session = cpu_session(path)
        (out,) = session.run(None, {"gui_input": preprocess(encoded)})
        assert out.shape == (1, 8, 32, 18) and np.isfinite(out).all()
        assert isinstance(infer(session, encoded), list)
    # Exercise the actual timed byte path. Latency of this fixture is not detector evidence.
    corpus, _ = bench.make_screenshots()
    for path in (fp32, int8):
        assert len(bench.time_candidate(path, corpus)["e2e_samples_ms"]) == 100
    split = {"frames": 4200, "counts": {"modal": 2600, "modal_free": 1600}, "operating_threshold": 0.82}
    fake = {"schema": "c4_gui_grounding_v1", "blind_ood": split, "models": {}}
    for tag, path in (("fp32", fp32), ("int8", int8)):
        fake["models"][tag] = {
            **file_identity(path),
            "map50": 0.88,
            "ood_map50": 0.88,
            "ood_modal_point_in_box_hit_rate": 0.93,
            "ood_modal_free_fpr": 0.01,
            "modal_at_threshold": {
                "0.82": {
                    "modal_frames": 2600,
                    "modal_free_frames": 1600,
                    "point_in_box_hit_rate": 0.93,
                    "modal_free_fpr": 0.01,
                }
            },
        }
    cp, deploy, report = (
        folder / "fixture_quality.json",
        folder / "fixture_deploy.onnx",
        folder / "fixture_bench.json",
    )
    atomic_json(cp, fake)

    # Controlled scores and timings make gate/selection boundary tests deterministic.
    def times(p, frames):
        return {"e2e_100_p99_ms": 5.0 if p == int8 else 7.0}

    with (
        patch.object(bench, "time_candidate", side_effect=times),
        patch.object(bench, "make_screenshots", return_value=(corpus, "fixture")),
    ):
        passed = bench.run(fp32, int8, cp, deploy, report)
        assert passed["selected"] == "int8" and file_identity(deploy) == file_identity(int8)
        original = deploy.read_bytes()
        rejected = copy.deepcopy(fake)
        rejected["models"]["int8"]["sha256"] = "0" * 64
        rejected["models"]["fp32"]["map50"] = rejected["models"]["fp32"]["ood_map50"] = 0.8799
        atomic_json(cp, rejected)
        failed = bench.run(fp32, int8, cp, deploy, report)
        assert (
            failed["selected"] is None and failed["deployed_to"] is None and deploy.read_bytes() == original
        )
    boundary = {
        "model_bytes": 3500000,
        "ood_map50": 0.88,
        "ood_modal_point_in_box_hit_rate": 0.93,
        "ood_modal_free_fpr": 0.01499,
        "e2e_100_p99_ms": 11.999,
    }
    assert all(bench.hard_gates(boundary).values())
    for key, value in (
        ("model_bytes", 3500001),
        ("ood_map50", 0.87999),
        ("ood_modal_point_in_box_hit_rate", 0.92999),
        ("ood_modal_free_fpr", 0.015),
        ("e2e_100_p99_ms", 12.0),
    ):
        assert not bench.hard_gates({**boundary, key: value})[key]
    return {
        "opset": 17,
        "static_qdq_calibration_frames": info["frames"],
        "timed_unique_images_per_fixture": 100,
        "hash_rejection": True,
        "fastest_passing_selection": True,
        "existing_deployment_preserved_on_failure": True,
    }


def main():
    import onnx
    import onnxruntime

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--full-ood", action="store_true", help="Also render and inspect every blind screenshot"
    )
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--output-json", type=Path)
    args = parser.parse_args()
    check_decoder_and_ap_edges()
    result = {
        "python": platform.python_version(),
        "numpy": np.__version__,
        "pillow": pillow_version,
        "onnx": onnx.__version__,
        "onnxruntime": onnxruntime.__version__,
        "torch_installed": importlib.util.find_spec("torch") is not None,
        "oracle": check_screens_and_metrics(),
        "training_art": check_training_assets(),
        "development": check_dev(DEV_COUNT if args.full_ood else 32),
    }
    with tempfile.TemporaryDirectory(prefix="c4-check-", dir=HERE) as temp:
        # Keep quantizer scratch files in the same scoped temporary workspace.
        previous = tempfile.tempdir
        try:
            tempfile.tempdir = temp
            result["untrained_ort_fixture"] = check_ort_handoff(Path(temp))
            result["blind_corpus"] = audit_ood(args.full_ood, args.workers, Path(temp))
        finally:
            tempfile.tempdir = previous
    result["sparse_decoder"] = decoder_timings()
    if args.output_json:
        atomic_json(args.output_json, result)
    print(json.dumps(result, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
