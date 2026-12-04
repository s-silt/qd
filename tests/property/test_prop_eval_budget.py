"""Structural budget boundaries for user expressions, checked before execution."""

import ast

from hypothesis import example, given, settings, strategies as st
import pytest

from libs import safe_eval as se


@settings(max_examples=45, deadline=None)
@given(extra=st.integers(-5, 24), item=st.integers(0, 9))
@example(extra=1, item=0)
def test_flat_ast_budget_exact_boundary(extra, item):
    # Expression + List + Load account for three nodes besides its elements.
    count = se.MAX_AST_NODES - 3 + extra
    expression = "[" + ",".join([str(item)] * count) + "]"
    assert sum(1 for _ in ast.walk(ast.parse(expression, mode="eval"))) == count + 3
    if extra > 0:
        with pytest.raises(se.BadCompilingInput, match="AST node limit"):
            se.test_expr(expression, se._SAFE_OPCODES)
    else:
        assert se.test_expr(expression, se._SAFE_OPCODES)


@settings(max_examples=80, deadline=None)
@given(seq=st.sampled_from(["[0]", "(1, 2)", "'x'", "b'x'"]),
       factor=st.integers(100_001, 2_000_000), swapped=st.booleans())
def test_excessive_literal_repeats_are_rejected_before_execution(seq, factor, swapped):
    parts = [seq, str(factor)]
    if swapped:
        parts.reverse()
    with pytest.raises(ValueError, match="multiplication limit"):
        se.test_expr(" * ".join(parts), se._SAFE_OPCODES)
