"""Soundness, fail-closed, gate-integrity, and telemetry tests for Python CI TIA."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

import pytest
import yaml

from scripts import fetch_python_tia_runtime_map as fetch_tia_map
from scripts.ci_docs_only import full, scope_of
from scripts.ci_fast_pr import LINUX, verify
from scripts.ci_python_tia import (
    MAX_SELECTED_FILES,
    MAX_SELECTED_WEIGHT_SECONDS,
    MAX_UNMEASURED_TESTS,
    PRODUCT_TREE_GUARD_TESTS,
    SCENARIO_CITATION_TEST,
    SQLITE_SESSIONS_STORE_TEST,
    TESTS_TREE_GUARD_TESTS,
    build_reverse_dependency_graph,
    select_ios_contract_tests,
    select_unit_tests,
)
from scripts.ci_scope import unit_python_versions, unit_shards, validate_unit_matrix
from scripts.ci_unit_test_shards import discover_unit_test_files, main as shards_main

ROOT = Path(__file__).resolve().parents[1]


def _scope(*paths: str, status: str = "M", routable: bool = True):
    old_mode = "000000" if status == "A" else "100644"
    new_mode = "000000" if status == "D" else "100644"
    return scope_of([(status, old_mode, new_mode, p) for p in paths], routable)


def _write(root: Path, rel: str, content: str = "") -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _make_mini_repo(tmp_path: Path) -> Path:
    """Create a minimal repo layout with imports, relative imports, and literal refs."""
    _write(tmp_path, "core/__init__.py", "")
    _write(tmp_path, "core/leaf_helper.py", "VALUE = 42\n")
    _write(tmp_path, "core/leaf_consumer.py", "from .leaf_helper import VALUE\n")
    _write(tmp_path, "core/literal_target.py", "FLAG = True\n")
    _write(tmp_path, "core/sessions_touch.py", "SQL = 'UPDATE agent_sessions SET x = 1'\n")
    _write(tmp_path, "core/unrelated.py", "OTHER = 1\n")
    _write(tmp_path, "ios/Avibe/NavigationPolicy.swift", "// swift\n")
    _write(tmp_path, "tests/__init__.py", "")
    _write(tmp_path, "tests/test_leaf.py", "from core.leaf_consumer import VALUE\ndef test_val():\n    assert VALUE == 42\n")
    _write(
        tmp_path,
        "tests/test_literal.py",
        "import importlib\ndef test_lit():\n    assert importlib.import_module('core.literal_target').FLAG\n",
    )
    _write(tmp_path, "tests/test_unrelated.py", "def test_ok():\n    assert True\n")
    _write(tmp_path, "tests/test_ios_contract.py", "def test_ios():\n    assert 'ios/Avibe/NavigationPolicy.swift'\n")
    _write(tmp_path, "tests/test_ci_docs_only.py", "def test_guard():\n    assert True\n")
    _write(tmp_path, "tests/test_ci_scope.py", "def test_guard():\n    assert True\n")
    _write(tmp_path, "tests/test_ci_tmpfs_tmpdir.py", "def test_guard():\n    assert True\n")
    _write(tmp_path, "tests/test_device_import_integrity.py", "def test_guard():\n    assert True\n")
    _write(tmp_path, "tests/test_sqlite_sessions_store.py", "def test_guard():\n    assert True\n")
    _write(tmp_path, "tests/scenarios/test_catalog_citations.py", "def test_cite():\n    assert True\n")
    _write(
        tmp_path,
        "tests/scenarios/demo/catalog.yaml",
        "scenarios:\n  - id: S1\n    test: tests/test_cited.py::test_s1\n",
    )
    _write(tmp_path, "tests/test_cited.py", "def test_s1():\n    assert True\n")
    return tmp_path


@pytest.mark.parametrize("mode", ["MASTER_FULL", "MG_THIN"])
def test_non_pr_modes_never_use_tia(tmp_path: Path, mode: str) -> None:
    repo = _make_mini_repo(tmp_path)
    plan = select_unit_tests(
        mode=mode,
        portfolio=True,
        unit_job_route="run",
        scope=_scope("tests/test_unrelated.py"),
        repo_root=repo,
    )
    assert plan.mode == "full"
    assert plan.selected_files == ()


def test_added_revision_runs_installed_predecessor_classification():
    from scripts.ci_fast_pr import selected

    scope = _scope('storage/alembic/versions/20991231_9999_future.py', status='A')
    assert 'unit-test-shards' in selected(scope)[1]
    plan = select_unit_tests(mode='PR', portfolio=True, unit_job_route='run', scope=scope, repo_root=ROOT)
    assert plan.mode == 'full'
    assert ROOT / 'tests/test_sqlite_predecessor_contract.py' in discover_unit_test_files(ROOT / 'tests')


def test_pr_without_fast_pr_enabled_never_uses_tia(tmp_path: Path) -> None:
    repo = _make_mini_repo(tmp_path)
    plan = select_unit_tests(
        mode="PR",
        portfolio=False,
        unit_job_route="run",
        scope=_scope("tests/test_unrelated.py"),
        repo_root=repo,
    )
    assert plan.mode == "full"


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/lint.yml",
        "scripts/ci_scope.py",
        "pyproject.toml",
        "uv.lock",
        "main.py",
        "config/v2_config.py",
        "storage/db.py",
        "skills/use-avibe/SKILL.md",
        "npm/bin/vibe.js",
        "patches/model-hub-engine-channel.json",
        "tests/conftest.py",
        "tests/fixtures/sample.json",
        "tests/hang_guard.py",
        "tests/network_guard.py",
        "tests/process_reaper.py",
        "tests/fake_pid_helpers.py",
        "tests/ui_server_test_helpers.py",
        "tests/cli_control_support.py",
        "tests/_fast_sqlite_fixture.py",
        "tests/helper_not_a_test.py",
        "tests/scenarios/demo/catalog.yaml",
        "tests/e2e/test_install.py",
        "core/__init__.py",
        "core/auth.py",
        "core/vault_client.py",
        "core/private_fs.py",
        "core/device_channel.py",
        "core/controller.py",
        "vibe/authorization.py",
        "vibe/permissions.py",
        "vibe/remote_access.py",
        "vibe/binding_admission.py",
        "vibe/device_metadata.py",
        "vibe/upgrade.py",
        "vibe/runtime.py",
        "vibe/restart_supervisor.py",
        "vibe/ui_server.py",
        "vibe/data/schema.json",
        "ui/package.json",
        "ui/package-lock.json",
        "ui/vite.config.ts",
        "ui/tsconfig.app.json",
        "ui/e2e/main-flow/smoke.spec.ts",
        "ui/index.html",
        "ui/public/push-sw.js",
        "ui/scripts/designKitGuard.test.mjs",
        "ui/src/index.css",
        "ui/src/lib/nativeVoiceHold.ts",
        "ui/src/lib/useNativeHost.ts",
        "ui/src/i18n/desktop/en.json",
        "ui/src/desktop/bootstrapView.ts",
        "ui/src/lib/desktopShell.ts",
        "ui/src/lib/applicationRoutes.ts",
        "ui/src/pet/petBridge.ts",
        "ui/src/helper.py",
        "desktop/src-tauri/src/lib.rs",
        "assets/logo.png",
        "docs/plans/some-plan.md",
        "docs/CLI.md",
        "unknown_root/foo.py",
    ],
)
def test_protected_shared_security_and_non_eligible_paths_fail_closed_to_full(
    tmp_path: Path, path: str
) -> None:
    repo = _make_mini_repo(tmp_path)
    _write(repo, path, "# content\n")
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope(path),
        repo_root=repo,
    )
    assert plan.mode == "full", (path, plan)


def test_unroutable_malformed_symlink_and_non_portable_scopes_fail_closed(tmp_path: Path) -> None:
    repo = _make_mini_repo(tmp_path)
    for bad_scope in (
        None,
        full("classification unavailable", True),
        _scope("tests/test_unrelated.py", routable=False),
        scope_of([("A", "000000", "100644", "tests/test_aux.py")], True)._replace(
            platform_reason='added name "tests/aux.py" is not portable'
        ),
        scope_of([("M", "100644", "100644", "../escape.py")], True),
    ):
        plan = select_unit_tests(
            mode="PR",
            portfolio=True,
            unit_job_route="run",
            scope=bad_scope,
            repo_root=repo,
        )
        assert plan.mode == "full"

    link = repo / "tests" / "test_link.py"
    link.symlink_to(repo / "tests" / "test_unrelated.py")
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("tests/test_link.py"),
        repo_root=repo,
    )
    assert plan.mode == "full"


def test_deleted_file_fail_closed_rules(tmp_path: Path) -> None:
    repo = _make_mini_repo(tmp_path)

    # Deleted product .py ALWAYS fails closed.
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/deleted_mod.py", status="D"),
        repo_root=repo,
    )
    assert plan.mode == "full"

    # Deleted ios/ file ALWAYS fails closed.
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ios/Avibe/Removed.swift", status="D"),
        repo_root=repo,
    )
    assert plan.mode == "full"

    # Deleted test file WITH a reverse importer fails closed.
    _write(repo, "tests/test_importer.py", "import tests.test_gone_used\ndef test_x():\n    pass\n")
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("tests/test_gone_used.py", status="D"),
        repo_root=repo,
    )
    assert plan.mode == "full"
    assert "reverse reference" in plan.reason

    # Deleted test file cited in scenario catalog fails closed.
    (repo / "tests/test_cited.py").unlink()
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("tests/test_cited.py", status="D"),
        repo_root=repo,
    )
    assert plan.mode == "full"
    assert "scenario catalog" in plan.reason

    # Deleted test file with 0 reverse references and 0 citations runs tree guard tests.
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("tests/test_orphan_deleted.py", status="D"),
        repo_root=repo,
    )
    assert plan.mode == "selected"
    assert set(TESTS_TREE_GUARD_TESTS) <= set(plan.selected_files)


def test_reverse_closure_captures_relative_imports_literals_and_repo_guards(tmp_path: Path) -> None:
    repo = _make_mini_repo(tmp_path)

    # Leaf product module -> relative importer -> test file + product guards.
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf_helper.py"),
        repo_root=repo,
    )
    assert plan.mode == "selected"
    assert "tests/test_leaf.py" in plan.selected_files
    assert "tests/test_device_import_integrity.py" in plan.selected_files
    assert "tests/test_unrelated.py" not in plan.selected_files

    # String-literal module reference is captured.
    lit_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/literal_target.py"),
        repo_root=repo,
    )
    assert lit_plan.mode == "selected"
    assert "tests/test_literal.py" in lit_plan.selected_files

    # Product module mentioning agent_sessions pulls in test_sqlite_sessions_store.py.
    sess_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/sessions_touch.py"),
        repo_root=repo,
    )
    assert sess_plan.mode == "selected"
    assert SQLITE_SESSIONS_STORE_TEST in sess_plan.selected_files

    # Editing a scenario-cited test file pulls in test_catalog_citations.py + tree guards.
    cited_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("tests/test_cited.py"),
        repo_root=repo,
    )
    assert cited_plan.mode == "selected"
    assert "tests/test_cited.py" in cited_plan.selected_files
    assert SCENARIO_CITATION_TEST in cited_plan.selected_files
    assert set(TESTS_TREE_GUARD_TESTS) <= set(cited_plan.selected_files)

    # Pure ios/ change selects only ios contract tests + test_ci_scope.py.
    ios_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ios/Avibe/NavigationPolicy.swift"),
        repo_root=repo,
    )
    assert ios_plan.mode == "selected"
    assert set(ios_plan.selected_files) == {"tests/test_ios_contract.py", "tests/test_ci_scope.py"}


def test_zero_selection_syntax_error_count_cap_and_weight_cap_fail_closed(tmp_path: Path) -> None:
    # Zero selected files (no matching ios tests in synthetic repo) fails closed.
    empty_ios = tmp_path / "empty_ios"
    _write(empty_ios, "ios/App.swift", "// swift\n")
    _write(empty_ios, "tests/test_plain.py", "def test_ok():\n    pass\n")
    assert (
        select_unit_tests(
            mode="PR",
            portfolio=True,
            unit_job_route="run",
            scope=_scope("ios/App.swift"),
            repo_root=empty_ios,
        ).mode
        == "full"
    )

    # SyntaxError in any repo .py fails closed.
    broken = _make_mini_repo(tmp_path / "broken")
    _write(broken, "core/broken_syntax.py", "def bad(:\n")
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("tests/test_unrelated.py"),
        repo_root=broken,
    )
    assert plan.mode == "full"
    assert "AST dependency graph failed" in plan.reason

    # Weight cap (> MAX_SELECTED_WEIGHT_SECONDS) fails closed.
    heavy = _make_mini_repo(tmp_path / "heavy")
    _write(
        heavy,
        "scripts/ci_unit_shard_weights.json",
        json.dumps({"durations_seconds": {"tests/test_unrelated.py": MAX_SELECTED_WEIGHT_SECONDS + 10.0}}),
    )
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("tests/test_unrelated.py"),
        repo_root=heavy,
    )
    assert plan.mode == "full"
    assert "estimated weight" in plan.reason

    # Count cap (> 80 files) fails closed.
    many = tmp_path / "many"
    _write(many, "core/__init__.py", "")
    _write(many, "core/fanout.py", "X = 1\n")
    for idx in range(MAX_SELECTED_FILES + 5):
        _write(many, f"tests/test_fan_{idx:03d}.py", "from core.fanout import X\ndef test_x():\n    assert X\n")
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/fanout.py"),
        repo_root=many,
    )
    assert plan.mode == "full"
    assert f"> {MAX_SELECTED_FILES}" in plan.reason


def test_real_repo_ios_contract_selection_and_drift_guard() -> None:
    """Every Python unit test referencing ios/ or iOS artifacts is covered by iOS TIA."""
    discovered = [p.relative_to(ROOT).as_posix() for p in discover_unit_test_files(ROOT / "tests")]
    selected = select_ios_contract_tests(ROOT, discovered)
    assert "tests/test_ci_scope.py" in selected
    assert "tests/test_app_licenses.py" in selected
    assert "tests/test_user_copy_unfinished_state.py" in selected
    assert "tests/test_desktop_acceptance_signing.py" in selected

    # Drift guard: no non-selected unit test may reference ios/ paths or Xcode/xcstrings artifacts.
    ios_ref = re.compile(r"(?<![A-Za-z0-9_])ios/|/\s*['\"]ios['\"]|\b(?:from|import)\s+ios(?:\.|\b)|xcstrings|pbxproj|InfoPlist")
    missed = []
    for rel in discovered:
        if rel in selected:
            continue
        text = (ROOT / rel).read_text(encoding="utf-8", errors="ignore")
        if Path(rel).name.startswith("test_ios_") or ios_ref.search(text):
            missed.append(rel)
    assert missed == [], f"Unit tests referencing ios/ missing from TIA iOS selection: {missed}"

    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ios/Avibe/NavigationPolicy.swift"),
        repo_root=ROOT,
    )
    assert plan.mode == "selected", plan.reason
    assert set(plan.selected_files) == selected
    assert len(plan.selected_files) <= MAX_SELECTED_FILES
    assert plan.estimated_weight_seconds <= MAX_SELECTED_WEIGHT_SECONDS


def test_real_repo_tree_scanning_guard_tests_have_no_drift() -> None:
    """Drift guard: every non-e2e unit test walking repo Python trees is registered in TIA guards."""
    discovered = [p.relative_to(ROOT).as_posix() for p in discover_unit_test_files(ROOT / "tests")]
    covered_guards = (
        set(TESTS_TREE_GUARD_TESTS)
        | set(PRODUCT_TREE_GUARD_TESTS)
        | {SQLITE_SESSIONS_STORE_TEST}
    )
    for guard in covered_guards:
        assert (ROOT / guard).is_file(), f"Stale TIA guard test entry: {guard}"

    # Look for tests that walk repo roots for *.py files via rglob/glob/os.walk/git ls-files.
    repo_scan_re = re.compile(
        r"""(?:ROOT|REPO_ROOT|root|repo_root|tests_root|source_root|runtime_root)\s*(?:/[^)]+)?\.r?glob\(\s*['"]\*\.py['"]\s*\)|"""
        r"""git['"],\s*['"]ls-files['"][^\n]*\*\.py"""
    )
    # Tests that scan only tmp_path/fixture/alembic/sub-directory roots whose
    # files are already covered by ALWAYS_FULL_PREFIXES or direct AST closure.
    scoped_allowlist = {
        "tests/test_epoch3_low_space.py",  # scans alembic versions (storage/ -> ALWAYS_FULL)
        "tests/test_migration_release_guard.py",  # scans alembic versions (storage/ -> ALWAYS_FULL)
    }
    unregistered = []
    for rel in discovered:
        if rel in covered_guards or rel in scoped_allowlist:
            continue
        text = (ROOT / rel).read_text(encoding="utf-8", errors="ignore")
        if repo_scan_re.search(text):
            unregistered.append(rel)
    assert unregistered == [], (
        f"Repo-wide Python-tree-scanning test(s) missing from TIA guard tables: {unregistered}"
    )


def test_validate_unit_matrix_and_fast_gate_enforce_tia_invariants() -> None:
    valid_files = json.dumps(["tests/test_a.py", "tests/test_b.py"])
    selected_outputs = {
        "portfolio": "true",
        "dispatch_jobs": json.dumps(dict.fromkeys(LINUX, "run")),
        "unit_shards": json.dumps([0]),
        "unit_total": json.dumps([1]),
        "unit_python": json.dumps(unit_python_versions("PR")),
        "unit_tia_mode": "selected",
        "unit_tia_files": valid_files,
        "ui_browser_targeted_mode": "skip",
        "ui_browser_targeted_specs": "[]",
        "desktop_clippy": "skip",
    }
    assert validate_unit_matrix(selected_outputs, mode="PR", portfolio=True) == []

    needs = {name: {"result": "success"} for name in LINUX}
    needs["ui-browser-targeted"] = {"result": "skipped"}
    needs["desktop-clippy"] = {"result": "skipped"}
    needs["changes"] = {"result": "success", "outputs": selected_outputs}
    verify("fast-gate", needs)

    # Selected TIA is forbidden on MASTER_FULL, MG_THIN, and non-portfolio PRs.
    assert validate_unit_matrix(selected_outputs, mode="MASTER_FULL", portfolio=False)
    assert validate_unit_matrix(selected_outputs, mode="MG_THIN", portfolio=False)
    assert validate_unit_matrix(selected_outputs, mode="PR", portfolio=False)

    # Forged selected mode mutations must all fail.
    for key, bad_val in (
        ("unit_tia_mode", "partial"),
        ("unit_tia_files", ""),
        ("unit_tia_files", "[]"),
        ("unit_tia_files", "not-json"),
        ("unit_tia_files", json.dumps(["tests/test_a.py", "tests/test_a.py"])),
        ("unit_tia_files", json.dumps(["tests/e2e/test_docker.py"])),
        ("unit_tia_files", json.dumps(["core/controller.py"])),
        ("unit_tia_files", json.dumps([f"tests/test_{i}.py" for i in range(MAX_SELECTED_FILES + 1)])),
        ("unit_shards", json.dumps([0, 1])),
        ("unit_total", json.dumps([len(unit_shards(True))])),
    ):
        mutated = {**selected_outputs, key: bad_val}
        assert validate_unit_matrix(mutated, mode="PR", portfolio=True), (key, bad_val)

    # Full mode must reject non-empty unit_tia_files or 1-shard matrix.
    full_outputs = {
        "unit_shards": json.dumps(unit_shards(True)),
        "unit_total": json.dumps([len(unit_shards(True))]),
        "unit_python": json.dumps(["3.12"]),
        "unit_tia_mode": "full",
        "unit_tia_files": valid_files,
    }
    assert any("must be empty" in p for p in validate_unit_matrix(full_outputs, mode="PR", portfolio=True))


def test_ci_unit_test_shards_and_lanes_execute_only_tia_selected_files_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """End-to-end: ci_scope -> 1-shard TIA selected list -> lanes executes ONLY selected files."""
    from tests.test_ci_docs_only import commit, make_repo, synthetic_pr, write

    repo = make_repo(tmp_path / "repo")
    write(repo, "tests/test_selected.py", "def test_ok():\n    assert True\n")
    write(repo, "tests/test_unrelated_sentinel.py", "def test_must_not_run():\n    assert False\n")
    commit(repo)

    event, sha = synthetic_pr(
        repo,
        lambda root: write(root, "tests/test_selected.py", "def test_ok():\n    assert 1 + 1 == 2\n"),
    )
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps(event), encoding="utf-8")
    gh_out = tmp_path / "gh_output"
    env = {
        **os.environ,
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_REF": "refs/pull/42/merge",
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_SHA": sha,
        "GITHUB_OUTPUT": str(gh_out),
        "FAST_PR_ENABLED": "true",
    }
    scope_res = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_scope.py")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert scope_res.returncode == 0, scope_res.stdout + scope_res.stderr
    outputs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert outputs["unit_tia_mode"] == "selected"
    assert json.loads(outputs["unit_shards"]) == [0]
    assert json.loads(outputs["unit_total"]) == [1]
    assert json.loads(outputs["unit_tia_files"]) == ["tests/test_selected.py"]

    # Copy planner/metrics into repo and execute 1-shard 4-lane runner (prefork + subprocess).
    (repo / "scripts").mkdir(exist_ok=True)
    shutil.copyfile(ROOT / "scripts/ci_unit_test_shards.py", repo / "scripts/ci_unit_test_shards.py")
    shutil.copyfile(ROOT / "scripts/ci_pytest_metrics.py", repo / "scripts/ci_pytest_metrics.py")
    for mode_env in (
        {"CI_UNIT_TEST_PREFORK": "1"},
        {"CI_UNIT_TEST_NO_PREFORK": "1"},
    ):
        run_env = {
            **os.environ,
            "PYTHON": sys.executable,
            "CI_UNIT_TEST_SELECTED_FILES": outputs["unit_tia_files"],
            "CI_TEST_FILE_TIMEOUT_SECONDS": "15",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": "",
            **mode_env,
        }
        lane_res = subprocess.run(
            [sys.executable, str(ROOT / "scripts/ci_unit_test_lanes.py"), "0", "1", "4"],
            cwd=repo,
            env=run_env,
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert lane_res.returncode == 0, lane_res.stdout + lane_res.stderr
        assert "tests/test_selected.py" in lane_res.stdout
        assert "test_unrelated_sentinel.py" not in lane_res.stdout

    # Planner rejects malformed, empty, duplicate, or unknown selected lists.
    monkeypatch.chdir(repo)
    for bad in ("not-json", "[]", json.dumps(["tests/test_missing.py"]), json.dumps(["tests/test_selected.py", "tests/test_selected.py"])):
        monkeypatch.setenv("CI_UNIT_TEST_SELECTED_FILES", bad)
        assert shards_main(["0", "1"]) == 2
        assert "Invalid CI_UNIT_TEST_SELECTED_FILES" in capsys.readouterr().err


def test_ci_pytest_metrics_records_loaded_repo_modules_only_when_opted_in(tmp_path: Path) -> None:
    """Zero-overhead sys.modules telemetry is emitted only when CI_TEST_METRICS_MODULES=1."""
    from tests.test_ci_python_runtime_telemetry import _create_isolated_venv, _telemetry_pth_files

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "core").mkdir()
    (repo / "scripts").mkdir()
    (repo / "core" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "core" / "sample_telemetry_mod.py").write_text("X = 7\n", encoding="utf-8")
    (repo / "tests" / "test_telemetry.py").write_text(
        "import os\nfrom core.sample_telemetry_mod import X\n"
        "def test_mod(tmp_path):\n    os.chdir(tmp_path)\n    assert X == 7\n",
        encoding="utf-8",
    )
    shutil.copyfile(ROOT / "scripts/ci_unit_test_shards.py", repo / "scripts/ci_unit_test_shards.py")
    shutil.copyfile(ROOT / "scripts/ci_pytest_metrics.py", repo / "scripts/ci_pytest_metrics.py")
    venv_python, venv_site = _create_isolated_venv(tmp_path)
    host_before_pth = _telemetry_pth_files()

    def _run(opt_in: str) -> dict:
        env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in {
                "PYTHONPATH",
                "PYTHONHOME",
                "VIRTUAL_ENV",
                "CI_TEST_METRICS_FILE",
                "AVIBE_CI_CHILD_MODULES_DIR",
                "AVIBE_CI_REPO_ROOT",
                "CI_UNIT_TEST_SELECTED_FILES",
            }
        }
        env.update(
            {
                "PYTHON": str(venv_python),
                "CI_UNIT_TEST_PREFORK": "1",
                "CI_TEST_FILE_TIMEOUT_SECONDS": "15",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "PYTEST_ADDOPTS": "",
                "CI_TEST_METRICS_MODULES": opt_in,
            }
        )
        res = subprocess.run(
            [str(venv_python), str(ROOT / "scripts/ci_unit_test_lanes.py"), "0", "1", "1"],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res.returncode == 0, res.stdout + res.stderr
        assert _telemetry_pth_files([venv_site]) == set()
        assert _telemetry_pth_files() == host_before_pth
        records = [
            json.loads(line.removeprefix("CI_TEST_METRICS "))
            for line in res.stderr.splitlines()
            if line.startswith("CI_TEST_METRICS ")
        ]
        assert len(records) == 1
        return records[0]

    default_record = _run("")
    assert "loaded_repo_modules" not in default_record

    master_record = _run("1")
    loaded = master_record["loaded_repo_modules"]
    assert isinstance(loaded, list)
    assert loaded == sorted(set(loaded))
    assert "core/sample_telemetry_mod.py" in loaded
    assert "tests/test_telemetry.py" in loaded
    assert all(path.endswith(".py") and not path.startswith("tests/e2e/") and ".venv" not in path for path in loaded)


def test_lint_workflow_wires_tia_outputs_and_master_only_module_telemetry() -> None:
    wf = yaml.safe_load((ROOT / ".github/workflows/lint.yml").read_text(encoding="utf-8"))
    changes_job = wf["jobs"]["changes"]
    assert changes_job["permissions"]["contents"] == "read"
    assert changes_job["permissions"]["actions"] == "read"
    changes_out = changes_job["outputs"]
    assert changes_out["unit_tia_mode"] == "${{ steps.scope.outputs.unit_tia_mode }}"
    assert changes_out["unit_tia_files"] == "${{ steps.scope.outputs.unit_tia_files }}"

    fetch_step = next(
        s for s in changes_job["steps"]
        if "scripts/fetch_python_tia_runtime_map.py" in s.get("run", "")
    )
    fetch_if = fetch_step["if"]
    assert "github.event_name == 'pull_request'" in fetch_if
    assert "vars.FAST_PR_ENABLED == 'true'" in fetch_if
    assert "github.event.pull_request.base.ref == 'master'" in fetch_if
    assert fetch_step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert fetch_step["env"]["PR_BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    assert "--out /tmp/python-tia-runtime-map.json" in fetch_step["run"]

    scope_step = next(s for s in changes_job["steps"] if s.get("id") == "scope")
    assert "--python-tia-runtime-map /tmp/python-tia-runtime-map.json" in scope_step["run"]
    assert changes_job["steps"].index(fetch_step) < changes_job["steps"].index(scope_step)

    run_step = next(
        s for s in wf["jobs"]["unit-test-shards"]["steps"]
        if "scripts/ci_unit_test_lanes.py" in s.get("run", "")
    )
    assert run_step["env"]["CI_UNIT_TEST_SELECTED_FILES"] == "${{ needs.changes.outputs.unit_tia_files }}"
    master_py312 = "github.event_name == 'push' && github.ref == 'refs/heads/master' && matrix.python == '3.12'"
    assert run_step["env"]["CI_TEST_METRICS_MODULES"] == f"${{{{ {master_py312} && '1' || '' }}}}"
    assert run_step["env"]["CI_TEST_METRICS_FILE"] == (
        f"${{{{ {master_py312} && format('/tmp/ci-test-metrics-shard-{{0}}.jsonl', matrix.shard) || '' }}}}"
    )


def test_reverse_dependency_graph_ignores_scripts_routing_table_string_literals(tmp_path: Path) -> None:
    repo = _make_mini_repo(tmp_path)
    _write(repo, "scripts/ci_table.py", "TABLE = {'tests/test_unrelated.py', 'core/leaf_helper.py'}\n")
    _write(repo, "tests/test_uses_table.py", "import scripts.ci_table\ndef test_t():\n    assert scripts.ci_table.TABLE\n")
    rev = build_reverse_dependency_graph(repo)
    assert "scripts/ci_table.py" not in rev.get("tests/test_unrelated.py", set())
    assert "scripts/ci_table.py" not in rev.get("core/leaf_helper.py", set())
    # Real import edges into scripts/ are still tracked.
    assert "tests/test_uses_table.py" in rev.get("scripts/ci_table.py", set())


def test_sibling_script_and_bare_filename_references_are_tracked(tmp_path: Path) -> None:
    """Helpers executed by sibling filename (e.g. job_wrapper.py) connect to their consumers."""
    repo = _make_mini_repo(tmp_path)
    _write(repo, "core/tools/__init__.py", "")
    _write(repo, "core/tools/child_script.py", "print('ok')\n")
    _write(
        repo,
        "core/tools/parent_runner.py",
        "from pathlib import Path\nSCRIPT = Path(__file__).with_name('child_script.py')\n",
    )
    _write(
        repo,
        "tests/test_parent_runner.py",
        "from core.tools.parent_runner import SCRIPT\ndef test_script():\n    assert SCRIPT.name == 'child_script.py'\n",
    )
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/tools/child_script.py"),
        repo_root=repo,
    )
    assert plan.mode == "selected"
    assert "tests/test_parent_runner.py" in plan.selected_files

    # Real-repo regression for core/agent_core/tools/job_wrapper.py -> jobs.py -> test_bash.py.
    real_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/agent_core/tools/job_wrapper.py"),
        repo_root=ROOT,
    )
    assert real_plan.mode == "full" or "tests/agent_core/tools/test_bash.py" in real_plan.selected_files


@pytest.mark.parametrize(
    "mode_env",
    [{"CI_UNIT_TEST_PREFORK": "1"}, {"CI_UNIT_TEST_NO_PREFORK": "1"}],
)
def test_selected_files_env_does_not_leak_into_nested_unit_runners(
    tmp_path: Path, mode_env: dict[str, str]
) -> None:
    """Outer CI_UNIT_TEST_SELECTED_FILES is cleared before pytest so nested runners succeed."""
    outer = tmp_path / "outer"
    (outer / "tests").mkdir(parents=True)
    (outer / "scripts").mkdir(parents=True)
    shutil.copyfile(ROOT / "scripts/ci_unit_test_shards.py", outer / "scripts/ci_unit_test_shards.py")
    shutil.copyfile(ROOT / "scripts/ci_pytest_metrics.py", outer / "scripts/ci_pytest_metrics.py")
    (outer / "tests" / "test_unrelated_outer.py").write_text("def test_fail():\n    assert False\n", encoding="utf-8")
    (outer / "tests" / "test_nested_runner.py").write_text(
        "import os, pathlib, shutil, subprocess, sys\n"
        f"ROOT_LANES = {str(ROOT / 'scripts/ci_unit_test_lanes.py')!r}\n"
        f"ROOT_SHARDS = {str(ROOT / 'scripts/ci_unit_test_shards.py')!r}\n"
        f"ROOT_METRICS = {str(ROOT / 'scripts/ci_pytest_metrics.py')!r}\n"
        "def test_launches_nested_mini_repo(tmp_path):\n"
        "    assert 'CI_UNIT_TEST_SELECTED_FILES' not in os.environ\n"
        "    (tmp_path / 'tests').mkdir()\n"
        "    (tmp_path / 'scripts').mkdir()\n"
        "    shutil.copyfile(ROOT_SHARDS, tmp_path / 'scripts/ci_unit_test_shards.py')\n"
        "    shutil.copyfile(ROOT_METRICS, tmp_path / 'scripts/ci_pytest_metrics.py')\n"
        "    (tmp_path / 'tests/test_inner.py').write_text('def test_inner():\\n    assert True\\n', encoding='utf-8')\n"
        "    res = subprocess.run(\n"
        "        [sys.executable, ROOT_LANES, '0', '1', '1'],\n"
        "        cwd=tmp_path,\n"
        "        env={**os.environ, 'PYTHON': sys.executable, 'CI_UNIT_TEST_PREFORK': '1', 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1', 'PYTEST_ADDOPTS': ''},\n"
        "        capture_output=True,\n"
        "        text=True,\n"
        "        timeout=30,\n"
        "    )\n"
        "    assert res.returncode == 0, res.stdout + res.stderr\n"
        "    assert 'test_inner PASSED' in res.stdout\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PYTHON": sys.executable,
        "CI_UNIT_TEST_SELECTED_FILES": json.dumps(["tests/test_nested_runner.py"]),
        "CI_TEST_FILE_TIMEOUT_SECONDS": "25",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
        **mode_env,
    }
    res = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_unit_test_lanes.py"), "0", "1", "4"],
        cwd=outer,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert "test_launches_nested_mini_repo PASSED" in res.stdout
    assert "test_unrelated_outer.py" not in res.stdout


def _make_runtime_map(
    measured: list[str],
    module_to_tests: dict[str, list[str]],
    *,
    unbounded: list[str] | None = None,
    prefork: list[str] | None = None,
    source_commit: str = "a" * 40,
    source_run_id: str = "123456",
    max_tests: int = MAX_SELECTED_FILES,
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
        "max_tests_per_module": max_tests,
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


def _make_fanout_repo(tmp_path: Path) -> tuple[Path, list[str]]:
    """Build a mini repo where static AST explodes (>80 tests) via a shared hub."""
    repo = _make_mini_repo(tmp_path)
    _write(repo, "core/bounded_target.py", "VAL = 1\n")
    _write(repo, "core/consumer.py", "from core.bounded_target import VAL\n")
    _write(repo, "core/hub.py", "from core.bounded_target import VAL\n")
    _write(repo, "core/drifted_bounded.py", "from core.bounded_target import VAL\n")
    _write(repo, "tests/test_runtime_hit.py", "def test_dyn():\n    assert True\n")
    _write(repo, "tests/test_direct_new_import.py", "from core.bounded_target import VAL\ndef test_new():\n    assert VAL\n")
    _write(repo, "tests/test_literal_target_ref.py", "MOD = 'core.bounded_target'\ndef test_lit():\n    assert MOD\n")
    _write(repo, "tests/test_drifted_bounded_hit.py", "def test_db():\n    assert True\n")
    _write(repo, "tests/test_drifted_caller.py", "from core.consumer import VAL\ndef test_dc():\n    assert VAL\n")
    _write(repo, "tests/test_unmeasured_new.py", "from core.consumer import VAL\ndef test_unm():\n    assert VAL\n")
    _write(repo, "tests/test_unmeasured_unrelated.py", "def test_other():\n    assert True\n")
    fanout_tests: list[str] = []
    for idx in range(MAX_SELECTED_FILES + 5):
        rel = f"tests/test_hub_{idx:03d}.py"
        _write(repo, rel, "from core.hub import VAL\ndef test_h():\n    assert VAL\n")
        fanout_tests.append(rel)
    return repo, fanout_tests


def test_runtime_map_unlocks_bounded_product_module_and_unions_static_deltas(tmp_path: Path) -> None:
    repo, fanout_tests = _make_fanout_repo(tmp_path)
    discovered = sorted(p.relative_to(repo).as_posix() for p in discover_unit_test_files(repo / "tests"))

    # Without runtime map, static AST closure explodes through core/hub.py (>80 tests -> full).
    static_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/bounded_target.py"),
        repo_root=repo,
    )
    assert static_plan.mode == "full"
    assert f"> {MAX_SELECTED_FILES}" in static_plan.reason

    # With runtime map: measured covers all tests EXCEPT test_unmeasured_new.py and test_unmeasured_unrelated.py.
    measured = [
        t for t in discovered
        if t not in {"tests/test_unmeasured_new.py", "tests/test_unmeasured_unrelated.py"}
    ]
    rt_map = _make_runtime_map(
        measured,
        {
            "core/bounded_target.py": ["tests/test_runtime_hit.py"],
            "core/drifted_bounded.py": ["tests/test_drifted_bounded_hit.py"],
        },
        unbounded=["core/hub.py"],
        source_commit="b" * 40,
    )
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/bounded_target.py"),
        repo_root=repo,
        runtime_map=rt_map,
        drifted_files=("tests/test_drifted_caller.py", "core/drifted_bounded.py", "docs/guide.md"),
    )
    assert plan.mode == "selected", plan.reason
    assert f"[runtime-map:{'b' * 12}]" in plan.reason
    selected = set(plan.selected_files)
    # 1. Runtime hit (no static edge, e.g. dynamic/subprocess capture)
    assert "tests/test_runtime_hit.py" in selected
    # 2. Direct static importer + literal reference added in PR
    assert "tests/test_direct_new_import.py" in selected
    assert "tests/test_literal_target_ref.py" in selected
    # 3. Unmeasured and drifted tests reaching bounded_target transitively via static AST
    assert "tests/test_unmeasured_new.py" in selected
    assert "tests/test_drifted_caller.py" in selected
    # 4. Runtime tests of drifted bounded non-test dependent
    assert "tests/test_drifted_bounded_hit.py" in selected
    # 5. Repo-wide product tree guard
    assert "tests/test_device_import_integrity.py" in selected
    # Unrelated unmeasured tests and static-only hub fanout tests stay excluded.
    assert "tests/test_unmeasured_unrelated.py" not in selected
    assert not (selected & set(fanout_tests))

    # If the changed product file ITSELF drifted on master after source_commit, fail closed to static AST (full here).
    drifted_self = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/bounded_target.py"),
        repo_root=repo,
        runtime_map=rt_map,
        drifted_files=("core/bounded_target.py",),
    )
    assert drifted_self.mode == "full"

    # Brand-new product file (absent from map) + brand-new test in PR uses static AST cleanly.
    _write(repo, "core/brand_new.py", "NEW = 99\n")
    _write(repo, "tests/test_brand_new.py", "from core.brand_new import NEW\ndef test_bn():\n    assert NEW == 99\n")
    new_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/brand_new.py", "tests/test_brand_new.py", status="A"),
        repo_root=repo,
        runtime_map=rt_map,
    )
    assert new_plan.mode == "selected", new_plan.reason
    assert "tests/test_brand_new.py" in new_plan.selected_files


def test_runtime_map_unbounded_and_prefork_baseline_fail_closed_to_full(tmp_path: Path) -> None:
    repo = _make_mini_repo(tmp_path)
    discovered = sorted(p.relative_to(repo).as_posix() for p in discover_unit_test_files(repo / "tests"))

    # Even though core/leaf_helper.py has a tiny static AST closure (1 test),
    # runtime unbounded / prefork baseline MUST fail closed to mode="full".
    for kwargs in (
        {"unbounded": ["core/leaf_helper.py"]},
        {"prefork": ["core/leaf_helper.py"]},
    ):
        rt_map = _make_runtime_map(discovered, {}, **kwargs)
        plan = select_unit_tests(
            mode="PR",
            portfolio=True,
            unit_job_route="run",
            scope=_scope("core/leaf_helper.py"),
            repo_root=repo,
            runtime_map=rt_map,
        )
        assert plan.mode == "full"
        assert "unbounded" in plan.reason


def test_runtime_map_stale_corrupt_invalidated_and_unmeasured_overflow_fallback(tmp_path: Path) -> None:
    repo = _make_mini_repo(tmp_path)
    discovered = sorted(p.relative_to(repo).as_posix() for p in discover_unit_test_files(repo / "tests"))
    valid_map = _make_runtime_map(
        discovered,
        {"core/leaf_helper.py": ["tests/test_leaf.py"]},
        unbounded=["core/unrelated.py"],
    )

    # 1. Missing file and corrupt JSON fall back cleanly to static AST (still selected for leaf_helper).
    missing_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf_helper.py"),
        repo_root=repo,
        runtime_map_path=tmp_path / "does-not-exist.json",
    )
    assert missing_plan.mode == "selected"
    assert "runtime-map fallback" in missing_plan.reason

    corrupt_path = tmp_path / "corrupt.json"
    corrupt_path.write_text("{not-json", encoding="utf-8")
    corrupt_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf_helper.py"),
        repo_root=repo,
        runtime_map_path=corrupt_path,
    )
    assert corrupt_plan.mode == "selected"
    assert "runtime-map fallback" in corrupt_plan.reason

    # 2. Schema errors, invariant violations, and missing/mismatched verified fetch_context fall back cleanly.
    bad_maps = [
        {**valid_map, "schema_version": 2},
        {**valid_map, "source_commit": "not-a-sha"},
        {**valid_map, "unbounded_modules": ["core/leaf_helper.py"]},  # overlaps module_to_tests
        {**valid_map, "prefork_baseline_modules": ["core/sessions_touch.py"]},  # not in unbounded_modules
        {**valid_map, "module_to_tests": {"core/leaf_helper.py": [999]}},  # out-of-range index
    ]
    for bad in bad_maps:
        plan = select_unit_tests(
            mode="PR",
            portfolio=True,
            unit_job_route="run",
            scope=_scope("core/leaf_helper.py"),
            repo_root=repo,
            runtime_map=bad,
        )
        assert plan.mode == "selected"
        assert "runtime-map fallback: invalid runtime map" in plan.reason

    unverified = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf_helper.py"),
        repo_root=repo,
        runtime_map=valid_map,
        expected_base_sha="c" * 40,
        require_verified_fetch=True,
    )
    assert unverified.mode == "selected"
    assert "missing verified fetch_context" in unverified.reason

    mismatched_base = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf_helper.py"),
        repo_root=repo,
        runtime_map={**valid_map, "fetch_context": {"verified": True, "effective_base_sha": "d" * 40, "drifted_files": []}},
        expected_base_sha="c" * 40,
        require_verified_fetch=True,
    )
    assert mismatched_base.mode == "selected"
    assert "base SHA does not match" in mismatched_base.reason

    # 3. Every global invalidator in drifted_files triggers runtime-map fallback.
    for invalidator in (
        "uv.lock",
        "pyproject.toml",
        "tests/conftest.py",
        "tests/fixtures/sample.json",
        "tests/scenario_harness/runner.py",
        "scripts/ci_unit_test_lanes.py",
        "scripts/ci_pytest_metrics.py",
        "storage/db.py",
        "config/v2_config.py",
        "core/__init__.py",
        "tests/helper_not_a_test.py",
        "core/unrelated.py",  # in unbounded_modules
    ):
        inv_plan = select_unit_tests(
            mode="PR",
            portfolio=True,
            unit_job_route="run",
            scope=_scope("core/leaf_helper.py"),
            repo_root=repo,
            runtime_map=valid_map,
            drifted_files=(invalidator,),
        )
        assert inv_plan.mode == "selected"
        assert f"global invalidator drifted on master ({invalidator})" in inv_plan.reason

    # 4. > MAX_UNMEASURED_TESTS (20) unmeasured unit tests on disk falls back cleanly to static AST.
    for idx in range(MAX_UNMEASURED_TESTS + 1):
        _write(repo, f"tests/test_extra_unmeasured_{idx:02d}.py", "def test_ok():\n    assert True\n")
    overflow_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf_helper.py"),
        repo_root=repo,
        runtime_map=valid_map,
    )
    assert overflow_plan.mode == "selected"
    assert f"> {MAX_UNMEASURED_TESTS}" in overflow_plan.reason


def _make_artifact_zip(payload: dict, member_name: str = "python-tia-runtime-map.json") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member_name, json.dumps(payload).encode("utf-8"))
    return buf.getvalue()


def test_fetch_python_tia_runtime_map_verifies_ancestry_drift_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_ci_docs_only import commit, make_repo, synthetic_pr, write

    repo = make_repo(tmp_path / "repo")
    write(repo, "core/__init__.py", "")
    write(repo, "core/leaf.py", "X = 1\n")
    write(repo, "core/shared_unbounded.py", "Y = 1\n")
    write(repo, "tests/test_leaf.py", "from core.leaf import X\ndef test_x():\n    assert X == 1\n")
    c1 = commit(repo)

    default_branch = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    # Create a divergent commit not an ancestor of default-branch tip c2.
    subprocess.run(["git", "-C", str(repo), "checkout", "-b", "other-branch"], check=True, capture_output=True)
    write(repo, "docs/other.md", "other\n")
    c_other = commit(repo)
    subprocess.run(["git", "-C", str(repo), "checkout", default_branch], check=True, capture_output=True)

    # Advance master from c1 -> c2 with non-invalidating drift (docs + unit test).
    write(repo, "docs/guide.md", "updated\n")
    write(repo, "tests/test_leaf.py", "from core.leaf import X\ndef test_x():\n    assert X == 1\n# drift\n")
    c2 = commit(repo)

    # Synthetic PR branched from c2 (synthetic_pr also advances base by 1 commit touching core.py).
    event, _merge_sha = synthetic_pr(repo, lambda r: write(r, "core/leaf.py", "X = 2\n"))
    base_sha = event["pull_request"]["base"]["sha"]
    assert base_sha != c2

    valid_payload = _make_runtime_map(
        ["tests/test_leaf.py"],
        {"core/leaf.py": ["tests/test_leaf.py"]},
        unbounded=["core/shared_unbounded.py"],
        source_commit=c1,
        source_run_id="9001",
    )
    zip_ok = _make_artifact_zip(valid_payload)

    runs_resp = {
        "workflow_runs": [
            # Newer run on non-ancestor commit -> must be skipped without querying its artifacts.
            {
                "id": 9002,
                "status": "completed",
                "conclusion": "success",
                "event": "push",
                "head_branch": "master",
                "head_sha": c_other,
                "created_at": "2026-12-09T09:00:00Z",
            },
            # Valid ancestor run on c1 -> must be chosen.
            {
                "id": 9001,
                "status": "completed",
                "conclusion": "success",
                "event": "push",
                "head_branch": "master",
                "head_sha": c1,
                "created_at": "2026-12-09T08:00:00Z",
            },
        ]
    }
    run_9001_artifacts = {
        "artifacts": [
            {
                "id": 2001,
                "name": "python-tia-runtime-map",
                "expired": False,
                "size_in_bytes": len(zip_ok),
                "created_at": "2026-12-09T08:05:00Z",
            },
        ]
    }

    zip_override: dict[str, bytes] = {"2001": zip_ok}

    def fake_gh_api(endpoint: str, *, env: dict[str, str], timeout: float) -> tuple[bytes | None, str]:
        if "/actions/workflows/lint.yml/runs" in endpoint:
            return json.dumps(runs_resp).encode("utf-8"), ""
        if "/actions/runs/9001/artifacts" in endpoint:
            return json.dumps(run_9001_artifacts).encode("utf-8"), ""
        if endpoint.endswith("/artifacts/2001/zip"):
            return zip_override["2001"], ""
        return None, f"unexpected endpoint {endpoint}"

    monkeypatch.setattr(fetch_tia_map, "_gh_api_bytes", fake_gh_api)
    out_path = tmp_path / "runtime-map.json"
    env = {"GH_TOKEN": "test-token"}

    # 1. Happy path: picks ancestor c1, records drifted files & verified fetch_context.
    ok, msg = fetch_tia_map.fetch_runtime_map(
        repo="avibe-bot/avibe",
        base_sha=base_sha,
        out_path=out_path,
        repo_root=repo,
        env=env,
    )
    assert ok is True, msg
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["source_commit"] == c1
    assert written["fetch_context"] == {
        "verified": True,
        "effective_base_sha": base_sha,
        "commit_distance": 2,
        "drifted_files": ["core.py", "docs/guide.md", "tests/test_leaf.py"],
        "ast_drift_guard_version": 1,
        "ast_exact_drifted_files": [],
        "artifact_id": 2001,
        "run_id": 9001,
    }

    # 2. Commit distance overflow fails closed and removes stale output file.
    ok_dist, msg_dist = fetch_tia_map.fetch_runtime_map(
        repo="avibe-bot/avibe",
        base_sha=base_sha,
        out_path=out_path,
        repo_root=repo,
        env=env,
        max_commit_distance=0,
    )
    assert ok_dist is False
    assert "within 0 commit" in msg_dist
    assert not out_path.exists()

    # 3. Provenance mismatch (source_commit != run head_sha) fails closed.
    bad_commit_payload = {**valid_payload, "source_commit": "f" * 40}
    zip_override["2001"] = _make_artifact_zip(bad_commit_payload)
    ok_prov, msg_prov = fetch_tia_map.fetch_runtime_map(
        repo="avibe-bot/avibe",
        base_sha=base_sha,
        out_path=out_path,
        repo_root=repo,
        env=env,
    )
    assert ok_prov is False
    assert "does not match workflow run head_sha" in msg_prov
    assert not out_path.exists()

    # 4. Corrupt zip, corrupted DEFLATE payload (zlib.error), & zip-slip member all fail closed.
    deflated_corrupt = bytearray(zip_ok)
    # Corrupt compressed DEFLATE stream inside the member payload while keeping ZIP headers readable.
    local_header_end = 30 + len("python-tia-runtime-map.json")
    deflated_corrupt[local_header_end] ^= 0xFF
    deflated_corrupt[local_header_end + 1] ^= 0xFF
    for bad_zip in (
        b"not-a-zip",
        bytes(deflated_corrupt),
        _make_artifact_zip(valid_payload, member_name="../escape.json"),
    ):
        zip_override["2001"] = bad_zip
        ok_bad, _ = fetch_tia_map.fetch_runtime_map(
            repo="avibe-bot/avibe",
            base_sha=base_sha,
            out_path=out_path,
            repo_root=repo,
            env=env,
        )
        assert ok_bad is False
        assert not out_path.exists()

    # 5. Missing GH_TOKEN fails closed and CLI main() ALWAYS returns exit 0.
    zip_override["2001"] = zip_ok
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    summary_file = tmp_path / "summary.md"
    rc = fetch_tia_map.main([
        "--repo", "avibe-bot/avibe",
        "--base-sha", base_sha,
        "--out", str(out_path),
        "--repo-root", str(repo),
        "--step-summary", str(summary_file),
    ])
    assert rc == 0
    assert not out_path.exists()
    assert "fallback to static/full" in summary_file.read_text(encoding="utf-8")

    # 6a. Comment/formatting-only drift in an unbounded product module (identical normalized AST) is accepted.
    subprocess.run(["git", "-C", str(repo), "checkout", default_branch], check=True, capture_output=True)
    write(repo, "core/shared_unbounded.py", "# comment-only edit\nY = 1\n")
    c3 = commit(repo)
    ok_ast, msg_ast = fetch_tia_map.fetch_runtime_map(
        repo="avibe-bot/avibe",
        base_sha=c3,
        out_path=out_path,
        repo_root=repo,
        env=env,
    )
    assert ok_ast is True, msg_ast
    written_c3 = json.loads(out_path.read_text(encoding="utf-8"))
    assert written_c3["fetch_context"]["ast_exact_drifted_files"] == ["core/shared_unbounded.py"]

    # 6b. Executable AST drift in an unbounded product module fails closed.
    write(repo, "core/shared_unbounded.py", "Y = 2\n")
    c4 = commit(repo)
    ok_inv, msg_inv = fetch_tia_map.fetch_runtime_map(
        repo="avibe-bot/avibe",
        base_sha=c4,
        out_path=out_path,
        repo_root=repo,
        env=env,
    )
    assert ok_inv is False
    assert "global invalidator drifted" in msg_inv
    assert "core/shared_unbounded.py" in msg_inv
    assert "normalized AST changed" in msg_inv
    assert not out_path.exists()


def test_runtime_map_preserves_ephemeral_sys_modules_and_spec_loader_callers(tmp_path: Path) -> None:
    """Codex P1 regression: measured tests using patch.dict(sys.modules) or spec_from_file_location stay covered."""
    repo, fanout_tests = _make_fanout_repo(tmp_path)
    _write(repo, "core/ephemeral_mid.py", "from core.bounded_target import VAL\n")
    _write(
        repo,
        "tests/test_ephemeral_patch_dict.py",
        "import importlib, sys\n"
        "from unittest.mock import patch\n"
        "def load_mid():\n"
        "    with patch.dict(sys.modules, {}):\n"
        "        return importlib.import_module('core.ephemeral_mid')\n"
        "def test_ephemeral():\n"
        "    assert load_mid().VAL == 1\n",
    )
    _write(
        repo,
        "tests/test_ephemeral_importer.py",
        "from tests.test_ephemeral_patch_dict import load_mid\n"
        "def test_via_helper():\n"
        "    assert load_mid().VAL == 1\n",
    )
    _write(
        repo,
        "tests/test_spec_loader.py",
        "import importlib.util\n"
        "def test_spec():\n"
        "    spec = importlib.util.spec_from_file_location('ephemeral_mid', 'core/ephemeral_mid.py')\n"
        "    assert spec is not None\n",
    )
    _write(
        repo,
        "tests/test_unrelated_sys_modules.py",
        "import sys\n"
        "from unittest.mock import patch\n"
        "def test_other():\n"
        "    with patch.dict(sys.modules, {}):\n"
        "        assert True\n",
    )
    discovered = sorted(p.relative_to(repo).as_posix() for p in discover_unit_test_files(repo / "tests"))
    # All three ephemeral-loader tests are measured, yet ABSENT from module_to_tests[core/bounded_target.py]
    # (simulating end-of-file sys.modules restoration).
    rt_map = _make_runtime_map(
        discovered,
        {"core/bounded_target.py": ["tests/test_runtime_hit.py"]},
        unbounded=["core/hub.py"],
        source_commit="e" * 40,
    )
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/bounded_target.py"),
        repo_root=repo,
        runtime_map=rt_map,
    )
    assert plan.mode == "selected", plan.reason
    selected = set(plan.selected_files)
    assert "tests/test_runtime_hit.py" in selected
    assert "tests/test_ephemeral_patch_dict.py" in selected
    assert "tests/test_ephemeral_importer.py" in selected
    assert "tests/test_spec_loader.py" in selected
    assert "tests/test_unrelated_sys_modules.py" not in selected
    assert not (selected & set(fanout_tests))


def test_runtime_map_propagates_drift_through_shared_test_helpers(tmp_path: Path) -> None:
    """Codex P2 regression: drift in a test file providing helpers propagates to its importing tests."""
    repo, fanout_tests = _make_fanout_repo(tmp_path)
    _write(
        repo,
        "tests/test_shared_helper_provider.py",
        "from core.bounded_target import VAL\n"
        "def helper_val():\n"
        "    return VAL\n"
        "def test_provider():\n"
        "    assert helper_val() == 1\n",
    )
    _write(
        repo,
        "tests/test_shared_helper_consumer.py",
        "from tests.test_shared_helper_provider import helper_val\n"
        "def test_consumer():\n"
        "    assert helper_val() == 1\n",
    )
    discovered = sorted(p.relative_to(repo).as_posix() for p in discover_unit_test_files(repo / "tests"))
    rt_map = _make_runtime_map(
        discovered,
        {"core/bounded_target.py": ["tests/test_runtime_hit.py"]},
        unbounded=["core/hub.py"],
        source_commit="d" * 40,
    )

    # Provider drifted on master (newly importing bounded_target); consumer is unchanged and measured.
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/bounded_target.py"),
        repo_root=repo,
        runtime_map=rt_map,
        drifted_files=("tests/test_shared_helper_provider.py",),
    )
    assert plan.mode == "selected", plan.reason
    selected = set(plan.selected_files)
    assert "tests/test_runtime_hit.py" in selected
    assert "tests/test_shared_helper_provider.py" in selected
    assert "tests/test_shared_helper_consumer.py" in selected
    assert not (selected & set(fanout_tests))

    # If a drifted shared test helper has > MAX_UNMEASURED_TESTS importing tests, fail closed to static AST (full here).
    for idx in range(MAX_UNMEASURED_TESTS + 1):
        _write(
            repo,
            f"tests/test_helper_fan_{idx:02d}.py",
            "from tests.test_shared_helper_provider import helper_val\n"
            "def test_c():\n"
            "    assert helper_val() == 1\n",
        )
    discovered_many = sorted(p.relative_to(repo).as_posix() for p in discover_unit_test_files(repo / "tests"))
    rt_map_many = _make_runtime_map(
        discovered_many,
        {"core/bounded_target.py": ["tests/test_runtime_hit.py"]},
        unbounded=["core/hub.py"],
        source_commit="d" * 40,
    )
    overflow_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/bounded_target.py"),
        repo_root=repo,
        runtime_map=rt_map_many,
        drifted_files=("tests/test_shared_helper_provider.py",),
    )
    assert overflow_plan.mode == "full"
    assert f"> {MAX_UNMEASURED_TESTS}" in overflow_plan.reason


def test_runtime_map_preserves_uninstrumented_subprocess_callers(tmp_path: Path) -> None:
    """Codex P1 regression: measured tests launching subprocesses with stripped env/PYTHONPATH or -I stay covered."""
    repo, fanout_tests = _make_fanout_repo(tmp_path)
    _write(repo, "core/cli_entry.py", "from core.bounded_target import VAL\nprint(VAL)\n")
    _write(
        repo,
        "tests/test_subproc_custom_env.py",
        "import subprocess, sys\n"
        "def run_isolated_cli():\n"
        "    return subprocess.run([sys.executable, '-m', 'core.cli_entry'], env={'PYTHONPATH': '.'})\n"
        "def test_cli_subproc():\n"
        "    assert run_isolated_cli is not None\n",
    )
    _write(
        repo,
        "tests/test_subproc_helper_importer.py",
        "from tests.test_subproc_custom_env import run_isolated_cli\n"
        "def test_via_subproc_helper():\n"
        "    assert run_isolated_cli is not None\n",
    )
    _write(
        repo,
        "tests/test_subproc_isolated_flag.py",
        "import subprocess, sys\n"
        "def test_isolated_flag():\n"
        "    cmd = [sys.executable, '-I', 'core/cli_entry.py']\n"
        "    assert cmd[1] == '-I'\n",
    )
    _write(
        repo,
        "tests/test_unrelated_subproc_env.py",
        "import subprocess, sys\n"
        "def test_other():\n"
        "    assert subprocess.run is not None and {'env': {}} is not None\n",
    )
    discovered = sorted(p.relative_to(repo).as_posix() for p in discover_unit_test_files(repo / "tests"))
    rt_map = _make_runtime_map(
        discovered,
        {"core/bounded_target.py": ["tests/test_runtime_hit.py"]},
        unbounded=["core/hub.py"],
        source_commit="c" * 40,
    )
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/bounded_target.py"),
        repo_root=repo,
        runtime_map=rt_map,
    )
    assert plan.mode == "selected", plan.reason
    selected = set(plan.selected_files)
    assert "tests/test_runtime_hit.py" in selected
    assert "tests/test_subproc_custom_env.py" in selected
    assert "tests/test_subproc_helper_importer.py" in selected
    assert "tests/test_subproc_isolated_flag.py" in selected
    assert "tests/test_unrelated_subproc_env.py" not in selected
    assert not (selected & set(fanout_tests))


def test_ui_path_python_tia_dynamically_discovers_direct_helper_param_and_broad_readers(
    tmp_path: Path,
) -> None:
    """Dynamic AST + path-literal discovery covers direct, transitive, parameterized, and broad UI readers."""
    repo = _make_mini_repo(tmp_path)
    _write(repo, "ui/design/frames/card.design.tsx", "export const Frame = () => null;\n")
    _write(repo, "ui/design/kit/CardProposal.tsx", "export const CardProposal = () => null;\n")
    _write(repo, "ui/src/components/Card.tsx", "export const Card = () => null;\n")
    _write(repo, "ui/src/components/Other.tsx", "export const Other = () => null;\n")
    _write(repo, "ui/src/i18n/en.json", '{"ok": "OK"}\n')
    _write(repo, "ui/src/i18n/zh.json", '{"ok": "好"}\n')

    # 1. Broad ui/ scanner via `for top in ("ui", "desktop"): ROOT / top`
    _write(
        repo,
        "tests/test_broad_ui_loop.py",
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "def test_scan():\n"
        "    for top in ('ui', 'desktop'):\n"
        "        assert (ROOT / top).exists() or top == 'desktop'\n",
    )
    # 2. Broad repo scanner via `git ls-files -z` with cwd=ROOT
    _write(
        repo,
        "tests/test_git_ls_all.py",
        "from pathlib import Path\n"
        "import subprocess\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "def test_tracked():\n"
        "    assert subprocess.run(['git', 'ls-files', '-z'], cwd=ROOT) is not None\n",
    )
    # 3. Whole ui/src/ scanner
    _write(
        repo,
        "tests/test_ui_src_walk.py",
        "from pathlib import Path\n"
        "def test_src_walk():\n"
        "    assert list(Path('ui/src').rglob('*.tsx'))\n",
    )
    # 4. Exact file reader via transitive non-test helper module (like tests/citation_bridge.py)
    _write(
        repo,
        "tests/ui_bridge_helper.py",
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "def load_card_source() -> str:\n"
        "    return (ROOT / 'ui' / 'src' / 'components' / 'Card.tsx').read_text(encoding='utf-8')\n",
    )
    _write(
        repo,
        "tests/test_uses_ui_bridge.py",
        "from tests.ui_bridge_helper import load_card_source\n"
        "def test_card():\n"
        "    assert 'Card' in load_card_source()\n",
    )
    # 5. Parameterized helper (`repo_root / "ui"`) called with ROOT vs tmp_path
    _write(
        repo,
        "tests/ui_param_scanner.py",
        "from pathlib import Path\n"
        "def scan_ui_tree(repo_root: Path) -> list[Path]:\n"
        "    return list((repo_root / 'ui').rglob('*'))\n",
    )
    _write(
        repo,
        "tests/test_calls_param_with_root.py",
        "from pathlib import Path\n"
        "from tests.ui_param_scanner import scan_ui_tree\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "def test_real_scan():\n"
        "    assert scan_ui_tree(ROOT)\n",
    )
    _write(
        repo,
        "tests/test_calls_param_with_tmp.py",
        "from tests.ui_param_scanner import scan_ui_tree\n"
        "def test_tmp_scan(tmp_path):\n"
        "    assert scan_ui_tree(tmp_path) == []\n",
    )
    # 6. i18n reader inside def test_* plus an unrelated test importing a non-UI helper from it
    _write(
        repo,
        "tests/test_ui_i18n_contract.py",
        "from pathlib import Path\n"
        "ROOT = Path(__file__).resolve().parents[1]\n"
        "def pure_helper() -> int:\n"
        "    return 1\n"
        "def test_i18n():\n"
        "    for lang in ('en', 'zh'):\n"
        "        assert (ROOT / 'ui' / 'src' / 'i18n' / f'{lang}.json').is_file()\n",
    )
    _write(
        repo,
        "tests/test_imports_pure_helper_only.py",
        "from tests.test_ui_i18n_contract import pure_helper\n"
        "def test_pure():\n"
        "    assert pure_helper() == 1\n",
    )

    # A. Design-frame + kit PR selects ONLY broad ui/ readers & ROOT-calling param scanners.
    design_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ui/design/frames/card.design.tsx", "ui/design/kit/CardProposal.tsx"),
        repo_root=repo,
    )
    assert design_plan.mode == "selected", design_plan.reason
    assert "ui-design" in design_plan.reason
    assert set(design_plan.selected_files) == {
        "tests/test_broad_ui_loop.py",
        "tests/test_calls_param_with_root.py",
        "tests/test_git_ls_all.py",
    }

    # B. Specific ui/src component PR adds ui/src/ walker + transitive helper consumer, NOT i18n or tmp-only caller.
    card_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ui/src/components/Card.tsx"),
        repo_root=repo,
    )
    assert card_plan.mode == "selected", card_plan.reason
    assert set(card_plan.selected_files) == {
        "tests/test_broad_ui_loop.py",
        "tests/test_calls_param_with_root.py",
        "tests/test_git_ls_all.py",
        "tests/test_ui_src_walk.py",
        "tests/test_uses_ui_bridge.py",
    }

    # C. Different leaf component does NOT pull Card's exact-file helper consumer.
    other_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ui/src/components/Other.tsx"),
        repo_root=repo,
    )
    assert other_plan.mode == "selected", other_plan.reason
    assert "tests/test_uses_ui_bridge.py" not in other_plan.selected_files
    assert "tests/test_ui_src_walk.py" in other_plan.selected_files

    # D. i18n catalog change pulls i18n test without dragging in pure_helper-only importers.
    i18n_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ui/src/i18n/en.json"),
        repo_root=repo,
    )
    assert i18n_plan.mode == "selected", i18n_plan.reason
    assert "ui-i18n" in i18n_plan.reason
    assert "tests/test_ui_i18n_contract.py" in i18n_plan.selected_files
    assert "tests/test_imports_pure_helper_only.py" not in i18n_plan.selected_files

    # E. Mixed eligible UI + leaf Python unions both closures cleanly.
    mixed_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ui/src/components/Card.tsx", "core/leaf_helper.py"),
        repo_root=repo,
    )
    assert mixed_plan.mode == "selected", mixed_plan.reason
    assert "tests/test_uses_ui_bridge.py" in mixed_plan.selected_files
    assert "tests/test_leaf.py" in mixed_plan.selected_files


def test_ui_path_python_tia_fail_closed_invariants(tmp_path: Path) -> None:
    """Zero matches, scenario-cited UI deletions, symlinks, and syntax errors fail closed."""
    repo = _make_mini_repo(tmp_path)
    _write(repo, "ui/src/components/Card.tsx", "export const Card = () => null;\n")

    # 1. Zero matching Python tests for an eligible UI file fails closed to full.
    zero_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ui/src/components/Card.tsx"),
        repo_root=repo,
    )
    assert zero_plan.mode == "full"
    assert "0 unit test files" in zero_plan.reason

    # 2. Deleted UI file still read by a Python test selects that test when uncited in scenarios.
    _write(
        repo,
        "tests/test_reads_deleted_ui.py",
        "from pathlib import Path\n"
        "def test_card():\n"
        "    assert Path('ui/src/components/Removed.tsx').is_file()\n",
    )
    del_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ui/src/components/Removed.tsx", status="D"),
        repo_root=repo,
    )
    assert del_plan.mode == "selected", del_plan.reason
    assert del_plan.selected_files == ("tests/test_reads_deleted_ui.py",)

    # 3. Deleted UI file cited in tests/scenarios/*/catalog.yaml fails closed to full.
    _write(
        repo,
        "tests/scenarios/ui_demo/catalog.yaml",
        "scenarios:\n  - id: U1\n    test: ui/src/components/CitedRemoved.test.tsx::works\n",
    )
    cited_del_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ui/src/components/CitedRemoved.test.tsx", status="D"),
        repo_root=repo,
    )
    assert cited_del_plan.mode == "full"
    assert "scenario catalog" in cited_del_plan.reason

    # 4. Symlink under ui/src/ fails closed to full.
    link = repo / "ui/src/components/Linked.tsx"
    link.symlink_to(repo / "ui/src/components/Card.tsx")
    link_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ui/src/components/Linked.tsx"),
        repo_root=repo,
    )
    assert link_plan.mode == "full"

    # 5. SyntaxError in repo Python file fails closed during UI AST scan.
    _write(repo, "core/broken_ui_scan.py", "def broken(:\n")
    broken_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ui/src/components/Removed.tsx", status="D"),
        repo_root=repo,
    )
    assert broken_plan.mode == "full"
    assert "UI AST dependency scan failed" in broken_plan.reason


def test_real_repo_ui_path_python_tia_selects_sound_subset_for_pr5152_and_pr5144(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check real UI reader discovery independently of changing test durations."""
    # Keep all readers and the real planner; the weight-cap test covers full-suite fallback.
    weights = {path.relative_to(ROOT).as_posix(): 1.0 for path in discover_unit_test_files(ROOT / "tests")}
    monkeypatch.setattr("scripts.ci_python_tia._load_planning_weights", lambda repo_root: weights)

    pr5152_scope = _scope(
        "ui/design/frames/settings/diagnostics.design.tsx",
        "ui/design/frames/settings/storage-slimming.design.tsx",
        "ui/design/kit/StorageSlimmingCard.tsx",
        "ui/src/components/settings/SettingsDiagnosticsPage.tsx",
        "ui/src/components/settings/StorageSlimmingCard.test.tsx",
        "ui/src/components/settings/StorageSlimmingCard.tsx",
        "ui/src/components/settings/storageSlimmingFormat.ts",
        "ui/src/context/ApiContext.tsx",
        "ui/src/i18n/en.json",
        "ui/src/i18n/zh.json",
    )
    pr5152_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=pr5152_scope,
        repo_root=ROOT,
    )
    assert pr5152_plan.mode == "selected", pr5152_plan.reason
    assert len(pr5152_plan.selected_files) <= MAX_SELECTED_FILES
    assert pr5152_plan.estimated_weight_seconds <= MAX_SELECTED_WEIGHT_SECONDS
    pr5152_set = set(pr5152_plan.selected_files)
    expected_pr5152_readers = {
        "tests/test_ci_scope.py",
        "tests/test_ci_ui_vitest_tia.py",
        "tests/test_ios_first_open_rounds.py",
        "tests/test_api_save_config_merge.py",
        "tests/test_backend_registration_contract.py",
        "tests/test_show_page_legacy_ui_removed.py",
        "tests/test_ci_desktop_i18n_contract.py",
        "tests/test_user_copy_unfinished_state.py",
        "tests/test_hosted_activity.py",
        "tests/test_local_deps.py",
        "tests/test_model_hub_runtime.py",
        "tests/test_vault_api.py",
        "tests/test_ios_rehearsal_instance_copy.py",
        "tests/scenarios/model_hub/test_model_hub_migration_scenarios.py",
    }
    assert expected_pr5152_readers <= pr5152_set, (
        f"Missing expected real-repo UI contract tests: {sorted(expected_pr5152_readers - pr5152_set)}"
    )

    models_api_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ui/src/lib/apiClient/domains/modelsApi.ts"),
        repo_root=ROOT,
    )
    assert models_api_plan.mode == "selected", models_api_plan.reason
    assert "tests/test_internal_client_timeouts.py" in set(models_api_plan.selected_files)

    pr5144_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope(
            "ui/design/frames/settings/storage-slimming.design.tsx",
            "ui/design/kit/StorageSlimmingCard.tsx",
        ),
        repo_root=ROOT,
    )
    assert pr5144_plan.mode == "selected", pr5144_plan.reason
    pr5144_set = set(pr5144_plan.selected_files)
    assert {"tests/test_ci_scope.py", "tests/test_ci_ui_vitest_tia.py", "tests/test_ios_first_open_rounds.py"} <= pr5144_set
    assert "tests/test_model_hub_runtime.py" not in pr5144_set
    assert "tests/test_api_save_config_merge.py" not in pr5144_set
    assert len(pr5144_plan.selected_files) < len(pr5152_plan.selected_files)


def test_content_addressed_ast_cache_invalidates_on_in_place_edit_and_syntax_error(
    tmp_path: Path,
) -> None:
    """In-place file edits at the same path immediately invalidate per-file AST caches."""
    repo = _make_mini_repo(tmp_path)
    _write(repo, "ui/src/components/Foo.tsx", "export const Foo = () => null;\n")
    _write(repo, "core/leaf_a.py", "VAL = 1\n")
    _write(repo, "core/leaf_b.py", "VAL = 2\n")
    _write(repo, "tests/test_dynamic.py", "import core.leaf_a\ndef test_ok():\n    assert core.leaf_a.VAL == 1\n")

    plan1 = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf_b.py"),
        repo_root=repo,
    )
    assert "tests/test_dynamic.py" not in plan1.selected_files

    # Rewrite tests/test_dynamic.py in place to import core.leaf_b and read ui/src/components/Foo.tsx.
    _write(
        repo,
        "tests/test_dynamic.py",
        "from pathlib import Path\nimport core.leaf_b\n"
        "def test_ok():\n    assert (Path(__file__).parents[1] / 'ui/src/components/Foo.tsx').exists()\n",
    )
    plan2 = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf_b.py"),
        repo_root=repo,
    )
    assert plan2.mode == "selected"
    assert "tests/test_dynamic.py" in plan2.selected_files

    ui_plan1 = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ui/src/components/Foo.tsx"),
        repo_root=repo,
    )
    assert ui_plan1.mode == "selected"
    assert "tests/test_dynamic.py" in ui_plan1.selected_files

    # Introducing a syntax error in place must fail closed on both paths (never served from cache).
    _write(repo, "tests/test_dynamic.py", "def broken(:\n")
    broken_py = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf_b.py"),
        repo_root=repo,
    )
    assert broken_py.mode == "full"
    assert "AST dependency graph failed" in broken_py.reason

    broken_ui = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("ui/src/components/Foo.tsx"),
        repo_root=repo,
    )
    assert broken_ui.mode == "full"
    assert "UI AST dependency scan failed" in broken_ui.reason


def test_source_prefilters_detect_popen_custom_env_and_escaped_ui_path_prefixes(
    tmp_path: Path,
) -> None:
    """Byte pre-filters never miss Popen(..., env=...) or escaped prefixes like '\\tui/...'."""
    from scripts.ci_python_tia import _analyze_repo_python_graph, select_ui_contract_tests

    repo = _make_mini_repo(tmp_path)
    _write(repo, "ui/src/App.tsx", "export const App = () => null;\n")
    _write(
        repo,
        "tests/test_popen_helper.py",
        "from my_runner import Popen\n"
        "def test_spawns():\n"
        "    Popen(['python', 'a.py'], env={'A': '1'})\n",
    )
    _write(
        repo,
        "tests/test_popen_attr.py",
        "import my_runner\n"
        "def test_spawns():\n"
        "    my_runner.Popen(['python', 'a.py'], env={'A': '1'})\n",
    )
    _write(
        repo,
        "tests/test_escaped_ui_ref.py",
        "def test_tsv_line():\n"
        "    row = 'M\\tui/src/App.tsx'\n"
        "    assert row.endswith('App.tsx')\n",
    )

    _, _, incomplete_files = _analyze_repo_python_graph(repo)
    assert "tests/test_popen_helper.py" in incomplete_files
    assert "tests/test_popen_attr.py" in incomplete_files

    discovered = [
        "tests/test_popen_helper.py",
        "tests/test_popen_attr.py",
        "tests/test_escaped_ui_ref.py",
    ]
    selected = select_ui_contract_tests(repo, ["ui/src/App.tsx"], discovered)
    assert "tests/test_escaped_ui_ref.py" in selected
