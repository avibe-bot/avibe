"""Focused contract tests for shard SQLite template sharing and sub-file lane splitting."""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from scripts.build_python_tia_runtime_map import build_runtime_map
from scripts.ci_sqlite_templates import (
    ALL_TEMPLATE_ENV_VARS,
    PRECUT_TEMPLATE_ENV,
    SCHEMA_TEMPLATE_ENV,
    STATE_TEMPLATE_ENV,
    env_from_manifest,
)

ROOT = Path(__file__).resolve().parents[1]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_templates_via_subprocess(out_dir: Path) -> dict[str, object]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {*ALL_TEMPLATE_ENV_VARS, "AVIBE_CI_JUNIT_DIR", "CI_TEST_METRICS_MODULES", "CI_TEST_METRICS_FILE"}
    }
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_sqlite_templates.py"), str(out_dir)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))


def _run_prefork_repo(
    tmp_path: Path,
    sources: dict[str, str],
    *,
    lanes: int = 4,
    timings: dict[str, float] | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "scripts").mkdir(exist_ok=True)
    for name, source in sources.items():
        (tmp_path / "tests" / name).write_text(source, encoding="utf-8")
    shutil.copyfile(ROOT / "scripts/ci_unit_test_shards.py", tmp_path / "scripts/ci_unit_test_shards.py")
    shutil.copyfile(ROOT / "scripts/ci_pytest_metrics.py", tmp_path / "scripts/ci_pytest_metrics.py")
    if timings is not None:
        (tmp_path / "scripts/ci_unit_test_timings.json").write_text(
            json.dumps({"durations_seconds": timings}),
            encoding="utf-8",
        )
    env = {
        **os.environ,
        "PYTHON": sys.executable,
        "CI_UNIT_TEST_PREFORK": "1",
        "CI_TEST_FILE_TIMEOUT_SECONDS": "30",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
        **(extra_env or {}),
    }
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_unit_test_lanes.py"), "0", "1", str(lanes)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _metrics_from_stderr(stderr: str) -> list[dict]:
    prefix = "CI_TEST_METRICS "
    return [
        json.loads(line.removeprefix(prefix))
        for line in stderr.splitlines()
        if line.startswith(prefix)
    ]


@pytest.mark.no_sqlite_template
def test_shard_sqlite_templates_are_readonly_sidecar_free_and_match_fresh_migrations(
    tmp_path: Path,
) -> None:
    """Built shard templates are 0o444, sidecar-free, and schema/seed-identical to fresh migrations."""
    from storage.importer import ensure_sqlite_state
    from storage.migrations import run_migrations
    from tests.migration_helpers import migration_seed_data
    from tests.test_sqlite_state_migration import _schema_fingerprint

    out_dir = tmp_path / "templates"
    manifest = _build_templates_via_subprocess(out_dir)
    template_env = env_from_manifest(manifest)

    state_tpl = Path(template_env[STATE_TEMPLATE_ENV])
    schema_tpl = Path(template_env[SCHEMA_TEMPLATE_ENV])
    precut_tpl = Path(template_env[PRECUT_TEMPLATE_ENV])

    for tpl in (state_tpl, schema_tpl, precut_tpl):
        assert tpl.is_file()
        mode = stat.S_IMODE(tpl.stat().st_mode)
        assert mode == 0o444, f"expected 0o444 read-only mode on {tpl}, got {oct(mode)}"
        for suffix in ("-wal", "-shm", "-journal"):
            assert not tpl.with_name(f"{tpl.name}{suffix}").exists(), f"unexpected sidecar on {tpl}"

    # Verify schema template matches fresh run_migrations() (comparing a writable copy so WAL pragma matches)
    fresh_schema = tmp_path / "fresh_schema.sqlite"
    run_migrations(fresh_schema)
    schema_clone = tmp_path / "cloned_schema.sqlite"
    shutil.copyfile(schema_tpl, schema_clone)
    with closing(sqlite3.connect(fresh_schema)) as fresh, closing(sqlite3.connect(schema_clone)) as shared:
        assert _schema_fingerprint(fresh) == _schema_fingerprint(shared)
        assert migration_seed_data(fresh) == migration_seed_data(shared)
        for pragma in ("journal_mode", "user_version", "application_id"):
            assert fresh.execute(f"PRAGMA {pragma}").fetchall() == shared.execute(f"PRAGMA {pragma}").fetchall()
        assert shared.execute("PRAGMA integrity_check").fetchone() == ("ok",)

    # Verify state template matches fresh ensure_sqlite_state()
    fresh_state_dir = tmp_path / "fresh_state"
    fresh_state = fresh_state_dir / "vibe.sqlite"
    ensure_sqlite_state(db_path=fresh_state, state_dir=fresh_state_dir, primary_platform="avibe")
    with closing(sqlite3.connect(fresh_state)) as fresh, closing(
        sqlite3.connect(state_tpl.as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as shared:
        assert _schema_fingerprint(fresh) == _schema_fingerprint(shared)
        assert fresh.execute("SELECT version_num FROM alembic_version").fetchall() == shared.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchall()
        for key in ("json_import_completed_at", "background_json_import_completed_at"):
            assert shared.execute("SELECT 1 FROM state_meta WHERE key=?", (key,)).fetchone() is not None
        assert shared.execute("PRAGMA integrity_check").fetchone() == ("ok",)

    # Verify precut template matches epoch-3 predecessor contract
    with closing(sqlite3.connect(precut_tpl.as_uri() + "?mode=ro&immutable=1", uri=True)) as shared:
        assert shared.execute("SELECT version_num FROM alembic_version").fetchall() == [("20261201_0106",)]
        assert shared.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone() == ("3",)
        assert shared.execute("SELECT 1 FROM state_meta WHERE key='device.storage.new-registry.v1'").fetchone() is None
        assert shared.execute("PRAGMA integrity_check").fetchone() == ("ok",)


@pytest.mark.no_sqlite_template
def test_shared_sqlite_templates_serve_concurrent_lanes_without_mutation_and_fallback_on_custom_graph(
    tmp_path: Path,
) -> None:
    """Concurrent pytest processes clone writable DBs from 0o444 templates without mutating them."""
    out_dir = tmp_path / "templates"
    manifest = _build_templates_via_subprocess(out_dir)
    template_env = env_from_manifest(manifest)

    state_tpl = Path(template_env[STATE_TEMPLATE_ENV])
    schema_tpl = Path(template_env[SCHEMA_TEMPLATE_ENV])
    precut_tpl = Path(template_env[PRECUT_TEMPLATE_ENV])
    before_digests = {p: _sha256(p) for p in (state_tpl, schema_tpl, precut_tpl)}

    # Run two concurrent pytest children against the real tests/conftest.py using the shared templates.
    probe_file = tmp_path / "test_shared_template_consumer.py"
    probe_file.write_text(
        "from contextlib import closing\n"
        "import os, shutil, sqlite3\n"
        "from pathlib import Path\n"
        "from config import paths\n"
        "from storage import migrations\n"
        "from storage.importer import ensure_sqlite_state\n"
        "\n"
        "def test_uses_shared_templates_and_writes_isolated_db(\n"
        "    tmp_path, _sqlite_state_template_factory, _sqlite_schema_template_factory,\n"
        "    sqlite_db_factory, sqlite_schema_db_factory,\n"
        "):\n"
        f"    assert _sqlite_state_template_factory() == Path({str(state_tpl)!r})\n"
        f"    assert _sqlite_state_template_factory(pre_cut=True) == Path({str(precut_tpl)!r})\n"
        f"    assert _sqlite_schema_template_factory() == Path({str(schema_tpl)!r})\n"
        "    # Default state DB seeded from 0o444 template must be writable.\n"
        "    ensure_sqlite_state()\n"
        "    default_db = paths.get_sqlite_state_path()\n"
        "    with closing(sqlite3.connect(default_db)) as conn, conn:\n"
        "        conn.execute('CREATE TABLE shared_probe(pid INT)')\n"
        "        conn.execute('INSERT INTO shared_probe VALUES (?)', (os.getpid(),))\n"
        "    # Explicit factories also produce writable copies.\n"
        "    db1 = sqlite_db_factory(tmp_path / 'copy_state.sqlite')\n"
        "    db2 = sqlite_schema_db_factory(tmp_path / 'copy_schema.sqlite')\n"
        "    for path in (db1, db2):\n"
        "        with closing(sqlite3.connect(path)) as conn, conn:\n"
        "            conn.execute('CREATE TABLE writable_check(x INT)')\n"
        "            conn.execute('INSERT INTO writable_check VALUES (1)')\n"
        "\n"
        "def test_precut_registry_uses_shared_precut_template(precut_registry):\n"
        "    default_db = paths.get_sqlite_state_path()\n"
        "    with closing(sqlite3.connect(default_db)) as conn, conn:\n"
        "        assert conn.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]\n"
        "        conn.execute('CREATE TABLE precut_writable_check(x INT)')\n"
        "        conn.execute('INSERT INTO precut_writable_check VALUES (1)')\n"
        "\n"
        "def test_custom_alembic_graph_bypasses_shared_template(\n"
        "    tmp_path, monkeypatch, _sqlite_state_template_factory, _sqlite_schema_template_factory,\n"
        "):\n"
        "    custom_dir = tmp_path / 'custom-alembic'\n"
        "    shutil.copytree(migrations.alembic_dir(), custom_dir, ignore=shutil.ignore_patterns('__pycache__'))\n"
        "    monkeypatch.setattr(migrations, 'alembic_dir', lambda: custom_dir)\n"
        f"    assert _sqlite_state_template_factory() != Path({str(state_tpl)!r})\n"
        f"    assert _sqlite_schema_template_factory() != Path({str(schema_tpl)!r})\n",
        encoding="utf-8",
    )

    child_env = {
        **{k: v for k, v in os.environ.items() if k != "AVIBE_CI_JUNIT_DIR"},
        **template_env,
        "PYTEST_ADDOPTS": "",
    }
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "pytest",
                str(probe_file),
                "-c",
                str(ROOT / "pyproject.toml"),
                "--rootdir",
                str(ROOT),
                "--confcutdir",
                str(ROOT),
                "-o",
                "addopts=",
                "-p",
                "tests.conftest",
                "-p",
                "no:randomly",
                "--basetemp",
                str(tmp_path / f"lane-{idx}"),
                "-q",
            ],
            cwd=ROOT,
            env=child_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for idx in range(2)
    ]
    for idx, proc in enumerate(procs):
        stdout, stderr = proc.communicate(timeout=90)
        assert proc.returncode == 0, f"lane {idx} failed:\n{stdout}\n{stderr}"

    after_digests = {p: _sha256(p) for p in (state_tpl, schema_tpl, precut_tpl)}
    assert after_digests == before_digests, "Read-only shared SQLite template was mutated!"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_subfile_splitting_executes_exact_parity_unique_junits_and_clean_metrics(tmp_path: Path) -> None:
    """Mega-slow files split across parallel lanes with exact test parity, unique JUnits, and clean metrics."""
    recorded_dir = tmp_path / "executed"
    recorded_dir.mkdir()
    junit_dir = tmp_path / "ci-junit"
    metrics_jsonl = tmp_path / "metrics.jsonl"

    # Provide minimal conftest.py that mirrors the repo's AVIBE_CI_JUNIT_DIR unique naming.
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests/conftest.py").write_text(
        "import os, time, pytest\n"
        "@pytest.hookimpl(tryfirst=True)\n"
        "def pytest_configure(config):\n"
        "    junit_dir = os.environ.get('AVIBE_CI_JUNIT_DIR')\n"
        "    if junit_dir and getattr(config.option, 'xmlpath', '') is None:\n"
        "        os.makedirs(junit_dir, exist_ok=True)\n"
        "        config.option.xmlpath = os.path.join(junit_dir, f'{os.getpid()}-{time.monotonic_ns()}.xml')\n",
        encoding="utf-8",
    )

    mega_source = (
        "import os, pathlib, pytest\n"
        f"OUT = pathlib.Path({str(recorded_dir)!r})\n"
        "@pytest.mark.parametrize('n', range(10))\n"
        "def test_mega_case(n):\n"
        "    (OUT / f'mega_{n}.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
        "@pytest.mark.integration\n"
        "def test_integration_excluded():\n"
        "    assert False\n"
    )
    fast_source = (
        "import os, pathlib\n"
        f"OUT = pathlib.Path({str(recorded_dir)!r})\n"
        "def test_fast_case():\n"
        "    (OUT / 'fast.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
    )

    result = _run_prefork_repo(
        tmp_path,
        {
            "test_mega.py": mega_source,
            "test_fast.py": fast_source,
        },
        lanes=4,
        timings={
            "tests/test_mega.py": 200.0,
            "tests/test_fast.py": 1.0,
        },
        extra_env={
            "AVIBE_CI_JUNIT_DIR": str(junit_dir),
            "CI_TEST_METRICS_MODULES": "1",
            "CI_TEST_METRICS_FILE": str(metrics_jsonl),
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr

    # 1. Exact test execution parity: all 10 unit cases + 1 fast case ran, across multiple PIDs.
    mega_files = sorted(recorded_dir.glob("mega_*.pid"))
    assert [p.name for p in mega_files] == [f"mega_{n}.pid" for n in range(10)]
    assert (recorded_dir / "fast.pid").is_file()
    mega_pids = {p.read_text(encoding="utf-8") for p in mega_files}
    assert len(mega_pids) == 4, f"expected 4 distinct batch PIDs, got {mega_pids}"

    # 2. Unique non-colliding JUnit XMLs containing exact testcase parity.
    xml_files = sorted(junit_dir.glob("*.xml"))
    assert len(xml_files) == 5, f"expected 4 split batches + 1 fast file JUnit XMLs, got {xml_files}"
    case_names: list[str] = []
    for xml_path in xml_files:
        root = ET.parse(xml_path).getroot()
        for case in root.iter("testcase"):
            case_names.append(case.attrib["name"])
    assert sorted(case_names) == sorted([f"test_mega_case[{n}]" for n in range(10)] + ["test_fast_case"])

    # 3. Clean CI_TEST_METRICS records keyed by original repo-relative path + valid runtime map.
    records = _metrics_from_stderr(result.stderr)
    mega_records = [r for r in records if r["file"] == "tests/test_mega.py"]
    fast_records = [r for r in records if r["file"] == "tests/test_fast.py"]
    assert len(mega_records) == 4
    assert len(fast_records) == 1
    assert "split_batch" not in fast_records[0]
    assert sorted((r["split_batch"]["index"], r["split_batch"]["count"]) for r in mega_records) == [
        (0, 4),
        (1, 4),
        (2, 4),
        (3, 4),
    ]
    assert sum(r["phase_counts"]["call"] for r in mega_records) == 10

    runtime_map = build_runtime_map([metrics_jsonl])
    assert runtime_map["measured_test_files"] == ["tests/test_fast.py", "tests/test_mega.py"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="prefork requires POSIX os.fork")
def test_subfile_splitting_fails_shard_on_any_batch_failure_and_handles_sparse_batches(tmp_path: Path) -> None:
    """Any failing batch fails the shard; sparse empty batches on a passing file do not fail or mark empty."""
    # Subcase A: batch failure fails the shard.
    fail_dir = tmp_path / "fail_case"
    fail_dir.mkdir()
    fail_result = _run_prefork_repo(
        fail_dir,
        {
            "test_mega_fail.py": (
                "import pytest\n"
                "@pytest.mark.parametrize('n', range(8))\n"
                "def test_case(n):\n"
                "    assert n != 6\n"
            ),
        },
        lanes=4,
        timings={"tests/test_mega_fail.py": 200.0},
    )
    assert fail_result.returncode == 1, fail_result.stdout + fail_result.stderr
    assert "FAILED files:" in fail_result.stdout
    assert "tests/test_mega_fail.py [batch 3/4]" in fail_result.stdout

    # Subcase B: sparse file (2 tests split into 4 batches -> 2 passing, 2 rc=5) passes cleanly,
    # while an integration-only split file (all 4 batches rc=5) is reported once as skipped.
    sparse_dir = tmp_path / "sparse_case"
    sparse_dir.mkdir()
    sparse_result = _run_prefork_repo(
        sparse_dir,
        {
            "test_sparse.py": "def test_one(): pass\ndef test_two(): pass\n",
            "test_all_integration.py": (
                "import pytest\n"
                "@pytest.mark.integration\n"
                "def test_only_int(): assert False\n"
            ),
        },
        lanes=4,
        timings={
            "tests/test_sparse.py": 200.0,
            "tests/test_all_integration.py": 200.0,
        },
    )
    assert sparse_result.returncode == 0, sparse_result.stdout + sparse_result.stderr
    assert sparse_result.stdout.count("tests/test_sparse.py") >= 4
    assert "  tests/test_sparse.py\n" not in sparse_result.stdout
    assert sparse_result.stdout.count("  tests/test_all_integration.py\n") == 1


def test_subfile_splitting_skips_non_stragglers_on_saturated_shards_and_unsplittable_files(
    tmp_path: Path, monkeypatch
) -> None:
    """Saturated shards keep non-straggler files whole, and unsplittable whole-repo scan files never split."""
    import scripts.ci_unit_test_lanes as lanes_mod

    monkeypatch.chdir(tmp_path)
    (tmp_path / "tests/scenarios").mkdir(parents=True)
    (tmp_path / "scripts").mkdir(parents=True)
    timings = {}
    planned = []
    # 12 files of 120s each across 4 lanes -> per_lane_avg = 360s -> none is a straggler (120 < 306).
    for idx in range(12):
        rel = f"tests/test_balanced_{idx:02d}.py"
        (tmp_path / rel).write_text("def test_ok(): pass\n", encoding="utf-8")
        timings[rel] = 120.0
        planned.append(lanes_mod._PlannedFile(path=rel, budget=960, baseline="120"))
    (tmp_path / "scripts/ci_unit_test_timings.json").write_text(
        json.dumps({"durations_seconds": timings}),
        encoding="utf-8",
    )
    saturated_tasks = lanes_mod._expand_and_order_tasks(planned, lanes=4)
    assert len(saturated_tasks) == 12
    assert all(task.batch_count == 1 for task in saturated_tasks)

    # A genuine mega-straggler on an otherwise saturated shard (240s alongside 10x120s ->
    # per_lane_avg = 360s, threshold = 151.2s) splits into 2 batches while the 120s files stay whole.
    mega_rel = "tests/test_mega_straggler.py"
    (tmp_path / mega_rel).write_text("def test_ok(): pass\n", encoding="utf-8")
    mixed_timings = {f"tests/test_balanced_{idx:02d}.py": 120.0 for idx in range(10)}
    mixed_timings[mega_rel] = 240.0
    (tmp_path / "scripts/ci_unit_test_timings.json").write_text(
        json.dumps({"durations_seconds": mixed_timings}),
        encoding="utf-8",
    )
    mixed_planned = [
        lanes_mod._PlannedFile(path=mega_rel, budget=1920, baseline="240"),
        *[
            lanes_mod._PlannedFile(path=f"tests/test_balanced_{idx:02d}.py", budget=960, baseline="120")
            for idx in range(10)
        ],
    ]
    mixed_tasks = lanes_mod._expand_and_order_tasks(mixed_planned, lanes=4)
    mega_batches = [t for t in mixed_tasks if t.path == mega_rel]
    balanced_batches = [t for t in mixed_tasks if t.path != mega_rel]
    assert len(mega_batches) == 2
    assert sorted((t.batch_index, t.batch_count) for t in mega_batches) == [(0, 2), (1, 2)]
    assert len(balanced_batches) == 10
    assert all(t.batch_count == 1 for t in balanced_batches)

    # Even on heavily saturated 8-shard runs (per_lane_avg ~512s, where 0.42 * avg > 215s),
    # effective_threshold is capped at DEFAULT_SPLIT_MAX_THRESHOLD_SECONDS (180s) so ~190s
    # files (e.g. test_browser_channel_identity.py) still split into 2 batches well below the
    # 300s watchdog.
    heavy_rel = "tests/test_browser_channel_identity.py"
    (tmp_path / heavy_rel).write_text("def test_ok(): pass\n", encoding="utf-8")
    heavy_timings = {f"tests/test_balanced_{idx:02d}.py": 160.0 for idx in range(12)}
    heavy_timings[heavy_rel] = 190.74
    (tmp_path / "scripts/ci_unit_test_timings.json").write_text(
        json.dumps({"durations_seconds": heavy_timings}),
        encoding="utf-8",
    )
    heavy_planned = [
        lanes_mod._PlannedFile(path=heavy_rel, budget=300, baseline=""),
        *[
            lanes_mod._PlannedFile(path=f"tests/test_balanced_{idx:02d}.py", budget=300, baseline="160")
            for idx in range(12)
        ],
    ]
    heavy_tasks = lanes_mod._expand_and_order_tasks(heavy_planned, lanes=4)
    heavy_batches = [t for t in heavy_tasks if t.path == heavy_rel]
    assert sorted((t.batch_index, t.batch_count) for t in heavy_batches) == [(0, 2), (1, 2)]

    # Unsplittable files (whole-repo scan or fixed loopback port) never split
    # even as the sole file on a 4-lane shard.
    for unsplittable_rel in (
        "tests/scenarios/test_catalog_citations.py",
        "tests/test_ios_design_frames_workflow.py",
    ):
        (tmp_path / unsplittable_rel).write_text("def test_ok(): pass\n", encoding="utf-8")
        (tmp_path / "scripts/ci_unit_test_timings.json").write_text(
            json.dumps({"durations_seconds": {unsplittable_rel: 160.0}}),
            encoding="utf-8",
        )
        unsplittable_tasks = lanes_mod._expand_and_order_tasks(
            [lanes_mod._PlannedFile(path=unsplittable_rel, budget=1280, baseline="160")],
            lanes=4,
        )
        assert len(unsplittable_tasks) == 1
        assert unsplittable_tasks[0].batch_count == 1


def test_shared_tagged_device_seed_preserves_sibling_release_tree(tmp_path: Path, monkeypatch) -> None:
    """Shared tagged_device_seed keeps the pinned sibling ``release`` tree for device_cleanup_home consumers."""
    cache_dir = tmp_path / "released-seeds"
    cache_dir.mkdir()
    monkeypatch.setenv("AVIBE_CI_RELEASED_SEED_CACHE_DIR", str(cache_dir))

    probe = tmp_path / "test_sibling_release_tree.py"
    probe.write_text(
        "def test_release_sibling(tagged_device_seed):\n"
        "    empty = tagged_device_seed('empty-file')\n"
        "    tree = empty.parent.parent / 'release'\n"
        "    assert tree.is_dir()\n"
        "    assert (tree / 'storage' / 'mobile_store.py').is_file()\n",
        encoding="utf-8",
    )
    child_env = {
        **{k: v for k, v in os.environ.items() if k != "AVIBE_CI_JUNIT_DIR"},
        "AVIBE_CI_RELEASED_SEED_CACHE_DIR": str(cache_dir),
        "PYTEST_ADDOPTS": "",
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(probe),
            "-c",
            str(ROOT / "pyproject.toml"),
            "--rootdir",
            str(ROOT),
            "--confcutdir",
            str(ROOT),
            "-o",
            "addopts=",
            "-p",
            "tests.conftest",
            "-p",
            "no:randomly",
            "--basetemp",
            str(tmp_path / "pytest-tmp"),
            "-q",
        ],
        cwd=ROOT,
        env=child_env,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

