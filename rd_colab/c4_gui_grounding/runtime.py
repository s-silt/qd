"""The same byte-to-detections path is used by cloud evaluation and the local benchmark."""

import hashlib
import io
import json
import os
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image

from nms_numpy import decode_and_nms


_DIV_255 = np.float32(255.0)


def preprocess(frame_bytes):
    with Image.open(io.BytesIO(frame_bytes)) as src:
        src.draft("RGB", (144, 256))
        if src.mode != "RGB":
            src = src.convert("RGB")
        resized = src.resize((144, 256), Image.Resampling.BILINEAR) if src.size != (144, 256) else src
        hwc = np.asarray(resized)
    out = np.empty((1, 3, 256, 144), dtype=np.float32)
    np.divide(hwc.transpose(2, 0, 1), _DIV_255, out=out[0], casting="unsafe")
    return out


def cpu_session(path):
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
    session = ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])
    for nodes, name, shape in (
        (session.get_inputs(), "gui_input", [1, 3, 256, 144]),
        (session.get_outputs(), "dets_map", [1, 8, 32, 18]),
    ):
        if len(nodes) != 1 or (nodes[0].name, nodes[0].shape, nodes[0].type) != (
            name,
            shape,
            "tensor(float)",
        ):
            raise ValueError(f"Expected one float32 {name} with shape {shape}")
    return session


def infer(session, frame_bytes):
    (dets,) = session.run(["dets_map"], {"gui_input": preprocess(frame_bytes)})
    return decode_and_nms(dets)


def file_identity(path):
    with Path(path).open("rb") as src:
        digest = hashlib.file_digest(src, "sha256").hexdigest()
        return {"model_bytes": os.fstat(src.fileno()).st_size, "sha256": digest}


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        temp_path = Path(tmp.name)
        try:
            json.dump(data, tmp, ensure_ascii=False, indent=2, allow_nan=False)
            tmp.write("\n")
            tmp.close()
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)
