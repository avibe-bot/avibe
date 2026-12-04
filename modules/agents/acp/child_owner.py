"""Private per-spawn receipts for configured ACP children. No registry row is needed to recover."""
from __future__ import annotations

import json
import logging
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from config import paths
from config.atomic_io import write_atomic
from core.process_isolation import (
    PersistedProcessIdentity, is_valid_worker_fingerprint, process_identity_from_payload,
    reap_marked_processes, reap_orphaned_process_tree, serialize_process_identity,
)
from storage.configured_assistants import configured_id
from vibe.runtime import current_process_owns_service_instance

_log = logging.getLogger(__name__)
_NAME = re.compile(r"([0-9a-f]{32})-([0-9a-f]{64})\.json\Z")


def _private(path: Path, *, directory: bool) -> None:
    info = path.lstat()
    valid_kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if (not valid_kind or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
        raise PermissionError("invalid_assistant_receipt_path")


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
        # another backend's receipts to admit a turn. Unknown records block too.
        with os.scandir(directory) as entries:
            if any(self._stale(e.name) for e in entries):
                raise RuntimeError("assistant_recovery_pending")
        path = directory / f"{self.generation}-{fingerprint[7:]}.json"
        write_atomic(path, json.dumps({"backend": backend, "worker_fingerprint": fingerprint}))
        return LaunchReceipt(path, fingerprint)

    def _stale(self, name: str) -> bool:
        return name.endswith(".json") and not name.startswith(self.generation + "-")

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
                except OSError:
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
        except OSError:
            self._cursor = None
            _log.warning("Configured ACP receipt scan deferred")

    @staticmethod
    def _recover(path: Path) -> None:
        try:
            match = _NAME.fullmatch(path.name)
            if not match:
                return
            _private(path, directory=False)
            with path.open("rb") as handle:
                raw = handle.read(1025)
            if len(raw) > 1024:
                return
            data = json.loads(raw)
            fp = "sha256:" + match[2]
            if not isinstance(data, dict) or data.get("backend") != path.parent.name or data.get("worker_fingerprint") != fp:
                return
            if not current_process_owns_service_instance():
                return
            group = "gone"
            if set(data) != {"backend", "worker_fingerprint"}:
                if set(data) != {"backend", "worker_fingerprint", "pid", "create_time"}:
                    return
                identity = process_identity_from_payload(data, data["pid"])
                if identity is None or identity.pid <= 0:
                    return
                group = reap_orphaned_process_tree(_log, "configured ACP", expected_identity=identity)
            marked = reap_marked_processes(_log, "configured ACP", worker_fingerprint=fp)
            if "unconfirmed" not in (group, marked):
                path.unlink(missing_ok=True)
        except (OSError, ValueError, RecursionError):
            _log.warning("Configured ACP recovery unconfirmed")


def for_controller(controller) -> ConfiguredChildOwner:
    owner = getattr(controller, "_configured_child_owner", None)
    if owner is None:
        owner = ConfiguredChildOwner(paths.get_state_dir() / "configured-acp-children")
        controller._configured_child_owner = owner
    return owner
