"""C4 detector contract and sandbox macro replay, with synthetic frames and no device."""

import base64
from concurrent.futures import ThreadPoolExecutor
import copy
import io
from pathlib import Path
import subprocess
import sys
import textwrap
import threading
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest

from libs import apk_workbench as studio
from libs.ml_artifacts import detect_gui_controls, inference, is_gui_grounding_available


ROOT = Path(__file__).resolve().parents[1]
# Opset-17 1x1 Conv, stride 8. Heat channels are R-G, G-B, B-R and R+G+B-2.
# The geometry biases are dx=dy=.5, w=.375, h=.125. No ONNX builder is needed.
MODEL = base64.b64decode(
    "CAg6pAIKMwoJZ3VpX2lucHV0CgF3CgFiEghkZXRzX21hcCIEQ29udioQCgdzdHJpZGVzQAhACKABBxIGYzQt"
    "cmdiKm8ICAgDCAEIARABImAAAIA/AACAvwAAAAAAAAAAAACAPwAAgL8AAIC/AAAAAAAAgD8AAIA/AACAPwAAgD8A"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABCAXcqKQgIEAEiIAAAAAAAAAAAAAAA"
    "AAAAAMAAAAA/AAAAPwAAwD4AAAA+QgFiWiUKCWd1aV9pbnB1dBIYChYIARISCgIIAQoCCAMKAwiAAgoDCJABYiIK"
    "CGRldHNfbWFwEhYKFAgBEhAKAggBCgIICAoCCCAKAggSQgQKABAR"
)


@pytest.fixture
def model(tmp_path):
    path = tmp_path / "c4-fixture.onnx"
    path.write_bytes(MODEL)
    return path


def image_bytes(image, fmt="PNG"):
    stream = io.BytesIO()
    image.save(stream, format=fmt)
    return stream.getvalue()


def grid_frame(*cells):
    image = Image.new("RGB", (144, 256))
    for x, y, color in cells:
        image.putpixel((8 * x, 8 * y), color)
    return image_bytes(image)


def detection(label, conf, center=(0.52, 0.74)):
    x, y = center
    return {
        "cls": inference.GUI_CLASS_NAMES.index(label), "label": label, "conf": conf,
        "bbox": [x, y, .2, .1], "xyxy": [x - .1, y - .05, x + .1, y + .05],
    }


def recorded(**fields):
    return {"type": "tap", "nx": .15, "ny": .20, "label": "tap_checkin", "ts": 123.0, **fields}


def macro(*steps):
    return studio.build_apk_ui_macro(list(steps) or [recorded()])


def test_fresh_worker_import_and_availability_probe_do_not_open_weights(model):
    code = """
        import os, sys
        opened = []
        def audit(event, args):
            if event == 'open' and isinstance(args[0], (str, bytes, os.PathLike)):
                if os.fsdecode(args[0]).lower().endswith(('.onnx', '.ort')):
                    opened.append(os.fsdecode(args[0]))
        sys.addaudithook(audit)
        import worker, libs.fetcher, libs.apk_workbench as studio
        studio.build_apk_ui_macro([{'type': 'tap', 'nx': .2, 'ny': .3, 'anchor_type': 'CHECKIN_TRIGGER'}])
        assert not {'libs.ml_artifacts', 'onnxruntime', 'torch'} & sys.modules.keys()
        before = set(sys.modules)
        from libs.ml_artifacts import is_gui_grounding_available
        is_gui_grounding_available(model_path=sys.argv[1])
        assert not {'onnxruntime', 'torch', 'numpy', 'PIL'} & (sys.modules.keys() - before)
        assert opened == [], opened
    """
    subprocess.run([sys.executable, "-c", textwrap.dedent(code), str(model)], cwd=ROOT, check=True, timeout=60)


def test_real_ort_graph_and_frame_encodings(model):
    frame = grid_frame((0, 0, (0, 0, 230)))
    if not inference._vision_dependencies_available():
        assert not is_gui_grounding_available(model_path=model)
        assert detect_gui_controls(frame, model_path=model) is None
        return
    assert is_gui_grounding_available(model_path=model)
    expected = [{
        "cls": 2, "label": "CHECKIN_TRIGGER", "conf": .901961,
        "bbox": [.027778, .015625, .375, .125], "xyxy": [0.0, 0.0, .215278, .078125],
    }]
    encoded = base64.b64encode(frame).decode()
    for data in (frame, bytearray(frame), memoryview(frame), encoded, "data:image/png;base64," + encoded):
        assert detect_gui_controls(data, model_path=model) == expected
    assert detect_gui_controls(grid_frame(), model_path=model) == []
    assert detect_gui_controls(frame, conf_threshold=.91, model_path=model) == []


def test_peak_ties_classwise_nms_and_top_k(model):
    frame = grid_frame(
        (4, 6, (0, 0, 230)), (5, 6, (0, 0, 220)), (6, 6, (0, 0, 229)),
        (4, 7, (0, 204, 0)), (10, 20, (255, 0, 0)), (11, 20, (255, 0, 0)),
    )
    if not inference._vision_dependencies_available():
        assert detect_gui_controls(frame, model_path=model) is None
        return
    def positions(**options):
        hits = detect_gui_controls(frame, model_path=model, **options)
        return [(d["cls"], round(d["bbox"][0] * 18 - .5), round(d["bbox"][1] * 32 - .5)) for d in hits]
    assert positions() == [(0, 10, 20), (2, 4, 6), (1, 4, 7)]
    assert positions(iou_threshold=1) == [(0, 10, 20), (0, 11, 20), (2, 4, 6), (2, 6, 6), (1, 4, 7)]
    assert positions(top_k=2) == [(0, 10, 20), (2, 4, 6)]
    assert positions(top_k=0) == []
    dense = grid_frame(*[(x, y, (255, 0, 0)) for y in (0, 1) for x in range(18)])
    hits = detect_gui_controls(dense, iou_threshold=1, model_path=model)
    assert [d["bbox"][0] for d in hits] == [round((x + .5) / 18, 6) for x in range(12)]


def test_missing_dependencies_bad_images_and_bounded_models(model, monkeypatch):
    good = grid_frame((1, 1, (0, 0, 255)))
    raw_action = recorded()
    for dep in ("onnxruntime", "numpy", "PIL"):
        with monkeypatch.context() as m:
            m.setitem(sys.modules, dep, None)
            assert not is_gui_grounding_available(model_path=model)
            assert detect_gui_controls(good, model_path=model) is None
            decision = studio.guard_and_resolve_step(good, raw_action, model_path=model)
            assert decision["status"] == "FALLBACK_RAW" and decision["action"] == raw_action
            assert decision["pre_actions"] == [] and decision["receipt_status"] is None
    for bad in (None, b"", b"corrupt", "%%%"):
        assert detect_gui_controls(bad, model_path=model) is None
        assert studio.check_signed_badge_receipt(bad, model_path=model) is None
        assert studio.guard_and_resolve_step(bad, raw_action, model_path=model)["action"] == raw_action
    with monkeypatch.context() as m:
        m.setattr(inference, "MAX_VISION_PIXELS", 144 * 256 - 1)
        assert detect_gui_controls(good, model_path=model) is None
    with monkeypatch.context() as m:
        m.setattr(inference, "MAX_VISION_IMAGE_BYTES", len(good) - 1)
        assert detect_gui_controls(good, model_path=model) is None
    model.write_bytes(b"corrupt protobuf")
    assert detect_gui_controls(good, model_path=model) is None
    model.unlink()
    assert not is_gui_grounding_available(model_path=model)
    for size in (0, inference.MAX_GUI_MODEL_BYTES + 1):
        with model.open("wb") as stream:
            stream.truncate(size)
        assert not is_gui_grounding_available(model_path=model)
        assert detect_gui_controls(good, model_path=model) is None


def node(name, shape, dtype="tensor(float)"):
    return SimpleNamespace(name=name, shape=shape, type=dtype)


def fake_runtime(monkeypatch, *, inputs=None, outputs=None, run=None):
    calls = []
    class Options:
        def add_session_config_entry(self, name, value):
            self.entry = (name, value)
    def open_session(weights, *, sess_options, providers):
        calls.append((weights, sess_options, providers))
        return SimpleNamespace(
            get_inputs=lambda: [node("gui_input", ["N", 3, 256, 144])] if inputs is None else inputs,
            get_outputs=lambda: [node("dets_map", [None, 8, 32, 18])] if outputs is None else outputs,
            run=run or (lambda *_: [np.zeros((1, 8, 32, 18), dtype=np.float32)]),
        )
    ort = SimpleNamespace(SessionOptions=Options, ExecutionMode=SimpleNamespace(ORT_SEQUENTIAL=7),
                          InferenceSession=open_session)
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    return calls


def test_cpu_session_preprocessing_cache_and_atomic_replacement(model, monkeypatch):
    # A non-native JPEG size exercises draft, RGB conversion, bilinear resize and float division.
    rng = np.random.default_rng(73)
    frame = image_bytes(Image.fromarray(rng.integers(0, 256, (1041, 604, 3), dtype=np.uint8)), "JPEG")
    with Image.open(io.BytesIO(frame)) as src:
        src.draft("RGB", (144, 256))
        resized = src.convert("RGB").resize((144, 256), Image.Resampling.BILINEAR)
    expected = np.ascontiguousarray(np.asarray(resized).transpose(2, 0, 1), dtype=np.float32) / np.float32(255)
    def run(names, feeds):
        assert names == ["dets_map"] and list(feeds) == ["gui_input"]
        tensor = feeds["gui_input"]
        assert tensor.dtype == np.float32 and tensor.flags.c_contiguous
        np.testing.assert_array_equal(tensor, expected[None])
        return [np.zeros((1, 8, 32, 18), dtype=np.float32)]
    calls = fake_runtime(monkeypatch, run=run)
    barrier = threading.Barrier(4)
    def infer(_):
        barrier.wait(timeout=10)
        return detect_gui_controls(frame, model_path=model)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(infer, range(4))) == [[], [], [], []]
    [(weights, opts, providers)] = calls
    assert weights == MODEL and providers == ["CPUExecutionProvider"]
    assert (opts.intra_op_num_threads, opts.inter_op_num_threads, opts.execution_mode) == (1, 1, 7)
    assert opts.entry == ("session.intra_op.allow_spinning", "0")
    replacement = model.with_suffix(".new")
    replacement.write_bytes(MODEL)
    replacement.replace(model)
    assert detect_gui_controls(frame, model_path=model) == [] and len(calls) == 2


@pytest.mark.parametrize(("side", "nodes"), [
    ("inputs", []), ("inputs", [node("wrong", [1, 3, 256, 144])]),
    ("inputs", [node("gui_input", [2, 3, 256, 144])]), ("inputs", [node("gui_input", [1, 3, 144, 256])]),
    ("inputs", [node("gui_input", [1.0, 3, 256, 144])]),
    ("outputs", [node("dets_map", [1, 8, 32, 18], "tensor(double)")]),
    ("outputs", [node("dets_map", [1, 8, 32, 18])] * 2),
    ("outputs", [node("dets_map", [1, 7, 32, 18])]), ("outputs", [node("bad", [1, 8, 32, 18])]),
])
def test_wrong_tensor_metadata_falls_back(model, monkeypatch, side, nodes):
    fake_runtime(monkeypatch, **{side: nodes}, run=lambda *_: pytest.fail("ran an incompatible graph"))
    assert detect_gui_controls(grid_frame(), model_path=model) is None


@pytest.mark.parametrize("output", [np.zeros((8, 32, 18), "f"), np.zeros((1, 8, 32, 18), "d"),
                                    np.full((1, 8, 32, 18), np.nan, "f")])
def test_wrong_runtime_tensor_falls_back(model, monkeypatch, output):
    fake_runtime(monkeypatch, run=lambda *_: [output])
    assert detect_gui_controls(grid_frame(), model_path=model) is None


@pytest.mark.parametrize(("field", "label"), [
    (field, label) for field in ("anchor_type", "semantic_anchor") for label in inference.GUI_CLASS_NAMES
])
def test_anchor_normalization_through_recording(field, label):
    assert macro(recorded(**{field: label}))["steps"][0] == recorded(anchor_type=label)
    assert "anchor_type" not in studio.validate_ui_action(recorded(anchor_type="unknown"))


@pytest.mark.parametrize(("label", "target"), [
    ("tap_checkin", "CHECKIN_TRIGGER"), ("checkin", "CHECKIN_TRIGGER"), ("claim", "CHECKIN_TRIGGER"),
    ("profile", "NAV_PROFILE_TAB"), ("tap_account", "NAV_PROFILE_TAB"), ("mine", "NAV_PROFILE_TAB"),
])
def test_snap_only_the_matching_semantic_anchor(label, target):
    other = "NAV_PROFILE_TAB" if target == "CHECKIN_TRIGGER" else "CHECKIN_TRIGGER"
    wrong = detection(other, .99, (.1, .2))
    right = detection(target, .65)
    action = recorded(label=label)
    untouched = copy.deepcopy(action)
    decision = studio.guard_and_resolve_step(b"f", action, detector_fn=lambda _: [wrong, right])
    assert decision["status"] == "ANCHOR_SNAPPED" and not decision["pre_actions"]
    assert decision["action"] == {**action, "nx": .52, "ny": .74, "healed_from": [.15, .20], "anchor_conf": .65}
    assert action == untouched and decision["action"] is not action
    unrelated = studio.guard_and_resolve_step(b"f", action, detector_fn=lambda _: [wrong])
    assert unrelated["action"] == action
    aligned = studio.guard_and_resolve_step(b"f", recorded(label=label, nx=.52, ny=.74), detector_fn=lambda _: [right])
    assert aligned["status"] == "PROCEED" and "healed_from" not in aligned["action"]


def test_static_modal_plan_and_explicit_dismiss_target():
    popup = detection("MODAL_DISMISS", .82, (.92, .08))
    target = detection("CHECKIN_TRIGGER", .71)
    decision = studio.guard_and_resolve_step(b"f", recorded(), detector_fn=lambda _: [target, popup])
    assert decision["status"] == "MODAL_DISMISSED" and decision["anchor_snapped"]
    assert decision["action"]["healed_from"] == [.15, .20]
    assert decision["pre_actions"] == [decision["dismiss_tap"]] == [{
        "type": "tap", "nx": .92, "ny": .08, "reason": "modal_dismiss", "conf": .82, "bbox": popup["bbox"],
    }]
    targeted = recorded(semantic_anchor="MODAL_DISMISS")
    res = studio.guard_and_resolve_step(b"f", targeted, detector_fn=lambda _: [popup, target])
    assert res["status"] == "ANCHOR_SNAPPED" and res["action"]["nx"] == .92 and res["pre_actions"] == []
    back = {"type": "keyevent", "key": "BACK", "anchor_type": "MODAL_DISMISS"}
    res = studio.guard_and_resolve_step(b"f", back, detector_fn=lambda _: [popup])
    assert res["pre_actions"] == [] and res["action"] == back


@pytest.mark.parametrize("popups", [1, 2, 7])
def test_sync_dismiss_recapture_and_anti_loop(popups):
    seen, sent, waits = [], [], []
    popup = detection("MODAL_DISMISS", .92, (.92, .08))
    frames = iter([b"modal"] * popups + [b"target"])
    def detect(frame):
        seen.append(frame)
        return [popup] if frame == b"modal" else [detection("CHECKIN_TRIGGER", .9)]
    res = studio.guard_and_resolve_step(
        None, recorded(), detector_fn=detect, frame_provider=lambda: next(frames),
        tap_dispatcher=sent.append, stabilize_fn=lambda: waits.append("settled"),
    )
    count = min(popups, 3)
    assert seen == ([b"modal"] * popups + [b"target"])[:count + 1]
    assert len(sent) == len(waits) == count
    assert all(step["reason"] == "modal_dismiss" for step in sent)
    assert res["status"] == "MODAL_DISMISSED" and res["pre_actions"] == []
    assert res["action"]["nx"] == (.52 if popups < 3 else .15)
    assert res.get("anchor_snapped", False) == (popups < 3)


def test_remaining_dismiss_budget_and_coordinate_clamping():
    sent = []
    popup = detection("MODAL_DISMISS", .9)
    res = studio.guard_and_resolve_step(b"modal", recorded(), dismiss_count=1, max_modal_dismissals=2,
                                        frame_provider=lambda: b"modal", tap_dispatcher=sent.append,
                                        detector_fn=lambda _: [popup])
    assert len(sent) == 1 and res["pre_actions"] == [] and res["action"] == recorded()
    snap = studio.guard_and_resolve_step(b"frame", recorded(nx="0.15"), model_path="unused",
                                         detector_fn=lambda _: [detection("CHECKIN_TRIGGER", .8, (-.01, 1.02))])
    assert (snap["action"]["nx"], snap["action"]["ny"]) == (0, 1)
    assert snap["action"]["healed_from"] == ["0.15", .20]


def test_role_thresholds_fallback_and_badge_receipt():
    action = recorded()
    weak = [detection("MODAL_DISMISS", .40), detection("CHECKIN_TRIGGER", .6499), detection("SIGNED_BADGE", .7499)]
    res = studio.guard_and_resolve_step(b"f", action, detector_fn=lambda _: weak)
    assert res == {"action": action, "pre_actions": [], "status": "FALLBACK_RAW",
                   "receipt_status": None, "dismiss_tap": None, "detections": weak}
    badge = detection("SIGNED_BADGE", .75)
    res = studio.guard_and_resolve_step(b"f", action, detector_fn=lambda _: [badge])
    assert res["receipt_status"] == res["status"] == "ALREADY_SIGNED"
    assert studio.check_signed_badge_receipt(b"f", detector_fn=lambda _: [badge])["receipt_status"] == "ALREADY_SIGNED"
    assert studio.check_signed_badge_receipt(b"f", detector_fn=lambda _: weak) is None


@pytest.mark.parametrize("n", [1, 2, 5])
async def test_live_replay_dismisses_then_dispatches_intended_step_once(n):
    events = []
    popup = detection("MODAL_DISMISS", .94, (.95, .1))
    control = detection("CHECKIN_TRIGGER", .8)
    frames = iter([b"modal"] * n + [b"target"])
    class Runner:
        async def get_frame(self):
            frame = next(frames)
            events.append(("frame", frame))
            return frame
        async def dispatch_step(self, step):
            events.append(("dispatch", step))
            if "reason" not in step:
                return {"final_frame": b"signed"}
        async def stabilize_fn(self):
            events.append(("settled",))
        async def replay(self, *_):
            pytest.fail("live steps were replayed a second time")
        async def teardown(self, *_):
            events.append(("teardown",))
    data = {b"modal": [popup], b"target": [control], b"signed": [detection("SIGNED_BADGE", .75)]}
    variables = (await studio.replay_apk_ui_macro(macro(), {}, rpc_runner=Runner(), detector_fn=data.get))["variables"]
    count = min(n, 3)
    assert [e[0] for e in events] == ["frame"] + ["dispatch", "settled", "frame"] * count + ["dispatch", "teardown"]
    sent = [e[1] for e in events if e[0] == "dispatch"]
    assert [step["reason"] for step in sent[:-1]] == ["modal_dismiss"] * count
    assert sent[-1]["label"] == "tap_checkin"
    assert (sent[-1]["nx"], sent[-1]["ny"]) == ((.52, .74) if n < 3 else (.15, .20))
    assert variables["__signin_status__"] == "ALREADY_SIGNED" and variables["__log__"].endswith("ALREADY_SIGNED / SUCCESS")


async def test_each_live_step_has_its_own_budget_and_can_capture_final_receipt():
    frames = iter([b"modal", b"modal", b"modal", b"target", b"modal", b"modal", b"modal", b"profile", b"signed"])
    sent = []
    provider = SimpleNamespace(get_frame=lambda: next(frames), dispatch_step=sent.append)
    hits = {b"modal": [detection("MODAL_DISMISS", .9)], b"target": [detection("CHECKIN_TRIGGER", .9)],
            b"profile": [detection("NAV_PROFILE_TAB", .9)], b"signed": [detection("SIGNED_BADGE", .75)]}
    result = await studio.replay_apk_ui_macro(macro(recorded(), recorded(label="mine")), {},
                                              frame_provider=provider, detector_fn=hits.get)
    assert [s.get("reason") or s["label"] for s in sent] == (
        ["modal_dismiss"] * 3 + ["tap_checkin"] + ["modal_dismiss"] * 3 + ["mine"]
    )
    assert [s["healed_from"] for s in sent if "reason" not in s] == [[.15, .20], [.15, .20]]
    assert result["variables"]["__signin_status__"] == "ALREADY_SIGNED"


@pytest.mark.parametrize("source", ["env", "macro", "runner"])
async def test_static_step_frames_align_with_original_steps(source):
    action = recorded()
    steps = [action, recorded(label="mine", nx=.3), recorded(label="unknown")]
    doc = macro(*steps)
    hints = {"pre_frame_bytes": b"modal", "step_frames": [None, b"profile"]}
    calls = []
    def runner(m, _):
        assert "step_frames" not in m and "pre_frame_bytes" not in m
        calls.append(m["steps"])
        return {"screen_text": "ok"}
    env = {}
    if source == "macro":
        doc.update(hints)
    elif source == "env":
        env.update(hints)
    else:
        runner.__dict__.update(hints)
    before = copy.deepcopy(doc)
    detections = {b"modal": [detection("MODAL_DISMISS", .97)], b"profile": [detection("NAV_PROFILE_TAB", .80)]}
    result = await studio.replay_apk_ui_macro(doc, env, rpc_runner=runner, detector_fn=detections.get)
    assert doc == before and len(calls) == 1
    dismiss, checkin, profile, final = calls[0]
    assert dismiss["reason"] == "modal_dismiss" and checkin == action
    assert profile["healed_from"] == [.3, .2] and (profile["nx"], profile["ny"]) == (.52, .74)
    assert final == steps[-1] and "__signin_status__" not in result["variables"]


@pytest.mark.parametrize("key", ["screenshot_bytes", "final_frame", "frame_bytes"])
async def test_post_replay_real_ort_signed_screenshot_alone(model, key):
    frame = grid_frame((4, 6, (255, 255, 255)))
    result = {key: "data:image/png;base64," + base64.b64encode(frame).decode()}
    variables = (await studio.replay_apk_ui_macro(macro(), {}, rpc_runner=lambda *_: result, model_path=model))["variables"]
    if inference._vision_dependencies_available():
        assert variables["__signin_status__"] == "ALREADY_SIGNED"
        assert variables["__log__"].endswith("ALREADY_SIGNED / SUCCESS")
    else:
        assert "__signin_status__" not in variables


async def test_http_rpc_sends_grounded_steps_and_reads_base64_receipt(model, monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    requests = []
    badge = base64.b64encode(grid_frame((4, 6, (255, 255, 255)))).decode("ascii")

    async def sandbox(request):
        requests.append(await request.json())
        return web.json_response({"screenshot_bytes": badge})

    app = web.Application()
    app.router.add_post("/rpc", sandbox)
    doc = {**macro(), "pre_frame_bytes": grid_frame((9, 23, (0, 0, 255)))}
    async with TestServer(app) as server:
        monkeypatch.setenv("QD_APK_SANDBOX_RPC", str(server.make_url("/rpc")))
        monkeypatch.setenv("QD_APK_SANDBOX_ALLOW_LOCAL", "1")
        result = await studio.replay_apk_ui_macro(doc, {}, model_path=model)
    [payload] = requests
    assert payload["action"] == "replay_ui_macro" and "pre_frame_bytes" not in payload["macro"]
    [step] = payload["macro"]["steps"]
    if inference._vision_dependencies_available():
        assert (step["nx"], step["ny"], step["healed_from"]) == (.5278, .7344, [.15, .20])
        assert result["variables"]["__signin_status__"] == "ALREADY_SIGNED"
    else:
        assert step == recorded() and "__signin_status__" not in result["variables"]


async def test_failed_or_challenged_run_never_earns_visual_success():
    class Runner:
        def __init__(self, reply):
            self.reply, self.events = reply, []
        def get_frame(self):
            return b"modal"
        def dispatch_step(self, action):
            self.events.append(action["reason"])
            return self.reply
        def teardown(self, *_):
            self.events.append("teardown")
    for response, error in (({"ok": False}, "回放失败"), ({"screen_text": "Turnstile"}, "CHALLENGE_BLOCKED")):
        reply = {**response, "screenshot_bytes": b"signed"}
        runner = Runner(reply)
        with pytest.raises(RuntimeError, match=error):
            await studio.replay_apk_ui_macro(macro(), {}, rpc_runner=runner,
                                             detector_fn=lambda _: [detection("MODAL_DISMISS", .99)])
        assert runner.events == ["modal_dismiss", "teardown"]
        with pytest.raises(RuntimeError, match=error):
            await studio.replay_apk_ui_macro(macro(), {}, rpc_runner=lambda *_: reply,
                                             detector_fn=lambda _: [detection("SIGNED_BADGE", .99)])


async def test_missing_model_raw_batch_and_no_stale_receipt(tmp_path):
    steps = [recorded(), recorded(label="tap_profile")]
    sent = []
    def replay(doc, _):
        sent.append(doc["steps"])
        return {"screen_text": "done", "screenshot_sha256": "digest"}
    env = {"pre_frame_bytes": b"corrupt"}
    out = await studio.replay_apk_ui_macro(macro(*steps), env, rpc_runner=replay, model_path=tmp_path / "absent.onnx")
    assert sent == [steps]
    assert out["variables"] == {"__screenshot_sha256__": "digest", "__log__": "UI 触控兜底回放完成（共 2 步） | done"}
    out = await studio.replay_apk_ui_macro(macro(), env, rpc_runner=replay,
                                           detector_fn=lambda _: [detection("SIGNED_BADGE", .99)])
    assert "__signin_status__" not in out["variables"]


@pytest.mark.parametrize("invalid_model", [False, True])
async def test_unavailable_model_preserves_existing_live_runners_batch_receipt(tmp_path, invalid_model):
    path = tmp_path / "broken-or-absent.onnx"
    if invalid_model:
        path.write_bytes(b"invalid protobuf")
    steps = [recorded(), recorded(label="mine")]
    calls = []

    class Runner:
        def get_frame(self):
            return grid_frame()

        def dispatch_step(self, _step):
            pytest.fail("the existing batch runner should own dispatch when the model is unavailable")

        def replay(self, doc, _env):
            calls.append(doc["steps"])
            return {"screen_text": "batch receipt"}

    result = await studio.replay_apk_ui_macro(macro(*steps), {}, rpc_runner=Runner(), model_path=path)
    assert calls == [steps] and result["variables"]["__log__"].endswith("batch receipt")


def test_deployed_app_gui_grounding_v1_artifact_smoke():
    from PIL import ImageDraw

    assert inference.GUI_MODEL_PATH.is_file()
    assert 0 < inference.GUI_MODEL_PATH.stat().st_size <= inference.MAX_GUI_MODEL_BYTES

    img = Image.new("RGB", (360, 720), "#161B24")
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((46, 190, 314, 490), 16, fill="#242C3C", outline="#8B97AB", width=2)
    draw.rounded_rectangle((74, 340, 286, 392), 24, fill="#4A8AF4")
    # Pure geometric bottom-center circular `×` close button
    cx, cy, r = 180, 540, 20
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill="#141820", outline="#FFFFFF", width=2)
    draw.line((cx - 8, cy - 8, cx + 8, cy + 8), fill="#FFFFFF", width=3)
    draw.line((cx + 8, cy - 8, cx - 8, cy + 8), fill="#FFFFFF", width=3)
    raw = image_bytes(img, fmt="JPEG")

    if not inference._vision_dependencies_available():
        assert not is_gui_grounding_available()
        assert detect_gui_controls(raw) is None
        plan = studio.guard_and_resolve_step(raw, recorded(nx=0.45, ny=0.62, anchor_type="CHECKIN_TRIGGER"))
        assert plan["status"] == "FALLBACK_RAW" and plan["action"]["nx"] == 0.45
        return

    assert is_gui_grounding_available()
    dets = detect_gui_controls(raw)
    assert isinstance(dets, list) and len(dets) >= 1
    plan = studio.guard_and_resolve_step(raw, recorded(nx=0.45, ny=0.62, anchor_type="CHECKIN_TRIGGER"))
    assert plan["status"] == "MODAL_DISMISSED" and plan["dismiss_tap"] is not None
    tap_x, tap_y = plan["dismiss_tap"]["nx"] * 360.0, plan["dismiss_tap"]["ny"] * 720.0
    assert (cx - r - 4) <= tap_x <= (cx + r + 4) and (cy - r - 4) <= tap_y <= (cy + r + 4)
