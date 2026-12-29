"""Private per-spawn receipts for configured ACP children. No registry row is needed to recover."""
from __future__ import annotations

import json
import logging
import math
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import psutil

from config import paths
from config.atomic_io import write_atomic
from core.process_isolation import (
    PersistedProcessIdentity, inspect_process_identity, is_valid_worker_fingerprint, process_identity_from_payload,
    reap_marked_processes, reap_orphaned_process_tree, serialize_process_identity,
)
from storage.configured_assistants import configured_id
from vibe.runtime import current_process_owns_service_instance

_log = logging.getLogger(__name__)
_NAME = re.compile(r"([0-9a-f]{32})-([0-9a-f]{64})\.json\Z")


def _private(path: Path, *, directory: bool) -> None:
    info = path.lstat()
    valid_kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not valid_kind or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("invalid_assistant_receipt_path")
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise PermissionError("invalid_assistant_receipt_permissions")


def _prior_tree_gone(identity: PersistedProcessIdentity, occupant_birth: float) -> bool:
    # Negative evidence only. Allow a minute for boot-clock drift/rounding;
    # on POSIX a recycled leader PID alone does not disprove surviving members.
    try:
        boot = psutil.boot_time()
        if math.isfinite(boot) and identity.create_time < boot - 60:
            return True
    except (OSError, psutil.Error, ValueError):
        pass
    if os.name == "nt":
        # Use the birth time from the same inspection that found the marker
        # unreadable, not a second lookup of a possibly reused PID.
        return math.isfinite(occupant_birth) and occupant_birth > identity.create_time + 2
    return False


def _record(path: Path) -> tuple[str, PersistedProcessIdentity | None] | None:
    """Read the same bounded allowlist for admission and recovery; I/O errors are not invalid data."""
    match = _NAME.fullmatch(path.name)
    if not match:
        return None
    try:
        _private(path, directory=False)
        with path.open("rb") as handle:
            raw = handle.read(1025)
        if len(raw) > 1024:
            raise ValueError
        data = json.loads(raw)
        fp = "sha256:" + match[2]
        if not isinstance(data, dict) or data.get("backend") != path.parent.name or data.get("worker_fingerprint") != fp:
            raise ValueError
        if set(data) == {"backend", "worker_fingerprint"}:
            return fp, None
        if set(data) != {"backend", "worker_fingerprint", "pid", "create_time"}:
            raise ValueError
        identity = process_identity_from_payload(data, data["pid"])
        if identity is None or identity.pid <= 0:
            raise ValueError
        return fp, identity
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError):
        # Preserve malformed evidence outside the recognized namespace. Only
        # the caller that moves it logs; neither the contents nor path are safe.
        try:
            path.rename(path.with_suffix(".invalid"))
        except OSError:
            pass
        else:
            _log.warning("Ignoring malformed configured ACP receipt")
        return None


@dataclass(frozen=True)
class LaunchReceipt:
    path: Path
    fingerprint: str

    def bind(self, identity: PersistedProcessIdentity | None) -> None:
        if identity is None or identity.worker_fingerprint != self.fingerprint:
            raise ValueError("assistant_identity_unconfirmed")
        write_atomic(self.path, json.dumps({"backend": self.path.parent.name, **serialize_process_identity(identity)}))

    def forget(self) -> None:
        self.path.unlink(missing_ok=True)


class AssistantRecoveryPending(RuntimeError):
    """Local admission refusal; never constructed from a peer-supplied message."""

    code = "assistant_recovery_pending"

    def __init__(self) -> None:
        super().__init__(self.code)


class ConfiguredChildOwner:
    """Loop-owned generation. Its single joined maintenance worker owns the scan cursor."""
    def __init__(self, root: Path):
        self.root = root
        self.generation = uuid4().hex
        self._cursor = None

    def prepare(self, backend: str, fingerprint: str) -> LaunchReceipt:
        if not current_process_owns_service_instance():
            raise RuntimeError("assistant_owner_unavailable")
        if not configured_id(backend) or not is_valid_worker_fingerprint(fingerprint):
            raise ValueError("invalid_assistant_identity")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        _private(self.root, directory=True)
        directory = self.root / backend
        directory.mkdir(mode=0o700, exist_ok=True)
        _private(directory, directory=True)
        # Only a native spawn pays for this check; never enumerate processes or
        # another backend's receipts to admit a turn. Inaccessible candidates
        # fail closed, but unrelated names and provably malformed data cannot block.
        with os.scandir(directory) as entries:
            if any(self._stale(e.name) and _record(Path(e.path)) is not None for e in entries):
                raise AssistantRecoveryPending()
        path = directory / f"{self.generation}-{fingerprint[7:]}.json"
        write_atomic(path, json.dumps({"backend": backend, "worker_fingerprint": fingerprint}))
        return LaunchReceipt(path, fingerprint)

    def _stale(self, name: str) -> bool:
        match = _NAME.fullmatch(name)
        return match is not None and match[1] != self.generation

    def _entries(self):
        _private(self.root, directory=True)
        with os.scandir(self.root) as directories:
            for directory in directories:
                yield None
                if not configured_id(directory.name):
                    continue
                try:
                    _private(Path(directory.path), directory=True)
                    with os.scandir(directory.path) as entries:
                        for entry in entries:
                            yield Path(entry.path) if self._stale(entry.name) else None
                except (OSError, ValueError):
                    continue  # Retry this directory on a later traversal; let peers progress.

    def sweep(self) -> None:
        if not current_process_owns_service_instance():
            return
        if self._cursor is None:
            self._cursor = self._entries()
        try:
            for _ in range(32):
                path = next(self._cursor)
                if path is not None:
                    self._recover(path)
                    break
        except (StopIteration, FileNotFoundError):
            self._cursor = None
        except (OSError, ValueError):
            self._cursor = None
            _log.warning("Configured ACP receipt scan deferred")

    @staticmethod
    def _recover(path: Path) -> None:
        try:
            record = _record(path)
            if record is None or not current_process_owns_service_instance():
                return
            fp, identity = record
            group = "gone"
            if identity is not None:
                group = reap_orphaned_process_tree(_log, "configured ACP", expected_identity=identity)
                # Always give a verified group (including unmarked children) the
                # first reap. Wall-clock estimates cannot contradict that proof.
                if group == "foreign":
                    # The receipt names someone else's tree, including any detached members.
                    path.unlink(missing_ok=True)
                    return
                if group == "unconfirmed":
                    occupant = inspect_process_identity(identity.pid)
                    if (occupant is not None and occupant.marker_readable is False
                            and _prior_tree_gone(identity, occupant.create_time)):
                        group = "gone"
            marked = reap_marked_processes(_log, "configured ACP", worker_fingerprint=fp)
            if group in {"gone", "reaped"} and marked in {"gone", "reaped"}:
                path.unlink(missing_ok=True)
        except (OSError, ValueError, RecursionError):
            _log.warning("Configured ACP recovery unconfirmed")


def for_controller(controller) -> ConfiguredChildOwner:
    owner = getattr(controller, "_configured_child_owner", None)
    if owner is None:
        owner = ConfiguredChildOwner(paths.get_state_dir() / "configured-acp-children")
        controller._configured_child_owner = owner
    return owner
