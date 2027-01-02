"""Fixed-label digest identifying one Avibe home for browser-side pending-work binding (H3).

The served SPA document carries ``<meta name="avibe-home-mark" content="...">``
as an early-veto mark so a browser can recognize that a stored boot record or
cached snapshot belongs to another Avibe before painting anything. It is NEVER
proof of the current person and NEVER permission to send: outgoing pending work
still requires a live ``GET /api/session`` with ``authorization_state="current"``
whose ``home_mark`` and ``author_id`` match the work's own stored pair.

The same digest travels in ``X-Avibe-Origin-Instance`` alongside
``X-Avibe-Origin-Principal`` so the server can reject mismatched work before
parsing its body.
"""

from __future__ import annotations

import base64
import hashlib
import re

LOCAL_HOME_MARK = "local"
HOME_MARK_PREFIX = "hm1."
HOME_MARK_META_NAME = "avibe-home-mark"
ORIGIN_INSTANCE_HEADER = "X-Avibe-Origin-Instance"
ORIGIN_PRINCIPAL_HEADER = "X-Avibe-Origin-Principal"

_HASH_DOMAIN_PREFIX = b"avibe:home-mark:v1:"
_HEAD_CLOSE_RE = re.compile(rb"</head>", re.IGNORECASE)
_HEAD_OPEN_RE = re.compile(rb"<head(?:\s[^>]*)?>", re.IGNORECASE)
_EXISTING_META_RE = re.compile(
    rb"<meta\s+name=[\"']avibe-home-mark[\"'][^>]*>",
    re.IGNORECASE,
)


def home_mark_for_instance_id(instance_id: str | None) -> str | None:
    """Return the fixed-label SHA-256 digest of ``instance_id``, or ``None`` if absent."""
    if not isinstance(instance_id, str):
        return None
    cleaned = instance_id.strip()
    if not cleaned:
        return None
    digest = hashlib.sha256(_HASH_DOMAIN_PREFIX + cleaned.encode("utf-8")).digest()
    encoded = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return f"{HOME_MARK_PREFIX}{encoded}"


def inject_home_mark_meta(html_bytes: bytes, mark: str | None) -> bytes:
    """Embed ``<meta name="avibe-home-mark" content="...">`` into an HTML document.

    No inline script is added so the document's Content-Security-Policy stays
    unchanged. If ``mark`` is empty/``None``, ``html_bytes`` is returned untouched
    (the browser falls back to "know nothing, show nothing, send nothing").
    """
    if not mark or not isinstance(mark, str):
        return html_bytes
    safe = mark.strip()
    if not safe or any(ch in safe for ch in ('"', "'", "<", ">", "&", "\r", "\n")):
        return html_bytes
    tag = f'<meta name="{HOME_MARK_META_NAME}" content="{safe}">'.encode("ascii")
    if _EXISTING_META_RE.search(html_bytes):
        return _EXISTING_META_RE.sub(tag, html_bytes, count=1)
    if _HEAD_CLOSE_RE.search(html_bytes):
        return _HEAD_CLOSE_RE.sub(tag + b"</head>", html_bytes, count=1)
    match = _HEAD_OPEN_RE.search(html_bytes)
    if match:
        return html_bytes[: match.end()] + tag + html_bytes[match.end() :]
    return tag + html_bytes
