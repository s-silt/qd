"""Bounded correctness trial, using synthetic summaries and tiny test graphs."""

import base64
import importlib.util
import math
from pathlib import Path
import random
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from libs.ml_artifacts import inference
from libs.ml_artifacts.compact_layout import COLUMNS
from libs.ml_artifacts.features import LABELS, encode_summary

assert "numpy" not in sys.modules and "onnxruntime" not in sys.modules
assert "libs.ml_artifacts.compact" not in sys.modules
import numpy as np
from libs.ml_artifacts.compact import encode_compact


def summaries():
    rng = random.Random(93)
    return [
        {"method": rng.choice(("POST", "post", "GET", "OPTIONS", "PoSt", "OTHER")),
         "mime": rng.choice(("json", "JSon", "html", "binary", "other", "image")),
         "status": rng.choice((99, 100, 199, 200, 204, 299, 300, 404, 599, 600)),
         "route_shape": "".join(rng.choices("ANXRP/.-_", k=i % 129)),
         "request_bytes": rng.randrange(1 << 26), "response_bytes": rng.randrange(1 << 26),
         "request_depth": i % 43, "response_depth": i % 48, "request_keys": i % 277,
         "response_keys": i % 291, "set_cookie_count": i % 74, "header_count": i % 150,
         "header_name_entropy": rng.random() * 8, "cookie_changed": bool(i % 3), "redirected": bool(i % 7)}
        for i in range(512)
    ]


def compare(rows):
    a = encode_compact(rows)
    reference = np.asarray([encode_summary(r) for r in rows], dtype=np.float32)[:, COLUMNS]
    assert a.flags.c_contiguous and a.dtype == np.float32
    np.testing.assert_array_equal(a.view("u4"), reference.view("u4"))


def trial():
    checks = 0
    rows = summaries()
    for n in (1, 2, 8, 15, 16, 17, 64, 128, 500, 512):
        compare(rows[:n])
        checks += 1
    class SpecialInt(int):
        pass
    class Unreadable:
        def __float__(self):
            raise AssertionError("Unexpected coercion")
    odd = [
        {"header_count": 0}, {"header_name_entropy": 8}, {"cookie_changed": False},
        {"response_bytes": float("nan"), "redirected": False},
        {"status": True, "route_shape": "/private", "request_bytes": 2**2048},
        {"method": "ß", "mime": "ẞ", "status": 210, "response_depth": Unreadable()},
        {"request_keys": SpecialInt(4), "response_keys": 2**1024, "redirected": False},
    ]
    compare([*rows[:20], *odd])
    checks += 1
    base = rows[19]
    for key, value in (("method", "O"*9999), ("route_shape", "A" * 129), ("route_shape", "Aé"),
                       ("route_shape", "A\x00N"), ("method", Unreadable()), ("cookie_changed", 1),
                       ("status", 2**1024), ("request_bytes", 2**2048),
                       ("request_bytes", math.nextafter(.5, 1.)), ("response_keys", float("inf")),
                       ("header_count", Unreadable())):
        compare([*rows[:20], dict(base, **{key: value})])
        checks += 1
    for bad in (None, {}, {"raw": "ignored"}, {"request_bytes": float("nan")}):
        try:
            encode_compact([*rows[:20], bad])
        except ValueError:
            pass
        else:
            raise AssertionError("An unrecognized summary was accepted")
        checks += 1

    # A Gather graph projects its first four input columns to four real logits.
    graph = base64.b64decode(
        "CAg6lwEKMwoHc3VtbWFyeQoLY29vcmRpbmF0ZXMSBnNjb3JlcyIGR2F0aGVyKgsKBGF4aXMYAaABAhII"
        "Y29udHJhY3QqFwgEEAc6BAABAgNCC2Nvb3JkaW5hdGVzWh4KB3N1bW1hcnkSEwoRCAESDQoHEgViYXRj"
        "aAoCCDNiHQoGc2NvcmVzEhMKEQgBEg0KBxIFYmF0Y2gKAggEQgQKABAN"
    )
    width_51 = bytes([10, 2, 8, 51])
    assert graph.count(width_51) == 1
    with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as tmp:
        model_path = Path(tmp) / "matrix.onnx"
        for width in (51, 14):
            model_path.write_bytes(graph.replace(width_51, bytes([10, 2, 8, width])))
            key = inference._model_key(model_path)
            model = inference._model_for(key)
            assert len(model) == (4 if width == 51 else 5)
            for batch in ([base], rows[:500], [*rows[:20], *odd]):
                vectors = np.asarray([encode_summary(r) for r in batch], dtype=np.float32)
                if width == 14:
                    vectors = vectors[:, COLUMNS]
                expected = np.bincount(vectors[:, :4].argmax(axis=1), minlength=4)
                assert inference.class_counts(batch, model_path=model_path) == dict(zip(LABELS, expected.tolist()))
                checks += 1
            assert inference.class_counts([{}, *rows[:15]], model_path=model_path) is None
            checks += 1
        graph15 = Path(tmp) / "unsupported.onnx"
        graph15.write_bytes(graph.replace(width_51, bytes([10, 2, 8, 15])))
        assert inference.class_counts([base], model_path=graph15) is None
        checks += 1
        untouched = iter([base])
        with patch.object(inference, "_dependencies_available", return_value=False):
            assert inference.class_counts(untouched, model_path=model_path) is None
            assert next(untouched) is base
        checks += 1
    assert checks <= 50
    print(f"{checks} bounded correctness batches passed, including real 14- and 51-input ORT graphs")


if __name__ == "__main__":
    trial()
