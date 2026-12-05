"""Extract the pinned C2 graph and benchmark the public raw-capture annotation path.

Run with the research environment's Python, either directly or with --extract-only.
All transactions are deterministic, synthetic mobile captures.
"""

import argparse
import gc
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import random
import re
import sys
import sysconfig
import tempfile
import time
from urllib.parse import urlsplit
from zipfile import ZIP_STORED, ZipFile

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from libs.ml_artifacts import c2_stream_scorer as scorer
from libs.ml_artifacts.features import encode_summary
from rd_colab.c2_har_sniffer import synthetic
from rd_colab.c2_har_sniffer.compact_trial.compact_layout import COLUMNS

ARTIFACTS = ROOT / "libs/ml_artifacts"
SOURCE = ARTIFACTS / "candidates/compact/har_sniffer_v1_int8.onnx"
SOURCE_SHA256 = "5a36763565a6838a453dd2429dea8a69e03a9256929fddb0189be2a2552ea40c"
WEIGHTS = ARTIFACTS / "c2_compact_weights.npz"
REPORT = HERE / "results/c2_matrix_benchmark.json"
SEED = 20261205
WARMUPS, ITERATIONS = 15, 200


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write_artifact(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        temp = Path(pending.name)
    try:
        temp.write_bytes(data)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def extract():
    import onnx
    from onnx import numpy_helper

    raw = SOURCE.read_bytes()
    if len(raw) != 4687 or sha(raw) != SOURCE_SHA256:
        raise ValueError("Unexpected frozen compact ONNX artifact")
    model = onnx.load_model_from_string(raw)
    tensors = {t.name: numpy_helper.to_array(t) for t in model.graph.initializer}
    layout = dict(scorer.tensor_layout())
    assert tensors.keys() == layout.keys()
    blocks = []
    for name, shape in layout.items():
        tensor = tensors[name]
        assert tensor.shape == shape, (name, tensor.shape, shape)
        dtype = np.int8 if name.endswith(("zero_point", "quantized")) else np.float32
        assert tensor.dtype == dtype, (name, tensor.dtype, dtype)
        blocks.append(tensor.ravel())
    # A single NPY header and ZIP member keep all original scalars and matrices cheap to read.
    data = io.BytesIO()
    np.savez(data, tensors=np.concatenate(blocks).astype("<f4"))
    with ZipFile(data) as archive:
        assert all(member.compress_type == ZIP_STORED for member in archive.infolist())
    payload = data.getvalue()
    if not WEIGHTS.exists() or WEIGHTS.read_bytes() != payload:
        write_artifact(WEIGHTS, payload)
    return raw


def summary_workload():
    rng = random.Random(SEED)
    rows, edges = [], []
    for group in range(32):
        held_out = bool(group % 2)
        site = synthetic.group_settings(rng, held_out)
        for i in range(64):
            row, _ = synthetic.sample(rng, site, i % 4, held_out)
            rows.append(row)
            if i == 0:
                # Include fractional counts, clamping, LUT boundaries, and the full route alphabet.
                sizes = (0, .25, 1, 8191, 8192, 8193, 1 << 24, 1 << 30)
                edges.append(dict(row, request_bytes=sizes[group % 8], response_bytes=sizes[-1 - group % 8],
                                  request_depth=34, response_keys=256.5, request_keys=-1,
                                  route_shape=("AX/._-NRP" * 15)[:min(group * 8, 128)],
                                  mime="jSoN", method="pOsT", status=(199, 200, 299, 300)[group % 4]))
    return rows, edges


def capture_workload():
    rng = random.Random(SEED + 1)
    flows = []
    routes = ("account/session", "oauth/refresh_token", "rewards/checkin", "graphql",
              "events/batch", "static", "feed/page", "mobile/authorize")
    for i in range(500):
        kind = i % len(routes)
        domain = ("mobile", "passport", "rewards", "gateway", "stats", "assets", "feed", "sso")[kind]
        host = f"{domain}.{rng.choice(('east', 'west', 'edge'))}.example.test"
        request_id = f"{rng.getrandbits(64):016x}"
        device = rng.choice(("Pixel", "Galaxy", "iPhone", "Xiaomi"))
        path = "/" + routes[kind]
        if i % 3 == 0:
            path = f"/v2/{request_id}/{i % 37}"
        elif i % 9 == 1:
            path += "/[REDACTED]"
        method, mime, status = "POST", "application/json", rng.choice((200, 200, 201, 204, 401, 429, 500))
        body, response = "", ""
        if kind == 0:
            body = json.dumps({"device": device, "locale": rng.choice(("en-US", "zh-CN")),
                               "metadata": {"build": i + 60}})
            response = json.dumps({"session": {"expires_in": rng.randint(60, 7200), "scopes": ["app", "profile"]}})
        elif kind == 1:
            mime = "application/x-www-form-urlencoded"
            body = f"grant_type=refresh_token&device={device}&nonce={request_id}"
            response = json.dumps({"expires_in": 3600, "type": "bearer", "receipt": request_id})
        elif kind == 2:
            body = json.dumps({"day": 1 + i % 28, "zone": "上海", "streak": i % 9}, ensure_ascii=False)
            response = json.dumps({"awards": [{"points": rng.randint(1, 200), "redeemed": False}], "ok": status < 300})
        elif kind == 3:
            mime = "application/graphql-response+json; charset=utf-8"
            body = json.dumps({"operationName": "Activity", "query": "query Activity($p:Int){activity(page:$p){id}}",
                               "variables": {"p": i}})
            response = json.dumps({"data": {"activity": [{"id": rng.randrange(65536)} for _ in range(2 + i % 12)]}})
        elif kind == 4:
            body = json.dumps({"events": [{"time": i * 1024 + n, "screen": "home"} for n in range(1 + i % 6)]})
            response = '{"accepted":true}'
        elif kind == 5:
            method, mime = "GET", "image/webp"
            path += f"/{rng.choice(('banner', 'avatar', 'icon'))}.webp"
            status = rng.choice((200, 200, 304))
            # HAR stores the encoded content as text. Some objects exceed the entire structural scan window.
            response = request_id * rng.randint(128, 1024)
        elif kind == 6:
            method = "GET"
            response = json.dumps({"items": [{"name": "story", "views": rng.randrange(10000)}
                                             for _ in range(rng.randrange(1, 16))], "more": True})
        else:
            method, mime, status = "GET", "text/html", rng.choice((200, 301, 302, 303, 307, 308))
            response = f'<html><body data-locale="en">{request_id}</body></html>'
        if status in (204, 304):
            response = ""
        url = f"https://{host}{path}?lang=en&cursor={rng.randrange(1 << 20)}"
        headers = [{"name": "User-Agent", "value": f"{device}/Mobile-{i % 6 + 1}"},
                   {"name": "Content-Type", "value": mime}, {"name": "X-Request-ID", "value": request_id}]
        response_headers = [{"name": "Content-Type", "value": mime if kind in (5, 7) else "application/json"}]
        if i % 7 == 0:
            headers.append({"name": "Cookie", "value": "theme=dark"})
            response_headers.extend({"name": "Set-Cookie", "value": f"{key}=sample; Secure"} for key in ("theme", "locale"))
        flow = {"method": method, "url": url, "status": status, "headers": headers,
                "response_headers": response_headers, "response_body": response, "noise": kind == 5,
                "cookie_diff": [{"name": "locale", "state": "updated"}] if i % 11 == 0 else []}
        flow["mimeType" if i % 2 else "mime"] = mime
        flow["raw_body" if i % 5 == 0 else "body"] = body
        if i % 4 == 0:
            flow["path"] = path
        flows.append(flow)
    return flows


def reference_capture(flow):
    """Independent, untimed scalar projection for the generated capture formats."""
    path = urlsplit(flow.get("path") or flow["url"]).path or "/"
    segments = []
    for part in path.split("/"):
        if not part:
            segment = ""
        elif part.isascii() and part.isdigit():
            segment = "N"
        elif part == "[REDACTED]":
            segment = "R"
        elif re.fullmatch(r"[a-fA-F]{8,20}", part) or len(part) > 20:
            segment = "X"
        elif re.fullmatch(r"[A-Za-z]+", part):
            segment = "A"
        elif re.fullmatch(r"[A-Za-z]+_[A-Za-z]+", part):
            segment = "A_A"
        elif re.fullmatch(r"[A-Za-z]+\.[A-Za-z]+", part):
            segment = "A.P"
        else:
            segment = "X"
        segments.append(segment)
    mime = (flow.get("mime") or flow["mimeType"]).split(";")[0]
    cookies = sum(h["name"].lower() == "set-cookie" for h in flow["response_headers"])
    row = {"method": flow["method"], "status": flow["status"], "mime": "json" if "json" in mime else "other",
           "route_shape": "/".join(segments)[:128], "set_cookie_count": cookies,
           "cookie_changed": bool(cookies or flow["cookie_diff"]), "redirected": flow["status"] in (301, 302, 303, 307, 308)}
    for side, body in (("request", flow.get("raw_body", flow.get("body"))), ("response", flow["response_body"])):
        sample = body[:4096]
        peak = depth = 0
        for char in sample:
            if char in "{[":
                depth += 1
                peak = max(depth, peak)
            elif char in "}]":
                depth = max(0, depth - 1)
        row[f"{side}_bytes"] = len(body.encode("utf-8"))
        row[f"{side}_depth"] = min(peak, 32)
        if sample.lstrip().startswith(("{", "[")):
            keys = sample.count('":')
        else:
            keys = 0 if sample.lstrip().startswith("<") else sample.count("=")
        row[f"{side}_keys"] = min(keys, 256)
    return row


def compare_logits(actual, oracle):
    errors = np.abs(actual - oracle)
    matches = int(np.sum(actual.argmax(axis=1) == oracle.argmax(axis=1)))
    return {"rows": len(actual), "max_abs_diff_vs_onnx": float(errors.max()),
            "rows_outside_tolerance": int(np.count_nonzero(errors.max(axis=1) >= 1e-5)),
            "argmax_matches": matches, "argmax_agreement": matches / len(actual)}


def parity(session, optimized_session, entries, reference):
    expected = np.array([encode_summary(row) for row in reference], dtype=np.float32)[:, COLUMNS]
    features = scorer.extract_c2_features(entries)
    np.testing.assert_array_equal(features, expected)
    feeds = {session.get_inputs()[0].name: np.ascontiguousarray(expected)}
    oracle, = session.run(None, feeds)
    optimized, = optimized_session.run(None, feeds)
    actual = scorer.forward_c2_logits(features)
    assert oracle.shape == actual.shape == (len(entries), 4) and actual.dtype == np.float32
    batch_hints = scorer.score_traffic_batch(entries)
    assert [h["ai_hint_tag"] for h in batch_hints] == [scorer.LABELS[i] for i in oracle.argmax(axis=1)]
    expected_probs = np.exp(oracle.astype(np.float64) - oracle.max(axis=1, keepdims=True))
    expected_probs /= expected_probs.sum(axis=1, keepdims=True)
    np.testing.assert_allclose([[h["ai_hint_scores"][label] for label in scorer.LABELS] for h in batch_hints],
                               expected_probs, rtol=2e-6, atol=2e-7)
    result = compare_logits(actual, oracle)
    assert result["max_abs_diff_vs_onnx"] < 1e-5 and result["argmax_matches"] == len(entries), result
    return {**result, "features_exact": True, "ort_default_optimizations": compare_logits(actual, optimized)}


def benchmark():
    import onnx
    import onnxruntime as ort

    raw = extract()
    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    optimized = ort.InferenceSession(raw, options, providers=["CPUExecutionProvider"])
    # The reference must execute every explicit float32 Q/DQ node. Also measure the
    # default optimized CPU graph: fused kernels can differ on saturation edges.
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_DISABLE_ALL
    session = ort.InferenceSession(raw, options, providers=["CPUExecutionProvider"])
    summaries, edges = summary_workload()
    flows = capture_workload()
    hashes = [sha(json.dumps(flow, sort_keys=True, ensure_ascii=False).encode("utf-8")) for flow in flows]
    assert len(set(hashes)) == len(flows) == 500 and len(summaries) == 2048
    checked = {"summaries": parity(session, optimized, summaries, summaries),
               "saturation_edges": parity(session, optimized, edges, edges),
               "raw_captures": parity(session, optimized, flows, [reference_capture(flow) for flow in flows])}
    for name in ("summaries", "raw_captures"):
        default = checked[name]["ort_default_optimizations"]
        assert default["max_abs_diff_vs_onnx"] < 1e-5 and default["argmax_agreement"] == 1.0, (name, default)
    for _ in range(WARMUPS):
        annotated = scorer.annotate_traffic_entries(flows)
    assert [row["url"] for row in annotated] == [row["url"] for row in flows]
    assert all(len(row["ai_hint_scores"]) == 4 for row in annotated)
    gc.collect()
    gc_was_enabled = gc.isenabled()
    gc.disable()
    samples = []
    try:
        for _ in range(ITERATIONS):
            start = time.perf_counter_ns()
            annotated = scorer.annotate_traffic_entries(flows)
            samples.append(time.perf_counter_ns() - start)
            assert len(annotated) == 500
    finally:
        if gc_was_enabled:
            gc.enable()
    elapsed = np.asarray(samples) / 1_000_000
    p50, p95, p99 = np.percentile(elapsed, (50, 95, 99)).tolist()
    baseline = json.loads((HERE / "results/robust-cpu.json").read_bytes())["pooled_public_500_ms"]["p99"]
    with np.load(WEIGHTS, allow_pickle=False) as archive:
        np.testing.assert_array_equal(scorer._read_packed_weights(), archive["tensors"])
    load_times = []
    for _ in range(101):
        start = time.perf_counter_ns()
        scorer._read_packed_weights()
        load_times.append(time.perf_counter_ns() - start)
    report = {
        "environment": {"platform": platform.platform(), "machine": platform.machine(), "cpu": platform.processor(),
                        "logical_cpus": os.cpu_count(), "python": platform.python_version(),
                        "python_platform": sysconfig.get_platform(),
                        "numpy": np.__version__, "onnx": onnx.__version__, "onnxruntime": ort.__version__,
                        "parity_provider": session.get_providers(), "parity_graph_optimization": "ORT_DISABLE_ALL",
                        "ort_intra_op_threads": 1, "ort_inter_op_threads": 1},
        "source_sha256": sha(raw), "source_bytes": len(raw), "weights_bytes": WEIGHTS.stat().st_size,
        "weights_sha256": sha(WEIGHTS.read_bytes()), "python_source_hash_newlines": "LF",
        "scorer_sha256": sha(Path(scorer.__file__).read_bytes().replace(b"\r\n", b"\n")),
        "benchmark_sha256": sha(Path(__file__).read_bytes().replace(b"\r\n", b"\n")),
        "weights_npz_warm_read_p50_ms": float(np.median(load_times) / 1_000_000),
        "seed": SEED, "workload": "generated mobile transactions, raw dict to annotated shallow copy",
        "raw_unique_sha256_count": len(set(hashes)), "workload_sha256": sha("".join(hashes).encode("ascii")),
        "parity": checked, "max_abs_diff_vs_onnx": max(r["max_abs_diff_vs_onnx"] for r in checked.values()),
        "argmax_agreement": sum(r["argmax_matches"] for r in checked.values()) / sum(r["rows"] for r in checked.values()),
        "warmups": WARMUPS, "iterations": ITERATIONS, "batch_size": len(flows), "latency_unit": "ms",
        "p50": p50, "p95": p95, "p99": p99, "mean": float(elapsed.mean()), "max": float(elapsed.max()),
        "threshold_p99_ms": 10.0, "passed": p99 < 10.0, "samples_ns": samples,
        "comparison": {"prior_p99_ms": baseline, "prior_workload": "51D summary class_counts, robust-cpu.json",
                       "prior_p99_divided_by_current": baseline / p99, "difference_ms": baseline - p99},
    }
    write_artifact(REPORT, (json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
    print(json.dumps({k: report[k] for k in ("p50", "p95", "p99", "mean", "max", "weights_bytes",
                                             "weights_npz_warm_read_p50_ms", "max_abs_diff_vs_onnx", "argmax_agreement")}))
    assert report["passed"], f"500-flow end-to-end P99 was {p99:.4f} ms (required < 10.0)"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extract-only", action="store_true", help="verify the ONNX and write the lossless NPZ")
    if parser.parse_args().extract_only:
        extract()
        print(f"{WEIGHTS.name}: {WEIGHTS.stat().st_size} bytes, SHA-256 {sha(WEIGHTS.read_bytes())}")
    else:
        benchmark()
