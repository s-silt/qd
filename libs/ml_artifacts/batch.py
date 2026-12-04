"""Encode batches of redacted dictionaries into the model's float32 matrix."""

import math
from itertools import chain, product, repeat
from operator import is_, itemgetter

import numpy as np

from .features import (
    FEATURE_COUNT, _BYTE_LOG_SCALE, _FLAGS, _GROUP_OFFSET, _MAX_SHAPE_LENGTH,
    _METHOD_INDEX, _MIME_INDEX, _NUMBER_OFFSET, _NUMERIC, _SHAPE, _SHAPE_OFFSET, _STATUS_INDEX,
)

_FIELDS = ("method", "status", "mime", "route_shape", *(key for key, _ in _NUMERIC), *_FLAGS)
_SELECT_FIELDS = itemgetter(*_FIELDS)
_MAXIMUMS = np.array([maximum for _, maximum in _NUMERIC], dtype=np.float64)[:, None]
# A fixed mathematical table, built only on the first actual batch import.
_BYTE_LOG = np.fromiter(map(math.log1p, range(8192)), np.float64, 8192)
_STATUS_COLUMNS = np.full(600, -1, dtype=np.intp)
for _code, _column in _STATUS_INDEX.items():
    _STATUS_COLUMNS[_code] = _column


def _spellings(index):
    """All accepted ASCII case variants of a small, fixed category vocabulary."""
    return {"".join(letters): column for value, column in index.items()
            for letters in product(*[(c.upper(), c.lower()) for c in value])}


_METHODS = _spellings(_METHOD_INDEX)
_MIMES = _spellings(_MIME_INDEX)
_BAD_CHAR = len(_SHAPE)
_SYMBOLS = bytes(_SHAPE.index(chr(c)) if chr(c) in _SHAPE else _BAD_CHAR for c in range(256))


def _all_exact(values, kind):
    return all(map(is_, map(type, values), repeat(kind)))


def _category(values, vocabulary, max_len):
    # Bound length before hashing caller-provided strings.
    if _all_exact(values, str) and max(map(len, values)) <= max_len:
        try:
            return np.fromiter(map(vocabulary.__getitem__, values), np.intp, len(values))
        except KeyError:
            pass
    return np.fromiter(
        (vocabulary.get(v, -1) if type(v) is str and len(v) <= max_len else -1 for v in values),
        np.intp, len(values),
    )


def _statuses(values):
    if _all_exact(values, int):
        try:
            codes = np.array(values, dtype=np.int64)
            codes[(codes < 100) | (codes > 599)] = 0
            return codes
        except OverflowError:
            pass
    return np.fromiter((v if type(v) is int and 100 <= v <= 599 else 0 for v in values), np.intp, len(values))


def _encode_shapes(output, ids, shapes):
    if not _all_exact(shapes, str) or max(map(len, shapes)) > _MAX_SHAPE_LENGTH:
        shapes = [s if type(s) is str and len(s) <= _MAX_SHAPE_LENGTH else "" for s in shapes]
    joined = "".join(shapes)
    if not joined.isascii():
        shapes = [s if s.isascii() else "" for s in shapes]
        joined = "".join(shapes)
    lengths = np.fromiter(map(len, shapes), np.intp, len(shapes))
    # One histogram counts row/symbol pairs. The last bin records invalid ASCII.
    bins = _BAD_CHAR + 1
    offsets = np.repeat(ids * bins, lengths)
    offsets += np.frombuffer(joined.encode("ascii").translate(_SYMBOLS), dtype=np.uint8)
    counts = np.bincount(offsets, minlength=len(ids) * bins).reshape(-1, bins)
    valid = (lengths > 0) & (counts[:, _BAD_CHAR] == 0)
    start = _SHAPE_OFFSET
    output[:, start] = np.where(valid, lengths / _MAX_SHAPE_LENGTH, 0)
    output[:, start + 1:start + bins] = np.where(
        valid[:, None], counts[:, :_BAD_CHAR] / np.maximum(lengths, 1)[:, None], 0,
    )
    return valid


def _bounded_number(value, maximum):
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return min(maximum, max(0, value))
    return np.nan


def _numeric_matrix(columns):
    def numeric_column(values):
        kind = type(values[0])
        if (kind is int or kind is float) and _all_exact(values, kind):
            return True
        return all(type(v) is int or type(v) is float for v in values)

    if all(map(numeric_column, columns)):
        try:
            size = len(columns) * len(columns[0])
            return np.fromiter(chain.from_iterable(columns), np.float64, size).reshape(len(columns), -1)
        except OverflowError:
            pass
    return np.array([
        [_bounded_number(value, maximum) for value in values]
        for values, (_, maximum) in zip(columns, _NUMERIC)
    ], dtype=np.float64)


def encode_batch(rows):
    """Match float32(encode_summary(row)) for each row of a bounded, nonempty batch."""
    if (type(rows) is not tuple and type(rows) is not list) or not rows or not _all_exact(rows, dict):
        raise ValueError("Expected protocol summary objects")
    try:
        columns = tuple(zip(*map(_SELECT_FIELDS, rows)))
    except KeyError:
        columns = tuple(tuple(row.get(key) for row in rows) for key in _FIELDS)
    n = len(rows)
    ids = np.arange(n)
    output = np.zeros((n, FEATURE_COUNT), dtype=np.float32)

    methods = _category(columns[0], _METHODS, 7)
    status = _statuses(columns[1])
    mime = _category(columns[2], _MIMES, 6)
    output[ids, np.where(methods >= 0, methods, _METHOD_INDEX["OTHER"])] = 1
    output[ids, np.where(mime >= 0, mime, _MIME_INDEX["other"])] = 1
    output[ids, _GROUP_OFFSET + status // 100] = 1
    specific = _STATUS_COLUMNS[status]
    mask = specific >= 0
    output[ids[mask], specific[mask]] = 1
    recognized = (methods >= 0) | (status != 0) | (mime >= 0)
    recognized |= _encode_shapes(output, ids, columns[3])

    nums = _numeric_matrix(columns[4:4 + len(_NUMERIC)])
    finite = np.isfinite(nums)
    recognized |= finite.any(axis=0)
    nums[~finite] = 0
    np.maximum(nums, 0.0, out=nums)
    np.minimum(nums, _MAXIMUMS, out=nums)
    nums[2:] /= _MAXIMUMS[2:]
    # Fractional and large counters take the same libm path as the scalar encoder.
    byte_counts = nums[:2]
    indices = byte_counts.astype(np.intp)
    unusual = (indices >= len(_BYTE_LOG)) | (indices != byte_counts)
    logs = _BYTE_LOG[np.minimum(indices, len(_BYTE_LOG) - 1)]
    if unusual.any():
        values = byte_counts[unusual].tolist()
        logs[unusual] = np.fromiter(map(math.log1p, values), np.float64, len(values))
    byte_counts[:] = logs / _BYTE_LOG_SCALE
    flag_start = _NUMBER_OFFSET + len(_NUMERIC)
    output[:, _NUMBER_OFFSET:flag_start] = nums.T
    for index, flags in enumerate(columns[-len(_FLAGS):], flag_start):
        if _all_exact(flags, bool):
            output[:, index] = flags
            recognized.fill(True)
        else:
            output[:, index] = [flag is True for flag in flags]
            recognized |= [type(flag) is bool for flag in flags]
    if not recognized.all():
        raise ValueError("Summary has no recognized protocol fields")
    return output
