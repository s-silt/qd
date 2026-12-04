"""The AST and bytecode guards have separate callers and must each enforce their contract."""

import dis
import threading
from types import SimpleNamespace

import pytest

from libs import safe_eval


def test_bytecode_guard_accepts_exactly_the_required_opcode_set():
    code = compile("score + 1", "<test>", "eval")
    opcodes = {instruction.opcode for instruction in dis.get_instructions(code)}
    safe_eval.assert_valid_codeobj(opcodes, code, "score + 1")
    with pytest.raises(ValueError, match="forbidden opcode"):
        safe_eval.assert_valid_codeobj(set(), code, "score + 1")


def test_each_name_validator_rejects_a_reserved_identifier():
    expr = "draft__field"
    with pytest.raises(NameError, match="forbidden name"):
        safe_eval._check_safe_ast(expr)
    with pytest.raises(NameError, match="forbidden name"):
        safe_eval.assert_no_dunder_name(compile(expr, "<test>", "eval"), expr)


def test_expression_length_limit_includes_the_last_valid_character():
    expr = "1#" + "a" * (safe_eval.MAX_EXPRESSION_LENGTH - 2)
    assert safe_eval.safe_eval(expr, {}) == 1
    with pytest.raises(safe_eval.BadCompilingInput, match="length limit"):
        safe_eval.safe_eval(expr + "a", {})


def test_windows_timeout_reports_the_function_and_budget(monkeypatch):
    monkeypatch.setattr(safe_eval, "sys", SimpleNamespace(platform="win32"))
    release = threading.Event()

    @safe_eval.timeout(0.02)
    def wait_for_release():
        release.wait()

    try:
        with pytest.raises(TimeoutError, match=r"Function wait_for_release timed out after 0\.02 seconds"):
            wait_for_release()
    finally:
        release.set()
