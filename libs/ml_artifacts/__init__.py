"""Optional CPU inference for redacted protocol summaries and image frames."""

from .features import FEATURE_COUNT, LABELS, encode_summary
from .inference import (
    class_counts,
    detect_gui_controls,
    estimate_patch_offset,
    estimate_rotation_angle,
    is_available,
    is_gui_grounding_available,
    is_vision_available,
)

__all__ = [
    "FEATURE_COUNT",
    "LABELS",
    "class_counts",
    "detect_gui_controls",
    "encode_summary",
    "estimate_patch_offset",
    "estimate_rotation_angle",
    "is_available",
    "is_gui_grounding_available",
    "is_vision_available",
]
