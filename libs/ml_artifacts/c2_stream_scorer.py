"""Passive protocol hints for App Studio. Model state is loaded on first use."""

from __future__ import annotations

import hashlib
import math
import re
from functools import cache
from itertools import chain
from pathlib import Path
from typing import Any, Dict, List, Sequence

LABELS = ("NOISE_TRACKING", "AUTH_LOGIN", "TOKEN_REFRESH", "CHECKIN_ACTION")
COLUMNS = (2, 24, 10, 30, 33, 40, 41, 42, 43, 44, 45, 48, 49, 50)
_BADGES = ("", "🛡️ 登录鉴权", "🔑 凭证续期", "✨ 疑似签到")
_PRIORITY = {"CHECKIN_ACTION": 0, "TOKEN_REFRESH": 1, "AUTH_LOGIN": 2}
_CHUNK = 512
_BYTE_LIMIT = 1 << 24
_BYTE_SCALE = math.log1p(_BYTE_LIMIT)
_LOOKUP_LIMIT = 8192
_REDIRECT = (301, 302, 303, 307, 308)
_SHAPE = re.compile(r"[ANXRP/._-]+")
_COMPOUND = re.compile(r"[A-Za-z]+[._][A-Za-z]+")
_NON_BRACKETS_RE = re.compile(r"[^{}\[\]]+")
_RAW_FIELDS = frozenset(("body", "raw_body", "response_body", "headers", "response_headers", "mimeType", "cookie_diff", "kind"))
_WEIGHTS = Path(__file__).with_name("c2_compact_weights.npz")
_TENSOR_SHA256 = bytes.fromhex("86100207de1de0db929f4a0fb54c79a2f90568d7445593f42c6445e6fcd3d5e1")


def tensor_layout():
    """Layout of the single contiguous NPZ member. Signed INT8 fits exactly in float32."""
    yield "mean", (14,)
    yield "inverse_scale", (14,)
    for i, (inputs, outputs) in enumerate(((14, 24), (24, 12), (12, 4))):
        activation = "normalized" if i == 0 else f"relu{i - 1}"
        yield f"{activation}_scale", ()
        yield f"{activation}_zero_point", ()
        yield f"weight{i}_quantized", (inputs, outputs)
        yield f"weight{i}_scale", (outputs,)
        yield f"weight{i}_zero_point", (outputs,)
        yield f"dot{i}_scale", ()
        yield f"dot{i}_zero_point", ()
        yield f"bias{i}", (outputs,)


_PACKED_BYTES = 4 * sum(math.prod(shape) for _, shape in tensor_layout())


def _read_packed_weights():
    """Read the sole ZIP_STORED NPY v1 member and verify its complete frozen float32 payload."""
    import numpy as np

    archive = _WEIGHTS.read_bytes()
    # The extractor writes one uncompressed member. The NPY v1 prefix stores the
    # ASCII header length as a little-endian uint16, followed directly by tensor data.
    magic = archive.find(b"\x93NUMPY\x01\x00")
    header = magic + 10
    start = header + int.from_bytes(archive[header - 2:header], "little")
    payload = memoryview(archive)[start:start + _PACKED_BYTES]
    if magic < 0 or hashlib.sha256(payload).digest() != _TENSOR_SHA256:
        raise OSError("Invalid or incomplete C2 compact weights")
    return np.frombuffer(payload, dtype="<f4")


@cache
def _model():
    packed = _read_packed_weights()
    tensors = {}
    offset = 0
    for name, shape in tensor_layout():
        end = offset + math.prod(shape)
        tensors[name] = packed[offset:end].reshape(shape)
        offset = end

    layers = []
    for i, activation in enumerate(("normalized", "relu0", "relu1")):
        weight = (tensors[f"weight{i}_quantized"] - tensors[f"weight{i}_zero_point"]) * tensors[f"weight{i}_scale"]
        layers.append((tensors[f"{activation}_scale"], tensors[f"{activation}_zero_point"], weight,
                       tensors[f"dot{i}_scale"], tensors[f"dot{i}_zero_point"], tensors[f"bias{i}"]))
    return tensors["mean"], tensors["inverse_scale"], layers


def forward_c2_logits(features):
    """Evaluate all six signed activation Q/DQ boundaries of the frozen graph."""
    import numpy as np

    x = np.asarray(features, dtype=np.float32)
    if x.ndim != 2 or x.shape[1] != len(COLUMNS):
        raise ValueError("C2 expects an (N, 14) feature matrix")
    mean, inverse_scale, layers = _model()
    x = (x - mean) * inverse_scale

    def qdq(values, scale, zero):
        codes = np.rint(values / scale) + zero
        return (np.clip(codes, -128, 127, out=codes) - zero) * scale

    for i, (input_scale, input_zero, weight, dot_scale, dot_zero, bias) in enumerate(layers):
        dots = qdq(x, input_scale, input_zero) @ weight
        x = qdq(dots, dot_scale, dot_zero) + bias
        if i < 2:
            np.maximum(x, 0, out=x)
    return x


def _bounded(value, limit):
    if type(value) is not int and (type(value) is not float or not math.isfinite(value)):
        return 0
    return min(limit, max(0, value))


def _summary_row(row):
    get = row.get
    method, mime, status, shape = get("method"), get("mime"), get("status"), get("route_shape")
    length = x_count = 0
    if type(shape) is str and 0 < len(shape) <= 128 and _SHAPE.fullmatch(shape):
        length, x_count = len(shape), shape.count("X")
    return (
        type(method) is str and len(method) == 4 and method.isascii() and method.upper() == "POST",
        type(mime) is str and len(mime) == 4 and mime.isascii() and mime.lower() == "json",
        type(status) is int and 200 <= status < 300, length, x_count,
        _bounded(get("request_bytes"), _BYTE_LIMIT), _bounded(get("response_bytes"), _BYTE_LIMIT),
        _bounded(get("request_depth"), 32), _bounded(get("response_depth"), 32),
        _bounded(get("request_keys"), 256), _bounded(get("response_keys"), 256),
        _bounded(get("set_cookie_count"), 64), get("cookie_changed") is True, get("redirected") is True,
    )


def _route_stats(path, routes):
    """Count shape characters and opaque segments, including only the first 128 shape characters."""
    if not isinstance(path, str) or not path:
        return 1, 0
    start = 0
    end = path.find("?")
    if end < 0:
        end = len(path)
    fragment = path.find("#", 0, end)
    if fragment >= 0:
        end = fragment
    scheme = -1 if path[0] == "/" else path.find("://", 0, end)
    if scheme >= 0:
        start = path.find("/", scheme + 3, end)
        if start < 0:
            return 1, 0

    # Reuse repeated endpoints only inside this batch, after removing host and query.
    key = path[start:end] if end - start <= 256 else None
    if key is not None and (known := routes.get(key)) is not None:
        return known
    length = 0 if path.startswith("/", start) else 1
    opaque = 0
    while start < end and length < 128:
        if path[start] == "/":
            length += 1
            start += 1
            if start == end or length == 128:
                break
        stop = path.find("/", start, end)
        if stop < 0:
            stop = end
        segment = path[start:stop]
        start = stop
        if not segment:
            continue
        length += 1
        if segment.isascii():
            if len(segment) <= 20 and segment.isalpha():
                if len(segment) >= 8 and not segment.strip("abcdefABCDEF"):
                    opaque += 1
                continue
            if segment.isdigit():
                continue
            if (segment[0] == ":" or segment == "***"
                    or (segment[0], segment[-1]) in (("{", "}"), ("[", "]"), ("<", ">"))):
                continue
            if segment[0] == "%" and (segment[:3].lower(), segment[-3:].lower()) in (
                    ("%7b", "%7d"), ("%5b", "%5d"), ("%3c", "%3e")):
                continue
            if len(segment) <= 20 and ("." in segment or "_" in segment) and _COMPOUND.fullmatch(segment):
                length = min(128, length + 2)
                continue
        opaque += 1
    if key is not None:
        routes[key] = length, opaque
    return length, opaque


def _body_stats(body, depths):
    """Full wire/text length and bounded, approximate structural counts; no payload parsing."""
    if isinstance(body, str):
        if not body:
            return 0, 0, 0
        size = len(body) if body.isascii() else len(body.encode("utf-8", "surrogatepass"))
        prefix = body[:4096]
    elif isinstance(body, (bytes, bytearray)):
        size = len(body)
        prefix = body[:4096].decode("latin1")
    else:
        return 0, 0, 0
    n_open = prefix.count("{") + prefix.count("[")
    if n_open <= 1:
        peak = n_open
    else:
        structure = _NON_BRACKETS_RE.sub("", prefix)
        peak = depths.get(structure)
        if peak is None:
            depth = peak = 0
            for ch in structure:
                if ch == "{" or ch == "[":
                    depth += 1
                    if depth > peak:
                        peak = depth
                        if peak == 32:
                            break
                elif depth:
                    depth -= 1
            if len(structure) <= 128:
                depths[structure] = peak
    first = prefix.lstrip()[:1]
    if first in ("{", "["):
        keys = prefix.count('":')
    else:
        keys = 0 if first == "<" else prefix.count("=")
    return min(size, _BYTE_LIMIT), peak, min(keys, 256)


def _header_stats(headers, need_mime):
    """Accept HAR name/value records and mapping-style headers (including repeated Set-Cookie)."""
    cookies = 0
    mime = ""
    if isinstance(headers, (list, tuple)):
        for header in headers:
            if not isinstance(header, dict):
                continue
            name = header.get("name")
            if name == "Set-Cookie" or (isinstance(name, str) and len(name) == 10 and name.lower() == "set-cookie"):
                value = header.get("value")
                cookies += len(value) if isinstance(value, (list, tuple)) else 1
            elif need_mime and isinstance(name, str) and name.lower() == "content-type":
                mime = header.get("value")
    elif isinstance(headers, dict):
        for name, value in headers.items():
            if isinstance(name, str):
                if name.lower() == "set-cookie":
                    cookies += len(value) if isinstance(value, (list, tuple)) else 1
                elif need_mime and name.lower() == "content-type":
                    mime = value
    return min(cookies, 64), mime


def _raw_row(row, routes, depths):
    get = row.get
    method = get("method")
    status = get("status")
    if type(status) is not int:
        status = int(status) if isinstance(status, str) and len(status) == 3 and status.isascii() and status.isdigit() else 0
    length, opaque = _route_stats(get("path") or get("url"), routes)
    request = get("raw_body")
    if request is None:
        request = get("body")
    req_size, req_depth, req_keys = _body_stats(request, depths)
    res_size, res_depth, res_keys = _body_stats(get("response_body"), depths)
    mime = get("mime") or get("mimeType")
    response_headers = get("response_headers")
    cookie_count, header_mime = _header_stats(response_headers or get("headers"), not mime)
    if "set_cookie_count" in row:
        cookie_count = _bounded(get("set_cookie_count"), 64)
    if not mime and not header_mime and response_headers:
        _, header_mime = _header_stats(get("headers"), True)
    mime = mime or header_mime or get("kind")
    if mime in ("application/json", "json", "GraphQL"):
        json_mime = True
    elif isinstance(mime, str):
        mime = mime.partition(";")[0].strip().lower()
        json_mime = mime in ("json", "application/json", "text/json") or mime.endswith("+json")
    else:
        json_mime = False
    changed = get("cookie_changed")
    if type(changed) is not bool:
        changed = bool(get("cookie_diff") or cookie_count)
    return (isinstance(method, str) and len(method) == 4 and method.isascii() and method.upper() == "POST", json_mime,
            200 <= status < 300, length, opaque, req_size, res_size, req_depth, res_depth,
            req_keys, res_keys, cookie_count, changed, status in _REDIRECT)


@cache
def _byte_log_table():
    import numpy as np

    return np.log1p(np.arange(_LOOKUP_LIMIT + 1, dtype=np.float64))


def _feature_row(row, routes, depths):
    if "route_shape" not in row and ("url" in row or "path" in row or not _RAW_FIELDS.isdisjoint(row)):
        return _raw_row(row, routes, depths)
    return _summary_row(row)


def extract_c2_features(entries):
    """Project summaries or captured transactions into the ordered float32 compact columns."""
    import numpy as np

    n = len(entries)
    if not n:
        return np.empty((0, len(COLUMNS)), dtype=np.float32)
    routes, depths = {}, {}
    values = np.fromiter(
        chain.from_iterable(_feature_row(row, routes, depths) for row in entries),
        dtype=np.float64,
        count=n * len(COLUMNS),
    ).reshape(n, len(COLUMNS))
    values[:, 4] /= np.maximum(values[:, 3], 1)
    values[:, 3] /= 128
    counts = values[:, 5:7]
    indices = counts.astype(np.intp)
    logs = _byte_log_table()[np.minimum(indices, _LOOKUP_LIMIT)]
    # Preserve fractional summary counts as well as wire lengths outside the lookup table.
    np.log1p(counts, where=(indices > _LOOKUP_LIMIT) | (counts != indices), out=logs)
    counts[:] = logs / _BYTE_SCALE
    values[:, 7:12] /= (32, 32, 256, 256, 64)
    return values.astype(np.float32)


def _score_entries(entries, *, include_original):
    import numpy as np

    hints = []
    for start in range(0, len(entries), _CHUNK):
        batch = entries[start:start + _CHUNK]
        logits = forward_c2_logits(extract_c2_features(batch))
        probs = np.exp(logits - logits.max(axis=1, keepdims=True))
        probs /= probs.sum(axis=1, keepdims=True)
        winners = probs.argmax(axis=1)
        confs = np.round(probs[np.arange(len(batch)), winners].astype(np.float64), 4).tolist()
        w_list = winners.tolist()
        p0, p1, p2, p3 = probs.T.tolist()
        l0, l1, l2, l3 = LABELS
        for row, winner, conf, noise, auth, refresh, checkin in zip(
            batch, w_list, confs, p0, p1, p2, p3
        ):
            scores = {l0: noise, l1: auth, l2: refresh, l3: checkin}
            hint = {
                "ai_hint_tag": LABELS[winner],
                "ai_hint_confidence": conf,
                "ai_hint_badge": _BADGES[winner],
                "ai_hint_scores": scores,
            }
            if include_original:
                hint.update(row)
            hints.append(hint)
    return hints


def score_traffic_batch(entries: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return advisory metadata in capture order, in bounded inference batches."""
    return _score_entries(entries, include_original=False)


def _hint_order(row):
    tag = row["ai_hint_tag"]
    rank = _PRIORITY.get(tag, 3) if isinstance(tag, str) else 3
    confidence = row["ai_hint_confidence"]
    if rank < 3 and not row.get("noise") and type(confidence) in (float, int) and 0.45 <= confidence <= 1:
        return rank, -confidence
    return 3, 0


def annotate_traffic_entries(entries: Sequence[Dict[str, Any]], *, sort_by_hint: bool = False) -> List[Dict[str, Any]]:
    """Shallow-copy every capture, preserving existing keys, including any previously attached hints."""
    result = _score_entries(entries, include_original=True)
    if sort_by_hint:
        result.sort(key=_hint_order)  # Stable ties and the entire non-actionable tail retain capture order.
    return result
