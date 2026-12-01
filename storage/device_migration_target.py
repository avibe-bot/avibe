"""Select a migration target from the registry being opened, never from a UI flag."""
from __future__ import annotations

from functools import lru_cache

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
def _descendants(script, cut):
    return frozenset(item.revision for item in script.walk_revisions(base=cut.revision))


def live_guard(url):
    """OFF has no issuer; the release switch alone never grants admission."""
    from core import device_channel_release

    if not device_channel_release.SHIPS_V1:
        return None
    from vibe.device_cutover_handoff import alembic_guard

    return alembic_guard(url)


def target(script, requested, registry_path, *, db=None, epoch=None, tables=(), stamps=()):
    """Caller owns the SQLite snapshot (None only for a fresh registry)."""
    cut = device_boundary(script)
    if cut is None:
        return requested
    descendants = _descendants(script, cut)
    from storage.device_cutover import MAIN_TABLES, PHASE_KEY, PREFIX, open_paired_source

    after = epoch is not None and epoch >= 4
    sealed_names = {PREFIX + name for name in MAIN_TABLES}
    receipt = (db is not None and 'state_meta' in tables and db.execute(
        'SELECT 1 FROM state_meta WHERE key=?', (PHASE_KEY,),
    ).fetchone() is not None)
    # A config can supply a historical/test graph. Only the SQLite file
    # actually being admitted can borrow the service's handoff.
    from storage.db import sqlite_url

    guard = live_guard(sqlite_url(registry_path))
    requested_revs = {item.revision for item in script.get_revisions(requested)}
    if after:
        if epoch != 4 or not receipt or not sealed_names.issubset(tables) or set(MAIN_TABLES).intersection(tables):
            raise CompatibilityEpochError('Device cut epoch, receipt and sealed schema disagree')
        if not requested_revs.issubset(descendants):
            raise CompatibilityEpochError('Device storage cannot be downgraded or restamped')
        from storage.device_cutover import _phase
        from storage.device_cutover_admission import CutoverNotReady

        try:
            if guard is not None and stamps == {cut.revision} and _phase(db)['phase'] in ('main', 'sealed'):
                # Importer/engine opens inside the guard's preparation see B, not a future B+.
                return cut.revision
            open_paired_source(db)
        except (CutoverNotReady, OSError, ValueError) as error:
            raise CompatibilityEpochError('Device storage requires a verified pair or fresh recovery admission') from error
        return requested
    if receipt or sealed_names.intersection(tables) or descendants.intersection(stamps):
        raise CompatibilityEpochError('Pre-cut registry contains device cut evidence')
    if descendants.intersection(requested_revs):
        return cut.revision if guard is not None else cut.down_revision
    return requested
