"""Select a migration target from the registry being opened, never from a UI flag."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from storage.compatibility import CompatibilityEpochError

@lru_cache(maxsize=4)
def device_boundary(script):
    """Locate the migration by its stable role; Alembic owns the revision and parent IDs."""
    cuts = [rev for rev in script.walk_revisions() if getattr(rev.module, 'DEVICE_STORAGE_CUT', False) is True]
    if not cuts:
        return None  # Historical graphs do not contain this boundary.
    if len(cuts) != 1 or not isinstance(cuts[0].down_revision, str):
        raise CompatibilityEpochError('Device storage requires exactly one cut with a single parent')
    return cuts[0]


@lru_cache(maxsize=4)
def cut_epoch(cut) -> int:
    """Use the boundary's literal source declaration, not a mutable module attribute."""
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
    """OFF has no issuer; the release switch alone never grants admission."""
    from core import device_channel_release

    if not device_channel_release.SHIPS_V1:
        return None
    from vibe.device_cutover_handoff import alembic_guard

    return alembic_guard(url)


def check_connection_cut(db, path) -> bool:
    """Recheck the device boundary on this physical handle, not the factory's inode memo.

    The caller owns the transaction. This is not migration or capacity admission:
    inspect only the revision, cut metadata and the relevant schema names.
    """
    from storage.compatibility import read_compatibility_epoch
    from storage.device_cutover import MAIN_TABLES, PREFIX
    from storage.migrations import IncompatibleDatabaseRevisionError, _script_directory, alembic_config

    if not db.in_transaction:
        raise RuntimeError('Registry admission requires a physical SQLite transaction')
    graph = _script_directory(alembic_config(path))
    cut = device_boundary(graph)
    if cut is None:
        return False
    names = ('alembic_version', 'state_meta', *MAIN_TABLES, *(PREFIX + t for t in MAIN_TABLES))
    params = ','.join('?' for _ in names)
    tables = {row[0] for row in db.execute(f'SELECT name FROM sqlite_schema WHERE name IN ({params})', names)}
    stamps = ({row[0] for row in db.execute('SELECT version_num FROM alembic_version LIMIT 2')}
              if 'alembic_version' in tables else set())
    try:
        epoch = read_compatibility_epoch(db) if 'state_meta' in tables else None
        sealed = epoch is not None and epoch >= cut_epoch(cut)
        requested = 'head'
        if sealed:
            # A new connection asks to use its stored revision, not to advance
            # to an installed successor (which would require private evidence).
            if len(stamps) != 1:
                raise CompatibilityEpochError('Unverified sealed registry revision')
            if stamps.issubset(_descendants(graph, cut)):
                requested = next(iter(stamps))
        target(graph, requested, path, db=db, epoch=epoch, tables=tables, stamps=stamps)
        return sealed
    except CompatibilityEpochError as exc:
        raise IncompatibleDatabaseRevisionError(str(exc)) from exc


def target(script, requested, registry_path, *, db=None, epoch=None, tables=(), stamps=(), moving=False):
    """Caller owns the SQLite snapshot (None only for a fresh registry)."""
    cut = device_boundary(script)
    if cut is None:
        return requested
    descendants = _descendants(script, cut)
    from storage.device_cutover import MAIN_TABLES, PHASE_KEY, PREFIX, open_paired_source, require_completed_main

    after = epoch is not None and epoch >= cut_epoch(cut)
    sealed_names = {PREFIX + name for name in MAIN_TABLES}
    receipt = (db is not None and 'state_meta' in tables and db.execute(
        'SELECT 1 FROM state_meta WHERE key=?', (PHASE_KEY,),
    ).fetchone() is not None)
    # A config can supply a historical/test graph. Only the SQLite file
    # actually being admitted can borrow the service's handoff.
    from storage.db import sqlite_url

    requested_revs = {item.revision for item in script.get_revisions(requested)}
    if after:
        from storage.compatibility import require_supported_compatibility_epoch

        require_supported_compatibility_epoch(epoch)
        if not receipt or not sealed_names.issubset(tables) or set(MAIN_TABLES).intersection(tables):
            raise CompatibilityEpochError('Device cut epoch, receipt and sealed schema disagree')
        if not requested_revs.issubset(descendants):
            raise CompatibilityEpochError('Device storage cannot be downgraded or restamped')
        from storage.device_cutover import _phase
        from storage.device_cutover_admission import CutoverNotReady

        try:
            if stamps == {cut.revision} and _phase(db)['phase'] in ('main', 'sealed'):
                # Only unfinished work can borrow the live issuer. A completed
                # main must stand on its own, including on a request thread
                # that inherited a now-unusable handoff context.
                if live_guard(sqlite_url(registry_path)) is not None:
                    return cut.revision
            require_completed_main(db, path=registry_path)
            if not stamps.issubset(descendants):
                # Completed-main proof admitted a single unknown compatible stamp. Never
                # resolve that stamp with Alembic, open private data or advance it here.
                if requested != 'head':
                    raise CompatibilityEpochError('Device storage cannot be downgraded or restamped')
                return requested
            if stamps != requested_revs:
                # A successor can need both stores. Main-only admission permits
                # opening this revision, never advancing it on a lost store.
                try:
                    open_paired_source(db)
                except CutoverNotReady:
                    if requested != 'head' or len(stamps) != 1:
                        raise
                    return next(iter(stamps))
        except (CutoverNotReady, OSError, ValueError) as error:
            raise CompatibilityEpochError('Device storage requires a verified completed main or fresh recovery admission') from error
        return requested
    if receipt or sealed_names.intersection(tables) or descendants.intersection(stamps):
        raise CompatibilityEpochError('Pre-cut registry contains device cut evidence')
    if descendants.intersection(requested_revs):
        from core import device_channel_release
        allowed = live_guard(sqlite_url(registry_path)) is not None
        if not allowed and moving and device_channel_release.SHIPS_V1:
            from storage.device_empty_move import candidate
            installed = {r.revision for r in script.walk_revisions()}
            allowed = set(stamps) <= installed and candidate(db, registry_path)
        return cut.revision if allowed else cut.down_revision
    return requested
