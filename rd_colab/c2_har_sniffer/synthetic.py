"""Generate only anonymized transaction statistics. No URLs, headers, bodies or source HARs are accepted."""

from dataclasses import dataclass
import hashlib
import math
import random

import numpy as np

from libs.ml_artifacts.features import FEATURE_COUNT, LABELS, encode_summary


@dataclass(frozen=True)
class Envelope:
    method: str
    mime: str
    request_bytes: int
    response_bytes: int
    request_keys: float
    response_keys: float
    request_depth: float
    response_depth: float
    cookie_rate: float
    redirect_rate: float


# The individual envelope describes an exchange, not its intent. Multiple intents
# can use the same exchange, including compact JSON RPC and ordinary HTML documents.
ENVELOPES = (
    Envelope("GET", "image", 0, 7200, 0, 0, 0, 0, .03, .04),
    Envelope("POST", "other", 380, 30, 4, 0, 1, 0, .02, .02),
    Envelope("POST", "html", 470, 8800, 4, 0, 1, 0, .83, .67),
    Envelope("POST", "json", 860, 2800, 6, 8, 2, 3, .66, .17),
    Envelope("POST", "json", 740, 790, 2, 3, 1, 1, .32, .01),
    Envelope("POST", "json", 420, 560, 2, 2, 1, 1, .83, .02),
    Envelope("POST", "json", 72, 1030, 1.5, 10, 1, 3, .06, .03),
    Envelope("GET", "json", 0, 870, 0, 8, 0, 3, .04, .02),
)
MIX = (
    (.57, .39, .008, .004, .006, .003, .006, .013),
    (.002, .005, .55, .408, .012, .010, .010, .003),
    (.002, .005, .005, .012, .55, .411, .010, .005),
    (.001, .009, .006, .009, .009, .006, .66, .30),
)
SPLIT_SEEDS = {"train": 7151, "validation": 3923, "calibration": 2909, "ood": 6337}


@dataclass(frozen=True)
class Site:
    size: float
    width: float
    headers: float
    opaque: float
    segments: int
    cookie_policy: float


def group_settings(rng, held_out):
    return Site(
        size=rng.lognormvariate(0, .28 if held_out else .18),
        width=rng.uniform(.72, 1.40) if held_out else rng.uniform(.82, 1.24),
        headers=rng.uniform(5, 16), opaque=rng.uniform(.48, .73),
        segments=rng.randint(1, 5), cookie_policy=rng.uniform(.70, 1.15),
    )


def route_shape(rng, site, opaque):
    # The route alphabet carries no words. Both shape families and every site
    # occur for all labels, and the choice of opaque naming precedes the operation.
    alphabet = ("X", "R", "N", "X-N") if opaque else ("A", "A_A", "A.P", "A", "N")
    return "/" + "/".join(rng.choice(alphabet) for _ in range(rng.randint(1, site.segments + 1)))


def jitter(rng, center, sigma):
    if center <= 0:
        return 0
    return max(0, round(rng.lognormvariate(math.log(center), sigma)))


def held_out_exchange(rng, label):
    """A separate producer uses a document/API channel and a response packing convention."""
    roll = rng.random()
    if label == 0:
        if roll < .48:
            return Envelope("GET", rng.choice(("image", "binary", "text")), 0, 12000, 0, 0, 0, 0, .05, .07)
        return Envelope("POST", rng.choice(("json", "other", "text")), 510, 28, 6, 1, 2, 1, .04, .01)
    if label == 1:
        if roll < .47:
            return Envelope("POST", "html", 380, 12000, 3, 0, 1, 0, .80, .60)
        return Envelope("POST", "json", 1050, 2300, 6, 10, 2, 4, .68, .15)
    if label == 2:
        # Some deployments return a replacement credential entirely in the body.
        return Envelope("POST", "json", rng.randint(360, 930), rng.randint(360, 1030),
                        rng.uniform(1.5, 2.7), rng.uniform(2, 3.7), 1, 1.5, .17 if roll < .5 else .80, .02)
    if roll < .36:
        return Envelope("GET", "json", 0, 1220, 0, 8, 0, 3, .07, .03)
    return Envelope("POST", "json", 91, 820, 2, 9, 1.1, 2.7, .07, .04)


def sample(rng, site, label, held_out):
    opaque = rng.random() < site.opaque
    shape = route_shape(rng, site, opaque)
    envelope = (held_out_exchange(rng, label) if held_out
                else rng.choices(ENVELOPES, weights=MIX[label])[0])
    if held_out and rng.random() < .035:
        # Generic RPC envelopes have no operation-specific receipt shape.
        envelope = Envelope("POST", "json", 310, 560, 3, 5, 2, 2, .20, .03)

    method, mime = envelope.method, envelope.mime
    if rng.random() < .035:
        method = rng.choice(("GET", "POST", "PUT", "PATCH", "HEAD", "OPTIONS"))
    if rng.random() < .045:
        mime = rng.choice(("json", "text", "html", "binary", "other"))
    req_keys = jitter(rng, envelope.request_keys * site.width, .35)
    res_keys = jitter(rng, envelope.response_keys * site.width, .36)
    req_bytes = jitter(rng, envelope.request_bytes * site.size, .54)
    res_bytes = jitter(rng, envelope.response_bytes * site.size, .62)
    if held_out:
        # Independent wire convention: packed or padded payloads, sometimes chunked.
        block = rng.choice((1, 1, 8, 16, 64))
        req_bytes = math.ceil(req_bytes / block) * block
        res_bytes = math.ceil(res_bytes / block) * block
    if method in ("GET", "HEAD"):
        req_bytes = req_keys = 0
    redirected = rng.random() < envelope.redirect_rate
    if rng.random() < .075:
        status = rng.choice((400, 401, 403, 404, 429, 500, 503))
    elif redirected:
        status = rng.choice((200, 302, 303, 307))
    elif mime == "image":
        status = rng.choice((200, 200, 200, 304))
    else:
        status = rng.choices((200, 201, 202, 204), weights=(90, 3, 3, 4))[0]
    if status in (204, 304) or method == "HEAD":
        res_bytes = res_keys = 0
    updated = rng.random() < min(.95, envelope.cookie_rate * site.cookie_policy)
    cookie_count = rng.choice((1, 1, 1, 2, 3)) if updated else 0
    headers = max(2, round(rng.gauss(site.headers + math.log1p(req_bytes) / 3, 2.7)))
    row = {
        "method": method, "status": status, "mime": mime, "route_shape": shape,
        "request_bytes": req_bytes, "response_bytes": res_bytes,
        "request_depth": min(req_keys, jitter(rng, envelope.request_depth, .29)) if req_bytes else 0,
        "response_depth": min(res_keys, jitter(rng, envelope.response_depth, .32)) if res_bytes else 0,
        "request_keys": req_keys, "response_keys": res_keys, "header_count": headers,
        "header_name_entropy": round(max(0, min(6, rng.gauss(2.8 + math.log2(headers) / 4, .32))), 2),
        "set_cookie_count": cookie_count,
        "cookie_changed": (updated and rng.random() < .83) or rng.random() < .03,
        "redirected": redirected,
    }
    return row, opaque


def make_split(name, count, groups, seed, seen, group_ids, *, opaque_mask=None):
    split_seed = seed * 65537 + SPLIT_SEEDS[name]
    rng = random.Random(split_seed)
    if opaque_mask is not None and (opaque_mask.dtype != np.bool_ or opaque_mask.shape != (count,)):
        raise ValueError("Expected one Boolean opaque flag per row")
    features = np.empty((count, FEATURE_COUNT), dtype=np.float32)
    labels = np.arange(count, dtype=np.int64) % len(LABELS)
    rng.shuffle(labels)
    opaque = np.zeros(len(LABELS), dtype=np.int64)
    held_out = name == "ood"
    dropped = 0
    split_groups = []
    digest = hashlib.sha256()
    for start in range(groups):
        gid = rng.getrandbits(128).to_bytes(16, "big")
        if gid in group_ids:
            raise RuntimeError("Synthetic group overlap")
        group_ids.add(gid)
        split_groups.append(gid)
        group_rng = random.Random(int.from_bytes(gid, "big"))
        site = group_settings(group_rng, held_out)
        for idx in range(start, count, groups):
            label = int(labels[idx])
            while True:
                row, obscured = sample(group_rng, site, label, held_out)
                vector = np.asarray(encode_summary(row), dtype="<f4")
                signature = hashlib.blake2b(vector.tobytes(), digest_size=16).digest()
                if signature not in seen:
                    break
                dropped += 1
            seen.add(signature)
            digest.update(signature)
            features[idx] = vector
            opaque[label] += obscured
            if opaque_mask is not None:
                opaque_mask[idx] = obscured
    support = np.bincount(labels, minlength=len(LABELS))
    info = {
        "rows": count, "groups": groups, "rng_seed": split_seed,
        "group_ids_sha256": hashlib.sha256(b"".join(split_groups)).hexdigest(),
        "feature_fingerprints_sha256": digest.hexdigest(), "duplicate_candidates_resampled": dropped,
        "class_support": dict(zip(LABELS, support.tolist())),
        "opaque_fraction_by_label": dict(zip(LABELS, (opaque / support).tolist())),
        "positive_opaque_fraction": float(opaque[2:].sum() / support[2:].sum()),
        "non_noise_opaque_fraction": float(opaque[1:].sum() / support[1:].sum()),
        "generator": "independent_packed_gateway" if held_out else "mixed_transaction_envelopes",
    }
    return features, labels, info

