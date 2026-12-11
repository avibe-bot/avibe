"""Static asset compression, negotiation, bounded gzip caching, and ETag/304.

Serves built Web UI static files from ``ui/dist`` (and archived previous-build
chunks under ``<runtime>/ui-assets/files``) without burning CPU on per-request
``gzip.compress()`` calls:

1. Negotiates ``Accept-Encoding`` with RFC 9110 ``q``-values (including
   ``br;q=0``, ``gzip;q=0``, and ``*;q=0``).
2. Prefers build-time Brotli (``.br``) sidecars for public hashed assets when
   accepted and safely contained within the allowed static root.
3. Falls back to a bounded, thread-safe in-memory LRU cache of gzip level 6
   keyed by ``(resolved_path, mtime_ns, size)``.
4. Emits encoding-specific weak ``ETag`` headers for cacheable static files
   (never for ``no-store`` documents such as ``index.html``) and answers
   matching ``If-None-Match`` requests with ``304 Not Modified``.
5. Preserves ``HEAD`` (empty body, exact ``Content-Length`` for the selected
   encoding) and ``Range`` (uncompressed byte-range serving via ``FileResponse``).
"""

from __future__ import annotations

import gzip
import math
import os
import stat
import threading
from collections import OrderedDict
from email.utils import formatdate
from pathlib import Path

from fastapi.responses import FileResponse, JSONResponse

from vibe.ui_compat import Response

STATIC_COMPRESSIBLE_MIN_BYTES = 1024
GZIP_CACHE_MAX_ENTRIES = 64
GZIP_CACHE_MAX_BYTES = 32 * 1024 * 1024
GZIP_COMPRESS_LEVEL = 6

_COMPRESSIBLE_CONTENT_TYPE_MARKERS = (
    "javascript",
    "ecmascript",
    "text/",
    "json",
    "css",
    "svg",
    "xml",
)


def is_compressible_content_type(content_type: str | None) -> bool:
    if not content_type:
        return False
    lowered = content_type.lower()
    if "text/event-stream" in lowered:
        return False
    return any(marker in lowered for marker in _COMPRESSIBLE_CONTENT_TYPE_MARKERS)


def cache_control_has_no_store(cache_control: str | None) -> bool:
    if not cache_control:
        return False
    # Fail closed on quoted/escaped directive syntax rather than treating an
    # unparsed Cache-Control header as cacheable.
    if '"' in cache_control or "\\" in cache_control:
        return True
    return any(
        token.partition("=")[0].strip(" \t").lower() == "no-store"
        for token in cache_control.split(",")
    )


def parse_accept_encoding(header_value: str | None) -> dict[str, float]:
    """Parse an HTTP ``Accept-Encoding`` header into lowercase coding -> q-value.

    Malformed, out-of-range, or duplicate ``q`` parameters fail closed to ``0.0``.
    ``x-gzip`` is normalized to ``gzip`` before merging, and if the same coding
    appears multiple times the minimum ``q`` is retained so an explicit ``;q=0``
    cannot be overridden by a duplicate token.
    """
    if not header_value:
        return {}
    parsed: dict[str, float] = {}
    for raw_item in header_value.split(","):
        parts = [part.strip() for part in raw_item.split(";") if part.strip()]
        if not parts:
            continue
        coding = parts[0].lower()
        if coding == "x-gzip":
            coding = "gzip"
        q = 1.0
        seen_q = False
        for param in parts[1:]:
            name, sep, value = param.partition("=")
            if sep and name.strip().lower() == "q":
                if seen_q:
                    q = 0.0
                    break
                seen_q = True
                try:
                    candidate = float(value.strip())
                except ValueError:
                    q = 0.0
                else:
                    q = candidate if (math.isfinite(candidate) and 0.0 <= candidate <= 1.0) else 0.0
        if coding in parsed:
            parsed[coding] = min(parsed[coding], q)
        else:
            parsed[coding] = q
    return parsed


def accept_encoding_quality(parsed: dict[str, float], coding: str) -> float:
    key = coding.lower()
    if key == "x-gzip":
        key = "gzip"
    if key in parsed:
        return parsed[key]
    if "*" in parsed:
        return parsed["*"]
    return 0.0


def accept_encoding_allows(header_value: str | None, coding: str) -> bool:
    return accept_encoding_quality(parse_accept_encoding(header_value), coding) > 0.0


def format_static_etag(stat_result: os.stat_result, encoding: str | None) -> str:
    if encoding:
        return f'W/"{stat_result.st_mtime_ns}-{stat_result.st_size}-{encoding}"'
    return f'W/"{stat_result.st_mtime_ns}-{stat_result.st_size}"'


def _strip_weak_prefix(etag: str) -> str:
    return etag[2:] if etag.startswith("W/") else etag


def _split_if_none_match_tokens(header_value: str) -> list[str]:
    """Split a comma-separated ``If-None-Match`` header while respecting quotes."""
    tokens: list[str] = []
    current: list[str] = []
    in_quotes = False
    escaped = False
    for ch in header_value:
        if in_quotes:
            current.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quotes = False
        elif ch == '"':
            in_quotes = True
            current.append(ch)
        elif ch == ",":
            token = "".join(current).strip()
            if token:
                tokens.append(token)
            current = []
        else:
            current.append(ch)
    tail = "".join(current).strip()
    if tail:
        tokens.append(tail)
    return tokens


def if_none_match_matches(if_none_match: str | None, etag: str) -> bool:
    """Evaluate RFC 9110 Section 13.1.2 weak ``If-None-Match`` comparison."""
    if not if_none_match:
        return False
    target_opaque = _strip_weak_prefix(etag.strip())
    if len(target_opaque) < 2 or not (target_opaque.startswith('"') and target_opaque.endswith('"')):
        return False
    for token in _split_if_none_match_tokens(if_none_match):
        if token == "*":
            return True
        opaque = _strip_weak_prefix(token)
        if len(opaque) >= 2 and opaque.startswith('"') and opaque.endswith('"') and opaque == target_opaque:
            return True
    return False


def resolve_brotli_sidecar(
    resolved_path: Path,
    *,
    base_stat: os.stat_result,
    allowed_root: Path,
) -> tuple[Path, os.stat_result] | None:
    """Resolve a ``.br`` sidecar safely contained inside ``allowed_root``."""
    if resolved_path.name.lower().endswith(".br"):
        return None
    try:
        root = allowed_root.resolve()
        canonical_base = resolved_path.resolve()
    except OSError:
        return None
    if canonical_base == root or not canonical_base.is_relative_to(root):
        return None

    sidecar_candidate = canonical_base.with_name(f"{canonical_base.name}.br")
    if sidecar_candidate.is_symlink():
        return None
    try:
        sidecar_resolved = sidecar_candidate.resolve(strict=True)
    except OSError:
        return None
    if sidecar_resolved == root or not sidecar_resolved.is_relative_to(root):
        return None
    try:
        sidecar_stat = sidecar_resolved.stat()
    except OSError:
        return None
    if not stat.S_ISREG(sidecar_stat.st_mode):
        return None
    if sidecar_stat.st_size <= 0 or sidecar_stat.st_size >= base_stat.st_size:
        return None
    return sidecar_resolved, sidecar_stat


class BoundedGzipCache:
    """Thread-safe bounded LRU cache for gzip-compressed static files.

    Keyed by ``(resolved_path, mtime_ns, size)`` so rebuilt files invalidate
    automatically. Both entry count and total stored bytes are strictly capped.
    """

    def __init__(
        self,
        *,
        max_entries: int = GZIP_CACHE_MAX_ENTRIES,
        max_bytes: int = GZIP_CACHE_MAX_BYTES,
        compresslevel: int = GZIP_COMPRESS_LEVEL,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._max_bytes = max(1, int(max_bytes))
        self._compresslevel = compresslevel
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, int, int], bytes | None] = OrderedDict()
        self._total_bytes = 0

    @property
    def entry_count(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0

    def get_or_compress(self, resolved_path: Path, stat_result: os.stat_result) -> bytes | None:
        key = (str(resolved_path), stat_result.st_mtime_ns, stat_result.st_size)
        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
                return self._entries[key]

        raw = resolved_path.read_bytes()
        compressed = gzip.compress(raw, compresslevel=self._compresslevel)
        value: bytes | None = compressed if len(compressed) < len(raw) else None

        # Skip caching if the file changed while reading or exceeds the total byte cap.
        if len(raw) != stat_result.st_size:
            return value
        if value is not None and len(value) > self._max_bytes:
            return value

        value_size = len(value) if value is not None else 0
        with self._lock:
            if key in self._entries:
                self._entries.move_to_end(key)
                return self._entries[key]
            while self._entries and (
                len(self._entries) >= self._max_entries or self._total_bytes + value_size > self._max_bytes
            ):
                _, evicted = self._entries.popitem(last=False)
                if evicted is not None:
                    self._total_bytes -= len(evicted)
            self._entries[key] = value
            self._total_bytes += value_size
            return value


_DEFAULT_GZIP_CACHE = BoundedGzipCache()


class _StaticFileResponse(FileResponse):
    """``FileResponse`` with safe RFC 9110 §13.1.5 ``If-Range`` validation.

    Starlette's stock ``_should_use_range`` indexes ``self.headers["etag"]``
    directly and raises ``KeyError`` when ``ETag`` is intentionally omitted
    (such as on ``no-store`` documents).
    """

    def _should_use_range(self, http_if_range: str) -> bool:
        candidate = http_if_range.strip()
        if not candidate or candidate.startswith("W/"):
            return False
        last_modified = self.headers.get("last-modified")
        if last_modified and candidate == last_modified:
            return True
        etag = self.headers.get("etag")
        if etag and not etag.startswith("W/") and candidate == etag:
            return True
        return False


def _not_modified_response(
    *,
    etag: str,
    cache_control: str,
    last_modified: str,
    vary_accept_encoding: bool,
) -> Response:
    headers = {
        "ETag": etag,
        "Cache-Control": cache_control,
        "Last-Modified": last_modified,
    }
    if vary_accept_encoding:
        headers["Vary"] = "Accept-Encoding"
    return Response(content=b"", status_code=304, headers=headers)


def _identity_file_response(
    resolved_path: Path,
    *,
    base_stat: os.stat_result,
    content_type: str,
    cache_control: str,
    last_modified: str,
    is_no_store: bool,
    vary_accept_encoding: bool,
    if_none_match: str | None,
) -> Response:
    etag = None if is_no_store else format_static_etag(base_stat, None)
    if etag is not None and if_none_match_matches(if_none_match, etag):
        return _not_modified_response(
            etag=etag,
            cache_control=cache_control,
            last_modified=last_modified,
            vary_accept_encoding=vary_accept_encoding,
        )
    headers: dict[str, str] = {
        "Cache-Control": cache_control,
        "Last-Modified": last_modified,
    }
    if etag is not None:
        headers["ETag"] = etag
    if vary_accept_encoding:
        headers["Vary"] = "Accept-Encoding"
    response = _StaticFileResponse(
        resolved_path,
        media_type=content_type,
        stat_result=base_stat,
        headers=headers,
    )
    if is_no_store and "etag" in response.headers:
        del response.headers["etag"]
    return response


def _brotli_sidecar_response(
    sidecar_path: Path,
    *,
    sidecar_stat: os.stat_result,
    base_stat: os.stat_result,
    content_type: str,
    cache_control: str,
    last_modified: str,
    if_none_match: str | None,
) -> Response:
    etag = format_static_etag(base_stat, "br")
    if if_none_match_matches(if_none_match, etag):
        return _not_modified_response(
            etag=etag,
            cache_control=cache_control,
            last_modified=last_modified,
            vary_accept_encoding=True,
        )
    headers = {
        "Cache-Control": cache_control,
        "Content-Encoding": "br",
        "Content-Length": str(sidecar_stat.st_size),
        "ETag": etag,
        "Last-Modified": last_modified,
        "Vary": "Accept-Encoding",
    }
    response = _StaticFileResponse(
        sidecar_path,
        media_type=content_type,
        stat_result=sidecar_stat,
        headers=headers,
    )
    if "accept-ranges" in response.headers:
        del response.headers["accept-ranges"]
    return response


def _gzip_cached_response(
    compressed: bytes,
    *,
    base_stat: os.stat_result,
    content_type: str,
    cache_control: str,
    last_modified: str,
    is_no_store: bool,
    method_upper: str,
    if_none_match: str | None,
) -> Response:
    etag = None if is_no_store else format_static_etag(base_stat, "gzip")
    if etag is not None and if_none_match_matches(if_none_match, etag):
        return _not_modified_response(
            etag=etag,
            cache_control=cache_control,
            last_modified=last_modified,
            vary_accept_encoding=True,
        )
    headers: dict[str, str] = {
        "Cache-Control": cache_control,
        "Content-Encoding": "gzip",
        "Content-Length": str(len(compressed)),
        "Last-Modified": last_modified,
        "Vary": "Accept-Encoding",
    }
    if etag is not None:
        headers["ETag"] = etag
    body = b"" if method_upper == "HEAD" else compressed
    return Response(content=body, status_code=200, headers=headers, media_type=content_type)


def build_static_file_response(
    resolved_path: Path,
    *,
    content_type: str,
    cache_control: str,
    method: str,
    accept_encoding: str | None,
    if_none_match: str | None,
    range_header: str | None,
    allowed_sidecar_root: Path | None = None,
    gzip_cache: BoundedGzipCache | None = None,
) -> Response:
    """Build an HTTP response for a static Web UI file."""
    if resolved_path.name.lower().endswith(".br"):
        return JSONResponse({"error": "not_found"}, status_code=404)
    base_stat = resolved_path.stat()
    is_no_store = cache_control_has_no_store(cache_control)
    last_modified = formatdate(base_stat.st_mtime, usegmt=True)
    is_compressible = base_stat.st_size >= STATIC_COMPRESSIBLE_MIN_BYTES and is_compressible_content_type(content_type)
    method_upper = method.upper()

    # Preserve exact byte-range semantics by bypassing compression for Range requests.
    if range_header or method_upper not in {"GET", "HEAD"}:
        headers = {
            "Cache-Control": cache_control,
            "Last-Modified": last_modified,
        }
        if not is_no_store:
            headers["ETag"] = format_static_etag(base_stat, None)
        if is_compressible:
            headers["Vary"] = "Accept-Encoding"
        response = _StaticFileResponse(
            resolved_path,
            media_type=content_type,
            stat_result=base_stat,
            headers=headers,
        )
        if is_no_store and "etag" in response.headers:
            del response.headers["etag"]
        return response

    if not is_compressible:
        return _identity_file_response(
            resolved_path,
            base_stat=base_stat,
            content_type=content_type,
            cache_control=cache_control,
            last_modified=last_modified,
            is_no_store=is_no_store,
            vary_accept_encoding=False,
            if_none_match=if_none_match,
        )

    parsed_ae = parse_accept_encoding(accept_encoding)
    q_br = accept_encoding_quality(parsed_ae, "br")
    q_gzip = accept_encoding_quality(parsed_ae, "gzip")
    q_identity_explicit = parsed_ae.get("identity")

    sidecar: tuple[Path, os.stat_result] | None = None
    if q_br > 0.0 and not is_no_store and allowed_sidecar_root is not None:
        sidecar = resolve_brotli_sidecar(
            resolved_path,
            base_stat=base_stat,
            allowed_root=allowed_sidecar_root,
        )

    effective_q_br = q_br if sidecar is not None else 0.0
    if q_identity_explicit is not None and q_identity_explicit > max(effective_q_br, q_gzip):
        return _identity_file_response(
            resolved_path,
            base_stat=base_stat,
            content_type=content_type,
            cache_control=cache_control,
            last_modified=last_modified,
            is_no_store=is_no_store,
            vary_accept_encoding=True,
            if_none_match=if_none_match,
        )

    # Prefer precompressed `.br` sidecar unless the client explicitly ranked `gzip` higher.
    if sidecar is not None and q_br >= q_gzip:
        sidecar_path, sidecar_stat = sidecar
        return _brotli_sidecar_response(
            sidecar_path,
            sidecar_stat=sidecar_stat,
            base_stat=base_stat,
            content_type=content_type,
            cache_control=cache_control,
            last_modified=last_modified,
            if_none_match=if_none_match,
        )

    if q_gzip > 0.0:
        cache = _DEFAULT_GZIP_CACHE if gzip_cache is None else gzip_cache
        compressed = cache.get_or_compress(resolved_path, base_stat)
        if compressed is not None:
            return _gzip_cached_response(
                compressed,
                base_stat=base_stat,
                content_type=content_type,
                cache_control=cache_control,
                last_modified=last_modified,
                is_no_store=is_no_store,
                method_upper=method_upper,
                if_none_match=if_none_match,
            )

    if sidecar is not None:
        sidecar_path, sidecar_stat = sidecar
        return _brotli_sidecar_response(
            sidecar_path,
            sidecar_stat=sidecar_stat,
            base_stat=base_stat,
            content_type=content_type,
            cache_control=cache_control,
            last_modified=last_modified,
            if_none_match=if_none_match,
        )

    return _identity_file_response(
        resolved_path,
        base_stat=base_stat,
        content_type=content_type,
        cache_control=cache_control,
        last_modified=last_modified,
        is_no_store=is_no_store,
        vary_accept_encoding=True,
        if_none_match=if_none_match,
    )
