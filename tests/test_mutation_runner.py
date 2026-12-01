"""Smoke & verification tests for the Wave 5 Gate 4 AST mutation runner."""

from __future__ import annotations

import ast
import json
import pathlib

from tests.mutation.run_mutations import ROOT, TARGET_SPECS, _collect_mutants_for_spec, _evaluate_mutant


def test_ast_mutator_generates_valid_isolated_mutants_and_kills_security_mutant() -> None:
    sec_spec = next(s for s in TARGET_SPECS if s["file"] == "libs/security.py")
    orig_bytes = (ROOT / "libs" / "security.py").read_bytes()

    all_counts = {}
    for spec in TARGET_SPECS:
        muts = _collect_mutants_for_spec(spec, max_per_module=12)
        all_counts[spec["file"]] = len(muts)
        assert len(muts) >= 5, f"expected >=5 mutants for {spec['file']}"
        for m in muts[:3]:
            ast.parse(m.source)

    # Pick a high-signal SSRF guard mutant and verify isolated evaluation kills it without touching disk
    sec_mutants = _collect_mutants_for_spec(sec_spec, max_per_module=12)
    guard_mutant = next(m for m in sec_mutants if m.function == "_ip_is_blocked")
    outcome = _evaluate_mutant(guard_mutant, sec_spec["tests"], timeout_s=25.0)
    assert outcome["status"] in ("killed", "timeout_killed")
    assert (ROOT / "libs" / "security.py").read_bytes() == orig_bytes


def test_mutation_scorecard_meets_gate_4_threshold() -> None:
    report_path = ROOT / "benchmarks" / "mutation_report.json"
    assert report_path.is_file(), "Run python tests/mutation/run_mutations.py to generate benchmarks/mutation_report.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["total_mutants"] >= 40
    assert report["mutation_score_pct"] >= 90.0
    assert report["passed"] is True
