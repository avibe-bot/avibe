"""Soundness, fail-closed, gate-integrity, and telemetry tests for Python CI TIA."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml

from scripts.ci_docs_only import full, scope_of
from scripts.ci_fast_pr import LINUX, verify
from scripts.ci_python_tia import (
    DEFAULT_RUNTIME_MAP_PATH,
    MAX_SELECTED_FILES,
    MAX_SELECTED_WEIGHT_SECONDS,
    MAX_UNMEASURED_TEST_FILES,
    PRODUCT_TREE_GUARD_TESTS,
    RUNTIME_MAP_SCHEMA_VERSION,
    SCENARIO_CITATION_TEST,
    SQLITE_SESSIONS_STORE_TEST,
    TESTS_TREE_GUARD_TESTS,
    build_reverse_dependency_graph,
    collect_snapshot_file_digests,
    file_content_digest,
    load_runtime_coverage_map,
    select_ios_contract_tests,
    select_unit_tests,
)
from scripts.refresh_python_tia_runtime_map import (
    _fetch_run_logs,
    build_runtime_map,
    collect_git_commit_snapshot,
    main as refresh_runtime_map_main,
    parse_log_files,
    render_runtime_map_json,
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
        "vibe/__main__.py",
        "vibe/_fast_cli.py",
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
        "ui/src/i18n/en.json",
        "ui/src/App.tsx",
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
    }
    assert validate_unit_matrix(selected_outputs, mode="PR", portfolio=True) == []

    needs = {name: {"result": "success"} for name in LINUX}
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
        ("unit_total", json.dumps([8])),
    ):
        mutated = {**selected_outputs, key: bad_val}
        assert validate_unit_matrix(mutated, mode="PR", portfolio=True), (key, bad_val)

    # Full mode must reject non-empty unit_tia_files or 1-shard matrix.
    full_outputs = {
        "unit_shards": json.dumps(unit_shards(True)),
        "unit_total": json.dumps([8]),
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
    (tmp_path / "tests").mkdir()
    (tmp_path / "core").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "core" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "core" / "sample_telemetry_mod.py").write_text("X = 7\n", encoding="utf-8")
    (tmp_path / "tests" / "test_telemetry.py").write_text(
        "import os\nfrom core.sample_telemetry_mod import X\n"
        "def test_mod(tmp_path):\n    os.chdir(tmp_path)\n    assert X == 7\n",
        encoding="utf-8",
    )
    shutil.copyfile(ROOT / "scripts/ci_unit_test_shards.py", tmp_path / "scripts/ci_unit_test_shards.py")
    shutil.copyfile(ROOT / "scripts/ci_pytest_metrics.py", tmp_path / "scripts/ci_pytest_metrics.py")

    def _run(opt_in: str) -> dict:
        env = {
            **os.environ,
            "PYTHON": sys.executable,
            "CI_UNIT_TEST_PREFORK": "1",
            "CI_TEST_FILE_TIMEOUT_SECONDS": "15",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": "",
            "CI_TEST_METRICS_MODULES": opt_in,
        }
        res = subprocess.run(
            [sys.executable, str(ROOT / "scripts/ci_unit_test_lanes.py"), "0", "1", "1"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res.returncode == 0, res.stdout + res.stderr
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
    changes_out = wf["jobs"]["changes"]["outputs"]
    assert changes_out["unit_tia_mode"] == "${{ steps.scope.outputs.unit_tia_mode }}"
    assert changes_out["unit_tia_files"] == "${{ steps.scope.outputs.unit_tia_files }}"

    run_step = next(
        s for s in wf["jobs"]["unit-test-shards"]["steps"]
        if "scripts/ci_unit_test_lanes.py" in s.get("run", "")
    )
    assert run_step["env"]["CI_UNIT_TEST_SELECTED_FILES"] == "${{ needs.changes.outputs.unit_tia_files }}"
    assert run_step["env"]["CI_TEST_METRICS_MODULES"] == "${{ github.event_name == 'push' && '1' || '' }}"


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


def _write_runtime_map(
    repo: Path,
    *,
    measured: list[str],
    module_to_tests: dict[str, list[str]],
    unbounded: list[str] = (),
    source_run_id: int = 48220777861,
    source_commit: str = "5c4e4f62b996935c97ef74f056067416253900e3",
    max_bounded_tests: int = MAX_SELECTED_FILES,
) -> Path:
    idx_map = {t: i for i, t in enumerate(measured)}
    payload = {
        "schema_version": RUNTIME_MAP_SCHEMA_VERSION,
        "source_run_id": source_run_id,
        "source_commit": source_commit,
        "max_bounded_tests": max_bounded_tests,
        "measured_test_files": measured,
        "measured_test_digests": [file_content_digest(repo / t) for t in measured],
        "file_digests": collect_snapshot_file_digests(repo),
        "unbounded_modules": list(unbounded),
        "module_to_tests": {
            mod: sorted(idx_map[t] for t in tests)
            for mod, tests in module_to_tests.items()
        },
    }
    return _write(repo, DEFAULT_RUNTIME_MAP_PATH.as_posix(), render_runtime_map_json(payload))


def _make_coarse_hub_repo(tmp_path: Path, *, fanout: int = MAX_SELECTED_FILES + 5) -> tuple[Path, list[str]]:
    """Build a synthetic repo where static AST fans out > MAX_SELECTED_FILES through a coarse hub."""
    repo = _make_mini_repo(tmp_path)
    _write(repo, "core/lazy_leaf.py", "LEAF = 1\n")
    _write(
        repo,
        "core/coarse_hub.py",
        "def dispatch(kind):\n    if kind == 'leaf':\n        from core.lazy_leaf import LEAF\n        return LEAF\n    return 0\n",
    )
    _write(repo, "tests/test_lazy_leaf_runtime.py", "from core.coarse_hub import dispatch\ndef test_r():\n    assert dispatch('leaf') == 1\n")
    _write(repo, "tests/test_lazy_leaf_literal.py", "TARGET = 'core/lazy_leaf.py'\ndef test_lit():\n    assert TARGET\n")
    _write(repo, "tests/leaf_helper_mod.py", "from core.lazy_leaf import LEAF\n")
    _write(repo, "tests/test_via_helper.py", "from tests.leaf_helper_mod import LEAF\ndef test_h():\n    assert LEAF == 1\n")
    fanout_tests: list[str] = []
    for i in range(fanout):
        rel = f"tests/test_hub_{i:03d}.py"
        _write(repo, rel, "from core.coarse_hub import dispatch\ndef test_h():\n    assert dispatch('other') == 0\n")
        fanout_tests.append(rel)
    discovered = sorted(p.relative_to(repo).as_posix() for p in discover_unit_test_files(repo / "tests"))
    return repo, discovered


def test_runtime_map_unlocks_coarse_ast_fanout_and_unions_direct_and_helper_static(tmp_path: Path) -> None:
    """Bounded runtime coverage unlocks coarse-AST modules while still unioning direct/helper static refs."""
    repo, discovered = _make_coarse_hub_repo(tmp_path)

    # Without a runtime map, static AST closure fans out through coarse_hub.py -> full.
    static_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/lazy_leaf.py"),
        repo_root=repo,
    )
    assert static_plan.mode == "full"

    # With a runtime map recording only test_lazy_leaf_runtime.py, hybrid selection
    # unlocks selected mode AND unions direct literal & test-helper dependents.
    _write_runtime_map(
        repo,
        measured=discovered,
        module_to_tests={"core/lazy_leaf.py": ["tests/test_lazy_leaf_runtime.py"]},
        unbounded=["core/coarse_hub.py"],
    )
    hybrid_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/lazy_leaf.py"),
        repo_root=repo,
    )
    assert hybrid_plan.mode == "selected", hybrid_plan.reason
    assert "product-python[runtime+static]" in hybrid_plan.reason
    assert "tests/test_lazy_leaf_runtime.py" in hybrid_plan.selected_files
    assert "tests/test_lazy_leaf_literal.py" in hybrid_plan.selected_files
    assert "tests/test_via_helper.py" in hybrid_plan.selected_files
    assert "tests/test_device_import_integrity.py" in hybrid_plan.selected_files
    assert "tests/test_hub_000.py" not in hybrid_plan.selected_files


def test_runtime_map_unbounded_corrupt_and_stale_fail_closed(tmp_path: Path) -> None:
    """Unbounded modules, corrupt/symlinked runtime maps, and stale maps fail closed."""
    repo, discovered = _make_coarse_hub_repo(tmp_path / "unbounded")
    _write_runtime_map(
        repo,
        measured=discovered,
        module_to_tests={"core/lazy_leaf.py": ["tests/test_lazy_leaf_runtime.py"]},
        unbounded=["core/coarse_hub.py", "core/unrelated.py"],
    )
    # Even a module with zero static importers fails closed when marked unbounded.
    unbounded_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/unrelated.py"),
        repo_root=repo,
    )
    assert unbounded_plan.mode == "full"
    assert "exceeds" in unbounded_plan.reason

    # Corrupt / invalid runtime map shapes MUST fail closed to full.
    map_path = repo / DEFAULT_RUNTIME_MAP_PATH
    valid_digests = [file_content_digest(repo / t) for t in discovered]
    valid_file_digests = collect_snapshot_file_digests(repo)
    for bad_content in (
        "{not-json",
        json.dumps({"schema_version": 999}),
        json.dumps({
            "schema_version": RUNTIME_MAP_SCHEMA_VERSION,
            "source_run_id": 1,
            "source_commit": "abc",
            "max_bounded_tests": MAX_SELECTED_FILES - 1,
            "measured_test_files": discovered,
            "measured_test_digests": valid_digests,
            "file_digests": valid_file_digests,
            "unbounded_modules": [],
            "module_to_tests": {},
        }),
        json.dumps({
            "schema_version": RUNTIME_MAP_SCHEMA_VERSION,
            "source_run_id": 1,
            "source_commit": "abc",
            "max_bounded_tests": MAX_SELECTED_FILES,
            "measured_test_files": discovered,
            "measured_test_digests": valid_digests[:-1],
            "file_digests": valid_file_digests,
            "unbounded_modules": [],
            "module_to_tests": {},
        }),
        json.dumps({
            "schema_version": RUNTIME_MAP_SCHEMA_VERSION,
            "source_run_id": 1,
            "source_commit": "abc",
            "max_bounded_tests": MAX_SELECTED_FILES,
            "measured_test_files": discovered,
            "measured_test_digests": valid_digests,
            "file_digests": {"core/lazy_leaf.py": "not-a-hex-digest"},
            "unbounded_modules": [],
            "module_to_tests": {},
        }),
        json.dumps({
            "schema_version": RUNTIME_MAP_SCHEMA_VERSION,
            "source_run_id": 1,
            "source_commit": "abc",
            "max_bounded_tests": MAX_SELECTED_FILES,
            "measured_test_files": discovered,
            "measured_test_digests": valid_digests,
            "file_digests": valid_file_digests,
            "unbounded_modules": ["core/lazy_leaf.py"],
            "module_to_tests": {"core/lazy_leaf.py": [0]},
        }),
        json.dumps({
            "schema_version": RUNTIME_MAP_SCHEMA_VERSION,
            "source_run_id": 1,
            "source_commit": "abc",
            "max_bounded_tests": MAX_SELECTED_FILES,
            "measured_test_files": discovered,
            "measured_test_digests": valid_digests,
            "file_digests": valid_file_digests,
            "unbounded_modules": [],
            "module_to_tests": {"core/lazy_leaf.py": [len(discovered) + 5]},
        }),
    ):
        map_path.write_text(bad_content, encoding="utf-8")
        corrupt_plan = select_unit_tests(
            mode="PR",
            portfolio=True,
            unit_job_route="run",
            scope=_scope("core/lazy_leaf.py"),
            repo_root=repo,
        )
        assert corrupt_plan.mode == "full"
        assert "runtime coverage map invalid" in corrupt_plan.reason

    # Symlinked runtime map fails closed.
    target = tmp_path / "external_map.json"
    target.write_text("{}", encoding="utf-8")
    map_path.unlink()
    map_path.symlink_to(target)
    sym_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/lazy_leaf.py"),
        repo_root=repo,
    )
    assert sym_plan.mode == "full"
    assert "runtime coverage map invalid" in sym_plan.reason

    # Stale runtime map (> MAX_UNMEASURED_TEST_FILES unmeasured tests) falls back
    # to pure static-AST closure (so coarse-hub leaf fails closed to full).
    stale_repo, stale_disc = _make_coarse_hub_repo(tmp_path / "stale")
    _write_runtime_map(
        stale_repo,
        measured=stale_disc,
        module_to_tests={"core/lazy_leaf.py": ["tests/test_lazy_leaf_runtime.py"]},
        unbounded=["core/coarse_hub.py"],
    )
    for i in range(MAX_UNMEASURED_TEST_FILES + 1):
        _write(stale_repo, f"tests/test_extra_new_{i:03d}.py", "def test_ok():\n    assert True\n")
    stale_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/lazy_leaf.py"),
        repo_root=stale_repo,
    )
    assert stale_plan.mode == "full"


def test_runtime_map_includes_unmeasured_tests_and_handles_unobserved_or_pruned_modules(
    tmp_path: Path,
) -> None:
    """New unmeasured tests reaching the module are unioned; unobserved/pruned modules fall back to static."""
    repo, discovered = _make_coarse_hub_repo(tmp_path)
    _write_runtime_map(
        repo,
        measured=discovered,
        module_to_tests={"core/lazy_leaf.py": ["tests/test_lazy_leaf_runtime.py"]},
        unbounded=["core/coarse_hub.py"],
    )

    # Add two new unmeasured test files after the snapshot: one transitively reaches
    # core/lazy_leaf.py through coarse_hub.py, and one is completely unrelated.
    _write(
        repo,
        "tests/test_new_transitive.py",
        "from core.coarse_hub import dispatch\ndef test_new():\n    assert dispatch('leaf') == 1\n",
    )
    _write(repo, "tests/test_new_unrelated.py", "def test_other():\n    assert True\n")

    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/lazy_leaf.py"),
        repo_root=repo,
    )
    assert plan.mode == "selected", plan.reason
    assert "tests/test_new_transitive.py" in plan.selected_files
    assert "tests/test_new_unrelated.py" not in plan.selected_files

    # Brand-new product module absent from the runtime map falls back to static AST closure.
    _write(repo, "core/brand_new_leaf.py", "VAL = 9\n")
    _write(repo, "tests/test_brand_new_leaf.py", "from core.brand_new_leaf import VAL\ndef test_bn():\n    assert VAL == 9\n")
    new_mod_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/brand_new_leaf.py"),
        repo_root=repo,
    )
    assert new_mod_plan.mode == "selected", new_mod_plan.reason
    assert "tests/test_brand_new_leaf.py" in new_mod_plan.selected_files

    # If all recorded runtime tests for a module were deleted since the snapshot,
    # fall back to full static-AST closure (here fanning out > 80 -> full).
    (repo / "tests/test_lazy_leaf_runtime.py").unlink()
    pruned_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/lazy_leaf.py"),
        repo_root=repo,
    )
    assert pruned_plan.mode == "full"


def test_runtime_map_invalidates_changed_tests_and_intermediate_dependencies_since_snapshot(
    tmp_path: Path,
) -> None:
    """Changes to existing tests, intermediate modules, or baseline env since snapshot are never missed."""
    # Case 1: existing measured test modified after snapshot to start calling core.leaf via core.consumer.
    repo1 = _make_mini_repo(tmp_path / "case1")
    _write(repo1, "core/leaf.py", "VAL = 1\n")
    _write(
        repo1,
        "core/consumer.py",
        "def run(use_leaf=False):\n    if use_leaf:\n        from core.leaf import VAL\n        return VAL\n    return 0\n",
    )
    _write(repo1, "tests/test_leaf_direct.py", "from core.leaf import VAL\ndef test_l():\n    assert VAL == 1\n")
    _write(repo1, "tests/test_consumer.py", "from core.consumer import run\ndef test_c():\n    assert run(False) == 0\n")
    disc1 = sorted(p.relative_to(repo1).as_posix() for p in discover_unit_test_files(repo1 / "tests"))
    _write_runtime_map(
        repo1,
        measured=disc1,
        module_to_tests={
            "core/leaf.py": ["tests/test_leaf_direct.py"],
            "core/consumer.py": ["tests/test_consumer.py"],
        },
    )
    # Now test_consumer.py is edited AFTER the snapshot to exercise core.leaf via core.consumer.
    _write(repo1, "tests/test_consumer.py", "from core.consumer import run\ndef test_c():\n    assert run(True) == 1\n")
    plan1 = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf.py"),
        repo_root=repo1,
    )
    assert plan1.mode == "selected", plan1.reason
    assert "tests/test_leaf_direct.py" in plan1.selected_files
    assert "tests/test_consumer.py" in plan1.selected_files

    # Case 2: existing intermediate module core/consumer.py modified after snapshot while test_consumer.py is untouched.
    repo2 = _make_mini_repo(tmp_path / "case2")
    _write(repo2, "core/leaf.py", "VAL = 1\n")
    _write(repo2, "core/consumer.py", "def run():\n    return 0\n")
    _write(repo2, "tests/test_leaf_direct.py", "from core.leaf import VAL\ndef test_l():\n    assert VAL == 1\n")
    _write(repo2, "tests/test_consumer.py", "from core.consumer import run\ndef test_c():\n    assert run() >= 0\n")
    disc2 = sorted(p.relative_to(repo2).as_posix() for p in discover_unit_test_files(repo2 / "tests"))
    _write_runtime_map(
        repo2,
        measured=disc2,
        module_to_tests={
            "core/leaf.py": ["tests/test_leaf_direct.py"],
            "core/consumer.py": ["tests/test_consumer.py"],
        },
    )
    _write(repo2, "core/consumer.py", "from core.leaf import VAL\ndef run():\n    return VAL\n")
    plan2 = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf.py"),
        repo_root=repo2,
    )
    assert plan2.mode == "selected", plan2.reason
    assert "tests/test_leaf_direct.py" in plan2.selected_files
    assert "tests/test_consumer.py" in plan2.selected_files

    # Case 3: unbounded intermediate module modified after snapshot -> fails closed to full.
    repo3, disc3 = _make_coarse_hub_repo(tmp_path / "case3")
    _write_runtime_map(
        repo3,
        measured=disc3,
        module_to_tests={"core/lazy_leaf.py": ["tests/test_lazy_leaf_runtime.py"]},
        unbounded=["core/coarse_hub.py"],
    )
    _write(
        repo3,
        "core/coarse_hub.py",
        "def dispatch(kind):\n    from core.lazy_leaf import LEAF\n    return LEAF if kind == 'leaf' else 0\n",
    )
    plan3 = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/lazy_leaf.py"),
        repo_root=repo3,
    )
    assert plan3.mode == "full"

    # Case 3b: config/ flag module modified after snapshot (controlling a branch, not importing leaf)
    # invalidates the snapshot so the consumer test is selected via static-AST fallback.
    repo3b = _make_mini_repo(tmp_path / "case3b")
    _write(repo3b, "config/__init__.py", "")
    _write(repo3b, "config/flags.py", "ENABLED = False\n")
    _write(repo3b, "core/leaf.py", "VAL = 7\n")
    _write(
        repo3b,
        "core/consumer.py",
        "from config.flags import ENABLED\n"
        "def run():\n"
        "    if ENABLED:\n"
        "        from core.leaf import VAL\n"
        "        return VAL\n"
        "    return 0\n",
    )
    _write(repo3b, "tests/test_leaf_direct.py", "from core.leaf import VAL\ndef test_l():\n    assert VAL == 7\n")
    _write(repo3b, "tests/test_consumer.py", "from core.consumer import run\ndef test_c():\n    assert run() >= 0\n")
    disc3b = sorted(p.relative_to(repo3b).as_posix() for p in discover_unit_test_files(repo3b / "tests"))
    _write_runtime_map(
        repo3b,
        measured=disc3b,
        module_to_tests={
            "core/leaf.py": ["tests/test_leaf_direct.py"],
            "core/consumer.py": ["tests/test_consumer.py"],
        },
    )
    _write(repo3b, "config/flags.py", "ENABLED = True\n")
    plan3b = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf.py"),
        repo_root=repo3b,
    )
    assert plan3b.mode == "selected", plan3b.reason
    assert "tests/test_leaf_direct.py" in plan3b.selected_files
    assert "tests/test_consumer.py" in plan3b.selected_files

    # Case 3c: newly added product module after snapshot satisfies a previously caught
    # `ImportError` in an unchanged consumer -> invalidates snapshot -> static fallback.
    repo3c = _make_mini_repo(tmp_path / "case3c")
    _write(repo3c, "core/leaf.py", "VAL = 9\n")
    _write(
        repo3c,
        "core/consumer.py",
        "def run():\n"
        "    try:\n"
        "        import core.optional\n"
        "    except ImportError:\n"
        "        return 0\n"
        "    from core.leaf import VAL\n"
        "    return VAL\n",
    )
    _write(repo3c, "tests/test_leaf_direct.py", "from core.leaf import VAL\ndef test_l():\n    assert VAL == 9\n")
    _write(repo3c, "tests/test_consumer.py", "from core.consumer import run\ndef test_c():\n    assert run() >= 0\n")
    disc3c = sorted(p.relative_to(repo3c).as_posix() for p in discover_unit_test_files(repo3c / "tests"))
    _write_runtime_map(
        repo3c,
        measured=disc3c,
        module_to_tests={
            "core/leaf.py": ["tests/test_leaf_direct.py"],
            "core/consumer.py": ["tests/test_consumer.py"],
        },
    )
    _write(repo3c, "core/optional.py", "PRESENT = True\n")
    plan3c = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf.py"),
        repo_root=repo3c,
    )
    assert plan3c.mode == "selected", plan3c.reason
    assert "tests/test_leaf_direct.py" in plan3c.selected_files
    assert "tests/test_consumer.py" in plan3c.selected_files

    # Case 4: baseline test support file (tests/conftest.py) modified after snapshot -> invalidates snapshot -> static fallback.
    repo4, disc4 = _make_coarse_hub_repo(tmp_path / "case4")
    _write(repo4, "tests/conftest.py", "# initial\n")
    _write_runtime_map(
        repo4,
        measured=disc4,
        module_to_tests={"core/lazy_leaf.py": ["tests/test_lazy_leaf_runtime.py"]},
        unbounded=["core/coarse_hub.py"],
    )
    _write(repo4, "tests/conftest.py", "# changed baseline fixture\n")
    plan4 = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/lazy_leaf.py"),
        repo_root=repo4,
    )
    assert plan4.mode == "full"

    # Case 5: non-test dependency deleted after snapshot (e.g. flipping `try: import old except ImportError: import leaf`).
    repo5 = _make_mini_repo(tmp_path / "case5")
    _write(repo5, "core/old_feature.py", "OLD = 1\n")
    _write(repo5, "core/leaf.py", "VAL = 2\n")
    _write(
        repo5,
        "core/consumer.py",
        "def run():\n    try:\n        from core.old_feature import OLD\n        return OLD\n    except ImportError:\n        from core.leaf import VAL\n        return VAL\n",
    )
    _write(repo5, "tests/test_leaf_direct.py", "from core.leaf import VAL\ndef test_l():\n    assert VAL == 2\n")
    _write(repo5, "tests/test_consumer.py", "from core.consumer import run\ndef test_c():\n    assert run() in (1, 2)\n")
    disc5 = sorted(p.relative_to(repo5).as_posix() for p in discover_unit_test_files(repo5 / "tests"))
    _write_runtime_map(
        repo5,
        measured=disc5,
        module_to_tests={
            "core/old_feature.py": ["tests/test_consumer.py"],
            "core/consumer.py": ["tests/test_consumer.py"],
            "core/leaf.py": ["tests/test_leaf_direct.py"],
        },
    )
    # Delete core/old_feature.py (already merged on master before the leaf-only PR).
    (repo5 / "core/old_feature.py").unlink()
    plan5 = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf.py"),
        repo_root=repo5,
    )
    assert plan5.mode == "selected", plan5.reason
    assert "tests/test_leaf_direct.py" in plan5.selected_files
    assert "tests/test_consumer.py" in plan5.selected_files


def test_runtime_map_propagates_subprocess_and_main_script_launchers(tmp_path: Path) -> None:
    """Modules executed in child subprocesses (at any import depth) inherit their launcher's runtime tests."""
    repo = _make_mini_repo(tmp_path)
    _write(repo, "core/workers/__init__.py", "")
    _write(repo, "core/workers/worker_leaf.py", "MAGIC = 7\n")
    _write(repo, "core/workers/worker_mid.py", "from .worker_leaf import MAGIC\ndef get_magic():\n    return MAGIC\n")
    _write(
        repo,
        "core/workers/worker_main.py",
        "from .worker_mid import get_magic\nif __name__ == '__main__':\n    print(get_magic())\n",
    )
    _write(
        repo,
        "core/workers/launcher.py",
        "import subprocess, sys\ndef run():\n    return subprocess.run([sys.executable, '-m', 'core.workers.worker_main'])\n",
    )
    _write(repo, "tests/test_worker_unit.py", "from core.workers.worker_leaf import MAGIC\ndef test_u():\n    assert MAGIC == 7\n")
    _write(repo, "tests/test_launcher_subproc.py", "from core.workers.launcher import run\ndef test_l():\n    assert callable(run)\n")
    discovered = sorted(p.relative_to(repo).as_posix() for p in discover_unit_test_files(repo / "tests"))

    # In master, test_launcher_subproc.py ran worker_main.py in a child process,
    # so only launcher.py (not worker_main, worker_mid, or worker_leaf) appeared in its sys.modules.
    _write_runtime_map(
        repo,
        measured=discovered,
        module_to_tests={
            "core/workers/worker_leaf.py": ["tests/test_worker_unit.py"],
            "core/workers/worker_mid.py": ["tests/test_worker_unit.py"],
            "core/workers/worker_main.py": ["tests/test_worker_unit.py"],
            "core/workers/launcher.py": ["tests/test_launcher_subproc.py"],
        },
    )

    for edited in ("core/workers/worker_main.py", "core/workers/worker_mid.py", "core/workers/worker_leaf.py"):
        plan = select_unit_tests(
            mode="PR",
            portfolio=True,
            unit_job_route="run",
            scope=_scope(edited),
            repo_root=repo,
        )
        assert plan.mode == "selected", (edited, plan.reason)
        assert "tests/test_worker_unit.py" in plan.selected_files
        assert "tests/test_launcher_subproc.py" in plan.selected_files

    # When the subprocess launcher is unbounded, any module under the worker fails closed.
    _write_runtime_map(
        repo,
        measured=discovered,
        module_to_tests={
            "core/workers/worker_leaf.py": ["tests/test_worker_unit.py"],
            "core/workers/worker_mid.py": ["tests/test_worker_unit.py"],
            "core/workers/worker_main.py": ["tests/test_worker_unit.py"],
        },
        unbounded=["core/workers/launcher.py"],
    )
    for edited in ("core/workers/worker_main.py", "core/workers/worker_mid.py", "core/workers/worker_leaf.py"):
        plan = select_unit_tests(
            mode="PR",
            portfolio=True,
            unit_job_route="run",
            scope=_scope(edited),
            repo_root=repo,
        )
        assert plan.mode == "full", (edited, plan)
        assert "subprocess/script caller" in plan.reason


def test_runtime_map_propagates_dynamic_imports_and_nested_subprocess_launchers(
    tmp_path: Path,
) -> None:
    """Dynamic imports in workers and nested launcher -> launcher -> worker chains reach a fixed point."""
    repo = _make_mini_repo(tmp_path)
    _write(repo, "core/nested/__init__.py", "")
    _write(repo, "core/nested/dyn_leaf.py", "ANSWER = 99\n")
    _write(
        repo,
        "core/nested/worker.py",
        "import importlib\n"
        "if __name__ == '__main__':\n"
        "    print(importlib.import_module('core.nested.dyn_leaf').ANSWER)\n",
    )
    _write(
        repo,
        "core/nested/mid_launcher.py",
        "import subprocess, sys\n"
        "def run_worker():\n"
        "    return subprocess.run([sys.executable, '-m', 'core.nested.worker'])\n"
        "if __name__ == '__main__':\n"
        "    run_worker()\n",
    )
    _write(
        repo,
        "core/nested/outer_launcher.py",
        "import subprocess, sys\n"
        "def run_outer():\n"
        "    return subprocess.run([sys.executable, '-m', 'core.nested.mid_launcher'])\n",
    )
    _write(repo, "tests/test_dyn_leaf.py", "from core.nested.dyn_leaf import ANSWER\ndef test_a():\n    assert ANSWER == 99\n")
    _write(repo, "tests/test_mid_launcher.py", "from core.nested.mid_launcher import run_worker\ndef test_m():\n    assert callable(run_worker)\n")
    _write(repo, "tests/test_outer_launcher.py", "from core.nested.outer_launcher import run_outer\ndef test_o():\n    assert callable(run_outer)\n")
    discovered = sorted(p.relative_to(repo).as_posix() for p in discover_unit_test_files(repo / "tests"))

    _write_runtime_map(
        repo,
        measured=discovered,
        module_to_tests={
            "core/nested/dyn_leaf.py": ["tests/test_dyn_leaf.py"],
            "core/nested/mid_launcher.py": ["tests/test_mid_launcher.py"],
            "core/nested/outer_launcher.py": ["tests/test_outer_launcher.py"],
        },
    )

    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/nested/dyn_leaf.py"),
        repo_root=repo,
    )
    assert plan.mode == "selected", plan.reason
    assert "tests/test_dyn_leaf.py" in plan.selected_files
    assert "tests/test_mid_launcher.py" in plan.selected_files
    assert "tests/test_outer_launcher.py" in plan.selected_files

    # Also verify path-based worker WITHOUT `__main__` guard AND a launcher under scripts/.
    repo2 = _make_mini_repo(tmp_path / "path_and_scripts")
    _write(repo2, "core/sub/__init__.py", "")
    _write(repo2, "core/sub/leaf.py", "V = 5\n")
    _write(repo2, "core/sub/plain_worker.py", "from core.sub.leaf import V\nprint(V)\n")
    _write(
        repo2,
        "scripts/worker_launcher.py",
        "import subprocess, sys\nfrom pathlib import Path\n"
        "def launch():\n"
        "    return subprocess.run([sys.executable, str(Path('core/sub/plain_worker.py'))])\n",
    )
    _write(repo2, "tests/test_leaf_only.py", "from core.sub.leaf import V\ndef test_v():\n    assert V == 5\n")
    _write(
        repo2,
        "tests/test_script_launcher.py",
        "from scripts.worker_launcher import launch\ndef test_sl():\n    assert callable(launch)\n",
    )
    disc2 = sorted(p.relative_to(repo2).as_posix() for p in discover_unit_test_files(repo2 / "tests"))
    _write_runtime_map(
        repo2,
        measured=disc2,
        module_to_tests={"core/sub/leaf.py": ["tests/test_leaf_only.py"]},
    )
    plan2 = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/sub/leaf.py"),
        repo_root=repo2,
    )
    assert plan2.mode == "selected", plan2.reason
    assert "tests/test_leaf_only.py" in plan2.selected_files
    assert "tests/test_script_launcher.py" in plan2.selected_files

    # Also verify: (a) product launcher -> subprocess scripts/worker.py -> core/leaf.py,
    # and (b) package `-m core.pkg_worker` resolving to `core/pkg_worker/__main__.py`.
    repo3 = _make_mini_repo(tmp_path / "script_worker_and_pkg_main")
    _write(repo3, "core/pkg_worker/__init__.py", "")
    _write(repo3, "core/leaf_a.py", "A = 1\n")
    _write(repo3, "core/leaf_b.py", "B = 2\n")
    _write(repo3, "scripts/leaf_worker.py", "from core.leaf_a import A\nprint(A)\n")
    _write(
        repo3,
        "core/script_runner.py",
        "import subprocess, sys\n"
        "def run_script():\n"
        "    return subprocess.run([sys.executable, 'scripts/leaf_worker.py'])\n",
    )
    _write(repo3, "core/pkg_worker/__main__.py", "from core.leaf_b import B\nprint(B)\n")
    _write(
        repo3,
        "core/pkg_runner.py",
        "import subprocess, sys\n"
        "def run_pkg():\n"
        "    return subprocess.run([sys.executable, '-m', 'core.pkg_worker'])\n",
    )
    _write(repo3, "tests/test_leaf_a.py", "from core.leaf_a import A\ndef test_a():\n    assert A == 1\n")
    _write(repo3, "tests/test_leaf_b.py", "from core.leaf_b import B\ndef test_b():\n    assert B == 2\n")
    _write(repo3, "tests/test_script_runner.py", "from core.script_runner import run_script\ndef test_sr():\n    assert callable(run_script)\n")
    _write(repo3, "tests/test_pkg_runner.py", "from core.pkg_runner import run_pkg\ndef test_pr():\n    assert callable(run_pkg)\n")
    disc3 = sorted(p.relative_to(repo3).as_posix() for p in discover_unit_test_files(repo3 / "tests"))
    _write_runtime_map(
        repo3,
        measured=disc3,
        module_to_tests={
            "core/leaf_a.py": ["tests/test_leaf_a.py"],
            "core/leaf_b.py": ["tests/test_leaf_b.py"],
            "core/script_runner.py": ["tests/test_script_runner.py"],
            "core/pkg_runner.py": ["tests/test_pkg_runner.py"],
        },
    )
    plan3a = select_unit_tests(
        mode="PR", portfolio=True, unit_job_route="run", scope=_scope("core/leaf_a.py"), repo_root=repo3
    )
    assert plan3a.mode == "selected", plan3a.reason
    assert "tests/test_leaf_a.py" in plan3a.selected_files
    assert "tests/test_script_runner.py" in plan3a.selected_files

    plan3b = select_unit_tests(
        mode="PR", portfolio=True, unit_job_route="run", scope=_scope("core/leaf_b.py"), repo_root=repo3
    )
    assert plan3b.mode == "selected", plan3b.reason
    assert "tests/test_leaf_b.py" in plan3b.selected_files
    assert "tests/test_pkg_runner.py" in plan3b.selected_files

    # Also verify: (c) package `-m core.pkg_init_worker` where `__init__.py` imports leaf
    # and `__main__.py` is empty, and (d) test-defined subprocess launcher (`python -c`)
    # importing a consumer without a `__main__` guard.
    repo4 = _make_mini_repo(tmp_path / "pkg_init_and_test_launcher")
    _write(repo4, "core/leaf_c.py", "C = 3\n")
    _write(repo4, "core/pkg_init_worker/__init__.py", "from core.leaf_c import C\nprint(C)\n")
    _write(repo4, "core/pkg_init_worker/__main__.py", "")
    _write(
        repo4,
        "core/pkg_init_runner.py",
        "import subprocess, sys\n"
        "def run():\n"
        "    return subprocess.run([sys.executable, '-m', 'core.pkg_init_worker'])\n",
    )
    _write(repo4, "core/leaf_d.py", "D = 4\n")
    _write(repo4, "core/leaf_d_consumer.py", "from core.leaf_d import D\nVALUE = D + 1\n")
    _write(repo4, "tests/test_leaf_c.py", "from core.leaf_c import C\ndef test_c():\n    assert C == 3\n")
    _write(
        repo4,
        "tests/test_pkg_init_runner.py",
        "from core.pkg_init_runner import run\ndef test_r():\n    assert callable(run)\n",
    )
    _write(repo4, "tests/test_leaf_d.py", "from core.leaf_d import D\ndef test_d():\n    assert D == 4\n")
    _write(
        repo4,
        "tests/test_inline_child.py",
        "import subprocess, sys\n"
        "def test_child():\n"
        "    cmd = [sys.executable, '-c', 'from core.leaf_d_consumer import VALUE; print(VALUE)']\n"
        "    assert cmd\n",
    )
    disc4 = sorted(p.relative_to(repo4).as_posix() for p in discover_unit_test_files(repo4 / "tests"))
    _write_runtime_map(
        repo4,
        measured=disc4,
        module_to_tests={
            "core/leaf_c.py": ["tests/test_leaf_c.py"],
            "core/pkg_init_runner.py": ["tests/test_pkg_init_runner.py"],
            "core/leaf_d.py": ["tests/test_leaf_d.py"],
        },
    )
    plan4c = select_unit_tests(
        mode="PR", portfolio=True, unit_job_route="run", scope=_scope("core/leaf_c.py"), repo_root=repo4
    )
    assert plan4c.mode == "selected", plan4c.reason
    assert "tests/test_leaf_c.py" in plan4c.selected_files
    assert "tests/test_pkg_init_runner.py" in plan4c.selected_files

    plan4d = select_unit_tests(
        mode="PR", portfolio=True, unit_job_route="run", scope=_scope("core/leaf_d.py"), repo_root=repo4
    )
    assert plan4d.mode == "selected", plan4d.reason
    assert "tests/test_leaf_d.py" in plan4d.selected_files
    assert "tests/test_inline_child.py" in plan4d.selected_files

    # Also verify: (e) shell-form subprocess `-m` invocation (`sys.executable + " -m core.shell_worker"`).
    repo5 = _make_mini_repo(tmp_path / "shell_dash_m")
    _write(repo5, "core/leaf_e.py", "E = 5\n")
    _write(repo5, "core/shell_worker.py", "from core.leaf_e import E\nprint(E)\n")
    _write(
        repo5,
        "core/shell_launcher.py",
        "import subprocess, sys\n"
        "def run_shell():\n"
        "    return subprocess.check_output(sys.executable + ' -m core.shell_worker', shell=True)\n",
    )
    _write(repo5, "tests/test_leaf_e.py", "from core.leaf_e import E\ndef test_e():\n    assert E == 5\n")
    _write(
        repo5,
        "tests/test_shell_launcher.py",
        "from core.shell_launcher import run_shell\ndef test_sl():\n    assert callable(run_shell)\n",
    )
    disc5 = sorted(p.relative_to(repo5).as_posix() for p in discover_unit_test_files(repo5 / "tests"))
    _write_runtime_map(
        repo5,
        measured=disc5,
        module_to_tests={
            "core/leaf_e.py": ["tests/test_leaf_e.py"],
            "core/shell_launcher.py": ["tests/test_shell_launcher.py"],
        },
    )
    plan5 = select_unit_tests(
        mode="PR", portfolio=True, unit_job_route="run", scope=_scope("core/leaf_e.py"), repo_root=repo5
    )
    assert plan5.mode == "selected", plan5.reason
    assert "tests/test_leaf_e.py" in plan5.selected_files
    assert "tests/test_shell_launcher.py" in plan5.selected_files


def test_real_repo_runtime_map_integrity_and_hybrid_selection() -> None:
    """Checked-in runtime map validates cleanly and unlocks bounded product files while failing closed on hubs."""
    rt_path = ROOT / DEFAULT_RUNTIME_MAP_PATH
    rt_map = load_runtime_coverage_map(rt_path)
    assert rt_map is not None
    assert len(rt_map.measured_test_files) >= 1000
    assert rt_map.unbounded_modules.isdisjoint(rt_map.module_to_tests)
    # Baseline conftest imports must be classified as unbounded (never narrowed).
    assert "vibe/__init__.py" in rt_map.unbounded_modules
    assert "vibe/desktop_runtime.py" in rt_map.unbounded_modules
    assert "core/delivery_target.py" in rt_map.unbounded_modules

    # Previously coarse-AST-blocked leaf product module is now unlocked by hybrid TIA.
    slack_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("modules/im/slack.py"),
        repo_root=ROOT,
    )
    assert slack_plan.mode == "selected", slack_plan.reason
    assert "product-python[runtime+static]" in slack_plan.reason
    assert len(slack_plan.selected_files) <= MAX_SELECTED_FILES
    assert slack_plan.estimated_weight_seconds <= MAX_SELECTED_WEIGHT_SECONDS
    assert "tests/test_device_import_integrity.py" in slack_plan.selected_files

    # High-fanout module stays fail-closed to full.
    hub_plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/delivery_target.py"),
        repo_root=ROOT,
    )
    assert hub_plan.mode == "full"
    assert "exceeds" in hub_plan.reason


def test_refresh_python_tia_runtime_map_parses_logs_and_validates(tmp_path: Path) -> None:
    """refresh_python_tia_runtime_map.py builds valid compact maps and rejects malformed/incomplete logs."""
    repo = tmp_path / "repo"
    _write(repo, "tests/test_alpha.py", "def test_a():\n    assert True\n")
    _write(repo, "tests/test_beta.py", "def test_b():\n    assert True\n")
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "shard-0.log").write_text(
        "prefix CI_TEST_METRICS "
        + json.dumps({
            "file": "tests/test_alpha.py",
            "loaded_repo_modules": ["core/leaf.py", "tests/test_alpha.py", "scripts/ci_pytest_metrics.py"],
        })
        + "\n",
        encoding="utf-8",
    )
    (logs / "shard-1.log").write_text(
        "CI_TEST_METRICS "
        + json.dumps({
            "file": "tests/test_beta.py",
            "loaded_repo_modules": ["core/leaf.py", "modules/other.py", "tests/test_beta.py"],
        })
        + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "runtime.json"
    rc = refresh_runtime_map_main([
        "--logs-dir", str(logs),
        "--source-commit", "deadbeef",
        "--source-run-id-meta", "12345",
        "--repo-root", str(repo),
        "--output", str(out),
    ])
    assert rc == 0
    loaded = load_runtime_coverage_map(out)
    assert loaded is not None
    assert loaded.source_run_id == 12345
    assert loaded.source_commit == "deadbeef"
    assert loaded.measured_test_files == frozenset({"tests/test_alpha.py", "tests/test_beta.py"})
    assert loaded.module_to_tests["core/leaf.py"] == frozenset({"tests/test_alpha.py", "tests/test_beta.py"})
    assert loaded.module_to_tests["modules/other.py"] == frozenset({"tests/test_beta.py"})
    # Non-product modules (tests/*, scripts/*) are excluded from the compact map.
    assert "tests/test_alpha.py" not in loaded.module_to_tests
    assert "scripts/ci_pytest_metrics.py" not in loaded.module_to_tests

    # High-fanout module (> max_bounded_tests) is routed to unbounded_modules.
    many_telemetry = {
        f"tests/test_m_{i:03d}.py": {"core/wide.py", "core/narrow.py"} if i == 0 else {"core/wide.py"}
        for i in range(MAX_SELECTED_FILES + 2)
    }
    many_digests = {t: "0123456789abcdef" for t in many_telemetry}
    built = build_runtime_map(
        many_telemetry,
        source_run_id=9,
        source_commit="abc",
        measured_test_digests=many_digests,
        file_digests={},
    )
    assert "core/wide.py" in built["unbounded_modules"]
    assert "core/wide.py" not in built["module_to_tests"]
    assert built["module_to_tests"]["core/narrow.py"] == [0]

    # Missing loaded_repo_modules field or duplicate test files are rejected.
    bad_log = tmp_path / "bad.log"
    bad_log.write_text('CI_TEST_METRICS {"file": "tests/test_alpha.py"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="missing 'loaded_repo_modules'"):
        parse_log_files([bad_log])

    # Incomplete coverage fails without --allow-incomplete.
    _write(repo, "tests/test_gamma.py", "def test_g():\n    assert True\n")
    assert refresh_runtime_map_main([
        "--logs-dir", str(logs),
        "--repo-root", str(repo),
        "--output", str(tmp_path / "incomplete.json"),
    ]) == 1


def test_refresh_runtime_map_hashes_source_commit_not_newer_working_tree(tmp_path: Path) -> None:
    """In a git repo, refreshing from an older source_commit hashes that exact commit, not newer HEAD."""
    from tests.test_ci_docs_only import commit, make_repo, write

    repo = make_repo(tmp_path / "git_repo")
    write(repo, "core/__init__.py", "")
    write(repo, "core/leaf.py", "VAL = 1\n")
    write(repo, "core/consumer.py", "def run():\n    return 0\n")
    write(repo, "tests/__init__.py", "")
    write(repo, "tests/test_leaf.py", "from core.leaf import VAL\ndef test_l():\n    assert VAL == 1\n")
    write(repo, "tests/test_consumer.py", "from core.consumer import run\ndef test_c():\n    assert run() >= 0\n")
    commit(repo)
    rev1 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    # Subsequent commit on master wires core/consumer.py -> core/leaf.py.
    write(repo, "core/consumer.py", "from core.leaf import VAL\ndef run():\n    return VAL\n")
    commit(repo)

    # Telemetry was captured at rev1 (before consumer imported leaf).
    logs = tmp_path / "logs_rev1"
    logs.mkdir()
    (logs / "shard-0.log").write_text(
        "\n".join([
            "CI_TEST_METRICS " + json.dumps({"file": "tests/test_leaf.py", "loaded_repo_modules": ["core/leaf.py"]}),
            "CI_TEST_METRICS " + json.dumps({"file": "tests/test_consumer.py", "loaded_repo_modules": ["core/consumer.py"]}),
        ])
        + "\n",
        encoding="utf-8",
    )

    out = repo / DEFAULT_RUNTIME_MAP_PATH
    rc = refresh_runtime_map_main([
        "--logs-dir", str(logs),
        "--source-commit", rev1,
        "--source-run-id-meta", "999",
        "--repo-root", str(repo),
        "--output", str(out),
    ])
    assert rc == 0

    # Because digests came from rev1, TIA at rev2 detects that core/consumer.py drifted
    # since rev1 and MUST select tests/test_consumer.py when core/leaf.py changes.
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf.py"),
        repo_root=repo,
    )
    assert plan.mode == "selected", plan.reason
    assert "tests/test_leaf.py" in plan.selected_files
    assert "tests/test_consumer.py" in plan.selected_files

    # Unknown source_commit in a git repo fails closed rather than silently hashing HEAD.
    assert refresh_runtime_map_main([
        "--logs-dir", str(logs),
        "--source-commit", "0" * 40,
        "--repo-root", str(repo),
        "--output", str(tmp_path / "missing_commit.json"),
    ]) == 1


def test_runtime_map_preserves_transitive_coverage_for_sys_modules_restoring_tests(
    tmp_path: Path,
) -> None:
    """Tests that restore/evict sys.modules (e.g. patch.dict(sys.modules, ...)) retain transitive static coverage."""
    repo = _make_mini_repo(tmp_path)
    _write(repo, "core/leaf.py", "VAL = 42\n")
    _write(repo, "core/consumer.py", "from core.leaf import VAL\ndef get_val():\n    return VAL\n")
    _write(repo, "tests/test_leaf_direct.py", "from core.leaf import VAL\ndef test_l():\n    assert VAL == 42\n")
    _write(
        repo,
        "tests/test_consumer_patched.py",
        "import sys\nfrom unittest.mock import patch\n"
        "def test_c():\n"
        "    with patch.dict(sys.modules, {}, clear=False):\n"
        "        from core.consumer import get_val\n"
        "        assert get_val() == 42\n",
    )
    disc = sorted(p.relative_to(repo).as_posix() for p in discover_unit_test_files(repo / "tests"))

    # Because patch.dict(sys.modules, {}, clear=False) evicted core.consumer and core.leaf
    # on context exit, end-of-file telemetry recorded neither module for test_consumer_patched.py.
    _write_runtime_map(
        repo,
        measured=disc,
        module_to_tests={"core/leaf.py": ["tests/test_leaf_direct.py"]},
    )

    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=_scope("core/leaf.py"),
        repo_root=repo,
    )
    assert plan.mode == "selected", plan.reason
    assert "tests/test_leaf_direct.py" in plan.selected_files
    assert "tests/test_consumer_patched.py" in plan.selected_files


def test_refresh_runtime_map_streams_full_git_snapshot_and_uses_gh_run_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full-repo git cat-file batching never deadlocks and _fetch_run_logs uses portable `gh run view --log`."""
    # Exercise full-repo blob streaming across all 1,100+ tests and 900+ non-test files at HEAD.
    discovered = sorted(p.relative_to(ROOT).as_posix() for p in discover_unit_test_files(ROOT / "tests"))
    measured_digests, file_digests, git_discovered = collect_git_commit_snapshot(ROOT, "HEAD", discovered)
    assert len(measured_digests) == len(discovered)
    assert len(file_digests) >= 900
    assert set(discovered) <= git_discovered

    # Verify _fetch_run_logs calls `gh run view --job --log` (never `--allow-escape-sequences`).
    seen_commands: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs) -> subprocess.CompletedProcess[str]:
        seen_commands.append(list(cmd))
        if cmd[:2] == ["gh", "api"] and cmd[2].endswith("/runs/42"):
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"conclusion": "success", "head_branch": "master", "head_sha": "abc123"}), stderr=""
            )
        if cmd[:2] == ["gh", "api"] and "/jobs" in cmd[2]:
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout=json.dumps({
                    "jobs": [{"id": 777, "name": "unit-tests (Python 3.12, 0/1)", "conclusion": "success"}],
                }),
                stderr="",
            )
        if cmd[:3] == ["gh", "run", "view"]:
            log_line = "CI_TEST_METRICS " + json.dumps({"file": "tests/test_a.py", "loaded_repo_modules": ["core/a.py"]})
            return subprocess.CompletedProcess(cmd, 0, stdout=log_line + "\n", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr("scripts.refresh_python_tia_runtime_map.subprocess.run", fake_run)
    sha, records = _fetch_run_logs(repo="avibe-bot/avibe", run_id=42, python_version="3.12")
    assert sha == "abc123"
    assert records == {"tests/test_a.py": {"core/a.py"}}
    assert any(cmd[:3] == ["gh", "run", "view"] and "--log" in cmd for cmd in seen_commands)
    assert all("--allow-escape-sequences" not in cmd for cmd in seen_commands)
