"""One-time browser origin clearing on an active managed Avibe address.

When a managed hostname (``<prefix>-app.avibe.bot``) passes to a new holder
after the 30-day hold, a browser that previously visited the former holder may
still hold cached pages, storage, or a Service Worker under that origin. Every
active Avibe therefore sends ``Clear-Site-Data: "cache", "storage"`` once per
browser on its first top-level document navigation unless that browser already
proves it knows *this* Avibe (by marker cookie or any valid credential of this
instance), and stamps a host-only marker cookie keyed to this instance.

Second belt: for ``Service-Worker: script`` update fetches outside
``/push-sw.js`` where this Avibe has nothing to serve at that path (``404``, or
an unauthenticated ``401``/``302`` under ``/show/`` from an unknown browser),
return a minimal self-unregistering worker so leftover Show Page workers are
evicted even if they intercepted the navigation or the browser ignores
``Clear-Site-Data``. Real Show Page workers served by this Avibe pass untouched.

Fail-open invariant: nothing in this hook may ever turn a served response into
an error or block the ASGI event loop.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import unquote

from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from vibe import instance_address

logger = logging.getLogger(__name__)

# One switch for everybody. Enabled by default when merged.
ENABLED: bool = True

ORIGIN_MARKER_COOKIE = "__Host-avibe_origin"
ORIGIN_MARKER_MAX_AGE_SECONDS = 400 * 24 * 60 * 60
_MARKER_PREFIX = "v1."

# Never ``"cookies"`` and never ``"*"``: either would clear cookies for the
# whole registered domain (avibe.bot and sibling *.avibe.bot instances) and
# would also wipe OAuth/marker cookies set on the same response.
CLEAR_SITE_DATA = '"cache", "storage"'

# Minimal replacement worker for unknown/missing non-/push-sw.js worker paths.
UNREGISTER_WORKER = (
    b"self.addEventListener('install',function(){self.skipWaiting()});"
    b"self.addEventListener('activate',function(event){"
    b"event.waitUntil(self.registration.unregister())});"
)

_NON_NAV_PREFIXES = ("/api/", "/assets/", "/_show-runtime/", "/.well-known/")
_NON_NAV_EXACT = frozenset({"/api", "/assets", "/push-sw.js", "/health", "/status", "/ready"})
_CALLBACK_EXACT = frozenset({"/auth/callback", "/auth/show-identity/callback", "/remote/claim/callback"})
_CALLBACK_PREFIXES = ("/remote/claim/",)
_PUBLIC_SHOW_SHARE_RE = re.compile(r"\A/p/([^/]+)(?:/|\Z)")
_PROOF_VALUE_RE = re.compile(r"\A[A-Za-z0-9_-]{43}\Z")
_MAX_COOKIE_HEADER_BYTES = 32 * 1024

Action = Literal["skip", "known_marked", "known_stamp", "clear"]


@dataclass(frozen=True)
class Evaluation:
    action: Action
    marker: str | None = None


def marker_value(signing_secret: str, instance_id: str, active_host: str) -> str:
    """Deterministic keyed marker bound to this pairing secret, instance ID, and host."""
    digest = hmac.digest(
        signing_secret.encode("utf-8"),
        f"origin-clear:v1:{instance_id}:{active_host}".encode("utf-8"),
        "sha256",
    )
    encoded = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return f"{_MARKER_PREFIX}{encoded}"


def marker_cookie_header(value: str) -> bytes:
    """Host-only ``__Host-`` cookie that survives ``Clear-Site-Data: "cache", "storage"``."""
    return (
        f"{ORIGIN_MARKER_COOKIE}={value}; Path=/; "
        f"Max-Age={ORIGIN_MARKER_MAX_AGE_SECONDS}; HttpOnly; Secure; SameSite=Lax"
    ).encode("ascii")


def _parse_cookies(cookie_header: str) -> dict[str, str]:
    """Lenient cookie splitter so one malformed foreign cookie never hides valid ones."""
    if not cookie_header or len(cookie_header) > _MAX_COOKIE_HEADER_BYTES:
        return {}
    parsed: dict[str, str] = {}
    for part in cookie_header.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name and name not in parsed:
            parsed[name] = value.strip().strip('"')
    return parsed


def is_top_level_navigation(method: str, path: str, headers: dict[bytes, str]) -> bool:
    """True only for top-level document GET navigations outside callbacks/claim returns."""
    if method != "GET":
        return False
    if path in _CALLBACK_EXACT or any(path.startswith(prefix) for prefix in _CALLBACK_PREFIXES):
        return False
    mode = headers.get(b"sec-fetch-mode", "").strip().lower()
    dest = headers.get(b"sec-fetch-dest", "").strip().lower()
    if mode or dest:
        return mode == "navigate" and dest == "document"
    # Fallback when Fetch Metadata is absent (older browsers / WebViews).
    if path in _NON_NAV_EXACT or any(path.startswith(prefix) for prefix in _NON_NAV_PREFIXES):
        return False
    if path == "/auth/login":
        return True
    accept = headers.get(b"accept", "").lower()
    return "text/html" in accept


def is_non_push_worker_script(method: str, path: str, headers: dict[bytes, str]) -> bool:
    """True for ``Service-Worker: script`` fetches on any path other than ``/push-sw.js``."""
    return (
        method == "GET"
        and path != "/push-sw.js"
        and headers.get(b"service-worker", "").strip().lower() == "script"
    )


def _public_share_id(path: str) -> str | None:
    match = _PUBLIC_SHOW_SHARE_RE.match(path)
    if not match:
        return None
    raw = unquote(match.group(1))
    return raw or None


def _has_known_db_credential(config: Any, cloud: Any, cookies: dict[str, str]) -> bool | None:
    """Check DB-backed device credentials (device proof, remembered device).

    Returns ``True`` if any credential proves this browser knows this Avibe,
    ``False`` if none matched, or ``None`` if storage is unavailable/migrating
    (caller must fail open without clearing).
    """
    from storage import device_proofs, known_devices
    from storage.db import get_cached_sqlite_engine
    from storage.models import remote_known_devices as known
    from vibe import remote_access, runtime

    proof_cookie = cookies.get(device_proofs.COOKIE)
    device_cookie = cookies.get("__Host-vibe_oauth_device")
    has_proof_candidate = bool(proof_cookie and _PROOF_VALUE_RE.fullmatch(proof_cookie) and cloud.session_secret)
    has_device_candidate = bool(device_cookie)
    if not has_proof_candidate and not has_device_candidate:
        return False
    if runtime.database_migration_in_progress():
        return None

    binding = remote_access.device_binding(config)
    if not binding:
        return None
    now = int(time.time())
    try:
        with get_cached_sqlite_engine(read_only=True, binding_read=True).connect() as conn:
            if has_proof_candidate and proof_cookie:
                try:
                    row = conn.exec_driver_sql(
                        "SELECT binding, last_used_at, revoked_at "
                        "FROM remote_device_proofs WHERE digest=?",
                        (device_proofs._digest(cloud.session_secret, proof_cookie),),
                    ).first()
                    if (
                        row is not None
                        and row.binding == binding
                        and row.revoked_at is None
                        and row.last_used_at > now - device_proofs.LIFETIME
                    ):
                        return True
                except (OperationalError, sqlite3.OperationalError) as exc:
                    if "no such table" not in str(exc).lower():
                        raise
            if has_device_candidate and device_cookie:
                try:
                    browser = known_devices.browser_hash(device_cookie)
                    rows = conn.execute(
                        select(known).where(known.c.binding == binding, known.c.browser == browser)
                    ).mappings().all()
                    if any(known_devices.still_known(conn, row, now) for row in rows):
                        return True
                except (OperationalError, sqlite3.OperationalError) as exc:
                    if "no such table" not in str(exc).lower():
                        raise
    except Exception:
        logger.warning("first-visit origin clear DB credential check unavailable; skipping clear", exc_info=True)
        return None
    return False


def _knows_this_instance(config: Any, cloud: Any, active_host: str, path: str, cookies: dict[str, str]) -> bool | None:
    """Whether any valid credential on this request proves this browser knows *this* Avibe.

    Returns ``True`` (known), ``False`` (unknown -> clear), or ``None`` (uncertain -> skip).
    Covers every cookie-bearing principal on an active managed address:
    1. ``__Host-vibe_remote_session`` (Web UI, iOS/Android/Desktop WebViews, Direct road)
    2. ``__Secure-vibe_show_guest_<hash>`` (limited Show Page guest on ``/p/<share_id>/...``)
    3. ``__Host-avibe_device_proof`` (quiet device proof)
    4. ``__Host-vibe_oauth_device`` (remembered device in ``remote_known_devices``)
    """
    from vibe import remote_access, show_identity

    raw_session = cookies.get(remote_access.SESSION_COOKIE_NAME)
    if raw_session:
        # Cryptographic verification against *this* instance's session_verifiers + instance_id
        # (allow_revoked=True avoids SQLite lock dependency; no former holder can forge this HMAC).
        if remote_access.parse_session_identity(config, raw_session, allow_revoked=True) is not None:
            return True

    share_id = _public_share_id(path)
    if share_id:
        try:
            guest_cookie_name = show_identity.show_guest_cookie_name(share_id)
            raw_guest = cookies.get(guest_cookie_name)
            if raw_guest:
                show_identity.read_show_guest_lease(
                    config,
                    raw_guest,
                    request_host=active_host,
                    expected_share_id=share_id,
                )
                return True
        except Exception:
            pass

    return _has_known_db_credential(config, cloud, cookies)


def evaluate_managed_request(raw_host: str, path: str, cookie_header: str) -> Evaluation:
    """Decide whether a qualifying request on an active managed host needs clearing or stamping."""
    if not ENABLED:
        return Evaluation("skip")
    host = instance_address.normalize_host(raw_host)
    if not instance_address.is_managed_name(host):
        return Evaluation("skip")
    binding = instance_address.current_binding()
    if binding is None or not binding.paired or binding.active_host != host:
        return Evaluation("skip")

    from core.services import settings as settings_service
    from vibe.system_secrets import resolve_remote_access

    config = settings_service.load_config()
    cloud, status = resolve_remote_access(config)
    if status.error or not cloud.enabled or not cloud.instance_id or not cloud.signing_secret:
        return Evaluation("skip")
    if cloud.instance_id != binding.instance_id:
        return Evaluation("skip")

    expected = marker_value(cloud.signing_secret, cloud.instance_id, host)
    cookies = _parse_cookies(cookie_header)
    presented = cookies.get(ORIGIN_MARKER_COOKIE)
    if presented and hmac.compare_digest(presented, expected):
        return Evaluation("known_marked", expected)

    known = _knows_this_instance(config, cloud, host, path, cookies)
    if known is None:
        return Evaluation("skip")
    if known:
        return Evaluation("known_stamp", expected)
    return Evaluation("clear", expected)


def _set_cookie_names(headers: list[tuple[bytes, bytes]]) -> set[str]:
    names: set[str] = set()
    for raw_key, raw_value in headers:
        if raw_key.lower() != b"set-cookie":
            continue
        name = raw_value.decode("latin-1").split("=", 1)[0].strip()
        if name:
            names.add(name)
    return names


def _with_origin_headers(
    message: dict[str, Any],
    evaluation: Evaluation,
    *,
    path: str = "/",
    cookie_header: str = "",
) -> dict[str, Any]:
    """Attach Clear-Site-Data, foreign-cookie expirations, and/or marker Set-Cookie."""
    status = int(message.get("status", 200))
    if status >= 500 or not evaluation.marker:
        return message
    if evaluation.action not in {"clear", "known_stamp"}:
        return message

    headers = list(message.get("headers") or ())
    if evaluation.action == "clear":
        from vibe import instance_address_responses

        protected = _set_cookie_names(headers)
        protected.add(ORIGIN_MARKER_COOKIE)
        headers = [(k, v) for k, v in headers if k.lower() != b"clear-site-data"]
        headers.append((b"clear-site-data", CLEAR_SITE_DATA.encode("ascii")))
        # Expire every fixed Avibe cookie and every cookie the request itself carried
        # (reusing instance_address_responses.expiring_cookies), never touching any
        # cookie freshly issued by this response or our marker cookie.
        expiring = instance_address_responses.expiring_cookies(path, cookie_header)
        expired_names: set[str] = set()
        for expired in expiring:
            name = expired.split("=", 1)[0].strip()
            if name and name not in protected:
                headers.append((b"set-cookie", expired.encode("ascii")))
                expired_names.add(name)
        if "__Host-avibe_device_proof" not in protected and "__Host-avibe_device_proof" not in expired_names:
            headers.append(
                (
                    b"set-cookie",
                    f"__Host-avibe_device_proof=; Path=/; {instance_address_responses._EXPIRED}".encode("ascii"),
                )
            )
    # Prevent any shared proxy/cache from storing a response carrying Set-Cookie or Clear-Site-Data.
    headers = [(k, v) for k, v in headers if k.lower() != b"cache-control"]
    headers.append((b"cache-control", b"no-store"))
    headers.append((b"set-cookie", marker_cookie_header(evaluation.marker)))
    return {**message, "headers": headers}


class FirstVisitOriginClearMiddleware:
    """One-time Clear-Site-Data on first top-level navigation to an active managed host,
    plus a narrowed self-unregistering worker for missing non-``/push-sw.js`` worker scripts.
    """

    def __init__(self, asgi_app: Any) -> None:
        self.app = asgi_app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if not ENABLED or scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        # Fail-open evaluation: ONLY this hook's own work runs inside ``try``.
        # Never call ``self.app(...)`` inside this block so downstream exceptions
        # propagate normally and a request is never executed twice.
        path = "/"
        cookie_header = ""
        worker_check = False
        evaluation: Evaluation = Evaluation("skip")
        try:
            method = scope.get("method") or ""
            if method == "GET":
                raw_headers = scope.get("headers") or ()
                host = ""
                headers_map: dict[bytes, str] = {}
                cookie_parts: list[str] = []
                for raw_key, raw_value in raw_headers:
                    key = raw_key.lower()
                    if key == b"host" and not host:
                        host = raw_value.decode("latin-1")
                    elif key == b"cookie":
                        cookie_parts.append(raw_value.decode("latin-1"))
                    elif key in {b"sec-fetch-mode", b"sec-fetch-dest", b"accept", b"service-worker"} and key not in headers_map:
                        headers_map[key] = raw_value.decode("latin-1")

                if instance_address.is_managed_name(instance_address.normalize_host(host)):
                    path = scope.get("path") or "/"
                    worker_check = is_non_push_worker_script(method, path, headers_map)
                    nav_check = (not worker_check) and is_top_level_navigation(method, path, headers_map)
                    if worker_check or nav_check:
                        cookie_header = "; ".join(cookie_parts)
                        evaluation = await asyncio.to_thread(evaluate_managed_request, host, path, cookie_header)
        except Exception:
            logger.warning("first-visit origin clear check failed; serving response untouched", exc_info=True)
            evaluation = Evaluation("skip")

        if evaluation.action == "skip":
            await self.app(scope, receive, send)
            return

        if worker_check:
            await self._handle_worker_script(scope, receive, send, path, cookie_header, evaluation)
            return

        if evaluation.action == "known_marked":
            await self.app(scope, receive, send)
            return

        async def wrapped_send(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                try:
                    message = _with_origin_headers(
                        message,
                        evaluation,
                        path=path,
                        cookie_header=cookie_header,
                    )
                except Exception:
                    logger.warning(
                        "first-visit origin clear header attachment failed; serving response untouched",
                        exc_info=True,
                    )
            await send(message)

        await self.app(scope, receive, wrapped_send)

    async def _handle_worker_script(
        self,
        scope: Any,
        receive: Any,
        send: Any,
        path: str,
        cookie_header: str,
        evaluation: Evaluation,
    ) -> None:
        """Replace only missing (404) or unauthenticated /show/ worker scripts; real Show Page workers pass untouched."""
        replaced = False

        async def intercept_send(message: dict[str, Any]) -> None:
            nonlocal replaced
            msg_type = message.get("type")
            if msg_type == "http.response.start":
                status = int(message.get("status", 200))
                if status == 404 or (
                    path.startswith("/show/")
                    and status in {302, 401}
                    and evaluation.action == "clear"
                ):
                    replaced = True
                    return
                await send(message)
                return
            if replaced and msg_type == "http.response.body":
                return
            await send(message)

        await self.app(scope, receive, intercept_send)
        if not replaced:
            return

        headers: list[tuple[bytes, bytes]] = [
            (b"content-type", b"text/javascript; charset=utf-8"),
            (b"cache-control", b"no-store"),
            (b"x-content-type-options", b"nosniff"),
        ]
        if evaluation.action == "clear":
            headers.append((b"clear-site-data", CLEAR_SITE_DATA.encode("ascii")))
            if cookie_header:
                from vibe import instance_address_responses

                for expired in instance_address_responses.expiring_cookies(path, cookie_header):
                    name = expired.split("=", 1)[0].strip()
                    if name and name != ORIGIN_MARKER_COOKIE:
                        headers.append((b"set-cookie", expired.encode("ascii")))
        if evaluation.action in {"clear", "known_stamp"} and evaluation.marker:
            headers.append((b"set-cookie", marker_cookie_header(evaluation.marker)))
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": UNREGISTER_WORKER})
