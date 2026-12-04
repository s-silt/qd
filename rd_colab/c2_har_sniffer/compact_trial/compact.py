"""Direct float32 projection for the compact offline protocol classifier."""

import math
from itertools import product, repeat
from operator import is_, itemgetter

import numpy as np

from .compact_layout import COLUMNS
from .features import _BYTE_LOG_SCALE, _MAX_SHAPE_LENGTH, _NUMERIC, _SHAPE_PATTERN, encode_summary

_NUM_KEYS = ("request_bytes", "response_bytes", "request_depth", "response_depth",
             "request_keys", "response_keys", "set_cookie_count")
_MAX = np.array([dict(_NUMERIC)[key] for key in _NUM_KEYS], dtype=np.float64)[:, None]
_GET = itemgetter("method", "mime", "status", "route_shape", *_NUM_KEYS, "cookie_changed", "redirected")


def _spellings(word):
    return {"".join(v) for v in product(*[(ch.lower(), ch.upper()) for ch in word])}


_POST = _spellings("POST")
_JSON = _spellings("json")
_SELECT = itemgetter(*COLUMNS)


def _all_exact(column, kind):
    return all(map(is_, map(type, column), repeat(kind)))


def _scalar(rows):
    return np.asarray([_SELECT(encode_summary(row)) for row in rows], dtype=np.float32)


def encode_compact(rows):
    """Project the immutable 51-feature contract, with a compact path for complete summaries."""
    n = len(rows)
    if not n:
        return np.empty((0, len(COLUMNS)), dtype=np.float32)
    if n < 16 or not _all_exact(rows, dict):
        return _scalar(rows)
    try:
        method, mime, status, shape, *numeric, changed, redirected = zip(*map(_GET, rows))
    except KeyError:
        return _scalar(rows)
    if (not _all_exact(method, str) or not _all_exact(mime, str) or not _all_exact(shape, str)
            or not _all_exact(status, int) or not _all_exact(changed, bool) or not _all_exact(redirected, bool)
            or max(map(len, method)) > 7 or max(map(len, mime)) > 6):
        return _scalar(rows)
    lengths = np.fromiter(map(len, shape), dtype=np.intp, count=n)
    if lengths.max() > _MAX_SHAPE_LENGTH:
        return _scalar(rows)
    combined = "".join(shape)
    if combined and not _SHAPE_PATTERN.fullmatch(combined):
        return _scalar(rows)
    if not all(_all_exact(column, int) for column in numeric):
        return _scalar(rows)
    try:
        nums = np.array(numeric, dtype=np.float64)
        statuses = np.array(status, dtype=np.int64)
    except OverflowError:
        return _scalar(rows)

    out = np.empty((n, len(COLUMNS)), dtype=np.float32)
    out[:, 0] = np.fromiter(map(_POST.__contains__, method), np.bool_, n)
    out[:, 1] = np.fromiter(map(_JSON.__contains__, mime), np.bool_, n)
    out[:, 2] = (statuses >= 200) & (statuses < 300)
    out[:, 3] = lengths / _MAX_SHAPE_LENGTH
    x_counts = np.fromiter(map(str.count, shape, repeat("X")), np.intp, n)
    out[:, 4] = x_counts / np.maximum(lengths, 1)
    np.maximum(nums, 0.0, out=nums)
    np.minimum(nums, _MAX, out=nums)
    byte_counts = nums[:2].ravel().tolist()
    nums[:2] = np.fromiter(map(math.log1p, byte_counts), np.float64, 2 * n).reshape(2, n)
    nums[:2] /= _BYTE_LOG_SCALE
    nums[2:] /= _MAX[2:]
    out[:, 5:12] = nums.T
    out[:, 12] = changed
    out[:, 13] = redirected
    return out
