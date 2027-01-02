"""Second half of a registry snapshot, and the offline, retryable paired swap."""
from __future__ import annotations

from contextlib import closing
import errno
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
import uuid

from storage import backups, session_archive as archive
from storage.registry_binding import IncompatibleDatabaseRevisionError

logger = logging.getLogger(__name__)


def _recover_journal(cold: Path) -> None:
    # Only SQLite may undo a killed writer. No CREATE, no manual journal
    # deletion, and never follow a link in this private family.
    journal = cold.with_name(cold.name + '-journal')
    if not os.path.lexists(journal):
        return
    for path in (cold, journal):
        info = backups._plain_file(path)
        if not info or info.st_nlink != 1 or (path == cold and not info.st_size):
            raise archive.ArchiveUnavailable('Unsafe archive recovery files')
    if any(os.path.lexists(str(cold) + suffix) for suffix in ('-wal', '-shm')):
        raise archive.ArchiveUnavailable('Unexpected archive WAL')
    with closing(sqlite3.connect(cold.as_uri() + '?mode=rw', uri=True, timeout=0)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('SELECT 1 FROM sqlite_schema LIMIT 1').fetchone()
        if os.path.lexists(journal):
            # Before the first spill, the journal header is zero. A read
            # ignores it. Let a DELETE-mode commit retire it without changing
            # the version or any rows. Never make this write on a foreign DB.
            archive.check_schema(db)
            version, = db.execute('PRAGMA user_version').fetchone()
            db.execute('BEGIN IMMEDIATE')
            db.execute(f'PRAGMA user_version = {version}')
            db.commit()


def _unavailable_receipt(hot_copy: Path) -> dict:
    # A first cold creation may have died before publishing anything. Only
    # the frozen registry's pointers can make that file necessary for restore.
    if not archive.live_pointers(hot_copy):
        return {}
    logger.warning('Backing up registry without its required Session archive')
    return {'archive_unavailable': True}


def _try_clone(clone, cold, cold_copy, *, daily):
    try:
        clone(cold, cold_copy)
    except OSError as exc:
        if exc.errno not in {errno.EXDEV, errno.ENOTSUP, errno.ENOSYS, errno.ENOTTY, errno.EINVAL}:
            raise
        # FICLONE can reject just the NOCOW sibling. Reserve only the bytes
        # that still have to be copied, not a second full registry.
        from storage.migration_space import InsufficientMigrationSpaceError, plan_space

        cold_copy.unlink(missing_ok=True)
        plan = plan_space(cold, backups_dir=cold_copy.parent)
        try:
            plan.require(nothing_changed=False)
        except InsufficientMigrationSpaceError as error:
            raise backups.BackupCopySpaceUnavailableError(error.plan) from error
        if daily:
            from storage.daily_backup import MIN_FREE_BYTES
            if any(volume.available_bytes < plan.backup_bytes + MIN_FREE_BYTES for volume in plan.volumes):
                raise OSError(errno.ENOSPC, 'Insufficient space for a daily archive copy')
        return False
    os.chmod(cold_copy, 0o600)
    return True


def capture(source: Path, hot_copy: Path, cold_copy: Path, *, clone=None, daily=False) -> dict:
    """Under the pair lock, *after* the hot snapshot. Never certify a partial pair.

    An unavailable source is different from a failed copy of a healthy one.
    Keep hot upgrades possible in the first case only. In the second, propagate
    the failure rather than publishing a deficient replacement for a good pair.
    """
    cold = archive.archive_path(source)
    try:
        _recover_journal(cold)
    except (OSError, sqlite3.Error):
        return _unavailable_receipt(hot_copy)
    try:
        generations = archive.verify_pair(hot_copy, cold, deep=False)
    except archive.ArchiveUnavailable:
        return _unavailable_receipt(hot_copy)
    if generations is None:
        return {}
    cloned = clone is not None and _try_clone(clone, cold, cold_copy, daily=daily)
    try:
        if not cloned:
            cold_copy.touch(mode=0o600, exist_ok=False)
            with archive.reader(cold) as db, closing(sqlite3.connect(cold_copy)) as destination:
                db.backup(destination)
        backups._fsync_file(cold_copy)
        copied = archive.verify_pair(hot_copy, cold_copy, deep=not cloned)
        if copied != generations:
            raise archive.ArchiveUnavailable('Archive changed during copy')
    except archive.ArchiveUnavailable:
        try:
            archive.verify_pair(hot_copy, cold, deep=True)
        except archive.ArchiveUnavailable:
            cold_copy.unlink(missing_ok=True)
            return _unavailable_receipt(hot_copy)
        raise
    return {'archive_generations': generations}


def stage(source: Path, staged: Path) -> None:
    """Verify the cold companion before the restore receipt or any change to live files."""
    cold = source.with_name('archive.sqlite')
    restored = staged.with_name('archive.sqlite.restoring')
    manifest = backups._read_manifest(source.with_name('manifest.json')) or {}
    restored.unlink(missing_ok=True)
    unavailable = manifest.get('archive_unavailable') is True
    if archive.present(cold):
        if 'archive_generations' not in manifest and not unavailable:
            raise archive.ArchiveUnavailable('Unidentified archive in rollback point')
        restored.touch(mode=0o600, exist_ok=False)
        with archive.reader(cold) as db, closing(sqlite3.connect(restored)) as destination:
            db.backup(destination)
        backups._fsync_file(restored)
    elif unavailable:
        raise archive.ArchiveUnavailable('Rollback point needs its missing session archive')
    generations = archive.verify_pair(staged, restored, deep=True)
    if not unavailable and generations != manifest.get('archive_generations'):
        raise archive.ArchiveUnavailable('Wrong session archive for rollback point')


def _identity(path):
    if not os.path.lexists(path):
        return None
    info = backups._plain_file(path)
    if not info or info.st_dev != path.parent.stat().st_dev:
        raise OSError(f'Unexpected file in archive restore: {path.name}')
    # st_dev is local to a mount, not a persistent volume identifier.
    return [info.st_ino, info.st_size]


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
    if into.stat().st_dev != target.parent.stat().st_dev:
        raise OSError('Paired archive restore requires one filesystem')
    displaced = Path(tempfile.mkdtemp(dir=into, prefix='replaced-pair-'))
    token = uuid.uuid4().hex
    old, new, saved = {}, {}, {}
    for name in ('vibe.sqlite', 'archive.sqlite'):
        for suffix in ('', *backups._SQLITE_SIDECARS):
            path = target.with_name(name + suffix)
            old[path.name] = _identity(path)
            if old[path.name] is not None:
                copy = displaced / path.name
                backups._duplicate_file(path, copy)
                backups._fsync_file(copy)
                saved[path.name] = _identity(copy)
        new[name] = _identity(target.with_name(name + '.restoring'))
    backups._write_backup_metadata(displaced / 'displacement.json', {'token': token, 'saved': saved})
    backups._fsync_directory(into)
    backups._fsync_directory(target.parent)
    backups._write_backup_metadata(_intent(target), {
        'old': old, 'new': new, 'folder': displaced.name, 'token': token,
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
    check(backups._plain_directory(displaced) and displaced.stat().st_dev == target.parent.stat().st_dev)
    receipt = backups._read_manifest(displaced / 'displacement.json', limit=4096)
    check(receipt and record.get('token') and receipt.get('token') == record['token'])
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
        for suffix in ('', *backups._SQLITE_SIDECARS):
            key = name + suffix
            if old[key] is not None:
                check(_identity(displaced / key) == receipt['saved'][key])
            if suffix:
                side = _identity(target.with_name(key))
                # On retry the evidence check can recreate these two files
                # beside the old WAL-mode registry. Only its already saved
                # generation may discard such regular, same-volume sidecars.
                if not (name == 'vibe.sqlite' and current == old[name] and current and suffix in ('-wal', '-shm')):
                    check(side in (None, old[key]))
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
