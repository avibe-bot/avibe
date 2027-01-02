"""Contract tests for Alembic ScriptDirectory and compatibility-epoch caching.

Protects three invariants:
1. Full ``run_migrations()`` does not reload the migration graph or re-AST-parse
   modern revision files on every ``on_version_apply`` step.
2. Adding, deleting, editing in place, or atomically replacing a revision file
   immediately invalidates both ``_script_directory()`` and
   ``declared_compatibility_epoch()`` (including strict error propagation).
3. Custom ``version_locations`` configs never collide with the installed graph
   cache.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util import pyfiles

from storage import migrations
from storage.device_migration_target import device_boundary
from storage.compatibility import BRIDGE_REVISION, CompatibilityEpochError

pytestmark = pytest.mark.no_sqlite_template


def _write_revision(
    versions_dir: Path,
    *,
    filename: str,
    revision: str,
    down_revision: str | None,
    epoch: int | None = None,
    extra_source: str = "",
) -> Path:
    lines = [
        f"revision = {revision!r}",
        f"down_revision = {down_revision!r}",
        "branch_labels = None",
        "depends_on = None",
        "MIGRATION_COMPATIBILITY = 'breaking'",
    ]
    if epoch is not None:
        lines.append(f"COMPATIBILITY_EPOCH = {epoch}")
    if extra_source:
        lines.append(extra_source)
    lines.extend([
        "def upgrade():",
        "    pass",
        "def downgrade():",
        "    pass",
        "",
    ])
    path = versions_dir / filename
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _make_minimal_graph(root: Path) -> tuple[Path, Path]:
    alembic_root = root / "alembic"
    versions_dir = alembic_root / "versions"
    versions_dir.mkdir(parents=True)
    _write_revision(
        versions_dir,
        filename=f"{BRIDGE_REVISION}_bridge.py",
        revision=BRIDGE_REVISION,
        down_revision=None,
        epoch=1,
    )
    return alembic_root, versions_dir


def test_run_migrations_does_not_reload_graph_or_reparse_epochs_per_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Upgrading from empty DB to head avoids per-step ScriptDirectory/AST work."""
    migrations._installed_script_directory.cache_clear()
    migrations._cached_file_migration_epoch.cache_clear()

    from_config_calls = 0
    original_from_config = ScriptDirectory.from_config.__func__

    @classmethod
    def counted_from_config(cls, config):
        nonlocal from_config_calls
        from_config_calls += 1
        return original_from_config(cls, config)

    load_calls = 0
    original_load = pyfiles.load_python_file

    def counted_load(dir_, filename):
        nonlocal load_calls
        load_calls += 1
        return original_load(dir_, filename)

    epoch_parse_calls = 0
    original_epoch_parse = migrations.declared_migration_epoch

    def counted_epoch_parse(source: str, *, strict: bool = False):
        nonlocal epoch_parse_calls
        epoch_parse_calls += 1
        return original_epoch_parse(source, strict=strict)

    monkeypatch.setattr(ScriptDirectory, "from_config", counted_from_config)
    monkeypatch.setattr(pyfiles, "load_python_file", counted_load)
    monkeypatch.setattr(migrations, "declared_migration_epoch", counted_epoch_parse)

    # First migration warms the process caches.
    db1 = tmp_path / "first.sqlite"
    migrations.run_migrations(db1)

    installed = migrations._script_directory(migrations.alembic_config(db1))
    total_revisions = sum(1 for _ in installed.walk_revisions())
    modern_revisions = sum(1 for _ in installed.walk_revisions(base=BRIDGE_REVISION))
    assert modern_revisions >= 10

    # Fresh installation commits the parent, cuts over, then reaches head in a
    # single upgrade if it lies beyond the cut, regardless of later step count.
    cut = device_boundary(installed)
    assert cut is not None
    upgrade_frames = len({cut.down_revision, cut.revision, installed.get_current_head()})
    # One cold installed-directory lookup plus at most one load per command.upgrade.
    assert from_config_calls <= 1 + upgrade_frames
    assert load_calls <= (from_config_calls * total_revisions) + 4
    assert epoch_parse_calls <= modern_revisions

    # Second migration on a fresh DB must hit the warm caches for both
    # ScriptDirectory (in preflight + env.py) and declared_migration_epoch.
    from_config_calls = 0
    load_calls = 0
    epoch_parse_calls = 0

    db2 = tmp_path / "second.sqlite"
    migrations.run_migrations(db2)

    assert from_config_calls <= upgrade_frames
    assert load_calls <= (from_config_calls * total_revisions) + 4
    assert epoch_parse_calls == 0


def test_script_directory_cache_invalidates_on_add_delete_inplace_edit_and_replace(
    tmp_path: Path,
) -> None:
    """Every filesystem mutation in versions/ must immediately invalidate the cache."""
    alembic_root, versions_dir = _make_minimal_graph(tmp_path)
    cfg = Config()
    migrations.set_literal_main_option(cfg, "script_location", str(alembic_root))

    # Initial load.
    s1 = migrations._script_directory(cfg)
    assert s1.get_heads() == [BRIDGE_REVISION]
    assert migrations._script_directory(cfg) is s1

    # 1. Adding a new revision invalidates immediately.
    rev2_path = _write_revision(
        versions_dir,
        filename="20261109_0077_second.py",
        revision="20261109_0077",
        down_revision=BRIDGE_REVISION,
        epoch=2,
    )
    s2 = migrations._script_directory(cfg)
    assert s2 is not s1
    assert s2.get_heads() == ["20261109_0077"]

    # 2. In-place edit changing size invalidates immediately.
    rev2_path.write_text(
        rev2_path.read_text(encoding="utf-8") + "# extra comment changing file size\n",
        encoding="utf-8",
    )
    s3 = migrations._script_directory(cfg)
    assert s3 is not s2

    # 3. Same-size in-place edit with bumped mtime_ns invalidates immediately
    # (guards against directory-mtime-only caching).
    orig_text = rev2_path.read_text(encoding="utf-8")
    same_size_text = orig_text.replace("20261109_0077", "20261109_0078")
    assert len(same_size_text.encode("utf-8")) == len(orig_text.encode("utf-8"))
    st_before = rev2_path.stat()
    rev2_path.write_text(same_size_text, encoding="utf-8")
    os.utime(rev2_path, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 1_000_000_000))
    s4 = migrations._script_directory(cfg)
    assert s4 is not s3
    assert s4.get_heads() == ["20261109_0078"]

    # 4. Same-size in-place overwrite with preserved/backdated mtime_ns
    # (as with shutil.copy2) still invalidates via st_ctime_ns.
    shutil.rmtree(versions_dir / "__pycache__", ignore_errors=True)
    st_s4 = rev2_path.stat()
    preserved_mtime_text = same_size_text.replace("20261109_0078", "20261109_0080")
    assert len(preserved_mtime_text.encode("utf-8")) == len(same_size_text.encode("utf-8"))
    rev2_path.write_text(preserved_mtime_text, encoding="utf-8")
    os.utime(rev2_path, ns=(st_s4.st_atime_ns, st_s4.st_mtime_ns))
    if rev2_path.stat().st_ctime_ns != st_s4.st_ctime_ns:
        s4b = migrations._script_directory(cfg)
        assert s4b is not s4
        assert s4b.get_heads() == ["20261109_0080"]
        s4 = s4b
        same_size_text = preserved_mtime_text
        st_s4 = rev2_path.stat()

    # 5. Atomic replacement with preserved mtime_ns and identical size (new inode)
    # invalidates immediately. Clear __pycache__ because Python's .pyc header
    # only checks (int(mtime), size) and would otherwise serve stale bytecode.
    shutil.rmtree(versions_dir / "__pycache__", ignore_errors=True)
    replaced_text = same_size_text.replace(s4.get_heads()[0], "20261109_0079")
    assert len(replaced_text.encode("utf-8")) == len(same_size_text.encode("utf-8"))
    staged = tmp_path / "staged_rev.py"
    staged.write_text(replaced_text, encoding="utf-8")
    os.utime(staged, ns=(st_s4.st_atime_ns, st_s4.st_mtime_ns))
    os.replace(staged, rev2_path)
    s5 = migrations._script_directory(cfg)
    assert s5 is not s4
    assert s5.get_heads() == ["20261109_0079"]

    # 6. Deleting a revision file invalidates immediately.
    rev2_path.unlink()
    s6 = migrations._script_directory(cfg)
    assert s6 is not s5
    assert s6.get_heads() == [BRIDGE_REVISION]


def test_declared_compatibility_epoch_cache_invalidates_and_preserves_errors(
    tmp_path: Path,
) -> None:
    """In-place epoch edits invalidate immediately; invalid declarations still raise."""
    alembic_root, versions_dir = _make_minimal_graph(tmp_path)
    rev2_path = _write_revision(
        versions_dir,
        filename="20261109_0077_epoch.py",
        revision="20261109_0077",
        down_revision=BRIDGE_REVISION,
        epoch=2,
    )
    cfg = Config()
    migrations.set_literal_main_option(cfg, "script_location", str(alembic_root))
    script = migrations._script_directory(cfg)

    assert migrations.declared_compatibility_epoch(script, {"20261109_0077"}) == 2

    # Same-size in-place edit with bumped mtime_ns must not return stale epoch.
    st_before = rev2_path.stat()
    updated = rev2_path.read_text(encoding="utf-8").replace("COMPATIBILITY_EPOCH = 2", "COMPATIBILITY_EPOCH = 3")
    rev2_path.write_text(updated, encoding="utf-8")
    os.utime(rev2_path, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 1_000_000_000))
    assert migrations.declared_compatibility_epoch(script, {"20261109_0077"}) == 3

    # Same-size in-place edit with preserved mtime_ns still invalidates via st_ctime_ns.
    st_ctime_before = rev2_path.stat()
    preserved = updated.replace("COMPATIBILITY_EPOCH = 3", "COMPATIBILITY_EPOCH = 5")
    rev2_path.write_text(preserved, encoding="utf-8")
    os.utime(rev2_path, ns=(st_ctime_before.st_atime_ns, st_ctime_before.st_mtime_ns))
    if rev2_path.stat().st_ctime_ns != st_ctime_before.st_ctime_ns:
        assert migrations.declared_compatibility_epoch(script, {"20261109_0077"}) == 5
        updated = preserved

    # Atomic replace with preserved mtime and identical size (new inode).
    st_after = rev2_path.stat()
    replaced = updated.replace(
        "COMPATIBILITY_EPOCH = 5" if "COMPATIBILITY_EPOCH = 5" in updated else "COMPATIBILITY_EPOCH = 3",
        "COMPATIBILITY_EPOCH = 4",
    )
    staged = tmp_path / "staged_epoch.py"
    staged.write_text(replaced, encoding="utf-8")
    os.utime(staged, ns=(st_after.st_atime_ns, st_after.st_mtime_ns))
    os.replace(staged, rev2_path)
    assert migrations.declared_compatibility_epoch(script, {"20261109_0077"}) == 4

    # Malformed literal must still raise CompatibilityEpochError (never cached).
    malformed = replaced.replace("COMPATIBILITY_EPOCH = 4", "COMPATIBILITY_EPOCH = 'bad'")
    rev2_path.write_text(malformed, encoding="utf-8")
    os.utime(rev2_path, ns=(st_after.st_atime_ns, st_after.st_mtime_ns + 2_000_000_000))
    with pytest.raises(CompatibilityEpochError, match="20261109_0077"):
        migrations.declared_compatibility_epoch(script, {"20261109_0077"})

    # SyntaxError must also raise CompatibilityEpochError.
    rev2_path.write_text("COMPATIBILITY_EPOCH = (\n", encoding="utf-8")
    os.utime(rev2_path, ns=(st_after.st_atime_ns, st_after.st_mtime_ns + 3_000_000_000))
    with pytest.raises(CompatibilityEpochError, match="20261109_0077"):
        migrations.declared_compatibility_epoch(script, {"20261109_0077"})


def test_installed_head_proof_rejects_ambiguous_history(tmp_path: Path) -> None:
    from storage.installed_head import installed_head, versions_fingerprint

    versions = tmp_path / 'versions'
    shutil.copytree(migrations.alembic_dir() / 'versions', versions)

    def prove():
        return installed_head(versions, versions_fingerprint(versions))

    head = ScriptDirectory.from_config(migrations.alembic_config()).get_current_head()
    assert prove() == head, (
        "storage/installed_head.py pins the historical migration prefix through 20261221_0136 "
        "with _PREFIX_DIGEST and AST-verifies linear successors. Restore any edited historical "
        "file (do not just refresh the digest); check that each new revision and down_revision "
        "is a string literal and down_revision points to the previous single head, not a branch or merge."
    )
    extra = versions / '20990101_9999_example.py'
    successor = (f'revision = "20990101_9999"\ndown_revision = "{head}"\n'
                 'branch_labels = None\ndepends_on = None\n')
    extra.write_text(successor)
    assert prove() == '20990101_9999'
    for invalid in (
        successor.replace(repr(None), 'get_labels()'),
        successor.replace(f'"{head}"', 'None'),
        successor.replace(f'"{head}"', '"20261221_0136"'),
        successor + 'def upgrade():\n    import COMPATIBILITY_EPOCH.child\n',
        successor + 'revision = "something_else"\n',
        successor + 'COMPATIBILITY_EPOCH = 5\n',
        successor + 'globals().update(revision="other")\n',
    ):
        extra.write_text(invalid)
        assert prove() is None
    for encoded in (successor.encode('utf-8-sig'), b'# coding: latin-1\n# \xff\n' + successor.encode()):
        extra.write_bytes(encoded)
        assert prove() is None
    extra.unlink()
    assert prove() == head
    historical = next(versions.glob('20261201_0107_*.py'))
    original = historical.read_bytes()
    historical.write_bytes(original + b'\n')
    assert prove() is None
    historical.write_bytes(original)
    assert prove() == head
    historical.unlink()
    assert prove() is None


def test_custom_version_locations_never_collides_with_installed_cache(tmp_path: Path) -> None:
    """Custom version_locations bypasses the installed cache even with the same script_location."""
    installed_cfg = migrations.alembic_config(tmp_path / "installed.sqlite")
    installed_script = migrations._script_directory(installed_cfg)
    installed_head = installed_script.get_current_head()
    assert installed_head is not None and installed_head != migrations.INITIAL_REVISION

    # Build a trimmed historical versions directory up to BRIDGE_REVISION so
    # env.py's validate_epoch_schema also runs under custom version_locations.
    historical_versions = tmp_path / "historical versions"
    historical_versions.mkdir()
    for rev in installed_script.iterate_revisions(BRIDGE_REVISION, "base"):
        shutil.copy2(rev.path, historical_versions / Path(rev.path).name)

    custom_db = tmp_path / "historical.sqlite"
    custom_cfg = Config()
    migrations.set_literal_main_option(custom_cfg, "script_location", str(migrations.alembic_dir()))
    migrations.set_literal_main_option(custom_cfg, "path_separator", "os")
    migrations.set_literal_main_option(custom_cfg, "version_locations", str(historical_versions))
    migrations.set_literal_main_option(custom_cfg, "sqlalchemy.url", f"sqlite:///{custom_db}")

    custom_script = migrations._script_directory(custom_cfg)
    assert custom_script is not installed_script
    assert custom_script.get_heads() == [BRIDGE_REVISION]

    # Installed cache must remain untouched and return the full installed graph.
    assert migrations._script_directory(installed_cfg) is installed_script
    assert migrations._script_directory(installed_cfg).get_current_head() == installed_head

    # Running command.upgrade with custom version_locations must upgrade only to the
    # historical bridge head (without requiring today's later columns) and must not
    # collide with the installed graph cache.
    command.upgrade(custom_cfg, "head")
    with closing(sqlite3.connect(custom_db)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (BRIDGE_REVISION,)
        ]
        assert conn.execute(
            "SELECT value_json FROM state_meta WHERE key = 'compatibility_epoch'"
        ).fetchone() == ("1",)
