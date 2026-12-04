"""Privacy, bounded input and lazy loading contracts of the offline classifier."""

import base64
import hashlib
import json
import struct
import importlib.util
import math
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import given, strategies as st

from libs.ml_artifacts import FEATURE_COUNT, LABELS, class_counts, encode_summary, is_available
from libs.ml_artifacts import inference


def summary():
    return {"method": "POST", "status": 200, "mime": "json", "route_shape": "/A/N", "response_bytes": 178}


_value = st.one_of(st.none(), st.booleans(), st.integers(), st.floats(), st.text(max_size=200))
_fields = (
    "status", "route_shape", "request_bytes", "response_bytes", "request_depth", "response_depth",
    "request_keys", "response_keys", "header_count", "header_name_entropy", "set_cookie_count",
    "cookie_changed", "redirected", "mime",
)


@given(st.dictionaries(st.sampled_from(_fields), _value))
def test_encoded_features_are_finite_and_fixed_width(fields):
    values = encode_summary({"method": "GET", **fields})
    assert len(values) == FEATURE_COUNT == 51
    assert all(type(v) is float and math.isfinite(v) and 0.0 <= v <= 1.0 for v in values)


@given(st.recursive(_value, lambda inner: st.lists(inner, max_size=3), max_leaves=8))
def test_raw_fields_and_ungeneralized_routes_are_ignored(value):
    row = summary()
    baseline = encode_summary(row)
    assert encode_summary(dict(row, url=value, body=value, token=value, package=value, credentials=value)) == baseline
    assert encode_summary(dict(row, route_shape="/some-name/42")) == encode_summary(dict(row, route_shape=""))
    assert encode_summary(dict(row, route_shape="A" * 65536)) == encode_summary(dict(row, route_shape=""))
    assert encode_summary(dict(row, route_shape="/N/X")) != baseline


@pytest.mark.parametrize("row", [None, [], {}, {"url": "opaque"}, {"request_bytes": float("nan")}])
def test_malformed_or_raw_only_rows_have_no_features(row):
    with pytest.raises(ValueError):
        encode_summary(row)


@pytest.fixture
def fake_file(tmp_path, monkeypatch):
    p = tmp_path / "model.onnx"
    p.write_bytes(b"synthetic")
    monkeypatch.setattr(inference, "_cache", (None, None))
    monkeypatch.setattr(inference, "_dependencies_available", lambda: True)
    return p


def test_probe_reads_no_weights_and_does_not_import_runtime(fake_file, monkeypatch):
    def unexpected(*_args, **_kwargs):
        pytest.fail("Availability attempted to read weights or open an inference session")

    monkeypatch.setattr(Path, "open", unexpected)
    monkeypatch.setattr(inference, "_open_model", unexpected)
    assert is_available(model_path=fake_file)
    assert class_counts([], model_path=fake_file) == dict.fromkeys(LABELS, 0)
    monkeypatch.setattr(inference, "_dependencies_available", lambda: False)
    assert not is_available(model_path=fake_file)

    def untouched():
        pytest.fail("Unavailable models must not consume the fallback's rows")
        yield

    assert class_counts(untouched(), model_path=fake_file) is None


def test_input_cap_rejects_whole_batch_without_exhausting_stream(fake_file, monkeypatch):
    monkeypatch.setattr(inference, "_open_model", lambda _key: object())
    monkeypatch.setattr(inference, "_count_scores", lambda *_: pytest.fail("Partial batch was classified"))
    visited = []

    def unbounded():
        while True:
            visited.append(1)
            if len(visited) > inference.MAX_ROWS + 1:
                pytest.fail("Unbounded read")
            yield summary()

    assert class_counts(unbounded(), model_path=fake_file) is None
    assert len(visited) == inference.MAX_ROWS + 1
    assert class_counts([summary()] * (inference.MAX_ROWS + 1), model_path=fake_file) is None
    assert class_counts([summary(), {"body": "opaque"}], model_path=fake_file) is None
    truncated_har = b'{"log":{"entries":[' + b'[' * (2 * 1024**2)
    assert class_counts(truncated_har, model_path=fake_file) is None
    assert class_counts({"log": {"entries": [{}] * 5000}}, model_path=fake_file) is None


def test_corrupt_weights_preserve_one_shot_rows_for_rules(fake_file, monkeypatch):
    def broken(_):
        raise ValueError("Corrupt model")

    monkeypatch.setattr(inference, "_open_model", broken)
    rows = iter([summary()])
    assert class_counts(rows, model_path=fake_file) is None
    assert list(rows) == [summary()]


def test_sessions_are_loaded_once_across_threads_and_recover_on_replacement(fake_file, monkeypatch):
    opens = []
    barrier = threading.Barrier(4)
    zeros = dict.fromkeys(LABELS, 0)

    def open_model(key):
        opens.append(key)
        time.sleep(0.02)
        if key[0].read_bytes() == b"broken":
            raise ValueError("Corrupt weights")
        return object()

    monkeypatch.setattr(inference, "_open_model", open_model)
    monkeypatch.setattr(inference, "_count_scores", lambda _, vectors: dict(zeros, TOKEN_REFRESH=len(vectors)))

    def run(_):
        barrier.wait(timeout=5)
        return class_counts([summary(), summary()], model_path=fake_file)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(run, range(4))) == [dict(zeros, TOKEN_REFRESH=2)] * 4
    assert len(opens) == 1
    fake_file.write_bytes(b"broken")
    assert class_counts([summary()], model_path=fake_file) is None
    assert not is_available(model_path=fake_file)
    assert class_counts([summary()], model_path=fake_file) is None
    assert len(opens) == 2
    fake_file.write_bytes(b"new weights")
    assert class_counts([summary()], model_path=fake_file) == dict(zeros, TOKEN_REFRESH=1)
    assert len(opens) == 3


def test_model_schema_and_cpu_session_options(fake_file, monkeypatch):
    calls = []
    x = SimpleNamespace(name="features", type="tensor(float)", shape=["N", FEATURE_COUNT])
    y = SimpleNamespace(name="logits", type="tensor(float)", shape=["N", len(LABELS)])
    session = SimpleNamespace(get_inputs=lambda: [x], get_outputs=lambda: [y])

    def new_session(weights, *, sess_options, providers):
        calls.append((weights, sess_options, providers))
        return session

    ort = SimpleNamespace(SessionOptions=SimpleNamespace, ExecutionMode=SimpleNamespace(ORT_SEQUENTIAL=9),
                          InferenceSession=new_session)
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.setitem(sys.modules, "numpy", SimpleNamespace())
    model = inference._open_model(inference._model_key(fake_file))
    assert model[:3] == (session, "features", "logits")
    [(weights, options, providers)] = calls
    assert weights == b"synthetic" and providers == ["CPUExecutionProvider"]
    assert (options.intra_op_num_threads, options.inter_op_num_threads, options.execution_mode) == (1, 1, 9)


@pytest.mark.parametrize("kind,dims", [
    ("tensor(double)", [None, 51]), ("tensor(float)", [1, 51]), ("tensor(float)", [None, 50]),
    ("tensor(float)", [None, 1, 51]), ("tensor(float)", None),
])
def test_incompatible_metadata_is_rejected(kind, dims):
    with pytest.raises(ValueError):
        inference._matrix_name([SimpleNamespace(name="x", type=kind, shape=dims)], FEATURE_COUNT)


def test_empty_missing_and_oversized_weights(tmp_path, monkeypatch):
    p = tmp_path / "weights.onnx"
    monkeypatch.setattr(inference, "_dependencies_available", lambda: True)
    monkeypatch.setattr(inference, "_open_model", lambda _: pytest.fail("Probe or oversized file loaded weights"))
    assert not is_available(model_path=p)
    p.touch()
    assert not is_available(model_path=p)
    assert inference.MAX_MODEL_BYTES == 1_500_000
    with p.open("wb") as f:
        f.truncate(1_500_000)
    assert is_available(model_path=p)
    with p.open("ab") as f:
        f.write(b"x")
    assert p.stat().st_size == 1_500_001
    assert not is_available(model_path=p)
    assert class_counts([summary()], model_path=p) is None


def test_worker_fetcher_imports_are_independent_of_offline_classifier(tmp_path):
    p = tmp_path / "weights.onnx"
    p.write_bytes(b"probe")
    code = (
        "import sys, worker, libs.fetcher; "
        "assert not {'libs.ml_artifacts', 'onnxruntime', 'torch'} & sys.modules.keys(); "
        "before = sys.modules.copy(); from libs.ml_artifacts import is_available; "
        "is_available(model_path=sys.argv[1]); "
        "assert not {'onnxruntime','numpy','torch','libs.ml_artifacts.batch'} & (sys.modules.keys() - before.keys())"
    )
    subprocess.run([sys.executable, "-c", code, str(p)], cwd=Path(__file__).resolve().parents[1], check=True)


def test_onnx_runtime_contract_with_real_fixture_or_dependency_fallback(tmp_path):
    # A 162-byte Gather graph projects the first four one-hot coordinates to logits.
    # Its deterministic output exercises real ORT deserialization and aggregation.
    weights = base64.b64decode(
        "CAg6lwEKMwoHc3VtbWFyeQoLY29vcmRpbmF0ZXMSBnNjb3JlcyIGR2F0aGVyKgsKBGF4aXMYAaABAhII"
        "Y29udHJhY3QqFwgEEAc6BAABAgNCC2Nvb3JkaW5hdGVzWh4KB3N1bW1hcnkSEwoRCAESDQoHEgViYXRj"
        "aAoCCDNiHQoGc2NvcmVzEhMKEQgBEg0KBxIFYmF0Y2gKAggEQgQKABAN"
    )
    p = tmp_path / "gather-contract.onnx"
    p.write_bytes(weights)
    rows = [dict(summary(), method=m) for m in ("POST", "PUT", "HEAD", "GET", "POST")]
    if not all(importlib.util.find_spec(m) is not None for m in ("numpy", "onnxruntime")):
        assert not is_available(model_path=p)
        assert class_counts(rows, model_path=p) is None
        return
    assert is_available(model_path=p)
    assert class_counts(rows, model_path=p) == dict(zip(LABELS, (1, 1, 2, 1)))
    p.write_bytes(b"damaged protobuf")
    assert class_counts(rows, model_path=p) is None
    assert not is_available(model_path=p)


@pytest.mark.parametrize("output", ["nan", "infinite", "wrong_columns", "wrong_rows", "wrong_type"])
def test_invalid_logits_do_not_produce_counts(fake_file, monkeypatch, output):
    if importlib.util.find_spec("numpy") is None:
        monkeypatch.setattr(inference, "_dependencies_available", lambda: False)
        assert class_counts([summary()], model_path=fake_file) is None
        return
    import numpy as np

    logits = np.zeros((1, len(LABELS)), dtype=np.float32)
    if output in ("nan", "infinite"):
        logits[0, 0] = np.nan if output == "nan" else np.inf
    elif output == "wrong_columns":
        logits = logits[:, :2]
    elif output == "wrong_rows":
        logits = logits[:0]
    else:
        logits = logits.astype(np.float64)
    session = SimpleNamespace(run=lambda *args: [logits])
    monkeypatch.setattr(inference, "_open_model", lambda _: (session, "features", "logits", np))
    assert class_counts([summary()], model_path=fake_file) is None


def test_float32_feature_layout_matches_the_gpu_training_encoder():
    rows = [
        summary(),
        {"method": "head", "status": 599, "mime": "binary", "route_shape": "X/R/P-A_N.",
         "header_name_entropy": 3.7, "request_depth": 15, "cookie_changed": False},
        {"method": "UNKNOWN", "status": 0, "response_bytes": 2**200, "request_bytes": 128.5,
         "set_cookie_count": -7, "header_count": 5, "redirected": True},
        {"mime": "JSON", "request_keys": 99, "response_keys": 511,
         "response_depth": float("inf"), "route_shape": "private/raw"},
    ]
    encoded = b"".join(struct.pack("<51f", *encode_summary(row)) for row in rows)
    assert hashlib.sha256(encoded).hexdigest() == "4c9efa3c26cf10e18651e62eff628ad53cdc4a094c55da65758aeace03e78590"


@pytest.mark.parametrize("candidate", ["supervised", "distilled", "robust"])
def test_downloaded_offline_candidate_matches_the_cloud_record(candidate):
    root = Path(__file__).resolve().parents[1]
    record = "robust-training.json" if candidate == "robust" else f"{candidate}.json"
    metrics = json.loads((root / "rd_colab" / "c2_har_sniffer" / "results" / record).read_text("utf8"))
    path = root / "libs" / "ml_artifacts" / "candidates" / candidate / "har_sniffer_v1_int8.onnx"
    raw = path.read_bytes()
    assert len(raw) == metrics["model_bytes"] <= inference.MAX_MODEL_BYTES
    assert hashlib.sha256(raw).hexdigest() == metrics["model_sha256"]
    assert path != inference.MODEL_PATH
    result = class_counts([summary(), {"mime": "image", "status": 304}], model_path=path)
    if importlib.util.find_spec("onnxruntime") is None or importlib.util.find_spec("numpy") is None:
        assert result is None
    else:
        assert set(result) == set(LABELS) and sum(result.values()) == 2
