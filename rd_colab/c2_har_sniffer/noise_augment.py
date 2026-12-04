"""Development-only randomized protocol summaries. This module has no external data input."""

import hashlib
import math
import random

import numpy as np

from synthetic import LABELS, FEATURE_COUNT, encode_summary, group_settings, jitter, route_shape


# Events intentionally share traffic conventions. The simulator varies bytes, structure and
# delivery separately, so JSON, POST and an updated cookie can each occur for any class.
BASE_OPERATIONS = (
    ("telemetry", "batch", "configuration", "asset", "ack"),
    ("form", "interactive", "session", "ack"),
    ("renew", "session", "short", "interactive"),
    ("receipt", "poll", "short", "ack"),
)
CENTERS = {
    # request/response bytes, request/response keys, request/response depth
    "telemetry": (340, 110, 5, 2, 2, 1), "batch": (2300, 190, 15, 3, 3, 1),
    "configuration": (0, 1950, 0, 14, 0, 3), "asset": (0, 6200, 0, 0, 0, 0),
    "ack": (240, 220, 3, 4, 1, 2), "form": (440, 7200, 4, 0, 1, 0),
    "interactive": (850, 2100, 6, 9, 2, 3), "session": (570, 780, 3, 4, 1, 2),
    "renew": (660, 620, 2, 3, 1, 1), "short": (150, 440, 2, 4, 1, 2),
    "receipt": (88, 1170, 2, 10, 1, 3), "poll": (0, 820, 0, 7, 0, 3),
}
WEIGHTS = ((.27, .20, .19, .18, .16), (.38, .45, .12, .05), (.59, .30, .08, .03), (.55, .28, .11, .06))


def group_domain(rng, hard):
    # Independently constructed validation domains shift both instrumentation and service conventions.
    return {
        "key_scale": rng.uniform(.61, 1.65) if hard else rng.uniform(.76, 1.38),
        "request_scale": rng.lognormvariate(0, .38 if hard else .24),
        "response_scale": rng.lognormvariate(0, .42 if hard else .26),
        "gateway_cookie": rng.uniform(.05, .66) if hard else rng.uniform(.01, .44),
        "json_mime": rng.uniform(.60, .96), "verb_variation": rng.uniform(.08, .30),
        "receipt_envelope": rng.choice((0, 1, 2, 3)) if hard else rng.choice((0, 0, 0, 1, 2)),
        "sparse_success": rng.uniform(.02, .23), "middleware_headers": rng.randint(2, 11),
    }


def event(rng, site, domain, label, hard):
    opaque = rng.random() < site.opaque
    route = route_shape(rng, site, opaque)
    weights = WEIGHTS[label]
    if hard:
        # Independent service mix, selected without evaluating any deployed or holdout model.
        weights = tuple(.70 * p + .30 / len(weights) for p in weights)
    op = rng.choices(BASE_OPERATIONS[label], weights=weights)[0]
    req_b, res_b, req_k, res_k, req_d, res_d = CENTERS[op]
    if not req_b:
        method = rng.choice(("GET", "GET", "HEAD")) if op == "asset" else "GET"
    else:
        method = "POST"
    if rng.random() < domain["verb_variation"]:
        method = rng.choices(("GET", "POST", "PUT", "PATCH"), weights=(.30, .55, .10, .05))[0]
    if op == "asset":
        mime = rng.choice(("image", "binary", "text", "other"))
    elif op == "form" and rng.random() < .75:
        mime = "html"
    else:
        mime = "json" if rng.random() < domain["json_mime"] else rng.choice(("text", "binary", "other"))
    dilation = rng.lognormvariate(0, .24)
    req_keys = jitter(rng, req_k * domain["key_scale"] * dilation, .36)
    res_keys = jitter(rng, res_k * domain["key_scale"] * dilation, .37)
    req_bytes = jitter(rng, req_b * domain["request_scale"] * dilation, .48)
    res_bytes = jitter(rng, res_b * domain["response_scale"] * dilation, .52)
    if method in ("GET", "HEAD"):
        req_bytes = req_keys = 0
    envelope = domain["receipt_envelope"] if res_keys and rng.random() < .5 else 0
    res_keys += envelope
    res_bytes += envelope * rng.randint(8, 50)
    redirect = rng.random() < (.58 if op == "form" else .035)
    if rng.random() < .075:
        status = rng.choice((400, 401, 403, 404, 429, 500, 503))
    elif redirect:
        status = rng.choice((200, 302, 303, 307))
    elif method == "HEAD" or rng.random() < domain["sparse_success"]:
        status = rng.choice((200, 202, 204, 304)) if method == "GET" else rng.choice((200, 202, 204))
    else:
        status = rng.choices((200, 201, 202), weights=(.93, .04, .03))[0]
    if method == "HEAD" or status in (204, 304):
        res_bytes = res_keys = 0
    local_cookie_rate = {"form": .71, "interactive": .38, "session": .29, "renew": .31}.get(op, .05)
    updated = rng.random() < domain["gateway_cookie"] or rng.random() < local_cookie_rate
    count = rng.choice((1, 1, 1, 2, 3)) if updated else 0
    headers = max(2, round(rng.gauss(site.headers + domain["middleware_headers"], 2.5)))
    return {
        "route_shape": route, "method": method, "status": status, "mime": mime,
        "request_bytes": req_bytes, "response_bytes": res_bytes, "request_keys": req_keys, "response_keys": res_keys,
        "request_depth": min(req_keys, jitter(rng, req_d, .35)) if req_bytes else 0,
        "response_depth": min(res_keys, jitter(rng, res_d, .35) + int(envelope > 0)) if res_bytes else 0,
        "header_count": headers, "header_name_entropy": round(max(0, min(6, rng.gauss(2.8 + math.log2(headers) / 4, .34))), 2),
        "set_cookie_count": count, "cookie_changed": (updated and rng.random() < .81) or rng.random() < .04,
        "redirected": redirect,
    }, opaque


def randomized_split(name, count, groups, seed, seen, group_ids):
    if name not in ("train_domains", "hard_validation", "calibration_domains"):
        raise ValueError("Unknown development partition")
    rng = random.Random(f"qd-development-v1/{name}/{seed}")
    x = np.empty((count, FEATURE_COUNT), dtype=np.float32)
    y = np.arange(count, dtype=np.int64) % len(LABELS)
    rng.shuffle(y)
    digest, group_digest = hashlib.sha256(), hashlib.sha256()
    opaque = np.zeros(len(LABELS), dtype=np.int64)
    rejected = 0
    hard = name == "hard_validation"
    for site_index in range(groups):
        gid = rng.getrandbits(128).to_bytes(16, "big")
        if gid in group_ids:
            raise ValueError("Repeated group ID")
        group_ids.add(gid)
        group_digest.update(gid)
        site_rng = random.Random(int.from_bytes(gid, "big"))
        site = group_settings(site_rng, False)
        domain = group_domain(site_rng, hard)
        for i in range(site_index, count, groups):
            while True:
                row, obscured = event(site_rng, site, domain, int(y[i]), hard)
                vector = np.asarray(encode_summary(row), dtype="<f4")
                fingerprint = hashlib.blake2b(vector.tobytes(), digest_size=16).digest()
                if fingerprint not in seen:
                    break
                rejected += 1
            seen.add(fingerprint)
            digest.update(fingerprint)
            opaque[y[i]] += obscured
            x[i] = vector
    counts = np.bincount(y, minlength=len(LABELS))
    return x, y, {
        "rows": int(count), "groups": groups, "group_ids_sha256": group_digest.hexdigest(),
        "feature_fingerprints_sha256": digest.hexdigest(), "duplicate_candidates_resampled": rejected,
        "class_support": dict(zip(LABELS, counts.tolist())), "opaque_fraction_by_label": dict(zip(LABELS, (opaque / counts).tolist())),
        "non_noise_opaque_fraction": float(opaque[1:].sum() / counts[1:].sum()),
        "positive_opaque_fraction": float(opaque[2:].sum() / counts[2:].sum()), "generator": name,
    }

