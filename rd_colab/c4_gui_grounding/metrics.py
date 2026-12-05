"""Single-IoU 101-point interpolated AP and frame-level operating metrics."""

import numpy as np

from nms_numpy import CLASS_NAMES, corners, iou

THRESHOLDS = (0.55, 0.82)
OPERATING_THRESHOLD = 0.82


def compute_map50(predictions, ground_truth):
    """Lists are aligned by frame. A class with no ground truth has AP=None."""
    if len(predictions) != len(ground_truth):
        raise ValueError("Prediction and ground-truth frame counts differ")
    aps, counts = {}, {}
    for c, name in enumerate(CLASS_NAMES):
        truth = [[corners(t["bbox"]) for t in frame if t["cls"] == c] for frame in ground_truth]
        total = sum(map(len, truth))
        counts[name] = total
        if not total:
            aps[name] = None
            continue
        ranked = [
            (p["conf"], idx, p) for idx, frame in enumerate(predictions) for p in frame if p["cls"] == c
        ]
        ranked.sort(key=lambda item: -item[0])
        used = [set() for _ in truth]
        hits = np.zeros(len(ranked), np.float64)
        for k, (_, idx, pred) in enumerate(ranked):
            box = pred["xyxy"] if "xyxy" in pred else corners(pred["bbox"])
            best_iou, best_j = max(
                ((iou(box, gt), j) for j, gt in enumerate(truth[idx]) if j not in used[idx]),
                default=(0.0, -1),
            )
            if best_iou >= 0.5:
                hits[k] = 1
                used[idx].add(best_j)
        tp = np.cumsum(hits)
        precision = tp / np.arange(1, len(tp) + 1)
        envelope = np.r_[np.maximum.accumulate(precision[::-1])[::-1], 0.0]
        # Integer cross multiplication keeps exactly attained recall grid points inclusive.
        indices = np.searchsorted(tp * 100, np.arange(101) * total, side="left")
        aps[name] = float(envelope[indices].mean())
    present = [ap for ap in aps.values() if ap is not None]
    return {
        "map50": float(np.mean(present)) if present else None,
        "ap50_per_class": aps,
        "ground_truth_counts": counts,
    }


def modal_operating_metrics(predictions, ground_truth, has_modal):
    if not len(predictions) == len(ground_truth) == len(has_modal):
        raise ValueError("Frame counts differ")
    modal_count = sum(map(bool, has_modal))
    free_count = len(has_modal) - modal_count
    results = {}
    for threshold in THRESHOLDS:
        hits = false_positives = 0
        for frame, gt, modal in zip(predictions, ground_truth, has_modal):
            # Match deployment's global top-12 cap before testing the class score.
            ranked = sorted(frame, key=lambda p: -p["conf"])[:12]
            top = next((p for p in ranked if p["cls"] == 0 and p["conf"] >= threshold), None)
            targets = [corners(t["bbox"]) for t in gt if t["cls"] == 0]
            if bool(targets) != bool(modal):
                raise ValueError("Modal flag disagrees with annotations")
            if top is None:
                continue
            if modal:
                x, y = top["bbox"][:2]
                hits += any(x_min < x < r and t < y < b for x_min, t, r, b in targets)
            else:
                false_positives += 1
        results[f"{threshold:.2f}"] = {
            "modal_frames": modal_count,
            "modal_free_frames": free_count,
            "point_hits": hits,
            "false_positive_frames": false_positives,
            "point_in_box_hit_rate": hits / modal_count if modal_count else None,
            "modal_free_fpr": false_positives / free_count if free_count else None,
        }
    return results
