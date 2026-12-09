"""Soundness and fail-closed tests for Python TIA runtime-map drift verification."""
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
    has_identical_normalized_ast,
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


def test_normalized_ast_ignores_only_comments_and_formatting() -> None:
    before = b"""# old comment
from core.alpha import a, b

def compute(x: int) -> int:
    return a + b + x
"""
    after = b"""# updated comment explaining why

from core.alpha import (
    a,
    b,
)


def compute(
    x: int,
) -> int:
    # inline comment
    return (a + b) + x
"""
    assert has_identical_normalized_ast(before, after, rel_path="core/mod.py") is True


@pytest.mark.parametrize(
    ("label", "before", "after"),
    [
        ("value_change", "ENABLED = False\n", "ENABLED = True\n"),
        ("docstring_change", '"""old"""\nX = 1\n', '"""new"""\nX = 1\n'),
        ("added_top_level_import", "import os\n", "import os\nimport json\n"),
        ("added_local_import", "def f():\n    return 1\n", "def f():\n    import core.leaf\n    return 1\n"),
        ("dynamic_import_added", "def f(m):\n    return m\n", "def f(m):\n    return __import__(m)\n"),
        ("annotation_change", "def f(x: int):\n    return x\n", "def f(x: str):\n    return x\n"),
        ("decorator_change", "def f():\n    return 1\n", "@dec\ndef f():\n    return 1\n"),
        ("dunder_all_change", "__all__ = ['a']\n", "__all__ = ['a', 'b']\n"),
        ("control_flow_change", "def f(x):\n    return x\n", "def f(x):\n    if x:\n        return x\n    return 0\n"),
    ],
)
def test_normalized_ast_detects_any_code_or_literal_change(label: str, before: str, after: str) -> None:
    assert (
        has_identical_normalized_ast(before.encode("utf-8"), after.encode("utf-8"), rel_path="core/mod.py")
        is False
    ), f"Normalized AST failed to detect change: {label}"


def test_normalized_ast_raises_on_syntax_error() -> None:
    with pytest.raises(SyntaxError):
        has_identical_normalized_ast(b"X = 1\n", b"def broken(:\n", rel_path="core/broken.py")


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


def test_fetch_runtime_map_exact_ast_exemption_and_strict_fail_closed_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    write(repo, "core/__init__.py", "")
    write(repo, "core/controller.py", "LIMIT = 10\ndef run():\n    return LIMIT\n")
    write(repo, "core/leaf.py", "VAL = 1\n")
    write(repo, "config/__init__.py", "")
    write(repo, "config/flags.py", "ENABLED = False\n")
    write(repo, "storage/__init__.py", "")
    write(repo, "storage/flags.py", "ENABLED = False\n")
    write(repo, "storage/alembic/env.py", "ENV = 1\n")
    write(repo, ".github/workflows/lint.yml", "name: lint\n")
    write(repo, "scripts/ci_python_tia.py", "X = 1\n")
    write(repo, "tests/test_leaf.py", "from core.leaf import VAL\ndef test_leaf():\n    assert VAL == 1\n")
    c1 = commit(repo)

    default_branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    payload = _make_runtime_map(
        ["tests/test_leaf.py"],
        {
            "core/leaf.py": ["tests/test_leaf.py"],
            "storage/flags.py": ["tests/test_leaf.py"],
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
            write(repo, as_pr_touching, "# pr edit\nLIMIT = 99\n")
            pr_head = commit(repo)
            git(repo, "checkout", "-q", branch)
            git(
                repo,
                "-c", "user.name=Test",
                "-c", "user.email=test@example.invalid",
                "merge", "--no-ff", "-X", "theirs", "-qm", "PR merge", pr_head,
            )
        return fetch_tia_map.fetch_runtime_map(
            repo="avibe-bot/avibe",
            base_sha=c_base,
            out_path=out_path,
            repo_root=repo,
            env=env,
        )

    # 1. Comment/formatting-only edits to unbounded core/controller.py & bounded storage/flags.py -> ACCEPTED!
    ok_clean, msg_clean = _run_on_branch(
        "case-clean",
        lambda: (
            write(repo, "core/controller.py", "# reformatted\nLIMIT = 10\n\ndef run():\n    return LIMIT\n"),
            write(repo, "storage/flags.py", "# comment only\nENABLED = False\n"),
        ),
    )
    assert ok_clean is True, msg_clean
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["fetch_context"]["ast_drift_guard_version"] == AST_DRIFT_GUARD_VERSION
    assert written["fetch_context"]["ast_exact_drifted_files"] == [
        "core/controller.py",
        "storage/flags.py",
    ]

    # 2. Executable drift in bounded storage/flags.py (Codex Round 5 failed-import regression) -> FAILS CLOSED!
    ok_bounded_exec, msg_bounded_exec = _run_on_branch(
        "case-bounded-exec",
        lambda: write(repo, "storage/flags.py", "ENABLED = True\n"),
    )
    assert ok_bounded_exec is False
    assert "storage/flags.py" in msg_bounded_exec
    assert "normalized AST changed" in msg_bounded_exec

    # 3. Executable drift in unbounded core/controller.py -> FAILS CLOSED!
    ok_unb_exec, msg_unb_exec = _run_on_branch(
        "case-unbounded-exec",
        lambda: write(repo, "core/controller.py", "LIMIT = 20\ndef run():\n    return LIMIT\n"),
    )
    assert ok_unb_exec is False
    assert "core/controller.py" in msg_unb_exec
    assert "normalized AST changed" in msg_unb_exec

    # 4. Always-fail-closed infra/config/alembic files -> REJECTED even with comment-only edits!
    for idx, (path, content) in enumerate([
        ("storage/alembic/env.py", "# comment\nENV = 1\n"),
        ("config/flags.py", "# comment\nENABLED = False\n"),
        (".github/workflows/lint.yml", "# comment\nname: lint\n"),
        ("scripts/ci_python_tia.py", "# comment\nX = 1\n"),
    ]):
        ok_hard, msg_hard = _run_on_branch(f"case-hard-{idx}", lambda p=path, c=content: write(repo, p, c))
        assert ok_hard is False, (path, msg_hard)
        assert path in msg_hard

    # 5. Added product .py file -> REJECTED!
    ok_add, msg_add = _run_on_branch("case-add", lambda: write(repo, "core/newly_added.py", "Z = 1\n"))
    assert ok_add is False
    assert "core/newly_added.py" in msg_add

    # 6. Deleted product .py file -> REJECTED!
    ok_del, msg_del = _run_on_branch("case-del", lambda: (repo / "core/leaf.py").unlink())
    assert ok_del is False
    assert "core/leaf.py" in msg_del

    # 7. Renamed product .py file (emitted as D+A) -> REJECTED!
    ok_ren, msg_ren = _run_on_branch(
        "case-rename",
        lambda: (repo / "core/leaf.py").rename(repo / "core/leaf_renamed.py"),
    )
    assert ok_ren is False
    assert "core/leaf" in msg_ren

    # 8. Mode change (100644 -> 100755) -> REJECTED!
    ok_mode, msg_mode = _run_on_branch(
        "case-mode",
        lambda: os.chmod(repo / "core/controller.py", 0o755),
    )
    assert ok_mode is False
    assert "mode changed" in msg_mode

    # 9. SyntaxError at base_sha -> REJECTED!
    ok_syn, msg_syn = _run_on_branch(
        "case-syntax",
        lambda: write(repo, "core/controller.py", "def broken(:\n"),
    )
    assert ok_syn is False
    assert "AST parse failed" in msg_syn

    # 10. File ALSO modified by the PR itself (even comment-only on master) -> REJECTED!
    ok_pr, msg_pr = _run_on_branch(
        "case-pr-overlap",
        lambda: write(repo, "core/controller.py", "# comment only\nLIMIT = 10\ndef run():\n    return LIMIT\n"),
        as_pr_touching="core/controller.py",
    )
    assert ok_pr is False
    assert "also modified by PR" in msg_pr

    git(repo, "checkout", "-q", default_branch)


def test_end_to_end_fetch_and_ci_scope_with_exact_ast_unbounded_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: comment/formatting-only drift in an unbounded hub unlocks 1-shard runtime TIA."""
    repo = make_repo(tmp_path / "repo")
    write(repo, "core/__init__.py", "")
    write(repo, "core/bounded_leaf.py", "VAL = 1\n")
    write(repo, "core/hub_fanout.py", "from core.bounded_leaf import VAL\n")
    write(repo, "tests/test_runtime_hit.py", "def test_dyn():\n    assert True\n")
    measured = ["tests/test_runtime_hit.py"]
    for idx in range(MAX_SELECTED_FILES + 5):
        rel = f"tests/test_hub_{idx:03d}.py"
        write(repo, rel, "from core.hub_fanout import VAL\ndef test_h():\n    assert VAL\n")
        measured.append(rel)
    c1 = commit(repo)

    # Master advances with a comment/formatting-only edit to unbounded core/hub_fanout.py.
    write(repo, "core/hub_fanout.py", "# reformatted hub\nfrom core.bounded_leaf import VAL\n")
    commit(repo)

    # Synthetic PR modifies core/bounded_leaf.py (which statically fans out through core/hub_fanout.py to >80 tests).
    event, merge_sha = synthetic_pr(repo, lambda r: write(r, "core/bounded_leaf.py", "VAL = 2\n"))
    base_sha = event["pull_request"]["base"]["sha"]

    payload = _make_runtime_map(
        measured,
        {"core/bounded_leaf.py": ["tests/test_runtime_hit.py"]},
        unbounded=["core/hub_fanout.py"],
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
    assert json.loads(outputs["unit_tia_files"]) == ["tests/test_runtime_hit.py"]
    assert f"[runtime-map:{c1[:12]}]" in res.stdout


def test_drifted_bounded_non_global_module_propagates_reachability_to_unchanged_consumers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bounded non-global drifted modules propagate reachability invalidation to unchanged consumers."""
    repo = make_repo(tmp_path / "repo")
    write(repo, "core/__init__.py", "")
    write(repo, "core/flags.py", "ENABLED = False\n")
    write(repo, "core/bounded_leaf.py", "VAL = 1\n")
    write(repo, "core/hub_fanout.py", "from core.bounded_leaf import VAL\n")
    write(
        repo,
        "core/unchanged_caller.py",
        "from core.flags import ENABLED\n"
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
        "from core.flags import ENABLED\n"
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

    write(repo, "core/flags.py", "ENABLED = True\n")
    c2 = commit(repo)

    payload = _make_runtime_map(
        measured,
        {
            "core/bounded_leaf.py": ["tests/test_direct_leaf.py"],
            "core/unchanged_caller.py": ["tests/test_unchanged_caller.py"],
            "core/flags.py": ["tests/test_unchanged_caller.py"],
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
    assert written["fetch_context"]["ast_exact_drifted_files"] == []

    leaf_scope = scope_of([("M", "100644", "100644", "core/bounded_leaf.py")], True)
    plan = select_unit_tests(
        mode="PR",
        portfolio=True,
        unit_job_route="run",
        scope=leaf_scope,
        repo_root=repo,
        runtime_map=written,
        expected_base_sha=c2,
        require_verified_fetch=True,
    )
    assert plan.mode == "selected", plan.reason
    assert set(plan.selected_files) == {
        "tests/test_direct_flag_test.py",
        "tests/test_direct_leaf.py",
        "tests/test_unchanged_caller.py",
    }

    # If the unchanged consumer (core/unchanged_caller.py) is UNBOUNDED, fail closed to full.
    unbounded_consumer_map = _make_runtime_map(
        measured,
        {
            "core/bounded_leaf.py": ["tests/test_direct_leaf.py"],
            "core/flags.py": ["tests/test_unchanged_caller.py"],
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
        expected_base_sha=c2,
        require_verified_fetch=True,
    )
    assert full_plan.mode == "full"
    assert "dependent core/unchanged_caller.py of core/bounded_leaf.py is unbounded" in full_plan.reason


def test_select_unit_tests_rejects_forged_ast_exact_fetch_context(tmp_path: Path) -> None:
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

    # 3. Always-fail-closed paths forged into ast_exact_drifted_files -> rejected.
    for forbidden in ("tests/conftest.py", "config/flags.py", "storage/alembic/env.py"):
        reason = _run_with_ctx({
            "verified": True,
            "effective_base_sha": base_sha,
            "drifted_files": [forbidden],
            "ast_drift_guard_version": AST_DRIFT_GUARD_VERSION,
            "ast_exact_drifted_files": [forbidden],
        })
        assert "non-exempt path" in reason

    # 4. File also modified by PR itself (core/leaf.py) is stripped from ast_exact_set and stays in drifted_set.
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
            "ast_exact_drifted_files": ["core/leaf.py"],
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
