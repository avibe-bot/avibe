"""Build deterministic read-only SQLite templates once per CI unit-test shard.

Invoked as a short-lived subprocess by ``scripts/ci_unit_test_lanes.py`` before
the prefork worker loop starts so the coordinator never imports repository
modules (``storage``, ``config``, ``core``, ``vibe``) prior to ``os.fork()``.

Each built template is checkpointed cleanly (no ``-wal``/``-shm``/``-journal``
sidecars), marked read-only (``0o444``), and paired with the exact Alembic
``(script_location, heads)`` signature recorded in ``manifest.json``. Test
processes in ``tests/conftest.py`` copy bytes from a matching template into
their own writable ``tmp_path`` database instead of replaying 100+ Alembic
migrations once per test file.
"""

from __future__ import annotations

from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import warnings

STATE_TEMPLATE_ENV = "AVIBE_CI_SQLITE_STATE_TEMPLATE"
SCHEMA_TEMPLATE_ENV = "AVIBE_CI_SQLITE_SCHEMA_TEMPLATE"
PRECUT_TEMPLATE_ENV = "AVIBE_CI_SQLITE_PRECUT_TEMPLATE"
SCRIPT_LOCATION_ENV = "AVIBE_CI_SQLITE_TEMPLATE_SCRIPT_LOCATION"
HEADS_ENV = "AVIBE_CI_SQLITE_TEMPLATE_HEADS"
ALL_TEMPLATE_ENV_VARS = (
    STATE_TEMPLATE_ENV,
    SCHEMA_TEMPLATE_ENV,
    PRECUT_TEMPLATE_ENV,
    SCRIPT_LOCATION_ENV,
    HEADS_ENV,
)

_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


def _has_sidecars(db_path: Path) -> bool:
    return any(
        db_path.with_name(f"{db_path.name}{suffix}").exists()
        for suffix in _SIDECAR_SUFFIXES
    )


def _finalize_template(built_path: Path, dest_path: Path) -> Path:
    from storage import db as storage_db

    storage_db.dispose_cached_sqlite_engines()
    with closing(sqlite3.connect(built_path)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    if _has_sidecars(built_path):
        raise RuntimeError(f"SQLite template still has sidecars after checkpoint: {built_path}")
    shutil.copyfile(built_path, dest_path)
    os.chmod(dest_path, 0o444)
    return dest_path


def _isolate_builder_home(home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    for var in ALL_TEMPLATE_ENV_VARS:
        os.environ.pop(var, None)
    os.environ.update(
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_STATE_HOME": str(home / ".local" / "state"),
            "AVIBE_HOME": str(home / ".avibe"),
            "CODEX_HOME": str(home / ".codex"),
            "CLAUDE_CONFIG_DIR": str(home / ".claude"),
            "AVIBE_ALLOW_DEV_STATE_MIGRATION": "1",
        }
    )


def _load_seed_empty_predecessor(registry_positions_file: Path):
    spec = importlib.util.spec_from_file_location("_avibe_ci_registry_positions", registry_positions_file)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load spec for {registry_positions_file}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.seed_empty_predecessor


def build_templates(out_dir: Path, *, repo_root: Path | None = None) -> dict[str, object]:
    """Build read-only state, schema, and (when available) precut SQLite templates."""
    root = (repo_root if repo_root is not None else Path.cwd()).resolve()
    root_str = str(root)
    # Prepend repo root ahead of site-packages even if already present later in sys.path.
    sys.path[:] = [root_str, *(entry for entry in sys.path if entry != root_str)]

    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    build_root = out_dir / "_build"
    shutil.rmtree(build_root, ignore_errors=True)
    build_root.mkdir(parents=True, mode=0o700)

    try:
        _isolate_builder_home(build_root / "home")

        from sqlalchemy.exc import SAWarning

        from storage import db as storage_db, importer, migrations

        cfg = migrations.alembic_config()
        raw_script_location = cfg.get_main_option("script_location")
        if not raw_script_location:
            raise RuntimeError("Alembic config is missing script_location")
        script_location = str(Path(raw_script_location).resolve())
        heads = list(migrations._script_directory(cfg).get_heads())
        if not heads:
            raise RuntimeError("Alembic migration graph has no heads")

        # Keep natural filenames (`vibe.sqlite`, `empty.sqlite`) matching conftest.py's local templates.
        state_dest = out_dir / "state" / "vibe.sqlite"
        schema_dest = out_dir / "schema" / "empty.sqlite"
        precut_dest = out_dir / "precut" / "vibe.sqlite"
        for dest in (state_dest, schema_dest, precut_dest):
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                category=SAWarning,
                message=r"Skipped unsupported reflection of expression-based index .*",
            )

            # 1. Full initialized state DB (matches conftest._sqlite_state_template_factory(pre_cut=False))
            state_dir = build_root / "state-template" / "state"
            state_built = state_dir / "vibe.sqlite"
            importer.ensure_sqlite_state(
                db_path=state_built,
                state_dir=state_dir,
                primary_platform="avibe",
            )
            _finalize_template(state_built, state_dest)
            importer.reset_ensured_sqlite_state()

            # 2. Raw schema-only DB (matches conftest._sqlite_schema_template_factory())
            schema_dir = build_root / "schema-template"
            schema_dir.mkdir(parents=True, exist_ok=True)
            schema_built = schema_dir / "empty.sqlite"
            migrations.run_migrations(schema_built)
            _finalize_template(schema_built, schema_dest)

            # 3. Pre-cut predecessor DB (matches conftest._sqlite_state_template_factory(pre_cut=True))
            precut_path_str: str | None = None
            registry_positions_file = root / "tests" / "fixtures" / "registry_positions.py"
            if registry_positions_file.is_file():
                seed_empty_predecessor = _load_seed_empty_predecessor(registry_positions_file)

                precut_root = build_root / "precut-template"
                precut_built = precut_root / "state" / "vibe.sqlite"
                precut_built.parent.mkdir(parents=True, exist_ok=True)
                seed_empty_predecessor(precut_built, test_root=precut_root)
                _finalize_template(precut_built, precut_dest)
                precut_path_str = str(precut_dest)

            storage_db.dispose_cached_sqlite_engines()
            importer.reset_ensured_sqlite_state()

        manifest: dict[str, object] = {
            "schema_version": 1,
            "script_location": script_location,
            "heads": heads,
            "state_template": str(state_dest),
            "schema_template": str(schema_dest),
            "precut_template": precut_path_str,
        }
        manifest_tmp = out_dir / ".manifest.json.tmp"
        manifest_path = out_dir / "manifest.json"
        manifest_tmp.write_text(json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(manifest_tmp, manifest_path)
        return manifest
    finally:
        shutil.rmtree(build_root, ignore_errors=True)


def env_from_manifest(manifest: dict[str, object]) -> dict[str, str]:
    """Build environment variable mapping for child pytest processes."""
    script_location = manifest.get("script_location")
    heads = manifest.get("heads")
    if not isinstance(script_location, str) or not script_location:
        return {}
    if not isinstance(heads, list) or not heads or not all(isinstance(h, str) and h for h in heads):
        return {}
    env: dict[str, str] = {
        SCRIPT_LOCATION_ENV: script_location,
        HEADS_ENV: ",".join(heads),
    }
    for key, env_var in (
        ("state_template", STATE_TEMPLATE_ENV),
        ("schema_template", SCHEMA_TEMPLATE_ENV),
        ("precut_template", PRECUT_TEMPLATE_ENV),
    ):
        value = manifest.get(key)
        if isinstance(value, str) and value and Path(value).is_file():
            env[env_var] = value
    return env


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if len(args) != 1 or not args[0].strip():
        print("Usage: ci_sqlite_templates.py OUT_DIR", file=sys.stderr)
        return 2
    manifest = build_templates(Path(args[0]))
    print(json.dumps(manifest, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
