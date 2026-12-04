"""Fixed-width features from an already redacted protocol summary."""

import math
import re

LABELS = ("NOISE_TRACKING", "AUTH_LOGIN", "TOKEN_REFRESH", "CHECKIN_ACTION")
_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "OTHER")
_MIME = ("json", "html", "image", "text", "binary", "other")
_STATUS = (200, 201, 202, 204, 304, 400, 401, 403, 404, 429)
_SHAPE = "ANXRP/.-_"
_MAX_SHAPE_LENGTH = 128
_NUMERIC = (
    ("request_bytes", 1 << 24),
    ("response_bytes", 1 << 24),
    ("request_depth", 32),
    ("response_depth", 32),
    ("request_keys", 256),
    ("response_keys", 256),
    ("header_count", 128),
    ("header_name_entropy", 8),
    ("set_cookie_count", 64),
)
_FLAGS = ("cookie_changed", "redirected")
FEATURE_COUNT = len(_METHODS) + 6 + len(_STATUS) + len(_MIME) + 1 + len(_SHAPE) + len(_NUMERIC) + len(_FLAGS)


_METHOD_INDEX = {value: i for i, value in enumerate(_METHODS)}
_GROUP_OFFSET = len(_METHODS)
_STATUS_INDEX = {value: _GROUP_OFFSET + 6 + i for i, value in enumerate(_STATUS)}
_MIME_OFFSET = _GROUP_OFFSET + 6 + len(_STATUS)
_MIME_INDEX = {value: _MIME_OFFSET + i for i, value in enumerate(_MIME)}
_SHAPE_OFFSET = _MIME_OFFSET + len(_MIME)
_NUMBER_OFFSET = _SHAPE_OFFSET + 1 + len(_SHAPE)
_SHAPE_PATTERN = re.compile(r"[ANXRP/._-]+")
_BYTE_LOG_SCALE = math.log1p(1 << 24)


def encode_summary(row) -> list[float]:
    """Encode categorical fields and bounded counts. Unknown fields are never read."""
    if type(row) is not dict:
        raise ValueError("Expected a protocol summary object")
    values = [0.0] * FEATURE_COUNT
    method = row.get("method")
    method_col = (_METHOD_INDEX.get(method.upper()) if type(method) is str
                  and len(method) <= 7 and method.isascii() else None)
    mime = row.get("mime")
    mime_col = (_MIME_INDEX.get(mime.lower()) if type(mime) is str
                and len(mime) <= 6 and mime.isascii() else None)
    status = row.get("status")
    if type(status) is not int or not 100 <= status <= 599:
        status = 0
    values[method_col if method_col is not None else _METHOD_INDEX["OTHER"]] = 1.0
    values[mime_col if mime_col is not None else _MIME_INDEX["other"]] = 1.0
    values[_GROUP_OFFSET + status // 100] = 1.0
    if status in _STATUS_INDEX:
        values[_STATUS_INDEX[status]] = 1.0
    recognized = method_col is not None or mime_col is not None or bool(status)

    shape = row.get("route_shape")
    if type(shape) is str and 0 < len(shape) <= _MAX_SHAPE_LENGTH and _SHAPE_PATTERN.fullmatch(shape):
        recognized = True
        length = len(shape)
        values[_SHAPE_OFFSET] = length / _MAX_SHAPE_LENGTH
        for i, char in enumerate(_SHAPE, _SHAPE_OFFSET + 1):
            values[i] = shape.count(char) / length

    for index, (key, maximum) in enumerate(_NUMERIC):
        amount = row.get(key)
        if type(amount) is not int and (type(amount) is not float or not math.isfinite(amount)):
            continue
        recognized = True
        if amount <= 0:
            continue
        if amount > maximum:
            amount = maximum
        values[_NUMBER_OFFSET + index] = math.log1p(amount) / _BYTE_LOG_SCALE if index < 2 else amount / maximum
    for i, key in enumerate(_FLAGS, _NUMBER_OFFSET + len(_NUMERIC)):
        flag = row.get(key)
        if type(flag) is bool:
            recognized = True
            values[i] = float(flag)
    if not recognized:
        raise ValueError("Summary has no recognized protocol fields")
    return values
