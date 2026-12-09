"""End-to-end contract tests for parent+child Python runtime telemetry and map building."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import site
import subprocess
import sys
import venv

import pytest

from scripts.build_python_tia_runtime_map import (
    DEFAULT_MAX_TESTS_PER_MODULE,
    MetricsMapError,
    build_runtime_map,
    main as build_map_main,
)
from scripts.ci_pytest_metrics import (
    CHILD_MODULES_DIR_ENV,
    CHILD_PTH_PREFIX,
    CHILD_PTH_SUFFIX,
    REPO_ROOT_ENV,
    collect_child_repo_modules,
    install_child_telemetry_pth,
    remove_child_telemetry_pth,
)

ROOT = Path(__file__).resolve().parents[1]


def _setup_fixture_repo(
    tmp_path: Path,
    *,
    test_sources: dict[str, str],
    product_sources: dict[str, str] | None = None,
) -> Path:
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "scripts").mkdir(parents=True)
    shutil.copyfile(ROOT / "scripts/ci_unit_test_shards.py", repo / "scripts/ci_unit_test_shards.py")
    shutil.copyfile(ROOT / "scripts/ci_pytest_metrics.py", repo / "scripts/ci_pytest_metrics.py")
    for name, source in test_sources.items():
        path = repo / "tests" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    for rel, source in (product_sources or {}).items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return repo


def _clean_env(
    extra: dict[str, str] | None = None,
    *,
    python_exe: Path | str | None = None,
) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "PYTHONPATH",
            "PYTHONHOME",
            "VIRTUAL_ENV",
            "CI_TEST_METRICS_MODULES",
            "CI_TEST_METRICS_FILE",
            "AVIBE_CI_CHILD_MODULES_DIR",
            "AVIBE_CI_REPO_ROOT",
            "CI_UNIT_TEST_SELECTED_FILES",
            "CI_UNIT_TEST_NO_PREFORK",
            "CI_UNIT_TEST_PREFORK",
        }
    }
    env.update(
        {
            "PYTHON": str(python_exe if python_exe is not None else sys.executable),
            "CI_TEST_FILE_TIMEOUT_SECONDS": "15",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": "",
        }
    )
    if extra:
        env.update(extra)
    return env


def _parse_prefixed_records(stderr: str, prefix: str) -> list[dict]:
    return [
        json.loads(line.removeprefix(prefix))
        for line in stderr.splitlines()
        if line.startswith(prefix)
    ]


def _telemetry_pth_files(site_dirs: list[Path] | None = None) -> set[Path]:
    dirs = site_dirs if site_dirs is not None else [Path(sp) for sp in site.getsitepackages()]
    found: set[Path] = set()
    for path in dirs:
        if path.is_dir():
            found.update(path.glob(f"{CHILD_PTH_PREFIX}*{CHILD_PTH_SUFFIX}"))
    return found


def _create_isolated_venv(tmp_path: Path) -> tuple[Path, Path]:
    """Create a fast test-owned venv so telemetry `.pth` writes stay inside tmp_path."""
    venv_dir = tmp_path / "venv"
    builder = venv.EnvBuilder(symlinks=(os.name != "nt"), with_pip=False)
    ctx = builder.ensure_directories(venv_dir)
    builder.create(venv_dir)
    venv_python = Path(ctx.env_exe)
    venv_site = Path(
        subprocess.check_output(
            [str(venv_python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            env=_clean_env(python_exe=venv_python),
            text=True,
        ).strip()
    )
    # Expose already-installed test dependencies (pytest) via a plain path-only
    # .pth entry so sys.path finds pytest while site.getsitepackages() / purelib
    # remain strictly confined to tmp_path.
    host_dep_dirs: list[str] = []
    seen: set[str] = set()
    for candidate in (*site.getsitepackages(), Path(pytest.__file__).resolve().parents[1]):
        raw = str(candidate)
        if not raw:
            continue
        try:
            resolved = os.path.realpath(raw)
        except OSError:
            continue
        if resolved not in seen and os.path.isdir(raw):
            seen.add(resolved)
            host_dep_dirs.append(raw)
    (venv_site / "_test_deps.pth").write_text("\n".join(host_dep_dirs) + "\n", encoding="utf-8")
    host_real = {os.path.realpath(sp) for sp in site.getsitepackages() if sp}
    assert os.path.realpath(venv_site).startswith(os.path.realpath(tmp_path) + os.sep)
    assert os.path.realpath(venv_site) not in host_real
    return venv_python, venv_site


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_prefork_captures_parent_child_grandchild_modules_baseline_and_jsonl(tmp_path: Path) -> None:
    """Parent, child, and nested grandchild imports merge into loaded_repo_modules and JSONL."""
    repo = _setup_fixture_repo(
        tmp_path,
        product_sources={
            "pkg/__init__.py": "",
            "pkg/parent_only.py": "VALUE = 'parent'\n",
            "pkg/child_only.py": "VALUE = 'child'\n",
            "pkg/grandchild_only.py": "VALUE = 'grandchild'\n",
            "pkg/failing_child_mod.py": "VALUE = 'fail-child'\n",
        },
        test_sources={
            "test_subprocesses.py": (
                "import os, subprocess, sys\n"
                "import pkg.parent_only\n"
                "def test_parent_child_and_grandchild():\n"
                "    # Telemetry must never inject or mutate PYTHONPATH.\n"
                "    assert 'PYTHONPATH' not in os.environ\n"
                "    # Never import child_only or grandchild_only in the parent process.\n"
                "    assert 'pkg.child_only' not in sys.modules\n"
                "    assert 'pkg.grandchild_only' not in sys.modules\n"
                "    child_code = (\n"
                "        'import os, subprocess, sys, pkg.child_only; '\n"
                "        'assert \"PYTHONPATH\" not in os.environ; '\n"
                "        'print(\"child-ok\"); '\n"
                "        'r = subprocess.run([sys.executable, \"-c\", '\n"
                "        '\"import os, pkg.grandchild_only; assert \\\\\"PYTHONPATH\\\\\" not in os.environ; print(\\\\\"grandchild-ok\\\\\")\"], '\n"
                "        'capture_output=True, text=True, check=True); '\n"
                "        'assert r.stdout == \"grandchild-ok\\\\n\", repr(r.stdout); '\n"
                "        'assert r.stderr == \"\", repr(r.stderr)'\n"
                "    )\n"
                "    proc = subprocess.run([sys.executable, '-c', child_code], capture_output=True, text=True, check=True)\n"
                "    assert proc.stdout == 'child-ok\\n'\n"
                "    assert proc.stderr == ''\n"
                "    # Non-zero exiting child still captures its imported module with zero stdout/stderr pollution.\n"
                "    bad = subprocess.run(\n"
                "        [sys.executable, '-c', 'import sys, pkg.failing_child_mod; sys.exit(17)'],\n"
                "        capture_output=True, text=True, check=False,\n"
                "    )\n"
                "    assert bad.returncode == 17\n"
                "    assert bad.stdout == ''\n"
                "    assert bad.stderr == ''\n"
                "    # Outer metrics env vars must not leak into test child runners.\n"
                "    assert 'CI_TEST_METRICS_FILE' not in os.environ\n"
                "    assert 'CI_TEST_METRICS_MODULES' not in os.environ\n"
            ),
            "test_parent_only.py": (
                "import os, pkg.parent_only\n"
                "def test_ok():\n"
                "    assert 'PYTHONPATH' not in os.environ\n"
                "    assert pkg.parent_only.VALUE == 'parent'\n"
            ),
        },
    )
    metrics_jsonl = tmp_path / "metrics" / "shard-0.jsonl"
    venv_python, venv_site = _create_isolated_venv(tmp_path)
    host_before_pth = _telemetry_pth_files()
    result = subprocess.run(
        [str(venv_python), str(ROOT / "scripts/ci_unit_test_lanes.py"), "0", "1", "2"],
        cwd=repo,
        env=_clean_env(
            {
                "CI_UNIT_TEST_PREFORK": "1",
                "CI_TEST_METRICS_MODULES": "1",
                "CI_TEST_METRICS_FILE": str(metrics_jsonl),
            },
            python_exe=venv_python,
        ),
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _telemetry_pth_files([venv_site]) == set()
    assert _telemetry_pth_files() == host_before_pth

    baselines = _parse_prefixed_records(result.stderr, "CI_TEST_METRICS_BASELINE ")
    assert len(baselines) == 1
    assert baselines[0]["record_type"] == "baseline"
    assert "scripts/ci_pytest_metrics.py" in baselines[0]["prefork_baseline_modules"]

    records = {
        rec["file"]: rec
        for rec in _parse_prefixed_records(result.stderr, "CI_TEST_METRICS ")
    }
    assert set(records) == {"tests/test_subprocesses.py", "tests/test_parent_only.py"}

    sub = records["tests/test_subprocesses.py"]
    assert sub["child_process_count"] == 3
    loaded = set(sub["loaded_repo_modules"])
    assert {
        "pkg/parent_only.py",
        "pkg/child_only.py",
        "pkg/grandchild_only.py",
        "pkg/failing_child_mod.py",
    } <= loaded
    assert all("sitecustomize.py" not in mod for mod in loaded)

    parent_only = records["tests/test_parent_only.py"]
    assert parent_only["child_process_count"] == 0
    assert "pkg/parent_only.py" in parent_only["loaded_repo_modules"]
    assert "pkg/child_only.py" not in parent_only["loaded_repo_modules"]

    # JSONL file contains the baseline + both test records and feeds build_runtime_map cleanly.
    jsonl_lines = [json.loads(line) for line in metrics_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(jsonl_lines) == 3
    runtime_map = build_runtime_map([metrics_jsonl], source_commit="abc123", source_run_id="99")
    assert runtime_map["measured_test_files"] == ["tests/test_parent_only.py", "tests/test_subprocesses.py"]
    assert "scripts/ci_pytest_metrics.py" in runtime_map["prefork_baseline_modules"]
    assert "scripts/ci_pytest_metrics.py" in runtime_map["unbounded_modules"]
    assert "scripts/ci_pytest_metrics.py" not in runtime_map["module_to_tests"]
    assert runtime_map["module_to_tests"]["pkg/child_only.py"] == [1]
    assert runtime_map["module_to_tests"]["pkg/grandchild_only.py"] == [1]
    assert runtime_map["module_to_tests"]["pkg/failing_child_mod.py"] == [1]
    assert runtime_map["module_to_tests"]["pkg/parent_only.py"] == [0, 1]
    assert runtime_map["stats"]["total_child_processes"] == 3
    assert runtime_map["stats"]["tests_with_child_processes"] == 1


def test_shell_runner_preserves_existing_pythonpath_and_chains_sitecustomize(tmp_path: Path) -> None:
    """Existing PYTHONPATH entries and pre-existing sitecustomize.py keep working cleanly."""
    existing_site = tmp_path / "existing_site"
    existing_site.mkdir()
    marker_file = tmp_path / "chained.txt"
    (existing_site / "sitecustomize.py").write_text(
        f"from pathlib import Path\n"
        f"CHAINED_SENTINEL = 'from-existing'\n"
        f"Path({str(marker_file)!r}).write_text('ran', encoding='utf-8')\n",
        encoding="utf-8",
    )
    extra_lib = tmp_path / "extra_lib"
    extra_lib.mkdir()
    (extra_lib / "custom_helper.py").write_text("TOKEN = 42\n", encoding="utf-8")

    orig_pp = f"{existing_site}{os.pathsep}{extra_lib}"
    repo = _setup_fixture_repo(
        tmp_path,
        product_sources={"pkg/__init__.py": "", "pkg/sub_mod.py": "X = 1\n"},
        test_sources={
            "test_chain.py": (
                "import os, subprocess, sys\n"
                "def test_pythonpath_preserved_and_chained():\n"
                f"    expected_pp = {orig_pp!r}\n"
                "    assert os.environ.get('PYTHONPATH') == expected_pp\n"
                "    code = (\n"
                "        'import custom_helper, os, pkg.sub_mod, sitecustomize; '\n"
                "        'assert os.environ.get(\"PYTHONPATH\") == os.environ[\"EXPECTED_PP\"]; '\n"
                "        'assert custom_helper.TOKEN == 42; '\n"
                "        'assert sitecustomize.CHAINED_SENTINEL == \"from-existing\"'\n"
                "    )\n"
                "    child_env = {**os.environ, 'EXPECTED_PP': expected_pp}\n"
                "    proc = subprocess.run([sys.executable, '-c', code], env=child_env, capture_output=True, text=True, check=True)\n"
                "    assert proc.stdout == '' and proc.stderr == ''\n"
            )
        },
    )
    metrics_jsonl = tmp_path / "shell-metrics.jsonl"
    venv_python, venv_site = _create_isolated_venv(tmp_path)
    host_before_pth = _telemetry_pth_files()
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/ci_unit_tests.sh"), "0", "1"],
        cwd=repo,
        env=_clean_env(
            {
                "PYTHONPATH": orig_pp,
                "CI_TEST_METRICS_MODULES": "1",
                "CI_TEST_METRICS_FILE": str(metrics_jsonl),
            },
            python_exe=venv_python,
        ),
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _telemetry_pth_files([venv_site]) == set()
    assert _telemetry_pth_files() == host_before_pth
    assert marker_file.read_text(encoding="utf-8") == "ran"
    records = _parse_prefixed_records(result.stderr, "CI_TEST_METRICS ")
    assert len(records) == 1
    assert "pkg/sub_mod.py" in records[0]["loaded_repo_modules"]
    assert records[0]["child_process_count"] == 1
    assert len(metrics_jsonl.read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_disabled_module_telemetry_does_not_mutate_pythonpath_or_emit_modules(tmp_path: Path) -> None:
    """When CI_TEST_METRICS_MODULES is unset, PYTHONPATH and metrics payload stay untouched."""
    repo = _setup_fixture_repo(
        tmp_path,
        product_sources={"pkg/__init__.py": "", "pkg/a.py": "A = 1\n"},
        test_sources={
            "test_zero_overhead.py": (
                "import os, pkg.a\n"
                "def test_clean_env():\n"
                "    assert os.environ.get('PYTHONPATH') == '/sentinel/path'\n"
                "    assert 'AVIBE_CI_CHILD_MODULES_DIR' not in os.environ\n"
                "    assert 'AVIBE_CI_REPO_ROOT' not in os.environ\n"
                "    assert pkg.a.A == 1\n"
            )
        },
    )
    venv_python, venv_site = _create_isolated_venv(tmp_path)
    result = subprocess.run(
        [str(venv_python), str(ROOT / "scripts/ci_unit_test_lanes.py"), "0", "1", "1"],
        cwd=repo,
        env=_clean_env({"CI_UNIT_TEST_PREFORK": "1", "PYTHONPATH": "/sentinel/path"}, python_exe=venv_python),
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _telemetry_pth_files([venv_site]) == set()
    assert _parse_prefixed_records(result.stderr, "CI_TEST_METRICS_BASELINE ") == []
    records = _parse_prefixed_records(result.stderr, "CI_TEST_METRICS ")
    assert len(records) == 1
    assert "loaded_repo_modules" not in records[0]
    assert "child_process_count" not in records[0]


def test_concurrent_pth_hooks_deduplicate_child_capture_and_isolate_cleanup(tmp_path: Path) -> None:
    """Overlapping `.pth` hooks deduplicate per-child dumps, isolate removal, and degrade if unwritable."""
    repo = _setup_fixture_repo(
        tmp_path,
        product_sources={
            "pkg/__init__.py": "",
            "pkg/alpha.py": "A = 1\n",
            "pkg/beta.py": "B = 2\n",
        },
        test_sources={},
    )
    venv_python, venv_site = _create_isolated_venv(tmp_path)
    host_before_pth = _telemetry_pth_files()
    pth_one: Path | None = None
    pth_two: Path | None = None
    try:
        pth_one = install_child_telemetry_pth(site_dir=venv_site)
        pth_two = install_child_telemetry_pth(site_dir=venv_site)
        assert pth_one is not None and pth_two is not None
        assert pth_one != pth_two
        assert pth_one.parent == venv_site and pth_two.parent == venv_site
        assert pth_one.is_file() and pth_two.is_file()
        assert _telemetry_pth_files() == host_before_pth

        # Both hooks active simultaneously must register at most one atexit dump per child process.
        out_one = tmp_path / "out_one"
        out_one.mkdir()
        proc_one = subprocess.run(
            [str(venv_python), "-c", "import os, pkg.alpha; assert 'PYTHONPATH' not in os.environ"],
            cwd=repo,
            env=_clean_env({CHILD_MODULES_DIR_ENV: str(out_one), REPO_ROOT_ENV: str(repo)}, python_exe=venv_python),
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc_one.stdout == "" and proc_one.stderr == ""
        mods_one, count_one = collect_child_repo_modules(out_one, repo)
        assert count_one == 1
        assert "pkg/alpha.py" in mods_one

        # Removing one owner's hook leaves the other owner's hook intact and functional.
        remove_child_telemetry_pth(pth_one)
        pth_one = None
        assert pth_two.is_file()

        out_two = tmp_path / "out_two"
        out_two.mkdir()
        proc_two = subprocess.run(
            [str(venv_python), "-c", "import pkg.beta"],
            cwd=repo,
            env=_clean_env({CHILD_MODULES_DIR_ENV: str(out_two), REPO_ROOT_ENV: str(repo)}, python_exe=venv_python),
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc_two.stdout == "" and proc_two.stderr == ""
        mods_two, count_two = collect_child_repo_modules(out_two, repo)
        assert count_two == 1
        assert "pkg/beta.py" in mods_two
    finally:
        remove_child_telemetry_pth(pth_one)
        remove_child_telemetry_pth(pth_two)
    assert _telemetry_pth_files([venv_site]) == set()
    assert _telemetry_pth_files() == host_before_pth

    # Unwritable site-packages degrades cleanly to None without raising.
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        readonly_dir = tmp_path / "readonly_site"
        readonly_dir.mkdir()
        readonly_dir.chmod(0o555)
        try:
            assert install_child_telemetry_pth(site_dir=readonly_dir) is None
        finally:
            readonly_dir.chmod(0o755)


def test_build_runtime_map_aggregates_shards_deduplicates_and_enforces_bounds(tmp_path: Path) -> None:
    """Builder deduplicates shards, marks prefork & >80 modules unbounded, and encodes compact indices."""
    shard_dir = tmp_path / "shards"
    (shard_dir / "shard-0").mkdir(parents=True)
    (shard_dir / "shard-1").mkdir(parents=True)

    # Create 81 distinct tests:
    # - core/common_81.py loaded by all 81 tests -> unbounded (> 80)
    # - core/border_80.py loaded by exactly 80 tests -> bounded (== 80)
    # - core/leaf.py loaded by 2 tests (plus duplicated across shards) -> bounded
    # - scripts/preloaded.py in prefork baseline and only 1 test -> unbounded
    shard0_lines = [
        json.dumps({"record_type": "baseline", "schema_version": 1, "prefork_baseline_modules": ["scripts/preloaded.py"]}),
    ]
    shard1_lines = [
        "CI_TEST_METRICS_BASELINE " + json.dumps({"record_type": "baseline", "schema_version": 1, "prefork_baseline_modules": ["scripts/preloaded.py", "scripts/prefork_only.py"]}),
    ]

    for idx in range(DEFAULT_MAX_TESTS_PER_MODULE + 1):
        test_name = f"tests/test_case_{idx:03d}.py"
        mods = ["core/common_81.py"]
        if idx < DEFAULT_MAX_TESTS_PER_MODULE:
            mods.append("core/border_80.py")
        if idx in (2, 7):
            mods.append("core/leaf.py")
        if idx == 0:
            mods.append("scripts/preloaded.py")
        record = {
            "schema_version": 1,
            "file": test_name,
            "loaded_repo_modules": mods,
            "child_process_count": 2 if idx in (2, 7) else 0,
        }
        if idx % 2 == 0:
            shard0_lines.append(json.dumps(record))
        else:
            shard1_lines.append("CI_TEST_METRICS " + json.dumps(record))

    # Duplicate record for test_case_002 with an extra child module to test deduplication/merge.
    shard1_lines.append(
        json.dumps(
            {
                "schema_version": 1,
                "file": "./tests/test_case_002.py",
                "loaded_repo_modules": ["core/leaf.py", "core/extra_from_dup.py"],
                "child_process_count": 3,
            }
        )
    )

    (shard_dir / "shard-0/metrics.jsonl").write_text("\n".join(shard0_lines) + "\n", encoding="utf-8")
    (shard_dir / "shard-1/metrics.jsonl").write_text("\n".join(shard1_lines) + "\n", encoding="utf-8")

    out_path = tmp_path / "out/python-tia-runtime-map.json"
    summary_path = tmp_path / "summary.md"
    rc = build_map_main(
        [
            str(shard_dir),
            "--out",
            str(out_path),
            "--source-commit",
            "deadbeef",
            "--source-run-id",
            "12345",
            "--expected-input-files",
            "2",
            "--step-summary",
            str(summary_path),
        ]
    )
    assert rc == 0

    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["schema_version"] == 1
    assert data["source_commit"] == "deadbeef"
    assert data["source_run_id"] == "12345"
    assert data["max_tests_per_module"] == 80
    assert len(data["measured_test_files"]) == 81
    assert data["prefork_baseline_modules"] == ["scripts/prefork_only.py", "scripts/preloaded.py"]
    assert data["unbounded_modules"] == [
        "core/common_81.py",
        "scripts/prefork_only.py",
        "scripts/preloaded.py",
    ]
    assert set(data["unbounded_modules"]).isdisjoint(data["module_to_tests"])
    assert len(data["module_to_tests"]["core/border_80.py"]) == 80
    assert data["module_to_tests"]["core/leaf.py"] == [2, 7]
    assert data["module_to_tests"]["core/extra_from_dup.py"] == [2]
    assert data["stats"] == {
        "input_files": 2,
        "measured_test_file_count": 81,
        "total_child_processes": 5,
        "tests_with_child_processes": 2,
        "prefork_baseline_module_count": 2,
        "bounded_module_count": 3,
        "unbounded_module_count": 3,
        "total_module_count": 6,
    }
    summary_text = summary_path.read_text(encoding="utf-8")
    assert "Python TIA Runtime Map Summary" in summary_text
    assert "`deadbeef`" in summary_text
    assert "| Measured test files | 81 |" in summary_text


@pytest.mark.parametrize(
    ("content", "match"),
    [
        ("{not-json\n", "corrupt JSON"),
        ("[]\n", "expected JSON object"),
        (json.dumps({"schema_version": 1}) + "\n", "unrecognized metrics record"),
        (json.dumps({"file": "tests/test_a.py"}) + "\n", "loaded_repo_modules"),
        (
            json.dumps({"file": "tests/test_a.py", "loaded_repo_modules": ["../escape.py"]}) + "\n",
            "invalid path segment",
        ),
        (
            json.dumps({"file": "tests/test_a.py", "loaded_repo_modules": ["/abs.py"]}) + "\n",
            "POSIX repo-relative",
        ),
        (
            json.dumps({"file": "tests/test_a.py", "loaded_repo_modules": ["core/a.py"], "child_process_count": -1})
            + "\n",
            "child_process_count",
        ),
        (
            json.dumps({"file": "tests/test_a.py", "loaded_repo_modules": ["core/a.py"], "child_process_count": True})
            + "\n",
            "child_process_count",
        ),
        (
            json.dumps({"record_type": "baseline", "prefork_baseline_modules": []}) + "\n",
            "No test file metric records",
        ),
    ],
)
def test_build_runtime_map_rejects_corrupt_or_malformed_lines(
    tmp_path: Path,
    content: str,
    match: str,
) -> None:
    bad_file = tmp_path / "bad.jsonl"
    bad_file.write_text(content, encoding="utf-8")
    with pytest.raises(MetricsMapError, match=match):
        build_runtime_map([bad_file])


def test_build_runtime_map_rejects_missing_and_wrong_shard_count(tmp_path: Path) -> None:
    with pytest.raises(MetricsMapError, match="does not exist"):
        build_runtime_map([tmp_path / "missing.jsonl"])

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(MetricsMapError, match="No JSONL metric files"):
        build_runtime_map([empty_dir])

    one_shard = tmp_path / "shard-0.jsonl"
    one_shard.write_text(
        json.dumps({"file": "tests/test_a.py", "loaded_repo_modules": ["core/a.py"]}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(MetricsMapError, match="Expected 8 JSONL metric file"):
        build_runtime_map([one_shard], expected_input_files=8)
