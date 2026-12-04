"""Optional CPU inference for offline batches of already redacted summaries."""

import importlib.util
import stat
import threading
from collections.abc import Sized
from itertools import islice
from pathlib import Path

from .features import FEATURE_COUNT, LABELS, encode_summary

MODEL_PATH = Path(__file__).with_name("har_sniffer_v1_int8.onnx")
MAX_ROWS = 512
MAX_MODEL_BYTES = 1_500_000
_load_lock = threading.Lock()
_cache = (None, None)


def _model_key(model_path):
    path = Path(model_path if model_path is not None else MODEL_PATH).absolute()
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_MODEL_BYTES:
        return None
    return path, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino


def _dependencies_available():
    return all(importlib.util.find_spec(name) is not None for name in ("numpy", "onnxruntime"))


def _available_key(model_path):
    try:
        key = _model_key(model_path)
        if key is None:
            return None
        cached_key, model = _cache
        if key == cached_key:
            return key if model is not None else None
        return key if _dependencies_available() else None
    except Exception:
        return None


def is_available(*, model_path=None) -> bool:
    """Check file metadata and installed modules without importing ORT or reading weights."""
    return _available_key(model_path) is not None


def _matrix_name(tensors, width):
    if len(tensors) != 1:
        raise ValueError("Expected one tensor")
    tensor = tensors[0]
    dims = tensor.shape
    if (not isinstance(tensor.name, str) or not tensor.name or tensor.type != "tensor(float)" or
            not isinstance(dims, (tuple, list)) or len(dims) != 2 or
            not (dims[0] is None or isinstance(dims[0], str)) or dims[1] != width):
        raise ValueError("Invalid protocol classifier tensor contract")
    return tensor.name


def _open_model(key):
    import numpy as np
    import onnxruntime as ort

    path, size, *_ = key
    with path.open("rb") as f:
        weights = f.read(size + 1)
    if len(weights) != size or _model_key(path) != key:
        raise ValueError("Model file changed during loading")
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    session = ort.InferenceSession(weights, sess_options=options, providers=["CPUExecutionProvider"])
    input_name = _matrix_name(session.get_inputs(), FEATURE_COUNT)
    output_name = _matrix_name(session.get_outputs(), len(LABELS))
    return session, input_name, output_name, np


def _model_for(key):
    global _cache
    with _load_lock:
        if _cache[0] != key:
            try:
                model = _open_model(key)
            except Exception:
                model = None
            _cache = key, model
        return _cache[1]


def _count_scores(model, vectors):
    session, input_name, output_name, np = model
    (logits,) = session.run([output_name], {input_name: np.asarray(vectors, dtype=np.float32)})
    if (not isinstance(logits, np.ndarray) or logits.dtype != np.float32 or
            logits.shape != (len(vectors), len(LABELS)) or not np.isfinite(logits).all()):
        return None
    counts = np.bincount(logits.argmax(axis=1), minlength=len(LABELS))
    return dict(zip(LABELS, counts.tolist()))


def class_counts(rows, *, model_path=None) -> dict[str, int] | None:
    """Return counts for a complete batch, or None when rule-based processing is needed.

    A missing model consumes no rows. An iterable with unknown length is inspected
    up to MAX_ROWS + 1 times to detect overflow without classifying a partial batch.
    """
    key = _available_key(model_path)
    if key is None or isinstance(rows, (str, bytes, bytearray, dict)):
        return None
    try:
        iterator = iter(rows)
        model = None
        if isinstance(rows, Sized):
            if len(rows) > MAX_ROWS:
                return None
        else:
            # Validate the model before consuming an input the caller cannot rewind.
            model = _model_for(key)
            if model is None:
                return None
        batch = list(islice(iterator, MAX_ROWS + 1))
        if len(batch) > MAX_ROWS:
            return None
        if not batch:
            return dict.fromkeys(LABELS, 0)
        if len(batch) < 16:
            vectors = [encode_summary(row) for row in batch]
        else:
            from .batch import encode_batch
            vectors = encode_batch(batch)
        if model is None:
            model = _model_for(key)
        if model is None:
            return None
        return _count_scores(model, vectors)
    except Exception:
        return None
