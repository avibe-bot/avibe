"""Pure-stdlib guard preventing source checkouts from touching default user state.

Kept free of SQLAlchemy, Alembic, and Pydantic so lightweight startup checks
(``vibe.runtime.ensure_dirs``, ``config.paths.ensure_data_dirs``, and the
short-lived device-cutover child worker) never pull in ORM modules just to
verify that ``AVIBE_HOME`` is isolated.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

from config import paths

_SOURCE_ROOT = Path(__file__).resolve().parents[1]
ALLOW_DEV_STATE_MIGRATION_ENV = "AVIBE_ALLOW_DEV_STATE_MIGRATION"


class UnsafeDefaultStateMigrationError(RuntimeError):
    """Raised when source-checkout code would migrate the user's default state."""


def _running_from_source_checkout() -> bool:
    return (_SOURCE_ROOT / "pyproject.toml").exists() and (_SOURCE_ROOT / "storage" / "migrations.py").exists()


def _default_user_state_dir_candidates() -> tuple[Path, Path]:
    home = Path.home().expanduser().resolve()
    return home / paths.AVIBE_HOME_DIRNAME / "state", home / paths.LEGACY_HOME_DIRNAME / "state"


def _env_flag_enabled(name: str) -> bool:
    value = os.environ.get(name)
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def guard_source_checkout_default_state_migration(
    db_path: Path | None = None, *, state_dir: Path | None = None
) -> None:
    if _env_flag_enabled(ALLOW_DEV_STATE_MIGRATION_ENV):
        return
    if not _running_from_source_checkout():
        return
    target_db = (db_path or paths.get_sqlite_state_path()).expanduser().resolve()
    default_dirs = _default_user_state_dir_candidates()
    # Resolve the DB and JSON/backup roots independently: vibe.sqlite itself may be a symlink.
    if any(target_db == (root / "vibe.sqlite").resolve() for root in default_dirs):
        target = f"DB at {target_db}"
    elif state_dir is not None:
        source = state_dir.expanduser().resolve()
        if not any(source.is_relative_to(root.resolve()) for root in default_dirs):
            return
        target = f"directory at {source}"
    else:
        return

    raise UnsafeDefaultStateMigrationError(
        "Refusing to run SQLite migrations from an Avibe source checkout "
        f"against the default user state {target}. "
        f"Source root: {_SOURCE_ROOT}. "
        "Set AVIBE_HOME to an isolated development directory before running "
        "worktree/source CLI commands. If you intentionally need to migrate the "
        f"default local state from source, set {ALLOW_DEV_STATE_MIGRATION_ENV}=1."
    )


def guard_source_checkout_default_state_bootstrap() -> None:
    """Delegate to storage.migrations when loaded (preserving test patches), else run stdlib guard."""
    if "storage.migrations" in sys.modules:
        import storage.migrations as migrations_mod

        bootstrap = getattr(migrations_mod, "guard_source_checkout_default_state_bootstrap", None)
        if bootstrap is not None:
            bootstrap()
            return
    guard_source_checkout_default_state_migration()
