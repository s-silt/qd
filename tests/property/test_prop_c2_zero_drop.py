"""C2 is advisory for every capture, across both streaming and bulk ingestion."""

from collections import Counter
import copy
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
import textwrap
from types import SimpleNamespace
from zipfile import ZIP_STORED, ZipFile

import aiohttp
from hypothesis import example, given, settings, strategies as st
import numpy as np
import pytest
from tornado.httpserver import HTTPServer
from tornado.netutil import bind_sockets
from tornado.web import Application, create_signed_value
import umsgpack

from libs import apk_workbench as studio
from libs.ml_artifacts import c2_stream_scorer as scorer
from libs.ml_artifacts.features import encode_summary
from rd_colab.c2_har_sniffer.compact_trial.compact_layout import COLUMNS
from web.handlers.app_studio import AppStudioSessionHandler

ROOT = Path(__file__).resolve().parents[2]
HINT_KEYS = {"ai_hint_tag", "ai_hint_confidence", "ai_hint_badge", "ai_hint_scores"}
BADGES = dict(zip(scorer.LABELS, ("", "🛡️ 登录鉴权", "🔑 凭证续期", "✨ 疑似签到")))
RANK = {"CHECKIN_ACTION": 0, "TOKEN_REFRESH": 1, "AUTH_LOGIN": 2}

odd = st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=30),
                st.binary(max_size=24), st.lists(st.integers(), max_size=3),
                st.dictionaries(st.text(max_size=8), st.text(max_size=12), max_size=2))
capture = st.fixed_dictionaries({
    "id": st.integers(0, 8),  # IDs and URLs need not be unique.
    "url": st.one_of(st.sampled_from(("", "https://api.example.test/a", "http://[", "/%zz?next=/a")),
                     st.text(max_size=64)),
}, optional={
    "method": st.one_of(odd, st.sampled_from(("POST", "get", "pOsT"))),
    "mime": st.one_of(odd, st.just("application/json")), "mimeType": odd,
    "status": st.one_of(odd, st.sampled_from((200, 301, 308, 500, "403"))),
    "path": odd, "raw_body": odd, "body": odd, "response_body": odd, "headers": odd,
    "cookie_diff": odd, "response_headers": odd, "noise": st.booleans(), "ai_tag": odd,
    "route_shape": odd, "response_bytes": odd, "cookie_changed": odd,
})


def sort_key(row):
    tag, conf = row["ai_hint_tag"], row["ai_hint_confidence"]
    if not row.get("noise") and tag in RANK and conf >= .45:
        return RANK[tag], -conf
    return 3, 0


@settings(max_examples=100, deadline=None)
@given(st.lists(capture, max_size=120))
@example([{"id": i % 3, "url": "/same", "noise": True, "status": 500} for i in range(120)])
def test_zero_drop_and_shallow_copies(rows):
    entries = [dict(row, seq=i, extra={"nested": [i]}) for i, row in enumerate(rows)]
    before = copy.deepcopy(entries)
    out = scorer.annotate_traffic_entries(entries)
    ordered = scorer.annotate_traffic_entries(entries, sort_by_hint=True)
    assert entries == before
    assert len(out) == len(ordered) == len(entries)
    for field in ("id", "url", "seq"):
        assert [r[field] for r in out] == [r[field] for r in entries]
    identity = lambda r: (r["id"], r["url"], r["seq"])
    assert Counter(map(identity, ordered)) == Counter(map(identity, entries))
    assert ordered == sorted(out, key=sort_key)
    for old, new in zip(entries, out, strict=True):
        assert old is not new and new.keys() == old.keys() | HINT_KEYS
        assert all(new[k] is v for k, v in old.items())
        tag, scores = new["ai_hint_tag"], new["ai_hint_scores"]
        assert scores.keys() == BADGES.keys() and new["ai_hint_badge"] == BADGES[tag]
        assert new["ai_hint_confidence"] == round(max(scores.values()), 4)
        assert tag == max(scores, key=scores.get) and sum(scores.values()) == pytest.approx(1, abs=2e-7)


def test_existing_keys_threshold_ties_and_non_actionable_tail():
    rows = [{"url": "/same", "seq": i, "ai_hint_tag": tag, "ai_hint_confidence": conf, "noise": noise}
            for i, (tag, conf, noise) in enumerate([
                ("NOISE_TRACKING", .999, False), ("TOKEN_REFRESH", .8, False), ("CHECKIN_ACTION", .45, False),
                ("CHECKIN_ACTION", .999, True), ("AUTH_LOGIN", .9, False), ("CHECKIN_ACTION", .4499, False),
                ("TOKEN_REFRESH", .8, False), ("CHECKIN_ACTION", .95, False), ("TOKEN_REFRESH", .84, False),
                (["malformed hint"], {}, False)])]
    rows[0].update(ai_hint_badge="original badge", ai_hint_scores={"original": 1})
    result = scorer.annotate_traffic_entries(rows, sort_by_hint=True)
    assert [r["seq"] for r in result] == [7, 2, 8, 1, 6, 4, 0, 3, 5, 9]
    for r in result:
        assert all(r[k] is v for k, v in rows[r["seq"]].items())


def test_large_batches_keep_every_high_confidence_noise_row(monkeypatch):
    batches = []

    def noise_logits(features):
        batches.append(features.shape)
        return np.tile(np.array([math.log(2997), 0, 0, 0], dtype=np.float32), (len(features), 1))

    monkeypatch.setattr(scorer, "forward_c2_logits", noise_logits)
    flows = [{"id": "repeat", "url": f"https://cdn.example.test/{i}/a.png", "status": 500, "seq": i}
             for i in range(1025)]
    for sort in (False, True):
        batches.clear()
        result = scorer.annotate_traffic_entries(flows, sort_by_hint=sort)
        assert [(r["seq"], r["url"]) for r in result] == [(r["seq"], r["url"]) for r in flows]
        assert all(r["ai_hint_tag"] == "NOISE_TRACKING" and r["ai_hint_confidence"] == .999 for r in result)
        assert batches == [(512, 14), (512, 14), (1, 14)]

    batches.clear()
    session = studio.AppStudioManager().create(1, "har_import", initial_flows=[
        *flows[:512], {"url": "http://127.0.0.1/blocked"}, *flows[512:]])
    assert batches == [(512, 14), (512, 14), (1, 14)]
    assert [r["url"] for r in session.entries] == [r["url"] for r in flows]
    assert [r["seq"] for r in session.entries] == list(range(1, 1026))
    assert all(r["noise"] and r["ai_hint_confidence"] == .999 and r["id"] == "repeat" for r in session.entries)
    added = session.add_flow(flows[0])
    assert added is session.entries[-1] and added["ai_hint_tag"] == "NOISE_TRACKING" and len(session.entries) == 1026


def test_single_and_batch_keep_legacy_fields_cookie_history_and_full_lengths():
    flows = studio.build_demo_app_flows() + [
        {"url": "https://api.example.test/daily", "method": "POST", "status": 500, "mimeType": "application/json",
         "headers": [{"name": "Cookie", "value": f"sid={sid}"}],
         "response_headers": [{"name": "Set-Cookie", "value": "demo-only"}],
         "body": '{"test":1}', "response_body": '{"items":[' + "0," * 5000 + "0]}"}
        for sid in ("first", "first", "updated")]
    original = copy.deepcopy(flows)
    batch = studio.AppStudioManager().create(1, "demo", initial_flows=flows)
    stream = studio.AppStudioManager().create(1, "demo")
    for row in flows:
        stream.add_flow(row)
    assert flows == original and batch.entries == stream.entries and batch.seen_cookies == stream.seen_cookies
    assert [(r["ai_tag"], r["noise"]) for r in batch.entries[:3]] == [("auth", False), ("", True), ("checkin", False)]
    assert batch.entries[1]["ai_label"] == "" and batch.entries[2]["ai_label"] == "疑似签到触发"
    assert [bool(r["cookie_diff"]) for r in batch.entries[-3:]] == [True, False, True]
    for flow, item in zip(flows[-3:], batch.entries[-3:], strict=True):
        expected, = scorer.score_traffic_batch([dict(flow, cookie_diff=item["cookie_diff"])])
        assert {k: item[k] for k in HINT_KEYS} == expected
        assert "response_headers" not in item
        assert item["headers"][0]["value"] == "[REDACTED]"


def test_unavailable_optional_model_keeps_recording(monkeypatch):
    def unavailable(_):
        raise ImportError("optional NumPy unavailable")

    monkeypatch.setattr(scorer, "score_traffic_batch", unavailable)
    flows = studio.build_demo_app_flows()
    session = studio.AppStudioManager().create(1, "demo", initial_flows=flows)
    assert [r["url"] for r in session.entries] == [r["url"] for r in flows]
    assert all(r["ai_hint_tag"] == "" and r["ai_hint_scores"] == {} for r in session.entries)


def test_malformed_optional_fields_do_not_abort_a_session():
    raw = {"url": "https://api.example.test/observed", "duration_ms": {}, "status": [], "headers": 42,
           "postData": [], "response": 7, "body": '{"payload":' + "[" * 1500 + "]" * 1500 + "}"}
    session = studio.AppStudioManager().create(1, "demo", initial_flows=[{"url": "http://["}, raw, raw])
    assert [r["url"] for r in session.entries] == [raw["url"], raw["url"]]
    assert all(r["status"] is None and r["duration_ms"] == -1 and HINT_KEYS <= r.keys() for r in session.entries)


def test_raw_scoring_uses_only_structure(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Raw C2 scoring invoked a payload parser or a deep copy")

    import urllib.parse
    monkeypatch.setattr(json, "loads", unexpected)
    monkeypatch.setattr(copy, "deepcopy", unexpected)
    monkeypatch.setattr(urllib.parse, "urlsplit", unexpected)
    raw = {"url": "https://example.test/wire", "kind": "GraphQL", "raw_body": '{"a":{"b":true}}',
           "headers": [{"name": "Set-Cookie", "value": "x=y"}]}
    assert scorer.score_traffic_batch([raw])[0]["ai_hint_tag"] in scorer.LABELS
    matrix = scorer.extract_c2_features([raw])
    assert matrix[0, 1] == 1 and matrix[0, 7] == 2 / 32 and matrix[0, 11] == 1 / 64 and matrix[0, 12] == 1


@settings(max_examples=100, deadline=None)
@given(method=st.sampled_from(("post", "PoSt", "GET", "poſt", "")), mime=st.sampled_from(("json", "JSON", "text", "")),
       status=st.one_of(st.integers(-500, 1000), st.booleans(), st.none()),
       shape=st.one_of(st.text(alphabet="ANXRP/._-", max_size=135), st.just("/private")),
       size=st.one_of(st.integers(-(1 << 100), 1 << 100), st.floats(), st.just(8192)),
       depth=st.floats(), keys=st.integers(-10, 300), changed=st.booleans())
def test_summary_projection_exact(method, mime, status, shape, size, depth, keys, changed):
    row = dict(method=method, mime=mime, status=status, route_shape=shape, request_bytes=size,
               response_bytes=8192.5, request_depth=depth, response_depth=33, request_keys=keys,
               response_keys=2**2048, set_cookie_count=65, cookie_changed=changed, redirected=False)
    expected = np.array(encode_summary(row), dtype=np.float32)[list(COLUMNS)]
    projected = scorer.extract_c2_features([{}, row, {"url": "/capture"}, row])
    np.testing.assert_array_equal(projected[[1, 3]], [expected, expected])
    assert projected.dtype == np.float32 and projected.flags.c_contiguous


@pytest.mark.parametrize(("url", "shape"), [
    ("https://a.test?next=/x.y", "/"), ("https://a.test#frag/path", "/"), ("page?next=https://b.test/v1", "/A"),
    ("https://a.test/foo/123/[REDACTED]/:id/{id}/abc_def/alpha.png/v2?q=/x", "/A/N/R/R/R/A_A/A.P/X"),
    ("/foo//" + "a" * 21 + "/deadbeef/3d4b2a11-96ab-4319-8373-123456789abc/", "/A//X/X/X/"),
    ("/登录/１２３/abc_1/xx.yy.zz", "/X/X/X/X"), ("/a_b" * 100, ("/A_A" * 100)[:128]),
    ("/%7Bid%7D/%5BREDACTED%5D/%3cname%3e", "/R/R/R"),
])
def test_raw_route_and_body_boundaries(url, shape):
    request = "[" * 40 + '{"名字":1}' + "]" * 40 + " " * 4100 + '{"late":0}' * 900
    response = b"a=1&" * 300 + b" " * 4096 + b"["
    row = {"method": "post", "url": url, "mimeType": "application/problem+json; charset=UTF-8", "status": "307",
           "body": "redacted", "raw_body": request, "response_body": response,
           "response_headers": {"sEt-CooKie": ["a=x", "b=y"]}, "cookie_changed": False}
    summary = dict(method="POST", status=307, mime="json", route_shape=shape, request_bytes=len(request.encode()),
                   response_bytes=len(response), request_depth=32, response_depth=0, request_keys=1, response_keys=256,
                   set_cookie_count=2, cookie_changed=False, redirected=True)
    np.testing.assert_array_equal(scorer.extract_c2_features([row]), scorer.extract_c2_features([summary]))


def test_fresh_import_boundaries():
    program = """
        import sys
        import worker, libs.fetcher, libs.apk_workbench as studio
        assert not {'libs.ml_artifacts', 'onnxruntime', 'torch'} & sys.modules.keys()
        before = set(sys.modules)
        from libs.ml_artifacts.c2_stream_scorer import annotate_traffic_entries
        assert 'numpy' not in sys.modules.keys() - before
        assert len(annotate_traffic_entries([{'url': '/capture'}])) == 1
        flows = studio.build_demo_app_flows()
        session = studio.AppStudioManager().create(1, 'demo', initial_flows=flows)
        assert len(session.entries) == len(flows)
        assert all(len(r['ai_hint_scores']) == 4 for r in session.entries)
        assert not {'onnx', 'onnxruntime', 'torch'} & sys.modules.keys()
    """
    subprocess.run([sys.executable, "-c", textwrap.dedent(program)], cwd=ROOT, check=True, timeout=60)


def test_frozen_benchmark_evidence():
    bench = ROOT / "rd_colab/c2_har_sniffer"
    report = json.loads((bench / "results/c2_matrix_benchmark.json").read_bytes())
    assert report["passed"] and report["max_abs_diff_vs_onnx"] < 1e-5 and report["argmax_agreement"] == 1
    assert report["batch_size"] == report["raw_unique_sha256_count"] == 500
    assert report["warmups"] == 15 and report["iterations"] == len(report["samples_ns"]) == 200
    assert report["p99"] == pytest.approx(np.percentile(np.array(report["samples_ns"]) / 1e6, 99))
    assert report["p99"] < 10.0 and report["comparison"]["prior_p99_ms"] == 91.8005
    for cohort, n in (("summaries", 2048), ("raw_captures", 500), ("saturation_edges", 32)):
        result = report["parity"][cohort]
        assert result["features_exact"] and result["rows"] == result["argmax_matches"] == n
        assert result["max_abs_diff_vs_onnx"] < 1e-5
        if cohort != "saturation_edges":
            assert result["ort_default_optimizations"]["max_abs_diff_vs_onnx"] < 1e-5
    for key, path in (("scorer_sha256", Path(scorer.__file__)), ("benchmark_sha256", bench / "benchmark_c2_matrix.py")):
        assert hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest() == report[key]
    weights = Path(scorer.__file__).with_name("c2_compact_weights.npz")
    assert hashlib.sha256(weights.read_bytes()).hexdigest() == report["weights_sha256"]
    source = weights.parent / "candidates/compact/har_sniffer_v1_int8.onnx"
    assert hashlib.sha256(source.read_bytes()).hexdigest() == report["source_sha256"] == (
        "5a36763565a6838a453dd2429dea8a69e03a9256929fddb0189be2a2552ea40c")
    with ZipFile(weights) as archive:
        assert all(i.compress_type == ZIP_STORED for i in archive.infolist())


@pytest.mark.asyncio
async def test_har_past_200_and_512():
    app = Application([(r"/app-studio/session", AppStudioSessionHandler)], cookie_secret="c2-har-test")
    app.db = SimpleNamespace(redis=SimpleNamespace(is_evil=lambda *_: False))
    server = HTTPServer(app)
    sockets = bind_sockets(0, address="127.0.0.1")
    server.add_sockets(sockets)
    base = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"

    urls = [f"https://cdn.example.test/image/{i}.png" for i in range(521)]
    urls.insert(9, "http://127.0.0.1/blocked")
    har = {
        "log": {
            "entries": [
                {"request": {"url": url}, "response": {"status": 500, "content": {"mimeType": "image/png"}}}
                for url in urls
            ]
        }
    }
    cookie = create_signed_value("c2-har-test", "user", umsgpack.packb({"id": 1})).decode()
    try:
        async with aiohttp.ClientSession(cookies={"user": cookie}) as client:
            response = await client.post(f"{base}/app-studio/session", json={"mode": "har", "har": har})
            assert response.status == 200
            payload = await response.json()
    finally:
        server.stop()
        for sock in sockets:
            sock.close()

    items = payload["entries"]
    assert [r["url"] for r in items] == [url for url in urls if url.startswith("https:")]
    assert all(r["noise"] and r["status"] == 500 and HINT_KEYS <= r.keys() for r in items)
