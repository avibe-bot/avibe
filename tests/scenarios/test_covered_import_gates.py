"""Catch unconditional optional-import gates before a PR can claim scenario coverage."""

import ast
import sys
from functools import cache
from pathlib import Path

from scripts.ci_scenario_evidence import REPO_ROOT, covered_evidence

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib


def _calls(function):
    # Only straight-line calls, not platform branches, nested definitions or exception handlers.
    for stmt in function.body:
        if isinstance(stmt, (ast.Expr, ast.Assign, ast.AnnAssign, ast.Return)):
            value = stmt.value
            if isinstance(value, ast.Await):
                value = value.value
            if isinstance(value, ast.Call):
                yield value


@cache
def _module_gates(path: Path) -> dict[str, set[str]]:
    source = path.read_text(encoding="utf-8")
    if "importorskip" not in source:
        return {}
    tree = ast.parse(source)
    defs = (ast.FunctionDef, ast.AsyncFunctionDef)
    helpers = {fn.name: fn for fn in tree.body if isinstance(fn, defs)}
    functions = helpers.copy()
    for cls in (node for node in tree.body if isinstance(node, ast.ClassDef)):
        functions.update((f"{cls.name}::{fn.name}", fn) for fn in cls.body if isinstance(fn, defs))
    gates = {}
    for name, fn in functions.items():
        calls = list(_calls(fn))
        for call in calls.copy():
            if isinstance(call.func, ast.Name) and call.func.id in helpers:
                calls.extend(_calls(helpers[call.func.id]))
        gates[name] = {
            c.args[0].value.partition(".")[0] for c in calls
            if ast.unparse(c.func) == "pytest.importorskip" and c.args
            and isinstance(c.args[0], ast.Constant) and isinstance(c.args[0].value, str)
        }
    return gates


def test_covered_scenarios_do_not_require_unlocked_imports():
    with (REPO_ROOT / "uv.lock").open("rb") as lock:
        locked = {p["name"] for p in tomllib.load(lock)["package"]}
    # Most import names normalize to the distribution name. Record exceptions explicitly;
    # audioop is stdlib through 3.12 and supplied by audioop-lts on later interpreters.
    providers = {"audioop": "audioop-lts", "yaml": "pyyaml"}
    problems = []
    for citation, evidence in covered_evidence().items():
        file, _, case = citation.partition("::")
        case = case.partition("[")[0]
        for name, modules in _module_gates(REPO_ROOT / file).items():
            if case not in (name, name.rsplit("::", 1)[-1]):
                continue
            for module in modules - sys.stdlib_module_names:
                if (REPO_ROOT / module).is_dir() or (REPO_ROOT / f"{module}.py").is_file():
                    continue
                if providers.get(module, module.replace("_", "-")) not in locked:
                    problems.append(f"{', '.join(evidence.rows)}: {citation} requires unlocked import {module!r}")
    assert not problems, "\n".join(problems)
