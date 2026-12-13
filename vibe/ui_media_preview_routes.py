"""Media derivative HTTP routes (WebP thumbnails and faststart video previews).

Registered into ``vibe.ui_server.app`` before the SPA catch-all. Every route
reuses ``vibe.ui_server``'s exact authorization, revocation, mobile-boundary,
symlink-TOCTOU, non-database, and inline-safe MIME checks strictly before
consulting ``If-None-Match`` or touching derivative generation.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import Request as FastAPIRequest
from fastapi.responses import Response as FastAPIResponse

from core.media_derivatives import (
    DEFAULT_THUMB_WIDTH,
    DerivativeResult,
    clamp_thumb_width,
    get_or_create_image_thumbnail,
    get_or_create_video_preview,
)
from vibe.ui_compat import jsonify, request
from vibe.ui_static_compression import _StaticFileResponse, if_none_match_matches


def _ui_server():
    from vibe import ui_server

    return ui_server


def _parse_requested_thumb_width(raw: str | None) -> int:
    if not raw:
        return DEFAULT_THUMB_WIDTH
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_THUMB_WIDTH
    return clamp_thumb_width(parsed)


def _original_etag(variant: str, canonical: str, st: os.stat_result) -> str:
    digest = hashlib.sha256(
        f"orig:{variant}:v1:{canonical}:{st.st_mtime_ns}:{st.st_size}".encode("utf-8")
    ).hexdigest()[:32]
    return f'"{digest}"'


def _derivative_filename(original_name: str, new_ext: str) -> str:
    stem = Path(original_name).stem or "media"
    return f"{stem}{new_ext}"


def _authorize_and_resolve_media(token: str) -> tuple[dict[str, Any], Path, str, os.stat_result] | None:
    """Authorize ``token`` and validate the backing file on disk.

    Mirrors ``vibe.ui_server._registered_media_response``: returns ``None`` for
    missing/unauthorized/revoked tokens, mobile-private paths, symlink-swapped
    files, live SQLite database files, and non-allowlisted active MIME types
    (such as HTML or SVG).
    """
    from core.media_types import is_inline_safe_type, resolve_media_row_type
    from core.mobile_storage_boundary import is_mobile_private_path
    from storage import media_service

    ui_server = _ui_server()
    engine = ui_server._projects_engine()
    with engine.connect() as conn:
        row = media_service.get_by_token(conn, token)
        if row and not ui_server._request_can_read_media_row(conn, token, row):
            row = None
    if not row or row.get("revoked_at"):
        return None

    stored = row["local_path"]
    if is_mobile_private_path(stored):
        return None
    try:
        candidate = Path(stored).resolve(strict=True)
    except (OSError, ValueError):
        return None
    if str(candidate) != stored or not candidate.is_file():
        return None

    try:
        ui_server.require_non_database_file(candidate)
    except OSError:
        return None

    mime_type = resolve_media_row_type(row.get("content_type"), str(candidate))
    if not is_inline_safe_type(mime_type, ui_server._INLINE_SAFE_MEDIA_TYPES):
        return None

    try:
        source_stat = candidate.stat()
    except OSError:
        return None
    return row, candidate, mime_type, source_stat


def _build_media_response(
    *,
    starlette_request: FastAPIRequest,
    variant: str,
    row: dict[str, Any],
    candidate: Path,
    mime_type: str,
    source_stat: os.stat_result,
    derivative: DerivativeResult | None,
    derivative_ext: str,
) -> FastAPIResponse:
    original_name = row.get("file_name") or candidate.name
    serve_path = candidate
    serve_mime = mime_type
    serve_stat = source_stat
    etag = _original_etag(variant, str(candidate), source_stat)
    serve_filename = original_name

    if derivative is not None:
        try:
            deriv_stat = derivative.path.stat()
        except OSError:
            deriv_stat = None
        if deriv_stat is not None and deriv_stat.st_size > 0:
            serve_path = derivative.path
            serve_mime = derivative.content_type
            serve_stat = deriv_stat
            etag = derivative.etag
            serve_filename = _derivative_filename(original_name, derivative_ext)

    base_headers = {
        "Cache-Control": "private, no-cache",
        "ETag": etag,
        "Vary": "Cookie",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }

    if if_none_match_matches(starlette_request.headers.get("if-none-match"), etag):
        return FastAPIResponse(content=b"", status_code=304, headers=base_headers)

    headers = {
        **base_headers,
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(serve_filename)}",
    }
    return _StaticFileResponse(
        serve_path,
        media_type=serve_mime,
        stat_result=serve_stat,
        headers=headers,
    )


async def media_thumb_get(token: str, starlette_request: FastAPIRequest):
    """Serve a WebP thumbnail for an authorized media token, or fall back to original."""

    async def handler():
        width = _parse_requested_thumb_width(request.args.get("w"))
        resolved = await asyncio.to_thread(_authorize_and_resolve_media, token)
        if resolved is None:
            return jsonify({"error": "not_found"}), 404
        row, candidate, mime_type, source_stat = resolved
        mime_base = mime_type.split(";", 1)[0].strip().lower()
        derivative: DerivativeResult | None = None
        if mime_base.startswith("image/"):
            derivative = await asyncio.to_thread(
                get_or_create_image_thumbnail,
                candidate,
                max_width=width,
                require_canonical=True,
            )
        return _build_media_response(
            starlette_request=starlette_request,
            variant=f"thumb:{width}",
            row=row,
            candidate=candidate,
            mime_type=mime_type,
            source_stat=source_stat,
            derivative=derivative,
            derivative_ext=".webp",
        )

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def media_preview_get(token: str, starlette_request: FastAPIRequest):
    """Serve a faststart MP4 preview for an authorized video token, or fall back to original."""

    async def handler():
        resolved = await asyncio.to_thread(_authorize_and_resolve_media, token)
        if resolved is None:
            return jsonify({"error": "not_found"}), 404
        row, candidate, mime_type, source_stat = resolved
        mime_base = mime_type.split(";", 1)[0].strip().lower()
        derivative: DerivativeResult | None = None
        if mime_base.startswith("video/"):
            derivative = await asyncio.to_thread(
                get_or_create_video_preview,
                candidate,
                require_canonical=True,
            )
        return _build_media_response(
            starlette_request=starlette_request,
            variant="preview",
            row=row,
            candidate=candidate,
            mime_type=mime_type,
            source_stat=source_stat,
            derivative=derivative,
            derivative_ext=".mp4",
        )

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


def register_media_preview_routes(app) -> None:
    app.get("/api/media/{token}/thumb", include_in_schema=False)(media_thumb_get)
    app.get("/api/media/{token}/preview", include_in_schema=False)(media_preview_get)
