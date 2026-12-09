"""Contract tests for cached Alembic ScriptDirectory reuse in upgrades, stamps, and runtime readiness.

Protects four invariants:
1. Repeated ``run_migrations()`` upgrades and ``_stamp_existing_initial_schema()``
   stamps in one process load revision ``.py`` files only once instead of calling
   ``ScriptDirectory.from_config()`` on every upgrade/stamp invocation.
2. Monkeypatching ``storage.migrations.command.upgrade`` or
   ``storage.migrations.command.stamp`` (or ``storage.migrations.command``) still
   intercepts cleanly so failure-injection and boundary tests are unaffected.
3. Custom temporary ``script_location`` graphs in ``tmp_path`` and non-default
   Alembic ``Config`` options (e.g. ``file_template``, ``version_locations``) are
   never poisoned by or stale-cached against the repo default graph.
4. ``vibe.runtime.mark_service_instance_started()`` reuses ``_script_directory(cfg)``
   when checking SQLite backup readiness instead of reloading via
   ``ScriptDirectory.from_config(cfg)``.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import util as alembic_util
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util import CommandError

from config import paths
from storage import backups, importer, migrations
from storage.device_migration_target import device_boundary
from vibe import runtime

pytestmark = pytest.mark.no_sqlite_template


def _write_minimal_env_py(alembic_root: Path) -> None:
    (alembic_root / "env.py").write_text(
        "\n".join(
            [
                "from alembic import context",
                "from sqlalchemy import engine_from_config, pool",
                "",
                "config = context.config",
                "connectable = engine_from_config(",
                "    config.get_section(config.config_ini_section, {}),",
                '    prefix="sqlalchemy.",',
                "    poolclass=pool.NullPool,",
                ")",
                "with connectable.connect() as connection:",
                "    context.configure(connection=connection)",
                "    with context.begin_transaction():",
                "        context.run_migrations()",
                "",
            ]
        ),
        encoding="utf-8",
    )


def _write_synthetic_revision(
    versions_dir: Path,
    *,
    filename: str,
    revision: str,
    down_revision: str | None,
    table_name: str,
) -> Path:
    path = versions_dir / filename
    path.write_text(
        "\n".join(
            [
                "from alembic import op",
                "import sqlalchemy as sa",
                f"revision = {revision!r}",
                f"down_revision = {down_revision!r}",
                "branch_labels = None",
                "depends_on = None",
                "def upgrade():",
                f"    op.create_table({table_name!r}, sa.Column('id', sa.Integer, primary_key=True))",
                "def downgrade():",
                f"    op.drop_table({table_name!r})",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return path


def _create_initial_tables_db(db_path: Path) -> None:
    """Create an unversioned SQLite DB containing only INITIAL_TABLES."""
    with closing(sqlite3.connect(db_path)) as conn:
        for table in sorted(migrations.INITIAL_TABLES):
            if table == "state_meta":
                conn.execute(
                    'CREATE TABLE "state_meta" (key TEXT PRIMARY KEY, value_json TEXT, updated_at TEXT)'
                )
            else:
                conn.execute(f'CREATE TABLE "{table}" (id TEXT PRIMARY KEY)')
        conn.commit()


def test_repeated_upgrades_and_stamps_load_revision_files_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Warm upgrades and stamps execute zero revision-file reloads."""
    migrations._installed_script_directory.cache_clear()

    loaded_files: list[str] = []
    original_load = alembic_util.load_python_file

    def counted_load(dir_, filename):
        loaded_files.append(filename)
        return original_load(dir_, filename)

    from_config_calls = 0
    original_from_config = ScriptDirectory.from_config.__func__

    @classmethod
    def counted_from_config(cls, config):
        nonlocal from_config_calls
        from_config_calls += 1
        return original_from_config(cls, config)

    monkeypatch.setattr(alembic_util, "load_python_file", counted_load)
    monkeypatch.setattr(ScriptDirectory, "from_config", counted_from_config)

    # 1. Cold upgrade loads each revision file exactly once, plus env.py per frame.
    db1 = tmp_path / "cold.sqlite"
    migrations.run_migrations(db1)

    installed = migrations._script_directory(migrations.alembic_config(db1))
    total_revisions = sum(1 for _ in installed.walk_revisions())
    cut = device_boundary(installed)
    assert cut is not None
    expected_frames = len({cut.down_revision, cut.revision, installed.get_current_head()})

    env_loads_cold = sum(1 for name in loaded_files if name == "env.py")
    version_loads_cold = len(loaded_files) - env_loads_cold
    assert from_config_calls == 1
    assert version_loads_cold == total_revisions
    assert env_loads_cold == expected_frames

    # 2. Warm upgrade on a fresh DB reloads ZERO revision files.
    loaded_files.clear()
    from_config_calls = 0

    db2 = tmp_path / "warm.sqlite"
    migrations.run_migrations(db2)

    env_loads_warm = sum(1 for name in loaded_files if name == "env.py")
    version_loads_warm = len(loaded_files) - env_loads_warm
    assert from_config_calls == 0
    assert version_loads_warm == 0
    assert env_loads_warm == expected_frames
    with closing(sqlite3.connect(db2)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (installed.get_current_head(),)
        ]

    # 3. Warm stamp on an unversioned initial-tables DB also reloads ZERO revision files.
    loaded_files.clear()
    from_config_calls = 0

    stamp_db = tmp_path / "initial_unversioned.sqlite"
    _create_initial_tables_db(stamp_db)
    stamp_cfg = migrations.alembic_config(stamp_db)
    migrations._stamp_existing_initial_schema(stamp_db, stamp_cfg)

    env_loads_stamp = sum(1 for name in loaded_files if name == "env.py")
    version_loads_stamp = len(loaded_files) - env_loads_stamp
    assert from_config_calls == 0
    assert version_loads_stamp == 0
    assert env_loads_stamp == 1
    with closing(sqlite3.connect(stamp_db)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (migrations.INITIAL_REVISION,)
        ]


def test_monkeypatched_command_upgrade_and_stamp_still_intercept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests patching command.upgrade or command.stamp retain full interception."""
    upgrade_calls: list[str] = []

    def failing_upgrade(cfg: Config, revision: str) -> None:
        upgrade_calls.append(revision)
        raise RuntimeError("injected upgrade failure")

    monkeypatch.setattr(migrations.command, "upgrade", failing_upgrade)
    with pytest.raises(RuntimeError, match="injected upgrade failure"):
        migrations.run_migrations(tmp_path / "upgrade_intercept.sqlite")
    assert len(upgrade_calls) == 1

    stamp_calls: list[str] = []

    def recording_stamp(cfg: Config, revision: str) -> None:
        stamp_calls.append(revision)

    monkeypatch.setattr(migrations.command, "stamp", recording_stamp)
    stamp_db = tmp_path / "stamp_intercept.sqlite"
    _create_initial_tables_db(stamp_db)
    migrations._stamp_existing_initial_schema(stamp_db, migrations.alembic_config(stamp_db))
    assert stamp_calls == [migrations.INITIAL_REVISION]

    # Range syntax parity with alembic.command.upgrade(sql=False).
    monkeypatch.undo()
    with pytest.raises(CommandError, match="Range revision not allowed"):
        migrations._run_alembic_upgrade(migrations.alembic_config(tmp_path / "range.sqlite"), "a:b")


def test_custom_tmp_script_location_and_config_options_never_poison_repo_cache(
    tmp_path: Path,
) -> None:
    """Custom tmp_path script_location and non-default Config options stay isolated."""
    repo_cfg = migrations.alembic_config(tmp_path / "repo.sqlite")
    repo_script = migrations._script_directory(repo_cfg)
    repo_head = repo_script.get_current_head()
    assert repo_head is not None

    custom_root = tmp_path / "custom_alembic"
    versions_dir = custom_root / "versions"
    versions_dir.mkdir(parents=True)
    _write_minimal_env_py(custom_root)
    _write_synthetic_revision(
        versions_dir,
        filename="20260101_0001_first.py",
        revision="20260101_0001",
        down_revision=None,
        table_name="custom_first",
    )

    custom_db = tmp_path / "custom.sqlite"
    custom_cfg = Config()
    migrations.set_literal_main_option(custom_cfg, "script_location", str(custom_root))
    migrations.set_literal_main_option(custom_cfg, "sqlalchemy.url", f"sqlite:///{custom_db}")

    migrations._run_alembic_upgrade(custom_cfg, "head")
    with closing(sqlite3.connect(custom_db)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("20260101_0001",)
        ]
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "custom_first" in tables

    # Adding a second revision in tmp_path must take effect immediately (no stale cache).
    _write_synthetic_revision(
        versions_dir,
        filename="20260102_0002_second.py",
        revision="20260102_0002",
        down_revision="20260101_0001",
        table_name="custom_second",
    )
    migrations._run_alembic_upgrade(custom_cfg, "head")
    with closing(sqlite3.connect(custom_db)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("20260102_0002",)
        ]
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"custom_first", "custom_second"}.issubset(tables)

    # Repo default cache remains completely unaffected.
    assert migrations._script_directory(repo_cfg) is repo_script
    assert migrations._script_directory(repo_cfg).get_current_head() == repo_head

    # Non-default file_template bypasses the cache and preserves custom Config options.
    templated_cfg = Config()
    migrations.set_literal_main_option(templated_cfg, "script_location", str(migrations.alembic_dir()))
    migrations.set_literal_main_option(templated_cfg, "file_template", "%(rev)s_%(slug)s")
    templated_script = migrations._script_directory(templated_cfg)
    assert templated_script is not repo_script
    assert templated_script.file_template == "%(rev)s_%(slug)s"


def test_runtime_backup_readiness_uses_cached_script_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """mark_service_instance_started() reuses _script_directory(cfg) instead of from_config."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "instance"))
    db = paths.get_sqlite_state_path()
    assert db.resolve().is_relative_to(tmp_path.resolve())

    # Prepare a migrated DB and a validated backup attempt, warming the cache first.
    migrations.run_migrations(db)
    head = migrations._script_directory(migrations.alembic_config(db)).get_current_head()
    assert head is not None

    backup_dir = backups.create_sqlite_migration_backup(db, to_revisions={head})
    attempt_id = backups.begin_sqlite_backup_migration(db, backup_dir)
    backups.complete_sqlite_backup_migration(db, attempt_id)
    importer.reset_ensured_sqlite_state()
    try:
        importer.ensure_sqlite_state()
        assert importer.validated_sqlite_backup_attempt(db) == attempt_id

        from_config_calls = 0
        original_from_config = ScriptDirectory.from_config.__func__

        @classmethod
        def counted_from_config(cls, config):
            nonlocal from_config_calls
            from_config_calls += 1
            return original_from_config(cls, config)

        load_calls = 0
        original_load = alembic_util.load_python_file

        def counted_load(dir_, filename):
            nonlocal load_calls
            load_calls += 1
            return original_load(dir_, filename)

        monkeypatch.setattr(ScriptDirectory, "from_config", counted_from_config)
        monkeypatch.setattr(alembic_util, "load_python_file", counted_load)

        runtime.acquire_service_instance_lock()
        try:
            runtime.mark_service_instance_started()
        finally:
            runtime.release_service_instance_lock()

        assert from_config_calls == 0
        assert load_calls == 0

        manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["expiry_lifecycle"]["attempt_id"] == attempt_id
        assert manifest["expiry_lifecycle"]["phase"] == "ready"
        assert "ready_at" in manifest["expiry_lifecycle"]
    finally:
        importer.reset_ensured_sqlite_state()
