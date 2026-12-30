"""Media derivative HTTP routes (WebP thumbnails and faststart video previews).

Registered into ``vibe.ui_server.app`` before the SPA catch-all. Every route
reuses ``vibe.ui_server``'s exact authorization, revocation, mobile-boundary,
symlink-TOCTOU, non-database, and inline-safe MIME checks strictly before
consulting ``If-None-Match`` or touching derivative generation.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import hashlib
import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import Request as FastAPIRequest
from fastapi.responses import Response as FastAPIResponse

from core.folder_health import FolderTimeout, allow_processing_time
from core.media_derivatives import (
    DEFAULT_THUMB_WIDTH,
    DerivativeResult,
    UnsafeMediaSourceError,
    clamp_thumb_width,
    get_or_create_image_thumbnail,
    get_or_warm_video_preview,
    pin_and_stat_derivative,
    should_redirect_cold_video_preview,
)
from vibe.ui_compat import jsonify, request
from vibe.ui_file_pool import MediaFileResponse, generate_media, media_step
from vibe.ui_static_compression import if_none_match_matches


def _ui_server():
    from vibe import ui_server

    return ui_server


class _PinnedMediaFileResponse(MediaFileResponse):
    """A media response that holds an eviction pin until delivery finishes."""

    def __init__(
        self,
        *args: Any,
        on_release: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._on_release = on_release

    def _release_pin(self) -> None:
        callback = self._on_release
        self._on_release = None
        if callback is not None:
            callback()

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._release_pin()

    def __del__(self) -> None:
        self._release_pin()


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


def _revalidate_canonical_source(stored: str) -> tuple[Path, os.stat_result] | None:
    """Re-verify that ``stored`` still resolves to the exact canonical non-database file."""
    from core.mobile_storage_boundary import is_mobile_private_path

    if is_mobile_private_path(stored):
        return None
    try:
        candidate = Path(stored).resolve(strict=True)
    except (OSError, ValueError):
        return None
    if str(candidate) != stored or not candidate.is_file():
        return None
    try:
        _ui_server().require_non_database_file(candidate)
        source_stat = candidate.stat()
    except OSError:
        return None
    return candidate, source_stat


async def _authorize_and_resolve_media(token: str) -> tuple[dict[str, Any], Path, str, os.stat_result] | None:
    """Authorize ``token`` and validate the backing file on disk.

    Mirrors ``vibe.ui_server._registered_media_response``: returns ``None`` for
    letter-attachment tokens (never decoded on this computer), missing/
    unauthorized/revoked tokens, mobile-private paths, symlink-swapped files,
    live SQLite database files, and non-allowlisted active MIME types (such as
    HTML or SVG).
    """
    # A letter's files (``letter_…``) come from strangers outside this instance
    # and must never be decoded on this computer.
    if token.startswith("letter_"):
        return None
    from core.media_types import is_inline_safe_type, resolve_media_row_type
    ui_server = _ui_server()
    row = await asyncio.to_thread(ui_server._authorized_media_row, token)
    if not row:
        return None

    validated = await media_step(row['local_path'], _revalidate_canonical_source, row['local_path'])
    if validated is None:
        return None
    candidate, source_stat = validated

    mime_type = resolve_media_row_type(row.get("content_type"), str(candidate))
    if not is_inline_safe_type(mime_type, ui_server._INLINE_SAFE_MEDIA_TYPES):
        return None
    return row, candidate, mime_type, source_stat


def _prepare_served_target(
    *,
    variant: str,
    row: dict[str, Any],
    candidate: Path,
    mime_type: str,
    derivative: DerivativeResult | None,
    derivative_ext: str,
) -> tuple[Path, str, os.stat_result, str, str, Callable[[], None] | None] | None:
    """Resolve and pin the final file to serve, failing closed on unsafe fallback sources."""
    original_name = row.get("file_name") or candidate.name
    if derivative is not None:
        pinned = pin_and_stat_derivative(derivative.path)
        if pinned is not None:
            deriv_stat, release_pin = pinned
            return (
                derivative.path,
                derivative.content_type,
                deriv_stat,
                derivative.etag,
                _derivative_filename(original_name, derivative_ext),
                release_pin,
            )

    # Re-validate canonical path before falling back to the original file so any
    # symlink swap or deletion during async derivative generation fails closed.
    revalidated = _revalidate_canonical_source(row["local_path"])
    if revalidated is None:
        return None
    fresh_candidate, fresh_stat = revalidated
    return (
        fresh_candidate,
        mime_type,
        fresh_stat,
        _original_etag(variant, str(fresh_candidate), fresh_stat),
        original_name,
        None,
    )


def _release_abandoned_target(target):
    if target is not None and target[-1] is not None:
        target[-1]()  # Response construction never took ownership of the eviction pin.


def _build_media_response(
    *,
    starlette_request: FastAPIRequest,
    serve_path: Path,
    serve_mime: str,
    serve_stat: os.stat_result,
    etag: str,
    serve_filename: str,
    release_pin: Callable[[], None] | None,
) -> FastAPIResponse:
    base_headers = {
        "Cache-Control": "private, no-cache",
        "ETag": etag,
        "Vary": "Cookie",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }

    if if_none_match_matches(starlette_request.headers.get("if-none-match"), etag):
        if release_pin is not None:
            release_pin()
        return FastAPIResponse(content=b"", status_code=304, headers=base_headers)

    headers = {
        **base_headers,
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(serve_filename)}",
    }
    try:
        return _PinnedMediaFileResponse(
            serve_path,
            media_type=serve_mime,
            stat_result=serve_stat,
            headers=headers,
            on_release=release_pin,
        )
    except Exception:
        if release_pin is not None:
            release_pin()
        raise


async def media_thumb_get(token: str, starlette_request: FastAPIRequest):
    """Serve a WebP thumbnail for an authorized media token, or fall back to original."""

    async def handler():
        width = _parse_requested_thumb_width(request.args.get("w"))
        resolved = await _authorize_and_resolve_media(token)
        if resolved is None:
            return jsonify({"error": "not_found"}), 404
        row, candidate, mime_type, _source_stat = resolved
        mime_base = mime_type.split(";", 1)[0].strip().lower()
        derivative: DerivativeResult | None = None
        if mime_base.startswith("image/"):
            try:
                derivative = await generate_media(
                    get_or_create_image_thumbnail,
                    candidate,
                    max_width=width,
                    require_canonical=True,
                    # As for video, wait briefly for an existing warmup, not for
                    # the whole encode; a miss falls back to the checked original.
                    lock_timeout=1.5,
                    # Cached thumbnails never open the source. On a miss keep the
                    # short deadline until Pillow has actually read its header.
                    on_image_open=lambda: allow_processing_time(30),
                )
            except (UnsafeMediaSourceError, FolderTimeout):
                return jsonify({"error": "not_found"}), 404
        prepared = await media_step(
            candidate, _prepare_served_target,
            abandon=_release_abandoned_target,
            variant=f"thumb:{width}",
            row=row,
            candidate=candidate,
            mime_type=mime_type,
            derivative=derivative,
            derivative_ext=".webp",
        )
        if prepared is None:
            return jsonify({"error": "not_found"}), 404
        serve_path, serve_mime, serve_stat, etag, serve_filename, release_pin = prepared
        return _build_media_response(
            starlette_request=starlette_request,
            serve_path=serve_path,
            serve_mime=serve_mime,
            serve_stat=serve_stat,
            etag=etag,
            serve_filename=serve_filename,
            release_pin=release_pin,
        )

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


async def media_preview_get(token: str, starlette_request: FastAPIRequest):
    """Serve a faststart MP4 preview for an authorized video token, or fall back to original."""

    async def handler():
        resolved = await _authorize_and_resolve_media(token)
        if resolved is None:
            return jsonify({"error": "not_found"}), 404
        row, candidate, mime_type, _source_stat = resolved
        mime_base = mime_type.split(";", 1)[0].strip().lower()
        derivative: DerivativeResult | None = None
        if mime_base.startswith("video/"):
            try:
                derivative = await generate_media(
                    get_or_warm_video_preview,
                    candidate,
                    require_canonical=True,
                )
            except (UnsafeMediaSourceError, FolderTimeout):
                return jsonify({"error": "not_found"}), 404
            if derivative is None:
                try:
                    redirect_cold = await media_step(
                        candidate, should_redirect_cold_video_preview,
                        candidate,
                        require_canonical=True,
                    )
                except UnsafeMediaSourceError:
                    return jsonify({"error": "not_found"}), 404
                if redirect_cold:
                    revalidated = await media_step(
                        candidate, _revalidate_canonical_source,
                        row["local_path"],
                    )
                    if revalidated is None:
                        return jsonify({"error": "not_found"}), 404
                    return FastAPIResponse(
                        content=b"",
                        status_code=307,
                        headers={
                            "Location": f"/api/media/{quote(token, safe='')}",
                            "Cache-Control": "private, no-store",
                            "Vary": "Cookie",
                            "X-Content-Type-Options": "nosniff",
                            "Referrer-Policy": "no-referrer",
                        },
                    )
        prepared = await media_step(
            candidate, _prepare_served_target,
            abandon=_release_abandoned_target,
            variant="preview",
            row=row,
            candidate=candidate,
            mime_type=mime_type,
            derivative=derivative,
            derivative_ext=".mp4",
        )
        if prepared is None:
            return jsonify({"error": "not_found"}), 404
        serve_path, serve_mime, serve_stat, etag, serve_filename, release_pin = prepared
        return _build_media_response(
            starlette_request=starlette_request,
            serve_path=serve_path,
            serve_mime=serve_mime,
            serve_stat=serve_stat,
            etag=etag,
            serve_filename=serve_filename,
            release_pin=release_pin,
        )

    return await _ui_server()._dispatch_native_ui_request(starlette_request, handler)


def register_media_preview_routes(app) -> None:
    app.get("/api/media/{token}/thumb", include_in_schema=False)(media_thumb_get)
    app.get("/api/media/{token}/preview", include_in_schema=False)(media_preview_get)
