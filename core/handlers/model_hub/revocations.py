"""Crash-recoverable journal for engine-owned credential revocation."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast, get_args

from .state_file import write_state_document


RevocationOperation = Literal[
    "revoke_credential",
    "revoke_api_key_credential",
    "revoke_search_credential",
    "cleanup_orphaned_oauth_material",
]
_REVOCATION_OPERATIONS = frozenset(get_args(RevocationOperation))


class InvalidRevocationJournal(OSError):
    """Unreadable contents, as distinct from a filesystem failure reading them."""


def _invalid_journal() -> InvalidRevocationJournal:
    return InvalidRevocationJournal("invalid credential revocation journal")


@dataclass(frozen=True)
class PendingCredentialRevocation:
    source_id: str
    credential_ref: str
    operation: RevocationOperation = "revoke_credential"


class CredentialRevocationJournal:
    """Persist opaque credential refs until their engine cleanup succeeds."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()

    def _sync_directory(self) -> None:
        # write_atomic flushes the file. Provisional ownership also requires a
        # durable directory entry before the engine can write any secret.
        if os.name == "nt":
            return
        descriptor = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _read(self) -> list[PendingCredentialRevocation]:
        try:
            self.path.stat()
        except FileNotFoundError:
            return []  # Only absence is empty. An I/O failure checking the path is not absence.
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            raise _invalid_journal() from None
        if not isinstance(payload, list):
            raise _invalid_journal()
        entries: list[PendingCredentialRevocation] = []
        identities: set[tuple[str, str]] = set()
        for item in payload:
            if not isinstance(item, dict) or set(item) != {
                "source_id",
                "credential_ref",
                "operation",
            }:
                raise _invalid_journal()
            source_id = item["source_id"]
            credential_ref = item["credential_ref"]
            operation = item["operation"]
            if (
                not isinstance(source_id, str)
                or not source_id
                or not isinstance(credential_ref, str)
                or not credential_ref
                or not isinstance(operation, str)
                or operation not in _REVOCATION_OPERATIONS
            ):
                raise _invalid_journal()
            identity = (source_id, credential_ref)
            if identity in identities:
                raise _invalid_journal()
            identities.add(identity)
            entries.append(
                PendingCredentialRevocation(
                    source_id=source_id,
                    credential_ref=credential_ref,
                    operation=cast(RevocationOperation, operation),
                )
            )
        return entries

    def _write(self, entries: list[PendingCredentialRevocation], *, before_replace: Callable[[], None] | None = None) -> None:
        write_state_document(
            self.path,
            [
                {
                    "source_id": entry.source_id,
                    "credential_ref": entry.credential_ref,
                    "operation": entry.operation,
                }
                for entry in entries
            ],
            before_replace=before_replace,
        )

    def add(
        self,
        source_id: str,
        credential_ref: str,
        *,
        operation: RevocationOperation = "revoke_credential",
    ) -> None:
        with self._lock:
            if (
                not isinstance(source_id, str)
                or not source_id
                or not isinstance(credential_ref, str)
                or not credential_ref
                or not isinstance(operation, str)
                or operation not in _REVOCATION_OPERATIONS
            ):
                raise ValueError("invalid credential revocation entry")
            entries = self._read()
            entry = PendingCredentialRevocation(
                source_id,
                credential_ref,
                operation,
            )
            existing = next(
                (
                    pending
                    for pending in entries
                    if pending.source_id == source_id
                    and pending.credential_ref == credential_ref
                ),
                None,
            )
            if existing is not None and existing.operation != operation:
                raise ValueError("credential revocation entry has conflicting operation")
            if entry not in entries:
                entries.append(entry)
                self._write(entries)
            # Retry the fence if a previous add wrote the row but failed flush.
            self._sync_directory()

    def remove(self, source_id: str, credential_ref: str) -> None:
        with self._lock:
            entries = self._read()
            remaining = [
                entry
                for entry in entries
                if not (
                    entry.source_id == source_id
                    and entry.credential_ref == credential_ref
                )
            ]
            if len(remaining) != len(entries):
                self._write(remaining)

    def retire_import_reservations(self, committed: set[tuple[str, str]], *, cancelled: threading.Event) -> None:
        """Disarm only the finished takeover's rollback intents, never revoke an engine credential."""
        if not committed:
            return

        def check_cancelled() -> None:
            # Unpublished replacement: leave the original journal in place on owner cancellation.
            if cancelled.is_set():
                raise InterruptedError("import reservation retirement cancelled")

        with self._lock:
            entries = self._read()
            remaining = [e for e in entries if e.operation != "revoke_credential"
                         or (e.source_id, e.credential_ref) not in committed]
            if len(remaining) != len(entries):
                self._write(remaining, before_replace=check_cancelled)

    def list(self) -> list[PendingCredentialRevocation]:
        with self._lock:
            return self._read()
