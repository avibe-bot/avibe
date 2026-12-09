"""Lazy default-SQLite template seeding in ``tests/conftest.py`` stays hermetic and equivalent.

Stores and services that reach ``storage.importer.ensure_sqlite_state`` indirectly
(without naming default SQLite helpers in the test module's own AST) reuse the
session-scoped head-migrated template instead of replaying every Alembic revision
per test. These tests verify the boundaries that make that reuse equivalent to a
fresh initialization:

- tests that never import ``storage.importer`` do not import it or build a template;
- each test receives an isolated database copy inside its own ``tmp_path``;
- legacy JSON files, explicit non-default paths, patched migration entry points,
  and ``no_sqlite_template`` tests all run the real unseeded repair/import path;
- mid-test ``from storage.importer import ensure_sqlite_state`` bindings are
  restored before subsequent opted-out tests run.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest_plugins = ("pytester",)

_PURE_NON_SQLITE = """
import sys


def test_non_sqlite_module_never_imports_importer():
    assert "storage.importer" not in sys.modules
"""

_INDIRECT_SQLITE = """
import json
from pathlib import Path

import pytest


def test_indirect_store_uses_lazy_template_without_replaying_repair(tmp_path):
    from config import paths
    from core.vibe_agents import VibeAgentStore

    expected_db = paths.get_state_dir() / "vibe.sqlite"
    assert not expected_db.exists()
    store = VibeAgentStore()
    try:
        store.create(name="isolated-agent", backend="vibey")
        assert store.get("isolated-agent") is not None
        assert store.db_path.resolve().is_relative_to(tmp_path.resolve())
        # Template seeding skips repair/backup creation for an empty default home.
        assert list((paths.get_state_dir() / "backups").glob("sqlite-state-migration-*")) == []
    finally:
        store.close()


def test_second_indirect_store_test_is_isolated_from_first(tmp_path):
    from core.vibe_agents import VibeAgentStore

    store = VibeAgentStore()
    try:
        assert store.get("isolated-agent") is None
        assert store.db_path.resolve().is_relative_to(tmp_path.resolve())
    finally:
        store.close()


def test_lazy_seed_preserves_database_created_during_copy(monkeypatch):
    from contextlib import closing
    import os
    import shutil
    import sqlite3
    from config import paths
    from storage import importer

    target = paths.get_state_dir() / "vibe.sqlite"
    copy = shutil.copy2
    winner = None
    inode = None

    def copy_while_another_opener_wins(source, staging):
        nonlocal winner, inode
        result = copy(source, staging)
        if Path(staging).parent != target.parent or Path(source).name != target.name:
            return result
        # Force the interleaving without sleeps. A real connection owns the
        # destination (and its WAL) before the finished clone is published.
        copy(source, target)
        os.chmod(target, 0o600)
        winner = sqlite3.connect(target)
        assert winner.execute("pragma journal_mode=WAL").fetchone() == ("wal",)
        winner.execute("create table competing_writer(value)")
        winner.execute("insert into competing_writer values ('winner')")
        winner.commit()
        inode = target.stat().st_ino
        return result

    monkeypatch.setattr(shutil, "copy2", copy_while_another_opener_wins)
    try:
        importer.ensure_sqlite_state(db_path=target)
        assert target.stat().st_ino == inode
        with closing(sqlite3.connect(target)) as reader:
            assert reader.execute("select value from competing_writer").fetchone() == ("winner",)
            assert reader.execute("pragma integrity_check").fetchall() == [("ok",)]
    finally:
        if winner is not None:
            winner.close()


def test_legacy_json_in_default_state_dir_bypasses_template_and_imports():
    from config import paths
    from config.v2_settings import SettingsStore

    state_dir = paths.get_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "settings.json").write_text(
        json.dumps(
            {
                "channels": {
                    "C123": {
                        "enabled": True,
                        "show_message_types": ["assistant"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    store = SettingsStore()
    try:
        channel = store.find_channel("C123", platform="slack")
        assert channel is not None
        assert channel.enabled is True
        assert list((state_dir / "backups").glob("sqlite-state-migration-*"))
    finally:
        store.close()


@pytest.mark.no_sqlite_template
def test_no_sqlite_template_opt_out_runs_real_repair_after_lazy_seeding():
    from config import paths
    from core import vibe_agents
    from storage import importer

    assert not getattr(importer.ensure_sqlite_state, "_avibe_template_seeder", False)
    assert not getattr(vibe_agents.ensure_sqlite_state, "_avibe_template_seeder", False)

    store = vibe_agents.VibeAgentStore()
    try:
        assert list((paths.get_state_dir() / "backups").glob("sqlite-state-migration-*"))
    finally:
        store.close()


def test_explicit_non_default_db_path_bypasses_template(tmp_path):
    from storage import importer

    custom_state = tmp_path / "custom-state"
    custom_db = custom_state / "vibe.sqlite"
    report = importer.ensure_sqlite_state(db_path=custom_db, state_dir=custom_state)
    assert report.imported is True
    assert report.backup_path is not None


def test_patched_internal_importer_helper_bypasses_template_before_building_it(monkeypatch):
    from config import paths
    from core.vibe_agents import VibeAgentStore
    from storage import importer

    observed = []
    original_write = importer._write_parsed_state

    def observe_write(target_db, parsed):
        observed.append(target_db)
        return original_write(target_db, parsed)

    monkeypatch.setattr(importer, "_write_parsed_state", observe_write)
    store = VibeAgentStore()
    try:
        assert observed == [(paths.get_state_dir() / "vibe.sqlite").resolve()]
    finally:
        store.close()


def test_patched_repair_bypasses_template(monkeypatch):
    from core.vibe_agents import VibeAgentStore
    from storage import importer

    calls = []

    def fake_repair(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("sentinel-repair-called")

    monkeypatch.setattr(importer, "repair_sqlite_state", fake_repair)
    with pytest.raises(RuntimeError, match="sentinel-repair-called"):
        VibeAgentStore()
    assert len(calls) == 1
"""


_PATCHED_FIRST_TEST = """
def test_patched_internal_importer_helper_bypasses_before_template_build(monkeypatch):
    from config import paths
    from core.vibe_agents import VibeAgentStore
    from storage import importer

    observed = []
    original_write = importer._write_parsed_state

    def observe_write(target_db, parsed):
        observed.append(target_db)
        return original_write(target_db, parsed)

    monkeypatch.setattr(importer, "_write_parsed_state", observe_write)
    store = VibeAgentStore()
    try:
        assert observed == [(paths.get_state_dir() / "vibe.sqlite").resolve()]
    finally:
        store.close()
"""


def test_non_sqlite_module_stays_lazy(pytester: pytest.Pytester, monkeypatch) -> None:
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    pytester.makepyfile(test_non_sqlite=_PURE_NON_SQLITE)
    result = pytester.runpytest_subprocess(
        "-p",
        "tests.conftest",
        "-p",
        "no:cacheprovider",
        "-p",
        "no:randomly",
    )
    result.assert_outcomes(passed=1)


def test_patched_importer_first_in_session_never_observes_template_build(
    pytester: pytest.Pytester, monkeypatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    pytester.makepyfile(test_patched_first=_PATCHED_FIRST_TEST)
    result = pytester.runpytest_subprocess(
        "-p",
        "tests.conftest",
        "-p",
        "no:cacheprovider",
        "-p",
        "no:randomly",
    )
    result.assert_outcomes(passed=1)


def test_indirect_sqlite_template_contracts(pytester: pytest.Pytester, monkeypatch) -> None:
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    pytester.makepyfile(test_indirect_sqlite=_INDIRECT_SQLITE)
    result = pytester.runpytest_subprocess(
        "-p",
        "tests.conftest",
        "-p",
        "no:cacheprovider",
        "-p",
        "no:randomly",
    )
    result.assert_outcomes(passed=8)
