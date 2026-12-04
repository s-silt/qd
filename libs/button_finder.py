"""Score sign-in buttons from the same DOM candidates and keywords as the Go sidecar."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import List, Optional, Tuple

_BUTTONS = Path(__file__).resolve().parents[1] / "services" / "playwright-go" / "buttons"
_KEYWORDS = json.loads((_BUTTONS / "keywords.json").read_text(encoding="utf-8"))
KEYWORDS_HIGH = _KEYWORDS["high"]
KEYWORDS_MEDIUM = _KEYWORDS["medium"]
KEYWORDS_NEGATIVE = _KEYWORDS["negative"]
JS_FIND_CANDIDATES = (_BUTTONS / "candidates.js").read_text(encoding="utf-8")


def score_candidate(text: str, hint: str = "") -> int:
    """Return the cumulative keyword score for a candidate's visible text."""
    if not text:
        return 0
    lower = text.lower()
    hints = re.split(r"[\s,，、]+", hint.lower()) if hint else ()
    score = 50 * sum(word in lower for word in hints if word)
    for weight, words in ((20, KEYWORDS_HIGH), (5, KEYWORDS_MEDIUM), (-30, KEYWORDS_NEGATIVE)):
        score += weight * sum(word.lower() in lower for word in words)
    return score


def pick_button(candidates: List[dict], hint: str = "") -> Tuple[Optional[dict], List[dict]]:
    """Return the highest positive match and up to ten candidates in descending score order."""
    scored = [(score_candidate(candidate["text"], hint), candidate) for candidate in candidates]
    scored.sort(key=lambda item: item[0], reverse=True)
    top = [{**candidate, "_score": score} for score, candidate in scored[:10]]
    chosen = scored[0][1] if scored and scored[0][0] > 0 else None
    return chosen, top
