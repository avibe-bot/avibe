"""Main-database migration selection. Device-only proofs belong to device openers."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from storage.compatibility import CompatibilityEpochError


@lru_cache(maxsize=4)
def device_boundary(script):
    """Locate the migration by its stable role; Alembic owns the revision and parent IDs."""
    cuts = [rev for rev in script.walk_revisions() if getattr(rev.module, 'DEVICE_STORAGE_CUT', False) is True]
    if not cuts:
        return None
    if len(cuts) != 1 or not isinstance(cuts[0].down_revision, str):
        raise CompatibilityEpochError('Device storage requires exactly one cut with a single parent')
    return cuts[0]


@lru_cache(maxsize=4)
def cut_epoch(cut) -> int:
    from storage.migration_policy import declared_migration_epoch

    try:
        epoch = declared_migration_epoch(Path(cut.path).read_text(encoding='utf-8'), strict=True)
    except (OSError, SyntaxError, ValueError) as exc:
        raise CompatibilityEpochError('Cannot verify the device cut epoch') from exc
    if epoch is None:
        raise CompatibilityEpochError('Device cut has no declared compatibility epoch')
    return epoch


@lru_cache(maxsize=4)
def _descendants(script, cut):
    return frozenset(item.revision for item in script.walk_revisions(base=cut.revision))


def live_guard(url):
    from core import device_channel_release

    if not device_channel_release.SHIPS_V1:
        return None
    from vibe.device_cutover_handoff import alembic_guard

    return alembic_guard(url)


def check_connection_cut(db, path) -> bool:
    """Check the reader epoch on the physical handle, not Health or its cut receipt.

    A partial namespace must also keep legacy create_all callers from recreating
    released table names. Finding a sealed name is not a grant to a device reader.
    """
    from storage.compatibility import read_compatibility_epoch, require_supported_compatibility_epoch
    from storage.device_cutover import MAIN_TABLES, PREFIX
    from storage.migrations import HEAD_EPOCH, IncompatibleDatabaseRevisionError, _matches_startup_head, _script_directory, alembic_config

    if not db.in_transaction:
        raise RuntimeError('Registry admission requires a physical SQLite transaction')
    try:
        if _matches_startup_head(db, path):
            require_supported_compatibility_epoch(HEAD_EPOCH)
            return True
    except CompatibilityEpochError as exc:
        raise IncompatibleDatabaseRevisionError(str(exc)) from exc
    graph = _script_directory(alembic_config(path))
    cut = device_boundary(graph)
    if cut is None:
        return False
    try:
        epoch = read_compatibility_epoch(db)
        if epoch is not None:
            require_supported_compatibility_epoch(epoch)
            if epoch >= cut_epoch(cut):
                return True
        return any(db.execute('SELECT 1 FROM sqlite_schema WHERE name=?', (PREFIX + t,)).fetchone() for t in MAIN_TABLES)
    except CompatibilityEpochError as exc:
        raise IncompatibleDatabaseRevisionError(str(exc)) from exc


def target(script, requested, registry_path, *, db=None, epoch=None, tables=(), stamps=(), moving=False):
    """Select only the one-way edge; ordinary compatibility and successor rules stay in preflight."""
    from core import device_channel_release
    from vibe.runtime import service_preparation_owns

    cut = device_boundary(script)
    if cut is None:
        return requested
    descendants = _descendants(script, cut)
    requested_revs = {item.revision for item in script.get_revisions(requested)}
    if epoch is not None and epoch >= cut_epoch(cut):
        if not device_channel_release.SHIPS_V1 or not requested_revs.issubset(descendants):
            raise CompatibilityEpochError('Device storage cannot be downgraded or restamped')
        return requested
    if device_channel_release.SHIPS_V1 and service_preparation_owns(registry_path):
        # A symbolic head can include the one-way edge and later revisions.
        # Name the edge so the backup planner splits the ordinary parent upgrade
        # from the no-copy cut. The service still continues to the requested head.
        return cut.revision if descendants.intersection(requested_revs) else requested
    # Preserve the ordinary old service when a newer CLI/page opens its home.
    return cut.down_revision if descendants.intersection(requested_revs) else requested
