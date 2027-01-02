"""Second half of a registry snapshot, and the offline, retryable paired swap."""
from __future__ import annotations

from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile

from storage import backups, session_archive as archive
from storage.registry_binding import IncompatibleDatabaseRevisionError


def capture(source: Path, hot_copy: Path, cold_copy: Path, *, clone=None) -> str | None:
    """Under the pair lock, *after* the hot snapshot. Return the set-of-generations receipt."""
    cold = archive.archive_path(source)
    if archive.present(cold):
        if clone is not None:
            clone(cold, cold_copy)
            os.chmod(cold_copy, 0o600)
        else:
            cold_copy.touch(mode=0o600, exist_ok=False)
            with archive.reader(cold) as db, closing(sqlite3.connect(cold_copy)) as destination:
                db.backup(destination)
        backups._fsync_file(cold_copy)
    return archive.verify_pair(hot_copy, cold_copy, deep=clone is None)


def stage(source: Path, staged: Path) -> None:
    """Verify the cold companion before the restore receipt or any change to live files."""
    cold = source.with_name('archive.sqlite')
    restored = staged.with_name('archive.sqlite.restoring')
    manifest = backups._read_manifest(source.with_name('manifest.json')) or {}
    restored.unlink(missing_ok=True)
    if archive.present(cold):
        if 'archive_generations' not in manifest:
            raise archive.ArchiveUnavailable('Unidentified archive in rollback point')
        restored.touch(mode=0o600, exist_ok=False)
        with archive.reader(cold) as db, closing(sqlite3.connect(restored)) as destination:
            db.backup(destination)
        backups._fsync_file(restored)
    if archive.verify_pair(staged, restored, deep=True) != manifest.get('archive_generations'):
        raise archive.ArchiveUnavailable('Wrong session archive for rollback point')


def _identity(path):
    if not os.path.lexists(path):
        return None
    if not backups._plain_file(path):
        raise OSError(f'Unexpected file in archive restore: {path.name}')
    return backups._database_identity(path)


def _intent(target):
    return target.with_name('.archive-restore.json')


def pending(target: Path) -> bool:
    return os.path.lexists(_intent(target))


def swap(target: Path, into: Path) -> Path | None:
    """Preserve an entire generation, including the WAL, before publishing intent.

    Do not reuse the single-file swap twice. A second swap could overwrite half
    of a previous displaced pair before its other half was safe. The displaced
    pair is kept as a directory, outside automatic backup retention.
    """
    displaced = Path(tempfile.mkdtemp(dir=into, prefix='replaced-pair-'))
    old, new = {}, {}
    for name in ('vibe.sqlite', 'archive.sqlite'):
        for suffix in ('', *backups._SQLITE_SIDECARS):
            path = target.with_name(name + suffix)
            old[path.name] = _identity(path)
            if old[path.name] is not None:
                copy = displaced / path.name
                backups._duplicate_file(path, copy)
                backups._fsync_file(copy)
        new[name] = _identity(target.with_name(name + '.restoring'))
    backups._fsync_directory(displaced)
    backups._fsync_directory(into)
    backups._fsync_directory(target.parent)
    backups._write_backup_metadata(_intent(target), {
        'old': old, 'new': new, 'folder': displaced.name, 'identity': list(backups._directory_identity(displaced)),
    })
    return finish(target, into, retry=False)


def finish(target: Path, into: Path, *, retry: bool = True) -> Path | None:
    """Retry only the same offline restore. No pathname in the receipt authorizes mutation."""
    def check(ok):
        if not ok:
            raise IncompatibleDatabaseRevisionError('Interrupted archive restore: retry with the same rollback point')

    marker = _intent(target)
    record = backups._read_manifest(marker, limit=4096)
    check(record and isinstance(record.get('folder'), str))
    folder = record['folder']
    check(folder.startswith('replaced-pair-') and Path(folder).name == folder)
    displaced = into / folder
    identity = backups._directory_identity(displaced)
    check(identity and list(identity) == record.get('identity'))
    old, new = record['old'], record['new']
    check(new['vibe.sqlite'] is not None)
    images = {}
    for name in ('vibe.sqlite', 'archive.sqlite'):
        live = target.with_name(name)
        staged = target.with_name(name + '.restoring')
        current = _identity(live)
        check(current in (old[name], new[name]))
        images[name] = live if current == new[name] else staged
        check(_identity(images[name]) == new[name])
        for suffix in backups._SQLITE_SIDECARS:
            key = name + suffix
            check(_identity(target.with_name(key)) in (None, old[key]))
    if retry:
        # A receipt is not admission. Recheck the cut veto for the image and
        # the home, including a device store that appeared during downtime.
        staged = images['vibe.sqlite']
        backups._check_restore_boundaries(staged if staged != target else into / target.name, target)
        archive.verify_pair(staged, images['archive.sqlite'], deep=True)
        if staged == target:
            # Hot was published last. Its name is durable only after sync;
            # never remove new sidecars as part of retrying cleanup.
            check(images['archive.sqlite'] == target.with_name('archive.sqlite'))
            backups._fsync_directory(target.parent)
            marker.unlink()
            backups._fsync_directory(target.parent)
            return displaced / target.name if old[target.name] is not None else None
    # No ordinary opener may use this directory between intent and final sync.
    # Install the hot file last; its old sidecars are already in the displaced pair.
    for name in ('archive.sqlite', 'vibe.sqlite'):
        live = target.with_name(name)
        for suffix in backups._SQLITE_SIDECARS:
            target.with_name(name + suffix).unlink(missing_ok=True)
        backups._fsync_directory(target.parent)
        if new[name] is None:
            live.unlink(missing_ok=True)
        elif images[name] != live:
            os.replace(images[name], live)
        backups._fsync_directory(target.parent)
    marker.unlink()
    backups._fsync_directory(target.parent)
    return displaced / target.name if old[target.name] is not None else None
