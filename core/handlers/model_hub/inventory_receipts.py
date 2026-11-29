"""Last complete inventory per Source and grant; not a routing configuration."""
from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
from pathlib import Path

from .async_owner import run_owned_in_thread
from .capability_evidence import identity_digest
from .events import contains_credential_material
from .identifiers import canonical_model_id
from .state_file import write_state_document


class InventoryReceipts:
    """One controller writes; any reader supplies its current committed Source.

    A generation has its own atomic file. Rewriting B cannot restore A, and an
    old write finishing after renewal cannot become evidence for its successor.
    Sequence numbers order reads within this controller, not disk completions.
    """

    def __init__(self, directory: Path):
        self.directory = directory / "hub-inventory-v1"
        self._sequence = itertools.count(1)
        self._accepted: dict[Path, int] = {}
        self._lock = asyncio.Lock()
        self._pending: set[asyncio.Task] = set()

    def ticket(self) -> int:
        return next(self._sequence)

    def _path(self, source) -> Path:
        key = hashlib.sha256(f"{source.id}:{identity_digest(source)}".encode()).hexdigest()
        return self.directory / f"{key}.json"

    def read(self, source) -> tuple[str, ...] | None:
        try:
            rows = json.loads(self._path(source).read_bytes())["ids"]
            if (not isinstance(rows, list) or any(not isinstance(mid, str) or canonical_model_id(mid) != mid
                    or contains_credential_material(mid) for mid in rows) or len(set(rows)) != len(rows)):
                return None
            return tuple(rows)
        except (KeyError, TypeError, ValueError, OSError, RecursionError):
            return None

    def accepted_ticket(self, source) -> int:
        """Latest complete observation admitted for this exact Source identity."""
        return self._accepted.get(self._path(source), 0)

    def publish(self, source, ticket: int, models) -> asyncio.Task | None:
        ids = [canonical_model_id(row.id) for row in models]
        if any(not mid or contains_credential_material(mid) for mid in ids) or len(set(ids)) != len(ids):
            return None
        path = self._path(source)
        if ticket <= self._accepted.get(path, 0):
            return None
        self._accepted[path] = ticket

        async def save():
            try:
                async with self._lock:
                    if self._accepted[path] == ticket:
                        await run_owned_in_thread(write_state_document, path, {"ids": ids})
            except OSError:
                logging.getLogger(__name__).warning("Hub inventory publication failed")

        task = asyncio.create_task(save(), name="hub-inventory-publication")
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        return task

    async def drain(self):
        if self._pending:
            await asyncio.gather(*tuple(self._pending))
