"""Unit tests for dynamic work-stealing, tmpfs seed sharing, and release-source isolation."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import time

import pytest

from scripts import ci_migration_release_guard_lanes as guard_lanes
from tests import test_device_health_release_compat as compat

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = str(ROOT / "scripts/ci_migration_release_guard_lanes.py")


def test_expand_lanes_splits_heavy_files_and_preserves_exact_node_coverage() -> None:
    """Sub-file and multi-target expansion accounts for every node once with proper slot weights and worker caps."""
    cutover = "tests/test_device_cutover_released.py"
    cutover_nodes = [
        *[f"{cutover}::test_released_callers_across_the_two_seals[r{i}]" for i in range(5)],
        *[f"{cutover}::test_recover_interrupted_private_upload[m{i}]" for i in range(4)],
        f"{cutover}::test_original_private_v1_days_survive[v3.2.8]",
        f"{cutover}::test_original_private_v1_days_survive[gh-v3.2.9rc1]",
        f"{cutover}::test_pair_staging_survives_process_death_without_duplicate_backups",
    ]
    compat_file = "tests/test_device_health_release_compat.py"
    compat_nodes = [
        *[f"{compat_file}::test_released_phone_continues_on_the_same_pairing[r{i}]" for i in range(5)],
        f"{compat_file}::test_historical_master_health_refresh_controls",
        f"{compat_file}::test_original_v328_phone_off_matches_master_on_two_copies",
        f"{compat_file}::test_service_start_does_not_replace_a_released_ui_listener",
        f"{compat_file}::test_pre_adoption_live_read_matches_released_command",
    ]
    upgrade_file = "tests/test_device_sealed_health_upgrade.py"
    upgrade_nodes = [f"{upgrade_file}::test_first_private_work_without_an_index[{i}]" for i in range(7)]
    guard_file = guard_lanes.MIGRATION_GUARD_FILE
    sweep_node = f"{guard_file}::{guard_lanes.MIGRATION_GUARD_SWEEP_TEST}"
    guard_nodes = [f"{guard_file}::test_fast_a", sweep_node, f"{guard_file}::test_fast_b"]

    lanes = [
        [guard_file],
        [cutover],
        [
            compat_file,
            "tests/test_device_legacy_cut.py",
            "tests/test_device_legacy_notice.py",
            "tests/test_github_read_retry.py",
        ],
        [
            upgrade_file,
            "tests/release_vault_measurement.py::test_a",
            "tests/release_vault_measurement.py::test_b",
            "tests/test_epoch3_low_space.py::test_x",
        ],
    ]
    units = guard_lanes._expand_lanes_to_work_units(
        lanes,
        max_workers=4,
        guard_slot_weight=2,
        collected={
            guard_file: guard_nodes,
            cutover: cutover_nodes,
            compat_file: compat_nodes,
            upgrade_file: upgrade_nodes,
        },
        split_enabled=True,
    )

    # Lane 0 splits the populated sweep (weight=2, highest priority, capped env) from the fast tests (priority=700).
    lane0 = [u for u in units if u.lane_index == 0]
    assert len(lane0) == 2
    assert lane0[0].pytest_args == (sweep_node,)
    assert lane0[0].slot_weight == 2
    assert lane0[0].priority == 1000
    assert lane0[0].env_overrides == ((guard_lanes.MIGRATION_GUARD_WORKERS_ENV, "2"),)
    assert lane0[1].pytest_args == (guard_file, "-k", f"not {guard_lanes.MIGRATION_GUARD_SWEEP_TEST}")
    assert lane0[1].slot_weight == 1
    assert lane0[1].priority == 700

    # Lane 1 expands all 12 cutover nodes into 5 solo heavy units + 2 balanced rest batches.
    lane1 = [u for u in units if u.lane_index == 1]
    assert len(lane1) == 7
    lane1_nodes = [arg for u in lane1 for arg in u.pytest_args]
    assert len(lane1_nodes) == len(cutover_nodes)
    assert set(lane1_nodes) == set(cutover_nodes)

    # Lane 2 splits compat_file into 3 batches + legacy_cut + 1 fast-tail batch (notice + github_read_retry).
    lane2 = [u for u in units if u.lane_index == 2]
    assert len(lane2) == 5
    compat_emitted = [
        arg for u in lane2 if any(a.startswith(f"{compat_file}::") for a in u.pytest_args) for arg in u.pytest_args
    ]
    assert len(compat_emitted) == len(compat_nodes)
    assert set(compat_emitted) == set(compat_nodes)
    assert any(
        u.pytest_args == ("tests/test_device_legacy_notice.py", "tests/test_github_read_retry.py")
        for u in lane2
    )

    # Lane 3 batches upgrade_file into 2 units and groups fast tail targets into 1 unit.
    lane3 = [u for u in units if u.lane_index == 3]
    assert len(lane3) == 3
    upgrade_emitted = [
        arg for u in lane3 if any(a.startswith(f"{upgrade_file}::") for a in u.pytest_args) for arg in u.pytest_args
    ]
    assert len(upgrade_emitted) == len(upgrade_nodes)
    assert set(upgrade_emitted) == set(upgrade_nodes)
    assert any(
        u.pytest_args
        == (
            "tests/release_vault_measurement.py::test_a",
            "tests/release_vault_measurement.py::test_b",
            "tests/test_epoch3_low_space.py::test_x",
        )
        for u in lane3
    )

    # Tight pool limit clamps BOTH slot_weight and the migration sweep's AVIBE_MIGRATION_GUARD_WORKERS override.
    capped = guard_lanes._expand_lanes_to_work_units(
        [[guard_file]],
        max_workers=1,
        guard_slot_weight=4,
        collected={guard_file: guard_nodes},
        split_enabled=True,
    )
    assert capped[0].slot_weight == 1
    assert capped[0].env_overrides == ((guard_lanes.MIGRATION_GUARD_WORKERS_ENV, "1"),)

    # Ambiguous sweep substring falls back safely to running the whole migration guard file as one unit.
    ambiguous = guard_lanes._expand_lanes_to_work_units(
        [[guard_file]],
        max_workers=4,
        guard_slot_weight=2,
        collected={guard_file: [sweep_node, f"{sweep_node}_extra"]},
        split_enabled=True,
    )
    assert len(ambiguous) == 1
    assert ambiguous[0].pytest_args == (guard_file,)
    assert ambiguous[0].slot_weight == 2
    assert ambiguous[0].env_overrides == ((guard_lanes.MIGRATION_GUARD_WORKERS_ENV, "2"),)

    # Opting out of splitting preserves exact 1:1 lane mapping and still enforces worker cap.
    unsplit = guard_lanes._expand_lanes_to_work_units(
        lanes,
        max_workers=1,
        guard_slot_weight=2,
        collected={cutover: cutover_nodes},
        split_enabled=False,
    )
    assert [u.label for u in unsplit] == ["lane 0", "lane 1", "lane 2", "lane 3"]
    assert unsplit[0].slot_weight == 1
    assert unsplit[0].env_overrides == ((guard_lanes.MIGRATION_GUARD_WORKERS_ENV, "1"),)
    assert unsplit[1].pytest_args == (cutover,)

    # Real repo migration guard file passes fast AST sweep-split check.
    assert guard_lanes._can_split_migration_guard_sweep(str(ROOT / guard_file))


def test_dynamic_pool_shares_seed_cache_emits_unique_junit_and_cleans_up(tmp_path: Path) -> None:
    """Multi-target lanes steal work dynamically, share AVIBE_CI_RELEASED_SEED_CACHE_DIR, and emit distinct JUnit XMLs."""
    fake_shm = tmp_path / "fake_shm"
    fake_shm.mkdir()
    junit_dir = tmp_path / "junit"
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    (tmp_path / "conftest.py").write_text(
        "import os, time\n"
        "def pytest_configure(config):\n"
        "    d = os.environ.get('AVIBE_CI_JUNIT_DIR')\n"
        "    if d:\n"
        "        os.makedirs(d, exist_ok=True)\n"
        "        config.option.xmlpath = os.path.join(d, f'{os.getpid()}-{time.monotonic_ns()}.xml')\n",
        encoding="utf-8",
    )

    files = []
    for idx in range(3):
        tf = tmp_path / f"test_unit_{idx}.py"
        tf.write_text(
            "import json, os, pathlib\n"
            f"def test_u{idx}():\n"
            "    payload = {\n"
            "        'tmpdir': str(pathlib.Path(os.environ['TMPDIR']).resolve()),\n"
            "        'seed_cache': os.environ.get('AVIBE_CI_RELEASED_SEED_CACHE_DIR', ''),\n"
            "    }\n"
            f"    pathlib.Path({str(out_dir / f'u{idx}.json')!r}).write_text(json.dumps(payload), encoding='utf-8')\n",
            encoding="utf-8",
        )
        files.append(str(tf))

    base_env = {
        **{
            k: v
            for k, v in os.environ.items()
            if k
            not in (
                "AVIBE_CI_JUNIT_DIR",
                "AVIBE_CI_RELEASED_SEED_CACHE_DIR",
                "CI_UNIT_TEST_NO_TMPFS",
                "CI_UNIT_TEST_TMPFS_DIR",
                "CI_UNIT_TEST_NO_RELEASED_SEED_CACHE",
                "AVIBE_MIGRATION_GUARD_NO_SPLIT",
            )
        },
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
        "CI_UNIT_TEST_TMPFS_DIR": str(fake_shm),
    }

    proc = subprocess.run(
        [sys.executable, LAUNCHER, "--max-workers", "2", "--lane", *files],
        cwd=tmp_path,
        env={**base_env, "AVIBE_CI_JUNIT_DIR": str(junit_dir)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "[lane 0.0]" in proc.stdout and "[lane 0.1]" in proc.stdout and "[lane 0.2]" in proc.stdout
    assert len(list(junit_dir.glob("*.xml"))) == 3

    records = [json.loads((out_dir / f"u{i}.json").read_text(encoding="utf-8")) for i in range(3)]
    # All three units share the same tmpfs seed cache directory while keeping isolated TMPDIRs.
    seed_caches = {r["seed_cache"] for r in records}
    assert len(seed_caches) == 1
    seed_cache = Path(next(iter(seed_caches))).resolve()
    seed_cache.relative_to(fake_shm.resolve())
    assert len({r["tmpdir"] for r in records}) == 3
    for r in records:
        Path(r["tmpdir"]).relative_to(fake_shm.resolve())
    assert list(fake_shm.iterdir()) == []

    # Caller-provided AVIBE_CI_RELEASED_SEED_CACHE_DIR is preserved and never deleted by the launcher.
    caller_cache = tmp_path / "caller_seed_cache"
    caller_cache.mkdir()
    sentinel = caller_cache / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")
    proc_caller = subprocess.run(
        [sys.executable, LAUNCHER, "--max-workers", "2", "--lane", files[0]],
        cwd=tmp_path,
        env={**base_env, "AVIBE_CI_RELEASED_SEED_CACHE_DIR": str(caller_cache)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_caller.returncode == 0, proc_caller.stdout + proc_caller.stderr
    rec0 = json.loads((out_dir / "u0.json").read_text(encoding="utf-8"))
    assert Path(rec0["seed_cache"]).resolve() == caller_cache.resolve()
    assert sentinel.read_text(encoding="utf-8") == "keep"

    # Opt-out via CI_UNIT_TEST_NO_RELEASED_SEED_CACHE=1 strips inherited cache env var.
    proc_no_cache = subprocess.run(
        [sys.executable, LAUNCHER, "--max-workers", "2", "--lane", files[0]],
        cwd=tmp_path,
        env={
            **base_env,
            "AVIBE_CI_RELEASED_SEED_CACHE_DIR": str(caller_cache),
            "CI_UNIT_TEST_NO_RELEASED_SEED_CACHE": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_no_cache.returncode == 0, proc_no_cache.stdout + proc_no_cache.stderr
    rec_no_cache = json.loads((out_dir / "u0.json").read_text(encoding="utf-8"))
    assert rec_no_cache["seed_cache"] == ""


def test_migration_sweep_subprocess_receives_capped_worker_count(tmp_path: Path) -> None:
    """--max-workers caps AVIBE_MIGRATION_GUARD_WORKERS inside the migration sweep subprocess itself."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    out_file = tmp_path / "seen_workers.txt"
    guard_copy = tests_dir / "test_migration_release_guard.py"
    guard_copy.write_text(
        "import os, pathlib\n"
        f"def {guard_lanes.MIGRATION_GUARD_SWEEP_TEST}():\n"
        f"    pathlib.Path({str(out_file)!r}).write_text(os.environ.get('AVIBE_MIGRATION_GUARD_WORKERS', ''), encoding='utf-8')\n"
        "def test_other():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    env = {
        **{k: v for k, v in os.environ.items() if k not in ("AVIBE_CI_JUNIT_DIR", "AVIBE_MIGRATION_GUARD_NO_SPLIT")},
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
        "CI_UNIT_TEST_NO_TMPFS": "1",
        "AVIBE_MIGRATION_GUARD_WORKERS": "4",
    }
    proc = subprocess.run(
        [sys.executable, LAUNCHER, "--max-workers", "1", "--lane", "tests/test_migration_release_guard.py"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert out_file.read_text(encoding="utf-8") == "1"


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group cancellation check")
def test_sigterm_during_preparation_stops_prep_children_and_cleans_tmpfs(tmp_path: Path) -> None:
    """SIGTERM arriving while collection is running terminates the prep process group promptly."""
    import psutil

    fake_shm = tmp_path / "fake_shm"
    fake_shm.mkdir()
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    pid_file = tmp_path / "collector.pid"
    pid_tmp = tmp_path / "collector.pid.tmp"

    # Create a synthetic file matching a splittable target whose import sleeps during --collect-only.
    target = tests_dir / "test_device_cutover_released.py"
    target.write_text(
        "import os, pathlib, time\n"
        f"tmp = pathlib.Path({str(pid_tmp)!r})\n"
        "tmp.write_text(str(os.getpid()), encoding='utf-8')\n"
        f"tmp.replace({str(pid_file)!r})\n"
        "time.sleep(60)\n"
        "def test_placeholder():\n"
        "    assert True\n",
        encoding="utf-8",
    )

    env = {
        **{
            k: v
            for k, v in os.environ.items()
            if k not in ("AVIBE_CI_JUNIT_DIR", "CI_UNIT_TEST_NO_TMPFS", "AVIBE_MIGRATION_GUARD_NO_SPLIT")
        },
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTEST_ADDOPTS": "",
        "CI_UNIT_TEST_TMPFS_DIR": str(fake_shm),
    }

    proc = subprocess.Popen(
        [sys.executable, LAUNCHER, "--lane", "tests/test_device_cutover_released.py"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    collector_pid: int | None = None
    born: float | None = None
    try:
        deadline = time.monotonic() + 15.0
        while not pid_file.exists() or not pid_file.read_text(encoding="utf-8").strip():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        collector_pid = int(pid_file.read_text(encoding="utf-8").strip())
        born = psutil.Process(collector_pid).create_time()
        started_cancel = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=15)
        assert time.monotonic() - started_cancel < 10.0
        assert proc.returncode == 128 + signal.SIGTERM, stdout + stderr
        assert list(fake_shm.iterdir()) == []

        gone_deadline = time.monotonic() + 5.0
        while time.monotonic() < gone_deadline:
            try:
                live = psutil.Process(collector_pid)
                if live.create_time() != born or live.status() == psutil.STATUS_ZOMBIE:
                    break
            except psutil.NoSuchProcess:
                break
            time.sleep(0.05)
        else:
            pytest.fail(f"collector pid {collector_pid} remained alive after SIGTERM")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if collector_pid is not None and born is not None:
            try:
                live = psutil.Process(collector_pid)
                if live.create_time() == born and live.status() != psutil.STATUS_ZOMBIE:
                    live.kill()
            except psutil.NoSuchProcess:
                pass


def test_source_hardlink_is_read_only_and_pre_move_seed_guard_refuses_paired_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cached source files are immutable hardlinks on POSIX, and paired DBs are refused by the seed cache."""
    # Verify _make_files_read_only + _link_or_copy isolates cache integrity and allows rmtree cleanup.
    cached = tmp_path / "cached"
    (cached / "pkg").mkdir(parents=True)
    cached_py = cached / "pkg" / "mod.py"
    cached_py.write_text("VALUE = 1\n", encoding="utf-8")
    compat._make_files_read_only(cached)

    dest = tmp_path / "dest"
    shutil.copytree(cached, dest, copy_function=compat._link_or_copy, dirs_exist_ok=True)
    dest_py = dest / "pkg" / "mod.py"
    assert dest_py.read_text(encoding="utf-8") == "VALUE = 1\n"
    if os.name == "posix":
        assert dest_py.samefile(cached_py)
        assert (dest_py.stat().st_mode & 0o222) == 0
        assert (dest_py.parent.stat().st_mode & 0o200) != 0
        # Root bypasses discretionary POSIX write bits, so only assert EACCES under an unprivileged identity.
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            with pytest.raises(PermissionError):
                dest_py.write_text("MUTATED = 2\n", encoding="utf-8")
    # Creating sibling files (like __pycache__) inside dest leaves cached untouched.
    pycache = dest / "pkg" / "__pycache__"
    pycache.mkdir()
    (pycache / "mod.pyc").write_bytes(b"pyc")
    assert not (cached / "pkg" / "__pycache__").exists()
    shutil.rmtree(dest)
    assert cached_py.read_text(encoding="utf-8") == "VALUE = 1\n"

    # Verify _checkpoint_and_verify_pre_move_seed rejects any database carrying a paired cutover receipt.
    paired_home = tmp_path / "paired_home"
    db_path = paired_home / "instance" / "state" / "vibe.sqlite"
    db_path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("CREATE TABLE state_meta (key TEXT PRIMARY KEY, value_json TEXT)")
        conn.execute(
            "INSERT INTO state_meta (key, value_json) VALUES ('device.storage.cut.v1', '{\"phase\":\"paired\"}')"
        )
    with pytest.raises(AssertionError, match="paired/cut"):
        compat._checkpoint_and_verify_pre_move_seed(paired_home)

    # Verify run_phone caches pre-move producer seeds across calls and always copies fresh distinct inodes.
    fake_cache = tmp_path / "shared_cache"
    fake_cache.mkdir()
    monkeypatch.setenv("AVIBE_CI_RELEASED_SEED_CACHE_DIR", str(fake_cache))
    monkeypatch.delenv("CI_UNIT_TEST_NO_RELEASED_SEED_CACHE", raising=False)
    monkeypatch.setattr(compat, "_PHONE_SEED_CACHE", {})

    fake_tree = (tmp_path / "fake_tree").resolve()
    fake_tree.mkdir()
    monkeypatch.setitem(compat._EXTRACTED_TREE_KEY, os.path.realpath(fake_tree), ("deadbeef" * 5, ("config",)))

    calls: list[tuple[Path, str]] = []

    def fake_uncached(_tree: Path, target_home: Path, phase: str) -> None:
        calls.append((Path(target_home), phase))
        state_dir = Path(target_home) / "instance" / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(state_dir / "vibe.sqlite")) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS state_meta (key TEXT PRIMARY KEY, value_json TEXT)")
        (Path(target_home) / "phone.json").write_text('{"device_id":"d1"}', encoding="utf-8")

    monkeypatch.setattr(compat, "_run_phone_uncached", fake_uncached)

    home1 = tmp_path / "home1"
    home2 = tmp_path / "home2"
    home1.mkdir(mode=0o700)
    home2.mkdir(mode=0o700)
    compat.run_phone(fake_tree, home1, "pair")
    compat.run_phone(fake_tree, home2, "pair")

    assert len(calls) == 1
    assert (home1 / "phone.json").read_text(encoding="utf-8") == '{"device_id":"d1"}'
    assert (home2 / "phone.json").read_text(encoding="utf-8") == '{"device_id":"d1"}'
    # Writable home files must NEVER be hardlinked across tests.
    assert not (home1 / "instance/state/vibe.sqlite").samefile(home2 / "instance/state/vibe.sqlite")
    assert not (home1 / "phone.json").samefile(home2 / "phone.json")

    # Non-producer phases bypass the producer seed cache.
    compat.run_phone(fake_tree, home1, "resume-control")
    assert len(calls) == 2
