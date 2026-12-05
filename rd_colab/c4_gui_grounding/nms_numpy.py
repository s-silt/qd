"""Decode a single C4 map. Coordinates are normalized in the source image."""

from typing import Any, Dict, List

import numpy as np

CLASS_NAMES = ("MODAL_DISMISS", "NAV_PROFILE_TAB", "CHECKIN_TRIGGER", "SIGNED_BADGE")


def corners(box):
    x, y, w, h = box
    half_w, half_h = w * 0.5, h * 0.5
    left, top, right, bottom = x - half_w, y - half_h, x + half_w, y + half_h
    return [
        left if left > 0 else 0.0,
        top if top > 0 else 0.0,
        right if right < 1 else 1.0,
        bottom if bottom < 1 else 1.0,
    ]


def iou(a, b):
    if a[2] <= b[0] or a[3] <= b[1] or b[2] <= a[0] or b[3] <= a[1]:
        return 0.0
    overlap = (min(a[2], b[2]) - max(a[0], b[0])) * (min(a[3], b[3]) - max(a[1], b[1]))
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - overlap
    return overlap / union if union > 0 else 0.0


def _ranked_peaks(heat, conf_threshold):
    flat = heat.reshape(-1)
    cells = np.flatnonzero(flat >= conf_threshold)
    if not cells.size:
        return
    scores = memoryview(flat)
    earlier = None
    if cells.size <= 16:
        # Only above-threshold cells can suppress another candidate. Compare the
        # few earlier cells per class, including cells subsequently rejected by NMS.
        order = cells.tolist()
        order.sort(key=scores.__getitem__, reverse=True)
        earlier = [[], [], [], []]
    else:
        pad = np.pad(heat, ((0, 0), (1, 1), (1, 1)), constant_values=-np.inf)
        peaks = np.maximum.reduce([pad[:, y : y + 32, x : x + 18] for y in range(3) for x in range(3)])
        cells = cells[flat[cells] == peaks.ravel()[cells]]
        order = cells[np.argsort(-flat[cells], kind="stable")].tolist()
    for i in order:
        c, pos = divmod(i, 576)
        y, x = divmod(pos, 18)
        score = scores[i]
        if earlier is not None:
            prior = earlier[c]
            blocked = False
            for xx, yy, higher in prior:
                if higher > score and abs(x - xx) <= 1 and abs(y - yy) <= 1:
                    blocked = True
                    break
            prior.append((x, y, score))
            if blocked:
                continue
        yield c, pos, y, x, score


def decode_and_nms(
    dets_map: np.ndarray, conf_threshold: float = 0.35, iou_threshold: float = 0.45, top_k: int = 12
) -> List[Dict[str, Any]]:
    a = np.asarray(dets_map, dtype=np.float32)
    if a.shape == (1, 8, 32, 18):
        a = a[0]
    if a.shape != (8, 32, 18):
        raise ValueError(f"Expected [1,8,32,18] or [8,32,18], got {a.shape}")
    if top_k <= 0:
        return []
    by_class = [[], [], [], []]
    kept = []
    geometry = memoryview(a[4:].reshape(-1))
    dx, dy, width, height = geometry[:576], geometry[576:1152], geometry[1152:1728], geometry[1728:]
    for c, pos, y, x, score in _ranked_peaks(a[:4], conf_threshold):
        bbox = [(x + dx[pos]) / 18, (y + dy[pos]) / 32, width[pos], height[pos]]
        xyxy = corners(bbox)
        others = by_class[c]
        for other in others:
            if iou(xyxy, other) > iou_threshold:
                break
        else:
            others.append(xyxy)
            kept.append({"cls": c, "label": CLASS_NAMES[c], "conf": score, "bbox": bbox, "xyxy": xyxy})
            if len(kept) == top_k:
                break
    return kept
