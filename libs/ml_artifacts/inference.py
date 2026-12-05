"""Lazy CPU inference for protocol summaries and image frames."""

import base64
import importlib.util
import io
import math
import operator
import stat
import sys
import threading
import time
from collections.abc import Sized
from itertools import islice
from pathlib import Path

from .features import FEATURE_COUNT, LABELS, encode_summary

MODEL_PATH = Path(__file__).with_name("har_sniffer_v1_int8.onnx")
MAX_ROWS = 512
MAX_MODEL_BYTES = 1_500_000
_load_lock = threading.Lock()
_cache = (None, None)

VISION_MODEL_PATH = Path(__file__).with_name("vision_reg_v1.onnx")
MAX_VISION_MODEL_BYTES = 3_500_000
MAX_VISION_IMAGE_BYTES = 8 * 1024 * 1024
MAX_VISION_PIXELS = 16_777_216
DEFAULT_PATCH_CONF_THRESHOLD = 0.55
DEFAULT_ROT_CONF_THRESHOLD = 0.35
_VISION_STAT_TTL_SEC = 2.0
_vision_lock = threading.Lock()
_vision_cache = (None, None)
_vision_stat_at = 0.0

GUI_MODEL_PATH = Path(__file__).with_name("app_gui_grounding_v1.onnx")
MAX_GUI_MODEL_BYTES = 3_500_000
GUI_CLASS_NAMES = ("MODAL_DISMISS", "NAV_PROFILE_TAB", "CHECKIN_TRIGGER", "SIGNED_BADGE")
DEFAULT_GUI_CONF_THRESHOLD = 0.35
DEFAULT_MODAL_DISMISS_THRESHOLD = 0.82
DEFAULT_ANCHOR_SNAP_THRESHOLD = 0.65
DEFAULT_SIGNED_BADGE_THRESHOLD = 0.75
_gui_lock = threading.Lock()
_gui_cache = (None, None)


def _stat_model_key(path, max_bytes):
    path = Path(path).absolute()
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= max_bytes:
        return None
    return path, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino


def _model_key(model_path):
    return _stat_model_key(model_path if model_path is not None else MODEL_PATH, MAX_MODEL_BYTES)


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


def _module_present(name: str) -> bool:
    if name in sys.modules:
        return sys.modules[name] is not None
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _vision_dependencies_available() -> bool:
    return (
        _module_present("onnxruntime")
        and _module_present("numpy")
        and _module_present("PIL")
    )


def _vision_model_key(model_path):
    return _stat_model_key(model_path if model_path is not None else VISION_MODEL_PATH, MAX_VISION_MODEL_BYTES)


def _available_vision_key(model_path):
    global _vision_stat_at
    try:
        if not _vision_dependencies_available():
            return None
        cached_key, cached_model = _vision_cache
        if model_path is None and cached_key is not None and cached_model is not None:
            now = time.monotonic()
            if 0.0 <= now - _vision_stat_at < _VISION_STAT_TTL_SEC:
                return cached_key
        key = _vision_model_key(model_path)
        if key is None:
            return None
        if model_path is None:
            _vision_stat_at = time.monotonic()
        if key == cached_key:
            return key if cached_model is not None else None
        return key
    except Exception:
        return None


def is_vision_available(*, model_path=None) -> bool:
    """Check vision registration ONNX metadata & optional modules without importing ORT."""
    return _available_vision_key(model_path) is not None


def _validate_vision_io(session) -> bool:
    """Validate vision ONNX I/O contract. Returns True if using If-gated `vision_out` schema."""
    in_map = {t.name: t for t in session.get_inputs()}
    out_map = {t.name: t for t in session.get_outputs()}
    if "patch_input" not in in_map or "rot_input" not in in_map:
        raise ValueError("Missing dual-head vision input tensors")

    p_in = in_map["patch_input"]
    r_in = in_map["rot_input"]
    if (
        p_in.type != "tensor(float)"
        or len(p_in.shape) != 4
        or p_in.shape[1:] != [3, 96, 192]
        or r_in.type != "tensor(float)"
        or len(r_in.shape) != 4
        or r_in.shape[1:] != [3, 128, 128]
    ):
        raise ValueError("Incompatible vision input tensor shapes")

    if "is_patch" in in_map and "vision_out" in out_map:
        flag_in = in_map["is_patch"]
        v_out = out_map["vision_out"]
        if (
            flag_in.type != "tensor(bool)"
            or len(flag_in.shape) != 0
            or v_out.type != "tensor(float)"
            or len(v_out.shape) != 2
            or v_out.shape[1] != 3
        ):
            raise ValueError("Incompatible If-gated vision tensor shapes")
        return True

    if "patch_out" not in out_map or "rot_out" not in out_map:
        raise ValueError("Missing dual-head vision output tensors")
    p_out = out_map["patch_out"]
    r_out = out_map["rot_out"]
    if (
        p_out.type != "tensor(float)"
        or len(p_out.shape) != 2
        or p_out.shape[1] != 3
        or r_out.type != "tensor(float)"
        or len(r_out.shape) != 2
        or r_out.shape[1] != 2
    ):
        raise ValueError("Incompatible vision output tensor shapes")
    return False


def _open_vision_model(key):
    import numpy as np
    import onnxruntime as ort
    from PIL import Image

    path, size, *_ = key
    with path.open("rb") as f:
        weights = f.read(size + 1)
    if len(weights) != size or _vision_model_key(path) != key:
        raise ValueError("Vision model file changed during loading")
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    session = ort.InferenceSession(weights, sess_options=options, providers=["CPUExecutionProvider"])
    is_if_gated = _validate_vision_io(session)
    zero_patch = np.zeros((1, 3, 96, 192), dtype=np.float32)
    zero_rot = np.zeros((1, 3, 128, 128), dtype=np.float32)
    flag_true = np.array(True, dtype=bool)
    flag_false = np.array(False, dtype=bool)
    return session, np, Image, zero_patch, zero_rot, is_if_gated, flag_true, flag_false


def _vision_model_for(key):
    global _vision_cache, _vision_stat_at
    if _vision_cache[0] == key:
        return _vision_cache[1]
    with _vision_lock:
        if _vision_cache[0] != key:
            try:
                model = _open_vision_model(key)
            except Exception:
                model = None
            _vision_cache = (key, model)
            _vision_stat_at = time.monotonic()
        return _vision_cache[1]


def _coerce_image_bytes(img_bytes) -> bytes | None:
    if isinstance(img_bytes, bytes):
        raw = img_bytes
    elif isinstance(img_bytes, (bytearray, memoryview)):
        raw = bytes(img_bytes)
    elif isinstance(img_bytes, str):
        s = img_bytes.strip()
        if not s:
            return None
        if s.startswith("data:") and "," in s:
            s = s.split(",", 1)[1]
        try:
            raw = base64.b64decode(s, validate=False)
        except Exception:
            return None
    else:
        return None
    if not raw or len(raw) > MAX_VISION_IMAGE_BYTES:
        return None
    return raw


def _decode_rgb_nchw(raw: bytes, target_w: int, target_h: int, np, Image):
    with Image.open(io.BytesIO(raw)) as im:
        orig_w, orig_h = im.size
        if orig_w <= 0 or orig_h <= 0 or orig_w * orig_h > MAX_VISION_PIXELS:
            return None
        im.draft("RGB", (target_w, target_h))
        if im.mode != "RGB":
            im = im.convert("RGB")
        if im.size != (target_w, target_h):
            im = im.resize((target_w, target_h), Image.Resampling.BILINEAR)
        arr = np.array(im, dtype=np.float32)
    arr *= np.float32(1.0 / 255.0)
    tensor = np.ascontiguousarray(arr.transpose(2, 0, 1))[None]
    return tensor, orig_w, orig_h


def estimate_patch_offset(
    img_bytes,
    *,
    width: float = 300.0,
    conf_threshold: float = DEFAULT_PATCH_CONF_THRESHOLD,
    model_path=None,
) -> dict | None:
    """Estimate horizontal notch patch offset [x_norm, w_norm, conf] via lazy ONNX fast-path.

    Returns None silently when onnxruntime/model is unavailable, bytes are corrupt,
    or predicted confidence falls below conf_threshold.
    """
    raw = _coerce_image_bytes(img_bytes)
    if raw is None:
        return None
    key = _available_vision_key(model_path)
    if key is None:
        return None
    try:
        std_w = float(width)
        thresh = float(conf_threshold)
        if not (math.isfinite(std_w) and std_w > 0.0 and math.isfinite(thresh)):
            return None
        bundle = _vision_model_for(key)
        if bundle is None:
            return None
        session, np, Image, _zero_patch, zero_rot, is_if_gated, flag_true, _flag_false = bundle
        decoded = _decode_rgb_nchw(raw, 192, 96, np, Image)
        if decoded is None:
            return None
        tensor, orig_w, orig_h = decoded
        if is_if_gated:
            (out,) = session.run(
                ["vision_out"],
                {"is_patch": flag_true, "patch_input": tensor, "rot_input": zero_rot},
            )
        else:
            (out,) = session.run(["patch_out"], {"patch_input": tensor, "rot_input": zero_rot})
        if (
            not isinstance(out, np.ndarray)
            or out.dtype != np.float32
            or out.shape != (1, 3)
            or not np.isfinite(out).all()
        ):
            return None
        x_norm = float(out[0, 0])
        w_norm = float(out[0, 1])
        conf = float(out[0, 2])
        if not (0.0 <= x_norm <= 1.0 and 0.0 < w_norm <= 1.0 and conf >= thresh):
            return None
        x_px = round(x_norm * std_w, 2)
        w_px = round(w_norm * std_w, 2)
        offset_px = round(max(0.0, (x_norm - 0.5 * w_norm) * std_w), 2)
        x1_orig = int(round(max(0.0, (x_norm - 0.5 * w_norm) * orig_w)))
        x2_orig = int(round(min(float(orig_w), (x_norm + 0.5 * w_norm) * orig_w)))
        return {
            "x_norm": round(x_norm, 6),
            "w_norm": round(w_norm, 6),
            "conf": round(conf, 6),
            "x_px": x_px,
            "w_px": w_px,
            "offset_px": offset_px,
            "target": [x1_orig, 0, max(x1_orig + 1, x2_orig), int(orig_h)],
        }
    except Exception:
        return None


def estimate_rotation_angle(
    img_bytes,
    *,
    conf_threshold: float = DEFAULT_ROT_CONF_THRESHOLD,
    model_path=None,
) -> dict | None:
    """Estimate concentric inner-disk relative rotation angle [0, 360) via lazy ONNX fast-path.

    Returns None silently when onnxruntime/model is unavailable, bytes are corrupt,
    or predicted vector magnitude (confidence) falls below conf_threshold.
    """
    raw = _coerce_image_bytes(img_bytes)
    if raw is None:
        return None
    key = _available_vision_key(model_path)
    if key is None:
        return None
    try:
        thresh = float(conf_threshold)
        if not math.isfinite(thresh):
            return None
        bundle = _vision_model_for(key)
        if bundle is None:
            return None
        session, np, Image, zero_patch, _zero_rot, is_if_gated, _flag_true, flag_false = bundle
        decoded = _decode_rgb_nchw(raw, 128, 128, np, Image)
        if decoded is None:
            return None
        tensor, _orig_w, _orig_h = decoded
        if is_if_gated:
            (raw_out,) = session.run(
                ["vision_out"],
                {"is_patch": flag_false, "patch_input": zero_patch, "rot_input": tensor},
            )
            if (
                not isinstance(raw_out, np.ndarray)
                or raw_out.dtype != np.float32
                or raw_out.shape != (1, 3)
                or not np.isfinite(raw_out).all()
            ):
                return None
            out = raw_out[:, :2]
        else:
            (out,) = session.run(["rot_out"], {"patch_input": zero_patch, "rot_input": tensor})
            if (
                not isinstance(out, np.ndarray)
                or out.dtype != np.float32
                or out.shape != (1, 2)
                or not np.isfinite(out).all()
            ):
                return None
        sin_v = float(out[0, 0])
        cos_v = float(out[0, 1])
        mag = math.hypot(sin_v, cos_v)
        if mag < max(1e-6, thresh):
            return None
        sin_u = sin_v / mag
        cos_u = cos_v / mag
        angle_deg = (math.degrees(math.atan2(sin_u, cos_u)) + 360.0) % 360.0
        return {
            "angle_deg": round(angle_deg, 4),
            "sin": round(sin_u, 6),
            "cos": round(cos_u, 6),
            "conf": round(min(1.0, mag), 6),
        }
    except Exception:
        return None


def _available_gui_key(model_path):
    try:
        key = _stat_model_key(GUI_MODEL_PATH if model_path is None else model_path, MAX_GUI_MODEL_BYTES)
        if key is None or not _vision_dependencies_available():
            return None
        cached_key, session = _gui_cache
        return None if cached_key == key and session is None else key
    except (OSError, TypeError, ValueError):
        return None


def is_gui_grounding_available(*, model_path=None) -> bool:
    """Probe file metadata and optional dependencies without opening a model."""
    return _available_gui_key(model_path) is not None


def _open_gui_session(key):
    import onnxruntime as ort

    path, size, *_ = key
    with path.open("rb") as stream:
        weights = stream.read(size + 1)
    if len(weights) != size or _stat_model_key(path, MAX_GUI_MODEL_BYTES) != key:
        raise ValueError("GUI model changed during loading")
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
    session = ort.InferenceSession(weights, sess_options=opts, providers=["CPUExecutionProvider"])
    for nodes, name, tail in (
        (session.get_inputs(), "gui_input", (3, 256, 144)),
        (session.get_outputs(), "dets_map", (8, 32, 18)),
    ):
        if len(nodes) != 1:
            raise ValueError(f"Expected exactly one GUI tensor for {name}")
        tensor = nodes[0]
        dims = tensor.shape
        if (tensor.name != name or tensor.type != "tensor(float)" or not isinstance(dims, (tuple, list))
                or len(dims) != 4 or tuple(dims[1:]) != tail
                or not (dims[0] is None or isinstance(dims[0], str) or (type(dims[0]) is int and dims[0] == 1))):
            raise ValueError(f"Incompatible GUI tensor {name}")
    return session


def _gui_session_for(key):
    global _gui_cache
    cached_key, session = _gui_cache
    if cached_key == key:
        return session
    with _gui_lock:
        if _gui_cache[0] != key:
            try:
                session = _open_gui_session(key)
            except Exception:
                session = None
            _gui_cache = key, session
        return _gui_cache[1]


def _gui_iou(a, b):
    if a[2] <= b[0] or a[3] <= b[1] or b[2] <= a[0] or b[3] <= a[1]:
        return 0.0
    overlap = (min(a[2], b[2]) - max(a[0], b[0])) * (min(a[3], b[3]) - max(a[1], b[1]))
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - overlap
    return overlap / union if union > 0 else 0.0


def _decode_gui_detections(dets, conf_threshold, iou_threshold, top_k, np):
    heat = dets[0, :4]
    scores = heat.ravel()
    candidates = np.flatnonzero(scores >= conf_threshold)
    if top_k <= 0 or not candidates.size:
        return []
    # Equal neighbours are both peaks. Stable ranking preserves class, row, column order.
    rows, cols = heat.shape[1:]
    padded = np.pad(heat, ((0, 0), (1, 1), (1, 1)), constant_values=-np.inf)
    maxima = np.maximum.reduce([padded[:, y:y + rows, x:x + cols] for y in range(3) for x in range(3)])
    peaks = candidates[scores[candidates] == maxima.ravel()[candidates]]
    order = peaks[np.argsort(-scores[peaks], kind="stable")]

    by_class = [[] for _ in GUI_CLASS_NAMES]
    kept = []
    for index in order:
        cls, pos = divmod(int(index), rows * cols)
        y, x = divmod(pos, cols)
        dx, dy, width, height = map(float, dets[0, 4:, y, x])
        cx, cy = (x + dx) / cols, (y + dy) / rows
        xyxy = [max(0.0, cx - width * .5), max(0.0, cy - height * .5),
                min(1.0, cx + width * .5), min(1.0, cy + height * .5)]
        if any(_gui_iou(xyxy, other) > iou_threshold for other in by_class[cls]):
            continue
        by_class[cls].append(xyxy)
        kept.append({
            "cls": cls, "label": GUI_CLASS_NAMES[cls], "conf": round(float(scores[index]), 6),
            "bbox": [round(v, 6) for v in (cx, cy, width, height)], "xyxy": [round(v, 6) for v in xyxy],
        })
        if len(kept) == top_k:
            break
    return kept


def detect_gui_controls(
    frame_bytes, *, conf_threshold: float = DEFAULT_GUI_CONF_THRESHOLD, iou_threshold: float = 0.45,
    top_k: int = 12, model_path=None,
) -> list[dict] | None:
    """Detect normalized controls. A clean frame with no qualifying peaks returns an empty list."""
    key = _available_gui_key(model_path)
    if key is None:
        return None
    try:
        top_k = operator.index(top_k)
        raw = _coerce_image_bytes(frame_bytes)
        if raw is None or not (math.isfinite(conf_threshold) and math.isfinite(iou_threshold)):
            return None
        import numpy as np
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as src:
            width, height = src.size
            if not 0 < width * height <= MAX_VISION_PIXELS:
                return None
            src.draft("RGB", (144, 256))
            if src.mode != "RGB":
                src = src.convert("RGB")
            resized = src.resize((144, 256), Image.Resampling.BILINEAR) if src.size != (144, 256) else src
            hwc = np.asarray(resized)
        inp = np.empty((1, 3, 256, 144), dtype=np.float32)
        np.divide(hwc.transpose(2, 0, 1), np.float32(255.0), out=inp[0], casting="unsafe")
        session = _gui_session_for(key)
        if session is None:
            return None
        (dets,) = session.run(["dets_map"], {"gui_input": inp})
        if (not isinstance(dets, np.ndarray) or dets.dtype != np.float32 or dets.shape != (1, 8, 32, 18)
                or not np.isfinite(dets).all()):
            return None
        return _decode_gui_detections(dets, conf_threshold, iou_threshold, top_k, np)
    except Exception:
        return None
