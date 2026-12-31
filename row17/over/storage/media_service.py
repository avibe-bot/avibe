"""CRUD over the ``media_objects`` proxy-token table.

A single write path (:func:`register`) mints (or reuses) an opaque token for a
local file so the workbench can serve it over ``/api/media/<token>`` without
ever putting a filesystem path in the URL. Both agent-reply media (rewritten in
``core/workbench_media``) and user uploads register here, so the proxy endpoint
and the UI file card have one shape to read.
"""

from __future__ import annotations

import logging
import mimetypes
import secrets
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from sqlalchemy import and_, case, func, literal_column, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection

from config.json_time import utc_now_iso_z
import core.media_types  # noqa: F401 — registers audio/video types before guess_type
from core.live_database_files import require_non_database_file
from core.mobile_storage_boundary import is_mobile_private_path
from storage.models import media_object_references, media_objects, messages

logger = logging.getLogger(__name__)

#: The ``source`` of a file in the agent's context: an input snapshot, or a generated image a committed transcript row
#: names. The agent media sweep keeps exactly the files some row registers.
AGENT_CONTEXT_SOURCE = "agent_context"


def _new_token() -> str:
    # URL-safe, unguessable; the token IS the capability to fetch the file.
    return secrets.token_urlsafe(16)


def _record_session_reference(
    conn: Connection,
    *,
    token: str,
    session_id: Optional[str],
    created_at: Optional[str] = None,
) -> None:
    if not session_id:
        return
    conn.execute(
        sqlite_insert(media_object_references)
        .values(
            token=token,
            session_id=session_id,
            created_at=created_at or utc_now_iso_z(timespec="seconds"),
        )
        .on_conflict_do_nothing(
            index_elements=[
                media_object_references.c.token,
                media_object_references.c.session_id,
            ]
        )
    )


def _probe_image_dimensions(
    kind: str, content_type: Optional[str], local_path: str
) -> tuple[Optional[int], Optional[int]]:
    """Read an image's pixel ``(width, height)`` from its file header, or
    ``(None, None)``.

    Header-only (``imagesize``, no full decode, no pixel buffer) so it's cheap and
    safe to run inline on the upload / register path. Only attempted for images;
    any failure (unsupported format, unreadable file, library missing) degrades to
    ``(None, None)`` — the UI then falls back to measuring the image once in the
    browser, so dimensions are an optimization, never a hard dependency.
    """
    is_image = kind == "image" or (content_type or "").lower().startswith("image/")
    if not is_image:
        return None, None
    try:
        import imagesize

        width, height = imagesize.get(local_path)
        if width and height and width > 0 and height > 0:
            return int(width), int(height)
    except Exception:
        logger.debug("media_service: could not read image dimensions for %s", local_path, exc_info=True)
    return None, None


def _fingerprint(local_path):
    if is_mobile_private_path(local_path):
        raise ValueError("Private mobile storage is unavailable to media")
    require_non_database_file(local_path)
    path = Path(local_path)
    try:
        if path.is_file():
            stat = path.stat()
            return stat.st_size, stat.st_mtime_ns
    except OSError:
        pass
    return None, None


def prepare_inbound_file(local_path: str, kind: str, mime: str, *, expected=None) -> tuple:
    """Like register, keep the original path, including for existing local files."""
    size, mtime = _fingerprint(local_path)
    path = Path(local_path)
    before = path.stat(follow_symlinks=expected is None)
    if expected is not None and (before.st_dev, before.st_ino, before.st_size) != (
        expected.device, expected.inode, expected.size
    ):
        raise ValueError("Attachment no longer matches its lease")
    content_type = mime or mimetypes.guess_type(local_path)[0] or "application/octet-stream"
    dimensions = _probe_image_dimensions(kind, content_type, local_path)
    after = path.stat(follow_symlinks=expected is None)
    if (before.st_dev, before.st_ino, before.st_ctime_ns, size, mtime) != (
        after.st_dev, after.st_ino, after.st_ctime_ns, after.st_size, after.st_mtime_ns
    ):
        raise ValueError("Attachment changed during registration")
    return local_path, size, mtime, *dimensions


def prepare_reply_file(local_path, kind, *, keep_unread=False):
    """Filesystem half of registration. The proxy revalidates at open."""
    safe = str(Path(local_path).resolve())
    size, mtime = _fingerprint(safe)
    if size is None:
        if keep_unread:
            return [safe, None, None, None, None]
        raise ValueError('Not a regular file')
    mime = mimetypes.guess_type(safe)[0]
    return [safe, size, mtime, *_probe_image_dimensions(kind, mime, safe)]


def register(
    conn: Connection,
    *,
    scope_id: Optional[str],
    session_id: Optional[str],
    kind: str,
    source: str,
    local_path: str,
    file_name: Optional[str] = None,
    content_type: Optional[str] = None,
    message_id: Optional[str] = None,
    prepared=None,
    on_create: Callable[[str], None] | None = None,
) -> str:
    """Register *local_path* under a token and return it, reusing an existing
    token for the same file so its proxy URL is stable + cacheable.

    Dedup is scoped to the referencing session. A shared path referenced from
    different sessions receives separate tokens so each token retains the
    correct authorization target. ``mtime_ns`` + ``size_bytes`` is a stat-only
    change detector: a rewritten file (new size/mtime) mints a fresh token,
    busting the cache. ``content_type`` / ``file_ext`` / ``size_bytes`` are
    derived from the path when not supplied so the proxy response and UI card
    don't re-compute them. ``on_create`` may bind additional metadata inside
    the transaction only when minting, never when reusing a historical token.
    """
    path = Path(local_path)
    name = file_name or path.name
    ext = (path.suffix.lower().lstrip(".") or None)
    ctype = content_type or mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    size, mtime_ns = prepared[1:3] if prepared else _fingerprint(local_path)

    # Reuse an existing live token for the same fingerprint (stable, cacheable
    # URL). Only when both size + mtime are known — an unstattable file can't be
    # fingerprinted, so fall through to a fresh row.
    if size is not None and mtime_ns is not None:
        existing = conn.execute(
            select(media_objects.c.token).where(
                media_objects.c.local_path == str(local_path),
                media_objects.c.size_bytes == size,
                media_objects.c.mtime_ns == mtime_ns,
                media_objects.c.scope_id == scope_id,
                media_objects.c.session_id == session_id,
                media_objects.c.revoked_at.is_(None),
            )
        ).scalar()
        if existing:
            _record_session_reference(
                conn,
                token=str(existing),
                session_id=session_id,
            )
            return existing

    # Read image dimensions only for a freshly-minted row (a dedup hit above
    # already carries them) so the UI can reserve the image's box before it loads.
    width_px, height_px = prepared[3:] if prepared else _probe_image_dimensions(kind, ctype, str(local_path))

    token = _new_token()
    created_at = utc_now_iso_z(timespec="seconds")
    conn.execute(
        media_objects.insert().values(
            token=token,
            scope_id=scope_id,
            session_id=session_id,
            message_id=message_id,
            kind=kind,
            source=source,
            local_path=str(local_path),
            file_name=name,
            content_type=ctype,
            file_ext=ext,
            size_bytes=size,
            mtime_ns=mtime_ns,
            width_px=width_px,
            height_px=height_px,
            created_at=created_at,
            expires_at=None,
            revoked_at=None,
        )
    )
    _record_session_reference(
        conn,
        token=token,
        session_id=session_id,
        created_at=created_at,
    )
    if on_create is not None:
        on_create(token)
    return token


def is_registered_path(conn: Connection, local_paths: Iterable[str]) -> bool:
    """Whether any row, live or revoked, registers one of ``local_paths``: one lookup on the ``local_path`` prefix of
    ``ix_media_objects_dedup``."""

    paths = list(local_paths)
    return bool(paths) and conn.execute(
        select(media_objects.c.token).where(media_objects.c.local_path.in_(paths)).limit(1)
    ).first() is not None


def get_by_token(conn: Connection, token: str) -> Optional[dict[str, Any]]:
    """Return the media row for *token* as a plain dict, or ``None``."""
    if not token:
        return None
    row = conn.execute(select(media_objects).where(media_objects.c.token == token)).mappings().first()
    if not row:
        return None
    result = dict(row)
    # Older agent replies stored the Markdown label as file_name. Resolve the
    # actual name on read so existing links work without rewriting saved state.
    if result["source"] == "agent_reply":
        result["file_name"] = Path(result["local_path"]).name
    return result


def is_closed(row: Mapping[str, Any]) -> bool:
    """No reader gets this file by its link any more. The Agent's own memory asks ``revoked_at`` alone."""
    return bool(row.get("revoked_at") or row.get("expires_at"))


def open_links(conn: Connection, session_id: str, tokens: Iterable[str]) -> None:
    """What a new message of this chat shows is open, also where ``close_links`` closed it before."""
    conn.execute(media_objects.update().where(
        media_objects.c.token.in_(list(tokens)), media_objects.c.session_id == session_id, media_objects.c.expires_at.is_not(None),
    ).values(expires_at=None))


#: Rows of a chat that are looked at for another message with the same file.
_LOOKED_AT = 1000


def close_links(conn: Connection, session_id: str, tokens: Iterable[str]) -> None:
    """Close what a message showed that was taken back (Product, 2026-12-28). The file on the disk stays.

    One file has one link in a chat, so it stays open where another message shows it too, and where more rows than are
    looked at stand since it was made: then it was made for an earlier one. A link of another chat is never touched, nor
    that of a file a person gave: his message may still wait, or stand in his box.
    """
    from storage import context_visibility
    from storage.messages_service import TRANSCRIPT_TYPES
    from storage.shown_words import shown_files

    m = messages.c
    for token in tokens:
        row = get_by_token(conn, token)
        if (not row or is_closed(row) or row["source"] not in ("agent_reply", AGENT_CONTEXT_SOURCE)
                or referenced_session_ids(conn, token) != [session_id]):
            continue
        with context_visibility.scope(conn, session_id) as mask:  # A message before which he went back shows nothing.
            # The unary plus keeps to the index by type: a long Turn has thousands of other rows.
            names_it = and_(func.instr(m.content_text, token) > 0, *context_visibility.visible(mask, messages))
            since = conn.execute(select(case((names_it, m.content_text))).where(
                m.session_id == session_id, literal_column("+messages.platform") == "avibe", m.type.in_(TRANSCRIPT_TYPES),
                m.created_at >= row["created_at"][:19]).limit(_LOOKED_AT + 1)).scalars().all()
        if len(since) <= _LOOKED_AT and not any(token in shown_files(text) for text in since if text):
            conn.execute(media_objects.update().where(media_objects.c.token == token).values(
                expires_at=utc_now_iso_z(timespec="seconds")))


def referenced_session_ids(conn: Connection, token: str) -> list[str]:
    """Return sessions that contain a trusted reference to *token*."""

    if not token:
        return []
    return [
        str(session_id)
        for session_id in conn.execute(
            select(media_object_references.c.session_id)
            .where(media_object_references.c.token == token)
            .order_by(media_object_references.c.session_id)
        ).scalars()
    ]


def is_referenced_by_session(conn: Connection, token: str, session_id: str) -> bool:
    if not token or not session_id:
        return False
    return (
        conn.execute(
            select(media_object_references.c.token)
            .where(
                media_object_references.c.token == token,
                media_object_references.c.session_id == session_id,
            )
            .limit(1)
        ).scalar_one_or_none()
        is not None
    )


def get_live_user_upload_by_path(
    conn: Connection,
    *,
    session_id: str,
    local_path: str,
) -> Optional[dict[str, Any]]:
    """Return an existing idempotent browser upload for this session/path."""
    row = conn.execute(
        select(media_objects).where(
            media_objects.c.session_id == session_id,
            media_objects.c.source == "user_upload",
            media_objects.c.local_path == local_path,
            media_objects.c.revoked_at.is_(None),
        )
    ).mappings().first()
    return dict(row) if row else None
