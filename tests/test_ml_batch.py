"""Float32 equivalence of the offline batch path and the frozen training encoder."""

import importlib.util
import math
from pathlib import Path

import numpy as np
import pytest
from hypothesis import given, settings, strategies as st

from libs.ml_artifacts.features import FEATURE_COUNT, LABELS, encode_summary
from libs.ml_artifacts.inference import class_counts


def matrices(rows):
    from libs.ml_artifacts.batch import encode_batch

    actual = encode_batch(rows)
    reference = np.asarray([encode_summary(row) for row in rows], dtype=np.float32)
    assert actual.shape == (len(rows), FEATURE_COUNT) and actual.dtype == np.float32
    assert actual.flags.c_contiguous
    np.testing.assert_array_equal(actual.view("uint32"), reference.view("uint32"))
    return actual


def complete_rows(n):
    return [
        {
            "method": ("GET", "pAtCh", "Other", "PUT", "OPTIONS")[i % 5],
            "mime": ("json", "HTML", "image", "binary", "text", "other")[i % 6],
            "status": (100, 200, 201, 204, 303, 400, 401, 403, 404, 429, 599)[i % 11],
            "route_shape": "/N" + "X-R/A._P" * (i % 16),
            "request_bytes": i * 7391,
            "response_bytes": i * 19909,
            "request_depth": i % 37,
            "response_depth": i % 34,
            "request_keys": i % 263,
            "response_keys": i % 311,
            "header_count": i % 136,
            "header_name_entropy": (i % 98) / 10,
            "set_cookie_count": i % 69,
            "cookie_changed": bool(i % 2),
            "redirected": bool(i % 5),
        }
        for i in range(n)
    ]


def test_all_batch_sizes_1_through_512():
    from libs.ml_artifacts.batch import encode_batch

    rows = complete_rows(512)
    expected = np.asarray([encode_summary(r) for r in rows], dtype=np.float32).view("uint32")
    for count in range(1, 513):
        assert np.array_equal(encode_batch(rows[:count]).view("uint32"), expected[:count]), count


_MALFORMED = st.one_of(
    st.none(), st.booleans(), st.integers(), st.floats(), st.text(max_size=142),
    st.binary(max_size=12), st.lists(st.integers(), max_size=2),
)


@given(st.dictionaries(st.sampled_from(tuple(complete_rows(1)[0])), _MALFORMED))
@settings(max_examples=90, deadline=None)
def test_mixed_complete_and_sparse_rows_match_scalar(row):
    rows = complete_rows(23)
    rows.append(row)
    try:
        encode_summary(row)
    except ValueError:
        from libs.ml_artifacts.batch import encode_batch

        with pytest.raises(ValueError):
            encode_batch(rows)
    else:
        matrices(rows)


def test_type_boundaries_shapes_and_midpoint_rounding():
    class IntSubclass(int):
        pass

    class Unreadable:
        def __float__(self):
            raise AssertionError("Unexpected conversion")

        __str__ = __float__

    rows = complete_rows(17)
    for amount in (-0., float("nan"), float("-inf"), float("inf"), 2**2048, -(2**2048), IntSubclass(1),
                   Unreadable(), True, math.ulp(0.), 5.75, 8191, 8191.5, 8192, 8193):
        rows.append({"cookie_changed": False, "header_count": amount, "request_bytes": amount, "status": amount})
    for shape in ("A" * 128, "A" * 129, "//--", "", "/a/N", "A\x00N", "Aé", "A" * 65536, Unreadable()):
        rows.append({"route_shape": shape, "redirected": False, "extra": Unreadable()})
    for value in (.1, .2, .51, .83, .99):
        f = np.float32(value)
        midpoint = (float(f) + float(np.nextafter(f, np.float32(1)))) / 2
        amount = math.expm1(midpoint * math.log1p(1 << 24))
        for v in (amount, math.nextafter(amount, 0), math.nextafter(amount, math.inf)):
            rows.append({"request_bytes": v, "response_bytes": v})
    matrices(rows)


def test_malformed_row_is_rejected_without_reading_its_values():
    from libs.ml_artifacts.batch import encode_batch

    class SpecialDict(dict):
        def __getitem__(self, key):
            raise AssertionError("Unexpected access")

    class UnhashableType(type):
        def __hash__(cls):
            raise AssertionError("External type must not be hashed")

    class Unreadable(metaclass=UnhashableType):
        pass

    matrices([*complete_rows(18), {"redirected": False, "header_count": Unreadable()}])
    for bad in (None, {}, {"body": "opaque"}, SpecialDict(method="GET"), Unreadable()):
        with pytest.raises(ValueError):
            encode_batch([*complete_rows(18), bad])


@pytest.mark.parametrize("candidate", ["supervised", "distilled", "robust"])
def test_actual_onnx_aggregate_matches_scalar_logits(candidate):
    model = Path(__file__).resolve().parents[1] / "libs/ml_artifacts/candidates" / candidate / "har_sniffer_v1_int8.onnx"
    rows = complete_rows(500)
    if not all(importlib.util.find_spec(m) is not None for m in ("numpy", "onnxruntime")):
        assert class_counts(rows, model_path=model) is None
        return
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = opts.inter_op_num_threads = 1
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    session = ort.InferenceSession(model.read_bytes(), sess_options=opts, providers=["CPUExecutionProvider"])
    reference = np.asarray([encode_summary(row) for row in rows], dtype=np.float32)
    (logits,) = session.run(None, {session.get_inputs()[0].name: reference})
    counts = np.bincount(logits.argmax(1), minlength=len(LABELS))
    assert class_counts(rows, model_path=model) == dict(zip(LABELS, counts.tolist()))
