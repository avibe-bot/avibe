from __future__ import annotations

import errno
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:
    from storage.db import RegistryBinding

from storage import session_archive
from storage import gentle_unlink
from storage.lock import MigrationFileLock, MigrationLockTimeout, migration_lock_path_for


logger = logging.getLogger(__name__)

#: Retention counts rollback POSITIONS, not copies. A position keeps the first
#: and the last copy taken there, so the ceiling is twice these numbers and is
#: only reached by repeated attempts at one upgrade. See `prune_state_backups`.
JSON_STATE_BACKUP_RETENTION = 3
SQLITE_BACKUP_RETENTION = 2
BACKUP_MANIFEST_VERSION = 1
SQLITE_BACKUP_MAX_AGE = timedelta(hours=72)
_SQLITE_PRUNE_BATCH = 16
_SQLITE_MANIFEST_LIMIT = 64 * 1024
_PRUNING_MANIFEST = "manifest.json.pruning"
_PRUNING_SUFFIX = ".pruning"
_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")
_COLD_FILES = tuple('archive.sqlite' + suffix for suffix in (*_SQLITE_SIDECARS, ''))
_COPY_FILES = tuple(
    name + suffix for name in ("vibe.sqlite.tmp", "vibe.sqlite") for suffix in (*_SQLITE_SIDECARS, "")
) + (
    ".vibe.sqlite.tmp.partial-wal",
    ".vibe.sqlite.tmp.partial-shm",
    ".vibe.sqlite.tmp.partial",
)

#: The database taken out of service by a restore. Automatic backup cleanup
#: never removes it or its staging files, even when evicting the rollback point.
REPLACED_DATABASE_NAME = "vibe.sqlite.replaced"

_JSON_BACKUP_RE = re.compile(
    r"^sqlite-state-migration-(?P<timestamp>\d{8}T\d{6}Z)(?:-(?P<suffix>\d+))?$"
)
_SQLITE_BACKUP_RE = re.compile(
    r"^avibe-sqlite-migration-(?P<timestamp>\d{8}T\d{6}Z)(?:-(?P<suffix>\d+))?$"
)
_LEGACY_SQLITE_REPAIR_RE = re.compile(
    r"^vibe-pre-(?:live-)?\d{4}(?:-release-head)?-repair-"
    r"(?P<timestamp>\d{8}T\d{6}Z)\.sqlite$"
)

# A platform or filesystem declining to sync a directory is an answer, not a
# fault. Anything else -- ENOSPC, EIO -- means the data may not be on the disk,
# so it must reach the caller instead of being logged and forgotten.
_UNSUPPORTED_SYNC_ERRNOS = frozenset(
    getattr(errno, name)
    for name in ("EACCES", "EPERM", "EINVAL", "EISDIR", "ENOSYS", "ENOTSUP", "EOPNOTSUPP")
    if hasattr(errno, name)
)


@dataclass(frozen=True)
class _BackupCandidate:
    root: Path
    kind: str
    timestamp: datetime
    suffix: int
    #: The revisions the copied database was stamped with, or None when the
    #: backup does not record them. Two copies taken at the same revisions were
    #: taken to roll back to the same place in the schema history.
    position: tuple[str, ...] | None = None
    #: Where this backup falls among the managed backups written into its
    #: window, counted by the code that wrote it, or None for one written before
    #: the field existed. This is what the wall clock cannot say: a clock that
    #: steps backward between two attempts dates the second backup before the
    #: first, and every rule that reads write order out of timestamps then reads
    #: it backwards.
    sequence: int | None = None
    directory_identity: tuple[int, int] | None = None
    archive_unavailable: bool = False
    archive_paired: bool = False

    @property
    def position_key(self) -> tuple[str, str]:
        """Which rollback position this copy belongs to.

        A copy that does not record its revisions is its own position rather
        than a member of a shared unknown one. Grouping unknowns together would
        let one of them stand in for another, and nothing here knows they are
        interchangeable; keeping them separate reproduces exactly the
        newest-N-copies behavior those backups have always had.
        """

        if self.position is None:
            return ("copy", self.root.name)
        return ("revisions", "\x1f".join(self.position))

    @property
    def order_key(self) -> tuple[datetime, int, str]:
        """When the backup's own name says it was taken.

        Never an answer to which backup came first: a clock that steps backward
        names a later one with an earlier stamp. Read `written_order` for that,
        and use this only to break its ties.
        """

        return (self.timestamp, self.suffix, self.root.name)

    @property
    def written_order(self) -> tuple[int, int, datetime, int, str]:
        """The order the backups were written in, as their writers recorded it.

        The one declaration of that order, because every rule that re-derived it
        from the timestamps was wrong in the same way: the stamp is a label the
        writer chose, and a clock corrected backwards between two attempts
        reverses it. Both things pruning decides -- which position leaves the
        window, and which copies a position keeps -- read it from here.

        A backup with no counter was written by a release that did not have the
        field, so it precedes every counted one. That ordering is a fact about
        which binary made it, not a guess: this release always writes the
        counter, and the release before it never could. Among themselves those
        backups have no recorded order and the stamps are all there is -- the
        one place a clock still decides anything here, and only for backups an
        installed release already made, which nothing can retrofit. Rewriting
        their manifests to invent an order would freeze that same guess into the
        artifact a rollback is supposed to be able to trust.
        """

        if self.sequence is None:
            return (0, 0, *self.order_key)
        return (1, self.sequence, *self.order_key)


def _parse_timestamp(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _plain_stat(path: Path) -> os.stat_result | None:
    """Inspect an entry itself, rejecting symlinks and Windows reparse points."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        return None
    return info


def _directory_identity(path: Path) -> tuple[int, int] | None:
    info = _plain_stat(path)
    return (info.st_dev, info.st_ino) if info is not None and stat.S_ISDIR(info.st_mode) else None


def _plain_directory(path: Path) -> bool:
    return _directory_identity(path) is not None


def _plain_file(path: Path) -> os.stat_result | None:
    info = _plain_stat(path)
    return info if info is not None and stat.S_ISREG(info.st_mode) else None


def _read_manifest(path: Path, *, limit: int | None = None) -> dict | None:
    try:
        info = _plain_file(path)
        if info is None or (limit is not None and info.st_size > limit):
            return None
        if limit is None:
            payload = json.loads(path.read_text(encoding="utf-8"))
        else:
            # Bound the actual read, not just the size reported by stat.
            with path.open("rb") as stream:
                raw = stream.read(limit + 1)
            if len(raw) > limit:
                return None
            payload = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


def _is_sqlite_manifest(manifest: dict | None) -> bool:
    return manifest is not None and (
        manifest.get("managed_by") == "avibe"
        and manifest.get("kind") == "sqlite-migration"
        and type(manifest.get("schema_version")) is int
        and manifest["schema_version"] == BACKUP_MANIFEST_VERSION
        and manifest.get("database") == "vibe.sqlite"
    )


def _directory_candidate(path: Path, *, require_database: bool = True) -> _BackupCandidate | None:
    json_match = _JSON_BACKUP_RE.fullmatch(path.name)
    sqlite_match = _SQLITE_BACKUP_RE.fullmatch(path.name)
    match = json_match or sqlite_match
    if match is None or (identity := _directory_identity(path)) is None:
        return None

    manifest = _read_manifest(path / "manifest.json", limit=_SQLITE_MANIFEST_LIMIT if sqlite_match else None)
    if manifest is None:
        return None

    if json_match is not None:
        is_current_manifest = (
            manifest.get("managed_by") == "avibe"
            and manifest.get("kind") == "json-state-migration"
            and manifest.get("schema_version") == BACKUP_MANIFEST_VERSION
        )
        is_legacy_manifest = isinstance(manifest.get("created_at"), str) and isinstance(manifest.get("files"), dict)
        if not (is_current_manifest or is_legacy_manifest):
            return None
        kind = "json"
    else:
        if not _is_sqlite_manifest(manifest) or os.path.lexists(path / _PRUNING_MANIFEST):
            return None
        database = path / "vibe.sqlite"
        if _plain_file(database) is None and (require_database or os.path.lexists(database)):
            return None
        if 'archive_generations' in manifest and _plain_file(path / 'archive.sqlite') is None:
            if require_database or os.path.lexists(path / 'archive.sqlite'):
                return None
        kind = "sqlite"

    timestamp = _parse_timestamp(match.group("timestamp"))
    if timestamp is None:
        return None
    return _BackupCandidate(
        root=path,
        kind=kind,
        timestamp=timestamp,
        suffix=int(match.group("suffix") or 0),
        position=_manifest_position(manifest),
        sequence=_manifest_sequence(manifest),
        directory_identity=identity,
        archive_unavailable=manifest.get('archive_unavailable') is True,
        archive_paired=kind == 'sqlite' and 'archive_generations' in manifest,
    )


def _normalized_position(revisions: Iterable[str]) -> tuple[str, ...]:
    """One canonical name for a place in the schema history.

    Alembic reports the heads of a branched history in no fixed order, so the
    same place can be read back as a differently ordered list. Both the code
    that writes a backup and the code that groups backups derive the name here,
    because two spellings of one position would make the writer count a fresh
    sequence for a position the pruner already knows.
    """

    return tuple(sorted(set(revisions)))


def _manifest_position(manifest: dict) -> tuple[str, ...] | None:
    """The revisions the copied database carried, when the manifest records them.

    An empty list is a position -- an unversioned database is a place in the
    schema history like any other -- so this answers None only when the field is
    absent or malformed.
    """

    recorded = manifest.get("from_revisions")
    if not isinstance(recorded, list) or not all(isinstance(item, str) for item in recorded):
        return None
    return _normalized_position(recorded)


def _manifest_sequence(manifest: dict) -> int | None:
    """Where the writer counted this backup among the window's backups.

    Absent for every backup written before the field existed, which is why no
    caller may require it. `bool` is rejected because it is an `int` that never
    came from a counter.
    """

    recorded = manifest.get("backup_sequence")
    if not isinstance(recorded, int) or isinstance(recorded, bool) or recorded < 0:
        return None
    return recorded


def _legacy_sqlite_candidate(path: Path) -> _BackupCandidate | None:
    match = _LEGACY_SQLITE_REPAIR_RE.fullmatch(path.name)
    if match is None or _plain_file(path) is None or os.path.lexists(path.with_name(path.name + _PRUNING_SUFFIX)):
        return None
    timestamp = _parse_timestamp(match.group("timestamp"))
    if timestamp is None:
        return None
    return _BackupCandidate(
        root=path,
        kind="sqlite",
        timestamp=timestamp,
        suffix=0,
    )


def _legacy_companions(path: Path) -> tuple[Path, ...]:
    return tuple(path.with_name(path.name + suffix) for suffix in ("-wal", "-shm"))


def _managed_candidates(backups_dir: Path, *, sqlite_only: bool = False) -> list[_BackupCandidate]:
    try:
        if not _plain_directory(backups_dir):
            return []
        entries = list(backups_dir.iterdir())
    except OSError:
        return []

    candidates: list[_BackupCandidate] = []
    for entry in entries:
        if sqlite_only and _JSON_BACKUP_RE.fullmatch(entry.name):
            continue
        candidate = _directory_candidate(entry) or _legacy_sqlite_candidate(entry)
        if candidate is not None:
            candidates.append(candidate)
    return candidates


def next_backup_sequence(backups_dir: Path) -> int:
    """The number to record in the backup about to be written here.

    Counted from the window rather than from a stored counter, because the
    window is the only thing that survives a crash between two attempts. It
    stays monotonic because pruning always keeps the newest backup it keeps at
    all, so the highest number is still there to count from; a window pruned
    down to nothing restarts at zero with nothing left to compare against.

    Counted across both windows sharing the directory, since the number says
    when a backup was written and comparisons never cross kinds anyway. One
    counter is also one fewer thing that can disagree with itself.

    Two writers racing here would both claim one number. The migration lock is
    held across this call on every path that reaches it, so that race is not
    reachable today, and its effect would be a position keeping one copy too
    many rather than one too few.
    """

    recorded = [
        candidate.sequence
        for candidate in _managed_candidates(backups_dir)
        if candidate.sequence is not None
    ]
    return max(recorded, default=-1) + 1


def find_restorable_backup(backups_dir: Path, *, written_at_or_after: int) -> Path | None:
    """The rollback point taken after a caller's own earlier observation, if any.

    The other half of `next_backup_sequence`: a caller reads that number before
    handing the database to code it does not trust, and reads it back through
    here afterwards. Any backup numbered at or above it was written after the
    observation, so this answers "did a migration episode begin while I was
    watching, and where is its rollback point" without consulting a clock, a
    revision stamp, or anything the watched code reported about itself. Those
    were all tried and are all labels: two attempts can leave a stamp and a
    schema identical while the rows differ, and a clock corrected backwards
    between two attempts dates the later copy first.

    The answer is the NEWEST such copy, which is the one closest to the data the
    machine actually had: every attempt copies the database as it stood before
    its own migration, so an older copy discards whatever was committed between
    the attempts. It is not certified undamaged -- an attempt that commits rows
    and then fails leaves them in the next attempt's copy -- and nothing here can
    certify one, for the reason `_kept_within_position` gives: which copy at a
    position is the good one cannot be decided from the position. So the
    automatic answer loses no data, and the first copy at that position stays in
    the window for an operator who has diagnosed the damage and wants to go
    further back by hand.

    Backups with no recorded number are never eligible. One was written by a
    release that did not have the field, which places it before any observation
    this release could have made.
    """

    # Filtering on a recorded sequence also guarantees a directory backup with a
    # readable `vibe.sqlite`: only `_directory_candidate` reads the field, and it
    # only returns a sqlite candidate when that file is present.
    candidates = [
        candidate
        for candidate in _managed_candidates(backups_dir)
        if candidate.kind == "sqlite"
        and not candidate.archive_unavailable
        and candidate.sequence is not None
        and candidate.sequence >= written_at_or_after
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda candidate: candidate.written_order).root


def _unlink_regular(path: Path) -> bool:
    if _plain_file(path) is not None:
        gentle_unlink.retire_for_deletion(path)
        return True
    return False


def sweep_discarded(db_path: Path, cancel_event=None) -> None:
    """Free what pruning, expiry and restores have set aside. Never under the migration lock, which a start waits for."""
    for directory in (db_path.parent / "backups", db_path.parent):
        if _plain_directory(directory):
            gentle_unlink.sweep_deleting_files(directory, cancel_event=cancel_event)


def _rmdir_if_empty(path: Path) -> None:
    try:
        path.rmdir()
    except OSError as exc:
        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            raise
        logger.warning("Preserving files outside Avibe's SQLite backup inventory in %s", path)


def _finish_sqlite_directory(
    path: Path, identity: tuple[int, int], *, retire: bool = False, failed_creation: bool = False
) -> None:
    """Remove only reserved regular files from the directory that was admitted."""
    fd = None
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

    def check_path() -> None:
        if _directory_identity(path) != identity:
            raise OSError(f"SQLite backup directory changed during pruning: {path}")

    def regular_info(name: str) -> os.stat_result | None:
        if fd is None:
            check_path()
            return _plain_file(path / name)
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        return info if stat.S_ISREG(info.st_mode) else None

    def unlink_regular(name: str) -> None:
        info = regular_info(name)
        if info is None:
            return
        if info.st_nlink == 1 and info.st_size >= gentle_unlink.GENTLE_UNLINK_THRESHOLD_BYTES:
            # Only out of this directory. Its blocks are freed later, outside the lock (`sweep_discarded`).
            discard = path.parent / gentle_unlink.discarded_name(f"{path.name}.{name}")
            if fd is None:
                os.rename(path / name, discard)
            else:
                os.rename(name, discard, src_dir_fd=fd)
        elif fd is None:
            (path / name).unlink(missing_ok=True)
        else:
            try:
                os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                pass

    def sync() -> None:
        if fd is None:
            check_path()
            _fsync_directory(path)
        else:
            _fsync_directory_fd(fd, path)

    try:
        if fd is None:
            check_path()
        else:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != identity:
                raise OSError(f"SQLite backup directory changed before pruning: {path}")
        if retire:
            if regular_info("manifest.json") is None:
                raise OSError(f"SQLite backup manifest changed before pruning: {path}")
            if fd is None:
                (path / "manifest.json").rename(path / _PRUNING_MANIFEST)
            else:
                os.rename("manifest.json", _PRUNING_MANIFEST, src_dir_fd=fd, dst_dir_fd=fd)
            sync()
        elif failed_creation:
            unlink_regular("manifest.json")
            sync()
        # Older binaries require the original manifest. Keep the retirement
        # receipt until the copy is durably gone so a restart can finish it.
        # An older manifest does not own an arbitrary file named archive.sqlite.
        retirement = _read_manifest(path / _PRUNING_MANIFEST, limit=_SQLITE_MANIFEST_LIMIT) or {}
        if failed_creation or 'archive_generations' in retirement or regular_info(_PRUNING_MANIFEST) is None:
            for name in _COLD_FILES:
                unlink_regular(name)
        for name in _COPY_FILES:
            unlink_regular(name)
        sync()
        unlink_regular(_PRUNING_MANIFEST)
        check_path()
        _rmdir_if_empty(path)
        _fsync_directory(path.parent)
    finally:
        if fd is not None:
            os.close(fd)


def _finish_legacy_sqlite(path: Path) -> None:
    preserved = False
    for companion in _legacy_companions(path):
        if not _unlink_regular(companion) and os.path.lexists(companion):
            preserved = True
    _fsync_directory(path.parent)
    _unlink_regular(path.with_name(path.name + _PRUNING_SUFFIX))
    _fsync_directory(path.parent)
    if preserved:
        logger.warning("Preserving non-regular companion of SQLite backup %s", path)


def _remove_candidate(candidate: _BackupCandidate) -> bool:
    path = candidate.root
    try:
        if not _plain_directory(path.parent):
            return False
        if candidate.kind == "json":
            # Existing importer JSON retention is a separate policy.
            if not _plain_directory(path):
                return False
            shutil.rmtree(path)
        elif candidate.directory_identity is not None:
            if _directory_candidate(path) != candidate:
                return False
            _finish_sqlite_directory(path, candidate.directory_identity, retire=True)
        elif _legacy_sqlite_candidate(path) == candidate:
            path.rename(path.with_name(path.name + _PRUNING_SUFFIX))
            _fsync_directory(path.parent)
            _finish_legacy_sqlite(path)
        else:
            return False
    except OSError:
        logger.warning("Failed to prune managed state backup %s", path, exc_info=True)
        return False
    return True


def _reserve_archive_pair(receipt: Path, *, degraded: bool) -> bool:
    """Remember the hold on the pair itself, not on a disposable hot-only copy.

    An age, zero-count or low-space sweep can remove even the last degraded
    receipt. The next sweep must still protect the pair. A new complete pair
    has its own fresh receipt, without this hold. Called under the window lock.
    """
    note = _read_manifest(receipt, limit=_SQLITE_MANIFEST_LIMIT)
    if not note or 'archive_generations' not in note:
        raise OSError('Archive receipt changed during retention')
    if note.get('archive_retained') is True:
        return True
    if not degraded:
        return False
    _write_backup_metadata(receipt, {**note, 'archive_retained': True})
    return True


def _retention_window(candidates: Iterable[_BackupCandidate]) -> list[_BackupCandidate]:
    """Set aside the newest complete pair before grouping positions or expiring copies."""
    window = list(candidates)
    pair = max((c for c in window if c.archive_paired), key=lambda c: c.written_order, default=None)
    if pair is not None:
        latest = max(window, key=lambda c: c.written_order)
        try:
            if _reserve_archive_pair(pair.root / 'manifest.json', degraded=latest.archive_unavailable):
                window.remove(pair)
        except OSError:
            # Do not discard either the pair or the evidence that it is needed.
            # Failure of optional pruning must not fail an upgrade.
            logger.warning('Deferring SQLite pruning: cannot confirm archive retention', exc_info=True)
            return []
    return window


def _count_evictions(
    candidates: Iterable[_BackupCandidate], *, limit: int, protect: Path | None = None
) -> list[_BackupCandidate]:
    positions: dict[tuple[str, str], list[_BackupCandidate]] = {}
    for candidate in _retention_window(candidates):
        positions.setdefault(candidate.position_key, []).append(candidate)
    ordered = sorted(positions.values(), key=lambda group: max(item.written_order for item in group), reverse=True)
    if protect is not None:
        ordered.sort(key=lambda group: all(item.root != protect for item in group))
    evicted = [candidate for group in ordered[limit:] for candidate in group]
    for group in ordered[:limit]:
        keep = _kept_within_position(group, protect)
        evicted.extend(candidate for candidate in group if candidate.root not in keep)
    return sorted(evicted, key=lambda candidate: candidate.order_key)


def prune_state_backups(
    backups_dir: Path,
    *,
    json_retention: int | None = JSON_STATE_BACKUP_RETENTION,
    sqlite_retention: int | None = SQLITE_BACKUP_RETENTION,
    protect: Path | None = None,
) -> list[Path]:
    """Keep a bounded rollback window of backups created by Avibe.

    The window holds the newest `retention` rollback POSITIONS, and of each one
    the first and the last copy taken there. Counting positions rather than
    copies is what makes the bound survive a migration that keeps failing: every
    entry point that reaches `run_migrations` re-attempts it and copies the
    database again, so a window counting copies fills with re-attempts of one
    upgrade and evicts the copy taken before the first of them -- the only one in
    the window predating the damage, and the one a user reaching for a rollback
    wants. Positions do not accumulate that way, because those re-attempts all
    copy a database sitting at the same revisions.

    Keeping two copies per position, the first and the last, is not a doubled
    quota; it is the pair that brackets everything that happened there. Which one
    is worth keeping cannot be decided from the position alone, and the two
    plausible rules fail on opposite cases: a re-attempt after a partial repair
    makes the later copy the damaged one, while an operator who restores a copy
    and keeps serving writes makes the later copy the only one holding that
    work. Keeping both ends answers both without asking the label a question it
    cannot answer. A healthy machine is unaffected -- successive upgrades each
    start from a different revision, so each is its own position with one copy in
    it -- and so are copies whose position is unknown, since each is its own
    position and the window is again the newest `retention` copies.

    `protect` -- the backup its caller has just finished writing -- is kept ahead
    of all of them. Ranking it there rather than trusting it to sort highest is
    the difference between a bound and a bug: a copy left behind by a machine
    whose clock ran ahead is dated into the future forever, and every ordering
    rule that decides the fresh copy's fate by comparing timestamps hands the
    slot to that stale one instead.

    Unknown files, symlinks, incomplete backups, and directories without a
    recognized manifest are intentionally left untouched.
    """

    limits = {
        kind: max(0, retention)
        for kind, retention in (("json", json_retention), ("sqlite", sqlite_retention))
        if retention is not None
    }
    candidates = _managed_candidates(backups_dir, sqlite_only=json_retention is None)
    return [
        candidate.root
        for kind, limit in limits.items()
        for candidate in _count_evictions(
            (candidate for candidate in candidates if candidate.kind == kind), limit=limit, protect=protect
        )
        if _remove_candidate(candidate)
    ]


def _sqlite_prune_remnant(path: Path) -> tuple[str, tuple[int, int] | None] | None:
    if (match := _SQLITE_BACKUP_RE.fullmatch(path.name)) is not None:
        info = _plain_stat(path)
        if (
            info is None or not stat.S_ISDIR(info.st_mode) or _parse_timestamp(match["timestamp"]) is None
            or (match["suffix"] is not None and re.fullmatch(r"[1-9][0-9]*", match["suffix"]) is None)
        ):
            return None
        if os.path.lexists(path / "manifest.json"):
            return None
        marker = path / _PRUNING_MANIFEST
        if os.path.lexists(marker):
            if _is_sqlite_manifest(_read_manifest(marker, limit=_SQLITE_MANIFEST_LIMIT)):
                return ("directory", (info.st_dev, info.st_ino))
            return None
        # Windows does not encode POSIX rwx bits, so cannot establish the 0700
        # fingerprint of unlabelled directories from a previous release.
        if os.name == "nt" or stat.S_IMODE(info.st_mode) != 0o700:
            return None
        # Capture creates the cold copy only after publishing vibe.sqlite inside
        # the private folder; cleanup removes the cold family first. A cold file
        # alone could instead be unowned debris beside an older retired point.
        allowed = _COPY_FILES + _COLD_FILES if _plain_file(path / 'vibe.sqlite') is not None else _COPY_FILES
        with os.scandir(path) as entries:
            if all(entry.name in allowed and _plain_file(path / entry.name) is not None for entry in entries):
                return ("directory", (info.st_dev, info.st_ino))
    elif path.name.endswith(_PRUNING_SUFFIX):
        original = path.name.removesuffix(_PRUNING_SUFFIX)
        match = _LEGACY_SQLITE_REPAIR_RE.fullmatch(original)
        if (
            match is not None and _parse_timestamp(match["timestamp"]) is not None
            and _plain_file(path) is not None and not os.path.lexists(path.with_name(original))
        ):
            return ("legacy", None)
    return None


def _retention_proof_tools():
    # The release switch owns the graph-aware Amendment 15 verifier and the
    # guarded existing-only opener. Never substitute epoch/phase alone on master.
    from core.device_channel_release import SHIPS_V1

    if not SHIPS_V1:
        return None
    from storage.db import RegistryBinding
    from storage.device_cutover import require_completed_main

    return RegistryBinding, require_completed_main


def _startup_sqlite_limit(target: Path) -> int:
    """Called under the target's migration/restore lock, once per count batch."""
    from config import paths

    try:
        tools = _retention_proof_tools()
        if tools is None or target != paths.get_sqlite_state_path():
            return SQLITE_BACKUP_RETENTION
        bind, verify = tools
        binding = bind(target)
        # Resolve only the selected home. Links below it are not aliases for
        # the registered state/main and may not authorize zero retention.
        expected = paths.physical_home(paths.get_vibe_remote_dir()) / 'state' / 'vibe.sqlite'
        if binding.identity is None or expected != binding.path:
            return SQLITE_BACKUP_RETENTION
        with closing(binding.open_writer(sqlite3.connect, allow_create=False, timeout=0)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            verify(db)  # raises unless the supported, sealed live main proves paired
            binding.check()
            return 0
    except (ImportError, OSError, sqlite3.Error, RuntimeError, ValueError):
        # Missing integrated verifier or indeterminate main: ordinary window.
        return SQLITE_BACKUP_RETENTION


def prune_sqlite_startup_backups(db_path: Path, *, cancel_event=None) -> str:
    """Bounded cleanup on the ready service's maintenance worker, not the start path."""
    target = db_path.expanduser()
    root = target.parent / "backups"
    if (
        target.name != "vibe.sqlite" or not _plain_directory(target.parent)
        or _plain_file(target) is None or (os.path.lexists(root) and not _plain_directory(root))
    ):
        return "not_due"
    lock = migration_lock_path_for(target)
    if os.path.lexists(lock) and _plain_file(lock) is None:
        return "not_due"
    try:
        with MigrationFileLock(lock, timeout_seconds=0):
            if cancel_event is not None and cancel_event.is_set():
                return "cancelled"
            # Restore staging is never promoted until the displaced generation
            # is durable; it is neither the live DB nor the displaced copy.
            from storage import archive_backup

            if archive_backup.pending(target):
                return 'not_due'
            for name in ('vibe.sqlite.restoring', 'archive.sqlite.restoring'):
                for suffix in (*_SQLITE_SIDECARS, ''):
                    _unlink_regular(target.with_name(name + suffix))
            if not _plain_directory(root):
                return "not_due"
            limit = _startup_sqlite_limit(target)
            candidates = _managed_candidates(root, sqlite_only=True)
            evictions = _count_evictions(candidates, limit=limit)
            budget = _SQLITE_PRUNE_BATCH
            for candidate in evictions:
                if cancel_event is not None and cancel_event.is_set():
                    return "cancelled"
                if budget == 0:
                    return "more"
                budget -= 1
                _remove_candidate(candidate)
            with os.scandir(root) as entries:
                for entry in entries:
                    if cancel_event is not None and cancel_event.is_set():
                        return "cancelled"
                    path = root / entry.name
                    remnant = _sqlite_prune_remnant(path)
                    if remnant is None:
                        continue
                    if budget == 0:
                        return "more"
                    budget -= 1
                    try:
                        kind, identity = remnant
                        if kind == "directory":
                            assert identity is not None
                            _finish_sqlite_directory(path, identity)
                        else:
                            _finish_legacy_sqlite(path.with_name(path.name.removesuffix(_PRUNING_SUFFIX)))
                    except OSError:
                        logger.warning("Could not finish pruning SQLite backup %s", path, exc_info=True)
    except MigrationLockTimeout:
        return "busy"
    return "ok"


def _kept_within_position(group: list[_BackupCandidate], protect: Path | None) -> set[Path]:
    """The copies to keep from one rollback position: the first and the last.

    `protect` takes the last slot when it is here, for the same reason it ranks
    first among positions -- a clock that ran ahead can leave a stale copy
    sorting later than the one just written. It never takes the first slot: the
    copy a call has just made is the newest thing at this position, and letting
    it hold both ends would drop the only copy predating the damage.
    """

    ordered = sorted(group, key=lambda item: item.written_order)
    protected = next((item for item in group if item.root == protect), None)
    latest = protected if protected is not None else ordered[-1]
    first = next((item for item in ordered if item.root != latest.root), latest)
    return {first.root, latest.root}


def _fsync_file(path: Path) -> None:
    """Push a file's contents to stable storage.

    A failure here is never tolerable: it says the copy may not survive the
    crash it was made for, and raising is what stops the caller from deleting
    the copies it was meant to replace.

    The descriptor is opened for writing because on Windows `os.fsync` reaches
    `FlushFileBuffers`, which refuses a handle without write access. A
    read-only descriptor would turn every pre-migration backup on that platform
    into a failed schema upgrade -- the flush is here to make an upgrade safe,
    so it must not be the thing that stops one.
    """

    fd = os.open(path, os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_directory(path: Path) -> None:
    """Push a directory's own entries to stable storage, where that is a thing.

    Syncing the directory is how a rename becomes durable on POSIX. Windows has
    no equivalent and refuses to open a directory at all, and some filesystems
    reject the call; those refusals are the platform answering. A storage error
    is not an answer, so it propagates like any other.
    """

    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError as error:
        if error.errno not in _UNSUPPORTED_SYNC_ERRNOS:
            raise
        logger.debug("Directory sync is unavailable for %s on this platform", path)
        return
    try:
        _fsync_directory_fd(fd, path)
    finally:
        os.close(fd)


def _fsync_directory_fd(fd: int, path: Path) -> None:
    try:
        os.fsync(fd)
    except OSError as error:
        if error.errno not in _UNSUPPORTED_SYNC_ERRNOS:
            raise
        logger.debug("Directory sync is unavailable for %s on this filesystem", path)


def _stamped_revisions(connection: sqlite3.Connection) -> tuple[str, ...]:
    """The alembic revisions the database behind `connection` is stamped with.

    A database with no `alembic_version` table yields the empty tuple, which is
    what an unversioned database is. This is recorded, never compared: a stamp
    names where a database claims to be, not what it holds.
    """

    try:
        rows = connection.execute("select version_num from alembic_version").fetchall()
    except sqlite3.DatabaseError:
        return ()
    return tuple(sorted({str(row[0]) for row in rows}))


def _unique_backup_dir(backups_dir: Path, *, now: datetime) -> Path:
    timestamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    suffixes = [
        int(match.group("suffix") or 0)
        for entry in backups_dir.iterdir()
        if (match := _SQLITE_BACKUP_RE.fullmatch(entry.name)) is not None
        and match.group("timestamp") == timestamp
    ]
    suffix = max(suffixes, default=-1) + 1
    candidate = backups_dir / f"avibe-sqlite-migration-{timestamp}{f'-{suffix}' if suffix else ''}"
    while candidate.exists() or candidate.is_symlink():
        suffix += 1
        candidate = backups_dir / f"avibe-sqlite-migration-{timestamp}-{suffix}"
    return candidate


def _clone_file(source: Path, destination: Path) -> None:
    """Create an independent COW file, or raise; never silently do a full copy."""
    if sys.platform == "darwin":
        import ctypes

        clonefile = ctypes.CDLL(None, use_errno=True).clonefile
        clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
        clonefile.restype = ctypes.c_int
        if clonefile(os.fsencode(source), os.fsencode(destination), 0) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
    elif sys.platform.startswith("linux"):
        # POSIX closing ANY descriptor for this inode drops this process's
        # SQLite record locks, including those of other local connections. Run
        # FICLONE in a child so opening/closing its source cannot drop our lock.
        # Linux UAPI <linux/fs.h>: FICLONE = _IOW(0x94, 9, int).
        result = subprocess.run(
            [sys.executable, "-I", "-c",
             "import fcntl, sys\n"
             "try:\n"
             "    with open(sys.argv[1], 'rb') as src, open(sys.argv[2], 'xb') as dst:\n"
             "        fcntl.ioctl(dst.fileno(), 0x40049409, src.fileno())\n"
             "except OSError as exc:\n"
             "    print(exc.errno)\n"
             "    sys.exit(1)\n",
             str(source), str(destination)],
            capture_output=True, timeout=30,
        )
        if result.returncode:
            # Preserve the native errno: the optional epoch-boundary copy must
            # distinguish unsupported cloning from real I/O/permission errors.
            if result.returncode == 1 and result.stdout.strip().isdigit():
                error = int(result.stdout.strip())
                raise OSError(error, os.strerror(error))
            result.check_returncode()
    else:
        raise OSError(errno.ENOTSUP, "Filesystem cloning is unavailable")


def _backup_binding(path: Path, binding: RegistryBinding | None) -> RegistryBinding | None:
    from core import device_channel_release

    if binding is None and not device_channel_release.SHIPS_V1:
        return None
    from storage.db import RegistryBinding
    from storage.migrations import IncompatibleDatabaseRevisionError

    binding = binding or RegistryBinding(path)
    if path.expanduser().absolute() not in (binding.original, binding.path) or binding.check() is None:
        raise IncompatibleDatabaseRevisionError('Backup source is not the selected existing registry')
    return binding


def _try_clone_sqlite_snapshot(
    source_path: Path,
    destination_path: Path,
    *,
    strict: bool = False,
    allow_linux_einval_fallback: bool = False,
    binding: RegistryBinding | None = None,
) -> bool:
    """Checkpoint and clone while SQLite itself excludes every other writer.

    The caller holds MigrationFileLock, but ordinary SQL writers do not. Keep
    SQLite's EXCLUSIVE locking mode across a completed transaction, checkpoint
    and clone: a BEGIN IMMEDIATE after the checkpoint would leave a race, and a
    checkpoint inside a transaction is refused. Existing readers/connections
    may prevent exclusive access; do not wait for them, use online backup.
    """
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        return False
    binding = _backup_binding(source_path, binding)
    in_clone_ioctl = False
    try:
        source_db = (binding.open_writer(sqlite3.connect, timeout=0) if binding is not None else
                     sqlite3.connect(f"{source_path.as_uri()}?mode=rw", uri=True, timeout=0))
        with closing(source_db) as source:
            source.execute("PRAGMA locking_mode = EXCLUSIVE")
            source.execute("BEGIN EXCLUSIVE")
            source.execute("COMMIT")
            checkpoint = source.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if checkpoint is None or checkpoint[0] != 0:
                return False
            if binding is not None:
                binding.check()
            in_clone_ioctl = True
            _clone_file(source_path, destination_path)
            in_clone_ioctl = False
        return True
    except (OSError, sqlite3.Error, AttributeError, subprocess.SubprocessError) as exc:
        destination_path.unlink(missing_ok=True)
        if strict:
            unsupported_errnos = {errno.EXDEV, errno.ENOTSUP, errno.ENOSYS, errno.ENOTTY}
            # Linux Btrfs FICLONE returns EINVAL for incompatible file flags (e.g. a
            # NOCOW/NODATASUM database cloned into a normal checksummed backup dir).
            # Allow falling back to a capacity-checked online copy for required backups
            # without broadening epoch-3 backup omission.
            if allow_linux_einval_fallback and in_clone_ioctl and sys.platform.startswith("linux"):
                unsupported_errnos.add(errno.EINVAL)
            unsupported = isinstance(exc, AttributeError) or (
                isinstance(exc, OSError) and exc.errno in unsupported_errnos
            )
            busy = isinstance(exc, sqlite3.Error) and (
                getattr(exc, "sqlite_errorcode", 0) & 0xff in {5, 6}  # SQLITE_BUSY / SQLITE_LOCKED
                or str(exc) in {"database is locked", "database table is locked"}  # Python 3.10
            )
            if not unsupported and not busy:
                raise
        logger.debug("SQLite snapshot clone unavailable; using online backup: %s", exc)
        return False


def _clone_beside_open_connections(source_path: Path, destination_path: Path) -> bool:
    """The day's-copy way: another process may keep the database open, only writers wait."""
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        return False
    from storage.daily_backup import DailyBackupError, clone_live_database

    staged = destination_path.with_name(f".{destination_path.name}.partial")
    try:
        clone_live_database(source_path, destination_path)
    except (DailyBackupError, OSError, AttributeError, subprocess.SubprocessError) as exc:
        for leftover in (destination_path, Path(f"{destination_path}-wal"), Path(f"{destination_path}-shm"),
                         staged, Path(f"{staged}-wal"), Path(f"{staged}-shm")):
            gentle_unlink.gentle_unlink(leftover, rename_first=False)
        gentle_unlink.sweep_deleting_files(destination_path.parent)
        logger.warning(
            "SQLite snapshot clone beside open connections unavailable (falling back to full-copy reserve): %s",
            exc,
        )
        return False
    return True


class BackupCopySpaceUnavailableError(RuntimeError):
    """Clone was unavailable and a full copy failed capacity admission.

    This is not a pre-mutation refusal: clone preparation may have checkpointed
    committed WAL. Only the migration owner can authorize a no-copy transition.
    Actual I/O/permission/corruption failures never become this result.
    """

    def __init__(self, plan):
        self.plan = plan
        super().__init__("SQLite backup clone unavailable and full-copy reserve does not fit")


def create_sqlite_migration_backup(
    db_path: Path,
    *,
    backups_dir: Path | None = None,
    to_revisions: Iterable[str] = (),
    now: datetime | None = None,
    clone_first: bool = False,
    fallback_migration_space: bool = False,
    binding: RegistryBinding | None = None,
) -> Path:
    binding = _backup_binding(db_path, binding)
    source = binding.path if binding is not None else db_path
    with MigrationFileLock(migration_lock_path_for(source), timeout_seconds=None), session_archive.pair_lock(source):
        return _create_sqlite_migration_backup_locked(
            source,
            backups_dir=backups_dir,
            to_revisions=to_revisions,
            now=now,
            clone_first=clone_first,
            fallback_migration_space=fallback_migration_space,
            binding=binding,
        )


def _create_sqlite_migration_backup_locked(
    db_path: Path,
    *,
    backups_dir: Path | None = None,
    to_revisions: Iterable[str] = (),
    now: datetime | None = None,
    clone_first: bool = False,
    fallback_migration_space: bool = False,
    binding: RegistryBinding | None = None,
) -> Path:
    """Hold a rollback point for the database as it stands, in a bounded window.

    Bounding the window belongs here rather than at the call sites. A backup is
    a rollback point the moment it is durable, so whether the migration that
    follows it succeeds says nothing about how many older copies are still
    worth keeping -- and every caller that pruned on that outcome instead left
    a failing migration adding one full copy of the database per attempt,
    forever. Owning it at the one function that grows the window is what makes
    the bound true for callers not yet written, including the ones that opt out
    of their own pruning.

    The copy is unconditional, and the window promises exactly one thing: a
    durable copy of the database as it stands at this call (a filesystem clone's
    physical verification is deferred until restore). Nothing here
    tries to recognize a copy it already holds and reuse it. Earlier revisions
    of this change did, by ranking the copies on wall-clock adjacency, then on
    the schema transition each attempt recorded, then on a fingerprint of each
    copy's schema, and finally by skipping the copy when a backup carried the
    same revision stamp -- and every one of those is a label standing in for the
    database's contents. Labels can be made to agree while the contents differ:
    a migration that commits row changes and then fails moves neither schema nor
    stamp, and an operator who restores a copy and keeps serving writes moves
    the contents under a stamp that never changed. Reusing a copy on any of
    those grounds hands back a rollback point missing committed data, which is
    worse than having none, because it is reported as one.

    The copy reaches stable storage before any older one is deleted, and is
    protected from its own prune, so this call can never destroy what it just
    produced.

    The manifest records the revisions read back from the copy rather than
    anything the caller reported, because between a caller sampling them and
    this function running, another process can advance the database.

    It also records where this copy falls among the backups already in the
    window. Write order is knowable only here, while the copy is being made;
    anything reading it back later has nothing but the wall clock, and a clock
    that steps backward between two attempts reports the order reversed.
    """

    binding = _backup_binding(db_path, binding)
    source_path = binding.path if binding is not None else db_path.expanduser().resolve()
    created_at = now or datetime.now(timezone.utc)
    target_root = (backups_dir or source_path.parent / "backups").expanduser().resolve()
    from storage.migration_space import InsufficientMigrationSpaceError, plan_space

    if not clone_first:
        plan_space(source_path, backups_dir=target_root).require()
    target_root.mkdir(parents=True, exist_ok=True)
    # The entry for the window itself has to be on the disk before anything in
    # it counts as durable; a crash that keeps the upgrade but loses this
    # directory leaves no rollback point at all. Unconditionally, because the
    # attempt that created the directory is also the attempt whose sync can
    # fail: it leaves a root that exists without a durable entry, and every
    # later attempt that treated an existing root as a synced one would inherit
    # that silently, for as long as the window lives.
    _fsync_directory(target_root.parent)

    backup_dir = _unique_backup_dir(target_root, now=created_at)
    backup_dir.mkdir(mode=0o700)
    identity = _directory_identity(backup_dir)
    temp_db = backup_dir / "vibe.sqlite.tmp"
    backup_db = backup_dir / "vibe.sqlite"

    try:
        copy_started = time.monotonic()
        options: dict[str, object] = (
            {"strict": True, "allow_linux_einval_fallback": fallback_migration_space}
            if clone_first
            else {}
        )
        if binding is not None:
            options["binding"] = binding
        cloned = _try_clone_sqlite_snapshot(source_path, temp_db, **options)
        if binding is not None:
            binding.check()
        if clone_first and not cloned and fallback_migration_space:
            cloned = _clone_beside_open_connections(source_path, temp_db)
            if binding is not None:
                binding.check()
        if clone_first and not cloned:
            try:
                plan_space(
                    source_path,
                    backups_dir=target_root,
                    migration=fallback_migration_space,
                ).require()
            except InsufficientMigrationSpaceError as exc:
                raise BackupCopySpaceUnavailableError(exc.plan) from exc
        if cloned:
            copy_seconds = time.monotonic() - copy_started
            check_started = time.monotonic()
            # Keep any cloned WAL beside the copy without replaying it or syncing
            # the whole multi-GB clone; read-only open verifies the pair cleanly.
            verification = {"stage": "creation", "status": "deferred"}
            with closing(sqlite3.connect(f"{temp_db.as_uri()}?mode=ro", uri=True)) as destination:
                from_revisions = _stamped_revisions(destination)
            Path(f"{temp_db}-shm").unlink(missing_ok=True)
            logger.info(
                "SQLite rollback copy: method=%s copy_seconds=%.3f verification=%s verification_seconds=%.3f",
                "filesystem clone",
                copy_seconds, verification["status"], time.monotonic() - check_started,
            )
            os.chmod(temp_db, 0o600)
            temp_wal = Path(f"{temp_db}-wal")
            backup_wal = Path(f"{backup_db}-wal")
            if temp_wal.exists():
                os.chmod(temp_wal, 0o600)
                _fsync_file(temp_wal)
                temp_wal.replace(backup_wal)
            else:
                backup_wal.unlink(missing_ok=True)
            temp_db.replace(backup_db)
            _fsync_directory(backup_dir)
        else:
            with closing(sqlite3.connect(temp_db)) as destination:
                if binding is not None:
                    binding.check()
                with closing(sqlite3.connect(f"{source_path.as_uri()}?mode=ro", uri=True)) as source:
                    source.backup(destination)
                copy_seconds = time.monotonic() - copy_started
                check_started = time.monotonic()
                destination.execute("PRAGMA journal_mode = DELETE")
                check = destination.execute("PRAGMA quick_check").fetchone()
                if check != ("ok",):
                    raise sqlite3.DatabaseError(f"SQLite backup quick_check failed: {check!r}")
                verification = {
                    "stage": "creation", "status": "passed", "method": "quick_check",
                    "checked_at": datetime.now(timezone.utc).isoformat(),
                }
                from_revisions = _stamped_revisions(destination)
            logger.info(
                "SQLite rollback copy: method=%s copy_seconds=%.3f verification=%s verification_seconds=%.3f",
                "SQLite online backup",
                copy_seconds, verification["status"], time.monotonic() - check_started,
            )
            os.chmod(temp_db, 0o600)
            _fsync_file(temp_db)
            temp_db.replace(backup_db)
        from storage import archive_backup

        companion = archive_backup.capture(source_path, backup_db, backup_dir / 'archive.sqlite',
                                           clone=_clone_file if cloned else None)
        Path(f"{backup_db}-shm").unlink(missing_ok=True)
        if binding is not None:
            binding.check()
        # A durable receipt may name only files whose directory entries are already durable.
        if companion:
            _fsync_directory(backup_dir)
        position = _normalized_position(from_revisions)
        manifest = {
            "schema_version": BACKUP_MANIFEST_VERSION,
            "managed_by": "avibe",
            "kind": "sqlite-migration",
            "created_at": created_at.astimezone(timezone.utc).isoformat(),
            "database": "vibe.sqlite",
            "from_revisions": list(position),
            "to_revisions": sorted(set(to_revisions)),
            # Additive on purpose: a backup is recognized by an exact
            # `schema_version`, so raising it would make every copy this release
            # writes invisible to the release before it -- unrecognized, never
            # pruned, and never offered as a rollback point. An older reader
            # ignores this field and prunes the window exactly as it does today.
            "backup_sequence": next_backup_sequence(target_root),
            "copy_method": "filesystem_clone" if cloned else "sqlite_online_backup",
            "verification": verification,
        }
        manifest.update(companion)
        manifest_path = backup_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        _fsync_file(manifest_path)
        _fsync_directory(backup_dir)
        _fsync_directory(target_root)
    except Exception:
        try:
            if identity is not None and _plain_directory(target_root):
                _finish_sqlite_directory(backup_dir, identity, failed_creation=True)
        except OSError:
            logger.warning("Could not remove incomplete SQLite backup %s", backup_dir, exc_info=True)
        raise

    # Everything above has to happen before the prune, and each for its own
    # reason. The fsyncs put the replacement on the disk first, so the
    # filesystem can never persist the deletion of durable copies while losing
    # the one that replaced them -- and if a sync reports a storage failure, the
    # cleanup above runs and nothing is pruned at all. Being after the try means
    # a failure while pruning cannot reach that cleanup and delete the rollback
    # point this call just made. And it has to follow the manifest write,
    # because a directory without one is not yet a recognized candidate and
    # would not count itself against the bound.
    prune_state_backups(target_root, json_retention=None, protect=backup_dir)
    return backup_dir


def _lifecycle_path(db_path: Path) -> Path:
    return db_path.with_name(f".{db_path.name}.backup-lifecycle.json")


def _write_backup_metadata(path: Path, payload: dict) -> None:
    """Publish one private receipt durably, without exposing a partial JSON file."""
    if path.is_symlink():
        raise OSError(f"Refusing symlink backup metadata: {path}")
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        _fsync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _database_identity(db_path: Path) -> list[int]:
    info = db_path.stat()
    return [info.st_dev, info.st_ino]


def _valid_lifecycle_shape(record: object, db_path: Path) -> bool:
    return isinstance(record, dict) and (
        type(record.get("schema_version")) is int
        and record["schema_version"] == 1
        and record.get("database") == str(db_path)
        and isinstance(record.get("attempt_id"), str)
        and re.fullmatch(r"[0-9a-f]{32}", record["attempt_id"]) is not None
        and isinstance(record.get("backup_name"), str)
        and _SQLITE_BACKUP_RE.fullmatch(record["backup_name"]) is not None
        and isinstance(record.get("to_revisions"), list)
        and bool(record["to_revisions"])
        and all(isinstance(value, str) and value for value in record["to_revisions"])
        and isinstance(record.get("database_identity"), list)
        and len(record["database_identity"]) == 2
        and all(type(value) is int for value in record["database_identity"])
        and isinstance(record.get("phase"), str)
        and record.get("phase") in {"migrating", "migrated", "validating", "validated", "ready", "restoring", "restored"}
    )


def _lifecycle_record(db_path: Path) -> dict | None:
    record = _read_manifest(_lifecycle_path(db_path), limit=_SQLITE_MANIFEST_LIMIT)
    if not (
        _valid_lifecycle_shape(record, db_path)
        and record["database_identity"] == _database_identity(db_path)
    ):
        return None
    return record


def _attempt_manifest(db_path: Path, record: dict) -> tuple[Path, dict] | None:
    root = db_path.parent / "backups"
    if root.is_symlink():
        return None
    backup = root / record["backup_name"]
    candidate = _directory_candidate(backup)
    manifest = _read_manifest(backup / "manifest.json")
    if (
        candidate is None
        or candidate.kind != "sqlite"
        or manifest is None
        or manifest.get("expiry_lifecycle") != record
        or manifest.get("to_revisions") != record["to_revisions"]
    ):
        return None
    return backup / "manifest.json", manifest


def _advance_backup_lifecycle(db_path: Path, record: dict, *, phase: str, **fields) -> None:
    admitted = _attempt_manifest(db_path, record)
    if admitted is None:
        raise OSError("Migration backup lifecycle no longer matches its manifest")
    manifest_path, manifest = admitted
    updated = {**record, **fields, "phase": phase}
    manifest["expiry_lifecycle"] = updated
    # A crash between these writes leaves disagreement, never deletion authority.
    _write_backup_metadata(manifest_path, manifest)
    _write_backup_metadata(_lifecycle_path(db_path), updated)


def begin_sqlite_backup_migration(db_path: Path, backup_dir: Path) -> str | None:
    """Invalidate prior expiry authority before this attempt can change the DB."""
    target = db_path.expanduser().resolve()
    with MigrationFileLock(migration_lock_path_for(target), timeout_seconds=None):
        candidate = _directory_candidate(backup_dir)
        manifest_path = backup_dir / "manifest.json"
        manifest = _read_manifest(manifest_path)
        if candidate is None or candidate.kind != "sqlite" or manifest is None:
            raise ValueError("Migration backup is not a recognized SQLite rollback point")
        record = {
            "schema_version": 1,
            "attempt_id": uuid.uuid4().hex,
            "database": str(target),
            "database_identity": _database_identity(target),
            "backup_name": backup_dir.name,
            "to_revisions": manifest["to_revisions"],
            "phase": "migrating",
        }
        # Publish the blocking record first; an incomplete attempt must stop
        # expiry even when the subsequent manifest write or migration fails.
        _write_backup_metadata(_lifecycle_path(target), record)
        root = target.parent / "backups"
        if backup_dir.parent != root or root.is_symlink():
            logger.info("SQLite backup expiry disabled for relocated backup directory %s", backup_dir.parent)
            return None
        manifest["expiry_lifecycle"] = record
        _write_backup_metadata(manifest_path, manifest)
        return record["attempt_id"]


def _validate_migrated_database(db_path: Path, revisions: Iterable[str]) -> None:
    """Check the lifecycle's exact target, not physical pages or migration semantics."""
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as connection:
        if _stamped_revisions(connection) != _normalized_position(revisions):
            raise sqlite3.DatabaseError("Migration did not reach its recorded target revisions")


def complete_sqlite_backup_migration(
    db_path: Path, attempt_id: str, *, now: datetime | None = None
) -> None:
    target = db_path.expanduser().resolve()
    with MigrationFileLock(migration_lock_path_for(target), timeout_seconds=None):
        record = _lifecycle_record(target)
        if record is None or record["attempt_id"] != attempt_id or record.get("phase") != "migrating":
            raise OSError("SQLite migration completion lost its exact backup attempt")
        _validate_migrated_database(target, record["to_revisions"])
        _advance_backup_lifecycle(
            target,
            record,
            phase="migrated",
            migration_completed_at=(now or datetime.now(timezone.utc)).isoformat(),
        )


def begin_sqlite_backup_validation(db_path: Path) -> str | None:
    target = db_path.expanduser().resolve()
    with MigrationFileLock(migration_lock_path_for(target), timeout_seconds=None):
        record = _lifecycle_record(target)
        if record is None or record.get("phase") not in {"migrated", "validating", "validated"}:
            return None
        # A later no-copy upgrade owns no backup attempt. This also prevents a
        # subsequent startup from adopting that upgrade's older receipt.
        with sqlite3.connect(f"{target.as_uri()}?mode=ro", uri=True) as connection:
            if _stamped_revisions(connection) != _normalized_position(record["to_revisions"]):
                return None
        _advance_backup_lifecycle(target, record, phase="validating")
        return record["attempt_id"]


def complete_sqlite_backup_validation(
    db_path: Path, attempt_id: str | None, *, now: datetime | None = None
) -> None:
    if attempt_id is None:
        return
    target = db_path.expanduser().resolve()
    with MigrationFileLock(migration_lock_path_for(target), timeout_seconds=None):
        record = _lifecycle_record(target)
        if record is None or record["attempt_id"] != attempt_id or record.get("phase") != "validating":
            raise OSError("SQLite state validation lost its exact backup attempt")
        _validate_migrated_database(target, record["to_revisions"])
        _advance_backup_lifecycle(
            target,
            record,
            phase="validated",
            validated_at=(now or datetime.now(timezone.utc)).isoformat(),
        )


@dataclass(frozen=True)
class DirectBackupEdge:
    """In-memory evidence from the migration that created this copy, never recovered from disk."""
    attempt: str
    parent: str
    cut: str
    identity: tuple[int, int]


def confirm_direct_backup_readiness(db_path: Path, edge: DirectBackupEdge, now: datetime) -> bool:
    target = db_path.expanduser().resolve()
    with MigrationFileLock(migration_lock_path_for(target), timeout_seconds=0):
        record = _lifecycle_record(target)
        if not (record and record['phase'] == 'migrated' and record['attempt_id'] == edge.attempt
                and tuple(record['database_identity']) == edge.identity and record['to_revisions'] == [edge.parent]):
            return False
        from storage.compatibility import read_compatibility_epoch
        from storage.device_migration_target import _descendants, device_boundary
        from storage.migrations import _script_directory, alembic_config, declared_compatibility_epoch

        graph = _script_directory(alembic_config(target))
        cut = device_boundary(graph)
        if cut is None or (cut.down_revision, cut.revision) != (edge.parent, edge.cut):
            return False
        with closing(sqlite3.connect(f'{target.as_uri()}?mode=ro', uri=True)) as conn:
            conn.execute('BEGIN')
            stamps = conn.execute('SELECT version_num FROM alembic_version LIMIT 2').fetchall()
            if len(stamps) != 1 or (final := stamps[0][0]) not in _descendants(graph, cut):
                return False
            if read_compatibility_epoch(conn) != declared_compatibility_epoch(graph, {final}):
                return False
        _advance_backup_lifecycle(target, record, phase='ready', service_final_revision=final,
                                  validated_at=now.isoformat(), ready_at=now.isoformat())
        return True


def confirm_sqlite_backup_readiness(
    db_path: Path, *, attempt_id: str, expected_revisions: Iterable[str], now: datetime | None = None
) -> bool:
    """Only the actual service-readiness owner calls this, not the hourly sweep."""
    target = db_path.expanduser().resolve()
    if not target.is_file() or not _lifecycle_path(target).is_file():
        return False
    with MigrationFileLock(migration_lock_path_for(target), timeout_seconds=0):
        record = _lifecycle_record(target)
        if record is None or record["attempt_id"] != attempt_id or record.get("phase") != "validated":
            return False
        if _normalized_position(expected_revisions) != _normalized_position(record["to_revisions"]):
            return False
        with sqlite3.connect(f"{target.as_uri()}?mode=ro", uri=True) as connection:
            if _stamped_revisions(connection) != _normalized_position(record["to_revisions"]):
                return False
        _advance_backup_lifecycle(
            target,
            record,
            phase="ready",
            ready_at=(now or datetime.now(timezone.utc)).isoformat(),
        )
        return True


def _lifecycle_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def expire_sqlite_migration_backups(
    db_path: Path, *, now: datetime | None = None, cancel_event=None
) -> dict:
    """Remove only proven successful copies; a pending/failed attempt fences all."""
    db_path = db_path.expanduser()
    if not _plain_directory(db_path.parent) or _plain_file(db_path) is None:
        return {"status": "not_due", "removed": []}
    target = db_path.resolve()
    root = target.parent / "backups"
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        raise ValueError("Backup expiry requires an offset-aware timestamp")
    if not _plain_directory(root):
        return {"status": "not_due", "removed": []}
    lock = migration_lock_path_for(target)
    if os.path.lexists(lock) and _plain_file(lock) is None:
        return {"status": "not_due", "removed": []}
    removed: list[str] = []
    try:
        with MigrationFileLock(lock, timeout_seconds=0):
            record = _lifecycle_record(target)
            if record is None or record.get("phase") != "ready":
                return {"status": "unconfirmed", "removed": []}
            with sqlite3.connect(f"{target.as_uri()}?mode=ro", uri=True) as connection:
                connection.execute("BEGIN")
                current = _stamped_revisions(connection)
                if 'service_final_revision' in record:
                    # Only an already-settled, matching manifest makes this
                    # final stamp usable. Never reconstruct a pending handoff.
                    if (not isinstance(record['service_final_revision'], str)
                            or current != (record['service_final_revision'],)
                            or _attempt_manifest(target, record) is None):
                        return {"status": "unconfirmed", "removed": []}
                elif current != _normalized_position(record["to_revisions"]):
                    from storage.compatibility import CompatibilityEpochError, read_compatibility_epoch
                    from storage.migrations import is_proven_additive_successor

                    try:
                        additive = is_proven_additive_successor(
                            set(record["to_revisions"]), set(current), read_compatibility_epoch(connection)
                        )
                    except CompatibilityEpochError:
                        additive = False
                    if not additive:
                        return {"status": "unconfirmed", "removed": []}
            budget = _SQLITE_PRUNE_BATCH
            candidates = _retention_window(_managed_candidates(root, sqlite_only=True))
            # A direct start's own manifest is required again on every sweep.
            # Keep it through cancellation, batch exhaustion and a failed removal.
            proof_name = record['backup_name'] if 'service_final_revision' in record else None
            if proof_name is not None:
                candidates.sort(key=lambda candidate: candidate.root.name == proof_name)
            removal_failed = False
            for candidate in candidates:
                if cancel_event is not None and cancel_event.is_set():
                    return {"status": "cancelled", "removed": removed}
                if not _plain_directory(candidate.root):
                    continue
                manifest = _read_manifest(candidate.root / "manifest.json", limit=_SQLITE_MANIFEST_LIMIT) or {}
                lifecycle = manifest.get("expiry_lifecycle")
                if not _valid_lifecycle_shape(lifecycle, target) or not (
                    lifecycle.get("phase") == "ready"
                    and lifecycle.get("database_identity") == record["database_identity"]
                    and lifecycle.get("backup_name") == candidate.root.name
                    and lifecycle.get("to_revisions") == manifest.get("to_revisions")
                ):
                    continue
                completed = _lifecycle_time(lifecycle.get("migration_completed_at"))
                validated = _lifecycle_time(lifecycle.get("validated_at"))
                ready = _lifecycle_time(lifecycle.get("ready_at"))
                if not (
                    completed is not None
                    and validated is not None
                    and ready is not None
                    and completed <= validated <= ready <= current_time
                    and current_time - ready >= SQLITE_BACKUP_MAX_AGE
                ):
                    continue
                # Restored/displaced data and user-added files are not temporary
                # upgrade copies. Never remove them through the new age policy.
                required = {'manifest.json', 'vibe.sqlite'}
                if 'archive_generations' in manifest:
                    required.add('archive.sqlite')
                allowed = required | ({'vibe.sqlite-wal'} if manifest.get('copy_method') == 'filesystem_clone' else set())
                with os.scandir(candidate.root) as entries:
                    names = {entry.name for _, entry in zip(range(len(allowed) + 1), entries)}
                if not (required <= names <= allowed):
                    continue
                if candidate.root.name == proof_name and removal_failed:
                    return {"status": "deferred", "removed": removed}
                if budget == 0:
                    return {"status": "more", "removed": removed}
                budget -= 1
                logical_bytes = sum(
                    (candidate.root / name).lstat().st_size
                    for name in names
                    if name.endswith(('.sqlite', '.sqlite-wal'))
                )
                if _remove_candidate(candidate):
                    removed.append(candidate.root.name)
                    logger.info(
                        "Expired SQLite migration backup %s after 72 hours (logical bytes=%d)",
                        candidate.root.name,
                        logical_bytes,
                    )
                else:
                    removal_failed = True
    except MigrationLockTimeout:
        logger.info("SQLite backup expiry deferred: migration or restore owns the database lock")
        return {"status": "busy", "removed": []}
    return {"status": "ok" if removed else "not_due", "removed": removed}


def _set_restore_expiry_phase(db_path: Path, *, completed: bool) -> None:
    """Fence age-based deletion before inspecting either registry; record completion only after the swap."""
    lifecycle_path = _lifecycle_path(db_path)
    if not lifecycle_path.exists() and not lifecycle_path.is_symlink():
        return
    if not completed:
        record = _read_manifest(lifecycle_path) or {}
        _write_backup_metadata(lifecycle_path, {**record, "phase": "restoring"})
    root = db_path.parent / "backups"
    if root.is_symlink():
        return
    for candidate in _managed_candidates(root):
        if candidate.kind != "sqlite" or not candidate.root.is_dir():
            continue
        manifest_path = candidate.root / "manifest.json"
        manifest = _read_manifest(manifest_path) or {}
        lifecycle = manifest.get("expiry_lifecycle")
        if isinstance(lifecycle, dict) and lifecycle.get("database") == str(db_path):
            if lifecycle.get("phase") == "restored":
                continue  # A prior completed restore remains a historical fact.
            manifest["expiry_lifecycle"] = {**lifecycle, "phase": "restored" if completed else "restoring"}
            _write_backup_metadata(manifest_path, manifest)


def _duplicate_file(source: Path, destination: Path) -> None:
    """Copy `source` to `destination` without a window where only one copy exists.

    By link where the filesystem allows it, by copy where it does not.
    """

    try:
        os.link(source, destination)
    except OSError:
        logger.debug("Hard link unavailable for %s; copying it to %s instead", source, destination, exc_info=True)
        shutil.copy2(str(source), str(destination))


def _swap_live_database(db_path: Path, replacement: Path, *, into: Path) -> Path | None:
    """Put `replacement` at the live path, keeping all of what was there.

    Displacing the old generation and installing the new one are one operation
    because the invariant is one: at every instant a failure can be observed, the
    live path holds a database together with the sidecars that belong to it.
    Split across two functions, neither owns that -- the displacement ends with
    the live log already cleared and the caller has not yet renamed anything into
    place, so an interrupted install leaves a database missing its own committed
    tail, and no amount of care in either half closes a gap that exists between
    them.

    The write-ahead log and shared-memory sidecars move with the displaced
    database, and that is not tidiness: a `-wal` left behind belongs to the
    generation being displaced, and SQLite would replay it into the restored
    database and call the result recovered. Moving them under the displaced
    database's own name keeps them where SQLite will find them for it instead.

    That rule is about the name, not about the database, so it holds equally
    when there is no database to displace. Sidecars are therefore collected
    before the two paths divide, and every path out of here clears the live name
    of sidecars it did not bring with it.

    A previous displacement into this same rollback point is replaced, but only
    once the new one is whole on disk -- staged under its own name, then renamed
    over. The bound has to come from somewhere: a full copy of the database per
    rollback attempt is the growth `prune_state_backups` exists to prevent. But
    the copy being dropped is a working database an operator may still need, and
    deleting it to make room for one not yet written trades a bounded directory
    for a window in which neither generation is anywhere.

    Nothing leaves the live path until the displaced generation is whole under
    its own name, and that ordering is the whole design rather than a detail of
    it. This runs to free the live pathname for a restore that is itself the
    recovery from a failure, so its own failure has to leave the machine no worse
    than it found it: on any error the live database is still there, still with
    its own write-ahead log, and still the database it was. Every step before the
    commit therefore duplicates rather than moves -- by link where the filesystem
    allows it, by copy where it does not, which costs a transient second copy on
    a cross-filesystem layout and is the price of not having a window where the
    only copy is in flight.
    """

    sidecar_suffixes = ("-wal", "-shm")

    def sidecars_of(base: Path) -> tuple[Path, ...]:
        return tuple(base.with_name(base.name + suffix) for suffix in sidecar_suffixes)

    live_sidecars = [
        sidecar for sidecar in sidecars_of(db_path) if sidecar.is_file() and not sidecar.is_symlink()
    ]

    if not db_path.exists():
        # Nothing to displace, but the sidecars are not therefore nothing. A
        # migration that removed the database and left its log behind leaves a
        # log belonging to a generation that no longer exists anywhere, and
        # SQLite pairs a log with a database by name -- it validates the log's
        # own checksum chain, not the database it came from. Renaming the
        # rollback point in over that name hands the failed generation's tail to
        # the older database and SQLite replays it, which puts back precisely
        # what the rollback exists to remove.
        #
        # So the same rule the displacing branch enforces below applies here,
        # for the same reason and by the same call: whatever arrives under this
        # name must not inherit sidecars that are not its own. They are unlinked
        # rather than archived because a log without its database is not
        # recoverable evidence -- its pages need that database's header to mean
        # anything -- while a log kept beside a name is a log something can
        # still be paired with later.
        for orphan in live_sidecars:
            orphan.unlink(missing_ok=True)
        os.replace(replacement, db_path)
        return None

    replaced = into / REPLACED_DATABASE_NAME
    staging = into / f"{REPLACED_DATABASE_NAME}.incoming"

    for stale in (staging, *sidecars_of(staging)):
        stale.unlink(missing_ok=True)

    duplications: list[tuple[Path, Path]] = [(db_path, staging)]
    for suffix in sidecar_suffixes:
        sidecar = db_path.with_name(db_path.name + suffix)
        if sidecar in live_sidecars:
            duplications.append((sidecar, staging.with_name(staging.name + suffix)))

    for source, destination in duplications:
        _duplicate_file(source, destination)

    # The previous displacement's sidecars go first and its database last. A
    # database briefly without its write-ahead log is still that database; a
    # write-ahead log briefly without its database is a log SQLite would replay
    # into whatever arrives under that name next.
    for stale_sidecar in sidecars_of(replaced):
        stale_sidecar.unlink(missing_ok=True)
    os.replace(staging, replaced)
    try:
        for suffix in sidecar_suffixes:
            staged_sidecar = staging.with_name(staging.name + suffix)
            if staged_sidecar.exists():
                os.replace(staged_sidecar, replaced.with_name(replaced.name + suffix))
    except OSError:
        # Three files cannot be renamed atomically, so one instant is unavoidable:
        # the displaced database is committed and its write-ahead log is not. What
        # that instant holds is a complete database as of its last checkpoint --
        # readable, self-consistent, and missing only what the failed release
        # committed after it. Not torn, but quieter than it should be, so it is
        # said out loud and the log is left where it can still be recovered by
        # hand.
        #
        # Neither other ordering is available. Renaming the log in first pairs
        # generation N+1's log with generation N's database, which is the one
        # pairing SQLite will silently replay into corruption. Unlinking the
        # displaced database to keep the set whole-or-absent destroys BOTH
        # generations, because the rename above has already consumed the previous
        # displacement -- `test_no_rename_a_swap_performs_can_cost_the_live_generation`
        # fails on exactly that, which is how this comment came to be written.
        logger.warning(
            "Displaced database %s committed without its %s sidecars; it is complete only to its "
            "last checkpoint. The staged sidecars are left beside it for manual recovery.",
            replaced.name,
            ", ".join(sidecar_suffixes),
            exc_info=True,
        )
        raise

    # The displacement is made durable BEFORE the live path commits, and that
    # ordering is the same invariant as the one above, stated against power loss
    # instead of against an exception. A rename is visible to this process the
    # moment it returns and durable only once its directory is synced, so leaving
    # both syncs until after the live commit admits a crash that persists the new
    # live pathname while the directory entry naming the displaced generation is
    # still only in cache. That generation holds everything the failed release
    # committed and exists nowhere else -- the rollback point is a copy of an
    # older database, not of this one -- so losing it is the one loss this whole
    # function is built to prevent.
    for displaced in (replaced, *sidecars_of(replaced)):
        if displaced.is_file():
            _fsync_file(displaced)
    _fsync_directory(into)

    # Only now does anything leave the live path, and only the sidecars: the
    # displaced generation already holds its own copy of them, and the database
    # arriving under this name must not inherit them. The database itself stays
    # until the rename below replaces it.
    #
    # The unlinks happen inside the guard, not ahead of it. Removing the log and
    # removing the shared-memory file are two calls, so a failure of the second
    # would leave the live database at its own path with its log already gone --
    # complete only to its last checkpoint, and silently so, because the restore
    # raises and an operator reasonably reads a failed restore as "nothing moved".
    # The recovery below is the same answer for a failed unlink as for a failed
    # rename, so it covers both rather than only the one that was thought of
    # first.
    try:
        for sidecar in live_sidecars:
            sidecar.unlink(missing_ok=True)
        os.replace(replacement, db_path)
    except Exception:
        # The live generation goes back exactly as it was. Its database never
        # left this path; its log did, and the displaced copy is where it is, so
        # it is put back before the failure surfaces -- otherwise a restore that
        # failed would still have cost the machine everything that database
        # committed since its last checkpoint.
        for sidecar in live_sidecars:
            displaced_sidecar = replaced.with_name(replaced.name + sidecar.name[len(db_path.name) :])
            if not displaced_sidecar.is_file():
                continue
            try:
                _duplicate_file(displaced_sidecar, sidecar)
            except OSError:
                logger.warning("Failed to restore %s after an interrupted database swap", sidecar, exc_info=True)
        raise
    return replaced


def _record_restore_verification(backup_dir: Path, *, status: str, error: str | None = None) -> None:
    """Record physical verification on the existing backup receipt, not expiry authority.

    The lifecycle's validated/ready phases describe the upgraded application's
    state, not this copy's page integrity. Restoring already revoked those phases;
    even a successful quick_check must never re-enable their old expiry clock.
    """
    manifest_path = backup_dir / "manifest.json"
    manifest = _read_manifest(manifest_path)
    if manifest is None:
        raise OSError(f"Cannot record rollback verification: unreadable receipt {manifest_path}")
    previous = manifest.get("verification")
    if status == "incomplete" and isinstance(previous, dict) and previous.get("status") in {"passed", "failed"}:
        # A staging/access fault learned nothing about the copy. Preserve the
        # last actual check, especially known corruption, until a new check ends.
        return
    manifest["verification"] = {
        "stage": "restore", "method": "quick_check", "status": status,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        **({"error": error} if error is not None else {}),
    }
    _write_backup_metadata(manifest_path, manifest)


def _restore_refusal(backup_dir: Path, error: Exception, *, retry_same: bool = False) -> str:
    """Suggest an older copy only for a bad/missing source, never a target I/O fault."""
    message = f"Refusing SQLite rollback point {backup_dir}: restore could not complete ({error}). Live database was not swapped. "
    if retry_same:
        return message + (
            "Resolve the storage/access error and retry this same backup; this failure does not prove it corrupt. "
            "No older backup was restored."
        )
    # A missing source can itself be the restore failure. Its receipt still
    # orders the request; suggested candidates must retain their actual files.
    current = _directory_candidate(backup_dir, require_database=False)
    older = []
    if current is not None and current.kind == "sqlite" and not backup_dir.parent.is_symlink():
        for candidate in _managed_candidates(backup_dir.parent):
            if candidate.kind != "sqlite" or not candidate.root.is_dir() or candidate.written_order >= current.written_order:
                continue
            manifest = _read_manifest(candidate.root / "manifest.json") or {}
            verification = manifest.get("verification")
            if candidate.archive_unavailable or (isinstance(verification, dict) and verification.get("status") == "failed"):
                continue
            older.append(candidate)
    if older:
        candidate = max(older, key=lambda item: item.written_order)
        message += (
            f"Next older managed candidate: {candidate.root}. Its integrity and binary compatibility are not proven; "
            "stop all writers and validate it explicitly before restoring. An older restore discards newer writes. "
        )
    else:
        message += "No older eligible managed backup was found; retain the live database and backups for manual recovery. "
    return message + "No older backup was restored."


def _check_restore_boundaries(staged: Path, registry: Path) -> None:
    """Admit the staged image first, then check the damaged live file for cut evidence."""
    from storage.compatibility import CompatibilityEpochError, read_compatibility_epoch
    from storage.device_cutover import MAIN_TABLES, PHASE_KEY, PREFIX, PRIVATE_SEAL
    from storage.device_migration_target import cut_epoch, device_boundary, _descendants
    from storage.migrations import IncompatibleDatabaseRevisionError, _script_directory, alembic_config, preflight_database

    # Configure from the staged image: building a URL for the live registry
    # would run ordinary open-time admission, including on a missing file.
    cfg = alembic_config(staged)
    graph = _script_directory(cfg)
    boundary = device_boundary(graph)
    epoch = cut_epoch(boundary) if boundary is not None else None
    staged_refusal = ("This backup cannot be restored: Avibe cannot confirm that it is a database from before "
                      "its device update. No database was replaced. Keep the backup and choose one made before "
                      "that update.")
    def has_cut_evidence(db):
        tables = {row[0] for row in db.execute('SELECT name FROM sqlite_schema')}
        return (any(PREFIX + t in tables for t in MAIN_TABLES) or
                ('alembic_version' in tables and any(row[0] in _descendants(graph, boundary)
                    for row in db.execute('SELECT version_num FROM alembic_version'))) or
                ('state_meta' in tables and db.execute('SELECT 1 FROM state_meta WHERE key=?', (PHASE_KEY,)).fetchone()) or
                (read_compatibility_epoch(db) or 0) >= epoch)

    # Ordinary open preflight admits incomplete device storage. A restore must
    # independently establish that the image being installed predates the cut.
    try:
        # Stage a predecessor for the service to upgrade, not for head-model queries.
        decision = preflight_database(staged, cfg=cfg, read_only=True, application_open=False)
        if epoch is not None:
            with closing(sqlite3.connect(staged.as_uri() + '?mode=ro', uri=True)) as db:
                db.execute('BEGIN')
                if has_cut_evidence(db):
                    raise IncompatibleDatabaseRevisionError(staged_refusal)
    except (IncompatibleDatabaseRevisionError, sqlite3.DatabaseError, CompatibilityEpochError) as exc:
        raise IncompatibleDatabaseRevisionError(staged_refusal) from exc
    # The first backup of a pre-Alembic home can predate both protocols.
    unstamped = not decision.stored_revisions and decision.compatibility_epoch is None
    single_stamp = len(decision.stored_revisions) == 1 and '' not in decision.stored_revisions
    if (decision.compatible_open or not (unstamped or single_stamp)
            or (epoch is not None and (decision.compatibility_epoch or 0) >= epoch)):
        raise IncompatibleDatabaseRevisionError(staged_refusal)
    if epoch is None:
        return
    refusal = ("Avibe's device update has already begun on this computer, and from that point a database backup "
               "can no longer be restored: putting one back could bring back signed-out devices or repeat actions "
               "on a phone. No database was replaced. Keep the database, the backups and every other Avibe file "
               "as they are, and start Avibe: it finishes the update or says what to do next. If the database is "
               "damaged, send the output of vibe status and the newest log file to support@avibe.bot.")
    try:
        with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            if has_cut_evidence(db):
                raise IncompatibleDatabaseRevisionError(refusal)
    except (sqlite3.DatabaseError, CompatibilityEpochError):
        pass  # An unreadable main alone is not affirmative cut evidence.
    # A readable pre-cut main may have been put beside a surviving sealed store.
    # The two sides independently veto a single-registry restore.
    directory = registry.parent / 'mobile'
    if not directory.exists():
        return
    legacy = directory / 'mobile.sqlite3'
    if (legacy.is_dir() or os.path.lexists(directory / 'device-v1.sqlite3') or
            any(p.name.startswith('baseline-') and p.is_dir() for p in directory.iterdir())):
        raise IncompatibleDatabaseRevisionError(refusal)
    if legacy.is_file() and not legacy.is_symlink():
        try:
            with closing(sqlite3.connect(legacy.as_uri() + '?mode=ro', uri=True)) as db:
                if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (PRIVATE_SEAL,)).fetchone():
                    raise IncompatibleDatabaseRevisionError(refusal)
        except sqlite3.DatabaseError:
            pass  # Not affirmative private seal evidence; never initialize or repair it here.


def restore_sqlite_backup(backup_dir: Path, db_path: Path) -> Path | None:
    from config import paths
    from vibe import runtime

    target = db_path.expanduser().resolve()
    # The runtime's locks and process discovery belong to the selected home.
    # Resolving the entire expected path here would silently follow a linked
    # state directory or database into a different home and lock the wrong one.
    home = paths.get_vibe_remote_dir().resolve()
    if target != home / "state" / "vibe.sqlite":
        raise ValueError("Restore requires the selected Avibe home's state/vibe.sqlite. Set AVIBE_HOME to the target home.")
    with runtime.offline_maintenance():
        target.parent.mkdir(parents=True, exist_ok=True)
        with MigrationFileLock(migration_lock_path_for(target), timeout_seconds=None), session_archive.pair_lock(target):
            from storage import archive_backup

            if archive_backup.pending(target):
                from storage.db import dispose_cached_sqlite_engines

                dispose_cached_sqlite_engines(target)
                replaced = archive_backup.finish(target, backup_dir.expanduser().resolve())
                _complete_restore(target)
                return replaced
            # Do not confuse a retention hold with permission to restore.
            # A failure even to publish the verification receipt must leave the
            # previous expiry clock unable to remove the requested backup.
            _set_restore_expiry_phase(target, completed=False)
            return _restore_sqlite_backup_locked(backup_dir, target)


def _restore_sqlite_backup_locked(backup_dir: Path, db_path: Path) -> Path | None:
    """Put a rollback point back into service, destroying nothing.

    A restore is a swap, never an overwrite. The database it takes out of service
    holds whatever the version being rolled back from committed before it failed,
    and that is the only copy of that data anywhere; a restore that dropped it
    would make the recovery step the unrecoverable one. It is moved into the
    rollback point's own directory and its path is returned, for the caller to
    record where an operator will look for it.

    The rollback point itself is also left intact. Its copy is read, not moved:
    the restore's own outcome can be the bad one, and the same point has to still
    be there to reach for again.

    The replacement is copied and verified BEFORE anything about the live
    database changes. Every cheaper order ends the same way -- a rollback point
    that turns out to be unreadable, discovered after the working database is
    already gone, leaving the machine with no database rather than a failed
    rollback.

    Restoring does not grow the rollback window, so it does not prune. The
    displaced data stays here even if maintenance later evicts this rollback
    point's upgrade copy.
    """

    from storage import archive_backup

    source_db = backup_dir.expanduser().resolve() / "vibe.sqlite"
    target = db_path.expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.with_name(target.name + ".restoring")
    staged_paths = tuple(target.with_name(name + '.restoring' + suffix)
                         for name in ('vibe.sqlite', 'archive.sqlite') for suffix in (*_SQLITE_SIDECARS, ''))

    for stale in staged_paths:
        gentle_unlink.retire_for_deletion(stale)
    # Restore runs offline without the controller's background sweep thread; reclaim
    # discarded staging files before allocating a new full replacement copy.
    gentle_unlink.sweep_deleting_files(target.parent)
    check_passed = False
    try:
        with closing(sqlite3.connect(f"{source_db.as_uri()}?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(staged)) as destination:
                source.backup(destination)
                destination.execute("PRAGMA journal_mode = DELETE")
                check = destination.execute("PRAGMA quick_check").fetchone()
                if check != ("ok",):
                    raise sqlite3.DatabaseError(f"SQLite rollback point quick_check failed: {check!r}")
        Path(f"{source_db}-shm").unlink(missing_ok=True)
        archive_backup.stage(source_db, staged)
        check_passed = True
        os.chmod(staged, 0o600)
        _fsync_file(staged)
    except (sqlite3.Error, OSError) as error:
        Path(f"{source_db}-shm").unlink(missing_ok=True)
        for stale in staged_paths:
            try:
                gentle_unlink.retire_for_deletion(stale)
            except OSError:
                pass
        try:
            gentle_unlink.sweep_deleting_files(target.parent)
        except OSError:
            pass
        # SQLITE_CORRUPT/NOTADB and our non-ok check result use DatabaseError;
        # OperationalError (FULL, BUSY, CANTOPEN, IOERR) and target fsync/chmod
        # failures are not evidence against this backup. Do not hide a healthy
        # recent copy from later suggestions because staging ran out of space.
        corrupt = type(error) is sqlite3.DatabaseError or (
            isinstance(error, session_archive.ArchiveUnavailable) and error.damaged)
        status = "passed" if check_passed else ("failed" if corrupt else "incomplete")
        message = _restore_refusal(source_db.parent, error, retry_same=not corrupt and source_db.is_file())
        try:
            _record_restore_verification(source_db.parent, status=status, error=None if check_passed else str(error))
        except OSError as receipt_error:
            # The candidate is still refused if disk/receipt failure prevents
            # recording it; never hide the original failure or recovery hint.
            message += f" Could not record this verification result: {receipt_error}."
        if isinstance(error, OSError):
            raise OSError(message) from error
        raise sqlite3.DatabaseError(message) from error
    except Exception:
        for stale in staged_paths:
            stale.unlink(missing_ok=True)
        raise

    # Persist the result before the swap. If publishing it fails, do not use the
    # candidate, and do not let an earlier verification stand in for this attempt.
    from storage.browser_publication import note_restore

    try:
        # Check the image being promoted. If that image is bad, do not open
        # live SQLite at all: even a read-only open can initialize its shm.
        _check_restore_boundaries(staged, target)
        _record_restore_verification(source_db.parent, status="passed")
        note_restore(target)
    except Exception:
        for stale in staged_paths:
            stale.unlink(missing_ok=True)
        raise
    # Restore requires stopped writers. Release this process's idle reader and
    # writer handles BEFORE moving the old generation and its WAL sidecars.
    from storage.db import dispose_cached_sqlite_engines

    dispose_cached_sqlite_engines(target)
    if (os.path.lexists(target.with_name('archive.sqlite.restoring')) or
            any(os.path.lexists(target.with_name('archive.sqlite' + s)) for s in ('', *_SQLITE_SIDECARS))):
        replaced = archive_backup.swap(target, source_db.parent)
    else:
        replaced = _swap_live_database(target, staged, into=source_db.parent)
    # Only the live directory, because the swap already synced the rollback point
    # it displaced into -- it has to, in the middle of its own sequence rather
    # than after it, and a second sync out here would suggest the ordering is
    # decided in two places when the whole reason that function exists is that it
    # is decided in one.
    _fsync_directory(target.parent)
    _complete_restore(target)
    return replaced


def _complete_restore(target: Path) -> None:
    try:
        _set_restore_expiry_phase(target, completed=True)
    except OSError:
        # The swap finished durably. Its expiry hold remains conservative;
        # callers must not retry a completed swap to repair bookkeeping.
        logger.warning("Restore completed but its retention receipt was not finalized", exc_info=True)
