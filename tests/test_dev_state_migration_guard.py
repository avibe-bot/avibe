from __future__ import annotations

from pathlib import Path

import pytest

from config import paths
from core import chat_discovery
from core.vibe_agents import VibeAgentStore
from storage import dev_state_guard, importer, migrations
from storage.background import SQLiteBackgroundTaskStore
from storage.migrations import UnsafeDefaultStateMigrationError
from vibe import cli, restart_supervisor, runtime


def _set_default_home_guard(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    db_path = home / ".avibe" / "state" / "vibe.sqlite"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(migrations.Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv(paths.AVIBE_HOME_ENV, raising=False)
    monkeypatch.delenv(migrations.ALLOW_DEV_STATE_MIGRATION_ENV, raising=False)
    monkeypatch.setattr(dev_state_guard, "_running_from_source_checkout", lambda: True)
    return db_path


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize("opener", [importer.ensure_sqlite_state, importer.repair_sqlite_state])
@pytest.mark.parametrize("dirname", [paths.AVIBE_HOME_DIRNAME, paths.LEGACY_HOME_DIRNAME])
def test_scratch_db_refuses_default_import_before_io(monkeypatch, tmp_path, opener, dirname):
    home = _set_default_home_guard(monkeypatch, tmp_path).parents[2]
    state = home / dirname / "state"
    state.mkdir(parents=True)
    settings = state / "settings.json"
    settings.write_bytes(b"{}")
    db = tmp_path / "scratch" / "vibe.sqlite"
    original_open = Path.open

    def check_open(path, *args, **kwargs):
        assert not path.is_relative_to(state), f"unexpected state file access: {path}"
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(Path, "open", check_open)
        guard.setattr(importer, "_registry_identity", lambda _: pytest.fail("checked DB identity before guard"))
        with pytest.raises(UnsafeDefaultStateMigrationError) as exc:
            opener(db_path=db, primary_platform="avibe")

    assert str(state) in str(exc.value)
    assert not db.parent.exists()
    assert list(state.iterdir()) == [settings]  # No backups, locks or sidecars.
    assert settings.read_bytes() == b"{}"


def test_guard_resolves_state_aliases_and_descendants_independently_of_db(monkeypatch, tmp_path):
    state = _set_default_home_guard(monkeypatch, tmp_path).parent
    state.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(state, target_is_directory=True)
    db = tmp_path / "scratch.sqlite"
    # A DB symlink must not move the protected JSON root to the DB target's parent.
    registry = tmp_path / "registry.sqlite"
    registry.touch()
    (state / "vibe.sqlite").symlink_to(registry)
    with pytest.raises(UnsafeDefaultStateMigrationError):
        migrations.guard_source_checkout_default_state_migration(registry, state_dir=tmp_path)
    for source in (alias, alias / "backups"):
        with pytest.raises(UnsafeDefaultStateMigrationError):
            migrations.guard_source_checkout_default_state_migration(db, state_dir=source)
    migrations.guard_source_checkout_default_state_migration(db, state_dir=state.with_name("state-dev"))


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize("mode", ["isolated_home", "explicit_dir", "override", "installed"])
def test_scratch_db_import_uses_allowed_state_dir(monkeypatch, tmp_path, mode):
    default_state = _set_default_home_guard(monkeypatch, tmp_path).parent
    state = default_state
    if mode == "isolated_home":
        state = tmp_path / "dev" / "state"
        monkeypatch.setenv(paths.AVIBE_HOME_ENV, str(state.parent))
    elif mode == "explicit_dir":
        state = tmp_path / "dev-state"
    elif mode == "override":
        monkeypatch.setenv(migrations.ALLOW_DEV_STATE_MIGRATION_ENV, "1")
    else:
        monkeypatch.setattr(dev_state_guard, "_running_from_source_checkout", lambda: False)

    db = tmp_path / "scratch.sqlite"
    report = importer.ensure_sqlite_state(db_path=db, state_dir=state if mode == "explicit_dir" else None)
    assert db.is_file() and report.imported
    assert report.backup_path is not None and report.backup_path.parent == state / "backups"
    assert report.backup_path.is_dir()
    if state != default_state:
        assert not default_state.exists()


def test_chat_discovery_guard_blocks_default_state_before_mkdir(monkeypatch, tmp_path: Path) -> None:
    db_path = _set_default_home_guard(monkeypatch, tmp_path)

    with pytest.raises(UnsafeDefaultStateMigrationError):
        chat_discovery._ensure_sqlite()

    assert not db_path.exists()
    assert not db_path.parent.exists()


def test_background_store_guard_blocks_default_state_before_mkdir(monkeypatch, tmp_path: Path) -> None:
    db_path = _set_default_home_guard(monkeypatch, tmp_path)

    with pytest.raises(UnsafeDefaultStateMigrationError):
        SQLiteBackgroundTaskStore()

    assert not db_path.exists()
    assert not db_path.parent.exists()


def test_vibe_agent_store_guard_blocks_default_state_before_mkdir(monkeypatch, tmp_path: Path) -> None:
    db_path = _set_default_home_guard(monkeypatch, tmp_path)

    with pytest.raises(UnsafeDefaultStateMigrationError):
        VibeAgentStore()

    assert not db_path.exists()
    assert not db_path.parent.exists()


def test_cli_start_guard_blocks_default_state_before_data_dirs(monkeypatch, tmp_path: Path) -> None:
    db_path = _set_default_home_guard(monkeypatch, tmp_path)

    with pytest.raises(UnsafeDefaultStateMigrationError):
        cli.cmd_start()

    assert not db_path.exists()
    assert not db_path.parent.exists()


def test_runtime_lock_guard_blocks_default_state_before_mkdir(monkeypatch, tmp_path: Path) -> None:
    db_path = _set_default_home_guard(monkeypatch, tmp_path)

    with pytest.raises(UnsafeDefaultStateMigrationError):
        runtime.acquire_service_instance_lock()

    assert not db_path.exists()
    assert not db_path.parent.exists()


def test_runtime_start_service_guard_blocks_default_state_before_mkdir(monkeypatch, tmp_path: Path) -> None:
    db_path = _set_default_home_guard(monkeypatch, tmp_path)

    with pytest.raises(UnsafeDefaultStateMigrationError):
        runtime.start_service(wait_for_ready=False)

    assert not db_path.exists()
    assert not db_path.parent.exists()


def test_restart_schedule_guard_blocks_default_state_before_status(monkeypatch, tmp_path: Path) -> None:
    db_path = _set_default_home_guard(monkeypatch, tmp_path)

    with pytest.raises(UnsafeDefaultStateMigrationError):
        restart_supervisor.schedule_restart(delay_seconds=60, vibe_path="/bin/vibe", trigger="test")

    assert not db_path.exists()
    assert not db_path.parent.exists()
    assert not (db_path.parents[1] / "runtime").exists()
    assert not (db_path.parents[1] / "logs").exists()


def test_restart_job_guard_blocks_before_stopping_runtime(monkeypatch, tmp_path: Path) -> None:
    db_path = _set_default_home_guard(monkeypatch, tmp_path)
    stopped = False

    def stop_runtime(*, stop_ui: bool = True):
        nonlocal stopped
        stopped = True
        return True, {}, 0.0, None, True, 0.0

    monkeypatch.setattr(restart_supervisor, "_stop_runtime_for_restart", stop_runtime)

    with pytest.raises(UnsafeDefaultStateMigrationError):
        restart_supervisor._run_restart_job(job_id="jobabc", delay_seconds=0, vibe_path="/bin/vibe", trigger="test")

    assert stopped is False
    assert not db_path.exists()
    assert not db_path.parent.exists()


def test_runtime_ensure_dirs_guard_blocks_legacy_home_before_migration(monkeypatch, tmp_path: Path) -> None:
    db_path = _set_default_home_guard(monkeypatch, tmp_path)
    home = db_path.parents[2]
    legacy_home = home / ".vibe_remote"
    legacy_state = legacy_home / "state"
    legacy_state.mkdir(parents=True)
    (legacy_state / "settings.json").write_text('{"ok":true}', encoding="utf-8")

    with pytest.raises(UnsafeDefaultStateMigrationError):
        runtime.ensure_dirs()

    assert legacy_home.is_dir()
    assert not (home / ".avibe").exists()


def test_paths_ensure_data_dirs_guard_blocks_legacy_home_before_migration(monkeypatch, tmp_path: Path) -> None:
    db_path = _set_default_home_guard(monkeypatch, tmp_path)
    home = db_path.parents[2]
    legacy_home = home / ".vibe_remote"
    legacy_state = legacy_home / "state"
    legacy_state.mkdir(parents=True)

    with pytest.raises(UnsafeDefaultStateMigrationError):
        paths.ensure_data_dirs()

    assert legacy_home.is_dir()
    assert not (home / ".avibe").exists()


@pytest.mark.parametrize('persist_migrations', [False, True])
def test_config_load_guard_precedes_recovery_backup_and_legacy_migration(monkeypatch, tmp_path, persist_migrations):
    from config.v2_config import V2Config

    db_path = _set_default_home_guard(monkeypatch, tmp_path)
    home = db_path.parents[2]
    legacy_config = home / '.vibe_remote' / 'config' / 'config.json'
    legacy_config.parent.mkdir(parents=True)
    legacy_config.write_bytes(b'not json')
    with pytest.raises(UnsafeDefaultStateMigrationError):
        V2Config.load(persist_migrations=persist_migrations)
    assert list(legacy_config.parent.iterdir()) == [legacy_config]
    assert not (home / '.avibe').exists()


def test_runtime_ensure_config_guard_blocks_before_default_workdir(monkeypatch, tmp_path: Path) -> None:
    db_path = _set_default_home_guard(monkeypatch, tmp_path)
    home = db_path.parents[2]

    with pytest.raises(UnsafeDefaultStateMigrationError):
        runtime.ensure_config()

    assert not (home / "work").exists()
    assert not db_path.exists()
    assert not db_path.parent.exists()


def test_regression_deployment_env_alone_does_not_bypass_default_state_guard(monkeypatch, tmp_path: Path) -> None:
    db_path = _set_default_home_guard(monkeypatch, tmp_path)
    monkeypatch.setenv("VIBE_DEPLOYMENT_ENV", "regression")

    with pytest.raises(UnsafeDefaultStateMigrationError):
        migrations.guard_source_checkout_default_state_migration(db_path)
