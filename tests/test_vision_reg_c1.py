"""Contracts for C1 dual-head geometric vision registration: lazy loading, guardrails, and silent fallback."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest
from PIL import Image

from libs.ai.client import AIClient
from libs.fetcher import Fetcher
from libs.ml_artifacts import (
    estimate_patch_offset,
    estimate_rotation_angle,
    inference,
    is_vision_available,
)
from libs._utils import jinja_filters
from rd_colab.c1_vision_reg.synth_ood_blind import generate_ood_suite

ROOT = Path(__file__).resolve().parents[1]


def _load_util_isolated():
    web_pkg = sys.modules.setdefault("web", types.ModuleType("web"))
    web_pkg.__path__ = []
    handlers_pkg = sys.modules.setdefault("web.handlers", types.ModuleType("web.handlers"))
    handlers_pkg.__path__ = []
    if "web.handlers.base" not in sys.modules:
        import logging
        base_stub = types.ModuleType("web.handlers.base")

        class _BaseHandler:
            pass

        base_stub.BaseHandler = _BaseHandler
        base_stub.logger_web_handler = logging.getLogger("test.c1.util")
        sys.modules["web.handlers.base"] = base_stub

    import importlib.util
    spec = importlib.util.spec_from_file_location("qd_util_c1_test", ROOT / "web" / "handlers" / "util.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _solid_png_bytes(color=(240, 240, 240), size=(128, 128)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_requirements_txt_has_no_heavy_ml_pollution() -> None:
    req_text = (ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    active_lines = [
        ln.split("#", 1)[0].strip()
        for ln in req_text.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    joined = "\n".join(active_lines)
    for forbidden in ("torch", "torchvision", "opencv-python", "cv2"):
        assert forbidden not in joined


def test_worker_and_fetcher_import_zero_onnx_overhead() -> None:
    code = (
        "import os, sys, tracemalloc\n"
        "opened_onnx = []\n"
        "def _audit(ev, args):\n"
        "    if ev == 'open' and args and isinstance(args[0], (str, bytes)):\n"
        "        p = os.fsdecode(args[0]).lower()\n"
        "        if p.endswith(('.onnx', '.ort')):\n"
        "            opened_onnx.append(p)\n"
        "sys.addaudithook(_audit)\n"
        "tracemalloc.start()\n"
        "import worker, libs.fetcher\n"
        "snap = tracemalloc.take_snapshot()\n"
        "ml_bytes = sum(\n"
        "    st.size for st in snap.statistics('filename')\n"
        "    if ('ml_artifacts' in st.traceback[0].filename or 'onnxruntime' in st.traceback[0].filename)\n"
        ")\n"
        "assert ml_bytes == 0\n"
        "assert 'onnxruntime' not in sys.modules\n"
        "assert 'torch' not in sys.modules\n"
        "assert 'libs.ml_artifacts' not in sys.modules\n"
        "assert opened_onnx == []\n"
        "from libs.ml_artifacts import is_vision_available\n"
        "_ = is_vision_available()\n"
        "assert 'onnxruntime' not in sys.modules\n"
        "assert opened_onnx == []\n"
    )
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True)


@pytest.mark.parametrize(
    "bad_input",
    [
        None,
        b"",
        b"corrupt-non-image-bytes",
        b"\xff\xd8\xff\xe0\x00\x10JFIF-truncated",
        "%%%invalid-base64%%%",
        12345,
        {"not": "bytes"},
    ],
)
def test_corrupt_inputs_never_raise_and_fallback_cleanly(bad_input) -> None:
    assert estimate_patch_offset(bad_input) is None
    assert estimate_rotation_angle(bad_input) is None
    assert jinja_filters.estimate_patch_offset(bad_input) is None
    assert jinja_filters.estimate_rotation_angle(bad_input) is None

    ai = AIClient(api_key="dummy")
    assert ai.estimate_patch_offset(bad_input, fallback_fn=lambda _: {"fallback": "ai_patch"}) == {
        "fallback": "ai_patch"
    }
    assert ai.estimate_rotation_angle(bad_input, fallback_fn=lambda _: {"fallback": "ai_rot"}) == {
        "fallback": "ai_rot"
    }


def test_missing_onnxruntime_and_low_confidence_fallback_to_ddddocr(monkeypatch) -> None:
    patch_samples, rot_samples = generate_ood_suite(n_patch=1, n_rot=1, seed=90817999)
    valid_patch_jpg = patch_samples[0][0]
    valid_rot_jpg = rot_samples[0][0]

    # 1. Simulate missing onnxruntime via monkeypatch
    monkeypatch.setitem(sys.modules, "onnxruntime", None)
    assert not is_vision_available()
    assert estimate_patch_offset(valid_patch_jpg) is None
    assert estimate_rotation_angle(valid_rot_jpg) is None

    util = _load_util_isolated()
    slide_calls = []

    class _FakeSlide:
        def slide_match(self, target, bg, simple_target=False):
            slide_calls.append((len(target), len(bg), simple_target))
            return {"target_y": 0, "target": [112, 10, 156, 54]}

        def slide_comparison(self, target, bg):
            return {"target": [50, 20]}

    class _FakeDddd:
        def __init__(self, *args, **kwargs):
            self.slide = _FakeSlide()

        def slide_match(self, target, bg, simple_target=False):
            return self.slide.slide_match(target, bg, simple_target=simple_target)

        def detection(self, raw):
            return [[88, 12, 132, 56]]

    monkeypatch.setattr(util, "ddddocr", types.SimpleNamespace(DdddOcr=_FakeDddd))
    monkeypatch.setattr(util.config, "enable_ddddocr", True)
    util._ddddocr_probe_ok = True
    util._ddddocr_singleton = None
    util._ddddocr_init_failed = False

    server = util.get_ddddocr_server()
    assert server is not None
    # With onnxruntime blocked, DdddOcrServer.slide_match silently falls through to ddddocr
    res_slide = server.slide_match(b"t", valid_patch_jpg)
    assert res_slide["target"] == [112, 10, 156, 54]
    assert len(slide_calls) == 1

    res_helper = util.estimate_patch_offset(valid_patch_jpg)
    assert res_helper["fallback"] == "ddddocr"
    assert res_helper["offset_px"] == 88.0

    assert util.estimate_rotation_angle(valid_rot_jpg, fallback_fn=lambda _: {"angle_deg": 42.0}) == {
        "angle_deg": 42.0
    }


def test_low_confidence_blank_image_triggers_silent_fallback() -> None:
    blank = _solid_png_bytes()
    # Featureless uniform image must not produce high-confidence hallucination (or returns None if no ORT)
    assert estimate_patch_offset(blank, conf_threshold=0.9999) is None
    assert estimate_rotation_angle(blank, conf_threshold=0.5) is None


def test_deployed_vision_model_artifact_and_inference_or_fallback() -> None:
    bench_json = ROOT / "rd_colab" / "c1_vision_reg" / "results" / "local_benchmark.json"
    assert bench_json.is_file()
    bench = json.loads(bench_json.read_text(encoding="utf-8"))

    model_path = inference.VISION_MODEL_PATH
    assert model_path.is_file()
    raw = model_path.read_bytes()
    assert 0 < len(raw) <= inference.MAX_VISION_MODEL_BYTES == 3_500_000
    assert len(raw) == bench["deployed_bytes"]
    assert hashlib.sha256(raw).hexdigest() == bench["deployed_sha256"]

    patch_samples, rot_samples = generate_ood_suite(n_patch=24, n_rot=24, seed=90818888)

    if not inference._module_present("onnxruntime"):
        assert not is_vision_available()
        assert estimate_patch_offset(patch_samples[0][0]) is None
        assert estimate_rotation_angle(rot_samples[0][0]) is None
        return

    assert is_vision_available()
    hits_4px = 0
    for jpg_bytes, meta in patch_samples:
        out = estimate_patch_offset(jpg_bytes, width=300.0, conf_threshold=0.4)
        assert out is not None
        assert 0.0 <= out["x_norm"] <= 1.0 and out["conf"] >= 0.4
        if abs(out["x_px"] - meta["x_px_300"]) <= 4.0:
            hits_4px += 1
    assert hits_4px / len(patch_samples) >= 0.90

    ang_errs = []
    for jpg_bytes, meta in rot_samples:
        out = estimate_rotation_angle(jpg_bytes, conf_threshold=0.3)
        assert out is not None
        assert 0.0 <= out["angle_deg"] < 360.0
        diff = abs(((out["angle_deg"] - meta["theta_deg"] + 180.0) % 360.0) - 180.0)
        ang_errs.append(diff)
    assert sum(ang_errs) / len(ang_errs) <= 4.5

    # Verify Jinja2 filter rendering with base64 data URI
    b64_patch = "data:image/jpeg;base64," + base64.b64encode(patch_samples[0][0]).decode("ascii")
    b64_rot = base64.b64encode(rot_samples[0][0]).decode("ascii")
    fetcher = Fetcher()
    req = {
        "method": "POST",
        "url": "https://example.com/check",
        "headers": [],
        "cookies": [],
        "data": "{{ (p | estimate_patch_offset).x_px }}|{{ (r | estimate_rotation_angle).angle_deg }}",
    }
    rendered = fetcher.render(req, {"p": b64_patch, "r": b64_rot})
    px_str, ang_str = rendered["data"].split("|")
    assert abs(float(px_str) - patch_samples[0][1]["x_px_300"]) <= 5.0
    assert 0.0 <= float(ang_str) < 360.0
