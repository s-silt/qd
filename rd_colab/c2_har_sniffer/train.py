"""Reproduce the synthetic summary classifier on CUDA and evaluate its static INT8 graph on CPU."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from libs.ml_artifacts.features import FEATURE_COUNT, LABELS
from synthetic import make_split


SIZES = {"train": (81920, 384), "validation": (8192, 48), "calibration": (4096, 32), "ood": (12288, 96)}
MODEL_NAME = "har_sniffer_v1_int8.onnx"


def dataset(seed, smoke=False, *, ood_opaque=None):
    seen, group_ids, splits, audit = set(), set(), {}, {}
    for name, (count, groups) in SIZES.items():
        if smoke:
            count, groups = 128, 8
        x, y, audit[name] = make_split(name, count, groups, seed, seen, group_ids,
                                        opaque_mask=ood_opaque if name == "ood" else None)
        if not np.isfinite(x).all() or x.shape != (count, FEATURE_COUNT):
            raise ValueError(f"Invalid feature vectors in {name}")
        splits[name] = x, y
    if len(seen) != sum(len(y) for _, y in splits.values()):
        raise ValueError("Feature duplicate audit failed")
    if len(group_ids) != sum(x["groups"] for x in audit.values()):
        raise ValueError("Group overlap audit failed")
    return splits, audit


def scores(labels, predictions):
    classes = len(LABELS)
    confusion = np.bincount(labels * classes + predictions, minlength=classes**2).reshape(classes, classes)
    support, predicted = confusion.sum(axis=1), confusion.sum(axis=0)
    f1 = 2 * confusion.diagonal() / np.maximum(1, support + predicted)
    return {
        "confusion_matrix": confusion.tolist(), "matrix_order": list(LABELS),
        "f1_by_label": dict(zip(LABELS, f1.tolist())),
        "positive_macro_f1": float(f1[2:].mean()),
        "synthetic_checkin_miss_rate": float(1 - confusion[3, 3] / max(1, support[3])),
    }


def train_model(torch, splits, epochs, seed):
    from torch import nn

    torch.manual_seed(seed)
    torch.cuda.manual_seed_all(seed)
    torch.use_deterministic_algorithms(True)
    x, y = splits["train"]
    mean = x.mean(axis=0, dtype=np.float64).astype("float32")
    scale = np.maximum(x.std(axis=0, dtype=np.float64), .02).astype("float32")
    train_x = torch.as_tensor((x - mean) / scale, device="cuda")
    train_y = torch.as_tensor(y, device="cuda")
    valid_x, valid_y = splits["validation"]
    valid_gpu = torch.as_tensor((valid_x - mean) / scale, device="cuda")
    net = nn.Sequential(nn.Linear(FEATURE_COUNT, 96), nn.ReLU(), nn.Linear(96, 48), nn.ReLU(), nn.Linear(48, 4)).cuda()
    opt = torch.optim.AdamW(net.parameters(), lr=.002, weight_decay=.001)
    criterion = nn.CrossEntropyLoss()
    best, best_state, best_epoch, curves = -1., None, None, []
    for epoch in range(1, epochs + 1):
        torch.cuda.synchronize()
        start = time.perf_counter()
        net.train()
        order = torch.randperm(len(x), device="cuda")
        total_loss = torch.zeros((), device="cuda")
        for indices in order.split(512):
            opt.zero_grad(set_to_none=True)
            loss = criterion(net(train_x[indices]), train_y[indices])
            loss.backward()
            opt.step()
            total_loss += loss.detach() * len(indices)
        net.eval()
        with torch.no_grad():
            logits = net(valid_gpu)
            val_loss = float(criterion(logits, torch.as_tensor(valid_y, device="cuda")))
            predicted = logits.argmax(1).cpu().numpy()
        torch.cuda.synchronize()
        val_score = scores(valid_y, predicted)["positive_macro_f1"]
        record = {"epoch": epoch, "train_loss": float(total_loss) / len(x), "validation_loss": val_loss,
                  "validation_positive_macro_f1": val_score, "seconds": time.perf_counter() - start}
        print(json.dumps(record), flush=True)
        curves.append(record)
        if val_score > best:
            best, best_epoch = val_score, epoch
            best_state = {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}
    net.load_state_dict(best_state)
    return net.eval(), mean, scale, curves, best_epoch


def export_int8(net, mean, scale, calibration, probe, directory):
    import onnx
    from onnx import TensorProto, helper, numpy_helper
    import onnxruntime as ort
    from onnxruntime.quantization import CalibrationDataReader, QuantFormat, QuantType, quantize_static
    import torch

    def initializer(name, array):
        return numpy_helper.from_array(np.array(array, dtype=np.float32), name)

    initial = [initializer("mean", mean), initializer("scale", scale)]
    nodes = [helper.make_node("Sub", ["features", "mean"], ["centered"]),
             helper.make_node("Div", ["centered", "scale"], ["normalized"])]
    current = "normalized"
    for i, layer in enumerate([net[0], net[2], net[4]]):
        w, b, dot, out = f"w{i}", f"b{i}", f"dot{i}", f"sum{i}"
        initial += [initializer(w, layer.weight.detach().cpu().numpy().T), initializer(b, layer.bias.detach().cpu().numpy())]
        nodes.append(helper.make_node("MatMul", [current, w], [dot], name=f"dense{i}"))
        if i == 2:
            out = "logits"
        nodes.append(helper.make_node("Add", [dot, b], [out]))
        current = out
        if i < 2:
            current = f"relu{i}"
            nodes.append(helper.make_node("Relu", [out], [current]))
    graph = helper.make_graph(nodes, "qd_summary", [helper.make_tensor_value_info("features", TensorProto.FLOAT, ["batch", FEATURE_COUNT])],
                              [helper.make_tensor_value_info("logits", TensorProto.FLOAT, ["batch", len(LABELS)])], initial)
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)])
    model.ir_version = 9
    onnx.checker.check_model(model)
    f32, output = directory / "temporary_fp32.onnx", directory / MODEL_NAME
    onnx.save(model, f32)
    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    def session(path):
        return ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])

    # Confirm that the graph implements the trained model before quantizing it.
    with torch.no_grad():
        expected = net(torch.as_tensor((probe - mean) / scale, device="cuda")).cpu().numpy()
    fp32 = session(f32)
    np.testing.assert_allclose(fp32.run(None, {"features": probe})[0], expected, atol=.002, rtol=.002)

    class Reader(CalibrationDataReader):
        def __init__(self):
            self.position = 0
        def get_next(self):
            if self.position >= len(calibration):
                return None
            block = calibration[self.position:self.position + 128]
            self.position += len(block)
            return {"features": block}

    reader = Reader()
    quantize_static(str(f32), str(output), reader, quant_format=QuantFormat.QDQ, op_types_to_quantize=["MatMul"],
                    activation_type=QuantType.QInt8, weight_type=QuantType.QInt8, per_channel=True)
    if reader.position != len(calibration):
        raise ValueError("Static calibration did not consume every calibration example")
    packed = onnx.load(output, load_external_data=False)
    onnx.checker.check_model(packed)
    by_output = {v: n for n in packed.graph.node for v in n.output}
    tensors = {t.name: t for t in packed.graph.initializer}
    mats = [n for n in packed.graph.node if n.op_type == "MatMul"]
    for dense in mats:
        activation, weight = (by_output[name] for name in dense.input)
        if (activation.op_type != "DequantizeLinear" or weight.op_type != "DequantizeLinear"
                or tensors[weight.input[0]].data_type != TensorProto.INT8):
            raise ValueError("An unquantized dense input was found")
    if len(mats) != 3 or any(onnx.external_data_helper.uses_external_data(t) for t in tensors.values()):
        raise ValueError("Expected three static INT8 layers and only embedded weights")
    if not packed.graph.input[0].type.tensor_type.shape.dim[0].dim_param:
        raise ValueError("Batched inference is not dynamic")
    cpu = session(output)
    for size in (1, 17, 500):
        block = calibration[:size]
        result = cpu.run(None, {"features": block})[0]
        if result.shape != (size, len(LABELS)) or not np.isfinite(result).all():
            raise ValueError("INT8 batch check failed")
    return output, cpu, {"dense_layers_with_int8_weights": len(mats), "format": "static QDQ, signed INT8 activations/weights",
                       "external_weights": False, "verified_batches": [1, 17, 500], "calibration_rows_consumed": reader.position}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=4297)
    parser.add_argument("--epochs", type=int, default=18)
    parser.add_argument("--output-dir", type=Path, default=Path("c2-output"))
    parser.add_argument("--check-data", action="store_true", help="Check a small deterministic dataset on CPU without producing a model")
    args = parser.parse_args()
    if args.epochs < 1:
        parser.error("--epochs must be positive")
    if args.check_data:
        _, audit = dataset(args.seed, smoke=True)
        print(json.dumps(audit, indent=2))
        return
    os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")
    import torch
    import onnx
    import onnxruntime as ort
    if not torch.cuda.is_available():
        raise RuntimeError("A CUDA GPU is required to train; --check-data runs the CPU data smoke test")
    torch.set_num_threads(1)
    torch.backends.cuda.matmul.allow_tf32 = False
    opaque_mask = np.empty(SIZES["ood"][0], dtype=np.bool_)
    splits, audit = dataset(args.seed, ood_opaque=opaque_mask)
    if len(splits["train"][1]) < 80000 or any(
        min(split["positive_opaque_fraction"], split["non_noise_opaque_fraction"]) < .40 for split in audit.values()
    ):
        raise ValueError("Dataset size or opaque-route coverage failed")
    net, mean, scale, curve, epoch = train_model(torch, splits, args.epochs, args.seed)
    args.output_dir.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=args.output_dir, prefix=".training-") as work:
        temp = Path(work)
        model, cpu, quant = export_int8(net, mean, scale, splits["calibration"][0], splits["validation"][0][:128], temp)
        x, y = splits["ood"]
        predictions = cpu.run(None, {"features": x})[0].argmax(axis=1)
        ood = scores(y, predictions)
        if len(np.unique(y[opaque_mask])) != len(LABELS):
            raise ValueError("Opaque OOD cohort is missing a class")
        opaque_ood = scores(y[opaque_mask], predictions[opaque_mask])
        mask_file = temp / "ood_opaque_mask.npy"
        np.save(mask_file, opaque_mask, allow_pickle=False)
        info = torch.cuda.get_device_properties(torch.cuda.current_device())
        binary = model.read_bytes()
        metrics = {
            "seed": args.seed, "labels": list(LABELS), "feature_count": FEATURE_COUNT,
            "dataset": audit, "feature_deduplication": "shared BLAKE2b-128 of encoded float32 features across all four splits",
            "selection": "best positive macro-F1 on validation only", "selected_epoch": epoch, "curve": curve,
            "gpu": {"name": info.name, "memory_bytes": info.total_memory, "cuda": torch.version.cuda},
            "versions": {"torch": torch.__version__, "onnx": onnx.__version__, "onnxruntime": ort.__version__},
            "quantization": quant, "ood": ood, "ood_opaque": opaque_ood, "evaluation_provider": cpu.get_providers(),
            "ood_opaque_mask": {"file": mask_file.name, "rows": int(opaque_mask.size),
                                "opaque_rows": int(opaque_mask.sum()),
                                "sha256": hashlib.sha256(mask_file.read_bytes()).hexdigest()},
            "model_bytes": len(binary), "model_sha256": hashlib.sha256(binary).hexdigest(),
            "real_checkin_miss_rate": None, "real_checkin_miss_rate_status": "No labeled real-world cohort",
            "synthetic_gates": {"opaque_ood_positive_macro_f1_at_least_0_92": opaque_ood["positive_macro_f1"] >= .92,
                                "single_file_at_most_1_5_MB": len(binary) <= 1500000},
        }
        report = temp / "training_metrics.json"
        report.write_text(json.dumps(metrics, indent=2, allow_nan=False) + "\n", encoding="utf8")
        os.replace(model, args.output_dir / MODEL_NAME)
        os.replace(mask_file, args.output_dir / mask_file.name)
        os.replace(report, args.output_dir / report.name)
        print(json.dumps({"model_sha256": metrics["model_sha256"], "model_bytes": len(binary),
                          "ood": ood, "ood_opaque": opaque_ood}), flush=True)


if __name__ == "__main__":
    main()

