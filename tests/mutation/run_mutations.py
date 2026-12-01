"""Cross-platform stdlib AST mutation testing runner for QD Gate 4."""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import copy
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent

TARGET_SPECS = [
    {
        "file": "libs/security.py",
        "functions": {"_ip_is_blocked", "_parse_ip_literal", "resolve_blocked_reason", "resolve_url_blocked_reason"},
        "tests": [
            "tests/test_security_ssrf.py",
            "tests/test_security.py",
            "tests/formal/test_formal_ssrf_equivalence.py",
            "tests/formal/test_formal_apk_ssrf_boundary.py",
        ],
    },
    {
        "file": "libs/safe_eval.py",
        "functions": {"check_for_pow", "assert_no_dunder_name", "assert_valid_codeobj", "_check_safe_ast"},
        "tests": [
            "tests/formal/test_formal_safe_eval.py",
        ],
    },
    {
        "file": "worker.py",
        "functions": {"_is_temporary_error", "failed_count_to_time", "fix_next_time", "_cal_success_next"},
        "tests": [
            "tests/test_worker_pure.py",
            "tests/test_worker_schedule.py",
            "tests/formal/test_formal_worker_statemachine.py",
        ],
    },
    {
        "file": "libs/rolling_session.py",
        "functions": {
            "classify_signin_outcome",
            "merge_rfc6265_cookies",
            "merge_atomic",
            "refresh_or_relogin",
            "verify_signed_session_token",
        },
        "tests": [
            "tests/formal/test_formal_rolling_session.py",
        ],
    },
]

_CMP_FLIP = {
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
}


@dataclass
class MutantSite:
    id: str
    file: str
    function: str
    line: int
    op: str
    desc: str
    source: str


def _is_logger_or_assert(parents: Sequence[ast.AST]) -> bool:
    for p in parents:
        if isinstance(p, ast.Assert):
            return True
        if isinstance(p, ast.Call) and isinstance(p.func, ast.Attribute):
            if p.func.attr in ("debug", "info", "warning", "error", "exception"):
                return True
    return False


def _collect_mutants_for_spec(spec: dict, max_per_module: int = 24) -> List[MutantSite]:
    rel = spec["file"]
    src_path = ROOT / rel
    raw = src_path.read_text(encoding="utf-8")
    tree = ast.parse(raw)
    target_fns = spec["functions"]

    candidates: List[Tuple[int, str, int, str, str, ast.AST]] = []

    def visit(node: ast.AST, fn_name: Optional[str], parents: List[ast.AST]) -> None:
        cur_fn = node.name if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn_name
        if cur_fn in target_fns and not _is_logger_or_assert(parents):
            # 1. Comparison boundary flips (<, <=, >, >=, ==, !=)
            if isinstance(node, ast.Compare):
                for idx, cop in enumerate(node.ops):
                    rep_cls = _CMP_FLIP.get(type(cop))
                    if rep_cls is not None:
                        candidates.append((
                            len(candidates),
                            cur_fn,
                            getattr(node, "lineno", 0),
                            "cmp_flip",
                            f"{type(cop).__name__}->{rep_cls.__name__}",
                            (node, idx, rep_cls),
                        ))
            # 2. Boolean and/or flips
            elif isinstance(node, ast.BoolOp):
                rep_cls = ast.Or if isinstance(node.op, ast.And) else ast.And
                candidates.append((
                    len(candidates),
                    cur_fn,
                    getattr(node, "lineno", 0),
                    "bool_flip",
                    f"{type(node.op).__name__}->{rep_cls.__name__}",
                    (node, rep_cls),
                ))
            # 3. Return True/False guard flips
            elif isinstance(node, ast.Return) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, bool):
                new_val = not node.value.value
                candidates.append((
                    len(candidates),
                    cur_fn,
                    getattr(node, "lineno", 0),
                    "ret_bool_flip",
                    f"return {node.value.value}->{new_val}",
                    (node, new_val),
                ))
            # 4. Numeric + / - arithmetic flips
            elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
                if isinstance(node.right, ast.Constant) and isinstance(node.right.value, (int, float)) and not isinstance(node.right.value, bool):
                    rep_cls = ast.Sub if isinstance(node.op, ast.Add) else ast.Add
                    candidates.append((
                        len(candidates),
                        cur_fn,
                        getattr(node, "lineno", 0),
                        "arith_flip",
                        f"{type(node.op).__name__}->{rep_cls.__name__}",
                        (node, rep_cls),
                    ))
        parents.append(node)
        for child in ast.iter_child_nodes(node):
            visit(child, cur_fn, parents)
        parents.pop()

    visit(tree, None, [])

    # Sample evenly if a module has more than max_per_module candidates
    if len(candidates) > max_per_module:
        step = len(candidates) / float(max_per_module)
        candidates = [candidates[int(i * step)] for i in range(max_per_module)]

    # Rebuild concrete mutated ASTs cleanly by matching node index via path or second traversal
    mutants: List[MutantSite] = []
    # Map target node ids to mutant descriptors by cloning full module cleanly per mutant
    target_indices = {
        (fn_n, lineno, op_kind, desc)
        for _, fn_n, lineno, op_kind, desc, _ in candidates
    }
    seen_counts: Dict[Tuple[str, int, str, str], int] = {}

    for cand_idx, fn_n, lineno, op_kind, desc, payload in candidates:
        clone = copy.deepcopy(tree)
        applied = {"done": False}
        ordinal_key = (fn_n, lineno, op_kind, desc)
        want_nth = seen_counts.get(ordinal_key, 0)
        seen_counts[ordinal_key] = want_nth + 1
        seen_now = {"n": 0}

        def apply_visit(n: ast.AST, cfn: Optional[str], prs: List[ast.AST]) -> None:
            if applied["done"]:
                return
            nf = n.name if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) else cfn
            if nf == fn_n and getattr(n, "lineno", 0) == lineno and not _is_logger_or_assert(prs):
                if op_kind == "cmp_flip" and isinstance(n, ast.Compare):
                    _, op_idx, rep_cls = payload
                    if op_idx < len(n.ops):
                        cur_desc = f"{type(n.ops[op_idx]).__name__}->{rep_cls.__name__}"
                        if cur_desc == desc:
                            if seen_now["n"] == want_nth:
                                n.ops[op_idx] = rep_cls()
                                applied["done"] = True
                                return
                            seen_now["n"] += 1
                elif op_kind == "bool_flip" and isinstance(n, ast.BoolOp):
                    _, rep_cls = payload
                    cur_desc = f"{type(n.op).__name__}->{rep_cls.__name__}"
                    if cur_desc == desc:
                        if seen_now["n"] == want_nth:
                            n.op = rep_cls()
                            applied["done"] = True
                            return
                        seen_now["n"] += 1
                elif op_kind == "ret_bool_flip" and isinstance(n, ast.Return) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, bool):
                    _, new_val = payload
                    cur_desc = f"return {n.value.value}->{new_val}"
                    if cur_desc == desc:
                        if seen_now["n"] == want_nth:
                            n.value = ast.Constant(value=new_val)
                            applied["done"] = True
                            return
                        seen_now["n"] += 1
                elif op_kind == "arith_flip" and isinstance(n, ast.BinOp) and isinstance(n.op, (ast.Add, ast.Sub)):
                    _, rep_cls = payload
                    cur_desc = f"{type(n.op).__name__}->{rep_cls.__name__}"
                    if cur_desc == desc:
                        if seen_now["n"] == want_nth:
                            n.op = rep_cls()
                            applied["done"] = True
                            return
                        seen_now["n"] += 1
            prs.append(n)
            for ch in ast.iter_child_nodes(n):
                apply_visit(ch, nf, prs)
            prs.pop()

        apply_visit(clone, None, [])
        if applied["done"]:
            ast.fix_missing_locations(clone)
            mut_src = ast.unparse(clone)
            mutants.append(
                MutantSite(
                    id=f"{rel}:{fn_n}:L{lineno}:{op_kind}:{cand_idx}",
                    file=rel,
                    function=fn_n,
                    line=lineno,
                    op=op_kind,
                    desc=desc,
                    source=mut_src,
                )
            )
    return mutants


def _evaluate_mutant(mutant: MutantSite, tests: Sequence[str], timeout_s: float) -> Dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="qd_mut_") as tmpdir:
        tmp_path = pathlib.Path(tmpdir)
        rel_path = pathlib.Path(mutant.file)
        if len(rel_path.parts) > 1:
            pkg_dir = tmp_path / rel_path.parts[0]
            pkg_dir.mkdir(parents=True, exist_ok=True)
            real_pkg = ROOT / rel_path.parts[0]
            (pkg_dir / "__init__.py").write_text(
                f"import os\n__path__ = [os.path.dirname(__file__), {str(real_pkg)!r}]\n",
                encoding="utf-8",
            )
            sub_dir = pkg_dir
            for sub in rel_path.parts[1:-1]:
                sub_dir = sub_dir / sub
                sub_dir.mkdir(parents=True, exist_ok=True)
        mut_file = tmp_path / rel_path
        mut_file.write_text(mutant.source, encoding="utf-8")

        mod_name = ".".join(rel_path.with_suffix("").parts)
        pytest_args = ["-x", "-q", "--no-header", "--tb=no", "-o", "addopts=", "--hypothesis-seed=0", *tests]
        runner_code = (
            "import importlib, pathlib, sys, pytest\n"
            f"sys.path.insert(0, {tmpdir!r})\n"
            f"sys.path.insert(1, {str(ROOT)!r})\n"
            f"mod = importlib.import_module({mod_name!r})\n"
            f"assert str(pathlib.Path(mod.__file__).resolve()).startswith(str(pathlib.Path({tmpdir!r}).resolve())), mod.__file__\n"
            f"raise SystemExit(pytest.main({pytest_args!r}))\n"
        )

        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["QD_DISABLE_FASTMATH"] = "0"

        cmd = [sys.executable, "-c", runner_code]
        t0 = time.perf_counter()
        try:
            proc = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=timeout_s)
            dt = round(time.perf_counter() - t0, 3)
            if proc.returncode == 0:
                status = "survived"
            elif proc.returncode == 1:
                status = "killed"
            else:
                raise RuntimeError(f"Unexpected pytest exit {proc.returncode} for {mutant.id}: {proc.stderr or proc.stdout}")
        except subprocess.TimeoutExpired:
            dt = round(time.perf_counter() - t0, 3)
            status = "timeout_killed"
        return {
            "id": mutant.id,
            "file": mutant.file,
            "function": mutant.function,
            "line": mutant.line,
            "op": mutant.op,
            "desc": mutant.desc,
            "status": status,
            "duration_s": dt,
        }


def run_suite(max_per_module: int = 20, max_workers: int = 4, timeout_s: float = 25.0, min_score: float = 90.0) -> Dict[str, object]:
    work_items: List[Tuple[MutantSite, Sequence[str]]] = []
    for spec in TARGET_SPECS:
        # Baseline pre-flight check on clean source guarantees targeted suite collects and passes 100%
        pre = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "--no-header", "--tb=short", "-o", "addopts=", "--hypothesis-seed=0", *spec["tests"]],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        if pre.returncode != 0:
            raise RuntimeError(f"Baseline suite failed for {spec['file']}: {pre.stdout}\n{pre.stderr}")
        for m in _collect_mutants_for_spec(spec, max_per_module=max_per_module):
            work_items.append((m, spec["tests"]))

    results: List[Dict[str, object]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_evaluate_mutant, m, tests, timeout_s) for m, tests in work_items]
        for fut in concurrent.futures.as_completed(futs):
            results.append(fut.result())

    results.sort(key=lambda r: (str(r["file"]), int(r["line"]), str(r["id"])))
    per_file: Dict[str, Dict[str, object]] = {}
    for r in results:
        f = str(r["file"])
        bucket = per_file.setdefault(f, {"total": 0, "killed": 0, "timeout_killed": 0, "survived": 0})
        bucket["total"] = int(bucket["total"]) + 1
        bucket[str(r["status"])] = int(bucket[str(r["status"])]) + 1
    for f, b in per_file.items():
        tot = int(b["total"])
        k = int(b["killed"]) + int(b["timeout_killed"])
        b["score_pct"] = round((k * 100.0 / tot), 2) if tot else 100.0

    total = len(results)
    killed_total = sum(1 for r in results if r["status"] in ("killed", "timeout_killed"))
    score = round((killed_total * 100.0 / total), 2) if total else 100.0
    survivors = [r for r in results if r["status"] == "survived"]

    return {
        "total_mutants": total,
        "killed_total": killed_total,
        "survived_total": len(survivors),
        "mutation_score_pct": score,
        "min_score_pct": min_score,
        "passed": score >= min_score,
        "by_module": per_file,
        "survivors": survivors,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run AST mutation testing on QD core security/state modules.")
    parser.add_argument("--max-per-module", type=int, default=20)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=25.0)
    parser.add_argument("--min-score", type=float, default=90.0)
    parser.add_argument("--output", default=str(ROOT / "benchmarks" / "mutation_report.json"))
    args = parser.parse_args()

    report = run_suite(
        max_per_module=args.max_per_module,
        max_workers=args.workers,
        timeout_s=args.timeout,
        min_score=args.min_score,
    )
    out_path = pathlib.Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({
        "total_mutants": report["total_mutants"],
        "killed_total": report["killed_total"],
        "survived_total": report["survived_total"],
        "mutation_score_pct": report["mutation_score_pct"],
        "by_module": report["by_module"],
        "survivors": report["survivors"],
    }, indent=2, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
