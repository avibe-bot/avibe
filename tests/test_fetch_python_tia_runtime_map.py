"""Soundness and fail-closed tests for AST import-edge drift verification in Python TIA."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

from scripts import fetch_python_tia_runtime_map as fetch_tia_map
from scripts.ci_docs_only import scope_of
from scripts.ci_python_tia import (
    AST_DRIFT_GUARD_VERSION,
    MAX_SELECTED_FILES,
    extract_python_dependency_signature,
    is_ast_drift_verifiable_product_module,
    is_runtime_map_global_invalidator,
    select_unit_tests,
)
from scripts.ci_unit_test_shards import discover_unit_test_files
from tests.test_ci_docs_only import commit, git, make_repo, synthetic_pr, write

ROOT = Path(__file__).resolve().parents[1]


def _make_artifact_zip(payload: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("python-tia-runtime-map.json", json.dumps(payload).encode("utf-8"))
    return buf.getvalue()


def _make_runtime_map(
    measured: list[str],
    module_to_tests: dict[str, list[str]],
    *,
    unbounded: list[str] | None = None,
    prefork: list[str] | None = None,
    source_commit: str,
    source_run_id: str = "9001",
    fetch_context: dict | None = None,
) -> dict:
    measured_sorted = sorted(set(measured))
    idx_of = {path: i for i, path in enumerate(measured_sorted)}
    prefork_sorted = sorted(set(prefork or ()))
    unbounded_sorted = sorted(set(unbounded or ()) | set(prefork_sorted))
    payload = {
        "schema_version": 1,
        "source_commit": source_commit,
        "source_run_id": source_run_id,
        "max_tests_per_module": MAX_SELECTED_FILES,
        "measured_test_files": measured_sorted,
        "prefork_baseline_modules": prefork_sorted,
        "unbounded_modules": unbounded_sorted,
        "module_to_tests": {
            mod: sorted(idx_of[t] for t in tests)
            for mod, tests in module_to_tests.items()
        },
        "stats": {},
    }
    if fetch_context is not None:
        payload["fetch_context"] = fetch_context
    return payload


def _stub_gh_api(
    monkeypatch: pytest.MonkeyPatch,
    *,
    head_sha: str,
    payload: dict,
    run_id: int = 9001,
    artifact_id: int = 2001,
) -> None:
    zip_bytes = _make_artifact_zip(payload)
    runs_resp = {
        "workflow_runs": [
            {
                "id": run_id,
                "status": "completed",
                "conclusion": "success",
                "event": "push",
                "head_branch": "master",
                "head_sha": head_sha,
                "created_at": "2026-12-09T10:00:00Z",
            }
        ]
    }
    artifacts_resp = {
        "artifacts": [
            {
                "id": artifact_id,
                "name": "python-tia-runtime-map",
                "expired": False,
                "size_in_bytes": len(zip_bytes),
                "created_at": "2026-12-09T10:05:00Z",
            }
        ]
    }

    def fake_gh_api(endpoint: str, *, env: dict[str, str], timeout: float) -> tuple[bytes | None, str]:
        if "/actions/workflows/lint.yml/runs" in endpoint:
            return json.dumps(runs_resp).encode("utf-8"), ""
        if f"/actions/runs/{run_id}/artifacts" in endpoint:
            return json.dumps(artifacts_resp).encode("utf-8"), ""
        if endpoint.endswith(f"/artifacts/{artifact_id}/zip"):
            return zip_bytes, ""
        return None, f"unexpected endpoint {endpoint}"

    monkeypatch.setattr(fetch_tia_map, "_gh_api_bytes", fake_gh_api)


def test_ast_signature_ignores_pure_internal_logic_comments_and_import_splitting() -> None:
    before = b'''"""Initial docstring mentioning core.fake_doc."""
from core.alpha import a, b
from functools import lru_cache
import os

@lru_cache(maxsize=16)
def compute(path, flag: bool) -> int:
    """Old helper doc."""
    total = a + b
    if flag:
        with open(path, "r", encoding="utf-8") as fh:
            return total + len(fh.read())
    return total
'''
    after = b'''"""Updated docstring mentioning storage.other_doc."""
from functools import lru_cache
from core.alpha import b
from core.alpha import a
import os

# Added comment and refactored internal logic without changing imports or loaders
@lru_cache(maxsize=64)
def compute(path, flag: bool) -> int:
    """New helper doc."""
    base = (a * 2) + b - a
    if not flag:
        return base + 1
    with open(path, "r", encoding="utf-8") as fh:
        data = fh.read().strip()
        return base + len(data)
'''
    assert extract_python_dependency_signature(before, rel_path="core/mod.py") == (
        extract_python_dependency_signature(after, rel_path="core/mod.py")
    )


@pytest.mark.parametrize(
    ("label", "before", "after"),
    [
        (
            "added_top_level_import",
            "import os\ndef f():\n    return 1\n",
            "import os\nimport json\ndef f():\n    return 1\n",
        ),
        (
            "added_local_function_import",
            "def f():\n    return 1\n",
            "def f():\n    from storage import sqlite_slimming\n    return sqlite_slimming\n",
        ),
        (
            "moved_import_between_scopes",
            "def f():\n    import core.leaf\n    return core.leaf\n",
            "import core.leaf\ndef f():\n    return core.leaf\n",
        ),
        (
            "changed_if_condition_guarding_import",
            "def f(flag):\n    if flag:\n        import core.leaf\n",
            "def f(flag):\n    if not flag:\n        import core.leaf\n",
        ),
        (
            "changed_import_from_level",
            "from .leaf import X\n",
            "from ..leaf import X\n",
        ),
        (
            "changed_importlib_import_module_arg",
            "import importlib\ndef f():\n    return importlib.import_module('core.a')\n",
            "import importlib\ndef f():\n    return importlib.import_module('core.b')\n",
        ),
        (
            "aliased_importlib_call_added",
            "from importlib import import_module as im\ndef f(x):\n    return x\n",
            "from importlib import import_module as im\ndef f(x):\n    return im(x)\n",
        ),
        (
            "variable_aliased_loader_call_added",
            "import importlib\nloader = importlib.import_module\ndef f(x):\n    return x\n",
            "import importlib\nloader = importlib.import_module\ndef f(x):\n    return loader(x)\n",
        ),
        (
            "dunder_import_added",
            "def f(name):\n    return name\n",
            "def f(name):\n    return __import__(name)\n",
        ),
        (
            "importlib_util_spec_added",
            "import importlib.util\ndef f(p):\n    return p\n",
            "import importlib.util\ndef f(p):\n    return importlib.util.spec_from_file_location('m', p)\n",
        ),
        (
            "pkgutil_call_added",
            "import pkgutil\ndef f(p):\n    return p\n",
            "import pkgutil\ndef f(p):\n    return list(pkgutil.iter_modules(p))\n",
        ),
        (
            "runpy_call_added",
            "import runpy\ndef f(m):\n    return m\n",
            "import runpy\ndef f(m):\n    return runpy.run_module(m)\n",
        ),
        (
            "subprocess_call_added",
            "import subprocess\ndef f(cmd):\n    return cmd\n",
            "import subprocess\ndef f(cmd):\n    return subprocess.run(cmd)\n",
        ),
        (
            "os_system_added",
            "import os\ndef f(cmd):\n    return cmd\n",
            "import os\ndef f(cmd):\n    return os.system(cmd)\n",
        ),
        (
            "os_exec_added",
            "import os\ndef f(a):\n    return a\n",
            "import os\ndef f(a):\n    return os.execvp(a[0], a)\n",
        ),
        (
            "os_spawn_added",
            "import os\ndef f(a):\n    return a\n",
            "import os\ndef f(a):\n    return os.spawnv(os.P_WAIT, a[0], a)\n",
        ),
        (
            "sys_executable_ref_added",
            "import sys\ndef f():\n    return ''\n",
            "import sys\ndef f():\n    return sys.executable\n",
        ),
        (
            "sys_modules_mutation_added",
            "import sys\ndef f(k):\n    return k\n",
            "import sys\ndef f(k):\n    sys.modules.pop(k, None)\n",
        ),
        (
            "exec_eval_compile_added",
            "def f(code):\n    return code\n",
            "def f(code):\n    return eval(code)\n",
        ),
        (
            "open_with_string_literal_added",
            "def f():\n    return ''\n",
            "def f():\n    return open('config/defaults.json').read()\n",
        ),
        (
            "path_with_string_literal_added",
            "from pathlib import Path\ndef f():\n    return None\n",
            "from pathlib import Path\ndef f():\n    return Path('storage/data.db')\n",
        ),
        (
            "path_div_py_sibling_added",
            "from pathlib import Path\ndef f():\n    return Path(__file__).parent\n",
            "from pathlib import Path\ndef f():\n    return Path(__file__).parent / 'helper.py'\n",
        ),
        (
            "load_python_file_added",
            "def f(p):\n    return p\n",
            "def f(p):\n    return load_python_file(p)\n",
        ),
        (
            "script_directory_added",
            "def f(cfg):\n    return cfg\n",
            "def f(cfg):\n    return ScriptDirectory.from_config(cfg)\n",
        ),
        (
            "dunder_all_changed",
            "__all__ = ['foo']\ndef foo():\n    pass\n",
            "__all__ = ['foo', 'bar']\ndef foo():\n    pass\n",
        ),
        (
            "registration_decorator_changed",
            "def create_app(app):\n    @app.get('/a')\n    def h():\n        return 1\n",
            "def create_app(app):\n    @app.get('/b')\n    def h():\n        return 1\n",
        ),
        (
            "dotted_repo_module_string_literal_added",
            "TARGETS = []\n",
            "TARGETS = ['core.handlers.new_mod']\n",
        ),
        (
            "fstring_repo_module_added",
            "def f(name):\n    return name\n",
            "def f(name):\n    return f'modules.im.{name}'\n",
        ),
        (
            "repo_relative_path_literal_added",
            "ASSET = ''\n",
            "ASSET = 'ui/src/i18n/en.json'\n",
        ),
        (
            "getattr_on_importlib_added",
            "import importlib\ndef f(attr):\n    return attr\n",
            "import importlib\ndef f(attr):\n    return getattr(importlib, attr)\n",
        ),
    ],
)
def test_ast_signature_detects_every_dependency_or_dynamic_loading_change(
    label: str, before: str, after: str
) -> None:
    sig_a = extract_python_dependency_signature(before.encode("utf-8"), rel_path="core/mod.py")
    sig_b = extract_python_dependency_signature(after.encode("utf-8"), rel_path="core/mod.py")
    assert sig_a != sig_b, f"AST signature failed to detect change: {label}"


def test_ast_signature_raises_on_syntax_error() -> None:
    with pytest.raises(SyntaxError):
        extract_python_dependency_signature(b"def broken(:\n", rel_path="core/broken.py")


@pytest.mark.parametrize(
    "path",
    [
        "pyproject.toml",
        "uv.lock",
        "pytest.ini",
        "setup.py",
        "setup.cfg",
        "conftest.py",
        "tests/conftest.py",
        "tests/nested/conftest.py",
        "tests/fixtures/sample.py",
        "tests/scenario_harness/runner.py",
        "tests/helper_not_a_test.py",
        ".github/workflows/lint.yml",
        "scripts/ci_unit_test_lanes.py",
        "scripts/ci_python_tia.py",
        "scripts/fetch_python_tia_runtime_map.py",
        "scripts/build_python_tia_runtime_map.py",
        "storage/alembic/versions/20261209_0001_init.py",
        "storage/alembic/env.py",
        "config/flags.py",
        "config/v2_config.py",
        "core/__init__.py",
        "storage/__init__.py",
        "config/__init__.py",
        "vibe/__init__.py",
        "modules/__init__.py",
        "main.py",
        "storage/alembic.ini",
        "config/defaults.json",
    ],
)
def test_always_fail_closed_non_negotiables_are_invalidators_and_never_ast_exempt(path: str) -> None:
    assert is_runtime_map_global_invalidator(path) is True
    assert is_ast_drift_verifiable_product_module(path) is False


def test_prefork_baseline_module_is_never_ast_exempt() -> None:
    assert is_ast_drift_verifiable_product_module("core/controller.py") is True
    assert (
        is_ast_drift_verifiable_product_module(
            "core/controller.py",
            prefork_baseline=frozenset({"core/controller.py"}),
        )
        is False
    )


def test_fetch_runtime_map_fails_closed_on_add_delete_rename_mode_change_syntax_error_and_pr_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    write(repo, "core/__init__.py", "")
    write(repo, "core/controller.py", "LIMIT = 10\ndef run():\n    return LIMIT\n")
    write(repo, "core/leaf.py", "VAL = 1\n")
    write(repo, "storage/__init__.py", "")
    write(repo, "storage/migrations.py", "TIMEOUT = 5\n")
    write(repo, "storage/alembic/env.py", "ENV = 1\n")
    write(repo, "tests/test_leaf.py", "from core.leaf import VAL\ndef test_leaf():\n    assert VAL == 1\n")
    c1 = commit(repo)

    default_branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    payload = _make_runtime_map(
        ["tests/test_leaf.py"],
        {
            "core/leaf.py": ["tests/test_leaf.py"],
            "storage/migrations.py": ["tests/test_leaf.py"],
        },
        unbounded=["core/controller.py"],
        source_commit=c1,
    )
    _stub_gh_api(monkeypatch, head_sha=c1, payload=payload)
    out_path = tmp_path / "runtime-map.json"
    env = {"GH_TOKEN": "test-token"}

    def _run_on_branch(branch: str, mutator, *, as_pr_touching: str | None = None) -> tuple[bool, str]:
        git(repo, "checkout", "-q", "-B", branch, c1)
        mutator()
        c_base = commit(repo)
        if as_pr_touching is not None:
            git(repo, "checkout", "-q", "-B", f"{branch}-pr", c1)
            write(repo, as_pr_touching, "# pr edit\nTIMEOUT = 99\n")
            pr_head = commit(repo)
            git(repo, "checkout", "-q", branch)
            git(
                repo,
                "-c", "user.name=Test",
                "-c", "user.email=test@example.invalid",
                "merge", "--no-ff", "-X", "theirs", "-qm", "PR merge", pr_head,
            )
            base_arg = c_base
        else:
            base_arg = c_base
        return fetch_tia_map.fetch_runtime_map(
            repo="avibe-bot/avibe",
            base_sha=base_arg,
            out_path=out_path,
            repo_root=repo,
            env=env,
        )

    # 1a. Comment/formatting-only edit to unbounded core/controller.py (exact normalized AST)
    #     + value-only edit to bounded storage/migrations.py (identical dependency signature) -> ACCEPTED!
    ok_clean, msg_clean = _run_on_branch(
        "case-clean",
        lambda: (
            write(repo, "core/controller.py", "# formatting comment\nLIMIT = 10\ndef run():\n    return LIMIT\n"),
            write(repo, "storage/migrations.py", "TIMEOUT = 15\n"),
        ),
    )
    assert ok_clean is True, msg_clean
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["fetch_context"]["ast_drift_guard_version"] == AST_DRIFT_GUARD_VERSION
    assert written["fetch_context"]["ast_exact_drifted_files"] == ["core/controller.py"]
    assert written["fetch_context"]["ast_verified_drifted_files"] == ["storage/migrations.py"]

    # 1b. Executable logic edit to unbounded core/controller.py -> REJECTED!
    ok_unb_exec, msg_unb_exec = _run_on_branch(
        "case-unbounded-exec",
        lambda: write(repo, "core/controller.py", "LIMIT = 20\ndef run():\n    return LIMIT + 1\n"),
    )
    assert ok_unb_exec is False
    assert "executable AST changed" in msg_unb_exec

    # 1c. Import-edge edit to bounded storage/migrations.py -> REJECTED!
    ok_imp, msg_imp = _run_on_branch(
        "case-bounded-imp",
        lambda: write(repo, "storage/migrations.py", "import core.leaf\nTIMEOUT = 15\n"),
    )
    assert ok_imp is False
    assert "AST dependency signature changed" in msg_imp

    # 2. Always-fail-closed alembic env.py -> REJECTED even with value-only edit!
    ok_alembic, msg_alembic = _run_on_branch(
        "case-alembic",
        lambda: write(repo, "storage/alembic/env.py", "ENV = 2\n"),
    )
    assert ok_alembic is False
    assert "storage/alembic/env.py" in msg_alembic

    # 3. Added product .py file -> REJECTED!
    ok_add, msg_add = _run_on_branch(
        "case-add",
        lambda: write(repo, "core/newly_added.py", "Z = 1\n"),
    )
    assert ok_add is False
    assert "core/newly_added.py" in msg_add

    # 4. Deleted product .py file -> REJECTED!
    ok_del, msg_del = _run_on_branch(
        "case-del",
        lambda: (repo / "core/leaf.py").unlink(),
    )
    assert ok_del is False
    assert "core/leaf.py" in msg_del

    # 5. Renamed product .py file (emitted as D+A) -> REJECTED!
    def _rename() -> None:
        (repo / "core/leaf.py").rename(repo / "core/leaf_renamed.py")

    ok_ren, msg_ren = _run_on_branch("case-rename", _rename)
    assert ok_ren is False
    assert "core/leaf" in msg_ren

    # 6. Mode change (100644 -> 100755) on product module -> REJECTED!
    def _chmod() -> None:
        os.chmod(repo / "core/controller.py", 0o755)

    ok_mode, msg_mode = _run_on_branch("case-mode", _chmod)
    assert ok_mode is False
    assert "mode changed" in msg_mode

    # 7. SyntaxError at base_sha -> REJECTED!
    ok_syn, msg_syn = _run_on_branch(
        "case-syntax",
        lambda: write(repo, "core/controller.py", "def broken(:\n"),
    )
    assert ok_syn is False
    assert "AST parse failed" in msg_syn

    # 8. File ALSO modified by the PR itself -> REJECTED!
    ok_pr, msg_pr = _run_on_branch(
        "case-pr-overlap",
        lambda: write(repo, "storage/migrations.py", "TIMEOUT = 30\n"),
        as_pr_touching="storage/migrations.py",
    )
    assert ok_pr is False
    assert "also modified by PR" in msg_pr

    git(repo, "checkout", "-q", default_branch)


def test_end_to_end_fetch_and_select_unit_tests_with_ast_verified_drift_and_lazy_reachability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: AST-verified global invalidator drift unlocks 1-shard TIA while preserving drifted-caller soundness."""
    repo = make_repo(tmp_path / "repo")
    write(repo, "core/__init__.py", "")
    write(repo, "storage/__init__.py", "")
    write(repo, "core/bounded_leaf.py", "VAL = 1\n")
    write(repo, "core/hub_fanout.py", "from core.bounded_leaf import VAL\n")
    write(repo, "core/unrelated_controller.py", "LIMIT = 10\n")
    write(
        repo,
        "storage/lazy_caller.py",
        "ENABLED = False\n"
        "def helper():\n"
        "    if not ENABLED:\n"
        "        return 0\n"
        "    from core.bounded_leaf import VAL\n"
        "    return VAL\n",
    )
    write(repo, "tests/test_runtime_hit.py", "def test_dyn():\n    assert True\n")
    write(repo, "tests/test_lazy_caller.py", "def test_caller():\n    assert True\n")
    measured = ["tests/test_runtime_hit.py", "tests/test_lazy_caller.py"]
    for idx in range(MAX_SELECTED_FILES + 5):
        rel = f"tests/test_hub_{idx:03d}.py"
        write(repo, rel, "from core.hub_fanout import VAL\ndef test_h():\n    assert VAL\n")
        measured.append(rel)
    c1 = commit(repo)

    # Master advances with:
    # 1. Comment/formatting-only edit to unbounded core/hub_fanout.py (identical normalized AST!)
    # 2. Bounded storage/lazy_caller.py (global invalidator via storage/ prefix) flipping ENABLED=False -> True
    #    before an existing lazy import of core/bounded_leaf.py (Codex P1 regression).
    write(repo, "core/hub_fanout.py", "# reformatted hub\nfrom core.bounded_leaf import VAL\n")
    write(
        repo,
        "storage/lazy_caller.py",
        "ENABLED = True\n"
        "def helper():\n"
        "    if not ENABLED:\n"
        "        return 0\n"
        "    from core.bounded_leaf import VAL\n"
        "    return VAL\n",
    )
    commit(repo)

    # Synthetic PR modifies core/bounded_leaf.py (which statically fans out through core/hub_fanout.py to >80 tests).
    event, merge_sha = synthetic_pr(repo, lambda r: write(r, "core/bounded_leaf.py", "VAL = 2\n"))
    base_sha = event["pull_request"]["base"]["sha"]

    payload = _make_runtime_map(
        measured,
        {
            "core/bounded_leaf.py": ["tests/test_runtime_hit.py"],
            "storage/lazy_caller.py": ["tests/test_lazy_caller.py"],
        },
        unbounded=["core/hub_fanout.py", "core/unrelated_controller.py"],
        source_commit=c1,
    )
    _stub_gh_api(monkeypatch, head_sha=c1, payload=payload)
    out_path = tmp_path / "runtime-map.json"

    ok, msg = fetch_tia_map.fetch_runtime_map(
        repo="avibe-bot/avibe",
        base_sha=base_sha,
        out_path=out_path,
        repo_root=repo,
        env={"GH_TOKEN": "test-token"},
    )
    assert ok is True, msg
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["fetch_context"]["ast_exact_drifted_files"] == ["core/hub_fanout.py"]
    assert written["fetch_context"]["ast_verified_drifted_files"] == ["storage/lazy_caller.py"]

    # Run ci_scope.py end-to-end with the fetched runtime map!
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps(event), encoding="utf-8")
    gh_out = tmp_path / "gh_out"
    res = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_scope.py"), "--python-tia-runtime-map", str(out_path)],
        cwd=repo,
        env={
            **os.environ,
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF": "refs/pull/77/merge",
            "GITHUB_EVENT_PATH": str(event_file),
            "GITHUB_SHA": merge_sha,
            "GITHUB_OUTPUT": str(gh_out),
            "FAST_PR_ENABLED": "true",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    outputs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert outputs["unit_tia_mode"] == "selected", res.stdout
    assert json.loads(outputs["unit_shards"]) == [0]
    # Codex P1 regression: storage/lazy_caller.py stays in drifted_non_test_py so its
    # runtime tests (test_lazy_caller.py) are unioned alongside test_runtime_hit.py!
    assert json.loads(outputs["unit_tia_files"]) == [
        "tests/test_lazy_caller.py",
        "tests/test_runtime_hit.py",
    ]
    assert f"[runtime-map:{c1[:12]}]" in res.stdout

    # Forging an UNBOUNDED module into ast_verified_drifted_files (instead of exact AST)
    # is rejected by select_unit_tests!
    unbounded_forged_map = {
        **written,
        "fetch_context": {
            **written["fetch_context"],
            "drifted_files": ["core/hub_fanout.py"],
            "ast_exact_drifted_files": [],
            "ast_verified_drifted_files": ["core/hub_fanout.py"],
        },
    }
    full_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=scope_of([("M", "100644", "100644", "core/bounded_leaf.py")], True),
        repo_root=repo,
        runtime_map=unbounded_forged_map,
        expected_base_sha=base_sha,
        require_verified_fetch=True,
    )
    assert full_plan.mode == "full"
    assert "unbounded/unobserved path in ast_verified_drifted_files" in full_plan.reason


def test_consumer_reachability_invalidation_propagates_through_unchanged_callers_and_config_is_always_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex Round 2 P1 regression: config/ is always fail-closed, and drifted product flags propagate to unchanged consumers."""
    repo = make_repo(tmp_path / "repo")
    write(repo, "config/__init__.py", "")
    write(repo, "config/flags.py", "ENABLED = False\n")
    write(repo, "core/__init__.py", "")
    write(repo, "storage/__init__.py", "")
    write(repo, "storage/flags.py", "ENABLED = False\n")
    write(repo, "core/bounded_leaf.py", "VAL = 1\n")
    write(repo, "core/hub_fanout.py", "from core.bounded_leaf import VAL\n")
    write(
        repo,
        "core/unchanged_caller.py",
        "from storage.flags import ENABLED\n"
        "def run():\n"
        "    if not ENABLED:\n"
        "        return 0\n"
        "    from core.bounded_leaf import VAL\n"
        "    return VAL\n",
    )
    write(
        repo,
        "core/unchanged_mid.py",
        "def load_leaf():\n"
        "    from core.bounded_leaf import VAL\n"
        "    return VAL\n",
    )
    write(repo, "tests/test_direct_leaf.py", "def test_direct():\n    assert True\n")
    write(repo, "tests/test_unchanged_caller.py", "def test_caller():\n    assert True\n")
    write(
        repo,
        "tests/test_direct_flag_test.py",
        "from storage.flags import ENABLED\n"
        "from core.unchanged_mid import load_leaf\n"
        "def test_flag():\n"
        "    assert (load_leaf() if ENABLED else 0) >= 0\n",
    )
    measured = [
        "tests/test_direct_leaf.py",
        "tests/test_unchanged_caller.py",
        "tests/test_direct_flag_test.py",
    ]
    for idx in range(MAX_SELECTED_FILES + 5):
        rel = f"tests/test_hub_{idx:03d}.py"
        write(repo, rel, "from core.hub_fanout import VAL\ndef test_h():\n    assert VAL\n")
        measured.append(rel)
    c1 = commit(repo)

    payload = _make_runtime_map(
        measured,
        {
            "core/bounded_leaf.py": ["tests/test_direct_leaf.py"],
            "core/unchanged_caller.py": ["tests/test_unchanged_caller.py"],
            "storage/flags.py": ["tests/test_unchanged_caller.py"],
        },
        unbounded=["core/hub_fanout.py"],
        source_commit=c1,
    )
    _stub_gh_api(monkeypatch, head_sha=c1, payload=payload)
    out_path = tmp_path / "runtime-map.json"
    env = {"GH_TOKEN": "test-token"}

    # 1. Drifted config/flags.py is ALWAYS fail-closed at fetch time (never AST-exempted).
    git(repo, "checkout", "-q", "-B", "drift-config", c1)
    write(repo, "config/flags.py", "ENABLED = True\n")
    c_cfg = commit(repo)
    ok_cfg, msg_cfg = fetch_tia_map.fetch_runtime_map(
        repo="avibe-bot/avibe",
        base_sha=c_cfg,
        out_path=out_path,
        repo_root=repo,
        env=env,
    )
    assert ok_cfg is False
    assert "config/flags.py" in msg_cfg

    # 2. Drifted storage/flags.py (identical AST signature) propagates reachability
    #    invalidation through UNCHANGED core/unchanged_caller.py AND tests/test_direct_flag_test.py!
    git(repo, "checkout", "-q", "-B", "drift-storage-flags", c1)
    write(repo, "storage/flags.py", "ENABLED = True\n")
    c_sf = commit(repo)
    ok_sf, msg_sf = fetch_tia_map.fetch_runtime_map(
        repo="avibe-bot/avibe",
        base_sha=c_sf,
        out_path=out_path,
        repo_root=repo,
        env=env,
    )
    assert ok_sf is True, msg_sf
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["fetch_context"]["ast_verified_drifted_files"] == ["storage/flags.py"]

    leaf_scope = scope_of([("M", "100644", "100644", "core/bounded_leaf.py")], True)
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=leaf_scope,
        repo_root=repo,
        runtime_map=written,
        expected_base_sha=c_sf,
        require_verified_fetch=True,
    )
    assert plan.mode == "selected", plan.reason
    assert set(plan.selected_files) == {
        "tests/test_direct_flag_test.py",
        "tests/test_direct_leaf.py",
        "tests/test_unchanged_caller.py",
    }

    # 3. If the unchanged consumer (core/unchanged_caller.py) is UNBOUNDED,
    #    reachability propagation fails closed to full!
    unbounded_consumer_map = _make_runtime_map(
        measured,
        {
            "core/bounded_leaf.py": ["tests/test_direct_leaf.py"],
            "storage/flags.py": ["tests/test_unchanged_caller.py"],
        },
        unbounded=["core/hub_fanout.py", "core/unchanged_caller.py"],
        source_commit=c1,
        fetch_context=written["fetch_context"],
    )
    full_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=leaf_scope,
        repo_root=repo,
        runtime_map=unbounded_consumer_map,
        expected_base_sha=c_sf,
        require_verified_fetch=True,
    )
    assert full_plan.mode == "full"
    assert "dependent core/unchanged_caller.py of core/bounded_leaf.py is unbounded" in full_plan.reason


def test_bounded_ast_verified_module_unions_runtime_only_computed_dynamic_import_consumers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex Round 3 P1 regression: runtime-only consumers via computed dynamic imports stay covered."""
    repo = make_repo(tmp_path / "repo")
    write(repo, "core/__init__.py", "")
    write(repo, "storage/__init__.py", "")
    write(repo, "storage/flags.py", "ENABLED = False\n")
    write(repo, "core/bounded_leaf.py", "VALUE = 1\n")
    write(repo, "core/hub_fanout.py", "from core.bounded_leaf import VALUE\n")
    # Unchanged caller loads storage.flags via computed string concat (no static graph edge!).
    write(
        repo,
        "core/dynamic_caller.py",
        "import importlib\n"
        "def run():\n"
        "    flags = importlib.import_module('storage.' + 'flags')\n"
        "    if not flags.ENABLED:\n"
        "        return 0\n"
        "    from core.bounded_leaf import VALUE\n"
        "    return VALUE\n",
    )
    write(repo, "tests/test_direct_leaf.py", "def test_direct():\n    assert True\n")
    write(repo, "tests/test_dynamic_caller.py", "def test_dyn_caller():\n    assert True\n")
    measured = ["tests/test_direct_leaf.py", "tests/test_dynamic_caller.py"]
    for idx in range(MAX_SELECTED_FILES + 5):
        rel = f"tests/test_hub_{idx:03d}.py"
        write(repo, rel, "from core.hub_fanout import VALUE\ndef test_h():\n    assert VALUE\n")
        measured.append(rel)
    c1 = commit(repo)

    # Master flips ENABLED = False -> True in bounded storage/flags.py (identical AST dependency signature).
    write(repo, "storage/flags.py", "ENABLED = True\n")
    c2 = commit(repo)

    # At c1, test_dynamic_caller.py loaded storage/flags.py (captured by runtime telemetry),
    # NOT core/bounded_leaf.py (since ENABLED was False).
    payload = _make_runtime_map(
        measured,
        {
            "core/bounded_leaf.py": ["tests/test_direct_leaf.py"],
            "storage/flags.py": ["tests/test_dynamic_caller.py"],
        },
        unbounded=["core/hub_fanout.py"],
        source_commit=c1,
    )
    _stub_gh_api(monkeypatch, head_sha=c1, payload=payload)
    out_path = tmp_path / "runtime-map.json"

    ok, msg = fetch_tia_map.fetch_runtime_map(
        repo="avibe-bot/avibe",
        base_sha=c2,
        out_path=out_path,
        repo_root=repo,
        env={"GH_TOKEN": "test-token"},
    )
    assert ok is True, msg
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["fetch_context"]["ast_verified_drifted_files"] == ["storage/flags.py"]
    assert written["fetch_context"]["ast_exact_drifted_files"] == []

    # Subsequent PR editing core/bounded_leaf.py MUST select BOTH direct and runtime-only caller tests!
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=scope_of([("M", "100644", "100644", "core/bounded_leaf.py")], True),
        repo_root=repo,
        runtime_map=written,
        expected_base_sha=c2,
        require_verified_fetch=True,
    )
    assert plan.mode == "selected", plan.reason
    assert set(plan.selected_files) == {
        "tests/test_direct_leaf.py",
        "tests/test_dynamic_caller.py",
    }

    # Even when the PR's changed leaf module ALSO drifted on master (triggering the
    # per-module `prod in drifted_set` fallback `continue`), ast_verified_bounded_tests
    # MUST still be unioned so the dynamic caller test is never dropped.
    write(repo, "core/bounded_leaf.py", "VALUE = 2\n")
    c3 = commit(repo)
    ok_both, msg_both = fetch_tia_map.fetch_runtime_map(
        repo="avibe-bot/avibe",
        base_sha=c3,
        out_path=out_path,
        repo_root=repo,
        env={"GH_TOKEN": "test-token"},
    )
    assert ok_both is True, msg_both
    written_both = json.loads(out_path.read_text(encoding="utf-8"))
    # Remove core/hub_fanout.py so static fallback stays bounded and we can assert exact selection.
    (repo / "core/hub_fanout.py").unlink()
    for idx in range(MAX_SELECTED_FILES + 5):
        (repo / f"tests/test_hub_{idx:03d}.py").unlink()
    drifted_leaf_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=scope_of([("M", "100644", "100644", "core/bounded_leaf.py")], True),
        repo_root=repo,
        runtime_map=written_both,
        expected_base_sha=c3,
        require_verified_fetch=True,
    )
    assert drifted_leaf_plan.mode == "selected", drifted_leaf_plan.reason
    assert set(drifted_leaf_plan.selected_files) == {
        "tests/test_direct_leaf.py",
        "tests/test_dynamic_caller.py",
    }


def test_select_unit_tests_rejects_forged_ast_verified_fetch_context(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    write(repo, "core/__init__.py", "")
    write(repo, "core/leaf.py", "VAL = 1\n")
    write(repo, "core/hub.py", "from core.leaf import VAL\n")
    write(repo, "tests/test_hit.py", "def test_ok():\n    assert True\n")
    for idx in range(MAX_SELECTED_FILES + 5):
        write(repo, f"tests/test_hub_{idx:03d}.py", "from core.hub import VAL\ndef test_h():\n    assert VAL\n")
    discovered = sorted(p.relative_to(repo).as_posix() for p in discover_unit_test_files(repo / "tests"))
    base_sha = "b" * 40
    scope = scope_of([("M", "100644", "100644", "core/leaf.py")], True)

    def _run_with_ctx(ctx: dict) -> str:
        rt = _make_runtime_map(
            discovered,
            {"core/leaf.py": ["tests/test_hit.py"]},
            unbounded=["core/hub.py"],
            source_commit="a" * 40,
            fetch_context=ctx,
        )
        plan = select_unit_tests(
            mode="PR",
            portfolio=True,
            unit_job_route="run",
            scope=scope,
            repo_root=repo,
            runtime_map=rt,
            expected_base_sha=base_sha,
            require_verified_fetch=True,
        )
        assert plan.mode == "full"
        return plan.reason

    # 1. Missing ast_drift_guard_version when ast_exact_drifted_files is non-empty -> rejected.
    reason = _run_with_ctx({
        "verified": True,
        "effective_base_sha": base_sha,
        "drifted_files": ["core/hub.py"],
        "ast_exact_drifted_files": ["core/hub.py"],
    })
    assert "ast_drift_guard_version" in reason

    # 2. Entry not in drifted_files -> rejected.
    reason = _run_with_ctx({
        "verified": True,
        "effective_base_sha": base_sha,
        "drifted_files": ["core/hub.py"],
        "ast_drift_guard_version": AST_DRIFT_GUARD_VERSION,
        "ast_exact_drifted_files": ["core/other.py"],
    })
    assert "not in drifted_files" in reason

    # 3. Always-fail-closed path forged into ast_verified_drifted_files -> rejected.
    reason = _run_with_ctx({
        "verified": True,
        "effective_base_sha": base_sha,
        "drifted_files": ["tests/conftest.py"],
        "ast_drift_guard_version": AST_DRIFT_GUARD_VERSION,
        "ast_verified_drifted_files": ["tests/conftest.py"],
    })
    assert "non-exempt path" in reason

    # 3b. Unbounded module forged into ast_verified_drifted_files -> rejected.
    reason = _run_with_ctx({
        "verified": True,
        "effective_base_sha": base_sha,
        "drifted_files": ["core/hub.py"],
        "ast_drift_guard_version": AST_DRIFT_GUARD_VERSION,
        "ast_verified_drifted_files": ["core/hub.py"],
    })
    assert "unbounded/unobserved path" in reason

    # 4. File also modified by PR itself (core/leaf.py) is stripped from ast_verified_set and stays in drifted_set.
    rt_self = _make_runtime_map(
        discovered,
        {"core/leaf.py": ["tests/test_hit.py"]},
        unbounded=["core/hub.py"],
        source_commit="a" * 40,
        fetch_context={
            "verified": True,
            "effective_base_sha": base_sha,
            "drifted_files": ["core/leaf.py"],
            "ast_drift_guard_version": AST_DRIFT_GUARD_VERSION,
            "ast_verified_drifted_files": ["core/leaf.py"],
        },
    )
    self_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=scope,
        repo_root=repo,
        runtime_map=rt_self,
        expected_base_sha=base_sha,
        require_verified_fetch=True,
    )
    assert self_plan.mode == "full"
