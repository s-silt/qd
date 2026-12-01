"""Property-based tests for Jinja2 custom filters, Fetcher.render, and official templates (Hypothesis, 500 examples)."""

from __future__ import annotations

import json
import pathlib

from hypothesis import given, settings, strategies as st

from libs._utils import jinja_filters
from libs.fetcher import Fetcher

SAFE_SETTINGS = settings(max_examples=500, deadline=None)
TEMPLATES_DIR = pathlib.Path(__file__).resolve().parent.parent.parent / "templates"
_FETCHER = Fetcher()


@SAFE_SETTINGS
@given(s=st.text(max_size=120))
def test_prop_jinja_filters_roundtrips_and_ascii_invariance(s: str) -> None:
    b64 = jinja_filters.b64encode(s)
    assert isinstance(b64, str)
    assert jinja_filters.b64decode(b64) == s

    md5 = jinja_filters.md5string(s)
    assert isinstance(md5, str) and len(md5) == 32

    quoted_cn = jinja_filters.quote_chinese(s)
    assert isinstance(quoted_cn, str)
    # Pure printable ASCII remains unchanged under quote_chinese
    if s.isascii():
        assert quoted_cn == s

    u8 = jinja_filters.utf8(s)
    assert isinstance(u8, bytes)


@SAFE_SETTINGS
@given(
    a=st.integers(min_value=-100000, max_value=100000),
    b=st.integers(min_value=-100000, max_value=100000),
    uid=st.from_regex(r"[A-Za-z0-9_]{1,16}", fullmatch=True),
)
def test_prop_jinja_math_and_fetcher_render(a: int, b: int, uid: str) -> None:
    assert abs(float(jinja_filters.add(a, b)) - (a + b)) < 1e-6
    assert abs(float(jinja_filters.sub(a, b)) - (a - b)) < 1e-6
    assert abs(float(jinja_filters.multiply(a, b)) - (a * b)) < 1e-6
    if b != 0:
        assert abs(float(jinja_filters.divide(a, b)) - (a / b)) < 1e-4

    req = {
        "method": "POST",
        "url": "https://example.com/u/{{uid}}?sum={{a|add(b)|int}}",
        "headers": [{"name": "X-User", "value": "{{uid}}"}],
        "cookies": [{"name": "c", "value": "{{uid}}"}],
        "data": "val={{a}}",
    }
    rendered = _FETCHER.render(req, {"uid": uid, "a": a, "b": b})
    assert rendered["url"] == f"https://example.com/u/{uid}?sum={a + b}"
    assert rendered["data"] == f"val={a}"
    assert rendered["headers"][0]["value"] == uid


def test_official_templates_valid_and_parseable() -> None:
    f = Fetcher()
    files = sorted(TEMPLATES_DIR.glob("*.json"))
    assert files, "Expected at least one official template in templates/"
    for fp in files:
        tpl = json.loads(fp.read_text(encoding="utf-8"))
        assert isinstance(tpl, list) and len(tpl) >= 1
        for i, entry in enumerate(tpl, start=1):
            entry["idx"] = i
        blocks = list(f.parse(tpl))
        assert len(blocks) >= 1
