"""Domain A Formal Verification: libs/safe_eval.py AST & Python 3.12 opcode sandbox completeness."""

from __future__ import annotations

import dis
import pytest
import z3

from libs import safe_eval as se


def test_numeric_fast_path_respects_scope_and_variable_types():
    expr = "min(100, a * 3 + len(items)) if ok else 0"
    values = {"a": 12, "items": ["x", "y", "z"], "ok": True}
    assert se.safe_eval(expr, values) == 39
    assert se.safe_eval(expr, values, {"ok": False}) == 0
    assert se.safe_eval("a + b", {"a": "x", "b": "y"}) == "xy"
    assert se.safe_eval("len(items)", {**values, "len": lambda items: 17}) == 17
    with pytest.raises(TypeError):
        se.unsafe_eval(compile("1 + 1", "<test>", "eval"), {})


def test_interpreted_template_expressions_and_assignment():
    values = {"items": [1, 2, 3]}
    assert se.safe_eval("sum(x for x in items if x > 1)", values) == 5
    assert se.safe_eval("list(map(lambda x: x + 1, items))", values) == [2, 3, 4]
    assert se.safe_eval("total = sum(items)", values, mode="exec", nocopy=True) is None
    assert values["total"] == 6 and "x" not in values
    with pytest.raises(ZeroDivisionError):
        se.safe_eval("1 / 0")


def test_formal_z3_opcode_partition_disjointness() -> None:
    """Prove via Z3 bitmask constraints that safe opcodes and blacklisted opcodes are disjoint."""
    s = z3.Solver()
    op = z3.Int("opcode")
    is_black = z3.Or([op == c for c in se._BLACKLIST]) if se._BLACKLIST else z3.BoolVal(False)
    is_const = z3.Or([op == c for c in se._CONST_OPCODES]) if se._CONST_OPCODES else z3.BoolVal(False)
    is_expr = z3.Or([op == c for c in se._EXPR_OPCODES]) if se._EXPR_OPCODES else z3.BoolVal(False)
    is_safe = z3.Or([op == c for c in se._SAFE_OPCODES]) if se._SAFE_OPCODES else z3.BoolVal(False)

    # Negation of security partition: blacklist overlaps safe OR const not subset of expr OR expr not subset of safe
    violation = z3.Or(
        z3.And(is_black, is_safe),
        z3.And(is_const, z3.Not(is_expr)),
        z3.And(is_expr, z3.Not(is_safe)),
    )
    s.add(violation)
    assert s.check() == z3.unsat, f"Opcode partition violation model: {s.model()}"


def test_formal_python312_safe_const_slice_and_comprehension() -> None:
    """Verify Python 3.12 folded constants, slices, f-strings, and comprehensions work safely."""
    assert se.const_eval("1 + 2") == 3
    assert se.safe_eval("a[0:2]", {"a": [10, 20, 30]}) == [10, 20]
    assert se.safe_eval("[x * 2 for x in [1, 2, 3]]") == [2, 4, 6]
    assert se.safe_eval("f'v={x}'", {"x": 7}) == "v=7"


@pytest.mark.parametrize(
    "payload",
    [
        "().__class__.__base__.__subclasses__()",
        "(lambda __hidden=1: __hidden)()",
        "().__ｃｌａｓｓ__",
        '"{0.__class__}".format(1)',
        '"{x.__globals__}".format_map({"x": lambda: 1})',
        "[x.__class__ for x in [1]]",
    ],
)
def test_formal_dunder_escape_and_nfkc_counterexamples_blocked(payload: str) -> None:
    """Invariant: no expression may reach dunder names via varnames, NFKC homoglyphs, lambdas, or .format."""
    with pytest.raises((NameError, ValueError, SyntaxError, TypeError)):
        se.safe_eval(payload, {})


def test_formal_exponential_power_and_memory_bombs_rejected() -> None:
    """Invariant: pow bombs and huge sequence allocations are rejected cleanly before CPU/RAM exhaustion."""
    with pytest.raises((ValueError, TypeError, se.BadCompilingInput)):
        se.safe_eval("2 ** 999999999", {})
    with pytest.raises((ValueError, TypeError, se.BadCompilingInput)):
        se.safe_eval("[1] * (10 ** 9)", {})
    with pytest.raises((ValueError, TypeError, se.BadCompilingInput)):
        se.safe_eval("'a' * 1000000000", {})


def test_formal_sleep_not_exposed_in_sandbox_time() -> None:
    """Invariant: blocking time.sleep must not be callable inside safe_eval expressions."""
    assert not hasattr(se.time, "sleep")
    with pytest.raises((ValueError, AttributeError)):
        se.safe_eval("time.sleep(10)", {"time": se.time})


def test_formal_fast_ast_guard_and_sequence_multiplication_bounds() -> None:
    """Verify exact AST safety boundaries and symmetric 100_000 vs 100_001 sequence repeat limits."""
    assert se._check_safe_ast("min(1, 2)", mode="eval") is True
    assert se._check_safe_ast("1 + 2", mode="eval") is True
    assert se._check_safe_ast("1 + 2", mode="exec") is False
    assert se._check_safe_ast("x = 1", mode="exec") is False
    assert se._check_safe_ast("foo(1)", mode="eval") is False
    assert se._check_safe_ast("obj.m(1)", mode="eval") is False
    assert se._check_safe_ast("min(a=1)", mode="eval") is False
    assert se._check_safe_ast("min(*a)", mode="eval") is False
    assert se._check_safe_ast("100000 * 'a'", mode="eval") is True
    with pytest.raises(ValueError):
        se._check_safe_ast("100001 * b'a'", mode="eval")
    assert se.safe_eval("100001 * 2", {}) == 200002
    assert se.safe_eval("2 * 100001", {}) == 200002

    # Exact 100_000 repeat succeeds; 100_001 in either operand order raises ValueError
    assert len(se.safe_eval("'a' * 100000", {})) == 100_000
    assert len(se.safe_eval("100000 * b'a'", {})) == 100_000
    assert len(se.safe_eval("[1] * 100000", {})) == 100_000
    with pytest.raises(ValueError):
        se.safe_eval("'a' * 100001", {})
    with pytest.raises(ValueError):
        se.safe_eval("100001 * 'a'", {})
    with pytest.raises(ValueError):
        se.safe_eval("100001 * b'a'", {})
    with pytest.raises(ValueError):
        se.safe_eval("100001 * [1]", {})
    # Single-opcode minimal constant check
    assert se.safe_eval("1", {}) == 1
