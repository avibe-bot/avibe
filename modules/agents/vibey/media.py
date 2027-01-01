"""Images in Vibey's context: immutable snapshots over ``media_objects``.

An ``ImageBlock`` names a ``media_objects`` token whose bytes never change for a
committed block (C-1, C-2 ``MediaLoader``). Every image the agent puts into its
context - an input attachment or a file ``read`` attaches - is first copied to a
content-addressed file ``<state>/agent_core/media/<sha256>.<ext>`` and registered
there, so a later edit or deletion of the original file cannot change what a
transcript replays. Loading re-checks the digest.

Historical generated images share this root. The row that names each image
registers it (``storage.agent_transcript``). A file no row
registers is left by an interruption in between; ``sweep`` removes it once it is
older than any Turn holds a save it has not committed (``vibey-hosted-tools.md``
§7.3).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import stat
import threading
import time
from pathlib import Path
from typing import Optional

from core.folder_health import read_folder
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Engine

from config.atomic_io import write_atomic
from config.json_time import utc_now_iso_z
from core.live_database_files import require_non_database_file
from core.attachment_io import attachment_bytes
from core.agent_core.ai.image_limits import LOSSLESS_WEBP_MIN_BYTES, png_upload
from core.agent_core.ai.provider import MediaUnavailable
from core.agent_core.messages import IMAGE_MIME_TYPES, ImageBlock
from storage import media_service
from storage.agent_session_rows import reserve_write_lock
from storage.models import agent_sessions, media_objects, runtime_records, state_meta

_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
#: How old a file no row registers must be before ``sweep`` removes it: longer than any Turn holds a save it has not
#: committed. A file in use is kept younger than half of it (``_store``).
SWEEP_GRACE_S = 24 * 3600.0
_STORED_NAME = re.compile(r"[0-9a-f]{64}\.(?:png|jpg|gif|webp)")
_TEMP_NAME = re.compile(
    r"\.[0-9a-f]{64}\.(?:[0-9a-f]{8}|(?:png|jpg|gif|webp)\.[A-Za-z0-9_-]+)\.tmp"
)
#: Orders a save's reuse of a file against the sweep's last look at it and its removal, in this process, the only one
#: that writes the root.
_ROOT_LOCK = threading.Lock()


class MediaSnapshots:
    """``MediaLoader`` for the provider adapters, plus the snapshot writer."""

    def __init__(self, engine: Engine, root: Path) -> None:
        self._engine = engine
        self._root = Path(root)

    # --- MediaLoader ---------------------------------------------------------

    async def load(self, media_token: str) -> tuple[bytes, str]:
        path, mime = await asyncio.to_thread(self._lookup, media_token)
        try:
            data = await attachment_bytes(path)
        except OSError as exc:
            raise MediaUnavailable(f"media {media_token} cannot be read") from exc
        if path.parent == self._root and path.stem != await asyncio.to_thread(_digest, data):
            raise MediaUnavailable(f"media {media_token} no longer matches its snapshot")
        return data, mime

    async def png_model_copy(self, token: str, raw: bytes) -> tuple[bytes, str | None] | None:
        """Resolve a new token once, on the cancellable send path, after verifying the original."""
        key = _upload_key(token)

        def lookup():
            with self._engine.connect() as conn:
                return conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == key))

        try:
            value = await asyncio.to_thread(lookup)
            if value == "null":
                try:
                    upload = await self._prepare_copy(raw)
                    value = await asyncio.to_thread(self._settle_copy, token, upload)
                except Exception:
                    # If storing the copy failed, commit ordinary fitting instead. Cancellation
                    # before the first send leaves the decision pending for the next loader.
                    value = await asyncio.to_thread(self._settle_copy, token, None)
            if not value:
                return None
            digest, size, note = json.loads(value)
            if not re.fullmatch(r"[0-9a-f]{64}", digest) or not (note is None or isinstance(note, str)):
                return None
            if type(size) is not int or size <= 0:
                return None
            data = await attachment_bytes(self._root / f"{digest}.webp", max_bytes=size)
            if await asyncio.to_thread(_digest, data) == digest:
                return data, note
        except Exception:
            pass  # optional evidence cannot lose the original
        return None

    async def _prepare_copy(self, raw: bytes):
        candidate = await asyncio.to_thread(png_upload, raw)
        if not candidate:
            return None
        encoded, note = candidate
        digest = await asyncio.to_thread(_digest, encoded)

        def store():
            path = self._store(encoded, "image/webp", digest)
            return path, media_service.prepare_reply_file(str(path), "image"), note

        return await read_folder(self._root, store)

    def _settle_copy(self, token: str, upload) -> str | None:
        """The first committed decision wins, including no copy. Never hold a writer during encoding."""
        key = _upload_key(token)
        with self._engine.begin() as conn:
            removed = conn.execute(state_meta.delete().where(state_meta.c.key == key, state_meta.c.value_json == "null"))
            if not removed.rowcount:
                return conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == key))
            if not upload:
                return None
            original = media_service.get_by_token(conn, token)
            if not original or original.get("revoked_at") or not original.get("session_id"):
                return None
            path, info, note = upload
            media_service.register(
                conn, scope_id=original["scope_id"], session_id=original["session_id"], kind="image",
                source="agent_model_copy", local_path=str(path), content_type="image/webp", prepared=info,
            )
            value = json.dumps([path.stem, info[1], note])
            conn.execute(state_meta.insert().values(key=key, value_json=value, updated_at=utc_now_iso_z()))
            return value

    def image_cut(self, scope: tuple[str, str, str], marker: list[str] | None = None) -> list[str] | None:
        """Only occurrence hashes, never paths, text, media tokens or the Source identity."""
        key = "image_cut:" + _digest(json.dumps(scope).encode())
        with self._engine.begin() as conn:
            if marker is None:
                raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == key))
                return json.loads(raw) if raw else None
            stmt = insert(state_meta).values(key=key, value_json=json.dumps(marker), updated_at=utc_now_iso_z())
            conn.execute(stmt.on_conflict_do_update(index_elements=[state_meta.c.key], set_={
                "value_json": stmt.excluded.value_json, "updated_at": stmt.excluded.updated_at,
            }))
            return marker

    def refused_images(self, identity: str, add: set[str] | None = None) -> set[str]:
        """One bounded, atomic record outside the transcript, invisible to older readers."""
        key = "vibey_refused_images"
        with self._engine.begin() as conn:
            if add:
                reserve_write_lock(conn)
            payload = conn.scalar(select(runtime_records.c.payload_json).where(runtime_records.c.id == key))
            pairs = json.loads(payload) if payload else []
            if add:
                pairs = [[source, digest] for source, digest in pairs if source != identity or digest not in add]
                pairs.extend([identity, digest] for digest in sorted(add))
                now = utc_now_iso_z()
                stmt = insert(runtime_records).values(id=key, record_type=key, record_key="v1",
                                                      payload_json=json.dumps(pairs[-512:]), created_at=now, updated_at=now)
                conn.execute(stmt.on_conflict_do_update(index_elements=[runtime_records.c.id], set_={
                    "payload_json": stmt.excluded.payload_json, "updated_at": now,
                }))
            return {digest for source, digest in pairs if source == identity}

    def _lookup(self, media_token: str) -> tuple[Path, str]:
        with self._engine.connect() as conn:
            row = media_service.get_by_token(conn, media_token)
        if row is None or row.get("revoked_at"):
            raise MediaUnavailable(f"media {media_token} is not available")
        return Path(row['local_path']), str(row.get('content_type') or '')

    # --- snapshots -----------------------------------------------------------

    async def snapshot(self, data: bytes, mime_type: str, *, session_id: str, name: Optional[str] = None) -> str:
        """Store ``data`` immutably and return its token for ``session_id``."""
        if mime_type not in IMAGE_MIME_TYPES:
            raise ValueError(f"unsupported image type: {mime_type}")
        digest = await asyncio.to_thread(_digest, data)

        def store():
            path = self._store(data, mime_type, digest)
            return path, media_service.prepare_reply_file(str(path), 'image')

        path, prepared = await read_folder(self._root, store)
        if mime_type == "image/png" and len(data) >= LOSSLESS_WEBP_MIN_BYTES:
            try:
                return await asyncio.to_thread(self._register, path, prepared, mime_type, session_id, name, pending=True)
            except Exception:
                pass  # optional metadata must not cost the original
        return await asyncio.to_thread(self._register, path, prepared, mime_type, session_id, name)

    async def snapshot_file(
        self, path: str, mime_type: str, *, session_id: str, name: Optional[str] = None
    ) -> ImageBlock:
        data = await attachment_bytes(Path(path))
        token = await self.snapshot(data, mime_type, session_id=session_id, name=name or Path(path).name)
        return ImageBlock(mime_type=mime_type, media_token=token, name=name or Path(path).name)

    def image_sink(self, session_id: str):
        """The ``read`` tool's sink: ``(bytes, mime_type, name) -> media token``."""

        async def sink(data: bytes, mime_type: str, name: str) -> str:
            return await self.snapshot(data, mime_type, session_id=session_id, name=name)

        return sink

    def _store(self, data: bytes, mime_type: str, digest: str | None = None) -> Path:
        """The content-addressed file holding ``data``. An entry already at that name is reused only while it is a
        regular file that still holds those bytes: history reads these paths directly, and their owner can change
        them. Anything else is replaced by one atomic rename, which never follows the entry it replaces, so nothing is
        repaired in place and a link's target is never touched. A reused file older than half the sweep's grace is
        made new again, under the lock the sweep removes a file under, so ``sweep`` never takes a file a save is about
        to register."""
        with _ROOT_LOCK:
            return self._store_locked(data, mime_type, digest or _digest(data))

    def _store_locked(self, data: bytes, mime_type: str, digest: str) -> Path:
        path = self._root / f"{digest}.{_EXTENSIONS[mime_type]}"
        # A refusal must not fall through to repair/replacement.
        require_non_database_file(path)
        try:
            info = os.lstat(path)
            if stat.S_ISREG(info.st_mode) and info.st_size == len(data) and path.read_bytes() == data:
                if info.st_mtime < time.time() - SWEEP_GRACE_S / 2:
                    # Windows refuses the call outright when asked not to follow links.
                    os.utime(path, follow_symlinks=os.utime not in os.supports_follow_symlinks)
                return path
        except OSError:
            pass  # missing or unreadable: written below
        write_atomic(path, data)
        return path

    # --- sweep -----------------------------------------------------------------

    def sweep(self, grace_s: float = SWEEP_GRACE_S) -> tuple[int, int]:
        """Remove each file of the root that no ``media_objects`` row registers and that is older than ``grace_s``,
        and each leftover temporary file that old; return how many files and bytes went (#2588). Run off the loop.

        Only the root's own names are considered, and only regular files: a link, a directory, or a file someone else
        put there is never touched. Check the indexed local paths first. Following a move, the same content name
        can still be registered under a different directory, even if this home never recorded its old location.
        """

        cutoff = time.time() - grace_s
        removed = freed = 0
        try:
            entries = list(os.scandir(self._root))
        except FileNotFoundError:
            return 0, 0
        registered_names: set[str] | None = None
        with self._engine.connect() as conn:
            for entry in entries:
                temporary = _TEMP_NAME.fullmatch(entry.name) is not None
                if not temporary and not _STORED_NAME.fullmatch(entry.name):
                    continue
                path = Path(entry.path)
                if self._stale(path, cutoff) is None:
                    continue
                if not temporary:
                    if media_service.is_registered_path(conn, {str(path), str(path.resolve())}):
                        continue
                    if registered_names is None:
                        # Stream the column once; retain only snapshot names in this directory. A moved
                        # registration may use the other OS's separator, and a revoked token still counts.
                        candidates = {e.name for e in entries if _STORED_NAME.fullmatch(e.name)}
                        with conn.execute(select(media_objects.c.local_path)) as rows:
                            registered_names = candidates.intersection(
                                p.replace('\\', '/').rsplit('/', 1)[-1] for p in rows.scalars() if isinstance(p, str)
                            )
                    if entry.name in registered_names:
                        continue
                # Looked at again as it goes, under the lock a save reuses a file under: one that reused it since has
                # made it new (``_store``).
                with _ROOT_LOCK:
                    size = self._stale(path, cutoff)
                    if size is None:
                        continue
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        continue
                removed, freed = removed + 1, freed + size
        return removed, freed

    @staticmethod
    def _stale(path: Path, cutoff: float) -> Optional[int]:
        """The size of ``path`` when it is a regular file last written before ``cutoff``, else None."""

        try:
            info = os.lstat(path)
        except OSError:
            return None
        return info.st_size if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff else None

    def _register(self, path: Path, prepared, mime_type: str, session_id: str, name: Optional[str], *, pending=False) -> str:
        with self._engine.begin() as conn:
            scope_id = conn.execute(
                select(agent_sessions.c.scope_id).where(agent_sessions.c.id == session_id)
            ).scalar_one_or_none()

            def bind(token: str) -> None:
                # JSON null means pending. Absence means original fit forever, including all old tokens.
                conn.execute(state_meta.insert().values(
                    key=_upload_key(token), value_json="null", updated_at=utc_now_iso_z(),
                ))

            return media_service.register(
                conn,
                scope_id=scope_id,
                session_id=session_id,
                kind="image",
                source=media_service.AGENT_CONTEXT_SOURCE,
                local_path=str(path),
                file_name=name or path.name,
                content_type=mime_type,
                prepared=prepared,
                on_create=bind if pending else None,
            )


def _upload_key(token: str) -> str:
    return "image_upload:" + _digest(token.encode())


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
