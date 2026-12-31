import base64
import asyncio
import errno
import contextvars
import functools
import gzip
import hashlib
import hmac
import html
import inspect
import ipaddress
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import weakref
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
from enum import Enum
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, Mapping
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlparse, urlsplit, urlunsplit

import psutil
from fastapi import Request as FastAPIRequest, WebSocket, WebSocketDisconnect
from fastapi.responses import Response as FastAPIResponse
from fastapi.exception_handlers import http_exception_handler
from starlette.datastructures import MutableHeaders, UploadFile as StarletteUploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect, HTTPConnection
from starlette.routing import Match
from starlette.websockets import WebSocketState

from vibe.ui_compat import (
    CompatApp,
    Response,
    TEST_REMOTE_ADDR_HEADER,
    g,
    is_json_content_type,
    jsonify,
    redirect,
    request,
    send_file as send_file,  # Re-exported for ui_agents_bots_routes.
)

from config import paths
from config.atomic_io import read_snapshot
from core.blocking import run_blocking
from core.folder_health import FolderTimeout, read_folder
from core.json_response import JSONResponse, event_chunk
from core.services.settings import load_config_or_default as _default_config_reader
from config.v2_config import V2Config
from vibe.system_secrets import resolve_remote_access
from core.read_attribution import requested_read_stats, track_read_op
from core.live_database_files import require_non_database_file
from core.computer_use import (
    ComputerUseStatus,
    desktop_computer_use_shell_is_live,
    effective_computer_use_status,
)
from core.show_pages import (
    SHOW_CLI_EVENT_TOKEN_HEADER,
    SHOW_EVENT_WRITE_TOKEN_COOKIE,
    SHOW_EVENT_WRITE_TOKEN_HEADER,
    SHOW_PAGE_ICON_MAX_UPLOAD_BYTES,
    VISIBILITY_LIMITED,
    VISIBILITY_OFFLINE,
    VISIBILITY_PRIVATE,
    VISIBILITY_PUBLIC,
    ShowPage,
    show_cli_event_token,
    show_event_write_token,
    show_public_event_write_token,
)
from vibe.mail_ring import MailRing, PATH as MAIL_RING_PATH
from vibe.reaction_teller import ReactionTeller
from core.show_session_events import (
    HUMAN_EVENT_TYPES,
    ShowSessionEventError,
    localized_show_event_error,
    show_event_payload_session_mismatch,
    show_event_requests_dispatch,
)
from core.terminal_service import TERMINAL_SUPPORTED, TerminalService, TerminalServiceError, sanitize_session_id
from modules.agents.catalog import (
    AGENT_BACKENDS,
    NATIVE_CLI_BACKENDS,
    display_name_for_backend,
)
from vibe import direct_path_use, ui_liveness
from vibe.direct_ingress import DIRECT_INGRESS_SCOPE_KEY
from vibe.ui_surface_routes import is_surface_websocket, refuse_nonlocal_surface, register_surface_routes
from vibe import declared_proxy, local_origin, ui_network_access
from vibe.network_position import BindingState, binding_state, position_snapshot
from vibe.setup_network_stream import serve_setup_connection
from vibe.http_request_diagnostics import RequestCounterMiddleware, RequestCounters
from core import binding_notice, browser_channel_runtime, device_channel_release
from vibe.ui_mobile_routes import register_mobile_routes
from vibe.ui_assistant_routes import register_assistant_routes
from vibe.ui_connection_routes import register_connection_routes
from vibe.ui_file_pool import MediaFileResponse, media_step
from vibe.ui_files_routes import register_files_routes
from vibe.ui_harness_routes import (
    _HARNESS_READ_READY_INODES,
    _HARNESS_READ_READY_LOCK,
    _harness_store,
    register_harness_routes,
)
from vibe.ui_model_hub_routes import _model_hub_service, register_model_hub_routes
from vibe.ui_workspace_routes import (
    _ProjectNoFolder,
    _require_project_editor_for_skill_mutation,
    _resolve_project_dir,
    register_workspace_routes,
)
from vibe.ui_agents_bots_routes import register_agents_bots_routes
from vibe.ui_asr_routes import register_asr_routes
from vibe.ui_read_aloud_routes import register_read_aloud_routes
from vibe.ui_chat_open_routes import register_chat_open_routes
from vibe.ui_media_preview_routes import register_media_preview_routes
from vibe.ui_backend_routes import register_backend_routes
from vibe.ui_web_push_routes import (
    _default_storage_online_job,
    _dock_error_response,
    _get_storage_slim_status,
    _invalidate_storage_slim_cache_locked,
    _live_activity_http,
    _local_push_registration_state,
    _scan_storage_slim_snapshot,
    drain_storage_slimming_on_shutdown,
    register_web_push_routes,
)
from vibe.i18n import get_supported_languages, t
from vibe.log_tail import read_log_tail
from vibe.logging_config import (
    APPLICATION_LOG_BACKUP_COUNT,
    APPLICATION_LOG_FORMAT,
    APPLICATION_LOG_MAX_BYTES,
    RedactingFormatter,
    application_log_paths,
)
from vibe.runtime import get_ui_dist_path, get_working_dir
from vibe.service_logging import (
    ServiceFileHandler,
    ServiceStreamHandler,
    configure_service_logging,
    shutdown_service_logging,
)
from vibe import (
    desktop_claim_admission,
    instance_address,
    instance_address_responses,
    service_claim_binding,
    ui_asset_archive,
    ui_static_compression,
)
from storage import message_quotes, message_reactions
from storage.project_access_service import can_read_partner_topic, manages
from storage.agent_session_rows import TOPIC_NOT_RUNNABLE, is_bot_session_id, is_partner_topic
from storage.rooms import TOPIC_INPUT, heard_id, place, queue_of, room_of, shown_id
from storage.delivery_states import ADMITTED_DELIVERY_STATES, ENQUEUED_SUBMISSION_STATES
from vibe.authorization import INSTANCE_SCOPED_REFETCH_EVENTS

if TYPE_CHECKING:
    from core.show_runtime import ShowRuntimeUnavailableError
    from vibe.runtime import DesktopRuntimeClaimRefused

logger = logging.getLogger(__name__)

_ROTATED_LOG_SOURCES = frozenset({"service", "ui"})
_UI_LOG_FILENAME = "vibe_ui.log"


def _configure_ui_logging(level: str = "INFO") -> None:
    """Use the service logging contract without sharing its rotating file.

    The UI and controller are independent processes. Sharing a
    ``RotatingFileHandler`` path would let their unsynchronized rotations race,
    so the UI gets the same bounded handler, format, and configured level on its
    own log file while retaining stderr output for crash diagnostics.
    """

    log_level = getattr(logging, level.upper())
    log_path = paths.get_logs_dir() / _UI_LOG_FILENAME
    log_path.parent.mkdir(parents=True, exist_ok=True)

    def build_handlers() -> list[logging.Handler]:
        stderr_handler = ServiceStreamHandler(sys.stderr)
        # Preserve the pre-existing UI stderr contract: warnings and above
        # carry crashes/tracebacks to the runtime sink; lower-level telemetry
        # is persisted in the rotating UI log without flooding stderr.
        stderr_handler.setLevel(logging.WARNING)
        return [
            ServiceFileHandler(
                log_path,
                maxBytes=APPLICATION_LOG_MAX_BYTES,
                backupCount=APPLICATION_LOG_BACKUP_COUNT,
            ),
            stderr_handler,
        ]

    configure_service_logging(
        build_handlers,
        log_level,
        RedactingFormatter(APPLICATION_LOG_FORMAT),
    )


def _desktop_host_platform() -> str:
    if sys.platform == "darwin":
        return "macos"
    if os.name == "nt":
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    return "unknown"


def _desktop_computer_use_supported() -> bool:
    return desktop_computer_use_shell_is_live()


def _desktop_control_profile(host: str) -> tuple[str, str] | None:
    from core.computer_use import (
        COMPUTER_USE_DESKTOP_PROFILE, COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256,
        COMPUTER_USE_WINDOWS_DESKTOP_PROFILE, COMPUTER_USE_WINDOWS_DESKTOP_SNAPSHOT_SHA256,
        COMPUTER_USE_WINDOWS_SCHEMA_VERSION, windows_computer_use_supported,
    )

    if host == "macos":
        return COMPUTER_USE_DESKTOP_PROFILE, COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256
    if host == "windows":
        if COMPUTER_USE_WINDOWS_SCHEMA_VERSION != 1 or (os.name == "nt" and not windows_computer_use_supported()):
            return None
        return COMPUTER_USE_WINDOWS_DESKTOP_PROFILE, COMPUTER_USE_WINDOWS_DESKTOP_SNAPSHOT_SHA256
    return None


async def _desktop_control_setting_supported() -> bool:
    """Compatibility predicate for callers that only need a boolean."""

    profile = _desktop_control_profile(_desktop_host_platform())
    if profile is None:
        return False
    if not await asyncio.to_thread(_desktop_computer_use_supported):
        return False
    from vibe import internal_client

    try:
        capabilities = await internal_client.desktop_capabilities()
    except (internal_client.InternalServerTimeout, internal_client.InternalServerUnavailable):
        return False
    return capabilities.get("computer_use_desktop_profile") == profile[0]


async def _desktop_control_setting_availability() -> dict[str, Any]:
    """Describe whether the full-desktop switch can be enabled on this host."""

    host = _desktop_host_platform()
    profile = _desktop_control_profile(host)
    if profile is None:
        return {
            "supported": False,
            "available": False,
            "reason": "unsupported_host",
        }
    if not await asyncio.to_thread(_desktop_computer_use_supported):
        return {
            "supported": True,
            "available": False,
            "reason": "desktop_runtime_unavailable",
        }

    from vibe import internal_client

    try:
        capabilities = await internal_client.desktop_capabilities()
    except (internal_client.InternalServerTimeout, internal_client.InternalServerUnavailable):
        return {
            "supported": True,
            "available": False,
            "reason": "controller_unavailable",
        }
    if capabilities.get("computer_use_desktop_profile") != profile[0]:
        return {
            "supported": True,
            "available": False,
            "reason": "desktop_profile_unavailable",
        }

    # A live shell can still be waiting for the two macOS grants that make
    # desktop observation safe. Keep the row visible so the user can see the
    # reason, but do not allow the switch to be enabled until the grants exist.
    from core.computer_use import effective_computer_use_status

    status = await asyncio.to_thread(effective_computer_use_status)
    if host == "macos" and status.status == "needs_permission":
        return {
            "supported": True,
            "available": False,
            "reason": status.reason or "permission_required",
        }
    if status.status != "ready":
        reason = status.reason or "desktop_runtime_unavailable"
        if status.status == "off" and reason in {"never_enabled", "toggle_off"}:
            reason = "computer_use_off"
        elif reason in {"shell_not_running", "daemon_unreachable"}:
            reason = "desktop_runtime_unavailable"
        elif reason in {"state_unverified", "invalid_state_file", "snapshot_invalid"}:
            reason = "computer_use_state_unverified"
        if host == "windows":
            if reason in {"lock_unverified", "pipe_unverified", "token_unverified"}:
                reason = "computer_use_state_unverified"
            elif reason not in {
                "computer_use_off", "desktop_runtime_unavailable", "desktop_profile_unavailable",
                "controller_unavailable", "computer_use_state_unverified", "session_locked",
            }:
                reason = "unavailable"
        return {
            "supported": True,
            "available": False,
            "reason": reason,
        }
    if status.state is None or status.state.tool_snapshot.sha256 != profile[1]:
        return {
            "supported": True,
            "available": False,
            "reason": "desktop_profile_unavailable",
        }
    return {
        "supported": True,
        "available": True,
        "reason": None,
    }


class _ShowEventDispatchOutcome(str, Enum):
    ACCEPTED = "accepted"
    IN_FLIGHT = "in_flight"
    FAILED = "failed"


# Python's mimetypes map omits .webmanifest; register it so the PWA manifest is
# served as a type browsers accept (an octet-stream manifest is rejected).
mimetypes.add_type("application/manifest+json", ".webmanifest")

_API_CACHE_DEFAULT = "private, no-store"


class _UIApp(CompatApp):
    """Backstop for middleware denials and framework errors that bypass after_request."""

    mail_ring: MailRing | None = None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == MAIL_RING_PATH:
            ring = self.mail_ring
            if ring is not None and await ring.accept(scope):
                # The end of a chunked body may still be on its way, so nothing else may follow on this connection.
                await send({"type": "http.response.start", "status": 204, "headers": [(b"connection", b"close")]})
                await send({"type": "http.response.body", "body": b""})
                return
        if scope["type"] == "websocket":
            from vibe.ui_browser_channel_routes import refuse_upgrade

            if await refuse_nonlocal_surface(scope, receive, send):
                return
            if refuse_upgrade(scope):
                await send({"type": "websocket.close", "code": 1008})
                return
        if device_channel_release.SHIPS_V1:
            from vibe.ui_device_channel_routes import guard_workbench_document
            send = guard_workbench_document(scope, send)
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            return await super().__call__(scope, receive, send)

        async def send_with_cache_policy(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).setdefault("Cache-Control", _API_CACHE_DEFAULT)
            await send(message)

        await super().__call__(scope, receive, send_with_cache_policy)


app = _UIApp(title="avibe UI", docs_url=None, redoc_url=None, openapi_url=None)
if device_channel_release.SHIPS_V1:
    from vibe.ui_device_channel_routes import register_device_channel_routes
    register_device_channel_routes(app)

register_surface_routes(app)


def _register_browser_routes(ui_app):
    if not device_channel_release.SHIPS_V1:
        return
    routes = ui_app.router.routes
    start = len(routes)
    if device_channel_release.browser_account_channel_enabled():
        from vibe.ui_browser_account_channel import register_browser_account_channel

        register_browser_account_channel(ui_app)
    elif device_channel_release.SHIPS_BROWSER_CONNECTION:
        from vibe.ui_browser_channel_routes import register_browser_channel_routes

        register_browser_channel_routes(ui_app)
    # These routes are selected at process start, after module import and the
    # SPA fallback registration. Put them ahead of that catch-all.
    fallback = next((i for i, route in enumerate(routes[:start]) if getattr(route, "path", None) == "/{path:path}"), start)
    browser_routes = routes[start:]
    del routes[start:]
    routes[fallback:fallback] = browser_routes


register_mobile_routes(app)
register_connection_routes(app)
register_assistant_routes(app)
register_model_hub_routes(app)
register_workspace_routes(app)
register_files_routes(app)
register_harness_routes(app)
register_backend_routes(app)
register_agents_bots_routes(app)
register_web_push_routes(app)
register_asr_routes(app)
register_read_aloud_routes(app)
register_chat_open_routes(app)
register_media_preview_routes(app)


@app.exception_handler(StarletteHTTPException)
async def unknown_api_exception(request: FastAPIRequest, exc: StarletteHTTPException):
    """The SPA catch-all must not turn an absent API into method-not-allowed."""
    if exc.status_code == 405 and request.url.path.startswith("/api/"):
        known_path = any(
            getattr(route, "path", None) != "/{path:path}"
            and route.matches(request.scope)[0] != Match.NONE
            for route in app.routes
        )
        if not known_path:
            return FastAPIResponse(content='{"error":"not_found"}', status_code=404, media_type="application/json")
    return await http_exception_handler(request, exc)

# Global server instance for graceful shutdown on reload
_server = None
_MODEL_HUB_SERVICE = None
SLOW_API_REQUEST_MS = float(os.environ.get("VIBE_UI_SLOW_API_MS", "2000"))
SHOW_RUNTIME_SLOW_REQUEST_MS = float(os.environ.get("VIBE_SHOW_RUNTIME_SLOW_REQUEST_MS", "1000"))
_SHOW_RUNTIME_REQUEST_HEADER_ALLOWLIST = {
    "accept",
    "accept-language",
    "cache-control",
    "content-type",
    "if-modified-since",
    "if-none-match",
    "last-event-id",
    "pragma",
    "range",
    "user-agent",
    SHOW_EVENT_WRITE_TOKEN_HEADER.lower(),
}


def _show_runtime_forwarded_headers(headers: Mapping[str, str]) -> dict[str, str]:
    from core.show_runtime import SHOW_RUNTIME_CONTEXT_HEADER, SHOW_RUNTIME_PROTOCOL_HEADER

    blocked = {SHOW_RUNTIME_PROTOCOL_HEADER.lower(), SHOW_RUNTIME_CONTEXT_HEADER.lower()}
    return {
        key: value
        for key, value in headers.items()
        if key.lower() in _SHOW_RUNTIME_REQUEST_HEADER_ALLOWLIST and key.lower() not in blocked
    }


_SHOW_RUNTIME_RESPONSE_HEADER_ALLOWLIST = {
    "accept-ranges",
    "cache-control",
    "content-disposition",
    "content-language",
    "content-range",
    "content-type",
    "etag",
    "expires",
    "last-modified",
    "location",
    "sourcemap",
    "vary",
    "x-avibe-render-cache",
    "x-sourcemap",
}
_SHOW_RUNTIME_MODULE_SCRIPT_RE = re.compile(
    r"<script\b(?=[^>]*\btype\s*=\s*['\"]module['\"])[^>]*>",
    re.IGNORECASE,
)
_SHOW_SYSTEM_ENTRY_MANIFEST = "__show/manifest.webmanifest"
_SHOW_SYSTEM_ENTRY_ICON = "__show/icon"

_SHOW_RUNTIME_IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
_SHOW_PAGE_ASSET_SUFFIXES = frozenset(
    {
        ".avif",
        ".br",
        ".cjs",
        ".css",
        ".eot",
        ".gif",
        ".gz",
        ".ico",
        ".jpeg",
        ".jpg",
        ".js",
        ".json",
        ".jsx",
        ".map",
        ".mjs",
        ".mp3",
        ".mp4",
        ".ogg",
        ".otf",
        ".pdf",
        ".png",
        ".svg",
        ".ts",
        ".tsx",
        ".ttf",
        ".wasm",
        ".wav",
        ".webm",
        ".webmanifest",
        ".webp",
        ".woff",
        ".woff2",
        ".xml",
        ".zip",
    }
)
# Shared, content-hashed vendor bundle. The runtime serves this at a
# session-independent path (`/_show-runtime/vendor/<hash>/<file>`) and injects the
# matching `<script type="importmap">` + vendor CSS `<link>` into every Show Page it
# serves, so the avibe proxy only has to forward this prefix verbatim (never under a
# per-session base) and mark 2xx responses immutable.
_SHOW_RUNTIME_VENDOR_PREFIX = "/_show-runtime/vendor"
# HMR-neutralizing shims for the public `/p/` surface. Anonymous viewers must not open
# a live Vite HMR websocket or run React Fast Refresh, so the runtime's `@vite/client`
# and `@react-refresh` references are rewritten to these inert modules. Independent of
# the vendor bundle; the version only busts the shim cache when the shim source changes.
_SHOW_RUNTIME_PUBLIC_SHIM_VERSION = "v1"
_SHOW_RUNTIME_PUBLIC_CLIENT_SHIM_PATH = f"/_show-runtime/client-shim-{_SHOW_RUNTIME_PUBLIC_SHIM_VERSION}.js"
_SHOW_RUNTIME_PUBLIC_REACT_REFRESH_SHIM_PATH = (
    f"/_show-runtime/react-refresh-shim-{_SHOW_RUNTIME_PUBLIC_SHIM_VERSION}.js"
)
_SHOW_RUNTIME_COMPRESSIBLE_MIN_BYTES = 1024
TERMINAL_ENABLED_ENV = "VIBE_UI_ENABLE_TERMINAL"
TERMINAL_IDLE_TIMEOUT_ENV = "VIBE_UI_TERMINAL_IDLE_TIMEOUT_SECONDS"
TERMINAL_MAX_SESSIONS_ENV = "VIBE_UI_TERMINAL_MAX_SESSIONS"
_AUTHORIZATION_LOGIN_REQUIRED_WEBSOCKET_CLOSE_CODE = 4401
_AUTHORIZATION_REVOKED_WEBSOCKET_CLOSE_CODE = 4403
_AUTHORIZATION_UNAVAILABLE_WEBSOCKET_CLOSE_CODE = 4503
_AUTHORIZATION_CHANGED_WEBSOCKET_CLOSE_CODE = 1012
_AUTHORIZATION_REVISION_RECHECK_SECONDS = 1.0
# How often ``GET /api/events`` proves the stream is alive. It doubles as the
# proxy keep-alive -- Cloudflare Tunnel's default idle is well below 100s, and
# mid-tier proxies are happier still with something this short.
WORKBENCH_EVENT_HEARTBEAT_INTERVAL_S = 15.0
_TRUE_BOOL_STRINGS = {"1", "true", "yes", "on"}

STRUCTURED_LOG_PATTERN = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s+-\s+([\w.]+)\s+-\s+(\w+)\s+-\s+(.*)$")
LEVEL_HINT_PATTERN = re.compile(r"\b(DEBUG|INFO|WARNING|ERROR|CRITICAL)\b")
TRACEBACK_EXCEPTION_PATTERN = re.compile(
    r"^[A-Za-z_][\w.]*(?:Error|Exception|Warning|Exit|Interrupt|Failure|Fault|Group)(?:[:(]|$)"
)
CSRF_COOKIE_NAME = "vibe_csrf_token"
CSRF_HEADER_NAME = "X-Vibe-CSRF-Token"
# One packaged pin is imported by the UI and read here; no environment override.
_VAULT_SANDBOX_RELEASE = json.loads((Path(__file__).parent / "data" / "vault_sandbox_release.json").read_text(encoding="utf-8"))
VAULT_SANDBOX_ORIGIN = _VAULT_SANDBOX_RELEASE["sandboxOrigin"]
if VAULT_SANDBOX_ORIGIN != "https://sandbox.avibe.bot" or not re.fullmatch(r"[a-f0-9]{64}", _VAULT_SANDBOX_RELEASE["buildHash"]):
    raise RuntimeError("Invalid packaged Vault sandbox release pin")
VAULT_SANDBOX_FRAME_SOURCE = f"{VAULT_SANDBOX_ORIGIN}/v/{_VAULT_SANDBOX_RELEASE['buildHash']}/"
# WebAuthn is delegated to the cross-origin sandbox iframe via Permissions-Policy. Chrome only
# honors the delegation when the allowlist includes `self`: an origin-only allowlist
# (`("origin")`, no self) does NOT reach the cross-origin child — verified empirically against
# the sandbox iframe's DevTools "Allowed Features". So get + create both include self.
#
# Accepted trade-off (product decision): with `self`, the parent origin can also invoke the
# get/create ceremonies, so a parent-app XSS could — via a user-approved passkey prompt — derive
# the VMK. We intentionally do NOT defend against that. The sandbox's purpose is that the VMK /
# PRF output / private keys / plaintext are only ever handled *inside* the sandbox origin, and the
# agent (a backend process, never in the browser) can never reach them — those guarantees hold
# regardless of self. Forcing a top-level popup on every unlock to close a
# browser-XSS-social-engineering gap would wreck UX for a strictly secondary threat.
VAULT_SANDBOX_PERMISSIONS_POLICY = (
    f'publickey-credentials-get=(self "{VAULT_SANDBOX_ORIGIN}"), '
    f'publickey-credentials-create=(self "{VAULT_SANDBOX_ORIGIN}"), '
    f'clipboard-write=(self "{VAULT_SANDBOX_ORIGIN}")'
)
REMOTE_OAUTH_COOKIE_NAME = "__Host-vibe_remote_oauth"
REMOTE_OAUTH_RETRY_PARAM = "__vibe_oauth_retry"
# Lifetime of the short-lived OAuth handshake (signed state + PKCE cookie). The
# cookie MUST carry an explicit Max-Age: iOS standalone PWAs drop session-scoped
# cookies (no Max-Age) across the cross-origin authorize excursion / app
# backgrounding, which silently breaks the callback. A persistent cookie with a
# short TTL survives. The signed payload's own `exp` enforces the real validity.
REMOTE_OAUTH_HANDSHAKE_TTL_SECONDS = 300
# Stable, per-browser binding id. Unlike the per-flow handshake state (which the
# iOS standalone PWA desyncs), this cookie is set once and reused, so it stays
# consistent across the cross-origin authorize excursion. The callback's
# server-side store-fallback is bound to hmac(secret, device_id), which an
# attacker cannot supply for a victim's browser — this closes the login-CSRF that
# a bare code+state callback URL would otherwise allow.
REMOTE_OAUTH_DEVICE_COOKIE_NAME = "__Host-vibe_oauth_device"
REMOTE_OAUTH_DEVICE_TTL_SECONDS = 180 * 24 * 60 * 60
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
TRUSTED_PROXY_IPS_ENV = declared_proxy.PEERS_ENV
TRUSTED_PUBLIC_ORIGINS_ENV = declared_proxy.ORIGINS_ENV
LOG_SOURCES = (
    ("service", "vibe_remote.log", lambda: paths.get_logs_dir() / "vibe_remote.log"),
    ("ui", _UI_LOG_FILENAME, lambda: paths.get_logs_dir() / _UI_LOG_FILENAME),
    ("service_stdout", "service_stdout.log", lambda: paths.get_runtime_dir() / "service_stdout.log"),
    ("service_stderr", "service_stderr.log", lambda: paths.get_runtime_dir() / "service_stderr.log"),
    ("ui_stdout", "ui_stdout.log", lambda: paths.get_runtime_dir() / "ui_stdout.log"),
    ("ui_stderr", "ui_stderr.log", lambda: paths.get_runtime_dir() / "ui_stderr.log"),
)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        logger.warning("Ignoring invalid integer env var %s", name)
        return default


def _parse_explicit_bool(value: Any) -> bool:
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_BOOL_STRINGS
    return False


def _is_continuation_line(line: str, previous_message: str | None = None) -> bool:
    stripped = line.lstrip()
    return (
        line[:1].isspace()
        or stripped.startswith("Traceback ")
        or stripped.startswith("During handling of the above exception")
        or stripped.startswith("File ")
        or stripped.startswith("task:")
        or stripped.startswith("^")
        or (
            previous_message is not None
            and "Traceback " in previous_message
            and bool(TRACEBACK_EXCEPTION_PATTERN.match(stripped))
        )
    )


def _fallback_log_entry(line: str, source_key: str) -> dict[str, str]:
    level_match = LEVEL_HINT_PATTERN.search(line)
    level = level_match.group(1) if level_match else "INFO"
    if level == "CRITICAL":
        level = "ERROR"
    return {
        "timestamp": "",
        "logger": source_key,
        "level": level,
        "message": line,
        "source": source_key,
    }


def _timestamp_to_sort_ns(timestamp: str) -> int | None:
    try:
        return int(datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S,%f").timestamp() * 1_000_000_000)
    except ValueError:
        return None


def _serialize_log_entries(entries: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [
        {
            "timestamp": str(entry.get("timestamp", "")),
            "logger": str(entry.get("logger", "")),
            "level": str(entry.get("level", "INFO")),
            "message": str(entry.get("message", "")),
            "source": str(entry.get("source", "")),
        }
        for entry in entries
    ]


def _runtime_pid_file_points_to_live_process(pid_path: Path) -> bool:
    from vibe import runtime

    try:
        raw_pid = read_snapshot(pid_path, encoding="utf-8").strip()
        pid = int(raw_pid)
    except (OSError, ValueError):
        return False
    return runtime.pid_alive(pid)


def _stop_runtime_process_or_error(pid_path: Path, label: str) -> tuple[bool, str | None]:
    from vibe import runtime

    if pid_path == paths.get_runtime_pid_path():
        was_running = runtime.service_occupant_pid() is not None or bool(runtime.extra_service_process_pids())
        stopped = runtime.stop_service()
    else:
        was_running = _runtime_pid_file_points_to_live_process(pid_path)
        stopped = runtime.stop_process(pid_path)
    if was_running and stopped is False:
        return False, f"{label} did not stop"
    return True, None


def _new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def _request_origin(value: str | None) -> str | None:
    if not value:
        return None

    parsed = urlparse(value)
    if not parsed.scheme or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def _current_origin() -> str:
    parsed = urlparse(request.host_url)
    scheme = parsed.scheme
    netloc = parsed.netloc

    config = _load_remote_access_config(network_only=True)
    trusted_forwarded_origin = _trusted_forwarded_origin(default_scheme=scheme)
    if trusted_forwarded_origin and _trusted_public_origin_local_request(config):
        return trusted_forwarded_origin

    if config is not None and _is_remote_access_request(config):
        remote_origin = _remote_access_request_origin(config)
        if remote_origin:
            return remote_origin

    if trusted_forwarded_origin is None:
        return f"{scheme}://{netloc}"

    return trusted_forwarded_origin


def _trusted_forwarded_origin(*, default_scheme: str | None = None) -> str | None:
    trusted_forwarded_host = _trusted_forwarded_host()
    if trusted_forwarded_host is None:
        return None
    forwarded_proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    if forwarded_proto not in {"http", "https"}:
        forwarded_proto = (default_scheme or "").lower()
    if forwarded_proto in {"http", "https"}:
        return f"{forwarded_proto}://{trusted_forwarded_host}"
    return None


def _effective_request_host() -> str:
    return _trusted_forwarded_host() or request.host


def _trusted_forwarded_host() -> str | None:
    if not _is_explicitly_trusted_proxy_peer():
        return None
    forwarded_host = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
    if not _forwarded_host_is_safe(forwarded_host):
        return None
    if _forwarded_host_has_explicit_port(forwarded_host):
        return forwarded_host
    forwarded_port = _trusted_forwarded_port()
    if forwarded_port is None:
        return forwarded_host
    return f"{forwarded_host}:{forwarded_port}"


def _trusted_forwarded_port() -> int | None:
    raw_port = request.headers.get("X-Forwarded-Port", "").split(",")[0].strip()
    if not raw_port:
        return None
    if not raw_port.isdigit():
        return None
    port = int(raw_port)
    if port < 1 or port > 65535:
        return None
    return port


def _has_trusted_forwarded_metadata() -> bool:
    return _is_explicitly_trusted_proxy_peer() and _has_forwarded_metadata()


def _has_untrusted_forwarded_metadata() -> bool:
    return _has_forwarded_metadata() and not _is_explicitly_trusted_proxy_peer()


def _effective_loopback_host() -> bool:
    return _is_loopback_host(_effective_request_host())


def _effective_normalized_host() -> str:
    return _normalized_host(_effective_request_host())


def _trusted_forwarded_origin_identity() -> tuple[str, str, int | None] | None:
    trusted_forwarded_host = _trusted_forwarded_host()
    if trusted_forwarded_host is None:
        return None
    forwarded_proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    if forwarded_proto not in {"http", "https"}:
        return None
    return (
        forwarded_proto,
        _normalized_host(trusted_forwarded_host),
        _origin_port(trusted_forwarded_host, forwarded_proto),
    )


def _trusted_forwarded_client_address() -> ipaddress._BaseAddress | None:
    if not _is_explicitly_trusted_proxy_peer():
        return None
    raw_client = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    if not raw_client:
        return None
    try:
        address = ipaddress.ip_address(raw_client)
    except ValueError:
        return None
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped or address


def _local_trust_peer_address() -> ipaddress._BaseAddress | None:
    if not _has_trusted_forwarded_metadata():
        return _request_peer_address()
    if _trusted_forwarded_host() is None:
        return None
    return _trusted_forwarded_client_address()


def _is_explicitly_trusted_proxy_peer() -> bool:
    configured = os.environ.get(TRUSTED_PROXY_IPS_ENV, "")
    if not configured.strip():
        return False
    peer = _request_peer_address()
    if peer is None:
        return False
    for raw_entry in configured.split(","):
        entry = raw_entry.strip()
        if not entry:
            continue
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            logger.warning("Ignoring invalid %s entry: %s", TRUSTED_PROXY_IPS_ENV, entry)
            continue
        if peer in network:
            return True
    return False


def _forwarded_host_is_safe(value: str) -> bool:
    if not value or any(ch.isspace() for ch in value):
        return False
    if "/" in value or "\\" in value or "@" in value:
        return False
    try:
        parsed = urlparse(f"//{value}")
        parsed.port
    except ValueError:
        return False
    return bool(parsed.netloc and parsed.hostname and not parsed.username and not parsed.password)


def _forwarded_host_has_explicit_port(value: str) -> bool:
    try:
        return urlparse(f"//{value}").port is not None
    except ValueError:
        return False


def _trusted_public_origin_entries(config: V2Config | None) -> list[str]:
    return list(declared_proxy.origin_entries(config, os.environ.get(TRUSTED_PUBLIC_ORIGINS_ENV, '')))


def _trusted_public_origin_entry_matches(
    value: str,
    *,
    scheme: str,
    host: str,
    port: int | None,
) -> bool:
    try:
        parsed = urlparse(value)
        explicit_port = parsed.port
        hostname = parsed.hostname
    except ValueError:
        logger.warning("Ignoring invalid %s entry: %s", TRUSTED_PUBLIC_ORIGINS_ENV, value)
        return False
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        logger.warning("Ignoring invalid %s entry: %s", TRUSTED_PUBLIC_ORIGINS_ENV, value)
        return False
    entry_host = _normalized_host(hostname)
    if entry_host != host:
        return False
    entry_scheme = parsed.scheme.lower()
    return scheme == entry_scheme and port == (explicit_port or _origin_port(parsed.netloc, entry_scheme))


def _trusted_public_origin_matches(
    config: V2Config | None,
    identity: tuple[str, str, int | None] | None,
) -> bool:
    if identity is None:
        return False
    scheme, host, port = identity
    if not host:
        return False
    return any(
        _trusted_public_origin_entry_matches(value, scheme=scheme, host=host, port=port)
        for value in _trusted_public_origin_entries(config)
    )


def _declared_proxy_admits(config, headers, peer, *, direct_ingress, websocket=False):
    if direct_ingress or peer is None or not headers.get('x-forwarded-host'):
        return False
    origin = declared_proxy.forwarded_origin(headers, websocket=websocket)
    host = _normalized_host(headers.get('host'))
    if not origin or not host or instance_address.is_managed_name(host):
        return False
    if not config or _remote_access_host_allowed(config, host):
        return False
    policy = declared_proxy.listener_policy(config)
    return policy is not None and policy.admits(peer, origin)


def _trusted_public_origin_local_request(config: V2Config | None) -> bool:
    peer = _request_peer_address()
    return (_declared_proxy_admits(config, request.headers, peer, direct_ingress=_is_direct_ingress_request())
            and (not peer.is_loopback or local_origin.allowed(request._request.scope)))


def _is_mutation_guard_exempt() -> bool:
    if getattr(g, "mobile_device_route", False):
        return True
    if getattr(request._request.state, "show_server_api_registration", None) is not None:
        return True
    if request.path in {
        "/auth/callback",
        "/auth/show-identity/callback",
    }:
        return True
    if (
        _is_cli_show_event_request()
        or _is_cli_session_activity_request()
    ):
        return True
    if _is_cli_direct_suspend_request() or _is_cli_read_stats_request():
        return True
    return (
        request.path == "/e2e/simulate-interaction"
        and os.environ.get("E2E_TEST_MODE", "").lower() in ("true", "1", "yes")
    )


def _is_cli_direct_suspend_request() -> bool:
    return (
        request.path in ("/api/remote-access/direct/suspend", "/api/remote-access/direct/release")
        and _is_direct_loopback_connection()
        and not _is_direct_ingress_request()
        and _cli_local_event_token_ok()
    )


def _is_cli_read_stats_request() -> bool:
    return (
        request.path == "/api/internal/read-stats"
        and _is_direct_loopback_connection()
        and _cli_local_event_token_ok()
    )


def _cli_local_event_token_ok() -> bool:
    """The local CLI proves it's co-located with this service by signing the shared
    local secret. Same trust model as the show-event channel."""
    token = request.headers.get(SHOW_CLI_EVENT_TOKEN_HEADER)
    return (
        request.method == "POST"
        and request.headers.get("X-Vibe-Show-Client") == "cli"
        and bool(token)
        and hmac.compare_digest(token, show_cli_event_token())
    )


def _is_cli_show_event_request() -> bool:
    return (
        _cli_local_event_token_ok()
        and re.fullmatch(r"/api/show/sessions/[^/]+/(events|prewarm)", request.path or "") is not None
    )


def _is_cli_session_activity_request() -> bool:
    return (
        _cli_local_event_token_ok()
        and re.fullmatch(r"/api/sessions/[^/]+/cli-activity", request.path or "") is not None
    )


def _is_show_api_mutation() -> bool:
    if not (request.path.startswith("/show/") or request.path.startswith("/p/")):
        return False
    return "/api/" in request.path or "/__show/" in request.path


def _ensure_csrf_cookie(response: Response) -> Response:
    if (
        getattr(request._request.state, "show_server_api_pending", False)
        or getattr(request._request.state, "show_server_api_registration", None) is not None
    ):
        return response
    if _is_current_immutable_static_asset_request():
        return response
    if response.headers.getlist("Set-Cookie"):
        for cookie_header in response.headers.getlist("Set-Cookie"):
            if cookie_header.startswith(f"{CSRF_COOKIE_NAME}="):
                return response

    token = request.cookies.get(CSRF_COOKIE_NAME)
    if not token:
        response.set_cookie(
            CSRF_COOKIE_NAME,
            _new_csrf_token(),
            httponly=False,
            secure=request.is_secure,
            samesite="Strict",
            path="/",
        )
    return response


_DEFAULT_CONFIG_LOAD = V2Config.load


def _load_remote_access_config(*, recover: bool = True, network_only: bool = False):
    try:
        if network_only and V2Config.load == _DEFAULT_CONFIG_LOAD:
            return V2Config.read_network(recover=recover)
        if not recover:
            config_path = paths.get_config_path()
            if not config_path.exists():
                return None
            return V2Config.load(config_path, persist_migrations=False, recover=False)
        from core.services import settings as settings_service

        return settings_service.load_config()
    except Exception:
        logger.warning("Failed to load remote access config", exc_info=True)
        return None


def _steer_session_messages_enabled() -> bool:
    """``ui.steer_session_messages`` as the config reads, recovered sections included.

    Read-only (nothing is persisted), and the same value ``GET /api/config`` shows: a flag the
    person saved holds while an unrelated section is being recovered. A missing or unreadable
    config leaves it off, which is today's queue.
    """
    try:
        config_path = paths.get_config_path()
        if not config_path.exists():
            return False
        return bool(V2Config.load(config_path, persist_migrations=False).ui.steer_session_messages)
    except Exception:
        logger.warning("Could not read the steer-session-messages setting; leaving it off", exc_info=True)
        return False


def _has_cloudflare_forwarded_metadata(headers) -> bool:
    return any(
        headers.get(header)
        for header in (
            "CF-Connecting-IP",
            "CF-Ray",
            "CF-Visitor",
            "CF-IPCountry",
        )
    )


def _has_forwarded_metadata() -> bool:
    """Detect any sign that the request traversed a reverse proxy.

    When any forwarded header is set, request.remote_addr no longer reliably
    identifies the actual client (a same-host proxy makes external attackers
    look like loopback / private peers), so authorization paths that lean on a
    private/loopback peer must refuse the request unless we have an explicit
    trusted-proxy chain.
    """
    forwarded_headers = (
        "Forwarded",
        "X-Forwarded-For",
        "X-Forwarded-Host",
        "X-Forwarded-Proto",
        "X-Forwarded-Port",
        "X-Real-IP",
        "X-Original-Forwarded-For",
        "True-Client-IP",
    )
    if any(request.headers.get(header) for header in forwarded_headers):
        return True
    return _has_cloudflare_forwarded_metadata(request.headers)


def _is_direct_ingress_request() -> bool:
    """The request entered through the strict direct ingress (``vibe/direct_ingress.py``).

    Such a request came from a device on the network, relayed by this process
    over loopback. It is remote by construction: no local, proxy, setup-host,
    or Docker trust path may apply to it, whatever its headers say.
    """

    return getattr(request, "direct_ingress", None) is not None


def _is_loopback_origin_proxy_request() -> bool:
    if _is_direct_ingress_request():
        return False
    if not _is_loopback_peer() or not _is_loopback_host(request.host):
        return False
    if _has_trusted_forwarded_metadata():
        return False
    return _loopback_proxy_headers(request.headers) and local_origin.allowed(request._request.scope)


def _loopback_proxy_headers(headers) -> bool:
    return (bool(headers.get('X-Forwarded-Host') or headers.get('X-Forwarded-Proto'))
            and not any(headers.get(name) for name in (
                'Forwarded', 'X-Forwarded-For', 'X-Real-IP', 'X-Original-Forwarded-For', 'True-Client-IP',
            )) and not _has_cloudflare_forwarded_metadata(headers))


def _is_loopback_peer() -> bool:
    remote_addr = (request.remote_addr or "").strip()
    if remote_addr == "localhost":
        return True
    try:
        address = ipaddress.ip_address(remote_addr)
    except ValueError:
        return False
    if address.is_loopback:
        return True
    mapped = getattr(address, "ipv4_mapped", None)
    return bool(mapped and mapped.is_loopback)


def _is_loopback_host(value: str | None) -> bool:
    host = _normalized_host(value)
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# RFC 6598 shared address space (CGNAT). Python's ipaddress module classifies
# this range as neither private nor global, but in practice overlay networks
# such as Tailscale assign 100.x.y.z addresses that should be trusted as local
# setup-host peers when the request's Host header otherwise matches.
_SHARED_ADDRESS_SPACE = ipaddress.ip_network("100.64.0.0/10")
_TAILSCALE_IPV6_ADDRESS_SPACE = ipaddress.ip_network("fd7a:115c:a1e0::/48")

# Networks that are scoped by the overlay/link itself rather than by the
# kernel's interface routing, so peers anywhere in the block are trusted
# in lieu of a tighter same-subnet check:
#   * 100.64.0.0/10 — Tailscale CGNAT. Tailscale assigns each peer a /32 in
#     this range and routes peers via its overlay; legitimate peers can be
#     anywhere in the /10 even though they share the same logical network.
#   * fd7a:115c:a1e0::/48 — Tailscale IPv6 ULA. Like the IPv4 CGNAT
#     range, Tailscale can assign interface addresses as host routes while
#     legitimate peers live elsewhere in the overlay prefix.
#   * 169.254.0.0/16 / fe80::/10 — link-local. Confined to the same L2
#     segment by the kernel.
_OVERLAY_TRUST_NETWORKS_V4 = (
    ipaddress.IPv4Network("100.64.0.0/10"),
    ipaddress.IPv4Network("169.254.0.0/16"),
)
_OVERLAY_TRUST_NETWORKS_V6 = (
    _TAILSCALE_IPV6_ADDRESS_SPACE,
    ipaddress.IPv6Network("fe80::/10"),
)
_WILDCARD_TRUST_LAN_INTERFACE_PREFIXES = (
    "en",
    "eth",
    "ethernet",
    "local area connection",
    "wi-fi",
    "wifi",
    "wl",
    "wwan",
)
_WILDCARD_TRUST_OVERLAY_INTERFACE_PREFIXES = (
    "tailscale",
)
_TAILSCALE_UTUN_INTERFACE_PREFIXES = ("utun",)
_TAILSCALE_IP_CACHE_TTL_SECONDS = 30.0
_TAILSCALE_IP_CACHE: tuple[float, frozenset[ipaddress._BaseAddress]] | None = None
_TAILSCALE_PEER_CACHE_TTL_SECONDS = 30.0
_TAILSCALE_PEER_CACHE: dict[ipaddress._BaseAddress, tuple[float, bool]] = {}
_CONTAINER_CGROUP_MARKERS = ("docker", "kubepods", "containerd", "libpod", "podman")


def _is_private_address(address: ipaddress._BaseAddress) -> bool:
    if address.is_loopback or address.is_private or address.is_link_local:
        return True
    return isinstance(address, ipaddress.IPv4Address) and address in _SHARED_ADDRESS_SPACE


def _is_containerized_runtime() -> bool:
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return True
    for cgroup_path in (Path("/proc/self/cgroup"), Path("/proc/1/cgroup")):
        try:
            cgroup = cgroup_path.read_text(encoding="utf-8", errors="ignore").lower()
        except OSError:
            continue
        if any(marker in cgroup for marker in _CONTAINER_CGROUP_MARKERS):
            return True
    return False


def _is_private_peer() -> bool:
    return _is_private_peer_address(_request_peer_address())


def _is_private_peer_address(address: ipaddress._BaseAddress | None) -> bool:
    return address is not None and _is_private_address(address)


def _request_peer_address() -> ipaddress._BaseAddress | None:
    remote_addr = (request.remote_addr or "").strip()
    if not remote_addr or remote_addr == "localhost":
        return None
    try:
        address = ipaddress.ip_address(remote_addr)
    except ValueError:
        return None
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped or address


def _local_interface_network(
    setup_address: ipaddress._BaseAddress,
    interface_filter: Callable[[str, ipaddress._BaseAddress], bool] | None = None,
) -> ipaddress._BaseNetwork | None:
    """Return the network ``setup_host`` is configured on locally.

    Reads the interface's actual netmask via ``psutil.net_if_addrs`` so
    the trust scope mirrors the kernel's pre-wildcard interface filtering
    exactly — a /16 LAN, a /20 corporate network, and a non-/64 IPv6
    network all get their real prefix instead of a fixed estimate.

    Returns None when ``setup_host`` is not configured on any local
    interface or psutil cannot enumerate them; the caller denies trust
    in that case so we never widen the application-layer scope beyond
    what the kernel would have permitted.
    """
    try:
        interfaces = psutil.net_if_addrs()
    except Exception:
        return None
    target_family = socket.AF_INET if setup_address.version == 4 else socket.AF_INET6
    for interface_name, addrs in interfaces.items():
        for snic in addrs:
            if snic.family != target_family:
                continue
            address_str = (snic.address or "").split("%", 1)[0]
            try:
                addr = ipaddress.ip_address(address_str)
            except ValueError:
                continue
            if addr != setup_address:
                continue
            if interface_filter is not None and not interface_filter(interface_name, addr):
                continue
            netmask = snic.netmask
            if not netmask:
                continue
            prefix = _netmask_to_prefix(netmask, addr.version)
            if prefix is None:
                continue
            try:
                return ipaddress.ip_network(f"{addr}/{prefix}", strict=False)
            except ValueError:
                continue
    return None


def _netmask_to_prefix(netmask: str, version: int) -> int | None:
    """Convert ``psutil``'s netmask string to a prefix length.

    psutil returns IPv4 netmasks as dotted strings (``255.255.255.0``)
    and IPv6 netmasks as hex strings (``ffff:ffff:ffff:ff00::``).
    ``ipaddress.ip_network`` only accepts the dotted form for IPv4 and
    requires an integer prefix for IPv6, so we normalize to a prefix
    length here. Returns None for malformed or non-contiguous masks.
    """
    try:
        if version == 4:
            mask_int = int(ipaddress.IPv4Address(netmask))
            width = 32
        else:
            mask_int = int(ipaddress.IPv6Address(netmask))
            width = 128
    except (ipaddress.AddressValueError, ValueError):
        return None
    if mask_int == 0:
        return 0
    inverted = (~mask_int) & ((1 << width) - 1)
    if inverted & (inverted + 1):
        # Non-contiguous mask — refuse rather than guess.
        return None
    prefix = width - inverted.bit_length()
    return prefix


def _setup_host_trust_network(setup_address: ipaddress._BaseAddress) -> ipaddress._BaseNetwork | None:
    """Return the network setup-host trust should extend to, or None to deny.

    Overlay networks (Tailscale CGNAT, link-local) trust the entire block
    because the overlay routing or kernel link-local scoping handles peer
    isolation; legitimate peers can be anywhere in the block. RFC1918 and
    ULA setup hosts derive the network from the actual interface netmask
    via :func:`_local_interface_network` so the application-layer scope
    matches the kernel's pre-wildcard interface filtering. Returning None
    means the scope cannot be determined and the caller must deny trust.
    """
    if setup_address.version == 4:
        for overlay in _OVERLAY_TRUST_NETWORKS_V4:
            if setup_address in overlay:
                return overlay
    elif setup_address.version == 6:
        for overlay in _OVERLAY_TRUST_NETWORKS_V6:
            if setup_address in overlay:
                return overlay
    return _local_interface_network(setup_address)


def _peer_shares_setup_host_network(
    setup_address: ipaddress._BaseAddress,
    peer: ipaddress._BaseAddress | None = None,
) -> bool:
    """Require the peer to share setup_host's interface-level subnet.

    Compensates for the wildcard bind in the tunnel-on path. Without this,
    a 192.168/16 LAN peer could spoof ``Host=<tailscale_setup_host>`` on
    a different interface and inherit setup-host trust. Subnet size comes
    from :func:`_setup_host_trust_network`, which keeps overlay networks
    (Tailscale, link-local) broad and otherwise mirrors the actual
    interface netmask via :func:`_local_interface_network`.
    """
    peer = peer or _request_peer_address()
    if peer is None:
        return False
    if peer.version != setup_address.version:
        mapped = getattr(peer, "ipv4_mapped", None)
        if mapped is None or mapped.version != setup_address.version:
            return False
        peer = mapped
    network = _setup_host_trust_network(setup_address)
    if network is None:
        return False
    return peer in network


def _env_flag_enabled(name: str) -> bool:
    return os.environ.get(name, "").lower() in {"1", "true", "yes", "on"}


def _terminal_enabled() -> bool:
    # The Web Terminal is ON by default; set VIBE_UI_ENABLE_TERMINAL to a falsy
    # value (0/false/no/off) to turn it off. The WebSocket auth gate still
    # authorizes every connection regardless of this flag.
    raw = os.environ.get(TERMINAL_ENABLED_ENV)
    if raw is None or raw.strip() == "":
        return True
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _has_loopback_only_docker_port_binding() -> bool:
    bind_host = os.environ.get("VIBE_REMOTE_DOCKER_LOOPBACK_BIND_HOST")
    if not bind_host:
        return False
    return _is_loopback_host(bind_host)


def _trusted_docker_loopback_peer_addresses() -> set[ipaddress._BaseAddress]:
    addresses: set[ipaddress._BaseAddress] = set()
    for raw_address in os.environ.get("VIBE_REMOTE_DOCKER_LOOPBACK_PEER_IPS", "").split(","):
        raw_address = raw_address.strip()
        if not raw_address:
            continue
        try:
            address = ipaddress.ip_address(raw_address)
        except ValueError:
            continue
        addresses.add(getattr(address, "ipv4_mapped", None) or address)
    addresses.update(_docker_default_gateway_addresses())
    return addresses


def _docker_default_gateway_addresses() -> set[ipaddress._BaseAddress]:
    addresses: set[ipaddress._BaseAddress] = set()
    for line in _docker_route_table_lines()[1:]:
        fields = line.split()
        if len(fields) < 3 or fields[1] != "00000000":
            continue
        try:
            gateway_int = int(fields[2], 16)
            gateway = ipaddress.ip_address(gateway_int.to_bytes(4, byteorder="little"))
        except (ValueError, OverflowError):
            continue
        if gateway.is_unspecified:
            continue
        addresses.add(gateway)
    return addresses


def _docker_route_table_lines() -> list[str]:
    try:
        return Path("/proc/net/route").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def _is_trusted_docker_peer() -> bool:
    if not _env_flag_enabled("VIBE_REMOTE_ALLOW_DOCKER_LOOPBACK_PEERS"):
        return False
    if not _has_loopback_only_docker_port_binding():
        return False

    remote_addr = (request.remote_addr or "").strip()
    try:
        address = ipaddress.ip_address(remote_addr)
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address

    return (address in _trusted_docker_loopback_peer_addresses()
            and (not address.is_loopback or local_origin.allowed(request._request.scope)))


def _is_trusted_docker_loopback_request() -> bool:
    if _has_forwarded_metadata():
        return False
    if not _is_loopback_host(request.host):
        return False
    return _is_trusted_docker_peer()


def _is_trusted_docker_loopback_probe() -> bool:
    if request.method not in {"GET", "HEAD"}:
        return False
    if request.path not in {"/health", "/status"}:
        return False
    return _is_trusted_docker_loopback_request()


def _has_docker_loopback_probe_shape() -> bool:
    return (
        request.method in {"GET", "HEAD"}
        and request.path in {"/health", "/status"}
        and not _has_forwarded_metadata()
        and _is_loopback_host(request.host)
        and not _is_loopback_peer()
    )


def _is_wildcard_setup_host(setup_host: str) -> bool:
    return setup_host in {"0.0.0.0", "::", "*"}


def _is_tailscale_overlay_address(address: ipaddress._BaseAddress) -> bool:
    return (
        isinstance(address, ipaddress.IPv4Address)
        and address in _SHARED_ADDRESS_SPACE
        or isinstance(address, ipaddress.IPv6Address)
        and address in _TAILSCALE_IPV6_ADDRESS_SPACE
    )


def _tailscale_cli_candidates() -> list[str]:
    candidates: list[str] = []
    path = shutil.which("tailscale")
    if path:
        candidates.append(path)
    macos_app_cli = Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale")
    if macos_app_cli.exists():
        candidates.append(str(macos_app_cli))
    return list(dict.fromkeys(candidates))


def _tailscale_local_addresses() -> frozenset[ipaddress._BaseAddress]:
    global _TAILSCALE_IP_CACHE

    now = time.monotonic()
    if _TAILSCALE_IP_CACHE is not None:
        cached_at, cached_addresses = _TAILSCALE_IP_CACHE
        if now - cached_at < _TAILSCALE_IP_CACHE_TTL_SECONDS:
            return cached_addresses

    addresses: set[ipaddress._BaseAddress] = set()
    env = {**os.environ, "TAILSCALE_BE_CLI": "1"}
    for candidate in _tailscale_cli_candidates():
        try:
            result = subprocess.run(
                [candidate, "ip"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
                env=env,
            )
        except Exception:
            continue
        if result.returncode != 0:
            continue
        for line in result.stdout.splitlines():
            try:
                address = ipaddress.ip_address(line.strip())
            except ValueError:
                continue
            if _is_tailscale_overlay_address(address):
                addresses.add(address)
        if addresses:
            break

    cached = frozenset(addresses)
    _TAILSCALE_IP_CACHE = (now, cached)
    return cached


def _tailscale_whois(peer_address: ipaddress._BaseAddress) -> dict[str, Any] | None:
    env = {**os.environ, "TAILSCALE_BE_CLI": "1"}
    for candidate in _tailscale_cli_candidates():
        try:
            result = subprocess.run(
                [candidate, "whois", "--json", str(peer_address)],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
                env=env,
            )
        except Exception:
            continue
        if result.returncode != 0:
            continue
        try:
            payload = json.loads(result.stdout)
        except Exception:
            continue
        return payload if isinstance(payload, dict) else None
    return None


def _json_list(payload: dict[str, Any], *keys: str) -> list[Any]:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, list):
            return value
    return []


def _is_tailscale_host_route(network: ipaddress._BaseNetwork) -> bool:
    if network.prefixlen != network.max_prefixlen:
        return False
    return _is_tailscale_overlay_address(network.network_address)


def _is_trusted_tailscale_peer(peer_address: ipaddress._BaseAddress) -> bool:
    global _TAILSCALE_PEER_CACHE

    if not _is_tailscale_overlay_address(peer_address):
        return False

    now = time.monotonic()
    cached = _TAILSCALE_PEER_CACHE.get(peer_address)
    if cached is not None:
        cached_at, trusted = cached
        if now - cached_at < _TAILSCALE_PEER_CACHE_TTL_SECONDS:
            return trusted

    payload = _tailscale_whois(peer_address)
    trusted = False
    if payload is not None:
        # Modern `tailscale whois --json` nests the peer record under "Node"
        # (where "Machine" is just the machine-key string); older builds used a
        # top-level "Machine" object. Accept a dict from either shape.
        machine = payload.get("Machine") or payload.get("machine")
        if not isinstance(machine, dict):
            machine = payload.get("Node") or payload.get("node") or {}
        if isinstance(machine, dict):
            addresses = set()
            for raw_address in _json_list(machine, "Addresses", "addresses"):
                # "Node" payloads list addresses as host CIDRs ("100.64.0.2/32");
                # older "Machine" payloads used bare IPs.
                try:
                    interface = ipaddress.ip_interface(str(raw_address))
                except ValueError:
                    continue
                if interface.network.prefixlen == interface.network.max_prefixlen:
                    addresses.add(interface.ip)
            allowed_networks = []
            for raw_network in _json_list(machine, "AllowedIPs", "allowedIPs", "allowedIps"):
                try:
                    allowed_networks.append(ipaddress.ip_network(str(raw_network), strict=False))
                except ValueError:
                    continue
            trusted = bool(addresses and peer_address in addresses and allowed_networks)
            if trusted:
                trusted = all(_is_tailscale_host_route(network) for network in allowed_networks)

    _TAILSCALE_PEER_CACHE[peer_address] = (now, trusted)
    return trusted


def _allows_wildcard_setup_host_trust(interface_name: str, address: ipaddress._BaseAddress) -> bool:
    normalized_name = interface_name.lower()
    if _is_tailscale_overlay_address(address):
        if normalized_name.startswith(_WILDCARD_TRUST_OVERLAY_INTERFACE_PREFIXES):
            return True
        if normalized_name.startswith(_TAILSCALE_UTUN_INTERFACE_PREFIXES):
            return address in _tailscale_local_addresses()
        return False
    if _is_containerized_runtime():
        return False
    return normalized_name.startswith(_WILDCARD_TRUST_LAN_INTERFACE_PREFIXES)


def _is_wildcard_setup_host_request(config: V2Config | None) -> bool:
    """Treat wildcard binds as local only through an actual private interface.

    ``0.0.0.0``/``::`` is a listen address, not a trusted browser host. For
    compatibility with LAN direct access, accept requests to a concrete local
    private IP on a small allowlist of LAN/overlay interfaces while keeping
    arbitrary private Host spoofing, container bridge networks, and public-IP
    exposure behind the normal remote-access checks.
    """
    if config is None:
        return False
    setup_host = _normalized_host(getattr(config.ui, "setup_host", ""))
    if not _is_wildcard_setup_host(setup_host):
        return False
    if _has_forwarded_metadata():
        return False

    try:
        host_address = ipaddress.ip_address(_normalized_host(request.host))
    except ValueError:
        return False
    if host_address.is_unspecified:
        return False
    if not _is_private_address(host_address):
        return False
    if _local_interface_network(host_address, interface_filter=_allows_wildcard_setup_host_trust) is None:
        return False
    if not _is_private_peer():
        return False
    if _is_tailscale_overlay_address(host_address):
        peer_address = _request_peer_address()
        return peer_address is not None and _is_trusted_tailscale_peer(peer_address)
    return _peer_shares_setup_host_network(host_address)


def _is_setup_host_request(config: V2Config | None) -> bool:
    if config is None:
        return False
    setup_host = _normalized_host(getattr(config.ui, "setup_host", ""))
    if not setup_host:
        return False
    if _is_wildcard_setup_host(setup_host):
        return _is_wildcard_setup_host_request(config)
    if _is_loopback_host(setup_host):
        return False
    # Only trust setup-host requests when setup_host parses to a private/CGNAT
    # IP. Public hostnames or public IPs cannot be assumed safe: a reverse proxy
    # on the same machine would make request.remote_addr look like a private
    # peer even for external attackers, so the host-match + private-peer pair
    # is not sufficient on its own.
    try:
        setup_address = ipaddress.ip_address(setup_host)
    except ValueError:
        return False
    if not _is_private_address(setup_address):
        return False
    if _effective_normalized_host() != setup_host:
        return False
    # Any forwarded header (including non-Cloudflare proxies like nginx /
    # Caddy / Traefik) means we cannot trust request.remote_addr to identify
    # the actual client, so refuse the setup-host trust path entirely.
    if _has_untrusted_forwarded_metadata():
        return False
    peer_address = _local_trust_peer_address()
    if not _is_private_peer_address(peer_address):
        return False
    # When the Avibe Cloud tunnel is on, the UI binds to a wildcard so the
    # local cloudflared origin can reach setup_host regardless of which
    # interface it lives on. Wildcard means the kernel no longer drops
    # cross-interface traffic, so we have to re-enforce "peer shares the
    # setup_host interface subnet" at the application layer to prevent a
    # peer on a different interface from spoofing Host=<setup_host>. When
    # the tunnel is off, the kernel binds to setup_host directly and that
    # interface filtering is already in force; adding the subnet gate
    # here would just block legitimate routed peers (e.g. a 10.50/16
    # client reaching setup_host=10.1.2.3 across a routed corporate net).
    if _is_tunnel_wildcard_bind(config):
        return _peer_shares_setup_host_network(setup_address, peer_address)
    return True


def _is_tunnel_wildcard_bind(config: V2Config) -> bool:
    cloud = getattr(getattr(config, "remote_access", None), "vibe_cloud", None)
    return bool(cloud is not None and cloud.enabled)


def _is_local_request(config: V2Config | None = None) -> bool:
    if _is_direct_ingress_request():
        return False
    if _has_untrusted_forwarded_metadata():
        return False
    if _has_trusted_forwarded_metadata() and _trusted_forwarded_host() is None:
        return False
    if _trusted_public_origin_local_request(config):
        return True
    if not _has_trusted_forwarded_metadata() and _is_loopback_peer() and _effective_loopback_host():
        return local_origin.allowed(request._request.scope)
    if _is_trusted_docker_loopback_request():
        return True
    return binding_state(config) is BindingState.UNBOUND and _is_setup_host_request(config)


def _is_direct_loopback_connection() -> bool:
    """The request reached this process directly over loopback.

    No proxy forwarding, no Docker bridge allowance, no LAN setup host: only a
    browser on this machine talking to a loopback address qualifies.
    """

    return (not _is_direct_ingress_request() and not _has_forwarded_metadata()
            and _is_loopback_peer() and _is_loopback_host(request.host) and local_origin.allowed(request._request.scope))


def _same_origin_browser_request() -> bool:
    source = _request_origin(request.headers.get("Origin")) or _request_origin(request.headers.get("Referer"))
    return bool(source and _same_origin(source, request.host_url.rstrip("/")))


def _is_direct_loopback_browser_request() -> bool:
    """Strict same-origin browser admission for local author attribution.

    Protected content and settings never accept proxy forwarding, Docker bridge
    allowances, LAN setup hosts, or remote-access cookies. The browser must be
    directly connected over loopback and present a same-origin header.
    """

    return _is_direct_loopback_connection() and _same_origin_browser_request()


def _trusted_browser_author_key() -> str | None:
    """Resolve the authenticated browser author for local or remote requests.

    Direct loopback and configured private setup-host browser access keep the
    install-local identity when same-origin evidence is present. Remote browser
    access is admitted only through the configured Avibe Cloud origin with a
    valid signed session cookie; arbitrary proxy routes remain closed. Reads
    require the same origin evidence as mutations so a remote session cookie
    cannot be used as a cross-origin data oracle.
    """

    if _is_direct_loopback_browser_request():
        return "avibe:local"
    config = _load_remote_access_config()
    if binding_state(config) is BindingState.UNBOUND and _is_setup_host_request(config) and _same_origin_browser_request():
        return "avibe:local"
    if config is None or not _is_remote_access_request(config):
        return None
    source = _request_origin(request.headers.get("Origin")) or _request_origin(
        request.headers.get("Referer")
    )
    if not source or not _same_origin(source, _current_origin()):
        return None
    try:
        payload = _resolved_remote_session_payload(config)
    except Exception:
        return None
    subject = payload.get("sub") if isinstance(payload, dict) else None
    if not isinstance(subject, str) or not subject.strip():
        return None
    return f"avibe:remote:{subject.strip()}"


def _note_remote_path_use(identity: dict[str, Any], *, owner: bool) -> None:
    """Counts only: which way a remote session's requests arrive (direct_path_use).

    Called where a request's session is accepted as current: the gate every
    route that needs a session passes, and ``/api/session``, which reads the
    session itself.

    The same observation is told to the page on this request's answer
    (``add_request_via_header``): a page's live stream is a connection of its
    own, so the stream's ``via`` no longer says how the page's requests arrive.
    """
    direct = _is_direct_ingress_request()
    g.remote_request_via = "direct" if direct else "other"
    session_key = (str(identity.get("sub")), str(identity.get("browser_session_id")))
    client = direct_path_use.client_from_user_agent(request.headers.get("User-Agent"))
    if client is None and not direct_path_use.counts.has_client(session_key):
        binding = identity.get("_device_binding")
        sub = identity.get("sub")
        sid = identity.get("browser_session_id")
        if binding and sub and sid:
            from sqlalchemy.exc import SQLAlchemyError
            from storage import device_registry

            try:
                client = direct_path_use.client_from_session_kind(
                    device_registry.session_kind(binding, sub, sid)
                )
            except (OSError, SQLAlchemyError):
                pass
        if client is None:
            client = "web"
    direct_path_use.counts.note(
        session_key,
        direct=direct,
        owner=owner,
        client=client,
        page=(direct_path_use.page_sample(request.headers.getlist("x-avibe-page"))
              if request.path.startswith("/api/") else None),
    )


def _resolved_remote_session_payload(config: V2Config) -> dict[str, Any] | None:
    existing = getattr(g, "remote_session_payload", None)
    if isinstance(existing, dict):
        return existing
    from vibe import remote_access

    identity = remote_access.parse_session_identity(
        config,
        request.cookies.get(remote_access.SESSION_COOKIE_NAME),
    )
    if identity is None:
        return None
    resolution = remote_access.resolve_current_authorization(config, identity)
    return resolution.payload if resolution.current else None


def _normalized_host(value: str | None) -> str:
    return instance_address.normalize_host(value)


def _is_remote_access_request(config: V2Config) -> bool:
    return _remote_access_host_allowed(config, _effective_normalized_host())


_REMOTE_ACCESS_STATUS_PUBLIC_FIELDS = (
    "ok",
    "provider",
    "enabled",
    "public_url",
    "paired",
    "running",
    "pid_state",
    "transport_protocol",
    "settings",
    "direct",
    "tunnel_quality",
    "network_path",
)


def _remote_access_allowed_hosts(config: V2Config) -> frozenset[str]:
    public_host = _remote_access_public_host(config)
    if not public_host:
        return frozenset()
    from vibe import remote_access

    return frozenset({public_host, *remote_access.active_hostnames(config)})


def _remote_access_host_allowed(config: V2Config, host: str | None) -> bool:
    normalized = _normalized_host(host)
    return bool(normalized and normalized in _remote_access_allowed_hosts(config))


def _remote_access_public_host(config: V2Config) -> str | None:
    public_url = (config.remote_access.vibe_cloud.public_url or "").strip()
    if not public_url:
        return ""
    parsed = urlparse(public_url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        return None
    return _normalized_host(parsed.hostname)


def _remote_access_public_origin(config: V2Config) -> str | None:
    public_url = (config.remote_access.vibe_cloud.public_url or "").strip()
    if not public_url:
        return ""
    parsed = urlparse(public_url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        return None
    return f"{parsed.scheme}://{parsed.netloc.lower().rstrip('.')}"


def _remote_access_request_origin(config: V2Config) -> str | None:
    host = _effective_normalized_host()
    if not _remote_access_host_allowed(config, host):
        return None
    if host == _remote_access_public_host(config):
        return _remote_access_public_origin(config)
    return f"https://{host}"


def _remote_access_oauth_redirect_uri(config: V2Config) -> str:
    host = _effective_normalized_host()
    if _remote_access_host_allowed(config, host):
        return f"https://{host}/auth/callback"
    return config.remote_access.vibe_cloud.redirect_uri


def _origin_identity(value: str) -> tuple[str, str, int | None] | None:
    parsed = urlparse(value)
    if not parsed.scheme or not parsed.hostname or parsed.username or parsed.password:
        return None
    return (parsed.scheme.lower(), _normalized_host(parsed.hostname), _origin_port(parsed.netloc, parsed.scheme))


def _same_origin(left: str, right: str) -> bool:
    left_identity = _origin_identity(left)
    right_identity = _origin_identity(right)
    return left_identity is not None and left_identity == right_identity


def _remote_access_public_origin_matches(origin: str, config: V2Config) -> bool:
    identity = _origin_identity(origin)
    if identity is None:
        return False
    scheme, host, _ = identity
    if scheme != "https" or not _remote_access_host_allowed(config, host):
        return False
    if host == _remote_access_public_host(config):
        trusted_origin = _remote_access_public_origin(config)
    else:
        trusted_origin = f"https://{host}"
    return bool(trusted_origin and _same_origin(origin, trusted_origin))


def _remote_access_public_url_invalid(config: V2Config) -> bool:
    cloud = config.remote_access.vibe_cloud
    return bool(cloud.enabled and not _remote_access_public_origin(config))


def _remote_access_settings_changed(previous: V2Config | None, current: V2Config, payload: dict) -> bool:
    if "remote_access" not in payload:
        return False
    from vibe import api

    return api.remote_access_runtime_changed(previous, current)


def _should_rotate_remote_session_secret(previous: V2Config | None, current: V2Config, payload: dict) -> bool:
    if "remote_access" not in payload or previous is None:
        return False
    previous_cloud = previous.remote_access.vibe_cloud
    current_cloud = current.remote_access.vibe_cloud
    return bool(previous_cloud.enabled and not current_cloud.enabled and current_cloud.has_credential('session_secret'))


def _activity_streaming_flag_touched(payload: dict) -> bool:
    ui_payload = payload.get("ui")
    return isinstance(ui_payload, dict) and "show_agent_activity" in ui_payload


def _platform_runtime_signature(config: V2Config) -> dict[str, tuple[Any, ...]]:
    from config.platform_registry import get_platform_descriptor

    signatures: dict[str, tuple[Any, ...]] = {}
    for platform in config.platforms.enabled:
        descriptor = get_platform_descriptor(platform)
        platform_config = descriptor.get_config(config)
        signatures[platform] = (
            tuple((getattr(platform_config, field, None), getattr(platform_config, field + "_generation", None))
                  for field in descriptor.runtime_reconcile_field_names())
            if platform_config is not None
            else ()
        )
    return signatures


def _platform_runtime_fields_changed(previous: V2Config | None, current: V2Config, payload: dict) -> bool:
    from config.platform_registry import im_platform_descriptors

    if previous is None:
        return False
    platform_config_keys = {descriptor.config_key for descriptor in im_platform_descriptors()}
    # The list-operations verb mutates the enabled list without carrying a
    # literal ``platforms`` section. Treat it as a platforms edit so
    # enable/disable toggles still reach the comparison below, but do not
    # infer a runtime change from the verb alone: Finish may replay an
    # already-applied operation.
    from vibe.api import _LIST_OPS_PAYLOAD_KEY

    has_list_ops = _LIST_OPS_PAYLOAD_KEY in payload
    if (
        not has_list_ops
        and "platforms" not in payload
        and "platform" not in payload
        and not any(key in payload for key in platform_config_keys)
    ):
        return False
    return (
        set(previous.platforms.enabled) != set(current.platforms.enabled)
        or previous.platforms.primary != current.platforms.primary
        or _platform_runtime_signature(previous) != _platform_runtime_signature(current)
    )


def _changed_agent_backend_runtimes(
    previous: V2Config | None,
    current: V2Config,
    payload: dict,
) -> list[str]:
    """Return backends whose persisted runtime projection changed."""
    if previous is None or "agents" not in payload:
        return []

    from config.v2_compat import to_app_config
    from modules.agents.catalog import AGENT_BACKENDS

    # Historical snapshots must stay pure. Resolving both selectors against
    # today's filesystem can make a newly saved absolute path compare equal to
    # the old bare command and suppress the live backend refresh it requires.
    previous_runtime = to_app_config(previous, resolve_agent_paths=False)
    current_runtime = to_app_config(current, resolve_agent_paths=False)
    return [
        backend
        for backend in AGENT_BACKENDS
        if getattr(previous_runtime, backend, None) != getattr(current_runtime, backend, None)
    ]


# Static PWA / icon assets must be reachable WITHOUT the remote-access auth
# cookie. iOS "Add to Home Screen" fetches the apple-touch-icon + manifest in a
# context that doesn't carry the session, so gating them makes the installed app
# fall back to a generated letter placeholder ("V") instead of the real icon.
# These are non-sensitive static files (app icon, manifest, brand logo/favicon).
_PWA_PUBLIC_ASSETS = frozenset(
    {
        "/manifest.webmanifest",
        "/apple-touch-icon.png",
        "/icon-192.png",
        "/icon-512.png",
        "/logo.png",
    }
)


def _remote_auth_exempt_path() -> bool:
    path = request.path
    return (
        path == "/health"
        or path == "/auth/login"
        or path == "/auth/callback"
        or path == "/api/mcp/oauth/callback"
        or path == "/auth/show-identity/callback"
        or path == "/auth/logout"
        or path == "/api/session"
        or path == "/api/cloud/token"
        or path == "/api/csrf-token"
        or path.startswith("/assets/")
        or path.startswith(f"{_SHOW_RUNTIME_VENDOR_PREFIX}/")
        or path
        in {
            _SHOW_RUNTIME_PUBLIC_CLIENT_SHIM_PATH,
            _SHOW_RUNTIME_PUBLIC_REACT_REFRESH_SHIM_PATH,
        }
        or path.startswith("/p/")
        or path == "/favicon.ico"
        or path in _PWA_PUBLIC_ASSETS
    )


def _remote_auth_exempt_before_host_validation() -> bool:
    return (
        request.path
        in {
            "/auth/callback",
            "/api/mcp/oauth/callback",
            "/auth/logout",
            "/api/session",
            "/api/csrf-token",
        }
        or request.path.startswith("/assets/")
        or request.path.startswith(f"{_SHOW_RUNTIME_VENDOR_PREFIX}/")
        or request.path
        in {
            _SHOW_RUNTIME_PUBLIC_CLIENT_SHIM_PATH,
            _SHOW_RUNTIME_PUBLIC_REACT_REFRESH_SHIM_PATH,
        }
        or request.path == "/favicon.ico"
    )


def _is_top_level_page_load() -> bool:
    """Whether the browser named this request a top-level page load.

    Fetch Metadata says so; a fetch, an iframe, or a client without it does not
    qualify. A cookie set on this response is one WebKit never caps (see
    ``remote_access.SESSION_NAVIGATION_RENEW_AFTER_SECONDS``).
    """
    return (
        request.method == "GET"
        and request.headers.get("Sec-Fetch-Mode") == "navigate"
        and request.headers.get("Sec-Fetch-Dest") == "document"
    )


def _is_ui_static_request() -> bool:
    endpoint = request._request.scope.get("endpoint")
    return getattr(endpoint, "__name__", "") == "serve_static_compat_endpoint"


def _oauth_cookie_signature(secret: str, payload: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _oauth_device_hash(secret: str, device_id: str) -> str:
    return hmac.new(secret.encode("utf-8"), f"device:{device_id}".encode("utf-8"), hashlib.sha256).hexdigest()


def _oauth_device_id() -> str:
    """The caller's stable per-browser binding id from its device cookie (or None)."""
    return request.cookies.get(REMOTE_OAUTH_DEVICE_COOKIE_NAME) or ""


def _oauth_store_record_device_bound(secret: str, record: dict[str, Any] | None) -> bool:
    """True when the request's device cookie matches the handshake record's binding.

    The store-fallback (cookie-state desync path) is only safe when we can prove the
    callback comes from the same browser that started the flow. The device cookie is
    that proof: it is stable across the iOS authorize excursion and an attacker
    cannot present a victim's value.
    """
    expected = (record or {}).get("device_hash")
    device_id = _oauth_device_id()
    if not expected or not device_id:
        return False
    return hmac.compare_digest(str(expected), _oauth_device_hash(secret, device_id))


def _make_oauth_cookie(secret: str, payload: dict[str, Any]) -> str:
    payload_text = quote(json.dumps(payload, separators=(",", ":")), safe="")
    signature = _oauth_cookie_signature(secret, payload_text)
    return f"{payload_text}.{signature}"


def _read_oauth_cookie(secret: str, value: str | None) -> dict[str, Any] | None:
    if not value or "." not in value:
        return None
    payload_text, signature = value.rsplit(".", 1)
    if not hmac.compare_digest(signature, _oauth_cookie_signature(secret, payload_text)):
        return None
    try:
        payload = json.loads(unquote(payload_text))
    except Exception:
        return None
    if int(payload.get("exp", 0)) <= int(datetime.now().timestamp()):
        return None
    return payload if isinstance(payload, dict) else None


def _b64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(f"{value}{padding}")


def _make_oauth_state(secret: str, *, next_target: str, retry: bool = False, rid: str | None = None) -> str:
    payload = {
        "v": 1,
        "r": rid or secrets.token_urlsafe(18),
        "next": next_target,
        "retry": bool(retry),
        "exp": int(datetime.now().timestamp()) + REMOTE_OAUTH_HANDSHAKE_TTL_SECONDS,
    }
    payload_text = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signature = _b64url_encode(hmac.new(secret.encode("utf-8"), payload_text.encode("ascii"), hashlib.sha256).digest())
    return f"vr1.{payload_text}.{signature}"


def _read_oauth_state(secret: str, value: str | None) -> dict[str, Any] | None:
    if not value or not value.startswith("vr1."):
        return None
    try:
        _, payload_text, signature = value.split(".", 2)
    except ValueError:
        return None
    expected = _b64url_encode(hmac.new(secret.encode("utf-8"), payload_text.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        payload = json.loads(_b64url_decode(payload_text).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("v") != 1:
        return None
    if int(payload.get("exp", 0)) <= int(datetime.now().timestamp()):
        return None
    return payload


def _peek_oauth_state_rid(token: str | None) -> str | None:
    """Best-effort extract a vr1 state token's random id, for diagnostics only.

    Does NOT verify the HMAC — purely to compare which state a request carries.
    The ``r`` field is a single-use random nonce, not a secret.
    """
    if not token or not token.startswith("vr1."):
        return None
    try:
        payload = json.loads(_b64url_decode(token.split(".")[1]).decode("utf-8"))
        return (str(payload.get("r", ""))[:12]) or None
    except Exception:
        return None


def _safe_remote_redirect_target(value: Any) -> str:
    if not isinstance(value, str):
        return "/"
    target = value.strip()
    if not target.startswith("/") or target.startswith(("//", "/\\")):
        return "/"
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
        return "/"
    return urlunsplit(("", "", parsed.path or "/", parsed.query, ""))


def _strip_oauth_retry_param(value: str) -> str:
    target = _safe_remote_redirect_target(value)
    parsed = urlsplit(target)
    query = urlencode(
        [(key, val) for key, val in parse_qsl(parsed.query, keep_blank_values=True) if key != REMOTE_OAUTH_RETRY_PARAM]
    )
    return urlunsplit(("", "", parsed.path or "/", query, ""))


def _oauth_retry_requested(value: Any) -> bool:
    target = _safe_remote_redirect_target(value)
    return any(
        key == REMOTE_OAUTH_RETRY_PARAM and val == "1"
        for key, val in parse_qsl(urlsplit(target).query, keep_blank_values=True)
    )


def _add_oauth_retry_param(value: str) -> str:
    target = _strip_oauth_retry_param(value)
    parsed = urlsplit(target)
    params = parse_qsl(parsed.query, keep_blank_values=True)
    params.append((REMOTE_OAUTH_RETRY_PARAM, "1"))
    return urlunsplit(("", "", parsed.path or "/", urlencode(params), ""))


def _oauth_callback_arg(name: str) -> str | None:
    return request.args.get(name) or request.args.get(f"amp;{name}")


def _redirect_to_vibe_cloud_login(
    config: V2Config,
    *,
    next_target: Any | None = None,
):
    from vibe import remote_access

    cloud, custody = resolve_remote_access(config)
    if custody.error:
        return jsonify(_remote_failure({'error': custody.error})), 503
    code_verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    raw_next = (
        next_target
        if next_target is not None
        else (request.full_path if request.query_string else request.path)
    )
    next_target = _strip_oauth_retry_param(raw_next)
    rid = secrets.token_urlsafe(18)
    state = _make_oauth_state(
        cloud.signing_secret,
        next_target=next_target,
        retry=_oauth_retry_requested(raw_next),
        rid=rid,
    )
    nonce = secrets.token_urlsafe(24)
    redirect_uri = _remote_access_oauth_redirect_uri(config)
    # Stable per-browser binding id: reuse the existing device cookie so it stays
    # consistent across the iOS authorize excursion (it is NOT regenerated per flow,
    # unlike the handshake state), generating one only on first use.
    device_id = _oauth_device_id() or secrets.token_urlsafe(24)
    # Persist the handshake server-side keyed by the state id, so the callback can
    # recover the PKCE secrets by the signed URL state even when the cookie desyncs
    # (iOS standalone PWA runs authorize in a separate in-app-browser context). The
    # device_hash binds that recovery to this browser; the cookie below stays the
    # strong per-browser binding for normal browsers.
    remote_access.store_oauth_handshake(
        rid,
        nonce=nonce,
        code_verifier=code_verifier,
        next_target=next_target,
        device_hash=_oauth_device_hash(cloud.signing_secret, device_id),
        redirect_uri=redirect_uri,
    )
    oauth_cookie = _make_oauth_cookie(
        cloud.signing_secret,
        {
            "state": state,
            "nonce": nonce,
            "code_verifier": code_verifier,
            "next": next_target,
            "redirect_uri": redirect_uri,
            "exp": int(datetime.now().timestamp()) + REMOTE_OAUTH_HANDSHAKE_TTL_SECONDS,
        },
    )
    response = Response(status=302)
    response.headers["Location"] = remote_access.authorization_url(
        config,
        state,
        nonce,
        code_challenge,
        redirect_uri=redirect_uri,
    )
    response.set_cookie(
        REMOTE_OAUTH_COOKIE_NAME,
        oauth_cookie,
        httponly=True,
        secure=True,
        samesite="Lax",
        path="/",
        max_age=REMOTE_OAUTH_HANDSHAKE_TTL_SECONDS,
    )
    response.set_cookie(
        REMOTE_OAUTH_DEVICE_COOKIE_NAME,
        device_id,
        httponly=True,
        secure=True,
        samesite="Lax",
        path="/",
        max_age=REMOTE_OAUTH_DEVICE_TTL_SECONDS,
    )
    return response


def _restart_vibe_cloud_login_from_state(config: V2Config, state: str | None):
    cloud, custody = resolve_remote_access(config)
    if custody.error:
        return jsonify(_remote_failure({'error': custody.error})), 503
    payload = _read_oauth_state(cloud.signing_secret, state)
    if not payload or payload.get("retry"):
        return None
    next_target = _safe_remote_redirect_target(payload.get("next"))
    response = redirect(_add_oauth_retry_param(next_target))
    response.delete_cookie(REMOTE_OAUTH_COOKIE_NAME, path="/", secure=True, samesite="Lax")
    return response


# Error codes with dedicated copy in vibe/i18n (remote_access.oauth_error.*); any
# other code falls back to the generic "default_*" strings so an unexpected failure
# still renders a usable page.
_OAUTH_ERROR_PAGE_CODES = {
    "account_session_signed_out",
    "invalid_oauth_state",
    "oauth_exchange_failed",
    "remote_pairing_mismatch",
    "oauth_time_mismatch",
    "invalid_oauth_nonce",
}

_OAUTH_EXCHANGE_ERROR_PAGE_BY_REASON = {
    "invalid_instance_id": "remote_pairing_mismatch",
    "invalid_issuer": "remote_pairing_mismatch",
    "invalid_audience": "remote_pairing_mismatch",
    "expired_id_token": "oauth_time_mismatch",
    "immature_id_token": "oauth_time_mismatch",
}

_OAUTH_DIAGNOSTIC_DETAIL_MAX_CHARS = 240
_OAUTH_DIAGNOSTIC_SECRET_PATTERN = re.compile(
    r"(?i)(?P<key_quote>['\"]?)\b(?P<key>code_verifier|id_token|access_token|refresh_token|code|state|nonce)\b(?P=key_quote)"
    r"(?P<sep>\s*[=:]\s*|%3d)(?P<value_quote>['\"]?)[^&\s,;}]+(?P=value_quote)"
)


def _oauth_exchange_error_page_code(exc: BaseException) -> str:
    from vibe import remote_access

    if isinstance(exc, remote_access.OAuthCodeExchangeError):
        return _OAUTH_EXCHANGE_ERROR_PAGE_BY_REASON.get(exc.reason, "oauth_exchange_failed")
    return "oauth_exchange_failed"


def _sanitize_oauth_diagnostic_detail(value: str | None) -> str:
    if not value:
        return ""
    compact = " ".join(str(value).split())
    redacted = _OAUTH_DIAGNOSTIC_SECRET_PATTERN.sub(lambda match: f"{match.group('key')}=<redacted>", compact)
    if len(redacted) <= _OAUTH_DIAGNOSTIC_DETAIL_MAX_CHARS:
        return redacted
    return redacted[: _OAUTH_DIAGNOSTIC_DETAIL_MAX_CHARS - 1].rstrip() + "..."


def _oauth_exchange_error_diagnostics(exc: BaseException) -> tuple[str, dict[str, str]]:
    from vibe import remote_access

    error = _oauth_exchange_error_page_code(exc)
    if isinstance(exc, remote_access.OAuthCodeExchangeError):
        return error, {
            "reason": exc.reason,
            "detail": _sanitize_oauth_diagnostic_detail(exc.detail),
        }
    return error, {"reason": exc.__class__.__name__}


def _request_notice_language() -> str | None:
    """Choose one supported language across all field lines; leave fallback to admission."""
    headers = request.headers
    lines = (headers.getlist("Accept-Language") if hasattr(headers, "getlist")
             else [headers.get("Accept-Language", "")])
    best, best_quality = None, 0.0
    for line in lines:
        for item in line.lower().split(","):
            tag, separator, weight = item.partition(";")
            language = tag.strip().partition("-")[0]
            if language not in ("zh", "en"):
                continue
            quality = 1.0
            if separator:
                match = re.fullmatch(r"q=(0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)", weight.strip())
                if not match:
                    continue
                quality = float(match[1])
            if quality > best_quality:  # skip q=0 and keep the first equal preference
                best, best_quality = language, quality
    return best


def _request_ui_language() -> str:
    """Best-effort UI language for a pre-auth page, from the Accept-Language header.

    The Web UI persists its language only in localStorage (not a server-readable
    cookie), so Accept-Language is the available signal here — and it matches what
    the SPA's own navigator-based detection would pick. Falls back to English.
    """
    supported = set(get_supported_languages())
    for part in (request.headers.get("Accept-Language") or "").split(","):
        tag = part.split(";")[0].strip().lower()
        if not tag:
            continue
        if tag in supported:
            return tag
        primary = tag.split("-")[0]
        if primary in supported:
            return primary
    return "en"


def _oauth_error_diagnostics_text(diagnostics: dict[str, Any] | None) -> str:
    if not diagnostics:
        return ""
    fields = ("error", "reason", "detail", "time_utc", "host", "retry_path", "handshake_cookie_present")
    lines = []
    for key in fields:
        value = diagnostics.get(key)
        if value is None or value == "":
            continue
        lines.append(f"{key}: {value}")
    return "\n".join(lines)


def _render_oauth_error_html(
    error: str,
    *,
    retry_href: str,
    lang: str = "en",
    diagnostics: dict[str, Any] | None = None,
) -> str:
    """Render a branded, self-contained re-login page for a failed OAuth callback.

    Replaces the old raw-JSON dead-end: the user sees a plain-language reason and a
    single re-login button that navigates to ``retry_href`` (a sanitized same-origin
    path), which re-enters the login flow via the auth gate. Copy is served from
    ``vibe/i18n`` in ``lang``.
    """
    key = error if error in _OAUTH_ERROR_PAGE_CODES else "default"
    safe_lang = html.escape(lang, quote=True)
    safe_title = html.escape(t(f"remote_access.oauth_error.{key}_title", lang))
    safe_message = html.escape(t(f"remote_access.oauth_error.{key}_body", lang))
    safe_button = html.escape(t("remote_access.oauth_error.sign_in_again", lang))
    safe_href = html.escape(retry_href or "/", quote=True)
    safe_code = html.escape(error)
    diagnostics_text = _oauth_error_diagnostics_text(diagnostics)
    diagnostics_block = ""
    if diagnostics_text:
        safe_diagnostics_summary = html.escape(t("remote_access.oauth_error.diagnostics_summary", lang))
        safe_diagnostics_hint = html.escape(t("remote_access.oauth_error.diagnostics_hint", lang))
        safe_diagnostics = html.escape(diagnostics_text)
        diagnostics_block = f"""
        <details class="oauth-error-details">
          <summary>{safe_diagnostics_summary}</summary>
          <pre>{safe_diagnostics}</pre>
          <p>{safe_diagnostics_hint}</p>
        </details>"""
    hint = ""
    if error == "invalid_oauth_state":
        hint = f'<p class="oauth-error-hint">{html.escape(t("remote_access.oauth_error.cookie_hint", lang))}</p>'
    return f"""<!doctype html>
<html lang="{safe_lang}">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta name="robots" content="noindex">
    <title>{safe_title}</title>
    <style>
      :root {{
        color-scheme: light;
        font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
        background: #f6f7f9;
        color: #172033;
      }}
      body {{ margin: 0; min-height: 100vh; }}
      .oauth-error-shell {{
        min-height: 100vh;
        display: flex;
        align-items: center;
        justify-content: center;
        padding: 32px 18px;
        box-sizing: border-box;
      }}
      .oauth-error-panel {{
        width: min(460px, 100%);
        border: 1px solid rgba(23, 32, 51, 0.12);
        border-radius: 18px;
        background: rgba(255, 255, 255, 0.96);
        padding: clamp(28px, 6vw, 40px);
        box-shadow: 0 24px 80px rgba(23, 32, 51, 0.10);
        box-sizing: border-box;
        text-align: center;
      }}
      .oauth-error-eyebrow {{
        color: #526078;
        font-size: 13px;
        font-weight: 760;
        letter-spacing: 0.12em;
        text-transform: uppercase;
      }}
      .oauth-error-panel h1 {{
        margin: 14px 0 0;
        font-size: clamp(24px, 6vw, 32px);
        line-height: 1.12;
        letter-spacing: 0;
      }}
      .oauth-error-panel p {{
        margin: 14px 0 0;
        line-height: 1.65;
        color: #526078;
      }}
      .oauth-error-hint {{ font-size: 13px; }}
      .oauth-error-actions {{ margin-top: 26px; }}
      .oauth-error-button {{
        display: inline-block;
        height: 44px;
        padding: 0 24px;
        border-radius: 12px;
        /* The product's lead button in the light theme, as on the bound-address
           page (vibe/bound_address_notice.py): one look for these static pages. */
        background: #10b981;
        color: #fff;
        font: 700 15px/44px ui-sans-serif, system-ui;
        text-decoration: none;
        box-shadow: 0 0 20px -4px rgba(91, 255, 160, 0.6);
      }}
      .oauth-error-button:hover {{ background: #0ea372; }}
      .oauth-error-code {{
        margin-top: 22px;
        font: 12px/1.4 ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
        color: #94a3b8;
      }}
      .oauth-error-details {{
        margin-top: 22px;
        border: 1px solid rgba(23, 32, 51, 0.10);
        border-radius: 12px;
        background: #f8fafc;
        text-align: left;
      }}
      .oauth-error-details summary {{
        cursor: pointer;
        padding: 12px 14px;
        color: #334155;
        font-size: 13px;
        font-weight: 720;
      }}
      .oauth-error-details pre {{
        margin: 0;
        padding: 0 14px 12px;
        color: #334155;
        font: 12px/1.55 ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
        white-space: pre-wrap;
        overflow-wrap: anywhere;
        user-select: all;
      }}
      .oauth-error-details p {{
        margin: 0;
        padding: 0 14px 14px;
        color: #64748b;
        font-size: 12px;
        line-height: 1.5;
      }}
    </style>
  </head>
  <body>
    <main class="oauth-error-shell">
      <section class="oauth-error-panel">
        <div class="oauth-error-eyebrow">Avibe</div>
        <h1>{safe_title}</h1>
        <p>{safe_message}</p>
        {hint}
        <div class="oauth-error-actions">
          <a class="oauth-error-button" href="{safe_href}">{safe_button}</a>
        </div>
        <div class="oauth-error-code">{safe_code}</div>
        {diagnostics_block}
      </section>
    </main>
  </body>
</html>
"""


_OAUTH_DIAG_LOG_INTERVAL_SECONDS = 60.0
_oauth_diag_log_lock = threading.Lock()
# key -> [window_start_monotonic, suppressed_count]
_oauth_diag_log_state: dict[str, list[float]] = {}


def _log_oauth_diag(key: str, message: str, *args: Any, exc_info: BaseException | None = None) -> None:
    """Emit an unauthenticated-reachable OAuth diagnostic at WARNING, rate-limited
    per ``key`` (~once / ``_OAUTH_DIAG_LOG_INTERVAL_SECONDS``).

    The OAuth callback is reachable without auth, so a flood of invalid callbacks
    would otherwise grow the (unrotated) service log without bound. Suppressed hits
    are counted and folded into the next emitted line so the signal isn't lost.
    """
    now = time.monotonic()
    with _oauth_diag_log_lock:
        window_start, suppressed = _oauth_diag_log_state.get(key, (0.0, 0))
        if window_start and now - window_start < _OAUTH_DIAG_LOG_INTERVAL_SECONDS:
            _oauth_diag_log_state[key] = [window_start, suppressed + 1]
            return
        _oauth_diag_log_state[key] = [now, 0]
    extra = f" [+{int(suppressed)} suppressed in {int(_OAUTH_DIAG_LOG_INTERVAL_SECONDS)}s]" if suppressed else ""
    logger.warning(message + extra, *args, exc_info=exc_info)


def _log_oauth_callback_failure(stage: str, exc: BaseException) -> None:
    """Log one failed OAuth callback stage so the cause stays attributable.

    ``OAuthCodeExchangeError`` is the expected shape: it carries its own reason
    and detail, and any unauthenticated caller can produce one at will. Anything
    else is a bug or an environment fault (a locked, full, or read-only database
    all arrive as a bare ``OperationalError``) whose only remaining description
    is the traceback. Those get one — in the service log, never in the response,
    which still exposes just the exception class name — plus a rate-limit budget
    of their own, so a flood of bad codes cannot suppress the line that matters.
    """

    from vibe import remote_access

    expected = isinstance(exc, remote_access.OAuthCodeExchangeError)
    reason = exc.reason if expected else exc.__class__.__name__
    _log_oauth_diag(
        f"{stage}_{'rejected' if expected else 'error'}",
        "vibe cloud oauth %s failed: reason=%s",
        stage,
        reason,
        # The exception object, not ``True``: ``True`` reads ambient
        # ``sys.exc_info()`` and silently logs nothing outside a live handler.
        exc_info=None if expected else exc,
    )


def _oauth_callback_error_response(
    error: str,
    *,
    next_target: Any,
    status: int = 400,
    diagnostics: dict[str, Any] | None = None,
):
    """Build the HTML re-login response for a failed OAuth callback.

    Clears any stale handshake cookie so "Sign in again" starts a clean flow, and
    strips the auto-retry marker from ``next_target`` so the retry gets a fresh
    attempt (plus one silent auto-retry) instead of immediately failing again.
    """
    # Diagnostic only: whether the handshake cookie reached us at all is the key
    # signal for cookie-loss cases (e.g. iOS standalone PWA). No token values are
    # logged — only presence and a few non-secret request hints. Rate-limited
    # because this path is unauthenticated and could be flooded.
    _log_oauth_diag(
        "callback_rejected",
        "oauth callback rejected: error=%s handshake_cookie_present=%s ua=%r sec_fetch_site=%s",
        error,
        bool(request.cookies.get(REMOTE_OAUTH_COOKIE_NAME)),
        (request.headers.get("User-Agent") or "")[:140],
        request.headers.get("Sec-Fetch-Site") or "",
    )
    retry_href = _strip_oauth_retry_param(next_target if isinstance(next_target, str) else "/")
    diagnostic_payload: dict[str, Any] = {
        "error": error,
        "time_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "host": request.host,
        "retry_path": retry_href,
        "handshake_cookie_present": str(bool(request.cookies.get(REMOTE_OAUTH_COOKIE_NAME))).lower(),
    }
    if diagnostics:
        diagnostic_payload.update(diagnostics)
    response = Response(
        _render_oauth_error_html(
            error,
            retry_href=retry_href,
            lang=_request_ui_language(),
            diagnostics=diagnostic_payload,
        ),
        status=status,
        mimetype="text/html; charset=utf-8",
    )
    response.headers["Cache-Control"] = "no-store"
    response.delete_cookie(REMOTE_OAUTH_COOKIE_NAME, path="/", secure=True, samesite="Lax")
    return response


# --- Unauthenticated /auth rate limiting -----------------------------------
#
# The login-start redirect and /auth/callback are reachable without a session, so
# a flood of unauthenticated requests is the *root* of the resource-growth concerns
# on this path. A per-client fixed-window limiter bounds that flood at the door, so
# the downstream handshake store and diagnostics stay bounded without each needing
# its own guard. (The per-store cap and per-log throttles remain as cheap backstops.)
_AUTH_RATELIMIT_WINDOW_SECONDS = 60.0
_AUTH_RATELIMIT_MAX_PER_WINDOW = 60  # a real login spends a handful; this only stops floods
_AUTH_RATELIMIT_MAX_TRACKED_CLIENTS = 4096
_auth_ratelimit_lock = threading.Lock()
# Bounded LRU of client -> [window_start_monotonic, count]; the least-recently-seen
# entry is evicted once the table is full, so the table can't grow without bound.
_auth_ratelimit: OrderedDict[str, list[float]] = OrderedDict()


def _auth_client_id() -> str:
    """Client identity for rate limiting.

    Trust forwarded client IPs only on proxy paths we explicitly trust: the
    configured trusted proxy chain with an accepted forwarded host, or the local
    Cloudflare tunnel peer. A direct peer reaching the origin port could
    otherwise set/rotate forwarded headers to dodge the limit, so for such peers
    we key on the real connecting address instead.
    """
    direct_ingress = getattr(request, "direct_ingress", None)
    if direct_ingress is not None:
        # The socket peer is this process's own relay; key on the transport peer.
        return f"direct:{direct_ingress.get('peer') or 'unknown'}"

    if _has_trusted_forwarded_metadata() and _trusted_forwarded_host() is not None:
        forwarded_client = _trusted_forwarded_client_address()
        if forwarded_client is not None:
            return f"xff:{forwarded_client.compressed}"

    forwarded = (request.headers.get("CF-Connecting-IP") or "").strip()
    if forwarded and _is_loopback_peer():
        return f"cf:{forwarded}"
    return f"peer:{(request.remote_addr or 'unknown').strip()}"


def _auth_rate_limited() -> bool:
    """True when the caller has exceeded the unauthenticated /auth request budget."""
    client = _auth_client_id()
    now = time.monotonic()
    with _auth_ratelimit_lock:
        bucket = _auth_ratelimit.get(client)
        if bucket is None or now - bucket[0] >= _AUTH_RATELIMIT_WINDOW_SECONDS:
            # New or rolled-over window. Hard-bound the table before admitting a
            # genuinely new client (evict the least-recently-seen).
            if client not in _auth_ratelimit:
                while len(_auth_ratelimit) >= _AUTH_RATELIMIT_MAX_TRACKED_CLIENTS:
                    _auth_ratelimit.popitem(last=False)
            _auth_ratelimit[client] = [now, 1]
            _auth_ratelimit.move_to_end(client)
            return False
        if bucket[1] >= _AUTH_RATELIMIT_MAX_PER_WINDOW:
            return True
        bucket[1] += 1
        _auth_ratelimit.move_to_end(client)
        return False


def _auth_rate_limit_response():
    """Minimal 429 for an abusive unauthenticated /auth client (no per-request work)."""
    response = Response("Too Many Requests", status=429, mimetype="text/plain; charset=utf-8")
    response.headers["Retry-After"] = str(int(_AUTH_RATELIMIT_WINDOW_SECONDS))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.before_request
async def start_api_request_timer():
    if request.path.startswith("/api/"):
        g.api_request_started_at = time.perf_counter()
    return None


@app.before_request
async def reject_disabled_model_hub_api():
    """Keep the unreleased Model Hub REST surface dormant by default."""

    from config.v2_config import is_model_hub_enabled

    if request.method == "GET" and request.path == "/api/models/bots":
        return None  # The roster still reports why there is no supply. Normal authorization follows.
    if request.path.startswith("/api/models/") and not is_model_hub_enabled():
        # The lazy service import can be cold on the first disabled request.
        return await asyncio.to_thread(_disabled_model_hub_response)
    return None


def _disabled_model_hub_response():
    from core.handlers.model_hub.service import CONTRACT_VERSION

    return jsonify({"ok": False, "contract_version": CONTRACT_VERSION, "error": "feature_disabled"}), 404


def _migration_refusal():
    response, status = _coded_error_response('database_migrating', 'database_migrating', 503)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Retry-After'] = '1'
    return response, status


@app.before_request
def enforce_remote_access_cookie():
    from vibe import runtime
    from vibe.authorization import http_authorization_policy

    if http_authorization_policy(request.method, request.path).direct_loopback_only:
        if not _is_direct_loopback_connection():
            return jsonify({"ok": False, "error": "direct_loopback_required"}), 403
    # Even reading a session may bootstrap SQLite, refresh a grant or write
    # device state. Refuse before the auth exemptions and before parsing cookies.
    storage_route = request.path.startswith(('/api/', '/show/', '/p/', '/auth/', '/remote/claim/'))
    if storage_route and runtime.database_migration_in_progress():
        return _migration_refusal()
    if (
        request.method == "GET"
        and request.path in {"/health", "/api/vault/agent/status"}
        and _is_direct_loopback_connection()
    ):
        from vibe.authorization import instance_owner_context

        g.authorization_context = instance_owner_context()
        return None
    from vibe import remote_access

    # Authorization refresh may update instance_kind. Keep its detached config;
    # host checks without a session need only immutable network inputs.
    cookie = request.cookies.get(remote_access.SESSION_COOKIE_NAME)
    non_recovering_status_read = request.method == "GET" and request.path == "/api/vault/agent/status"
    config = _load_remote_access_config(recover=not non_recovering_status_read, network_only=not cookie)
    if request.path == "/remote/claim/callback":
        # Never route a credential-bearing callback through ordinary login's `next` URL.
        from vibe.personal_claim_client import local_origin

        if not local_origin(request.host_url.rstrip("/")) or not _is_local_request(config):
            return jsonify({"state": "error", "code": "invalid_return"}), 403
    markdown_show_request = _is_private_show_page_markdown_request()
    if _remote_auth_exempt_before_host_validation():
        return None
    from vibe.authorization import context_from_session_payload, instance_owner_context

    local_request = _is_local_request(config)
    docker_probe_request = _is_trusted_docker_loopback_probe()
    from vibe.ui_mobile_routes import canonical_device_route, is_device_route, retired_device_response, retired_device_route

    channel_route = browser_account_route = False
    if device_channel_release.SHIPS_V1:
        from vibe.ui_device_channel_routes import CHANNEL_NATIVE_ROUTES
        from vibe.ui_browser_channel_routes import TICKET_ROUTE
        route = (request.method, request.path)
        if device_channel_release.browser_account_channel_enabled():
            from vibe.ui_browser_account_channel import CONNECTION_METHODS, CONNECTION_PATH

            browser_account_route = request.path == CONNECTION_PATH and request.method in CONNECTION_METHODS
        channel_route = browser_account_route or route in CHANNEL_NATIVE_ROUTES or (
            device_channel_release.SHIPS_BROWSER_CONNECTION
            and not device_channel_release.browser_account_channel_enabled()
            and route == TICKET_ROUTE
        )
    if channel_route or is_device_route(request.method, request.path):
        if channel_route:
            canonical = (request._request.scope.get('raw_path') == request.path.encode('ascii')
                         and not request._request.scope.get('query_string'))
        elif device_channel_release.SHIPS_V1:
            canonical = retired_device_route(request._request)
        else:
            canonical = canonical_device_route(request._request)
        if not canonical:
            return jsonify({"ok": False, "code": "device_unauthorized"}), 401
        # Keep the existing origin-host fence, then delegate authentication to
        # the device handler. This route never receives browser Owner authority.
        if config is None:
            if not (local_request or docker_probe_request):
                return jsonify({"ok": False, "error": "remote_access_config_unavailable"}), 503
        elif _is_remote_access_request(config):
            if _remote_access_public_url_invalid(config) or not config.remote_access.vibe_cloud.enabled:
                return jsonify({"ok": False, "error": "remote_access_disabled"}), 503
        elif not (local_request or docker_probe_request or (
            binding_state(config) is BindingState.UNBOUND and _is_loopback_origin_proxy_request()
        )):
            return jsonify({"ok": False, "error": "remote_access_host_mismatch"}), 503
        # The long GET holds the admission budget. Its bounded POST stream and
        # CORS preflight do not spend the shared login budget on every frame.
        if (not browser_account_route or request.method == "GET") and _auth_rate_limited():
            return _auth_rate_limit_response()
        g.mobile_device_route = True
        if device_channel_release.SHIPS_V1 and not channel_route:
            return retired_device_response()
        return None
    if config is None:
        if local_request or docker_probe_request:
            g.authorization_context = instance_owner_context()
            return None
        return jsonify({"ok": False, "error": "remote_access_config_unavailable"}), 503
    if _remote_access_public_url_invalid(config) and not (local_request or docker_probe_request):
        return jsonify({"ok": False, "error": "remote_access_public_url_invalid"}), 503
    remote_request = _is_remote_access_request(config)
    if _is_show_page_response_path(request.path):
        request._request.state.show_remote = remote_request
    if not remote_request:
        if binding_state(config) is BindingState.UNBOUND and _is_loopback_origin_proxy_request():
            g.authorization_context = instance_owner_context()
            return None
        if not local_request and not docker_probe_request:
            return jsonify({"ok": False, "error": "remote_access_host_mismatch"}), 503
        g.authorization_context = instance_owner_context()
        return None
    if _remote_auth_exempt_path():
        return None

    if not config.remote_access.vibe_cloud.enabled:
        return jsonify({"ok": False, "error": "remote_access_disabled"}), 503
    cloud, custody = resolve_remote_access(config)
    if custody.error:
        return jsonify(_remote_failure({'ok': False, 'error': custody.error})), 503
    if not cloud.session_secret:
        return jsonify({"ok": False, "error": "remote_access_session_secret_missing"}), 503
    if not storage_route and cookie and runtime.database_migration_in_progress():
        # The public SPA requires no principal. Do not grant access to private
        # readiness/progress on the strength of an unverified cookie.
        if _is_ui_static_request():
            return None
        return _migration_refusal()
    stream_path = re.fullmatch(r"/show/([^/]+)/(?:__show/events|__events)/*", request.path)
    workbench_stream = request.method == "GET" and request.path == "/api/events"
    if workbench_stream or (stream_path and request.method == "GET" and request.args.get("stream") == "1"):
        from vibe.show_live_authority import InstanceStreamFence, ShowAccessEnded, ShowFence

        try:
            if workbench_stream:
                fence = InstanceStreamFence.admit(cookie, _effective_normalized_host())
                g.workbench_stream_fence = fence
            else:
                fence = ShowFence.remote(stream_path[1], cookie, _effective_normalized_host())
                g.show_stream_fence = fence
            identity, resolution = fence.identity, fence.resolution
        except ShowAccessEnded as exc:
            identity, resolution = None, remote_access.AuthorizationResolution(exc.state)
        except Exception:
            identity, resolution = None, remote_access.AuthorizationResolution("unavailable")
    else:
        identity = remote_access.parse_session_identity(config, cookie, allow_revoked=True)
        resolution = remote_access.resolve_current_authorization(config, identity) if identity else None
    if resolution is not None:
        if resolution.state == "revoked":
            if _is_ui_static_request():
                g.remote_session_identity = identity
                g.remote_authorization_resolution = resolution
                return None
            if markdown_show_request:
                return _show_page_markdown_error_response("forbidden", 403)
            return _browser_compatible_guard_refusal("error", "remote_access_revoked")
        if resolution.state == "unavailable":
            if _is_ui_static_request():
                g.remote_session_identity = identity
                g.remote_authorization_resolution = resolution
                return None
            return jsonify(
                {"ok": False, "error": "remote_access_authorization_unavailable"}
            ), 503
        payload = resolution.payload if resolution.current else None
    else:
        resolution = None
        payload = None
    if payload is not None:
        context = context_from_session_payload(payload)
        g.authorization_context = context
        g.remote_session_identity = identity
        g.remote_session_payload = payload
        g.proof_config = config
        g.remote_authorization_resolution = resolution
        _note_remote_path_use(identity, owner=context.is_instance_owner)
        if remote_access.session_needs_renewal(
            payload,
            instance_kind=config.remote_access.vibe_cloud.instance_kind,
            renew_after=(
                remote_access.SESSION_NAVIGATION_RENEW_AFTER_SECONDS
                if _is_top_level_page_load()
                else remote_access.SESSION_RENEW_AFTER_SECONDS
            ),
        ):
            g.remote_session_renew = payload
        return None
    # The SPA shell is non-sensitive and its APIs remain protected. Serving it
    # lets AuthGuard keep an iOS Home-Screen cold launch on the installed app's
    # origin instead of automatically crossing into an OAuth browser sheet.
    if _is_ui_static_request():
        return None
    if markdown_show_request:
        return _show_page_markdown_error_response("authentication_required", 401)
    if _wants_page(request._request):
        target = request.full_path if request.query_string else request.path
        return redirect(f"/auth/login?{urlencode({'next': _safe_remote_redirect_target(target)})}")
    return _browser_compatible_guard_refusal("error", "remote_access_login_required", status=401)


def _request_authorization_context(context: Any = None):
    if context is not None:
        return context
    try:
        resolved = getattr(g, "authorization_context", None)
    except (LookupError, RuntimeError):
        resolved = None
    return resolved


def _has_runtime_management_access(context: Any) -> bool:
    return bool(context is not None and context.can_manage_instance)


def _access_administration_forbidden(context: Any = None):
    """Return a 403 response unless the caller may administer instance access.

    The route policy table (``authorization._ACCESS_ADMINISTRATION_HTTP_RULES``)
    is one layer; this is the one that travels with the handler, so a route
    re-registered under a different path keeps the gate. Both answer the same
    question: may this caller change who reaches the instance? The member set is
    cloud allowlist entries *and* multi-platform IM bound users, so IM bind codes
    and bound-user mutation are member management.
    """

    resolved = _request_authorization_context(context)
    if resolved is not None and resolved.can_manage_access_members:
        return None
    return jsonify({"ok": False, "error": "instance_access_forbidden"}), 403


def _runtime_record_session_id(record: Any) -> str | None:
    if not isinstance(record, Mapping):
        return None
    value = str(record.get("session_id") or "").strip()
    return value or None


def _runtime_record_agent_refs(record: Any) -> tuple[str | None, str | None]:
    if not isinstance(record, Mapping):
        return None, None
    agent_id = str(record.get("agent_id") or "").strip() or None
    agent_name = str(record.get("agent_name") or "").strip() or None
    return agent_id, agent_name


def _runtime_record_visible(context: Any, record: Any, *, connection: Any | None = None) -> bool:
    """Return whether a Project-bound Agent runtime record is authorized.

    Instance managers see every record. Other roles must pass both the Project ACL for
    the bound session (when one exists) and the Agent ACL for the selected
    Agent (when one exists). Harness definitions and runs intentionally do not
    use this helper because Harness has no additional resource ACL in this MVP.
    """

    if context is None:
        return False
    if _has_runtime_management_access(context):
        return True
    session_id = _runtime_record_session_id(record)
    agent_id, agent_name = _runtime_record_agent_refs(record)
    if session_id is None and agent_id is None and agent_name is None:
        return False
    if session_id is not None and not _project_session_access_allowed(context, session_id, "editor"):
        return False
    if agent_id is None and agent_name is None:
        return True
    from core.vibe_agents import VibeAgentAccessError, ensure_agent_selection_access

    def _check(conn: Any) -> bool:
        try:
            ensure_agent_selection_access(
                conn,
                agent_name=agent_name,
                agent_id=agent_id,
                user_context=context,
            )
        except VibeAgentAccessError:
            return False
        return True

    if connection is not None:
        return _check(connection)
    engine = _projects_engine()
    with engine.connect() as conn:
        return _check(conn)


def _filter_runtime_records(context: Any, records: list[Any] | tuple[Any, ...] | None) -> list[Any]:
    return [record for record in (records or []) if _runtime_record_visible(context, record)]


def _running_agent_counts(agents: list[Any] | tuple[Any, ...] | None) -> dict[str, Any]:
    """Recompute the frozen RunningAgentCounts shape from authorized rows."""

    states = {"active": 0, "idle": 0, "orphan": 0}
    by_backend: dict[str, int] = {}
    rows = [row for row in (agents or []) if isinstance(row, Mapping)]
    for row in rows:
        state = str(row.get("state") or "")
        if state in states:
            states[state] += 1
        backend = str(row.get("backend") or "").strip()
        if backend:
            by_backend[backend] = by_backend.get(backend, 0) + 1
    return {
        "total": len(rows),
        "active": states["active"],
        "idle": states["idle"],
        "orphan": states["orphan"],
        "by_backend": by_backend,
    }


def _authorized_graph_payload(context: Any, payload: dict[str, Any]) -> dict[str, Any]:
    if _has_runtime_management_access(context):
        return payload
    from core.services.agent_graph import _counts as graph_counts

    visible_nodes = _filter_runtime_records(context, payload.get("nodes") or [])
    visible_ids = {
        str(node.get("session_id") or "")
        for node in visible_nodes
        if node.get("session_id")
    }
    payload["nodes"] = visible_nodes
    payload["edges"] = [
        edge
        for edge in (payload.get("edges") or [])
        if (
            edge.get("kind") == "trigger"
            and str(edge.get("to") or "") in visible_ids
        )
        or (
            edge.get("kind") != "trigger"
            and str(edge.get("from") or "") in visible_ids
            and str(edge.get("to") or "") in visible_ids
        )
    ]
    visible_trigger_ids = {
        str(edge.get("from") or "").removeprefix("def:")
        for edge in payload["edges"]
        if edge.get("kind") == "trigger"
    }
    payload["trigger_nodes"] = [
        node
        for node in (payload.get("trigger_nodes") or [])
        if str(node.get("definition_id") or "") in visible_trigger_ids
    ]
    payload["counts"] = graph_counts(visible_nodes)
    return payload


def _require_runtime_record(context: Any, record: Any, *, not_found: tuple[dict[str, Any], int]):
    if record is None:
        return not_found
    if not _runtime_record_visible(context, record):
        return not_found
    return None


@app.before_request
async def enforce_instance_role_capabilities():
    if getattr(g, "mobile_device_route", False):
        return None
    if _remote_auth_exempt_path():
        return None
    from vibe.authorization import (
        InstanceAuthorizationError,
        http_authorization_policy,
        require_instance_role,
    )

    policy = http_authorization_policy(
        request.method,
        request.path,
    )
    g.http_authorization_policy = policy
    minimum_role = policy.minimum_role
    if minimum_role is None:
        return None
    try:
        context = getattr(g, "authorization_context", None)
    except (LookupError, RuntimeError):
        # This helper is also exercised by pure policy tests outside a request.
        context = None
    try:
        if context is None:
            raise InstanceAuthorizationError(minimum_role)
        require_instance_role(context, minimum_role)
    except InstanceAuthorizationError:
        if request.method == 'POST' and request.path.endswith('/restore'):
            resource = _project_access_resource(request.path)
            if resource and resource[0] == 'session' and is_partner_topic(resource[1]):
                return jsonify({'code': 'not_found'}), 404
        if _context_owner_path(request.path):
            return _editor_refusal("not_owner", error="instance_access_forbidden", required_role=minimum_role)
        return jsonify({"ok": False, "error": "instance_access_forbidden", "required_role": minimum_role}), 403
    return None


def _permissions_error_response(error: Exception):
    from storage.migrations import ServiceUpdatePending
    from vibe import permissions

    if isinstance(error, ServiceUpdatePending):
        raise error

    if isinstance(error, permissions.PermissionsNotPairedError):
        return jsonify({"ok": False, "error": "permissions_not_paired"}), 409
    if isinstance(error, permissions.PermissionsPairingChangedError):
        return jsonify({"ok": False, "error": "permissions_pairing_changed"}), 409
    if isinstance(error, permissions.PermissionsUnavailableError):
        return jsonify(
            {"ok": False, "error": "permissions_unavailable", "offline": True}
        ), 503
    if isinstance(error, permissions.PermissionsBackendError):
        return jsonify({"ok": False, **error.payload}), error.status
    if isinstance(error, permissions.PermissionsInvalidResponseError):
        return jsonify({"ok": False, "error": str(error)}), 502
    if isinstance(error, permissions.PermissionsInvalidRequestError):
        return jsonify({"ok": False, "error": str(error)}), 422
    logger.warning("Permissions request failed: %s", error.__class__.__name__)
    return jsonify({"ok": False, "error": "permissions_unavailable"}), 503


def _permissions_mutation_payload(
    payload: Any,
    allowed_keys: set[str],
    item_shapes: dict[str, frozenset[str]],
):
    if not isinstance(payload, dict) or set(payload) != allowed_keys:
        return None
    expected_instance_id = payload.get("if_match_instance_id")
    if not isinstance(expected_instance_id, str) or not expected_instance_id:
        return None
    for field, allowed_item_keys in item_shapes.items():
        items = payload.get(field)
        if not isinstance(items, list) or any(
            not isinstance(item, dict) or set(item) != allowed_item_keys
            for item in items
        ):
            return None
    return payload


def _resource_access_mutation_payload(payload: Any):
    if not isinstance(payload, dict) or set(payload) != {
        "access_level",
        "group_ids",
        "if_match_revision",
        "if_match_instance_id",
    }:
        return None
    access_level = payload.get("access_level")
    group_ids = payload.get("group_ids")
    revision = payload.get("if_match_revision")
    instance_id = payload.get("if_match_instance_id")
    if (
        access_level not in {"private", "public", "scope"}
        or not isinstance(group_ids, list)
        or any(not isinstance(group_id, str) or not group_id.strip() for group_id in group_ids)
        or len(group_ids) != len(set(group_ids))
        or not isinstance(revision, int)
        or isinstance(revision, bool)
        or revision < 0
        or not isinstance(instance_id, str)
        or not instance_id
    ):
        return None
    if (access_level == "scope") != bool(group_ids):
        return None
    return payload


@app.get("/api/permissions", include_in_schema=False)
async def current_instance_permissions_get(starlette_request: FastAPIRequest):
    async def handler():
        from vibe import permissions

        authorization_context = getattr(g, "authorization_context", None)
        if authorization_context is None or not authorization_context.can_read_instance:
            return jsonify({"ok": False, "error": "instance_access_forbidden"}), 403
        try:
            result = await asyncio.to_thread(permissions.get_current_permissions)
            response = jsonify(permissions.response_payload(result))
            response.headers["Cache-Control"] = "private, no-store"
            return response
        except Exception as error:
            return _permissions_error_response(error)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.put("/api/permissions/authorized-users", include_in_schema=False)
async def current_instance_permissions_authorized_users_put(
    starlette_request: FastAPIRequest,
):
    async def handler():
        from vibe import permissions

        authorization_context = getattr(g, "authorization_context", None)
        if authorization_context is None or not authorization_context.can_manage_access_members:
            return jsonify({"ok": False, "error": "instance_access_forbidden"}), 403
        try:
            body = await starlette_request.body()
            raw_payload = await starlette_request.json() if body else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            raw_payload = None
        payload = _permissions_mutation_payload(
            raw_payload,
            {"entries", "if_match_revision", "if_match_instance_id"},
            {"entries": frozenset({"kind", "value", "role"})},
        )
        if payload is None:
            return jsonify({"ok": False, "error": "invalid_request"}), 422
        try:
            result = await asyncio.to_thread(
                permissions.replace_authorized_users, payload, ui_language=_request_notice_language()
            )
            return jsonify(result)
        except Exception as error:
            return _permissions_error_response(error)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.put("/api/permissions/projects/{project_id}/access", include_in_schema=False)
async def current_instance_permissions_project_access_put(
    project_id: str,
    starlette_request: FastAPIRequest,
):
    async def handler():
        from vibe import permissions

        authorization_context = getattr(g, "authorization_context", None)
        if authorization_context is None or not authorization_context.can_manage_instance:
            return jsonify({"ok": False, "error": "instance_access_forbidden"}), 403
        try:
            body = await starlette_request.body()
            raw_payload = await starlette_request.json() if body else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            raw_payload = None
        payload = _permissions_mutation_payload(
            raw_payload,
            {"mode", "bindings", "if_match_revision", "if_match_instance_id"},
            {
                "bindings": frozenset(
                    {"principal_kind", "principal_value", "access_role"}
                )
            },
        )
        if payload is None:
            return jsonify({"ok": False, "error": "invalid_request"}), 422
        try:
            result = await asyncio.to_thread(
                permissions.update_project_access,
                project_id,
                payload,
            )
            return jsonify(result)
        except Exception as error:
            return _permissions_error_response(error)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.get(
    "/api/permissions/resources/{resource_kind}/{resource_id}/access",
    include_in_schema=False,
)
async def current_instance_permissions_resource_access_get(
    resource_kind: str,
    resource_id: str,
    starlette_request: FastAPIRequest,
):
    async def handler():
        from vibe import permissions

        authorization_context = getattr(g, "authorization_context", None)
        if authorization_context is None or not authorization_context.can_read_instance:
            return jsonify({"ok": False, "error": "instance_access_forbidden"}), 403
        try:
            result = await asyncio.to_thread(
                permissions.get_resource_access,
                resource_kind,
                resource_id,
            )
            response = jsonify(result)
            response.headers["Cache-Control"] = "private, no-store"
            return response
        except Exception as error:
            return _permissions_error_response(error)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.put(
    "/api/permissions/resources/{resource_kind}/{resource_id}/access",
    include_in_schema=False,
)
async def current_instance_permissions_resource_access_put(
    resource_kind: str,
    resource_id: str,
    starlette_request: FastAPIRequest,
):
    async def handler():
        from vibe import permissions

        authorization_context = getattr(g, "authorization_context", None)
        if authorization_context is None or not authorization_context.can_manage_instance:
            return jsonify({"ok": False, "error": "instance_access_forbidden"}), 403
        try:
            body = await starlette_request.body()
            raw_payload = await starlette_request.json() if body else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            raw_payload = None
        payload = _resource_access_mutation_payload(raw_payload)
        if payload is None:
            return jsonify({"ok": False, "error": "invalid_request"}), 422
        try:
            result = await asyncio.to_thread(
                permissions.update_resource_access,
                resource_kind,
                resource_id,
                payload,
            )
            return jsonify(result)
        except Exception as error:
            return _permissions_error_response(error)

    return await _dispatch_native_ui_request(starlette_request, handler)


_PROJECT_RESOURCE_PATHS = (
    ("project", re.compile(r"^/api/projects/([^/]+)(?:/agents-md)?$")),
    ("session", re.compile(r"^/api/sessions/([^/]+)(?:/.*)?$")),
    ("show_page", re.compile(r"^/api/show-pages/([^/]+)(?:/.*)?$")),
    ("show_page", re.compile(r"^/api/show/sessions/([^/]+)(?:/.*)?$")),
    ("show_page", re.compile(r"^/show/([^/]+)(?:/.*)?$")),
)


def _project_access_resource(path: str) -> tuple[str, str] | None:
    for kind, pattern in _PROJECT_RESOURCE_PATHS:
        match = pattern.fullmatch(path)
        if match is not None:
            return kind, unquote(match.group(1))
    return None


# How one message read before it was rewritten is a read of the conversation too; who gets it, its route decides.
_BOT_CONVERSATION_READS = re.compile(r"(?:/bootstrap|/messages(?:/find|/[^/]+/versions)?|/activity|/turn-state)?")
_BOT_CONVERSATION = frozenset({"bootstrap", "messages", "activity", "turn-state", "mark-read", "mark-unread", "attachments", "queue", "draft"})


@app.before_request
def enforce_project_role_capabilities():
    """Apply the Bot conversation boundary before the general Project ACL fast path."""
    if _remote_auth_exempt_path():
        return None
    context = getattr(g, "authorization_context", None)
    resource = _project_access_resource(request.path)
    from storage import project_access_service
    from storage.agent_session_rows import is_bot_session, may_be_bot_session

    keeping = request.method == 'PUT' and re.fullmatch(r'/api/sessions/[^/]+/messages/[^/]+/keep', request.path)
    if resource and resource[0] in {"session", "show_page"} and is_partner_topic(resource[1]):
        with _projects_engine().connect() as conn:
            if project_access_service.get_effective_session_role(conn, context, resource[1]) is None:
                if request.method == 'POST' and request.path.endswith('/messages'):
                    return jsonify({'code': 'not_found'}), 404
                return jsonify({"ok": False, "error": "not_found"}), 404
        if not manages(context):
            suffix = request.path.split('/', 4)
            if keeping or (resource[0] == 'session' and request.method in {'GET', 'HEAD'}
                    and _BOT_CONVERSATION_READS.fullmatch('/' + suffix[4] if len(suffix) == 5 else '')):
                return None
            return jsonify({'code': 'not_found'}), 404
        # A topic has what the partner's main chat has. Only a copy of the partner is not offered.
        return (jsonify({"code": TOPIC_NOT_RUNNABLE}), 409) if request.path.endswith("/fork") else None
    if context is not None and resource is not None and resource[0] == "session" and may_be_bot_session(_projects_engine(), resource[1]):
        session_id = resource[1]
        suffix = "".join(f"/{rest}" for rest in request.path.split("/", 4)[4:])
        talk = suffix.split("/")[1] in _BOT_CONVERSATION if suffix else request.method in {"GET", "HEAD"}
        with _projects_engine().connect() as conn:
            if is_bot_session(conn, session_id):
                gone = project_access_service.get_effective_session_role(conn, context, session_id, bot_conversation=True) is None
                if gone and (talk or not manages(context)):  # Nobody talks to a partner that was removed.
                    return jsonify({"ok": False, "error": "not_found"}), 404
                if manages(context):
                    return None
                if not (keeping or request.method in {"GET", "HEAD"} and _BOT_CONVERSATION_READS.fullmatch(suffix)
                        or request.method == "POST" and suffix in {"/mark-read", "/mark-unread"}):
                    return jsonify({"ok": False, "error": "instance_access_forbidden", "required_role": "member"}), 403
                return None
    if resource is not None and resource[0] == "session" and not request.path.endswith("/bootstrap"):
        from sqlalchemy import select as _select
        from storage import empty_topic as _empty_topic
        from storage.models import agent_sessions as _agent_sessions

        engine = _projects_engine()
        try:
            _empty_topic.subscribe(engine)
        except Exception:
            pass
        if _empty_topic.may_be_private(engine, resource[1]):
            with engine.connect() as conn:
                meta_json = conn.scalar(
                    _select(_agent_sessions.c.metadata_json).where(_agent_sessions.c.id == resource[1])
                )
            if meta_json is not None:
                if _empty_topic.opened_empty_by(meta_json) is None:
                    _empty_topic.note_public_committed(engine, resource[1])
                elif not _empty_topic.visible_to_context(meta_json, context):
                    return jsonify({"ok": False, "error": "not_found"}), 404
    if context is None or manages(context):
        return None

    from vibe.authorization import required_instance_role

    minimum_instance_role = getattr(
        g,
        "http_authorization_policy",
        None,
    )
    minimum_instance_role = (
        minimum_instance_role.minimum_role
        if minimum_instance_role is not None
        else required_instance_role(request.method, request.path)
    )
    if minimum_instance_role not in {"viewer", "member"}:
        return None
    # Lower roles retain Project ACL floors. Member management was already
    # admitted above; this fallback keeps route and resource policy distinct.
    required_project_role = "viewer" if minimum_instance_role == "member" else minimum_instance_role
    resource = _project_access_resource(request.path)
    if resource is None:
        return None

    kind, resource_id = resource
    if kind == "show_page":
        # Show Page ``/show`` admission is the §3.2 Instance Viewer role alone.
        # Project ACL is required by ShowPageStore for create/edit operations,
        # but applying the generic project middleware here treats a session id
        # as a project id and rejects valid pages (including pages without a
        # live session).
        return None
    with _projects_engine().connect() as conn:
        role = (
            project_access_service.get_effective_project_role(conn, context, resource_id)
            if kind == "project"
            else project_access_service.get_effective_session_role(conn, context, resource_id)
        )
    if not project_access_service.role_allows(role, required_project_role):
        return jsonify({"ok": False, "error": "not_found"}), 404
    return None


@app.before_request
async def resolve_public_show_server_api():
    # Host/proxy and role hooks above run first. Only the native POST adapter
    # opts into this resolver; legacy/browser routes retain their old contract.
    if not getattr(request._request.state, "show_server_api_candidate", False):
        return None
    from core.show_api import resolve_server_api

    incoming = request._request
    incoming.state.show_server_api_registration = await asyncio.to_thread(
        resolve_server_api, incoming.scope.get("raw_path", b""), incoming.method,
        incoming.scope.get("query_string", b""),
    )
    incoming.state.show_server_api_pending = False
    return None


_BROWSER_SAFE_GUARD_REFUSALS = {
    (401, "error", "remote_access_login_required"),
    (403, "error", "remote_access_revoked"),
    (403, "message", "Forbidden: missing origin header"),
    (403, "message", "Forbidden: invalid origin"),
    (403, "message", "Forbidden: invalid csrf token"),
}


def _browser_compatible_guard_refusal(field: str, code: str, *, status: int = 403):
    projection = request._request.scope.get(browser_channel_runtime.ACCOUNT_PROJECTION)
    if projection is not None and (status, field, code) in _BROWSER_SAFE_GUARD_REFUSALS:
        return projection.reject(code, status, field=field)
    return jsonify({"ok": False, field: code}), status


@app.before_request
def protect_mutating_ui_requests():
    if request.method not in MUTATING_METHODS:
        return None
    if _is_mutation_guard_exempt():
        return None

    source = _request_origin(request.headers.get("Origin")) or _request_origin(request.headers.get("Referer"))
    if not source:
        return _browser_compatible_guard_refusal("message", "Forbidden: missing origin header")

    if not _same_origin(source, _current_origin()):
        return _browser_compatible_guard_refusal("message", "Forbidden: invalid origin")

    if _is_show_api_mutation():
        return None

    csrf_cookie = request.cookies.get(CSRF_COOKIE_NAME, "")
    csrf_header = request.headers.get(CSRF_HEADER_NAME, "")
    if not csrf_cookie or not csrf_header or not hmac.compare_digest(csrf_cookie, csrf_header):
        return _browser_compatible_guard_refusal("message", "Forbidden: invalid csrf token")

    return None


@app.after_request
async def prevent_desktop_enrollment_caching(response: Response) -> Response:
    if request.path == "/remote/claim/callback" or request.path.startswith(("/api/remote-access/claims", "/api/remote-access/rebind")):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
    if request.path in {
        "/api/desktop/local-instance", "/api/desktop/local-instance/prepare", desktop_claim_admission.ADMISSION_ROUTE,
        "/api/remote-access/vibe-cloud/pair",
    }:
        response.headers["Cache-Control"] = "no-store"
    return response


@app.after_request
def compress_materialized_api_response(response: Response) -> Response:
    return _compress_materialized_api_response(response)


def _page_response_policy(conn, response):
    if getattr(conn.state, 'varies_page', False):
        if not _answer_is_never_stored(response):
            response.headers['Cache-Control'] = 'private, no-store'
        for header in ('Accept', 'Sec-Fetch-Dest', 'Sec-Fetch-Mode'):
            response.headers['Vary'] = _append_vary_header(response.headers.get('Vary'), header)


@app.after_request
async def add_public_show_representation_vary(response: Response) -> Response:
    _page_response_policy(request._request, response)
    if not getattr(request._request.state, "public_show_representation_varies", False):
        return response
    for header in _PUBLIC_SHOW_REPRESENTATION_HEADERS:
        response.headers["Vary"] = _append_vary_header(
            response.headers.get("Vary"),
            header,
        )
    if getattr(request._request.state, "public_show_representation_varies_cookie", False):
        response.headers["Vary"] = _append_vary_header(
            response.headers.get("Vary"),
            "Cookie",
        )
    return response


# How this request arrived, for the page that made it: ``direct`` through the
# direct ingress, ``other`` for any other way in, which is never named (the
# words of the event stream's ``via``). Only on the answer to a request whose
# remote session was accepted as current, and only what the instance counted
# for it. Not an address, and nothing a client did not already choose.
#
# Only on an answer that itself says ``no-store``: one no cache may keep, so
# the word cannot be given again for a request the instance never saw (after
# the client changed paths, or by a shared cache to another client). Opting
# in by that directive, not out by a list of what makes an answer reusable:
# a lifetime, a validator added after this hook, or a policy forwarded from
# a Show runtime can then never carry it. The page's session check, which
# begins every stream, is such an answer.
REQUEST_VIA_HEADER = "X-Avibe-Via"


def _answer_is_never_stored(response: Response) -> bool:
    """The answer carries an actual ``no-store`` directive, read without parsing.

    This is no HTTP parser and must not become one: a value it cannot read as
    plainly as a cache does is declined. Any quoted string is (its text may
    hold commas, and an escaped quote, so ``no-store`` inside it would look
    like a directive here and be extension text to a cache), and then a whole
    comma-separated token must be exactly ``no-store``. Every ``Cache-Control``
    line of the answer is read as the one list a cache makes of them: a
    quoted string may begin on one line and end on another.
    """
    value = ", ".join(response.headers.getlist("Cache-Control"))
    if '"' in value or "\\" in value:
        return False
    return any(token.strip(" \t").lower() == "no-store" for token in value.split(","))


@app.after_request
async def add_request_via_header(response: Response) -> Response:
    via = getattr(g, "remote_request_via", None)
    if via is not None and _answer_is_never_stored(response):
        response.headers[REQUEST_VIA_HEADER] = via
    return response


@app.after_request
async def apply_api_cache_default(response: Response) -> Response:
    # Hooks run in reverse registration order: let the arrival-word hook see
    # the policy that will actually go to the client.
    if request.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", _API_CACHE_DEFAULT)
    return response


@app.after_request
async def add_api_timing_headers(response: Response) -> Response:
    started_at = getattr(g, "api_request_started_at", None)
    if started_at is None:
        return response
    elapsed_ms = max(0.0, (time.perf_counter() - started_at) * 1000.0)
    elapsed_text = f"{elapsed_ms:.1f}"
    response.headers["Server-Timing"] = f"app;dur={elapsed_text}"
    response.headers["X-Vibe-Request-Ms"] = elapsed_text
    if elapsed_ms >= SLOW_API_REQUEST_MS and not getattr(g, "api_expected_long_poll", False):
        payload_size = response.headers.get("Content-Length")
        graph_stages = getattr(g, "graph_stage_seconds", None)
        # Server-side only: pre-authorization stages reflect work on the
        # instance's entire graph. Never put them in a member's response.
        stages_text = "" if graph_stages is None else " stages_ms=" + ",".join(
            f"{stage}:{graph_stages[stage] * 1000:.1f}"
            for stage in ("ipc", "queue", "open", "execute", "fetch", "assemble", "acl", "json", "resume",
                          # Inclusive graph phase times; overlap execute/fetch/assemble above.
                          "candidates", "lineage", "histories", "edges")
        )
        history_spans = getattr(g, "graph_history_spans", None)
        if history_spans is not None:
            stages_text += " history_statements=" + json.dumps(history_spans.log_fields(), separators=(",", ":"))
        await asyncio.to_thread(
            logger.warning,
            "slow api request path=%s method=%s status=%s duration_ms=%.1f size=%s%s",
            request.path,
            request.method,
            response.status_code,
            elapsed_ms,
            payload_size or "unknown",
            stages_text,
        )
    return response


@app.after_request
async def add_csrf_cookie(response: Response) -> Response:
    if getattr(g, "mobile_device_route", False):
        return response
    return _ensure_csrf_cookie(response)


def _merge_csp_frame_src(existing: str | None) -> str:
    # Do not union with a broader host/wildcard policy: retaining old sandbox
    # releases must not let parent XSS embed a weaker release. First-party Show
    # and file frames keep 'self'; Show documents have their own policy below.
    required = ["'self'", VAULT_SANDBOX_FRAME_SOURCE]
    if not existing:
        return f"frame-src {' '.join(required)}"
    directives = [part.strip() for part in existing.split(";") if part.strip()]
    for index, directive in enumerate(directives):
        name, _, _rest = directive.partition(" ")
        if name.lower() != "frame-src":
            continue
        directives[index] = f"frame-src {' '.join(required)}"
        return "; ".join(directives)
    directives.append(f"frame-src {' '.join(required)}")
    return "; ".join(directives)


def _is_show_page_response_path(path: str) -> bool:
    return path == "/show" or path.startswith("/show/") or path == "/p" or path.startswith("/p/")


def _apply_vault_sandbox_security_headers(response: FastAPIResponse, path: str) -> FastAPIResponse:
    if _is_show_page_response_path(path):
        return response
    response.headers["Permissions-Policy"] = VAULT_SANDBOX_PERMISSIONS_POLICY
    response.headers["Content-Security-Policy"] = _merge_csp_frame_src(
        response.headers.get("Content-Security-Policy")
    )
    return response


@app.middleware("http")
async def add_vault_sandbox_security_headers(starlette_request: FastAPIRequest, call_next):
    response = await call_next(starlette_request)
    return _apply_vault_sandbox_security_headers(response, starlette_request.scope["path"])


# RFC 9112 §3.2 Host: ``uri-host [":" port]`` (same grammar Starlette >= 1.0.1
# enforces). Anything else, e.g. ``/``, ``?`` or ``#``, would let the Host move
# the path boundary of the URL rebuilt from it.
_VALID_REG_NAME_RE = re.compile(
    r"(?:[a-z0-9._~!$&'()*+,;=-]|%[0-9a-f]{2})+",
    re.IGNORECASE,
)
_VALID_ZONE_ID_RE = re.compile(r"[a-z0-9._~-]+", re.IGNORECASE)
_VALID_IPV_FUTURE_RE = re.compile(
    r"(?-i:v)[0-9a-f]+\.[a-z0-9._~!$&'()*+,;=:-]+",
    re.IGNORECASE,
)
_VALID_ASCII_DIGITS_RE = re.compile(r"[0-9]+")


def _is_valid_host_header(value: str) -> bool:
    """Return whether *value* is a syntactically valid Host authority."""

    host = value
    port = ""
    if value.startswith("["):
        closing = value.find("]")
        if closing < 0:
            return False
        literal = value[1:closing]
        suffix = value[closing + 1 :]
        if suffix:
            if not suffix.startswith(":") or _VALID_ASCII_DIGITS_RE.fullmatch(suffix[1:]) is None:
                return False
            port = suffix[1:]
        address, separator, zone = literal.partition("%")
        if separator:
            if zone.startswith("25"):
                zone = zone[2:]
            if _VALID_ZONE_ID_RE.fullmatch(zone) is None:
                return False
        try:
            ipaddress.IPv6Address(address)
        except ValueError:
            if separator or _VALID_IPV_FUTURE_RE.fullmatch(literal) is None:
                return False
    else:
        if value.count(":") > 1:
            return False
        host, separator, port = value.partition(":")
        if separator and _VALID_ASCII_DIGITS_RE.fullmatch(port) is None:
            return False
        if _VALID_REG_NAME_RE.fullmatch(host) is None:
            return False

    port = port.lstrip("0")
    return len(port) <= 5 and int(port or "0") <= 65535


_address_connections: dict[str, set[Any]] = {}
# Requests this module itself ended because their Host stopped being the address.
_address_closed: set[Any] = set()
# Reading the state from avibe.bot for a cleanup name has a thread of its own, so
# a slow control plane can never use up the threads ordinary requests share.
_ADDRESS_STATE_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="instance-address-state")
_ADDRESS_STATE_WAITERS_MAX = 32
_ADDRESS_STATE_WAIT_SECONDS = 10.0
_address_state_reads: dict[Any, Any] = {}
_address_state_waiters = 0


def _close_address_connections(hosts: set[str]) -> None:
    """End every request, stream and socket still open on these Hosts (any thread)."""

    for host in hosts:
        for task in list(_address_connections.get(host, ())):
            _address_closed.add(task)
            try:
                task.get_loop().call_soon_threadsafe(task.cancel)
            except RuntimeError:
                _address_closed.discard(task)  # its loop is already closed, and the request with it


async def _await_address_state_read() -> None:
    """Let one state read finish before answering a cleanup name, without parking a thread.

    Every waiter shares the one read in flight on this loop. Beyond a bound, or
    when a read would not help, the request is answered at once with nothing.
    """

    global _address_state_waiters

    if _address_state_waiters >= _ADDRESS_STATE_WAITERS_MAX:
        return
    loop = asyncio.get_running_loop()
    read = _address_state_reads.get(loop)
    if read is None or read.done():
        read = loop.run_in_executor(
            _ADDRESS_STATE_EXECUTOR, functools.partial(instance_address.refresh_state, wait=False)
        )
        _address_state_reads[loop] = read
        read.add_done_callback(lambda done, loop=loop: _address_state_reads.pop(loop, None) if _address_state_reads.get(loop) is done else None)
    _address_state_waiters += 1
    try:
        await asyncio.wait_for(asyncio.shield(read), timeout=_ADDRESS_STATE_WAIT_SECONDS)
    except Exception:
        pass  # no state, no cleaning
    finally:
        _address_state_waiters -= 1


def _wake_address_streams() -> None:
    from vibe.sse_broker import broker

    broker.publish(instance_address.ADDRESS_CHANGED_EVENT, {})


def _start_instance_address(*, binding_changed: bool = False) -> bool:
    try:
        instance_address.start(
            wake_pages=_wake_address_streams, close_connections=_close_address_connections, binding_changed=binding_changed
        )
        return True
    except Exception:
        logger.warning("Failed to start the instance address worker", exc_info=True)
        return False


class _InstanceAddressRoleMiddleware:
    """Give every request's Host its role before anything else sees the request.

    ``docs/plans/instance-address-change.md``: content only on the managed name
    this computer recorded as active; cleaning only on a former name that a
    fresh state from avibe.bot lists; one empty answer for every other managed
    name, on every path. It sits outside routing, authentication and the paths
    that skip host validation, and inside the invalid-Host and direct-ingress
    guards (the direct listener already answers only for the active name).
    """

    def __init__(self, asgi_app: Any) -> None:
        self.app = asgi_app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] not in {"http", "websocket"} or scope.get(DIRECT_INGRESS_SCOPE_KEY) is not None:
            await self.app(scope, receive, send)
            return
        host = forwarded = ""
        for key, value in scope.get("headers") or ():
            if key == b"host" and not host:
                host = value.decode("latin-1")
            elif key == b"x-forwarded-host" and not forwarded:
                forwarded = value.decode("latin-1").split(",")[0].strip()
        # A request can be admitted under either name: its own Host, or the public
        # name a trusted proxy forwards while it rewrites Host to a local address.
        managed = {
            name
            for name in (instance_address.normalize_host(host), instance_address.normalize_host(forwarded))
            if instance_address.is_managed_name(name)
        }
        if not managed:
            await self.app(scope, receive, send)
            return
        decision = await ui_liveness.offload(instance_address.decide, host, forwarded)
        if decision == "pass":
            task = asyncio.current_task()
            for name in managed:
                _address_connections.setdefault(name, set()).add(task)
            try:
                await self.app(scope, receive, send)
            except asyncio.CancelledError:
                # Ended by the address change: nothing more is sent on the old Host.
                # Any other cancellation (a client that left, shutdown) is not ours.
                if task not in _address_closed:
                    raise
                uncancel = getattr(task, "uncancel", None)  # Python 3.11+
                if uncancel is not None:
                    uncancel()
                if scope["type"] == "websocket":
                    try:
                        await send({"type": "websocket.close", "code": 1001})
                    except Exception:
                        pass
            finally:
                _address_closed.discard(task)
                for name in managed:
                    _address_connections.get(name, set()).discard(task)
            return
        if decision == "cleanup":
            ready = await asyncio.to_thread(instance_address.cleanup_ready, host)
            if not ready and await asyncio.to_thread(instance_address.cleanup_read_worthwhile, host):
                await _await_address_state_read()
                ready = await asyncio.to_thread(instance_address.cleanup_ready, host)
            if ready and await self._clean(scope, receive, send, host):
                return
        await self._refuse(scope, send)

    @staticmethod
    async def _begin_cleanup(host: str) -> bool:
        """The last role check before the headers; a busy role lock is asked again a few times, never waited on."""

        for _ in range(10):
            begun = instance_address.begin_cleanup_response(host)
            if begun is not None:
                return begun
            await asyncio.sleep(0.01)
        return False

    @staticmethod
    async def _refuse(scope: Any, send: Any) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await send({
            "type": "http.response.start",
            "status": 503,
            "headers": [(b"content-type", b"application/json"), (b"cache-control", b"no-store")],
        })
        await send({"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else instance_address_responses.REFUSAL_BODY})

    async def _clean(self, scope: Any, receive: Any, send: Any, host: str) -> bool:
        """Answer a cleanup Host. ``False`` when the permission lapsed before the headers."""

        if scope["type"] == "websocket":
            if not await self._begin_cleanup(host):
                return False
            try:
                await send({"type": "websocket.close", "code": 1008})
            finally:
                instance_address.end_cleanup_response(host)
            return True
        from vibe.ui_mobile_routes import DEVICE_PREFIX, retired_device_response, retired_device_route

        path = scope.get("path") or "/"
        method = scope["method"]
        if path == DEVICE_PREFIX or path.startswith(f"{DEVICE_PREFIX}/"):
            # Only the exact retired contract gets 426. All other device-prefix
            # traffic keeps the released refusal; neither answer reads the body.
            retired = (retired_device_response()
                       if device_channel_release.SHIPS_V1 and retired_device_route(FastAPIRequest(scope)) else None)
            if not await self._begin_cleanup(host):
                return False
            try:
                if retired is not None:
                    await retired(scope, receive, send)
                    return True
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"application/json"), (b"cache-control", b"no-store")],
                })
                await send({"type": "http.response.body", "body": instance_address_responses.DEVICE_REFUSAL_BODY})
            finally:
                instance_address.end_cleanup_response(host)
            return True
        raw_path = (scope.get("raw_path") or path.encode("utf-8", "ignore")).decode("latin-1")
        request_headers = {key: value.decode("latin-1") for key, value in scope.get("headers") or ()}
        cookie_header = "; ".join(
            value.decode("latin-1") for key, value in scope.get("headers") or () if key == b"cookie"
        )
        status, content_type, body = 410, "text/html; charset=utf-8", b""
        clear = instance_address_responses.CLEAR_SITE_DATA
        from vibe import runtime

        # Clearing the retired origin is independent of its optional SQLite
        # receipt. Never wait for storage or record an unverified report.
        reported_receipt = ""
        if method == "POST" and path == instance_address.CLEARED_REPORT_PATH:
            reported_receipt = (await _bounded_request_text(receive, 256)).strip()
            status, content_type = 204, None
            clear = instance_address_responses.CLEAR_HTTP_CACHE
        elif method in {"GET", "HEAD"} and path == "/push-sw.js":
            status, content_type = 200, "text/javascript; charset=utf-8"
            body = instance_address_responses.REPLACEMENT_WORKER.encode("utf-8")
        else:
            # Split by hand: a parser that stops at the first cookie it dislikes
            # (a share guest's JSON one, say) would cost this visit its receipt.
            session_cookie = None
            wanted = remote_access_session_cookie_name()
            for part in cookie_header.split(";"):
                name, separator, value = part.strip().partition("=")
                if separator and name == wanted:
                    session_cookie = value.strip().strip('"')
                    break
            receipt = await asyncio.to_thread(
                instance_address.receipt_for_cleanup_request, instance_address.normalize_host(host), session_cookie
            ) if session_cookie and not await asyncio.to_thread(runtime.database_migration_in_progress) else None
            binding = await asyncio.to_thread(instance_address.current_binding)
            body = instance_address_responses.cleaning_document(
                language=instance_address_responses.response_language(request_headers.get(b"accept-language", "")),
                control_plane_origin=binding.backend_origin if binding is not None else "",
                receipt=receipt,
            )
        headers = instance_address_responses.cleanup_headers(
            raw_path, cookie_header, content_type=content_type, clear=clear
        )
        # The role is checked again, under its lock, immediately before the headers.
        if not await self._begin_cleanup(host):
            return False
        try:
            await send({"type": "http.response.start", "status": status, "headers": headers})
            await send({"type": "http.response.body", "body": b"" if method == "HEAD" or status == 204 else body})
            if reported_receipt and not await asyncio.to_thread(runtime.database_migration_in_progress):
                # Only now: the page's HTTP cache is cleared by this very answer,
                # so "cleared" is recorded once it was admitted and sent, never
                # for a report that ended in the plain 503.
                await asyncio.to_thread(
                    instance_address.record_cleared, instance_address.normalize_host(host), reported_receipt
                )
        finally:
            instance_address.end_cleanup_response(host)
        return True


def remote_access_session_cookie_name() -> str:
    from vibe import remote_access

    return remote_access.SESSION_COOKIE_NAME


async def _bounded_request_text(receive: Any, limit: int) -> str:
    """Read at most ``limit`` bytes of a request body; a longer body yields nothing."""

    received = bytearray()
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return ""
        received.extend(message.get("body") or b"")
        if len(received) > limit:
            return ""
        if not message.get("more_body"):
            break
    try:
        return received.decode("ascii")
    except UnicodeDecodeError:
        return ""


def _is_retired_setup_document(conn, config, name) -> bool:
    """Navigation on an old private address, not an API, asset or credential return."""
    path = conn.scope["path"]
    if (
        conn.scope["method"] not in {"GET", "HEAD"}
        or path in {"/api", "/status", "/ready", "/health"}
        or path.startswith(("/api/", "/assets/", "/auth/", "/remote/claim/"))
        or "/api/" in path
        or "/__show/" in path
    ):
        return False
    page = _wants_page(conn)
    if not page and not (path == '/' and conn.headers.get('accept', '') in {'', '*/*'}):
        return False
    # Custom origins, unlike private IPs, require a top-level document; no iframe or bare wildcard.
    if (page and conn.headers.get('sec-fetch-mode', 'navigate') == 'navigate'
            and conn.headers.get('sec-fetch-dest', 'document') == 'document'):
        if _websocket_has_forwarded_metadata(conn):
            identity = _websocket_trusted_forwarded_origin_identity(conn)
        else:
            scheme = conn.scope.get('scheme', '')
            identity = (scheme, name, _origin_port(conn.headers.get('host'), scheme))
        if _trusted_public_origin_matches(config, identity):
            return True
    setup_host = _normalized_host(config.ui.setup_host)
    if setup_host != name and not _is_wildcard_setup_host(setup_host):
        return False
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return False
    return not (address.is_loopback or address.is_unspecified) and _is_private_address(address)


def _retired_setup_notice(conn):
    # The same page for every visitor and install: nothing of the request but
    # its language reaches it (``vibe/bound_address_notice.py``).
    from vibe import bound_address_notice

    language = instance_address_responses.response_language(conn.headers.get("accept-language", ""))
    return FastAPIResponse(
        bound_address_notice.document(language) if conn.scope["method"] != "HEAD" else "",
        media_type="text/html",
        headers=bound_address_notice.HEADERS,
    )


class _SetupNetworkMiddleware:
    """Fence old network origins before route exceptions, redirects, and upgraded sockets."""

    def __init__(self, asgi_app: Any) -> None:
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket") or scope.get(DIRECT_INGRESS_SCOPE_KEY) is not None:
            await self.app(scope, receive, send)
            return
        # CompatApp already extracted TestClient's synthetic transport peer;
        # real sockets cannot set this scope value with a request header.
        connection_scope = scope
        if scope.get("vibe_remote_addr") and (scope.get("client") or ("",))[0] == "testclient":
            connection_scope = {**scope, "client": (scope["vibe_remote_addr"], 0)}
        conn = HTTPConnection(connection_scope)
        host = conn.headers.get("host")
        peer = _websocket_peer_address(conn)
        if (
            not _websocket_has_forwarded_metadata(conn)
            and _is_loopback_host(host)
            and ((peer is not None and peer.is_loopback) or _websocket_client_host(conn) == "testclient")
            and await local_origin.check(scope)
        ):
            token = ui_liveness.loopback.set(ui_liveness.active())
            try:
                await self.app(scope, receive, send)
            finally:
                ui_liveness.loopback.reset(token)
            return
        # Keep Uvicorn's secure transport semantics for a same-host tunnel or
        # an explicitly trusted proxy. Never rewrite the actual socket peer or
        # take locality, host, or a port from this scheme hint.
        if ((peer is not None and peer.is_loopback) or _websocket_is_explicitly_trusted_proxy_peer(conn)) and (
            conn.headers.get("x-forwarded-proto", "").strip().lower() == "https"
        ):
            scope = {**scope, "scheme": "wss" if scope["type"] == "websocket" else "https"}

        non_recovering_status_read = (
            scope["type"] == "http"
            and scope.get("method") == "GET"
            and scope.get("path") == "/api/vault/agent/status"
        )
        if ui_liveness.active():
            config, state = await ui_liveness.position(position_snapshot)
        else:
            config, state = await asyncio.to_thread(
                lambda: position_snapshot(recover=not non_recovering_status_read)
            )
        name = _websocket_normalized_host(conn)
        if state is not BindingState.UNBOUND and config is not None and _remote_access_host_allowed(config, name):
            # The signed route handles its own role, expiry and revocation.
            await self.app(scope, receive, send)
            return
        if state is not BindingState.UNAVAILABLE and _websocket_is_trusted_docker_loopback_request(conn):
            await self.app(scope, receive, send)
            return
        if (await ui_liveness.offload(_declared_proxy_admits, config, conn.headers, peer, direct_ingress=False,
                                      websocket=scope['type'] == 'websocket')
                and (not peer.is_loopback or await local_origin.check(scope))):
            # The lease belongs to this pair even across binding publication. A
            # subsequent withdrawal must not fall through to another old grant.
            def same_proxy(current, current_state):
                return current_state is not BindingState.UNAVAILABLE and _websocket_trusted_public_origin_local_request(conn, current)

            await serve_setup_connection(self.app, scope, receive, send, same_proxy)
            return
        if state is BindingState.UNBOUND:
            if (scope['type'] == 'http' and peer is not None and peer.is_loopback and _is_loopback_host(host)
                    and not _websocket_has_trusted_forwarded_metadata(conn) and _loopback_proxy_headers(conn.headers)):
                await local_origin.check(scope)
            # A private-IP stream must keep its own admission. Classify the
            # origin, not the result of a second, fallible interface lookup:
            # a transient lookup failure cannot turn a LAN lease into an
            # unrestricted lease. Other origins retain the binding fence.
            try:
                address = ipaddress.ip_address(name)
                private_origin = _is_private_address(address) and not address.is_loopback
            except ValueError:
                private_origin = False

            def still_admitted(current, current_state):
                return current_state is BindingState.UNBOUND and (not private_origin or _websocket_is_local_request(conn, current))

            await serve_setup_connection(self.app, scope, receive, send, still_admitted)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        path = scope["path"]
        if (
            state is BindingState.BOUND
            and path == "/health"
            and scope["method"] == "GET"
            and await ui_liveness.offload(_websocket_is_setup_host_request, conn, config)
        ):
            response = JSONResponse(await ui_liveness.payload(), headers={"Cache-Control": "no-store"})
        elif state is BindingState.BOUND and _is_retired_setup_document(conn, config, name):
            response = _retired_setup_notice(conn)
        else:
            from vibe.authorization import http_authorization_policy

            if http_authorization_policy(scope["method"], path).direct_loopback_only:
                response = JSONResponse({"ok": False, "error": "direct_loopback_required"}, status_code=403)
            else:
                code = "remote_access_config_unavailable" if config is None else "remote_access_host_mismatch"
                response = JSONResponse({"ok": False, "error": code}, status_code=503)
        response.headers["Cache-Control"] = "no-store"
        _page_response_policy(conn, response)
        await response(scope, receive, send)


class _MigrationWebSocketGuard:
    """Upgrades bypass HTTP request hooks, including for Show event streams."""

    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        # Surface admission gets the Controller's storage decision before any upgrade.
        if (scope['type'] == 'websocket' and scope['path'].startswith(('/show/', '/p/', '/api/'))
                and not is_surface_websocket(scope)):
            from vibe import runtime

            if await asyncio.to_thread(runtime.database_migration_in_progress):
                # A pre-handshake ASGI close becomes HTTP 403 in Uvicorn.
                # Complete only the handshake so the peer receives 1013; no
                # data is read and no authenticated handler is entered.
                socket = WebSocket(scope, receive, send)
                await socket.accept()
                await socket.close(code=1013)
                return
            socket = WebSocket(scope, receive, send)
            config = await asyncio.to_thread(_load_remote_access_config, network_only=True)
            if (config and not _websocket_is_local_request(socket, config)
                    and _remote_access_host_allowed(config, _websocket_normalized_host(socket))):
                _, custody = await asyncio.to_thread(resolve_remote_access, config)
                if custody.error:
                    if 'websocket.http.response' in scope.get('extensions', {}):
                        await socket.send_denial_response(JSONResponse(_remote_failure({'error': custody.error}), status_code=503))
                    else:
                        await socket.accept()
                        await socket.close(code=1013, reason=custody.error)
                    return
        await self.app(scope, receive, send)


app.add_middleware(_MigrationWebSocketGuard)
app.add_middleware(_SetupNetworkMiddleware)
app.add_middleware(_InstanceAddressRoleMiddleware)


class _RejectInvalidHostMiddleware:
    """Refuse HTTP and WebSocket requests whose Host is not a valid authority.

    Request hooks and handlers read origin and host values derived from Host;
    this keeps every one of them on a well-formed value. Registered after the
    other middleware so it wraps all of them.
    """

    def __init__(self, asgi_app: Any) -> None:
        self.app = asgi_app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] in {"http", "websocket"}:
            hosts = [value for key, value in scope.get("headers") or () if key == b"host"]
            if len(hosts) > 1 or (hosts and not _is_valid_host_header(hosts[0].decode("latin-1"))):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                response = FastAPIResponse(
                    content='{"ok":false,"error":"invalid_host_header"}',
                    status_code=400,
                    media_type="application/json",
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


app.add_middleware(_RejectInvalidHostMiddleware)


def _direct_ingress_host_is_current(host: str) -> bool:
    """``host`` is this instance's managed hostname and remote access is enabled."""

    config = _load_remote_access_config()
    if config is None or not config.remote_access.vibe_cloud.enabled:
        return False
    return _normalized_host(host) == _remote_access_public_host(config)


class _DirectIngressLiveHostMiddleware:
    """Answer a direct-ingress request only for the instance's current hostname.

    The ingress serves the one hostname it was started for. Once that is no
    longer this instance's managed hostname, or remote access is turned off,
    nothing may answer for it. This sits outside every route, so it also covers
    WebSocket handlers and the routes exempt from host validation, which
    request hooks do not reach.
    """

    def __init__(self, asgi_app: Any) -> None:
        self.app = asgi_app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] in {"http", "websocket"} and scope.get(DIRECT_INGRESS_SCOPE_KEY) is not None:
            host = next((value for key, value in scope.get("headers") or () if key == b"host"), b"")
            if not await ui_liveness.offload(_direct_ingress_host_is_current, host.decode("latin-1")):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                response = FastAPIResponse(
                    content='{"ok":false,"error":"direct_ingress_host_mismatch"}',
                    status_code=421,
                    media_type="application/json",
                    headers={"Cache-Control": "no-store"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


app.add_middleware(_DirectIngressLiveHostMiddleware)
app.add_middleware(ui_liveness.HealthBudget)


class _ShowOpeningLog:
    """Observe the final HTTP outcome, independently of page admission and routing."""

    def __init__(self, app):
        self.app, self.windows, self.lock = app, OrderedDict(), threading.Lock()

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or scope['method'] not in ('GET', 'HEAD') or not scope['path'].startswith(('/show/', '/p/')):
            return await self.app(scope, receive, send)
        started, status = time.monotonic(), 'no_response'

        async def capture(message):
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
            await send(message)

        try:
            await self.app(scope, receive, capture)
        finally:
            with suppress(Exception):  # A diagnostic must not replace the application's outcome.
                await self.observe(scope, status, time.monotonic() - started)

    async def observe(self, scope, status, elapsed):
        from core.show_runtime_address import accept_kind, decoded_path, is_page_file

        surface, _, rest = scope['path'][1:].partition('/')
        page, _, name = rest.partition('/')
        if not page or _is_show_page_non_document_path(name):
            return
        headers, state = FastAPIRequest(scope).headers, scope.get('state', {})
        mode, dest = (headers.get('sec-fetch-' + k, '').strip().lower() for k in ('mode', 'dest'))
        accept = accept_kind(','.join(headers.getlist('accept')))
        if dest in ('script', 'image', 'style', 'font', 'worker'):
            return
        if not _is_show_page_entry_asset(name) and accept != 'html' and mode != 'navigate' and dest not in ('document', 'iframe'):
            session = state.get('show_session') if status != 'no_response' else None
            if Path(name).suffix or (session and len(name) <= 512 and not Path(name).anchor and decoded_path(name) == name
                                    and await is_page_file(await _show_page_root(session), name)):
                return
        key = surface + ':' + hashlib.sha256(page.encode()).hexdigest()[:12]
        with self.lock:
            now = time.monotonic()
            until, count = self.windows.get(key, (0, 0))
            skipped = max(0, count - 10) if now >= until else 0
            if now >= until:
                if len(self.windows) >= 1024 and key not in self.windows:
                    if next(iter(self.windows.values()))[0] > now:
                        return
                    self.windows.popitem(last=False)
                self.windows.pop(key, None)
                until, count = now + 60, 0
            self.windows[key] = until, count + 1
            if count >= 10:
                return
        ua = headers.get('user-agent', '')[:1024]
        client = direct_path_use.client_from_user_agent(ua) or ('browser' if _SHOW_PAGE_BROWSER_USER_AGENT_RE.search(ua) else 'other')
        remote = state.get('show_remote', instance_address.is_managed_name(instance_address.normalize_host(headers.get('host'))))
        via = 'direct' if scope.get(DIRECT_INGRESS_SCOPE_KEY) is not None else 'tunnel' if remote else 'local'
        mode = mode if mode in ('navigate', 'cors', 'no-cors', 'same-origin') else 'other' if mode else 'none'
        dest = dest if dest in ('document', 'iframe', 'empty') else 'other' if dest else 'none'
        raw_purpose = ','.join(headers.getlist('sec-purpose')).strip().lower()
        purpose = 'prefetch' if raw_purpose.startswith('prefetch') else 'other' if raw_purpose else 'none'
        sensitive = page in name or re.search(r'[@%?#:]|(?:\d{1,3}\.){3}\d{1,3}|(?:^|/)p/', name)
        safe = '<redacted>' if sensitive else repr(name[:120])[1:-1][:120]
        logger.info('Show opening page=%s name=%s status=%s accept=%s mode=%s dest=%s client=%s via=%s ms=%d skipped=%d purpose=%s',
                    key, safe or '<entry>', status, accept, mode, dest, client, via, elapsed * 1000, skipped, purpose)


app.add_middleware(_ShowOpeningLog)


_request_counters = RequestCounters()


def _request_counting_enabled() -> bool:
    # Both listeners and the lifecycle share the UI loop. No per-request I/O.
    return _direct_lifecycle is not None and _direct_lifecycle.direct_paths_enabled


# Outside the UI host/auth middleware, but still after DirectIngressGuard on
# the direct listener. Never label unmarked desktop/local traffic Cloudflare.
app.add_middleware(RequestCounterMiddleware, counters=_request_counters, enabled=_request_counting_enabled)


_CONVERSATION_PREFETCH_PATH_RE = re.compile(r"/api/sessions/[^/]+/bootstrap")


def _is_conversation_prefetch_request() -> bool:
    """Whether the Web UI declared this conversation read an idle-time prefetch.

    The header is client-controlled, which is fine: declaring it only spares the
    request from renewing the session, so a client can shorten nothing but its
    own session with it.
    """
    return (
        request.method == "GET"
        and request.headers.get("X-Avibe-Prefetch") == "1"
        and _CONVERSATION_PREFETCH_PATH_RE.fullmatch(request.path) is not None
    )


_UI_STARTED_AT = int(time.time())


def _observe_device_proof(response, config, *, session_cookie=None, identity=None):
    """Already authenticated. Never put proof bytes (or errors) on the auth path."""
    try:
        from storage import device_proofs
        from vibe import remote_access

        cloud = config.remote_access.vibe_cloud
        if cloud.instance_kind != "personal":
            return
        if session_cookie is not None:
            identity = remote_access.parse_session_identity(config, session_cookie, allow_revoked=True)
        if identity is None or identity['_device_binding'] != remote_access.device_binding(config):
            return
        value = device_proofs.observe(cloud, identity, request.cookies.get(device_proofs.COOKIE), request.headers,
                                      callback=session_cookie is not None, started=_UI_STARTED_AT,
                                      claims=getattr(g, "remote_session_payload", None))
        if value is not None:
            response.set_cookie(device_proofs.COOKIE, value, httponly=True, secure=True, samesite="Lax",
                                path="/", max_age=device_proofs.LIFETIME)
    except Exception:
        pass  # Optional. Even the diagnostics must not include a cookie or digest.


@app.after_request
def renew_remote_access_cookie(response: Response) -> Response:
    # Logout handler explicitly clears the session cookie; never re-issue it.
    if getattr(g, "remote_session_logout", False):
        return response
    # A credentialed Push worker read is not an interactive visit. It may
    # arrive regularly while the app is closed and must not keep a remote
    # browser session alive merely by refreshing its icon badge.
    if request.path == "/api/inbox" and request.headers.get("X-Avibe-Background-Push") == "1":
        return response
    # Nor is the Web UI prefetching a conversation in idle time: an open tab
    # left alone must not keep the session alive by warming its chat cache.
    if _is_conversation_prefetch_request():
        return response
    if _is_current_immutable_static_asset_request():
        return response
    if response.status_code < 400 and getattr(g, "remote_session_payload", None) and _is_top_level_page_load():
        _observe_device_proof(response, g.proof_config, identity=g.remote_session_identity)
    renew = getattr(g, "remote_session_renew", None)
    if not renew:
        return response
    # Only slide the session cookie when the request was actually accepted.
    # The renew flag is set in the early `enforce_remote_access_cookie`
    # before-request hook, but later guards (e.g. CSRF/origin checks in
    # `protect_mutating_ui_requests`) may still reject the request. Refreshing
    # the cookie on a rejected response would let repeated failed mutations
    # keep a stolen session alive indefinitely without any successful
    # authenticated action.
    if response.status_code >= 400:
        return response
    config = _load_remote_access_config(network_only=True)
    if config is None or not config.remote_access.vibe_cloud.has_credential('session_secret'):
        return response
    from vibe import remote_access
    from sqlalchemy.exc import OperationalError

    if not isinstance(renew, dict):
        return response
    try:
        session_cookie = remote_access.renew_session_cookie(config, renew)
    except OperationalError:
        # An activity write may contend with another process. Keep the
        # successful response and original cookie; retry renewal on next use.
        logger.warning('remote session renewal deferred: storage unavailable')
        return response
    except (remote_access.OAuthCodeExchangeError, TypeError, ValueError):
        return response
    response.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        session_cookie,
        httponly=True,
        secure=True,
        samesite="Lax",
        path="/",
        max_age=remote_access.session_cookie_max_age(session_cookie),
    )
    return response


def _read_log_entries(log_path: Path, source_key: str, lines: int) -> tuple[list[dict[str, Any]], int]:
    log_paths = application_log_paths(log_path) if source_key in _ROTATED_LOG_SOURCES else [log_path]
    recent_lines: deque[tuple[str, int]] = deque()
    total_lines = 0
    # Newest first: once the requested window is full older rotations
    # contribute counts only, even for tails larger than the cache.
    for path in reversed(log_paths):
        try:
            tail, count, file_sort_ns = read_log_tail(path, lines - len(recent_lines))
        except OSError:
            continue
        total_lines += count
        recent_lines.extendleft((line, file_sort_ns) for line in reversed(tail))

    logs_list: list[dict[str, Any]] = []
    for line_index, (line, file_sort_ns) in enumerate(recent_lines, total_lines - len(recent_lines)):
        match = STRUCTURED_LOG_PATTERN.match(line)
        if match:
            parsed_timestamp = match.group(1)
            logs_list.append(
                {
                    "timestamp": parsed_timestamp,
                    "logger": match.group(2),
                    "level": match.group(3),
                    "message": match.group(4),
                    "source": source_key,
                    "_sort_ns": _timestamp_to_sort_ns(parsed_timestamp) or file_sort_ns,
                    "_sort_index": line_index,
                }
            )
            continue

        if not line:
            continue

        if logs_list and _is_continuation_line(line, logs_list[-1]["message"]):
            logs_list[-1]["message"] += "\n" + line
            continue

        fallback_entry = _fallback_log_entry(line, source_key)
        fallback_entry["_sort_ns"] = file_sort_ns
        fallback_entry["_sort_index"] = line_index
        logs_list.append(fallback_entry)

    return logs_list, total_lines


def _resolve_log_sources() -> list[dict[str, Any]]:
    resolved = [
        {
            "key": "all",
            "filename": "*",
            "path": "",
            "exists": True,
        }
    ]
    for key, filename, path_factory in LOG_SOURCES:
        path = path_factory()
        exists = any(candidate.exists() for candidate in application_log_paths(path)) if key in _ROTATED_LOG_SOURCES else path.exists()
        resolved.append(
            {
                "key": key,
                "filename": filename,
                "path": str(path),
                "exists": exists,
            }
        )
    return resolved


# =============================================================================
# Error Handler
# =============================================================================


_space_refusal_lock = threading.Lock()
_last_space_refusal: tuple[int, str, bool] | None = None
_refused_endpoints: set[Callable] = set()


def _log_ui_space_refusal(refusal: dict) -> None:
    from vibe.runtime import space_refusal_detail

    global _last_space_refusal
    key = (refusal["need_bytes"], refusal["path"], refusal["nothing_changed"])
    with _space_refusal_lock:
        _refused_endpoints.add(request._request.scope["endpoint"])
        if key == _last_space_refusal:
            return
        _last_space_refusal = key
        logger.warning("%s", " ".join(space_refusal_detail(refusal).splitlines()))


@app.after_request
async def clear_recovered_space_refusal(response: Response) -> Response:
    # /status and static assets still succeed while SQLite is refused. Only a
    # successful retry of a previously refused endpoint is evidence of recovery.
    global _last_space_refusal
    if _last_space_refusal is not None and 200 <= response.status_code < 300:
        with _space_refusal_lock:
            if request._request.scope.get("endpoint") in _refused_endpoints:
                _last_space_refusal = None
                _refused_endpoints.clear()
    return response


@app.errorhandler(Exception)
def handle_exception(e):
    """Global exception handler - ensures all errors return JSON."""
    if (
        getattr(request._request.state, "show_server_api_pending", False)
        or getattr(request._request.state, "show_server_api_registration", None) is not None
    ):
        logger.warning("Show server API admission failed (%s)", type(e).__name__)
        return _show_server_api_result(503)
    from storage.migrations import ServiceUpdatePending
    from vibe.authorization import InstanceAuthorizationError

    if isinstance(e, ServiceUpdatePending):
        return _coded_error_response(e.code, t(e.message_key, _request_ui_language()), 409)
    if device_channel_release.SHIPS_V1:
        from core.mobile_health_contract import ChannelRegistryUnavailable
        if isinstance(e, ChannelRegistryUnavailable):
            return jsonify({'error': e.code}), 503
    if isinstance(e, InstanceAuthorizationError):
        return jsonify({"ok": False, "error": e.code, "required_role": e.minimum_role}), 403
    if isinstance(e, ClientDisconnect):
        # Navigation/abort can close a request before the dispatcher reads its
        # body, even for GETs. No endpoint work remains to do and no client is
        # listening; classify this as client cancellation, not a server fault.
        logger.debug("UI client disconnected method=%s path=%s", request.method, request.path)
        return Response(status=499)
    # Preserve HTTP status codes for client errors (4xx)
    status_code = getattr(e, "status_code", None)
    detail = getattr(e, "detail", None)
    if isinstance(status_code, int) and 400 <= status_code < 500:
        return jsonify({"error": detail or str(e)}), status_code

    from storage.migration_space import InsufficientMigrationSpaceError

    if isinstance(e, InsufficientMigrationSpaceError):
        _log_ui_space_refusal(e.startup_refusal)
        return jsonify({"error": str(e)}), 500

    # The compatibility dispatcher runs this handler in a worker without the
    # endpoint's active exception context. Preserve the supplied traceback and
    # log only method/path, not query strings, headers, cookies, or bodies.
    logger.exception(
        "Unhandled exception in UI server method=%s path=%s",
        request.method,
        request.path,
        exc_info=(type(e), e, e.__traceback__),
    )
    return jsonify({"error": str(e)}), 500


# =============================================================================
# GET Endpoints
# =============================================================================


@app.route("/api/health")
async def api_health():
    """Settings health is controller-owned; don't turn a poll into a credential probe."""
    from vibe import internal_client

    identity = await internal_client.health_identity()
    if not identity or "system_credentials" not in identity:
        return jsonify({"ok": False}), 503
    from vibe.system_secrets import remote_health
    summary = await asyncio.to_thread(remote_health, identity['system_credentials'])
    return jsonify({'ok': True, 'system_credentials': summary})


@app.route("/health")
async def health():
    result = jsonify(await ui_liveness.payload())
    result.headers["Cache-Control"] = "no-store"
    if _DEVICE_LISTENER is not None and _is_direct_loopback_connection():
        from vibe.device_listener_readiness import CHALLENGE, _valid, acknowledgement
        challenge = request.headers.get(CHALLENGE)

        async def proof():
            if not await local_origin.check(request._request.scope, challenge=True):
                return {}
            return await acknowledgement(_DEVICE_LISTENER, challenge)

        if _valid(challenge):
            try:
                # Only a challenged listener needs Controller IPC. Give it most
                # of the ticket client's one second, leaving room for the reply.
                result.headers.update(await asyncio.wait_for(proof(), .75))
            except Exception:
                pass  # No fresh proof: omit it without losing public liveness.
    return result


def _web_runtime_status() -> dict:
    from vibe import runtime

    return json.loads(runtime.render_status(detect_extra_processes=False, language=_request_ui_language()))


@app.route("/status")
def status():
    from vibe import runtime

    payload = _web_runtime_status()
    if not payload.get("running") and runtime.read_status().get("state") == "running":
        runtime.write_status("stopped", "process not running", None, payload.get("ui_pid"))
        payload = _web_runtime_status()
    return jsonify(payload)


@app.route("/ready")
async def ready():
    """Report whether the UI and its authoritative Controller are ready."""

    from starlette.concurrency import run_in_threadpool
    from storage.lock import migration_lock_state
    from vibe import internal_client, runtime
    from vibe.desktop_runtime import DESKTOP_RUNTIME_ID_ENV, desktop_runtime_id

    identity = {"schema_version": 1, "product": "avibe"}

    def response(payload: dict[str, Any], status_code: int = 200):
        result = jsonify(payload)
        result.headers["Cache-Control"] = "no-store"
        return result if status_code == 200 else (result, status_code)

    def unavailable(code: str):
        return response({**identity, "ready": False, "code": code}, 503)

    owner_probe_failed = object()

    async def resolve_owner(*, include_starting: bool):
        try:
            return await asyncio.to_thread(
                runtime.resolve_service_owner_pid,
                include_starting=include_starting,
            )
        except Exception:
            logger.exception("Failed to resolve service ownership for readiness")
            return owner_probe_failed

    owner_before = await resolve_owner(include_starting=False)
    if owner_before is owner_probe_failed:
        return unavailable("owner_probe_failed")
    # A standalone migrator may not have a service record. It can report
    # the phase but never progress, which requires a validated owner below.
    lock_state = await run_in_threadpool(migration_lock_state, paths.get_sqlite_state_path())
    if owner_before is None:
        if lock_state in ('held', 'unknown'):
            return unavailable('database_migrating')
        starting_owner = await resolve_owner(include_starting=True)
        if starting_owner is owner_probe_failed:
            return unavailable("owner_probe_failed")
        code = "service_starting" if starting_owner is not None else "service_unavailable"
        return unavailable(code)
    # The lock holder is backing up, migrating or validating the database. Its
    # Controller cannot answer yet; saying so lets the desktop shell keep waiting
    # on a live update instead of timing out a normal start.
    try:
        migrating = await asyncio.to_thread(runtime.service_instance_migrating, owner_before)
    except Exception:
        logger.debug("Failed to read the service phase for readiness", exc_info=True)
        migrating = False
    if not migrating and lock_state in ('held', 'unknown'):
        # Only a proved running owner can explain contention as backup
        # housekeeping. Inspection failures are never evidence of contention.
        if lock_state == 'unknown' or not await asyncio.to_thread(runtime.service_instance_running, owner_before):
            return unavailable('database_migrating')
    if migrating:
        # Desktop recognizes only the exact four-field JSON body, including
        # shells installed before progress was introduced.
        result, status_code = unavailable("database_migrating")
        progress = await asyncio.to_thread(runtime.database_progress, owner_before)
        if progress:
            result.headers['X-Avibe-Migration-Step'] = progress['step']
            result.headers['X-Avibe-Migration-Elapsed-Seconds'] = str(progress['elapsed_seconds'])
        return result, status_code

    controller_identity = await internal_client.health_identity()
    owner_after = await resolve_owner(include_starting=False)
    if owner_after is owner_probe_failed:
        return unavailable("owner_probe_failed")
    if owner_after != owner_before:
        return unavailable("ownership_lost")
    if controller_identity is None:
        return unavailable("controller_unavailable")
    controller_runtime_id = controller_identity.get("desktop_runtime_id")
    ui_runtime_id = desktop_runtime_id()
    if os.environ.get(DESKTOP_RUNTIME_ID_ENV) and ui_runtime_id is None:
        return unavailable("runtime_identity_invalid")
    # A healthy Controller without a desktop identity is user-managed.  The UI
    # may still inherit a bundled identity when `vibe start` reuses that
    # Controller, so the absence of a Controller identity is affirmative
    # external readiness rather than an identity mismatch.  A tagged
    # Controller/UI pair must still agree exactly.
    if controller_runtime_id is not None and controller_runtime_id != ui_runtime_id:
        mismatch = {**identity, "ready": False, "code": "runtime_identity_mismatch"}
        mismatch["desktop_runtime_id"] = controller_runtime_id
        return response(mismatch, 503)
    payload = {**identity, "ready": True}
    if controller_runtime_id is not None:
        payload["desktop_runtime_id"] = controller_runtime_id
    elif ui_runtime_id is not None:
        # The Controller is external, but this UI may still be served from the
        # bundled Runtime tree. Keep that fact separate from Controller
        # identity: it never authorizes handover or stopping the Controller.
        payload["desktop_ui_runtime_id"] = ui_runtime_id
    return response(payload)


@app.route("/api/desktop/capabilities")
async def desktop_capabilities():
    """Expose Controller-owned desktop capability support to the native shell."""

    from vibe import internal_client

    try:
        payload = await internal_client.desktop_capabilities()
    except internal_client.InternalServerTimeout:
        return jsonify(
            {
                "ok": False,
                "error": "controller_timeout",
            }
        ), 503
    except internal_client.InternalServerUnavailable:
        return jsonify(
            {
                "ok": False,
                "error": "controller_unavailable",
            }
        ), 503
    response_payload = jsonify(payload)
    response_payload.headers["Cache-Control"] = "no-store"
    return response_payload


@app.route("/api/desktop/update/idle")
async def desktop_update_idle():
    """A fresh local-controller observation, never a cached install grant."""
    from vibe import internal_client

    try:
        payload = await internal_client.desktop_update_idle()
    except (internal_client.InternalServerUnavailable, internal_client.InternalServerTimeout):
        return jsonify({"idle_seconds": 0}), 503
    result = jsonify(payload)
    result.headers["Cache-Control"] = "no-store"
    return result


@app.route("/api/desktop/computer-use/status")
async def desktop_computer_use_status():
    """Read the shell/daemon status from the shared desktop state contract."""

    from vibe import internal_client

    host_platform = _desktop_host_platform()
    if not _desktop_computer_use_supported():
        response_payload = jsonify(
            {
                "supported": False,
                "status": "unavailable",
                "reason": "unsupported_host",
                "enabled": None,
                "host_platform": host_platform,
            }
        )
        response_payload.headers["Cache-Control"] = "no-store"
        return response_payload

    status = await asyncio.to_thread(effective_computer_use_status)
    if status.status == "ready" and await internal_client.health_identity() is None:
        status = ComputerUseStatus("unavailable", "controller_unavailable", status.state)
    response_payload = jsonify(
        {
            "supported": True,
            "status": status.status,
            "reason": status.reason,
            "enabled": status.enabled,
            "host_platform": host_platform,
        }
    )
    response_payload.headers["Cache-Control"] = "no-store"
    return response_payload


@app.websocket("/ws/echo")
async def websocket_echo(websocket: WebSocket):
    if os.environ.get("VIBE_UI_ENABLE_WS_ECHO", "").lower() not in {"1", "true", "yes", "on"}:
        await websocket.close(code=1008)
        return

    client_host = websocket.client.host if websocket.client else ""
    if client_host != "testclient":
        try:
            client_address = ipaddress.ip_address(client_host)
        except ValueError:
            client_address = None
        if client_address is None or not client_address.is_loopback or not await local_origin.check(websocket.scope):
            await websocket.close(code=1008)
            return

    await websocket.accept()
    try:
        while True:
            message = await websocket.receive_text()
            await websocket.send_text(f"echo: {message}")
    except WebSocketDisconnect:
        return


async def _show_page_root(session_id: str) -> Path:
    # The service pins its home. Without a pin even finding the root can
    # resolve a symlink, before we have a directory to key the read by.
    if paths.pinned_service_home() is not None:
        return paths.get_show_page_dir(session_id)
    return await read_folder(
        None, functools.partial(paths.get_show_page_dir, session_id),
        opaque_key=(paths.get_show_page_dir, session_id),
    )


async def _read_show_page(session_id, operation, /, *args, on_timeout=None, **kwargs):
    """Only workspace reads. Never detach workspace creation, tokens or store work."""
    try:
        root = await _show_page_root(session_id)
        return await read_folder(root, functools.partial(operation, *args, **kwargs))
    except FolderTimeout:
        return on_timeout


_show_page_seed_locks = weakref.WeakValueDictionary()


async def _prepare_show_page(session_id: str) -> Path | None:
    from core.show_pages import ensure_show_page_dir, show_page_runtime_ready

    # Before offloading, one request always finished seeding before another
    # could observe a partially written shell. Keep that ordering per page.
    key = (asyncio.get_running_loop(), session_id)
    async with _show_page_seed_locks.setdefault(key, asyncio.Lock()):
        try:
            root = await _show_page_root(session_id)
            if await read_folder(root, functools.partial(show_page_runtime_ready, session_id)):
                return root
        except FolderTimeout:
            return None  # Silence is not evidence that a file needs creating.
        return await run_blocking(ensure_show_page_dir, session_id)


async def _show_page_store_call(operation):
    """Keep even cold SQLite bootstrap, the lookup and close on one worker."""
    def run():
        from core.show_pages import ShowPageStore

        with closing(ShowPageStore()) as store:
            return operation(store)

    return await asyncio.to_thread(run)


@app.websocket("/show/{session_id}/__vite_hmr")
async def show_runtime_hmr_websocket(websocket: WebSocket, session_id: str):
    from core.show_pages import ShowPageError

    if not _show_runtime_hmr_origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    remote_config = _load_remote_access_config()
    local_request = _websocket_is_local_request(websocket, remote_config)
    from vibe.show_live_authority import ShowAccessEnded, ShowFence
    from vibe.authorization import context_from_session_payload, instance_owner_context

    fence = ShowFence(session_id)
    authorization_context = instance_owner_context()
    if not local_request:
        from vibe import remote_access

        try:
            fence = await asyncio.to_thread(
                ShowFence.remote, session_id, websocket.cookies.get(remote_access.SESSION_COOKIE_NAME),
                _websocket_normalized_host(websocket),
            )
        except ShowAccessEnded as exc:
            await _close_websocket_for_authorization(websocket, exc.state, subprotocol="vite-hmr")
            return
        except Exception:
            await _close_websocket_for_authorization(websocket, "unavailable", subprotocol="vite-hmr")
            return
        authorization_context = context_from_session_payload(fence.resolution.payload)
        if not (_show_page_mutation_allowed(authorization_context)
                and _show_page_resource_access_allowed(authorization_context, session_id)):
            await websocket.close(code=1008)
            return

    try:
        page = await _show_page_store_call(
            lambda store: store.require_access(session_id, user_context=authorization_context)
        )
    except ShowPageError:
        await websocket.close(code=1008)
        return
    # The authenticated /show/ surface is the editor path for every online
    # audience mode. Limited /p admission remains a separate shared-runtime
    # boundary, but choosing Limited must not break the owner's live preview.
    if page is None or page.visibility not in {"private", "limited", "public"}:
        await websocket.close(code=1008)
        return

    if not await _read_show_page(session_id, lambda: paths.get_show_page_dir(session_id).is_dir()):
        await websocket.close(code=1008)
        return

    await _serve_show_hmr(websocket, fence)


async def _monitor_instance_stream(fence):
    from vibe.sse_broker import broker, SSE_BROKER_CLOSED_EVENT

    sub_id, queue = broker.subscribe_authorization()
    try:
        while True:
            try:
                kind, _ = await asyncio.wait_for(queue.get(), _AUTHORIZATION_REVISION_RECHECK_SECONDS)
                if kind == SSE_BROKER_CLOSED_EVENT:
                    return
            except asyncio.TimeoutError:
                pass
            await fence.check()
    finally:
        broker.unsubscribe(sub_id)


async def _serve_show_hmr(websocket, fence, *, external_prefix=None):
    from vibe.show_live_authority import ShowAccessEnded

    tasks = (asyncio.create_task(_proxy_show_runtime_websocket(websocket, fence.session_id, fence=fence,
                                                               external_prefix=external_prefix)),
             asyncio.create_task(_monitor_instance_stream(fence)))
    code = None
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            await task
        if tasks[1] in done:
            code = 1001
    except ShowAccessEnded as exc:
        code = _authorization_websocket_close_code(exc.state)
    except WebSocketDisconnect:
        logger.debug("Show HMR peer disconnected")
    except Exception:
        logger.debug("Show runtime HMR websocket unavailable", exc_info=True)
        code = 1011
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if code is not None:
        try:
            await websocket.close(code=code)
        except (WebSocketDisconnect, RuntimeError):
            # The peer or proxy may have closed first during shutdown.
            logger.debug("Show HMR peer disconnected before close (code=%s)", code)


@app.websocket("/p/{share_id}/__vite_hmr")
async def public_show_runtime_hmr_websocket(websocket: WebSocket, share_id: str):
    # Public visibility lets anyone view the page; it does not let a cross-site
    # page attach to its live socket.
    if not _show_runtime_hmr_origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    page = await _show_page_store_call(lambda store: store.get_by_share_id(share_id))
    if page is None or page.visibility != "public":
        await websocket.close(code=1008)
        return
    session_id = page.session_id

    if not await _read_show_page(session_id, lambda: paths.get_show_page_dir(session_id).is_dir()):
        await websocket.close(code=1008)
        return

    from vibe.show_live_authority import ShowFence

    await _serve_show_hmr(websocket, ShowFence(session_id, share_id=share_id),
                          external_prefix=f"/p/{quote(share_id, safe='')}")


async def _event_websocket(
    websocket: WebSocket,
    handler: Callable,
    *,
    allow_ping: bool = False,
):
    from vibe.event_websocket import stream_event_response

    # Reuse the exact-origin policy shared by Terminal and Show HMR. The
    # permission gate below is the original event route's, never Terminal's.
    if not await asyncio.to_thread(_terminal_origin_allowed, websocket):
        await websocket.close(code=1008)
        return

    async def response():
        # The adapter counts the accepted stream open as a request, but its
        # synthetic GET must not carry a page report from the socket handshake.
        scope = {
            **websocket.scope,
            "headers": [(key, value) for key, value in websocket.scope["headers"] if key.lower() != b"x-avibe-page"],
            "type": "http",
            "method": "GET",
            "scheme": "https" if websocket.scope["scheme"] == "wss" else "http",
        }
        return await app.dispatch_native_request(FastAPIRequest(scope), handler, parse_json=False)

    await stream_event_response(websocket, response, allow_ping=allow_ping)


@app.websocket("/api/events")
async def workbench_events_websocket(websocket: WebSocket):
    async def response():
        return await _workbench_events_stream(ping_supported=True)

    await _event_websocket(
        websocket,
        response,
        allow_ping=True,
    )


@app.websocket("/show/{session_id}/__show/events")
async def show_events_websocket(websocket: WebSocket, session_id: str):
    async def response():
        return await serve_private_show_page(session_id, "__show/events")

    await _event_websocket(websocket, response)


@app.websocket("/p/{share_id}/__show/events")
async def public_show_events_websocket(websocket: WebSocket, share_id: str):
    async def response():
        return await serve_public_show_page(share_id, "__show/events")

    await _event_websocket(websocket, response)


@app.websocket("/api/terminal/{session_id}")
async def terminal_websocket(websocket: WebSocket, session_id: str):
    if not _terminal_enabled():
        await websocket.accept()
        await websocket.close(code=1008)
        return
    if not TERMINAL_SUPPORTED:
        # POSIX-only — no PTY/tmux on native Windows.
        await websocket.accept()
        await websocket.close(code=1008)
        return
    # CSWSH guard. Local trusted terminal sockets have no cookie gate, so the
    # Origin must match the exact socket. Remote terminals are cookie-authenticated,
    # so pin them to the configured public origin as well.
    if not _terminal_origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    config = _load_remote_access_config()
    local_request = _websocket_is_local_request(websocket, config)
    from vibe.show_live_authority import InstanceStreamFence, ShowAccessEnded

    fence = remote_payload = None
    if not local_request:
        from vibe import remote_access
        from vibe.authorization import context_from_session_payload

        try:
            fence = await asyncio.to_thread(
                InstanceStreamFence.admit, getattr(websocket, "cookies", {}).get(remote_access.SESSION_COOKIE_NAME),
                _websocket_normalized_host(websocket),
            )
            remote_payload = fence.resolution.payload
            if not _websocket_context_authorized(context_from_session_payload(remote_payload), minimum_role="member"):
                await websocket.close(code=1008)
                return
            await fence.check()
        except ShowAccessEnded as exc:
            await _close_websocket_for_authorization(websocket, exc.state)
            return
        except Exception:
            await _close_websocket_for_authorization(websocket, "unavailable")
            return
    await websocket.accept()
    remote_addr = _websocket_client_host(websocket) or "unknown"
    remote_subject = None
    if remote_payload is not None:
        subject = str(remote_payload.get("sub") or "").strip()
        email = str(remote_payload.get("email") or "").strip()
        remote_subject = subject or email or None
    effective_session_id = _terminal_effective_session_id(session_id, remote_subject)
    session_ref = _terminal_session_log_ref(effective_session_id)
    logger.info("terminal.session_open session_ref=%s remote_addr=%s", session_ref, remote_addr)
    # Optional start directory for a brand-new session ("Open Terminal Here" from the Files
    # app). Validated server-side in the terminal service; an invalid/absent value silently
    # falls back to the default cwd and reattaching an existing session ignores it entirely.
    initial_cwd = websocket.query_params.get("cwd") or None
    handler_task = None
    authorization_revision_task = None
    try:
        service = get_terminal_service()
        service.start_reaper()
        handler_task = asyncio.create_task(
            service.handle_websocket(
                websocket,
                effective_session_id,
                initial_cwd=initial_cwd,
                **({"check_access": fence.check} if fence else {}),
            )
        )
        authorization_revision_task = (
            asyncio.create_task(_monitor_instance_stream(fence)) if fence else None
        )
        waiters = {handler_task}
        if authorization_revision_task is not None:
            waiters.add(authorization_revision_task)
        done, _pending = await asyncio.wait(
            waiters,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if authorization_revision_task is not None and authorization_revision_task in done:
            await authorization_revision_task
            await websocket.close(code=1001)
        else:
            await handler_task
    except ShowAccessEnded as exc:
        await websocket.close(code=_authorization_websocket_close_code(exc.state))
    except TerminalServiceError as exc:
        # Transient "try again shortly" conditions (not server faults): too_many_sessions (cap
        # full) and session_opening (the id is mid-open or mid-teardown). Close with 1013 so
        # the client can auto-retry instead of surfacing a hard error.
        transient = str(exc) in {"too_many_sessions", "session_opening"}
        await websocket.close(code=1013 if transient else 1011)
    except WebSocketDisconnect:
        return
    except Exception:
        logger.debug("Terminal websocket failed", exc_info=True)
        await websocket.close(code=1011)
    finally:
        tasks = (handler_task, authorization_revision_task)
        for task in tasks:
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in tasks if task is not None),
            return_exceptions=True,
        )
        logger.info("terminal.session_close session_ref=%s remote_addr=%s", session_ref, remote_addr)


@app.route("/api/terminal/<session_id>", methods=["DELETE"])
async def terminal_session_delete(session_id: str):
    if not _terminal_enabled():
        return jsonify({"ok": False, "error": "terminal_disabled"}), 403
    if not TERMINAL_SUPPORTED:
        return jsonify({"ok": False, "error": "terminal_unsupported"}), 403

    terminal_request = _terminal_http_request_adapter()
    if not _terminal_origin_allowed(terminal_request):
        return jsonify({"ok": False, "error": "terminal_origin_forbidden"}), 403
    context = getattr(g, "authorization_context", None)
    # Closing a terminal session is allowed for any authenticated runtime
    # viewer; the subject-scoped effective ID below prevents terminating a
    # different user's session. Opening remains Editor-only.
    if context is None or not context.has_role("viewer"):
        return jsonify({"ok": False, "error": "terminal_unauthorized"}), 403

    remote_payload = getattr(g, "remote_session_payload", None)
    remote_subject = None
    if isinstance(remote_payload, Mapping):
        subject = str(remote_payload.get("sub") or "").strip()
        email = str(remote_payload.get("email") or "").strip()
        remote_subject = subject or email or None
    effective_session_id = _terminal_effective_session_id(session_id, remote_subject)
    session_ref = _terminal_session_log_ref(effective_session_id)
    terminated = await get_terminal_service().terminate(effective_session_id)
    if not terminated:
        logger.info("terminal.session_delete_absent session_ref=%s", session_ref)
        return jsonify({"ok": False, "error": "terminal_session_not_found"}), 404
    logger.info("terminal.session_delete session_ref=%s", session_ref)
    return Response(status=204)


def _terminal_http_request_adapter() -> SimpleNamespace:
    scheme = "wss" if request.is_secure else "ws"
    return SimpleNamespace(
        scope=request._request.scope,
        headers=request.headers,
        cookies=request.cookies,
        client=SimpleNamespace(host=request.remote_addr or ""),
        url=SimpleNamespace(scheme=scheme),
    )


def _show_runtime_websocket_authorized(
    websocket: Any,
    *,
    minimum_role: str = "viewer",
    project_session_id: str | None = None,
) -> bool:
    config = _load_remote_access_config()
    if config is None:
        return _websocket_is_local_request(websocket)
    if _websocket_is_local_request(websocket, config):
        return True
    if not _remote_access_host_allowed(config, _websocket_normalized_host(websocket)):
        return False
    payload = _remote_access_websocket_session_payload(websocket, config)
    if payload is None:
        return False
    from vibe.authorization import context_from_session_payload

    context = context_from_session_payload(payload)
    return _websocket_context_authorized(
        context,
        minimum_role=minimum_role,
        project_session_id=project_session_id,
    )


def _websocket_context_authorized(
    context: Any,
    *,
    minimum_role: str,
    project_session_id: str | None = None,
) -> bool:
    if not context.has_role(minimum_role):
        return False
    if project_session_id is None or _has_runtime_management_access(context):
        return True
    if minimum_role == "viewer":
        return context.has_role("viewer")
    return _project_session_access_allowed(context, project_session_id, minimum_role)


def _project_session_access_allowed(context: Any, session_id: str, minimum_role: str) -> bool:
    from storage import project_access_service

    if context is None:
        return False
    if _has_runtime_management_access(context):
        return True
    # Project access keeps its own editor tier; it is not an instance floor.
    instance_floor = "member" if minimum_role == "editor" else minimum_role
    if not context.has_role(instance_floor):
        return False
    engine = _projects_engine()
    with engine.connect() as conn:
        from storage.agent_session_rows import is_bot_session

        if is_bot_session(conn, session_id):
            return False  # Bot chat does not grant this separate Project-scoped capability.
        role = project_access_service.get_effective_session_role(
            conn,
            context,
            session_id,
        )
    return project_access_service.role_allows(role, minimum_role)


async def _wait_for_project_session_access_loss(
    queue: Any,
    context: Any,
    session_id: str,
    minimum_role: str,
) -> None:
    from vibe.sse_broker import SSE_BROKER_CLOSED_EVENT

    while True:
        event_type, _payload = await queue.get()
        if event_type == SSE_BROKER_CLOSED_EVENT:
            return
        if event_type != "authorization.changed":
            continue
        if not _project_session_access_allowed(context, session_id, minimum_role):
            return


def _show_page_resource_access_allowed(context: Any, session_id: str) -> bool:
    """§3.2 ``/show`` admission: the Instance Viewer role alone. A partner's topic is its Owner's, while topics are on."""

    if is_partner_topic(session_id):
        from core.show_pages import show_page_rights

        with _projects_engine().connect() as conn:
            return show_page_rights(conn, session_id, context)[0]
    return context is not None and context.has_role("viewer")


def _show_page_mutation_allowed(context: Any) -> bool:
    """§3.2 mutation boundary: only an Instance Member/Owner may drive ``/show``."""

    return context is not None and context.has_role("member")


def _show_runtime_hmr_origin_allowed(websocket: Any) -> bool:
    """Gate every Show HMR socket on the page's own exact origin.

    Browsers do not apply same-origin policy to WebSocket handshakes, so a
    cross-site page could otherwise open the socket (local requests carry no
    cookie gate, and a public share has no gate at all). Show pages are served
    same-origin (their iframes keep ``allow-same-origin``), so the real client
    always presents a matching Origin. This is the terminal socket's contract.
    """
    return _terminal_origin_allowed(websocket)


def _authorization_websocket_close_code(state: str) -> int:
    if state == "revoked":
        return _AUTHORIZATION_REVOKED_WEBSOCKET_CLOSE_CODE
    if state == "unavailable":
        return _AUTHORIZATION_UNAVAILABLE_WEBSOCKET_CLOSE_CODE
    if state == "changed":
        return _AUTHORIZATION_CHANGED_WEBSOCKET_CLOSE_CODE
    return _AUTHORIZATION_LOGIN_REQUIRED_WEBSOCKET_CLOSE_CODE


async def _close_websocket_for_authorization(
    websocket: Any,
    state: str,
    *,
    subprotocol: str | None = None,
) -> None:
    if subprotocol is None:
        await websocket.accept()
    else:
        await websocket.accept(subprotocol=subprotocol)
    await websocket.close(code=_authorization_websocket_close_code(state))


def _remote_authorization_sse_frame(state: str) -> str:
    error = {
        "revoked": "remote_access_revoked",
        "unavailable": "remote_access_authorization_unavailable",
        "changed": "remote_access_authorization_changed",
    }.get(state, "remote_access_login_required")
    return (
        "event: remote.authorization\n"
        f"data: {json.dumps({'state': state, 'error': error}, separators=(',', ':'))}\n\n"
    )


def _remote_access_websocket_session_payload(websocket: Any, config: V2Config | None) -> dict[str, Any] | None:
    """Compatibility sync helper for tests and non-ASGI adapters."""

    return _remote_access_websocket_session_claims(websocket, config)


def _remote_access_websocket_session_claims(websocket: Any, config: V2Config | None) -> dict[str, Any] | None:
    """Return current remote claims for synchronous compatibility callers."""

    if config is None or _websocket_is_local_request(websocket, config):
        return None
    if not _remote_access_host_allowed(config, _websocket_normalized_host(websocket)):
        return None
    from vibe import remote_access

    if not config.remote_access.vibe_cloud.enabled or not config.remote_access.vibe_cloud.has_credential('session_secret'):
        return None
    identity = remote_access.parse_session_identity(
        config,
        websocket.cookies.get(remote_access.SESSION_COOKIE_NAME),
    )
    if identity is None:
        return None
    resolution = remote_access.resolve_current_authorization(config, identity)
    return resolution.payload if resolution.current else None


def _remote_access_websocket_subject(websocket: Any) -> str | None:
    payload = _remote_access_websocket_session_payload(websocket, _load_remote_access_config())
    if not payload:
        return None
    subject = str(payload.get("sub") or "").strip()
    email = str(payload.get("email") or "").strip()
    return subject or email or None


def _terminal_effective_session_id(client_session_id: str, remote_subject: str | None) -> str:
    safe_client_id = sanitize_session_id(client_session_id)
    if not remote_subject:
        return safe_client_id
    subject_hash = hashlib.sha256(remote_subject.encode("utf-8")).hexdigest()[:16]
    return f"{subject_hash}-{safe_client_id[:63]}"


def _terminal_session_log_ref(effective_session_id: str) -> str:
    return hashlib.sha256(effective_session_id.encode("utf-8")).hexdigest()[:16]


def _terminal_origin_allowed(websocket: Any) -> bool:
    origin = _request_origin(websocket.headers.get("origin"))
    if not origin:
        return False
    parsed_origin = urlparse(origin)
    if _normalized_host(parsed_origin.netloc) != _websocket_normalized_host(websocket):
        return False
    # Mirror _show_runtime_websocket_authorized's local classification: loopback AND
    # private setup-host requests are both accepted without a cookie, so both must clear
    # the exact scheme+port check below. Without the config, _websocket_is_local_request
    # cannot recognize a setup-host request as local and we would fall through to the
    # remote host-only relaxation, letting a same-host page on a different scheme/port
    # open a cross-origin terminal socket. Remote (public-host + cookie) requests only
    # need the host match already verified above.
    config = _load_remote_access_config()
    if not _websocket_is_local_request(websocket, config):
        if config is None:
            return False
        return _remote_access_public_origin_matches(origin, config)
    origin_port = _origin_port(parsed_origin.netloc, parsed_origin.scheme)
    websocket_scheme = _websocket_effective_scheme(websocket)
    request_port = _origin_port(_websocket_effective_request_host(websocket), websocket_scheme)
    return origin_port == request_port and _terminal_origin_scheme_matches_socket(
        parsed_origin.scheme,
        websocket_scheme,
    )


def _origin_port(netloc: str | None, scheme: str | None) -> int | None:
    if not netloc:
        return None
    parsed = urlparse(f"//{netloc}")
    try:
        explicit_port = parsed.port
    except ValueError:
        return None
    if explicit_port is not None:
        return explicit_port
    normalized_scheme = (scheme or "").lower()
    if normalized_scheme in {"https", "wss"}:
        return 443
    if normalized_scheme in {"http", "ws"}:
        return 80
    return None


def _terminal_origin_scheme_matches_socket(origin_scheme: str | None, socket_scheme: str | None) -> bool:
    origin_secure = (origin_scheme or "").lower() == "https"
    socket_secure = (socket_scheme or "").lower() == "wss"
    return origin_secure == socket_secure


def _websocket_is_local_request(websocket: Any, config: V2Config | None = None) -> bool:
    if (getattr(websocket, "scope", None) or {}).get(DIRECT_INGRESS_SCOPE_KEY) is not None:
        # Same rule as _is_direct_ingress_request: never local.
        return False
    if _websocket_has_untrusted_forwarded_metadata(websocket):
        return False
    if _websocket_has_trusted_forwarded_metadata(websocket) and _websocket_trusted_forwarded_host(websocket) is None:
        return False
    if _websocket_trusted_public_origin_local_request(websocket, config):
        return True
    client_host = _websocket_client_host(websocket)
    if not _websocket_has_trusted_forwarded_metadata(websocket) and client_host == "testclient":
        return _is_loopback_host(websocket.headers.get("host"))
    try:
        client_address = ipaddress.ip_address(client_host)
    except ValueError:
        client_address = None
    if (
        not _websocket_has_trusted_forwarded_metadata(websocket)
        and client_address is not None
        and client_address.is_loopback
        and _is_loopback_host(_websocket_effective_request_host(websocket))
    ):
        return local_origin.allowed(getattr(websocket, 'scope', None) or {})
    if _websocket_is_trusted_docker_loopback_request(websocket):
        return True
    return binding_state(config) is BindingState.UNBOUND and _websocket_is_setup_host_request(websocket, config)


def _websocket_has_forwarded_metadata(websocket: Any) -> bool:
    forwarded_headers = (
        "Forwarded",
        "X-Forwarded-For",
        "X-Forwarded-Host",
        "X-Forwarded-Proto",
        "X-Forwarded-Port",
        "X-Real-IP",
        "X-Original-Forwarded-For",
        "True-Client-IP",
        "CF-Connecting-IP",
        "CF-Ray",
        "CF-Visitor",
        "CF-IPCountry",
    )
    return any(websocket.headers.get(header) for header in forwarded_headers)


def _websocket_has_trusted_forwarded_metadata(websocket: Any) -> bool:
    return _websocket_is_explicitly_trusted_proxy_peer(websocket) and _websocket_has_forwarded_metadata(websocket)


def _websocket_has_untrusted_forwarded_metadata(websocket: Any) -> bool:
    return _websocket_has_forwarded_metadata(websocket) and not _websocket_is_explicitly_trusted_proxy_peer(websocket)


def _websocket_client_host(websocket: Any) -> str:
    client_host = websocket.client.host if websocket.client else ""
    if client_host == "testclient":
        return websocket.headers.get(TEST_REMOTE_ADDR_HEADER) or client_host
    return client_host


def _websocket_peer_address(websocket: Any) -> ipaddress._BaseAddress | None:
    client_host = _websocket_client_host(websocket).strip()
    if not client_host or client_host in {"localhost", "testclient"}:
        return None
    try:
        address = ipaddress.ip_address(client_host)
    except ValueError:
        return None
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped or address


def _websocket_is_explicitly_trusted_proxy_peer(websocket: Any) -> bool:
    configured = os.environ.get(TRUSTED_PROXY_IPS_ENV, "")
    if not configured.strip():
        return False
    peer = _websocket_peer_address(websocket)
    if peer is None:
        return False
    for raw_entry in configured.split(","):
        entry = raw_entry.strip()
        if not entry:
            continue
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            logger.warning("Ignoring invalid %s entry: %s", TRUSTED_PROXY_IPS_ENV, entry)
            continue
        if peer in network:
            return True
    return False


def _websocket_trusted_forwarded_host(websocket: Any) -> str | None:
    if not _websocket_is_explicitly_trusted_proxy_peer(websocket):
        return None
    forwarded_host = websocket.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
    if not _forwarded_host_is_safe(forwarded_host):
        return None
    if _forwarded_host_has_explicit_port(forwarded_host):
        return forwarded_host
    forwarded_port = _websocket_trusted_forwarded_port(websocket)
    if forwarded_port is None:
        return forwarded_host
    return f"{forwarded_host}:{forwarded_port}"


def _websocket_trusted_forwarded_port(websocket: Any) -> int | None:
    raw_port = websocket.headers.get("X-Forwarded-Port", "").split(",")[0].strip()
    if not raw_port:
        return None
    if not raw_port.isdigit():
        return None
    port = int(raw_port)
    if port < 1 or port > 65535:
        return None
    return port


def _websocket_effective_request_host(websocket: Any) -> str:
    return _websocket_trusted_forwarded_host(websocket) or websocket.headers.get("host")


def _websocket_effective_scheme(websocket: Any) -> str:
    if _websocket_is_explicitly_trusted_proxy_peer(websocket):
        forwarded_proto = websocket.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        if forwarded_proto == "https":
            return "wss"
        if forwarded_proto == "http":
            return "ws"
        if forwarded_proto in {"ws", "wss"}:
            return forwarded_proto
    return websocket.url.scheme


def _websocket_trusted_forwarded_origin_identity(websocket: Any) -> tuple[str, str, int | None] | None:
    trusted_forwarded_host = _websocket_trusted_forwarded_host(websocket)
    if trusted_forwarded_host is None:
        return None
    forwarded_proto = websocket.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    if forwarded_proto == "wss":
        forwarded_proto = "https"
    elif forwarded_proto == "ws":
        forwarded_proto = "http"
    if forwarded_proto not in {"http", "https"}:
        return None
    return (
        forwarded_proto,
        _normalized_host(trusted_forwarded_host),
        _origin_port(trusted_forwarded_host, forwarded_proto),
    )


def _websocket_trusted_forwarded_client_address(websocket: Any) -> ipaddress._BaseAddress | None:
    if not _websocket_is_explicitly_trusted_proxy_peer(websocket):
        return None
    raw_client = websocket.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    if not raw_client:
        return None
    try:
        address = ipaddress.ip_address(raw_client)
    except ValueError:
        return None
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped or address


def _websocket_local_trust_peer_address(websocket: Any) -> ipaddress._BaseAddress | None:
    if not _websocket_has_trusted_forwarded_metadata(websocket):
        return _websocket_peer_address(websocket)
    if _websocket_trusted_forwarded_host(websocket) is None:
        return None
    return _websocket_trusted_forwarded_client_address(websocket)


def _websocket_is_trusted_docker_peer(websocket: Any) -> bool:
    if not _env_flag_enabled("VIBE_REMOTE_ALLOW_DOCKER_LOOPBACK_PEERS"):
        return False
    if not _has_loopback_only_docker_port_binding():
        return False
    address = _websocket_peer_address(websocket)
    if address is None:
        return False

    return (address in _trusted_docker_loopback_peer_addresses()
            and (not address.is_loopback or local_origin.allowed(getattr(websocket, 'scope', None) or {})))


def _websocket_is_trusted_docker_loopback_request(websocket: Any) -> bool:
    if _websocket_has_forwarded_metadata(websocket):
        return False
    if not _is_loopback_host(websocket.headers.get("host")):
        return False
    return _websocket_is_trusted_docker_peer(websocket)


def _websocket_is_private_peer(websocket: Any) -> bool:
    address = _websocket_peer_address(websocket)
    return address is not None and _is_private_address(address)


def _websocket_is_private_peer_address(address: ipaddress._BaseAddress | None) -> bool:
    return address is not None and _is_private_address(address)


def _websocket_trusted_public_origin_local_request(websocket: Any, config: V2Config | None) -> bool:
    scope = getattr(websocket, 'scope', {}) or {}
    peer = _websocket_peer_address(websocket)
    return (_declared_proxy_admits(config, websocket.headers, peer,
                                   direct_ingress=scope.get(DIRECT_INGRESS_SCOPE_KEY) is not None,
                                   websocket=scope.get('type') == 'websocket')
            and (not peer.is_loopback or local_origin.allowed(scope)))


def _websocket_peer_shares_setup_host_network(
    websocket: Any,
    setup_address: ipaddress._BaseAddress,
    peer: ipaddress._BaseAddress | None = None,
) -> bool:
    peer = peer or _websocket_peer_address(websocket)
    if peer is None:
        return False
    if peer.version != setup_address.version:
        mapped = getattr(peer, "ipv4_mapped", None)
        if mapped is None or mapped.version != setup_address.version:
            return False
        peer = mapped
    network = _setup_host_trust_network(setup_address)
    if network is None:
        return False
    return peer in network


def _websocket_is_wildcard_setup_host_request(websocket: Any, config: V2Config | None) -> bool:
    if config is None:
        return False
    setup_host = _normalized_host(getattr(config.ui, "setup_host", ""))
    if not _is_wildcard_setup_host(setup_host):
        return False
    if _websocket_has_forwarded_metadata(websocket):
        return False

    try:
        host_address = ipaddress.ip_address(_websocket_normalized_host(websocket))
    except ValueError:
        return False
    if host_address.is_unspecified:
        return False
    if not _is_private_address(host_address):
        return False
    if _local_interface_network(host_address, interface_filter=_allows_wildcard_setup_host_trust) is None:
        return False
    if not _websocket_is_private_peer(websocket):
        return False
    if _is_tailscale_overlay_address(host_address):
        peer_address = _websocket_peer_address(websocket)
        return peer_address is not None and _is_trusted_tailscale_peer(peer_address)
    return _websocket_peer_shares_setup_host_network(websocket, host_address)


def _websocket_is_setup_host_request(websocket: Any, config: V2Config | None) -> bool:
    if config is None:
        return False
    setup_host = _normalized_host(getattr(config.ui, "setup_host", ""))
    if not setup_host:
        return False
    if _is_wildcard_setup_host(setup_host):
        return _websocket_is_wildcard_setup_host_request(websocket, config)
    if _is_loopback_host(setup_host):
        return False
    try:
        setup_address = ipaddress.ip_address(setup_host)
    except ValueError:
        return False
    if not _is_private_address(setup_address):
        return False
    if _websocket_normalized_host(websocket) != setup_host:
        return False
    if _websocket_has_untrusted_forwarded_metadata(websocket):
        return False
    peer_address = _websocket_local_trust_peer_address(websocket)
    if not _websocket_is_private_peer_address(peer_address):
        return False
    if _is_tunnel_wildcard_bind(config):
        return _websocket_peer_shares_setup_host_network(websocket, setup_address, peer_address)
    return True


def _websocket_normalized_host(websocket: Any) -> str:
    return _normalized_host(_websocket_effective_request_host(websocket))


def __getattr__(name: str) -> Any:
    if name in {"ClientSession", "ClientConnectionError", "WSMsgType"}:
        import aiohttp

        return getattr(aiohttp, name)
    raise AttributeError(name)


async def _proxy_show_runtime_websocket(
    websocket: WebSocket,
    session_id: str,
    *,
    fence,
    external_prefix: str | None = None,
) -> None:
    from core.show_runtime import (
        ShowRuntimeContext,
        ShowRuntimeProtocolEnvelope,
        get_show_runtime_manager,
    )

    if external_prefix is None:
        external_prefix = f"/show/{quote(session_id, safe='')}"
        context = ShowRuntimeContext.PRIVATE
    else:
        context = ShowRuntimeContext.SHARED
    runtime_path = f"{external_prefix.rstrip('/')}/__vite_hmr"
    if websocket.url.query:
        runtime_path = f"{runtime_path}?{websocket.url.query}"
    requested_protocols = {
        part.strip()
        for part in getattr(websocket, "headers", {}).get("sec-websocket-protocol", "").split(",")
        if part.strip()
    }
    # Vite's restart probe offers vite-ping, not vite-hmr. Selecting a protocol
    # the browser did not offer makes even a healthy runtime look unavailable.
    protocol = "vite-ping" if "vite-ping" in requested_protocols else "vite-hmr"
    manager = get_show_runtime_manager()
    target = await manager.websocket_target(
        runtime_path,
        envelope=ShowRuntimeProtocolEnvelope(context),
    )
    # Keep the module's replaceable session factory, but only load aiohttp
    # for an HMR connection, not for every server startup.
    from aiohttp import ClientConnectionError, WSMsgType

    async with sys.modules[__name__].ClientSession() as session:
        try:
            upstream = await asyncio.wait_for(
                session.ws_connect(
                    target.url,
                    headers=target.headers,
                    protocols=[protocol],
                    autoping=True,
                ),
                timeout=5.0,
            )
        except asyncio.TimeoutError:
            await manager.invalidate_websocket_target(target, reason="hmr_timeout")
            raise
        except ClientConnectionError:
            await manager.invalidate_websocket_target(target, reason="hmr_connection_error")
            raise
        async with upstream:
            # Refuse absent/evicted contexts and upstream errors before Upgrade.
            # Do not retire the shared process for an HTTP handshake rejection.
            if upstream.protocol != protocol:
                raise RuntimeError("Show Runtime did not negotiate the requested WebSocket protocol")
            if websocket.client_state is WebSocketState.CONNECTING:
                if (await websocket.receive())["type"] != "websocket.connect":
                    return
            await fence.check()
            await websocket.accept(subprotocol=protocol)

            async def client_to_upstream():
                from core.show_runtime_address import hmr_message

                editor_root = await _show_page_root(session_id) if context is ShowRuntimeContext.PRIVATE else None
                try:
                    while True:
                        message = await websocket.receive()
                        if message["type"] == "websocket.disconnect":
                            return
                        text = await hmr_message(message.get("text"), editor_root=editor_root)
                        if text and protocol == "vite-hmr":
                            await fence.check()
                            await upstream.send_str(text)
                except WebSocketDisconnect:
                    return

            async def upstream_to_client():
                async for message in upstream:
                    if message.type == WSMsgType.TEXT:
                        await fence.check()
                        await websocket.send_text(message.data)
                    elif message.type == WSMsgType.BINARY:
                        await fence.check()
                        await websocket.send_bytes(message.data)
                    elif message.type in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}:
                        return

            tasks = (asyncio.create_task(client_to_upstream()), asyncio.create_task(upstream_to_client()))
            try:
                done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    await task
                if websocket.client_state is WebSocketState.CONNECTED and websocket.application_state is WebSocketState.CONNECTED:
                    code = upstream.close_code
                    await websocket.close(code=code if code and code not in {1005, 1006, 1015} else 1011)
            finally:
                # gather() alone waits forever for the browser receive after the
                # upstream iterator ends, and leaks pumps on route revocation.
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)


def _can_read_vault_agent_status() -> bool:
    """Admit only direct loopback callers or signed-in remote Owners.

    Rejects synthetic Owner contexts granted to unauthenticated public-origin
    proxy visitors or unbound LAN setup hosts.
    """
    authorization_context = _request_authorization_context()
    if authorization_context is None or not authorization_context.is_instance_owner:
        return False
    if authorization_context.is_remote:
        return bool(authorization_context.subject)
    return _is_direct_loopback_connection()


def _filter_doctor_report_for_caller(report: Any, *, allow_vault_agent: bool) -> Any:
    """Strip Owner-only resident helper diagnostics from Doctor reports for other callers."""
    if allow_vault_agent or not isinstance(report, dict) or not isinstance(report.get("groups"), list):
        return report
    filtered_groups: list[dict[str, Any]] = []
    summary = {"pass": 0, "warn": 0, "fail": 0}
    for group in report["groups"]:
        if not isinstance(group, dict):
            continue
        raw_items = group.get("items")
        if not isinstance(raw_items, list):
            filtered_groups.append(group)
            continue
        kept_items = [
            item
            for item in raw_items
            if not (isinstance(item, dict) and str(item.get("code") or "").startswith("vault.agent."))
        ]
        if not kept_items and raw_items:
            continue
        for item in kept_items:
            if isinstance(item, dict):
                status = item.get("status")
                if status in summary:
                    summary[status] += 1
        filtered_groups.append({**group, "items": kept_items})
    return {
        **report,
        "groups": filtered_groups,
        "summary": summary,
        "ok": summary["fail"] == 0,
    }


@app.route("/api/doctor", methods=["GET"])
def doctor_get():
    payload = {}
    doctor_path = paths.get_runtime_doctor_path()
    if doctor_path.exists():
        payload = json.loads(doctor_path.read_text(encoding="utf-8"))
    return jsonify(_filter_doctor_report_for_caller(payload, allow_vault_agent=_can_read_vault_agent_status()))


@app.route("/api/config", methods=["GET"])
def config_get():
    from core.services import settings as settings_service

    # On a truly fresh install no config file exists yet, but the setup
    # wizard (and the provider-config modal it reuses, which calls
    # ``getConfig()``) must still load. Serve an in-memory default whose
    # ``setup_state.needs_setup`` is True so the wizard shows and a fresh
    # default is never mistaken for a completed setup. The write side
    # (``save_config``) already creates the file on the first real save.
    config = settings_service.load_config_or_default()
    authorization_context = getattr(g, "authorization_context", None)
    payload = _config_api_payload_for_context(config, authorization_context)
    return jsonify(payload)


def _config_payload_for_context(config: Any, authorization_context: Any) -> dict[str, Any]:
    """Project configuration by Instance role, independent of request origin."""

    from vibe import api

    return _filter_client_config(api.client_config_payload(config), authorization_context)


def _filter_client_config(result, authorization_context):
    from vibe import api

    if authorization_context is None or authorization_context.can_manage_instance:
        if not manages(authorization_context):
            for key in ("direct", "public_relay_trial"):
                result["remote_access"]["vibe_cloud"].pop(key, None)
            web_search = result["model_hub"].get("hosted_tools", {}).get("web_search", {})
            web_search.pop("source_filter_policy", None)
            web_search.pop("source_filter", None)
        return result
    return api.non_owner_client_payload(result)


def _routing_name_for_backend(backend: str) -> str:
    """A modal's backend choice saved as routing names that backend's built-in Agent."""
    from core.vibe_agents import VibeAgentStore

    store = VibeAgentStore(track_changes=False)
    try:
        return store.routing_name_for_backend(backend)
    finally:
        store.close()


def _config_api_payload_for_context(config: Any, authorization_context: Any) -> dict[str, Any]:
    """Return the complete payload exposed by the config API."""

    from config.v2_config import hub_supply_block, is_model_hub_enabled
    from modules.agents.catalog import AGENT_BACKENDS
    from vibe.browser_loopback import local_browser_channel_enabled

    payload = _config_payload_for_context(config, authorization_context)
    payload["capabilities"] = {
        "model_hub": {"enabled": is_model_hub_enabled()},
        "browser_channel_settings": bool(
            device_channel_release.SHIPS_V1 and authorization_context
            and authorization_context.can_change_owner_machine_settings
        ),
        "browser_lan": bool(config.remote_access.vibe_cloud.instance_id and local_browser_channel_enabled()
                            and device_channel_release.browser_account_channel_available(
                                generation=device_channel_release.browser_account_loaded_generation(),
                            )),
    }
    # Read-only, like ``capabilities``: why the Model Hub leaves a backend no model to run on.
    payload["agent_supply_blocks"] = {
        backend: block
        for backend in AGENT_BACKENDS
        if (block := hub_supply_block(backend, config.model_hub)) is not None
    }
    return payload


_POINT_SETTING = "/api/settings/experimental/restore-points"
_POINTS = "/api/sessions/{session_id}/restore-points"


_WHITEBOARD_SETTING = "/api/settings/experimental/session-whiteboard"
_EDIT_SETTING = "/api/settings/experimental/context-rewrite"
_EDITOR = "/api/sessions/{session_id}/context-rewrite"
_DESKTOP_CONTROL_SETTING = "/api/settings/computer-use/full-desktop"
_BROWSER_EXTENSION_SETTING = "/api/settings/browser-extension"


@app.get(_DESKTOP_CONTROL_SETTING, include_in_schema=False)
@app.put(_DESKTOP_CONTROL_SETTING, include_in_schema=False)
async def desktop_control_setting(starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        authority = getattr(g, "authorization_context", None)
        if not authority or not authority.can_change_desktop_control:
            return jsonify({"ok": False, "code": "not_owner"}), 403
        availability = await _desktop_control_setting_availability()
        try:
            config = await asyncio.to_thread(V2Config.load)
            enabled = config.runtime.computer_use_desktop_enabled
        except (OSError, ValueError):
            enabled = None
        if request.method == "GET":
            return jsonify({**availability, "enabled": enabled})
        body = request.json
        if not isinstance(body, dict) or set(body) != {"enabled"} or type(body["enabled"]) is not bool:
            return jsonify({"ok": False, "code": "invalid_payload"}), 400
        if body["enabled"] and not availability["available"]:
            return jsonify({
                "ok": False,
                "code": "desktop_control_unavailable",
                "reason": availability["reason"],
            }), 409
        try:
            config = await asyncio.to_thread(
                api.save_config,
                {"runtime": {"computer_use_desktop_enabled": body["enabled"]}},
                user_context=authority,
                desktop_control_choice=True,
            )
        except (ValueError, OSError):
            return jsonify({
                "ok": False,
                "code": "desktop_control_save_failed",
                "reason": "desktop_control_save_failed",
            }), 409
        return jsonify({
            **availability,
            "enabled": config.runtime.computer_use_desktop_enabled,
        })

    return await _dispatch_native_ui_request(starlette_request, handler)


def _browser_extension_repair_response():
    response = jsonify({"ok": False, "code": "browser_channel_config_recovery_required"})
    response.headers["Cache-Control"] = "no-store"
    return response, 409


async def _browser_extension_setting_response(choice):
    from vibe import internal_client

    enabled = choice.enabled
    transition = choice.transition
    activation = "off" if not enabled else "unknown"
    if enabled and choice.blocked is None:
        from storage.browser_channel_lifecycle import valid_id

        controller = await internal_client.health_identity() or {}
        expected = transition.id
        controller_loaded = controller.get("browser_account_loaded_generation")
        ui_loaded = device_channel_release.browser_account_loaded_generation()
        known = tuple(value if value is False or valid_id(value) else None
                      for value in (ui_loaded, controller_loaded))
        if any(state is not None and state != expected for state in known):
            activation = "restart_required"
        elif known == (expected, expected):
            activation = "applied"
    response = jsonify({
        "enabled": enabled, "activation": activation,
        "can_enable": choice.can_enable,
        **({"decision_id": transition.id} if enabled else {}),
        **({"blocked": choice.blocked} if choice.blocked else {}),
        **({"closure": "closed"} if choice.closed else {}),
    })
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get(_BROWSER_EXTENSION_SETTING, include_in_schema=False)
@app.put(_BROWSER_EXTENSION_SETTING, include_in_schema=False)
async def browser_extension_setting(starlette_request: FastAPIRequest):
    async def handler():
        from vibe import browser_channel_setting as setting

        authority = getattr(g, "authorization_context", None)
        if not authority or not authority.can_change_owner_machine_settings:
            return jsonify({"ok": False, "code": "not_owner"}), 403
        if request.method == "GET":
            try:
                choice = await asyncio.to_thread(setting.read_settings)
            except setting.STORAGE_ERRORS:
                response = jsonify({"code": "browser_channel_settings_unavailable"})
                response.headers["Cache-Control"] = "no-store"
                return response, 503
            return await _browser_extension_setting_response(choice)
        body = request.json
        if (not isinstance(body, dict) or type(body.get("enabled")) is not bool
                or not body.keys() <= ({"enabled"} if body["enabled"] else {"enabled", "decision_id"})):
            return jsonify({"ok": False, "code": "invalid_payload"}), 400
        expected = body.get("decision_id")
        if expected is not None and not isinstance(expected, str):
            return jsonify({"ok": False, "code": "invalid_payload"}), 400
        identity = getattr(g, "remote_session_identity", None) or {}
        try:
            choice = await asyncio.to_thread(
                setting.save_choice, body["enabled"], authority, expected_binding=identity.get("_device_binding"),
                expected_decision=expected,
            )
        except setting.ConfigRepairRequired:
            return _browser_extension_repair_response()
        except setting.PairingUnavailable:
            return jsonify({"ok": False, "code": "browser_channel_pairing_unavailable"}), 409
        except setting.DecisionChanged:
            return jsonify({"ok": False, "code": "browser_channel_decision_changed"}), 409
        except setting.ReleaseNotReady:
            return jsonify({"ok": False, "code": "browser_channel_release_not_ready"}), 409
        except setting.OwnerRequired:
            return jsonify({"ok": False, "code": "not_owner"}), 403
        except setting.STORAGE_ERRORS:
            return jsonify({"ok": False, "code": "browser_channel_settings_unavailable"}), 503
        if not choice.enabled and setting.release_ready():
            from dataclasses import replace

            try:
                display = await asyncio.to_thread(setting.read_settings)
                choice = replace(display, closed=choice.closed and display.transition == choice.transition)
            except setting.STORAGE_ERRORS:
                # A failed presentation read cannot undo a successful Off.
                pass
        return await _browser_extension_setting_response(choice)

    return await _dispatch_native_ui_request(starlette_request, handler)


# Fixed English guidance for Agents using the Web API. The UI localizes by code.
_EDITOR_OFF = {
    _EDIT_SETTING: "Context rewrite is off. It is turned on in Settings › Experimental › Context rewrite. "
                   "Do not turn it on unless the user asked.",
    _POINT_SETTING: "Restore points are off. They are turned on in Settings › Experimental › Restore points. "
                    "Do not turn them on unless the user asked.",
}
_EDITOR_REFUSALS = {
    "needs_restore_points": (
        "Saving a rewrite needs Restore points on (Settings › Experimental › Restore points): it saves one first.",
        _POINT_SETTING,
    ),
    "busy": (
        "This conversation is running a Turn. Edits wait until it is idle; you cannot change the conversation "
        "you are running in.", None,
    ),
    "stale_head": ("The conversation changed since you listed it. List it again and redo the change.", None),
    "not_owner": ("Only the instance owner can do this.", None),
}


def _editor_refusal(code: str, *, setting: str | None = None, **fields):
    status = {"not_owner": 403, "not_found": 404, "unavailable": 503, "invalid_payload": 400}.get(code, 409)
    if code == "feature_off" and setting is not None:
        message, switch = _EDITOR_OFF[setting], setting
    else:
        message, switch = _EDITOR_REFUSALS.get(code, (None, None))
    if message:
        fields["message"] = message
    if switch:
        fields["switch"] = switch.rsplit("/", 1)[-1]
    return jsonify({"ok": False, "code": code, **fields}), status


def _context_owner_path(path: str) -> bool:
    return path in {_POINT_SETTING, _EDIT_SETTING, _WHITEBOARD_SETTING} or (
        path.startswith("/api/sessions/") and ("/restore-points" in path or "/context-rewrite" in path)
    )


@app.get(_WHITEBOARD_SETTING, include_in_schema=False)
@app.put(_WHITEBOARD_SETTING, include_in_schema=False)
async def session_whiteboard_setting(starlette_request: FastAPIRequest):
    async def handler():
        from core.handlers.request_preview import preview_caller
        from storage import session_digest
        from vibe import internal_client

        authority = getattr(g, "authorization_context", None)
        if not manages(authority):
            return jsonify({"ok": False, "code": "not_owner"}), 403
        if request.method == "PUT":
            try:
                result = await internal_client.session_digest({'authority': preview_caller(authority), 'settings': request.json})
            except Exception as exc:
                logger.warning('Session whiteboard unavailable: %s', type(exc).__name__)
                return _editor_refusal('unavailable')
            code = result.get('code')
            return jsonify(result), 200 if 'enabled' in result else {'invalid_payload': 400, 'not_owner': 403}.get(code, 503)
        data = await _session_db(lambda: _projects_engine().connect(), session_digest.settings)
        return jsonify(data)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.get(_EDIT_SETTING, include_in_schema=False)
@app.put(_EDIT_SETTING, include_in_schema=False)
@app.post(_EDITOR + "/list", include_in_schema=False)
@app.post(_EDITOR + "/detail", include_in_schema=False)
@app.post(_EDITOR + "/preview-edit", include_in_schema=False)
@app.post(_EDITOR + "/save", include_in_schema=False)
async def context_rewrite_api(starlette_request: FastAPIRequest):
    async def handler():
        from core.handlers.request_preview import preview_caller
        from storage import context_rewrite
        from vibe import internal_client

        refuse = functools.partial(_editor_refusal, setting=_EDIT_SETTING)
        authority = getattr(g, "authorization_context", None)
        if not manages(authority):
            return refuse("not_owner")
        try:
            if request.path == _EDIT_SETTING and request.method == "PUT":
                body = request.json
                if not isinstance(body, dict) or set(body) != {"enabled"} or type(body["enabled"]) is not bool:
                    return refuse("invalid_payload")
                await _session_db(lambda: _projects_engine().begin(), context_rewrite.set_enabled, body["enabled"])
                return jsonify(body)
            enabled = await _session_db(lambda: _projects_engine().connect(), context_rewrite.enabled)
            if request.path == _EDIT_SETTING:
                return jsonify({"enabled": enabled})
            if not enabled:
                return refuse("feature_off")
            payload = request.json
            if not isinstance(payload, dict):
                return refuse("invalid_payload")
            result = await internal_client.context_rewrite({
                "caller": preview_caller(authority), "session_id": await _person_of(starlette_request.path_params["session_id"]) or "",
                "action": request.path.rsplit("/", 1)[-1], "payload": payload, "language": _request_ui_language(),
            })
            if not result["ok"]:
                return refuse(result["code"])
            return jsonify(result), 200, {"Cache-Control": "private, no-store"}
        except Exception as error:
            logger.warning("Context editor unavailable: %s", type(error).__name__)
            return refuse("unavailable")

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.get(_POINT_SETTING, include_in_schema=False)
@app.put(_POINT_SETTING, include_in_schema=False)
@app.get(_POINTS, include_in_schema=False)
@app.post(_POINTS, include_in_schema=False)
@app.post(_POINTS + "/preview-return", include_in_schema=False)
@app.post(_POINTS + "/return", include_in_schema=False)
@app.patch(_POINTS + "/{point_id}", include_in_schema=False)
@app.delete(_POINTS + "/{point_id}", include_in_schema=False)
async def restore_points_api(starlette_request: FastAPIRequest):
    async def handler():
        from core.handlers.request_preview import preview_caller
        from storage import restore_points
        from vibe import internal_client

        refuse = functools.partial(_editor_refusal, setting=_POINT_SETTING)
        authority = getattr(g, "authorization_context", None)
        if not manages(authority):
            return refuse("not_owner")
        try:
            params = starlette_request.path_params
            if request.path == _POINT_SETTING and request.method == "PUT":
                body = request.json
                if not isinstance(body, dict) or set(body) != {"enabled"} or type(body["enabled"]) is not bool:
                    return refuse("invalid_payload")
                await _session_db(lambda: _projects_engine().begin(), restore_points.set_enabled, body["enabled"])
                return jsonify(body)
            enabled = await _session_db(lambda: _projects_engine().connect(), restore_points.enabled)
            if request.path == _POINT_SETTING:
                return jsonify({"enabled": enabled})
            if not enabled:
                return refuse("feature_off")
            action = {"GET": "list", "PATCH": "rename", "DELETE": "delete", "POST": "create"}[request.method]
            if request.method == "POST" and request.path.endswith("/preview-return"):
                action = "preview-return"
            elif request.method == "POST" and request.path.endswith("/return"):
                from core.handlers.restore_points import RESTORE_POINT_RETURN_ENABLED

                if not RESTORE_POINT_RETURN_ENABLED:
                    return refuse("feature_off")
                action = "return"
            payload = request.json if request.method in {"POST", "PATCH"} else {}
            if payload is None and action == "create" and not request.has_body:
                payload = {}
            if not isinstance(payload, dict):
                return refuse("invalid_payload")
            if "point_id" in params:
                payload = {**payload, "point_id": params["point_id"]}
            result = await internal_client.restore_points({
                "caller": preview_caller(authority), "session_id": await _person_of(params["session_id"]) or "", "action": action,
                "payload": payload, "language": _request_ui_language(),
            })
            return jsonify(result) if result["ok"] else refuse(result["code"])
        except Exception as error:
            logger.warning("Restore points unavailable: %s", type(error).__name__)
            return refuse("unavailable")

    return await _dispatch_native_ui_request(starlette_request, handler)


def _voicebox_settings(model=None):
    """Owner-only, verified here as well as by the route policy (docs/plans/cores3-experimental-settings.md)."""
    from core.bots import BotService, voice_target_refusal
    from storage import voice_hardware_setting
    from vibe.voicebox_settings import VoiceboxSettings

    context = _bot_owner_context()
    with BotService() as service:
        service.ensure_main_bot(authorization_context=context)
        # Only Bots voice can talk with are offered, and bind/target accept nothing else.
        bots = [bot.to_payload() for bot in service.list_bots(authorization_context=context)
                if voice_target_refusal(bot.agent) is None]
    with _projects_engine().connect() as conn:
        enabled = voice_hardware_setting.enabled(conn)
    return VoiceboxSettings(bots, model=model, enabled=enabled)


def _voicebox_change_lock():
    # Controller ensure/restore and UI management share this instance lock.
    from core.device_listener import voicebox_change_lock

    return voicebox_change_lock()


def _record_voicebox_desired_running(models, value: bool) -> None:
    from storage import voice_hardware_setting

    with _projects_engine().begin() as conn:
        for model in models:
            voice_hardware_setting.set_desired_running(conn, model, value)


def _ensure_voicebox_listener(model: str) -> None:
    """Ask the Controller, once, to ensure the listener the Owner's recorded intent names.

    Only typed outcomes leave. A connection that never reached the Controller is a
    failed start; an exchange that may have reached it is unconfirmed, so the page
    re-reads status and the recorded intent stays (no replay: ensure is not retried).
    """
    from core import control_ipc
    from core.control_requests import new_request
    from vibe import internal_client
    from vibe.voicebox_settings import ENSURE_REFUSALS, VoiceboxError

    try:
        response = internal_client.control_request_sync(new_request(
            "device.voice.listener", {"action": "ensure", "model": model}).to_payload(), timeout=12)
    except internal_client.InternalServerTimeout:
        raise VoiceboxError("listener_unconfirmed") from None
    except (internal_client.InternalServerUnavailable, control_ipc.ControlIpcDescriptorError):
        raise VoiceboxError("listener_failed") from None
    payload = response.get("payload") if isinstance(response, dict) else None
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        code = payload.get("code") if isinstance(payload, dict) else None
        raise VoiceboxError(code if code in ENSURE_REFUSALS else "listener_failed")


def _voicebox_change(operation, *args, model=None):
    """Owner writes intent under the shared lock; Controller alone ensures it."""
    if operation == "status":
        return _voicebox_settings(model).status()
    if operation == "start":
        from vibe.voicebox_settings import VoiceboxError

        with _voicebox_change_lock():
            settings = _voicebox_settings(model)
            settings._ready()
            _record_voicebox_desired_running((settings.model,), True)
        # Never hold the management lock across an IPC wait for its other owner.
        _ensure_voicebox_listener(settings.model)
        status = settings.status()
        if not status.get("running"):
            raise VoiceboxError("listener_failed")
        return status
    with _voicebox_change_lock():
        if operation == "uninstall":
            from vibe import api
            from vibe.voicebox_settings import MODELS, VoiceboxError

            # An accepted install job that has not reached the codec lock yet would reinstall
            # right after this uninstall reported success: refuse while one is running.
            if api.get_agent_install_job(backend="voice-hardware").get("status") == "running":
                raise VoiceboxError("busy")
            # Every model shares the codec: no model's listener may keep using it.
            for each in MODELS:
                _voicebox_settings(each).switch_off(source="uninstall")
        settings = _voicebox_settings(model)
        result = getattr(settings, operation)(*args)
        if operation == "stop":
            _record_voicebox_desired_running((settings.model,), False)
        elif operation == "uninstall":
            from vibe.voicebox_settings import MODELS

            _record_voicebox_desired_running(MODELS, False)
        return result


def _voicebox_switch(enabled: bool) -> None:
    """Off stops every model's connection point first; a stop that fails records nothing."""
    from storage import voice_hardware_setting
    from vibe.voicebox_settings import MODELS

    with _voicebox_change_lock():
        if not enabled:
            for model in MODELS:
                _voicebox_settings(model).switch_off()
        with _projects_engine().begin() as conn:
            voice_hardware_setting.set_enabled(conn, enabled)
            if not enabled:
                for model in MODELS:
                    voice_hardware_setting.set_desired_running(conn, model, False)


async def _voicebox_call(operation, *args, model=None):
    return await _voicebox_run(lambda: _voicebox_change(operation, *args, model=model))


async def _voicebox_run(run):
    from vibe.authorization import InstanceAuthorizationError
    from vibe.voicebox_settings import VoiceboxError

    try:
        return jsonify({"ok": True, **await asyncio.to_thread(run)})
    except InstanceAuthorizationError:
        return jsonify({"ok": False, "error": "instance_access_forbidden", "required_role": "owner"}), 403
    except VoiceboxError as exc:
        # Only the typed code (and a retry hint) leaves: never the request body or plugin output.
        return jsonify({"ok": False, "error": exc.code, **exc.detail}), exc.status
    except Exception as exc:
        if (code := _main_bot_unavailable_code(exc)) is None:
            raise
        # Voice hardware clients read a string error code, not a localized Bot error object.
        return jsonify({"ok": False, "error": code}), 409


def _voicebox_body(*keys):
    """The exact keys, each a string; ``model`` may also be named (the page's hardware model)."""
    body = request.json
    if (not isinstance(body, dict) or set(body) - {"model"} != set(keys)
            or not all(isinstance(body[k], str) for k in keys)):
        return None
    return body


@app.get("/api/settings/experimental/voicebox", include_in_schema=False)
async def voicebox_settings_get(starlette_request: FastAPIRequest):
    async def handler():
        return await _voicebox_call("status", model=request.args.get("model"))

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.put("/api/settings/experimental/voicebox/enabled", include_in_schema=False)
async def voicebox_settings_enabled(starlette_request: FastAPIRequest):
    """The Experimental switch. Off stops every model's connection point; plugin and pairings stay."""
    async def handler():
        body = request.json
        if not isinstance(body, dict) or set(body) != {"enabled"} or not isinstance(body["enabled"], bool):
            return jsonify({"ok": False, "error": "invalid_request"}), 400

        def run():
            _bot_owner_context()  # Owner-only, before anything changes.
            _voicebox_switch(body["enabled"])
            return _voicebox_settings().status()

        return await _voicebox_run(run)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.get("/api/settings/experimental/voicebox/plugin/{job_id}", include_in_schema=False)
async def voicebox_settings_plugin_job(starlette_request: FastAPIRequest, job_id: str):
    """One install job's step and outcome. Owner-only, like starting it."""
    async def handler():
        def run():
            from vibe import api
            from vibe.voicebox_settings import VoiceboxError

            _bot_owner_context()
            job = api.get_agent_install_job(job_id)
            if not job.get("ok", True) and job.get("error") == "job_not_found" or job.get("backend") != "voice-hardware":
                raise VoiceboxError("job_not_found")
            return {"job": {key: job.get(key) for key in ("job_id", "status", "step", "error", "plugin")}}

        return await _voicebox_run(run)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/settings/experimental/voicebox/plugin", include_in_schema=False)
async def voicebox_settings_plugin(starlette_request: FastAPIRequest):
    """Install the selected model's plugin (a background job, polled at .../voicebox/plugin/<job_id>)
    or uninstall it. Owner-only: the generic dependency install route does not offer it."""
    async def handler():
        body = _voicebox_body("action")
        if body is None or body["action"] not in {"install", "uninstall"}:
            return jsonify({"ok": False, "error": "invalid_request"}), 400
        if body["action"] == "uninstall":
            return await _voicebox_call("uninstall", model=body.get("model"))

        def run():
            from vibe import api
            from vibe.voicebox_settings import VoiceboxError

            # Under the change lock: an uninstall or off either finished before this reads the
            # switch, or sees this job running (it only registers the job and returns).
            with _voicebox_change_lock():
                settings = _voicebox_settings(body.get("model"))
                if not settings.enabled:
                    raise VoiceboxError("voice_hardware_off")
                if settings.codec.status()["state"] == "unsupported":
                    raise VoiceboxError("unsupported_platform")
                return {"job": api.start_dependency_install_job("voice-hardware")}

        return await _voicebox_run(run)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/settings/experimental/voicebox/listener", include_in_schema=False)
async def voicebox_settings_listener(starlette_request: FastAPIRequest):
    async def handler():
        body = _voicebox_body("action")
        if body is None or body["action"] not in {"start", "stop"}:
            return jsonify({"ok": False, "error": "invalid_request"}), 400
        return await _voicebox_call(body["action"], model=body.get("model"))

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/settings/experimental/voicebox/bind", include_in_schema=False)
async def voicebox_settings_bind(starlette_request: FastAPIRequest):
    async def handler():
        body = _voicebox_body("code", "bot_id")
        if body is None:
            return jsonify({"ok": False, "error": "invalid_request"}), 400
        return await _voicebox_call("bind", body["code"], body["bot_id"], model=body.get("model"))

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/settings/experimental/voicebox/target", include_in_schema=False)
async def voicebox_settings_target(starlette_request: FastAPIRequest):
    async def handler():
        body = _voicebox_body("bot_id")
        if body is None:
            return jsonify({"ok": False, "error": "invalid_request"}), 400
        return await _voicebox_call("target", body["bot_id"], model=body.get("model"))

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/settings/experimental/voicebox/reset", include_in_schema=False)
async def voicebox_settings_reset(starlette_request: FastAPIRequest):
    async def handler():
        body = _voicebox_body("confirm")
        if body is None or body["confirm"] != "reset":
            return jsonify({"ok": False, "error": "invalid_request"}), 400
        return await _voicebox_call("reset", model=body.get("model"))

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.delete("/api/settings/experimental/voicebox/pairing", include_in_schema=False)
async def voicebox_settings_unpair(starlette_request: FastAPIRequest):
    async def handler():
        body = _voicebox_body("binding_id")
        if body is None:
            return jsonify({"ok": False, "error": "invalid_request"}), 400
        return await _voicebox_call("unpair", body["binding_id"], model=body.get("model"))

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.route("/api/platforms", methods=["GET"])
def platforms_get():
    from vibe import api

    return jsonify(api.get_platform_catalog())


def _mail_owner(context) -> None:
    from vibe.mailboxes import authorize

    authorize(context, _is_direct_loopback_connection() or _is_trusted_docker_loopback_request(), request.headers)


#: Who may write to whom without being asked, which letter a partner gets in the user's name, and which one avibe.bot reads: only he
#: himself decides that, at this computer too.
_HIS_OWN_HAND = frozenset("/api/mail/" + act for act in (
    "friends/add", "friends/answer", "friends/own", "friends/unblock", "friends/report", "mailboxes/open", "mailboxes/add", "mailboxes/change", "quiet/hand_over", "sending/decide"))


def _by_his_own_hand(context, path: str, client, server) -> str:
    """By which road he comes, for the log. Off the loop. A call from elsewhere has his sign-in. Through Docker we cannot look: it hides who came."""
    from vibe.authorization import InstanceAuthorizationError
    from vibe.local_caller import local_caller

    if context.is_remote or not _is_direct_loopback_connection():
        return "signed in" if context.is_remote else "Docker"
    caller = local_caller(client, server)
    if caller.agent:
        logger.warning("Mail: %s refused, only the user does this: %s, %s, Session %s", path, caller.name, caller.agent, caller.session or "unknown")
        raise InstanceAuthorizationError("owner")
    return f"at this computer, {caller.name}"


def _letter_to_quote(session_id: str, quote) -> dict | None:
    """Found before the write begins: it waits for the lock of the settings."""
    if not message_quotes.letter_named(quote):
        return None
    from storage import rooms
    from storage.agent_session_rows import bot_handle_for_session
    from vibe.authorization import InstanceAuthorizationError
    from vibe.mail_friends import quotable

    context = getattr(g, "authorization_context", None)
    try:
        _mail_owner(context)
    except InstanceAuthorizationError:
        return None
    with _projects_engine().connect() as conn:  # A letter belongs to the partner, whichever of its rooms this is.
        person = rooms.place(conn, session_id).person
        handle = bot_handle_for_session(conn, person) if person else None
    return quotable(_projects_engine, context, message_quotes.letter_named(quote), handle) if handle else None


def _mail_friends(context, action: str, data, *, acts: bool) -> tuple[dict, int]:
    """What he does with a stranger's first letter ends its row in the Inbox, so the number on his phone too."""
    from core import web_push_notifications
    from vibe.mail_friends import request_friends

    def stand() -> int:
        try:
            with _projects_engine().connect() as conn:
                return web_push_notifications.first_letters(conn, context)
        except Exception as exc:  # Never in the way of what he does.
            logger.warning("web push badge: the first letters could not be counted: %s", type(exc).__name__)
            return 0

    before = stand() if acts else 0
    answer = request_friends(_projects_engine, context, action, data)
    if before and stand() != before:
        web_push_notifications.schedule_badge_reconciliation(_notification_user_key_for_context(context), context)
    return answer


# He waits until avibe.bot knows it, up to 20 seconds. The pool that every page shares has six threads on a small computer.
_MAILBOX_OPENINGS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mailbox-opening")


@app.get("/api/mail/letters", include_in_schema=False)
@app.post("/api/mail/letters/fetch", include_in_schema=False)
@app.get("/api/mail/threads", include_in_schema=False)
@app.get("/api/mail/threads/thread", include_in_schema=False)
@app.post("/api/mail/threads/seen", include_in_schema=False)
@app.post("/api/mail/sending/decide", include_in_schema=False)
@app.get("/api/mail/quiet", include_in_schema=False)
@app.get("/api/mail/quiet/letter", include_in_schema=False)
@app.post("/api/mail/quiet/hand_over", include_in_schema=False)
@app.get("/api/mail/strangers", include_in_schema=False)
@app.get("/api/mail/strangers/stranger", include_in_schema=False)
@app.post("/api/mail/friends/block", include_in_schema=False)
@app.post("/api/mail/friends/report", include_in_schema=False)
@app.get("/api/mail/friends", include_in_schema=False)
@app.get("/api/mail/friends/count", include_in_schema=False)
@app.get("/api/mail/friends/read", include_in_schema=False)
@app.post("/api/mail/friends/add", include_in_schema=False)
@app.post("/api/mail/friends/answer", include_in_schema=False)
@app.post("/api/mail/friends/remove", include_in_schema=False)
@app.post("/api/mail/friends/find", include_in_schema=False)
@app.post("/api/mail/friends/edit", include_in_schema=False)
@app.post("/api/mail/friends/unblock", include_in_schema=False)
@app.post("/api/mail/friends/own", include_in_schema=False)
@app.get("/api/mail/mailboxes", include_in_schema=False)
@app.get("/api/mail/mailboxes/suggest", include_in_schema=False)
@app.post("/api/mail/mailboxes/open", include_in_schema=False)
@app.post("/api/mail/mailboxes/add", include_in_schema=False)
@app.post("/api/mail/mailboxes/change", include_in_schema=False)
@app.post("/api/mail/mailboxes/close", include_in_schema=False)
async def mailboxes_endpoint(starlette_request: FastAPIRequest):
    async def handler():
        from vibe.authorization import InstanceAuthorizationError
        from vibe.local_caller import CallerGone
        from vibe.mailboxes import request_mailbox

        context, road = _request_authorization_context(), None
        try:
            await asyncio.to_thread(_mail_owner, context)
            path = starlette_request.url.path
            action = path.rsplit("/", 1)[-1]
            query = starlette_request.query_params
            if fields := {"suggest": {"bot"}, "letter": {"id"}, "stranger": {"id"}, "read": {"id", "bot", "at"},
                          "letters": {"box", "card", "bot", "before", "like", "name", "q"}, "threads": {"box", "card", "bot", "pages", "like", "name", "q"},
                          "thread": {"id", "before", "alone"}}.get(action):
                # `at`, `before`, and all of a list's, are optional. Never let a repeated one hide another.
                needed = set() if action in ("letters", "threads") else fields - {"at", "before", "alone"}
                if len(query.multi_items()) != len(query) or not needed <= query.keys() <= fields:
                    raise InstanceAuthorizationError("owner")
            elif query:
                raise InstanceAuthorizationError("owner")
            if request.method == "GET":
                if await starlette_request.body():
                    raise InstanceAuthorizationError("owner")
                data = dict(query)
                if action not in ("suggest", "count", "quiet", "letter", "read", "strangers", "stranger", "letters", "threads", "thread"):
                    action = "list"
            else:
                data = await request.load_json()
                if isinstance(data, dict) and any("session" in k.lower() for k in data):
                    raise InstanceAuthorizationError("owner")
                if path in _HIS_OWN_HAND:
                    road = await asyncio.to_thread(_by_his_own_hand, context, path, starlette_request.scope.get("client"), starlette_request.scope.get("server"))
            if path.startswith(("/api/mail/friends", "/api/mail/quiet", "/api/mail/strangers", "/api/mail/letters", "/api/mail/threads", "/api/mail/sending")):
                ask = functools.partial(_mail_friends, context, action, data, acts=request.method != "GET")
            else:
                ask = functools.partial(request_mailbox, _projects_engine, context, action, data, ring=app.mail_ring)
            if action in ("open", "report"):
                result, status = await asyncio.get_running_loop().run_in_executor(_MAILBOX_OPENINGS, contextvars.copy_context().run, ask)
            else:
                result, status = await asyncio.to_thread(ask)
            if road and status == 200:
                # No address: the entry has it, and its number leads there.
                logger.info("Mail: %s, %s, entry %s", path, road, result.get("id") or data.get("id") or data.get("bot"))
        except InstanceAuthorizationError as exc:
            result, status = {"error": exc.code}, 403
        except CallerGone:
            result, status = {"error": "later"}, 503
        except StarletteHTTPException as exc:
            result, status = {"error": "invalid_request"}, exc.status_code
        response = jsonify(result)
        response.headers["Cache-Control"] = "private, no-store"
        return response, status

    return await app.dispatch_native_request(starlette_request, handler, parse_json=False)


@app.get("/api/platforms/connected-accounts", include_in_schema=False)
async def platform_accounts_get(starlette_request: FastAPIRequest):
    async def handler():
        from vibe import internal_client

        context = _request_authorization_context()
        if not manages(context):
            return jsonify({"ok": False, "error": "instance_access_forbidden"}), 403
        try:
            result = await internal_client.connected_accounts()
        except Exception as exc:
            # The UI can outlive the controller during restart or upgrade.
            logger.debug("IM account status unavailable: %s", type(exc).__name__)
            result = {"platforms": {}}
        response = jsonify(result)
        response.headers["Cache-Control"] = "private, no-store"
        return response

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.route("/api/agent-backends", methods=["GET"])
def agent_backends_get():
    from vibe import api

    return jsonify(api.get_agent_backend_catalog())


def _vibe_agent_error_response(exc: Exception):
    message = str(exc)
    if isinstance(exc, PermissionError):
        return jsonify({"ok": False, "code": "agent_access_forbidden", "message": message}), 403
    lowered = message.lower()
    if "not found" in lowered:
        return jsonify({"ok": False, "code": "agent_not_found", "message": message}), 404
    if "already exists" in lowered:
        return jsonify({"ok": False, "code": "agent_already_exists", "message": message}), 409
    return jsonify({"ok": False, "code": "invalid_agent_request", "message": message}), 400


@app.route("/api/agent-onboarding", methods=["GET", "POST"])
def vibe_agent_onboarding():
    """Inventory or explicitly register existing Agents with Organization ACL."""

    from vibe import api

    try:
        user_context = getattr(g, "authorization_context", None)
        # Owner identity rather than can_manage_access_members: this is an
        # instance-wide one-way Agent migration, not member management. The store
        # repeats the check in ``_require_agent_onboarding_access`` so non-HTTP
        # callers are gated too; both layers ask the same question.
        if user_context is None or not user_context.is_instance_owner:
            return jsonify({"ok": False, "error": "instance_access_forbidden"}), 403
        if request.method == "POST":
            return jsonify(api.onboard_vibe_agents(user_context=user_context))
        return jsonify(api.get_vibe_agent_onboarding(user_context=user_context))
    except (ValueError, PermissionError) as exc:
        return _vibe_agent_error_response(exc)


@app.route("/api/running-agents", methods=["GET"])
async def running_agents_get():
    """Proxy the controller's read-only running-agents snapshot to the workbench.

    Every liveness source lives in the controller process, so this awaits the
    internal Unix-socket snapshot and degrades to an explicit ``unreachable``
    payload (never a misleading empty/0 list) when the controller is down, so the
    Running tab can render a distinct "runtime unreachable" state (I1)."""
    from vibe import internal_client

    try:
        result = await internal_client.list_running_agents()
    except internal_client.InternalServerUnavailable:
        return jsonify({"ok": False, "unreachable": True, "agents": [], "counts": {}}), 503
    except internal_client.InternalServerTimeout:
        return jsonify({"ok": False, "unreachable": True, "timeout": True, "agents": [], "counts": {}}), 504
    body = result.get("body") or {}
    context = _request_authorization_context()
    agents = _filter_runtime_records(context, body.get("agents") or [])
    counts = body.get("counts") if _has_runtime_management_access(context) else _running_agent_counts(agents)
    return jsonify({**body, "agents": agents, "counts": counts})


@app.route("/api/running-agents/end", methods=["POST"])
async def running_agents_end():
    """Terminate one running agent's live runtime (Stop turn / disconnect / kill
    orphan), dispatched controller-side by backend+state. Proxies the internal
    socket; degrades to 503 when the controller is down."""
    from vibe import internal_client

    payload = request.json or {}
    context = _request_authorization_context()
    denied = _require_runtime_record(
        context,
        payload,
        not_found=({"ok": False, "error": "running_agent_not_found"}, 404),
    )
    if denied is not None:
        return jsonify(denied[0]), denied[1]
    try:
        result = await internal_client.end_running_agent(payload)
    except internal_client.InternalServerUnavailable:
        return jsonify({"ok": False, "unreachable": True}), 503
    body = result.get("body") or {}
    # Surface the controller's status (409 when the target couldn't be ended).
    return jsonify(body), (result.get("status_code") or 200)


# Contract A7: the run-graph endpoint lives OUTSIDE the ``/api/agents/<name>``
# namespace (``/api/agents-graph``). ``<name>`` is a user-creatable agent slug,
# so a ``/api/agents/graph`` path would be shadowed by — or shadow — an agent
# literally named ``graph``; a distinct top-level path avoids the collision.
@app.route("/api/agents-graph", methods=["GET"])
async def agents_graph_get():
    """Read-only run-graph payload for the Agents → 运行 tab.

    Assembles ``agent_sessions`` + ``agent_runs`` + ``scopes`` into the frozen
    contract §3 shape (``docs/plans/agents-run-graph-contract.md``). Liveness is
    controller-owned, so it is fetched from the internal running-agents snapshot
    and merged in; when the controller is unreachable the graph still renders
    from the DB (all nodes non-live) with a ``live_unreachable`` hint so the tab
    can show a "runtime unreachable — history only" state instead of a
    misleading empty graph."""
    from core.services import agent_graph
    from vibe import internal_client

    def _flag(value, default: bool) -> bool:
        if value is None:
            return default
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    window = request.args.get("window") or agent_graph.DEFAULT_WINDOW
    project = request.args.get("project") or "all"
    include_ended = _flag(request.args.get("include_ended"), True)
    include_background = _flag(request.args.get("include_background"), True)

    live_agents: list = []
    live_unreachable = False
    started = time.perf_counter()
    try:
        result = await internal_client.list_running_agents()
        live_agents = (result.get("body") or {}).get("agents") or []
    except (internal_client.InternalServerUnavailable, internal_client.InternalServerTimeout):
        # Controller down: fall back to a DB-only graph (history stays visible).
        live_unreachable = True

    context = _request_authorization_context()
    submitted = time.perf_counter()
    stages = {"ipc": submitted - started}
    history_spans = agent_graph.HistoryStatementSpans()

    def render_graph():
        entered = time.perf_counter()
        stages["queue"] = entered - submitted
        payload = agent_graph.build_graph(
            live_agents=live_agents, window=window, project=project,
            include_ended=include_ended, include_background=include_background,
            live_unreachable=live_unreachable, timings=stages, history_spans=history_spans,
        )
        built = time.perf_counter()
        # Includes Python/ORM overhead, not time blocked opening or reading SQLite.
        stages["assemble"] = max(0.0, built - entered - stages["open"] - stages["execute"] - stages["fetch"])
        authorized = _authorized_graph_payload(context, payload)
        filtered = time.perf_counter()
        stages["acl"] = filtered - built
        response = jsonify(authorized)
        finished = time.perf_counter()
        stages["json"] = finished - filtered
        return response, finished

    response, finished = await asyncio.to_thread(render_graph)
    stages["resume"] = time.perf_counter() - finished
    g.graph_stage_seconds = stages
    g.graph_history_spans = history_spans
    return response


@app.route("/api/settings", methods=["GET"])
def settings_get():
    from vibe import api

    return jsonify(
        api.get_settings(
            request.args.get("platform") or None,
            user_context=getattr(g, "authorization_context", None),
        )
    )


def _vault_error_response(exc):
    from storage.migrations import ServiceUpdatePending
    from core.services import settings as settings_service
    from vibe import api

    if isinstance(exc, ServiceUpdatePending):
        return _coded_error_response(exc.code, t(exc.message_key, _request_ui_language()), 409)

    if isinstance(exc, api.VaultApiError):
        message = str(exc)
        if exc.message_key:
            message = t(exc.message_key, settings_service.load_config_or_default().language)
        payload = {"ok": False, "code": exc.code, "message": message}
        if exc.minimum_version is not None:
            payload["minimum_version"] = exc.minimum_version
        return jsonify(payload), exc.status
    return jsonify({"ok": False, "code": "vault_error", "message": str(exc)}), 400


def _webauthn_request_origin() -> str:
    origin = request.headers.get("Origin")
    if origin:
        return origin
    scheme = request.headers.get("X-Forwarded-Proto") or request.scheme
    host = request.headers.get("X-Forwarded-Host") or request.host
    return f"{scheme}://{host}"


def _vault_sandbox_webauthn_origin() -> str:
    return VAULT_SANDBOX_ORIGIN


@app.route("/api/vault/secrets", methods=["GET"])
def vault_secrets_get():
    from vibe import api

    try:
        return jsonify(
            api.get_vault_secrets(
                tag=request.args.get("tag") or None,
                tags=request.args.getlist("tag"),
                query=request.args.get("q") or None,
                kind=request.args.get("kind") or None,
                protection=request.args.get("protection") or None,
            )
        )
    except ValueError as exc:
        return _vault_error_response(exc)


@app.get("/api/vault/secrets/{name}/hd-reconciliation", include_in_schema=False)
async def vault_hd_reconciliation_get(name: str, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        try:
            response = jsonify(await asyncio.to_thread(
                api.get_vault_hd_reconciliation, name,
                user_context=getattr(g, "authorization_context", None),
            ))
            response.headers["Cache-Control"] = "no-store"
            return response
        except ValueError as exc:
            return _vault_error_response(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.route("/api/vault/tags", methods=["GET"])
def vault_tags_get():
    from vibe import api

    try:
        return jsonify(api.get_vault_tags(query=request.args.get("q") or None, tag_type=request.args.get("type") or None))
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/pubkey", methods=["GET"])
def vault_pubkey_get():
    from vibe import api

    try:
        return jsonify(api.get_vault_pubkey())
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/agent/pubkey", methods=["GET"])
def vault_agent_pubkey_get():
    from vibe import api

    try:
        return jsonify(api.get_vault_agent_pubkey())
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/agent/status", methods=["GET"])
def vault_agent_status_get():
    from vibe import api

    if not _can_read_vault_agent_status():
        return jsonify({"ok": False, "error": "instance_access_forbidden"}), 403
    response = jsonify(api.get_vault_agent_status())
    response.headers["Cache-Control"] = "no-store"
    return response


def _runtime_manager() -> str:
    from vibe.upgrade import is_desktop_managed_runtime
    return 'desktop' if is_desktop_managed_runtime() else 'cli'


def _remote_failure(payload: dict) -> dict:
    if payload.get('error') == 'remote_access_outside_gui_session':
        return {**payload, 'runtime_manager': _runtime_manager()}
    return payload


@app.route("/api/macos/login-session", methods=["GET"])
def macos_login_session_get():
    from vibe import api

    return jsonify({**api.get_macos_login_session_status(), 'runtime_manager': _runtime_manager()})


@app.route("/api/vault/avault-authorization", methods=["GET"])
def vault_avault_authorization_get():
    from vibe import api

    return jsonify(api.get_avault_authorization_status())


@app.route("/api/vault/avault-authorization", methods=["POST"])
def vault_avault_authorization_post():
    from vibe import api

    # Machine-level, like dependency repair: the Keychain dialog appears on the host's screen.
    authorization_context = getattr(g, "authorization_context", None)
    if authorization_context is None or not authorization_context.can_manage_instance:
        return jsonify({"ok": False, "error": "instance_access_forbidden"}), 403
    return jsonify(api.start_avault_authorization())


@app.route("/api/vault/sandbox/root-metadata", methods=["GET"])
def vault_sandbox_root_metadata_get():
    from vibe import api

    try:
        return jsonify(api.get_vault_sandbox_root_metadata())
    except ValueError as exc:
        return _vault_error_response(exc)


@app.post("/api/vault/desktop-passkey-handoff", include_in_schema=False)
async def vault_desktop_passkey_handoff(starlette_request: FastAPIRequest):
    async def handler():
        if not _has_runtime_management_access(_request_authorization_context()):
            return FastAPIResponse(status_code=403)
        try:
            event = await starlette_request.json()
        except ValueError:
            return FastAPIResponse(status_code=400)
        if not isinstance(event, dict) or event.keys() != {"operation", "stage", "code"}:
            return FastAPIResponse(status_code=400)
        operation, stage, code = event["operation"], event["stage"], event["code"]
        if not isinstance(operation, str) or operation not in {"setup", "unlock", "static_seal", "approval"}:
            return FastAPIResponse(status_code=400)
        if not isinstance(stage, str) or stage not in {"window_open", "present", "dispatch", "reply", "handoff"}:
            return FastAPIResponse(status_code=400)
        # Validate again at the log boundary. Never interpolate unrecognized input.
        if not isinstance(code, str) or code not in {
            "authorization_failed", "approve_release_failed", "reveal_failed", "sign_failed",
            "policy_authorization_failed", "standard_reveal_authorization_failed",
            "standard_upgrade_authorization_failed", "passkey_rotate_failed",
            "authorization_cancelled", "authorization_popup_blocked", "authorization_window_closed",
            "authorization_window_timeout", "passkey_cancelled", "passkey_prf_mismatch",
            "passkey_prf_unavailable", "passkey_uv_missing", "passkey_wrong_credential",
            "sandbox_ready_timeout", "sandbox_request_timeout", "sandbox_unavailable",
            "seal_failed", "setup_failed", "setup_popup_blocked", "setup_window_closed", "setup_window_timeout", "unlock_failed",
        }:
            code = "other"
        logger.info("vault_desktop_passkey_handoff operation=%s stage=%s code=%s", operation, stage, code)
        return FastAPIResponse(status_code=204)

    return await _dispatch_native_ui_request(starlette_request, handler)


_VAULT_PASSKEY_DIAGNOSTICS_RATELIMIT_WINDOW_SECONDS = 60.0
_VAULT_PASSKEY_DIAGNOSTICS_RATELIMIT_MAX_PER_WINDOW = 30
_VAULT_PASSKEY_DIAGNOSTICS_RATELIMIT_MAX_TRACKED_KEYS = 256
_vault_passkey_diagnostics_ratelimit_lock = threading.Lock()
_vault_passkey_diagnostics_ratelimit: OrderedDict[str, list[float]] = OrderedDict()


def _vault_passkey_diagnostics_rate_key(context: Any, session_binding: str) -> str:
    subject = getattr(context, "subject", None)
    if isinstance(subject, str) and subject.strip():
        return f"owner:{subject.strip()}"
    return f"binding:{session_binding}"


def _vault_passkey_diagnostics_rate_limited(owner_key: str) -> bool:
    """True when this owner exceeded the passkey diagnostics ingress budget."""
    now = time.monotonic()
    with _vault_passkey_diagnostics_ratelimit_lock:
        bucket = _vault_passkey_diagnostics_ratelimit.get(owner_key)
        if bucket is None or now - bucket[0] >= _VAULT_PASSKEY_DIAGNOSTICS_RATELIMIT_WINDOW_SECONDS:
            if owner_key not in _vault_passkey_diagnostics_ratelimit:
                while len(_vault_passkey_diagnostics_ratelimit) >= _VAULT_PASSKEY_DIAGNOSTICS_RATELIMIT_MAX_TRACKED_KEYS:
                    _vault_passkey_diagnostics_ratelimit.popitem(last=False)
            _vault_passkey_diagnostics_ratelimit[owner_key] = [now, 1]
            _vault_passkey_diagnostics_ratelimit.move_to_end(owner_key)
            return False
        if bucket[1] >= _VAULT_PASSKEY_DIAGNOSTICS_RATELIMIT_MAX_PER_WINDOW:
            return True
        bucket[1] += 1
        _vault_passkey_diagnostics_ratelimit.move_to_end(owner_key)
        return False


@app.post("/api/vault/passkey-diagnostics", include_in_schema=False)
async def vault_passkey_diagnostics_post(starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        context, session_binding = _vault_owner_session_binding()
        if session_binding is None:
            return _vault_owner_only_response()
        rate_key = _vault_passkey_diagnostics_rate_key(context, session_binding)
        if _vault_passkey_diagnostics_rate_limited(rate_key):
            resp = jsonify({"ok": False, "code": "rate_limited"})
            resp.headers["Retry-After"] = str(int(_VAULT_PASSKEY_DIAGNOSTICS_RATELIMIT_WINDOW_SECONDS))
            return resp, 429
        if not isinstance(request.json, dict):
            return jsonify({"ok": False, "code": "invalid_request"}), 400
        try:
            await asyncio.to_thread(
                api.record_vault_passkey_diagnostic,
                request.json,
                user_context=context,
            )
            return FastAPIResponse(status_code=204)
        except ValueError as exc:
            return _vault_error_response(exc)

    response = await _dispatch_native_ui_request(starlette_request, handler)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/vault/agent-bindings:batch", methods=["POST"])
def vault_agent_bindings_batch_post():
    from vibe import api

    try:
        return jsonify(api.create_vault_agent_bindings_batch(request.json or {}))
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/agent-binding", methods=["POST"])
def vault_agent_binding_post():
    from vibe import api

    try:
        return jsonify(api.create_vault_agent_binding(request.json or {}))
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/settings", methods=["GET"])
def vault_settings_get():
    from vibe import api

    context, session_binding = _vault_owner_session_binding()
    try:
        resp = jsonify(api.get_vault_settings(user_context=context, owner_session_ok=session_binding is not None))
        resp.headers["Cache-Control"] = "no-store"
        return resp
    except ValueError as exc:
        return _vault_no_store_error(exc)


@app.route("/api/vault/settings", methods=["PATCH"])
def vault_settings_patch():
    from vibe import api

    if isinstance(request.json, dict) and "single_key_notice_dismissed" in request.json:
        _, session_binding = _vault_owner_session_binding()
        if session_binding is None:
            return _vault_owner_only_response()
    try:
        return jsonify(api.save_vault_settings(
            request.json or {},
            user_context=getattr(g, "authorization_context", None),
        ))
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/vmk", methods=["GET"])
def vault_vmk_get():
    from vibe import api

    try:
        return jsonify(api.get_vault_vmk())
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/authz/factors/webauthn/options", methods=["POST"])
def vault_authz_webauthn_options_post():
    from vibe import api

    context, session_binding = _vault_owner_session_binding()
    if session_binding is None:
        return _vault_owner_only_response()
    try:
        return jsonify(
            api.create_vault_authz_webauthn_options(
                origin=_vault_sandbox_webauthn_origin(),
                vault_host=_effective_normalized_host(),
                user_context=context,
            )
        )
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/authz/factors/webauthn", methods=["POST"])
def vault_authz_webauthn_register_post():
    from vibe import api

    context, session_binding = _vault_owner_session_binding()
    if session_binding is None:
        return _vault_owner_only_response()
    try:
        return jsonify(
            api.register_vault_authz_webauthn_factor(
                request.json or {},
                origin=_vault_sandbox_webauthn_origin(),
                user_context=context,
            )
        )
    except ValueError as exc:
        return _vault_error_response(exc)


@app.post("/api/vault/setup", include_in_schema=False)
async def vault_setup_post(starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        context, session_binding = _vault_owner_session_binding()
        if session_binding is None:
            return _vault_owner_only_response()
        try:
            return jsonify(await asyncio.to_thread(
                api.complete_vault_setup, request.json,
                origin=_vault_sandbox_webauthn_origin(), user_context=context,
            ))
        except ValueError as exc:
            return _vault_error_response(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/vault/passkey/change/begin", include_in_schema=False)
@app.post("/api/vault/passkey/change/authorize", include_in_schema=False)
@app.post("/api/vault/passkey/change/stage", include_in_schema=False)
@app.post("/api/vault/passkey/change/commit", include_in_schema=False)
@app.post("/api/vault/passkey/change/cancel", include_in_schema=False)
@app.post("/api/vault/passkey/change/revoke", include_in_schema=False)
@app.post("/api/vault/passkey/verified", include_in_schema=False)
@app.post("/api/vault/passkey/drifted", include_in_schema=False)
async def vault_passkey_change_post(starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        context, session_binding = _vault_owner_session_binding()
        if session_binding is None:
            return _vault_owner_only_response()
        try:
            action = request.path.rsplit("/", 1)[-1]
            if action in ("verified", "drifted"):
                return jsonify(await asyncio.to_thread(api.record_vault_passkey_status, action, request.json, user_context=context))
            return jsonify(await asyncio.to_thread(
                api.change_vault_passkey, action, request.json,
                origin=_vault_sandbox_webauthn_origin(), vault_host=_effective_normalized_host(), user_context=context,
            ))
        except ValueError as exc:
            return _vault_error_response(exc)

    response = await _dispatch_native_ui_request(starlette_request, handler)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/api/vault/passkey/reset", include_in_schema=False)
async def vault_passkey_reset_post(starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        context, session_binding = _vault_owner_session_binding()
        if session_binding is None:
            return _vault_owner_only_response()
        try:
            # Empty body is allowed; JSON null and unparsed bodies are not.
            if request.has_body and request.json is None:
                raise api.VaultApiError("Expected JSON", code="invalid_request", message_key="vault.policy.invalid_request")
            return jsonify(await asyncio.to_thread(api.reset_vault_passkey, request.json, user_context=context))
        except ValueError as exc:
            return _vault_error_response(exc)

    response = await _dispatch_native_ui_request(starlette_request, handler)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/api/vault/secrets/{name}/signing-policy/challenge", include_in_schema=False)
async def vault_signing_policy_challenge_post(name: str, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        try:
            return jsonify(await asyncio.to_thread(
                api.create_vault_signing_policy_challenge, name, request.json,
                origin=_vault_sandbox_webauthn_origin(), user_context=getattr(g, "authorization_context", None),
            ))
        except ValueError as exc:
            return _vault_error_response(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/vault/secrets/{name}/signing-policy", include_in_schema=False)
async def vault_signing_policy_post(name: str, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        try:
            return jsonify(await asyncio.to_thread(
                api.complete_vault_signing_policy_downgrade, name, request.json,
                origin=_vault_sandbox_webauthn_origin(), user_context=getattr(g, "authorization_context", None),
            ))
        except ValueError as exc:
            return _vault_error_response(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/vault/secrets/{name}/standard-reveal/challenge", include_in_schema=False)
async def vault_standard_reveal_challenge_post(name: str, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        try:
            resp = jsonify(
                await asyncio.to_thread(
                    api.create_vault_standard_reveal_challenge,
                    name,
                    request.json,
                    origin=_vault_sandbox_webauthn_origin(),
                    user_context=getattr(g, "authorization_context", None),
                )
            )
            resp.headers["Cache-Control"] = "no-store"
            return resp
        except ValueError as exc:
            return _vault_error_response(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/vault/secrets/{name}/standard-reveal", include_in_schema=False)
async def vault_standard_reveal_post(name: str, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        try:
            resp = jsonify(
                await asyncio.to_thread(
                    api.complete_vault_standard_reveal,
                    name,
                    request.json,
                    origin=_vault_sandbox_webauthn_origin(),
                    user_context=getattr(g, "authorization_context", None),
                )
            )
            resp.headers["Cache-Control"] = "no-store"
            return resp
        except ValueError as exc:
            return _vault_error_response(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


def _vault_owner_session_binding() -> tuple[Any, str | None]:
    """Resolve authenticated Owner context and session binding for Owner-only Vault writes.

    Admits:
    - Authenticated remote Owner sessions (bound to sub + browser_session_id + claims_issued_at),
    - Direct local loopback or trusted Docker loopback connections, and
    - Explicitly declared trusted proxy / public-origin local requests configured by the operator.

    Rejects unbound LAN setup-host peers and unsigned synthetic Owner contexts fail-closed.
    """
    context = getattr(g, "authorization_context", None)
    if context is None or not getattr(context, "is_instance_owner", False):
        return context, None
    remote_identity = getattr(g, "remote_session_identity", None)
    if isinstance(remote_identity, dict) and remote_identity.get("sub"):
        raw = (
            f"remote:{remote_identity.get('sub')}:"
            f"{remote_identity.get('browser_session_id') or ''}:"
            f"{getattr(context, 'claims_issued_at', None) or ''}"
        )
        return context, hashlib.sha256(raw.encode("utf-8")).hexdigest()
    if _is_direct_loopback_connection() or _is_trusted_docker_loopback_request():
        return context, "local:owner"
    config = _load_remote_access_config()
    if _trusted_public_origin_local_request(config):
        proxy_origin = declared_proxy.forwarded_origin(request.headers) or _effective_normalized_host()
        raw = f"trusted-proxy:{proxy_origin}"
        return context, hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return context, None


def _vault_owner_only_response():
    from core.services import settings as settings_service

    resp = jsonify(
        {
            "ok": False,
            "code": "vault_secret_access_denied",
            "message": t("vault.standard_upgrade.owner_only", settings_service.load_config_or_default().language),
        }
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp, 403


def _vault_no_store_error(exc: ValueError):
    resp, status = _vault_error_response(exc)
    resp.headers["Cache-Control"] = "no-store"
    return resp, status


@app.post("/api/vault/secrets/{name}/upgrade-protection/challenge", include_in_schema=False)
async def vault_standard_upgrade_challenge_post(name: str, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        context, session_binding = _vault_owner_session_binding()
        if session_binding is None:
            return _vault_owner_only_response()
        try:
            resp = jsonify(
                await asyncio.to_thread(
                    api.create_vault_standard_upgrade_challenge,
                    name,
                    request.json,
                    origin=_vault_sandbox_webauthn_origin(),
                    user_context=context,
                    owner_session_binding=session_binding,
                )
            )
            resp.headers["Cache-Control"] = "no-store"
            return resp
        except ValueError as exc:
            return _vault_no_store_error(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/vault/secrets/{name}/upgrade-protection/rebox", include_in_schema=False)
async def vault_standard_upgrade_rebox_post(name: str, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        context, session_binding = _vault_owner_session_binding()
        if session_binding is None:
            return _vault_owner_only_response()
        try:
            resp = jsonify(
                await asyncio.to_thread(
                    api.rebox_vault_standard_upgrade,
                    name,
                    request.json,
                    origin=_vault_sandbox_webauthn_origin(),
                    user_context=context,
                    owner_session_binding=session_binding,
                )
            )
            resp.headers["Cache-Control"] = "no-store"
            return resp
        except ValueError as exc:
            return _vault_no_store_error(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/vault/secrets/{name}/upgrade-protection/stage", include_in_schema=False)
async def vault_standard_upgrade_stage_post(name: str, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        context, session_binding = _vault_owner_session_binding()
        if session_binding is None:
            return _vault_owner_only_response()
        try:
            resp = jsonify(
                await asyncio.to_thread(
                    api.stage_vault_standard_upgrade,
                    name,
                    request.json,
                    origin=_vault_sandbox_webauthn_origin(),
                    user_context=context,
                    owner_session_binding=session_binding,
                )
            )
            resp.headers["Cache-Control"] = "no-store"
            return resp
        except ValueError as exc:
            return _vault_no_store_error(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/vault/secrets/{name}/upgrade-protection/cancel", include_in_schema=False)
async def vault_standard_upgrade_cancel_post(name: str, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        context, session_binding = _vault_owner_session_binding()
        if session_binding is None:
            return _vault_owner_only_response()
        try:
            resp = jsonify(
                await asyncio.to_thread(
                    api.cancel_vault_standard_upgrade,
                    name,
                    request.json,
                    user_context=context,
                    owner_session_binding=session_binding,
                )
            )
            resp.headers["Cache-Control"] = "no-store"
            return resp
        except ValueError as exc:
            return _vault_no_store_error(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/vault/secrets/{name}/upgrade-protection/commit", include_in_schema=False)
async def vault_standard_upgrade_commit_post(name: str, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        context, session_binding = _vault_owner_session_binding()
        if session_binding is None:
            return _vault_owner_only_response()
        try:
            resp = jsonify(
                await asyncio.to_thread(
                    api.commit_vault_standard_upgrade,
                    name,
                    request.json,
                    origin=_vault_sandbox_webauthn_origin(),
                    user_context=context,
                    owner_session_binding=session_binding,
                )
            )
            resp.headers["Cache-Control"] = "no-store"
            return resp
        except ValueError as exc:
            return _vault_no_store_error(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/vault/secrets/{name}/upgrade-protection/cleanup", include_in_schema=False)
async def vault_standard_upgrade_cleanup_post(name: str, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        context, session_binding = _vault_owner_session_binding()
        if session_binding is None:
            return _vault_owner_only_response()
        try:
            resp = jsonify(
                await asyncio.to_thread(
                    api.cleanup_vault_standard_upgrade_wal,
                    name,
                    user_context=context,
                )
            )
            resp.headers["Cache-Control"] = "no-store"
            return resp
        except ValueError as exc:
            return _vault_no_store_error(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.route("/api/vault/signing-addresses", methods=["POST"])
def vault_signing_addresses_post():
    from vibe import api

    try:
        return jsonify(api.derive_vault_signing_addresses(str((request.json or {}).get("public_key") or "")))
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/secrets", methods=["POST"])
def vault_secrets_post():
    from vibe import api

    payload = request.json or {}
    if isinstance(payload, dict) and payload.get("establishing_vmk"):
        _, session_binding = _vault_owner_session_binding()
        if session_binding is None:
            return _vault_owner_only_response()
    try:
        return jsonify(
            api.create_vault_secret(
                payload,
                origin=_vault_sandbox_webauthn_origin(),
                user_context=getattr(g, "authorization_context", None),
            )
        )
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/secrets/<name>", methods=["PATCH"])
def vault_secret_patch(name):
    from vibe import api

    try:
        return jsonify(
            api.update_vault_secret(
                name,
                request.json or {},
                user_context=getattr(g, "authorization_context", None),
            )
        )
    except ValueError as exc:
        return _vault_error_response(exc)


@app.post("/api/vault/secrets/{name}/bitcoin-address-types", include_in_schema=False)
async def vault_hd_bitcoin_types_post(name: str, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        try:
            return jsonify(await asyncio.to_thread(
                api.prepare_vault_hd_bitcoin_types, name, request.json if request.json is not None else {},
                user_context=getattr(g, "authorization_context", None),
            ))
        except ValueError as exc:
            return _vault_error_response(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/vault/secrets/{name}/accounts", include_in_schema=False)
async def vault_hd_account_post(name: str, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        try:
            return jsonify(await asyncio.to_thread(
                api.update_vault_hd_account, name, request.json if request.json is not None else {},
                user_context=getattr(g, "authorization_context", None),
            ))
        except ValueError as exc:
            return _vault_error_response(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.patch("/api/vault/secrets/{name}/accounts/{account}", include_in_schema=False)
async def vault_hd_account_patch(name: str, account: int, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        try:
            return jsonify(await asyncio.to_thread(
                api.update_vault_hd_account, name, request.json if request.json is not None else {}, account=account,
                user_context=getattr(g, "authorization_context", None),
            ))
        except ValueError as exc:
            return _vault_error_response(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post("/api/vault/secrets/{name}/fields", include_in_schema=False)
async def vault_secret_fields_post(name: str, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        try:
            return jsonify(await asyncio.to_thread(
                api.update_vault_secret_fields,
                name,
                request.json,
                user_context=getattr(g, "authorization_context", None),
            ))
        except ValueError as exc:
            return _vault_error_response(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.put("/api/vault/secrets/{name}/fields/{field}", include_in_schema=False)
async def vault_secret_field_put(
    name: str,
    field: str,
    starlette_request: FastAPIRequest,
):
    async def handler():
        from vibe import api

        try:
            payload = request.json if isinstance(request.json, dict) else {}
            return jsonify(
                await asyncio.to_thread(
                    api.update_vault_secret_field,
                    name,
                    field,
                    payload,
                    user_context=getattr(g, "authorization_context", None),
                )
            )
        except ValueError as exc:
            return _vault_error_response(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.delete("/api/vault/secrets/{name}/fields/{field}", include_in_schema=False)
async def vault_secret_field_delete(
    name: str,
    field: str,
    starlette_request: FastAPIRequest,
):
    async def handler():
        from vibe import api

        try:
            return jsonify(
                await asyncio.to_thread(
                    api.delete_vault_secret_field,
                    name,
                    field,
                    request.json,
                    user_context=getattr(g, "authorization_context", None),
                )
            )
        except ValueError as exc:
            return _vault_error_response(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.route("/api/vault/secrets/<name>", methods=["DELETE"])
def vault_secret_delete(name):
    from vibe import api

    try:
        return jsonify(api.delete_vault_secret(name))
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/secrets/<name>/reveal-context", methods=["POST"])
def vault_secret_reveal_context_post(name):
    from vibe import api

    try:
        return jsonify(
            api.create_vault_reveal_context(
                name,
                request.json or {},
                user_context=getattr(g, "authorization_context", None),
            )
        )
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/secrets/<name>/totp", methods=["POST"])
def vault_secret_totp_post(name):
    from vibe import api

    try:
        return jsonify(
            api.generate_vault_totp_code(
                name,
                request.json or {},
                user_context=getattr(g, "authorization_context", None),
            )
        )
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/requests", methods=["GET"])
def vault_requests_get():
    from vibe import api

    raw_status = request.args.get("status")
    status = None if raw_status == "all" else raw_status or "pending"
    req_type = request.args.get("type") or None
    session = request.args.get("session") or None
    try:
        limit = int(request.args.get("limit") or 100)
    except ValueError:
        limit = 100
    return jsonify(
        api.get_vault_requests(
            status=status,
            request_type=req_type,
            limit=limit,
            session=session,
            user_context=getattr(g, "authorization_context", None),
        )
    )


@app.route("/api/vault/requests/<request_id>", methods=["GET"])
def vault_request_get(request_id):
    from vibe import api
    from storage import vault_service

    try:
        return jsonify(
            api.get_vault_request(
                request_id,
                audience=vault_service.REQUEST_AUDIENCE_UI,
                user_context=getattr(g, "authorization_context", None),
            )
        )
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/provision-requests/<name>", methods=["GET"])
def vault_provision_request_by_name_get(name):
    from vibe import api

    try:
        return jsonify(api.get_vault_provision_request_by_name(name))
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/provision-requests/by-id/<request_id>", methods=["GET"])
def vault_provision_request_get(request_id):
    from vibe import api

    try:
        return jsonify(api.get_vault_provision_request(request_id))
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/requests/access", methods=["POST"])
def vault_access_request_post():
    from vibe import api

    try:
        return jsonify(
            api.request_vault_access(
                request.json or {},
                user_context=getattr(g, "authorization_context", None),
            )
        )
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/requests/sign", methods=["POST"])
def vault_sign_request_post():
    from vibe import api

    try:
        return jsonify(
            api.request_vault_sign(
                request.json or {},
                user_context=getattr(g, "authorization_context", None),
            )
        )
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/requests/<request_id>/deny", methods=["POST"])
def vault_request_deny_post(request_id):
    from vibe import api

    try:
        return jsonify(api.deny_vault_request(request_id, request.json or {}))
    except ValueError as exc:
        return _vault_error_response(exc)


@app.post("/api/vault/requests/{request_id}/approve-delete", include_in_schema=False)
async def vault_request_approve_delete_post(request_id: str, starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        try:
            return jsonify(
                await asyncio.to_thread(
                    api.approve_vault_delete_request,
                    request_id,
                    user_context=getattr(g, "authorization_context", None),
                )
            )
        except ValueError as exc:
            return _vault_error_response(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.route("/api/vault/requests/<request_id>/fulfill-access", methods=["POST"])
def vault_request_fulfill_access_post(request_id):
    from vibe import api

    try:
        return jsonify(api.fulfill_vault_access_request(request_id, request.json or {}))
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/grants", methods=["GET"])
def vault_grants_get():
    from vibe import api

    raw_status = request.args.get("status")
    status = None if raw_status == "all" else raw_status or "active"
    return jsonify(api.get_vault_grants(status=status, session_id=request.args.get("session_id") or None))


@app.route("/api/vault/grants", methods=["POST"])
def vault_grants_post():
    from vibe import api

    try:
        return jsonify(api.create_vault_grant(request.json or {}))
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/grants/<grant_id>", methods=["DELETE"])
def vault_grant_delete(grant_id):
    from vibe import api

    try:
        return jsonify(api.revoke_vault_grant(grant_id))
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/sign", methods=["POST"])
def vault_sign_post():
    from vibe import api

    try:
        return jsonify(api.vault_sign(request.json or {}))
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/pubkey-pin", methods=["POST"])
def vault_pubkey_pin_post():
    from vibe import api

    try:
        return jsonify(api.store_vault_pubkey_pin(request.json or {}))
    except ValueError as exc:
        return _vault_error_response(exc)


@app.route("/api/vault/audit", methods=["GET"])
def vault_audit_get():
    from vibe import api

    secret = request.args.get("secret") or None
    try:
        limit = int(request.args.get("limit") or 100)
    except ValueError:
        limit = 100
    return jsonify(api.get_vault_audit(secret_name=secret, limit=limit))


def _coded_error_response(code: str, message: str, status: int, **extra: Any):
    """THE error body for any route whose failure carries a machine-readable code.

    Nested ``error`` object, because the Web UI's shared parser
    (``selectApiErrorFields`` in ``ui/src/context/ApiContext.tsx``) reads ``data.error``
    FIRST and treats a *string* ``error`` as the code itself. So the flat
    ``{"error": "<sentence>", "code": "<code>"}`` shape silently DESTROYS the code:
    callers get ``ApiError.code == "<sentence>"``, ``errors.<code>`` never resolves,
    the sentence is rendered verbatim under every locale, and any client branch keyed
    on the code (e.g. the archived-session convergence subscription) never fires.

    The flat top-level ``code``/``message`` are kept alongside for the CLI and any
    direct consumer that reads them. ``extra`` carries route-specific detail fields.

    One builder rather than per-route dict literals so a new coded route inherits the
    right shape; ``tests/test_ui_server_fastapi.py`` guards both directions (every
    builder survives the parser, and no route hand-rolls the flat coded shape).
    """
    return (
        jsonify({"ok": False, "error": {"code": code, "message": message}, "code": code, "message": message, **extra}),
        status,
    )


async def _topic_copy_for_session(session_id: str) -> bool:
    """Whether a Web error response for ``session_id`` uses topic copy.

    Bot main sessions (including ones whose Agent was deleted) stay on shipped
    copy because a partner's chat is not a topic.
    """
    try:
        return not await asyncio.to_thread(_is_bot_session, session_id)
    except Exception:
        return False


def _topic_list_web_t(key: str, lang: str, *, topic_list: bool = True, **kwargs: Any) -> str:
    """Resolve ``topicList.<key>`` when topic copy applies, else ``<key>``."""
    if topic_list:
        overridden_key = f"topicList.{key}"
        translated = t(overridden_key, lang, **kwargs)
        if translated != overridden_key:
            return translated
    return t(key, lang, **kwargs)


def _settings_conflict_response(exc):
    from core.services import settings as settings_service

    lang = settings_service.load_config_or_default().language
    key = "error.settingsConflict"
    return _coded_error_response(
        exc.code,
        t(f"{key}.message", lang),
        409,
        hint=t(f"{key}.hint", lang),
        details={"scope_id": exc.scope_id},
    )


def _agent_is_bot_response(agent_name: str):
    """A new Session, Project, or IM-scope route named a Bot's Agent (``core.vibe_agents.is_selectable_agent``)."""
    from core.services import settings as settings_service
    from core.vibe_agents import AgentIsBotError

    lang = settings_service.load_config_or_default().language
    key = "error.agentIsBot"
    return _coded_error_response(
        AgentIsBotError.code,
        t(f"{key}.message", lang, agent=agent_name),
        409,
        hint=t(f"{key}.hint", lang),
        details={"agent_name": agent_name},
    )


def _scope_agent_unavailable_response(exc):
    from core.services import settings as settings_service
    from core.vibe_agents import AgentIsBotError

    if exc.code == AgentIsBotError.code:
        return _agent_is_bot_response(exc.agent_name)
    lang = settings_service.load_config_or_default().language
    key = "error.scopeAgentUnavailable"
    return _coded_error_response(
        exc.code,
        t(f"{key}.message", lang, agent=exc.agent_name),
        400,
        hint=t(f"{key}.hint", lang),
        details={"agent_name": exc.agent_name},
    )


def _project_agent_conflict_response(exc):
    from core.services import settings as settings_service

    lang = settings_service.load_config_or_default().language
    key = "error.projectAgentConflict"
    return _coded_error_response(
        exc.code,
        t(f"{key}.message", lang),
        409,
        hint=t(f"{key}.hint", lang),
        details=exc.details,
    )


def _project_agent_unavailable_response(exc):
    from core.services import settings as settings_service
    from core.vibe_agents import AgentIsBotError

    if exc.code == AgentIsBotError.code:
        return _agent_is_bot_response(exc.agent_name)
    lang = settings_service.load_config_or_default().language
    key = "error.projectAgentUnavailable"
    return _coded_error_response(
        exc.code,
        t(f"{key}.message", lang, agent=exc.agent_name),
        400,
        hint=t(f"{key}.hint", lang),
        details={"agent_name": exc.agent_name},
    )


def _task_resume_blocked_response(exc):
    from core.services import settings as settings_service

    lang = settings_service.load_config_or_default().language
    return _coded_error_response(
        exc.code,
        t("error.taskOwnerUnavailable.message", lang),
        409,
        hint=t("error.taskOwnerUnavailable.hint", lang, id=exc.definition_id),
        details={
            "task_id": exc.definition_id,
            "owner_session_id": exc.owner_session_id,
        },
    )


def _task_schedule_retired_response(exc):
    from core.services import settings as settings_service

    lang = settings_service.load_config_or_default().language
    return _coded_error_response(
        exc.code,
        t("error.taskScheduleRetired.message", lang),
        409,
        hint=t("error.taskScheduleRetired.hint", lang, id=exc.definition_id),
        details={"task_id": exc.definition_id},
    )


def _job_watch_resume_refused_response(exc, watch_id: str):
    from core.services import settings as settings_service

    lang = settings_service.load_config_or_default().language
    return _coded_error_response(
        exc.code,
        t("error.jobWatchResumeRefused.message", lang),
        409,
        hint=t("error.jobWatchResumeRefused.hint", lang, id=watch_id),
        details={"watch_id": watch_id},
    )


def _show_page_error_response(exc):
    code = getattr(exc, "code", "invalid_show_page_request")
    if code == "resource_access_forbidden":
        status = 403
    elif code == "show_page_not_found":
        status = 404
    # A conflict (not a malformed request) when the page is in the wrong state or
    # the chosen suffix is already claimed.
    elif code in {"not_public", "not_shared", "share_id_taken", "show_access_conflict"}:
        status = 409
    else:
        status = 400
    return _coded_error_response(code, str(exc), status)


def _is_remote_show_page_request() -> bool:
    context = getattr(g, "authorization_context", None)
    return bool(
        (context is not None and context.is_remote)
        or getattr(g, "remote_session_payload", None) is not None
        or _is_remote_access_request(_load_remote_access_config())
    )


def _show_page_payload_for_request(payload: dict, context: Any = None) -> dict:
    context = _request_authorization_context(context)
    if context is None or _has_runtime_management_access(context):
        return payload

    engine = _projects_engine()
    with engine.connect() as conn:
        return _show_page_payload_for_connection(payload, context, conn)


def _show_page_payload_for_connection(payload: dict, context: Any, conn: Any) -> dict:
    from storage import project_access_service

    session_id = str(payload.get("session_id") or "")
    if not project_access_service.session_exists(conn, session_id):
        return {key: value for key, value in payload.items() if key != "path"}
    project_id = project_access_service.get_session_project_id(conn, session_id)
    effective_role = project_access_service.get_effective_session_role(
        conn,
        context,
        session_id,
    )
    if project_access_service.role_allows(effective_role, "editor"):
        return payload
    # Legacy and IM-scoped pages have no project role. §3.2 makes the Instance
    # Editor role their authority for the page owner/editor, but it must not
    # override an effective project Viewer downgrade on project-attached sessions.
    if project_id is None and context.has_role("member"):
        return payload
    return {key: value for key, value in payload.items() if key != "path"}


def _show_page_payloads_for_request(payloads: list[dict], context: Any = None) -> list[dict]:
    context = _request_authorization_context(context)
    if context is None or _has_runtime_management_access(context):
        return payloads
    engine = _projects_engine()
    with engine.connect() as conn:
        return [
            _show_page_payload_for_connection(payload, context, conn)
            for payload in payloads
        ]


def _show_page_response_for_request(response: Any, context: Any = None) -> Any:
    """Project every Show Page payload embedded in a mutation response."""

    if not isinstance(response, dict):
        return response
    if isinstance(response.get("session_id"), str):
        return _show_page_payload_for_request(response, context)
    projected = dict(response)
    for key in ("page", "show_page"):
        payload = response.get(key)
        if isinstance(payload, dict) and isinstance(payload.get("session_id"), str):
            projected[key] = _show_page_payload_for_request(payload, context)
    return projected


@app.route("/api/show-pages", methods=["GET"])
def show_pages_list_get():
    from vibe import api

    context = getattr(g, "authorization_context", None)
    resource_context = _request_authorization_context(context)
    payload = api.list_show_pages(user_context=resource_context)
    payload = {
        **payload,
        "pages": _show_page_payloads_for_request(payload.get("pages", []), context),
    }
    return jsonify(payload)


@app.route("/api/show-pages/<session_id>/availability", methods=["POST"])
def show_page_availability_post(session_id):
    from core.show_pages import ShowPageError
    from vibe import api

    payload = request.json if isinstance(request.json, dict) else {}
    if set(payload) != {"offline"} or not isinstance(payload.get("offline"), bool):
        return _show_page_error_response(
            ShowPageError("Invalid Show Page availability.", code="invalid_availability")
        )
    try:
        context = _request_authorization_context()
        return jsonify(
            _show_page_response_for_request(
                api.set_show_page_availability(
                    session_id,
                    payload["offline"],
                    user_context=context,
                ),
                context,
            )
        )
    except ShowPageError as exc:
        return _show_page_error_response(exc)


@app.route("/api/show-pages/<session_id>", methods=["GET"])
def show_page_get(session_id):
    from core.show_pages import ShowPageError
    from vibe import api

    status = 200
    try:
        context = _request_authorization_context()
        response = jsonify(
            _show_page_payload_for_request(
                api.get_show_page(session_id, user_context=context),
                context,
            )
        )
    except ShowPageError as exc:
        response, status = _show_page_error_response(exc)
    # Same per-caller page data the ensure POST returned, now over a method caches
    # are allowed to store by default — so EVERY outcome of this route is marked,
    # not just the success. A 404 is heuristically cacheable, and a cached "no page
    # here" would survive the page's creation and leave the share panel empty until
    # it expired.
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Vary"] = "Cookie"
    return response, status


@app.route("/api/show-pages/<session_id>/ensure", methods=["POST"])
def show_page_ensure_post(session_id):
    from core.show_pages import ShowPageError
    from vibe import api

    try:
        context = _request_authorization_context()
        body = request.json
        return jsonify(
            _show_page_payload_for_request(
                api.ensure_show_page(
                    session_id,
                    user_context=context,
                    language=body.get("language") if isinstance(body, dict) else None,
                ),
                context,
            )
        )
    except ShowPageError as exc:
        return _show_page_error_response(exc)


@app.route("/api/show-pages/<session_id>/access", methods=["GET"])
def show_page_access_get(session_id):
    from core.show_pages import ShowPageError
    from vibe import api

    try:
        response = jsonify(
            api.get_show_page_access(
                session_id,
                user_context=_request_authorization_context(),
            )
        )
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Vary"] = "Cookie"
        return response
    except ShowPageError as exc:
        return _show_page_error_response(exc)


def _show_access_http_response(body: dict[str, Any], status: int = 200):
    response = jsonify(body)
    response.status_code = status
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Cookie"
    return response


def _show_access_page_identity_matches(body: Any, page_id: str) -> bool:
    return bool(
        isinstance(body, dict)
        and isinstance(body.get("show_access"), dict)
        and body["show_access"].get("page_id") == page_id
    )


def _valid_show_access_apply_payload(payload: dict[str, Any]) -> bool:
    from core.show_pages import parse_show_access_apply_request

    return parse_show_access_apply_request(payload) is not None


@app.route("/api/show-pages/<session_id>/access-settings/read", methods=["POST"])
async def show_page_access_settings_read(session_id):
    from core.show_pages import ShowPageError
    from vibe import api, internal_client

    payload = request.json if isinstance(request.json, dict) else {}
    if set(payload) != {"page_id"} or payload.get("page_id") != session_id:
        return _show_access_http_response(
            {"ok": False, "error": "show_access_page_identity_mismatch"},
            400,
        )
    try:
        await asyncio.to_thread(
            api.require_show_access_settings_control,
            session_id,
            user_context=_request_authorization_context(),
        )
    except ShowPageError as exc:
        return _show_page_error_response(exc)
    try:
        result = await internal_client.show_access_settings_read(payload)
    except internal_client.InternalServerUnavailable:
        return _show_access_http_response(
            {"ok": False, "error": "show_access_controller_unavailable"},
            503,
        )
    except internal_client.InternalServerTimeout:
        return _show_access_http_response(
            {"ok": False, "error": "show_access_controller_timeout"},
            504,
        )
    body = result.get("body") or {}
    status = int(result.get("status_code") or 500)
    if status == 200 and not _show_access_page_identity_matches(body, session_id):
        return _show_access_http_response(
            {"ok": False, "error": "show_access_internal_protocol_error"},
            502,
        )
    return _show_access_http_response(body, status)


@app.route("/api/show-pages/<session_id>/access-settings/apply", methods=["POST"])
async def show_page_access_settings_apply(session_id):
    from core.show_pages import ShowPageError
    from vibe import api, internal_client

    payload = request.json if isinstance(request.json, dict) else {}
    if payload.get("page_id") != session_id:
        return _show_access_http_response(
            {"ok": False, "error": "show_access_page_identity_mismatch"},
            400,
        )
    if not _valid_show_access_apply_payload(payload):
        return _show_access_http_response(
            {"ok": False, "error": "invalid_show_access_apply_request"},
            400,
        )
    try:
        await asyncio.to_thread(
            api.require_show_access_settings_control,
            session_id,
            user_context=_request_authorization_context(),
        )
    except ShowPageError as exc:
        return _show_page_error_response(exc)
    try:
        result = await internal_client.show_access_apply(payload)
    except internal_client.InternalServerUnavailable:
        return _show_access_http_response(
            {"ok": False, "error": "show_access_controller_unavailable"},
            503,
        )
    except internal_client.InternalServerTimeout:
        return _show_access_http_response(
            {"ok": False, "error": "show_access_controller_timeout"},
            504,
        )
    body = result.get("body") or {}
    status = int(result.get("status_code") or 500)
    if status == 200 and not _show_access_page_identity_matches(body, session_id):
        return _show_access_http_response(
            {"ok": False, "error": "show_access_internal_protocol_error"},
            502,
        )
    return _show_access_http_response(body, status)


def _show_page_icon_not_found():
    # 404 on any missing page / no icon / policy rejection — the frontend's
    # onerror -> letter-avatar fallback covers it. No body needed. `no-store` so a
    # heuristically-cached 404 can't strand the letter fallback on the stable
    # sid-only URL after the page later adds the icon.
    response = Response("", status=404, mimetype="text/plain")
    response.headers["Cache-Control"] = "no-store"
    return response


def _show_page_access_forbidden_response():
    response = Response("", status=403, mimetype="text/plain")
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/show-pages/<session_id>/icon", methods=["GET", "HEAD"])
def show_page_icon_get(session_id):
    # The page's own HTML icon, served as the single chokepoint (§7.1f): ALL href
    # resolution + policy (document semantics incl. <base>; reject api / traversal /
    # absolute / root-relative / external / non-image / stock) lives server-side in
    # resolve_show_page_icon. The `?v=` token NEVER selects the file — resolution is
    # sid + workspace only — it is validated as a read-time CONTENT ASSERTION so the
    # stable URL's `immutable` cache is honest. Auth rides the global /api hooks.
    #
    # Contract: bytes-or-404, NEVER a 500 — the icon is decorative. A malformed
    # session id (validate_session_id -> ShowPageError), a page-authored href that
    # resolves to a filesystem-invalid path (ValueError/OSError), a live-edit swap,
    # or a token mismatch all degrade to the letter-avatar fallback, never erroring.
    from core.show_pages import ShowPageError, ShowPageStore, read_show_page_icon

    try:
        store = ShowPageStore()
        try:
            page = store.require_access(
                session_id,
                user_context=_request_authorization_context(),
            )
            # Any of the user's own pages — private, public, OR offline — may serve
            # its static icon: the payload advertises an icon token for all of them
            # and the inventory lists them, so gating by visibility would strand
            # offline rows / pinned offline apps on the letter avatar despite an icon.
            if page is None:
                return _show_page_icon_not_found()
            # read_show_page_icon does the race-safe read (O_NOFOLLOW + fstat cap on
            # the descriptor) and enforces `?v=` as a content assertion — resolution
            # stays sid-only; the query can never pick a different file.
            result = read_show_page_icon(page.session_id, request.args.get("v", ""))
        finally:
            store.close()
        if result is None:
            return _show_page_icon_not_found()
        data, content_type = result
        response = Response(data, mimetype=content_type)
        response.headers["X-Content-Type-Options"] = "nosniff"
        # A directly-navigated SVG must not execute scripts in the API origin.
        response.headers["Content-Security-Policy"] = "sandbox"
        # Local URLs may cache immutably because `?v=` is enforced against the served
        # bytes. Remote responses must revalidate the ACL on every request so a revoked
        # user or a different account in the same browser cannot reuse cached bytes.
        # A plain Response also never honors `Range` (no 206/416).
        response.headers["Cache-Control"] = (
            "private, no-store"
            if _is_remote_show_page_request()
            else "private, max-age=604800, immutable"
        )
        return response
    except ShowPageError as exc:
        if exc.code == "resource_access_forbidden":
            return _show_page_access_forbidden_response()
        return _show_page_icon_not_found()
    except (ValueError, OSError):
        # Enforce the bytes-or-404 contract at the boundary: a bad session id, a bad
        # page-authored icon, or a file that vanished mid-race must fall back, not 500.
        return _show_page_icon_not_found()


@app.route("/api/workbench/prefs", methods=["GET"])
def workbench_prefs_get():
    from vibe import api

    return jsonify(api.get_workbench_prefs())


@app.route("/api/workbench/prefs", methods=["PUT"])
def workbench_prefs_put():
    from vibe import api

    payload = request.json or {}

    def flag(name: str) -> bool | None:
        raw = payload.get(name)
        return bool(raw) if raw is not None else None

    return jsonify(
        api.set_workbench_prefs(
            background_work_banner_enabled=flag("background_work_banner_enabled"),
            fast_mode_default=flag("fast_mode_default"),
        )
    )


@app.route("/api/csrf-token", methods=["GET"])
def csrf_token_get():
    token = request.cookies.get(CSRF_COOKIE_NAME) or _new_csrf_token()
    response = jsonify({"ok": True, "csrf_token": token})
    response.set_cookie(
        CSRF_COOKIE_NAME,
        token,
        httponly=False,
        secure=request.is_secure,
        samesite="Strict",
        path="/",
    )
    return response


def _web_push_user_key() -> str:
    """Best-effort local user key for browser push subscriptions.

    Remote-access sessions carry a subject claim; purely local UI sessions do
    not yet have a user identity, so they share the local install namespace.
    Subscription identity is durable (#1434): a still-valid session cookie
    keeps attributing subscriptions and test sends to its subject across
    sliding-session renewal. The request's shared authorization resolver
    enforces confirmed revocation, so no separate interactive-refresh cutoff
    is applied here.
    """

    config = _load_remote_access_config()
    if config is not None:
        try:
            payload = _resolved_remote_session_payload(config)
            if payload and payload.get("sub"):
                return f"remote:{payload['sub']}"
        except Exception:
            logger.debug("web push: could not resolve remote user key", exc_info=True)
    return "local"


def _voice_consent_user_key() -> str | None:
    """The account a voice consent answer belongs to (core/voice_consent.py).

    The same key as ``_web_push_user_key``, except that a remote-access request
    whose user cannot be told yields ``None`` instead of falling back to this
    machine's own ``local`` answer.
    """

    config = _load_remote_access_config()
    if config is not None and _is_remote_access_request(config):
        try:
            payload = _resolved_remote_session_payload(config)
        except Exception:
            logger.debug("voice consent: could not resolve remote user key", exc_info=True)
            return None
        sub = payload.get("sub") if isinstance(payload, dict) else None
        return f"remote:{sub}" if isinstance(sub, str) and sub else None
    return _web_push_user_key()


def _voice_consent_for(user_key: str | None) -> str | None:
    """The account's answer, or ``None`` (not asked, or unreadable: never a yes)."""
    from core.voice_consent import get_voice_consent

    if user_key is None:
        return None
    try:
        return get_voice_consent(user_key)
    except Exception:
        logger.warning("voice consent: could not read the stored answer", exc_info=True)
        return None


def _voice_consent_required_response():
    return jsonify({"ok": False, "error": "voice_consent_required"}), 403


@app.route("/api/notifications/preferences", methods=["GET", "PUT"])
def notification_preferences_route():
    from core.notification_preferences import (
        get_notification_preferences,
        public_notification_preferences,
        set_notification_preferences,
    )

    user_key = _web_push_user_key()
    if request.method == "GET":
        preferences = get_notification_preferences(user_key)
        return jsonify({"ok": True, "preferences": public_notification_preferences(preferences)})

    payload = request.json
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "invalid_payload"}), 400
    updates = {field: payload[field] for field in ("enabled", "bots", "sessions") if field in payload}
    if not updates:
        return jsonify({"ok": False, "error": "no_preferences"}), 400
    try:
        preferences = set_notification_preferences(user_key, updates)
    except ValueError as exc:
        return jsonify({"ok": False, "error": "invalid_preferences", "message": str(exc)}), 400

    public = public_notification_preferences(preferences)
    from vibe.sse_broker import broker

    broker.publish(
        "notifications.preferences.updated",
        {"user_key": user_key, "preferences": public},
    )
    return jsonify({"ok": True, "preferences": public})


def _vibey_hint_account() -> str | None:
    """Share the install owner's hint across loopback and paired devices; other members have their own."""
    context = _request_authorization_context()
    if context is None or not context.can_manage_instance:
        return None
    if not context.is_remote or (context.is_instance_owner and context.instance_access_source == "owner"):
        return "local"
    return f"remote:{context.subject}" if context.subject else None


@app.route("/api/home/preferences", methods=["GET", "PUT"])
def home_preferences_route():
    """The account's home preferences: Getting started put off or not needed, and the tips."""
    from core.home_preferences import (
        get_home_preferences,
        public_home_preferences,
        set_home_preferences,
    )

    user_key = _web_push_user_key()
    if request.method == "GET":
        return jsonify({"ok": True, "preferences": public_home_preferences(get_home_preferences(user_key))})

    payload = request.json
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "invalid_payload"}), 400
    hint_fields = {"vibey_hint_viewed", "vibey_hint_dismissed"}
    if hint_fields.intersection(payload):
        from core.handlers.model_hub.new_model_hint import record_hint_view

        account = _vibey_hint_account()
        if account is None:
            return jsonify({"ok": False, "error": "instance_access_forbidden"}), 403
        if len(payload) != 1:
            return jsonify({"ok": False, "error": "invalid_preferences"}), 400
        field = next(iter(payload))
        try:
            record_hint_view(account, payload[field], dismiss=field == "vibey_hint_dismissed")
        except ValueError:
            return jsonify({"ok": False, "error": "invalid_preferences"}), 400
        return jsonify({"ok": True, "preferences": public_home_preferences(get_home_preferences(user_key))})
    fields = ("setup_later_on", "setup_not_needed", "tip_hidden_on", "tips_enabled")
    updates = {field: payload[field] for field in fields if field in payload}
    if not updates:
        return jsonify({"ok": False, "error": "no_preferences"}), 400
    try:
        preferences = set_home_preferences(user_key, updates)
    except ValueError as exc:
        return jsonify({"ok": False, "error": "invalid_preferences", "message": str(exc)}), 400
    return jsonify({"ok": True, "preferences": public_home_preferences(preferences)})


def _notification_user_key_for_context(context: Any) -> str:
    if context is not None and getattr(context, "is_remote", False) and getattr(context, "subject", None):
        return f"remote:{context.subject}"
    return "local"


def _workbench_author_id() -> str | None:
    """Return an author only when the browser passes strict admission."""

    author_key = _trusted_browser_author_key()
    prefix = "avibe:"
    if not isinstance(author_key, str) or not author_key.startswith(prefix):
        return None
    author_id = author_key[len(prefix) :].strip()
    return author_id or None


@app.route("/api/system-schedule/claim", methods=["POST"])
def system_schedule_claim():
    """Lease the next Agent-created request to this exact device installation."""

    from config.v2_config import V2Config
    from storage import system_schedule_service

    payload = request.json
    expected = {
        "instance_id",
        "device_id",
        "exclude_lease_tokens",
        "allow_create",
    }
    if not isinstance(payload, dict) or not expected <= set(payload) or set(payload) - expected - {"kinds"}:
        return jsonify({"ok": False, "error": "invalid_request"}), 400
    configured_instance_id = str(
        V2Config.load().remote_access.vibe_cloud.instance_id or ""
    ).strip()
    if not configured_instance_id:
        return jsonify({"ok": False, "error": "instance_not_paired"}), 409
    if payload.get("instance_id") != configured_instance_id:
        return jsonify({"ok": False, "error": "instance_mismatch"}), 409
    if not isinstance(payload.get("allow_create"), bool):
        return jsonify({"ok": False, "error": "invalid_request"}), 400
    try:
        claim = system_schedule_service.claim_next(
            instance_id=configured_instance_id,
            device_id=payload.get("device_id"),
            exclude_lease_tokens=payload.get("exclude_lease_tokens"),
            allow_create=payload["allow_create"],
            claimant=_request_authorization_context(),
            device_viewer=_device_viewer(),
            **({"kinds": payload["kinds"]} if "kinds" in payload else {}),
        )
    except system_schedule_service.SystemScheduleServiceError as exc:
        return jsonify({"ok": False, "error": exc.code}), 400
    return jsonify({"ok": True, "claim": claim})


@app.route("/api/system-schedule/receipt", methods=["POST"])
def system_schedule_receipt():
    """Persist one terminal native receipt for the current device lease."""

    from config.v2_config import V2Config
    from storage import system_schedule_service

    payload = request.json
    expected = {"instance_id", "device_id", "lease_token", "receipt"}
    if not isinstance(payload, dict) or set(payload) != expected:
        return jsonify({"ok": False, "error": "invalid_request"}), 400
    configured_instance_id = str(
        V2Config.load().remote_access.vibe_cloud.instance_id or ""
    ).strip()
    if not configured_instance_id:
        return jsonify({"ok": False, "error": "instance_not_paired"}), 409
    if payload.get("instance_id") != configured_instance_id:
        return jsonify({"ok": False, "error": "instance_mismatch"}), 409
    try:
        result = system_schedule_service.record_receipt(
            instance_id=configured_instance_id,
            device_id=payload.get("device_id"),
            lease_token=payload.get("lease_token"),
            receipt=payload.get("receipt"),
        )
    except system_schedule_service.SystemScheduleServiceError as exc:
        status = 409 if exc.code in {
            "receipt_mismatch", "receipt_conflict", "stale_receipt"
        } else 400
        return jsonify({"ok": False, "error": exc.code}), status
    return jsonify({"ok": True, **result})


@app.get("/api/cli/detect", include_in_schema=False)
async def cli_detect(starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        backend = request.args.get("backend")
        if backend is not None and backend not in NATIVE_CLI_BACKENDS:
            return jsonify({"ok": False, "error": "unsupported_backend"}), 400
        if _trusted_browser_author_key() is None:
            return jsonify({"ok": False, "error": "same_origin_required"}), 403
        response = jsonify(await api.detect_cli_async(request.args.get("binary", ""), backend))
        response.headers["Cache-Control"] = "private, no-store"
        return response

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.route("/api/slack/manifest")
def slack_manifest():
    from vibe import api

    return jsonify(api.get_slack_manifest())


@contextmanager
def serving_device_listener():
    global _DEVICE_LISTENER
    _DEVICE_LISTENER = secrets.token_hex(16) if device_channel_release.SHIPS_V1 else None
    try:
        yield
    finally:
        _DEVICE_LISTENER = None


async def device_listener_ticket():
    from vibe.device_listener_readiness import ticket
    listener = _DEVICE_LISTENER
    if listener is not None:
        proof = await ticket(listener=listener)
        if listener == _DEVICE_LISTENER:
            return proof
    return None


async def device_listener_ready():
    return bool(await device_listener_ticket())


@app.route("/api/version")
async def version():
    from vibe import api

    if not device_channel_release.SHIPS_V1:
        return jsonify(await asyncio.to_thread(api.get_version_info))
    payload, proved = await asyncio.gather(
        asyncio.to_thread(api.get_version_info),
        device_listener_ready(),
    )
    answer = {**payload, 'device_channel': int(proved)}
    if not proved:
        from vibe.device_quiet_home import restart_hint
        if hint := await asyncio.to_thread(restart_hint):
            answer['hint'] = hint  # Additive: carried only when restart brings phone features back (vibe/device_quiet_home.py).
    response = jsonify(answer)
    response.headers['Cache-Control'] = 'no-store'
    if not proved:
        response.headers['Retry-After'] = '2'
    return response


_DESKTOP_UPDATE_ACK_TIMEOUT_SECONDS = 10.0
_DESKTOP_UPDATE_ACK_POLL_SECONDS = 0.1


def _upgrade_confirmation_response(counts: Any):
    return (
        jsonify(
            {
                "ok": False,
                "error": "confirmation_required",
                "counts": counts.as_dict(),
            }
        ),
        409,
    )


async def _wait_for_desktop_update_ack(request_id: str):
    from vibe.desktop_update_request import acknowledged_remote_request

    loop = asyncio.get_running_loop()
    deadline = loop.time() + _DESKTOP_UPDATE_ACK_TIMEOUT_SECONDS
    while True:
        acknowledged = await asyncio.to_thread(acknowledged_remote_request, request_id)
        if acknowledged is not None:
            return acknowledged
        remaining = deadline - loop.time()
        if remaining <= 0:
            return None
        await asyncio.sleep(min(_DESKTOP_UPDATE_ACK_POLL_SECONDS, remaining))


async def _run_update_control(action: str, enabled: bool | None = None):
    from vibe import api
    from vibe.desktop_update_control import (
        acknowledged_control_request,
        create_or_reuse_control_request,
        expire_control_request,
    )
    from vibe.desktop_update_request import DesktopUpdateRequestError
    from vibe.sse_broker import broker
    from vibe.upgrade import is_desktop_managed_runtime

    if not is_desktop_managed_runtime():
        if action == "prereleases":
            from config.v2_config import update_config_fields

            await asyncio.to_thread(update_config_fields, lambda config: setattr(config.update, "prereleases", enabled))
        elif action == "auto_update":
            from config.v2_config import config_write_transaction
            from core.update_checker import clear_package_failure

            def _save_auto_update() -> None:
                with config_write_transaction() as config:
                    was_enabled = bool(config.update.auto_update)
                    config.update.auto_update = enabled
                if was_enabled and not enabled:
                    clear_package_failure()

            await asyncio.to_thread(_save_auto_update)
        # A check, or a channel switch that rechecks, is the user's own: it also
        # finds a silent release, which unprompted version reads leave out.
        snapshot = await asyncio.to_thread(api.get_version_info, explicit=action != "auto_update")
        if snapshot.get("error"):
            return jsonify({"ok": False, "error": "update_check_failed", "snapshot": snapshot}), 502
        return jsonify({"ok": True, "snapshot": snapshot})

    try:
        decision = await asyncio.to_thread(create_or_reuse_control_request, action, enabled)
    except DesktopUpdateRequestError as exc:
        return jsonify({"ok": False, "error": exc.code}), 409
    if decision.needs_nudge:
        # The native local-Runtime transport already polls and handles this
        # wake-up. The separate control mailbox cannot trigger a legacy install.
        broker.publish("desktop.update.requested", {"request_id": decision.request["request_id"]})
    request_id = decision.request["request_id"]
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _DESKTOP_UPDATE_ACK_TIMEOUT_SECONDS
    while True:
        receipt = await asyncio.to_thread(acknowledged_control_request, decision.request)
        if receipt is not None:
            if receipt["phase"] in {"failed", "expired"}:
                return jsonify({"ok": False, "request_id": request_id, "error": receipt["error_code"] or "check_failed"}), 409
            return jsonify({"ok": True, "request_id": request_id})
        remaining = deadline - loop.time()
        if remaining <= 0:
            await asyncio.to_thread(expire_control_request, request_id)
            return jsonify({"ok": False, "request_id": request_id, "error": "desktop_shell_unavailable"}), 503
        await asyncio.sleep(min(_DESKTOP_UPDATE_ACK_POLL_SECONDS, remaining))


@app.route("/api/update/check", methods=["POST"])
async def update_check():
    payload = request.json
    if payload is not None and payload != {}:
        return jsonify({"ok": False, "error": "invalid_request"}), 422
    return await _run_update_control("check")


@app.route("/api/update/prereleases", methods=["POST"])
async def update_prereleases():
    payload = request.json
    if not isinstance(payload, dict) or set(payload) != {"enabled"} or type(payload["enabled"]) is not bool:
        return jsonify({"ok": False, "error": "invalid_request"}), 422
    return await _run_update_control("prereleases", payload["enabled"])


@app.route("/api/update/auto-update", methods=["POST"])
async def update_auto_update():
    payload = request.json
    if not isinstance(payload, dict) or set(payload) != {"enabled"} or type(payload["enabled"]) is not bool:
        return jsonify({"ok": False, "error": "invalid_request"}), 422
    return await _run_update_control("auto_update", payload["enabled"])


@app.route("/api/desktop/update/request", methods=["POST"])
async def desktop_update_request():
    from vibe import api
    from vibe.desktop_update_request import (
        DesktopUpdateRequestError,
        create_or_reuse_desktop_update_request,
        expire_desktop_update_request,
        valid_target_version,
    )
    from vibe.sse_broker import broker
    from vibe.upgrade import is_desktop_managed_runtime
    from vibe.upgrade_interruptions import count_upgrade_interruptions

    payload = request.json or {}
    if not isinstance(payload, dict) or not set(payload).issubset(
        {"target_version", "confirm_interrupt"}
    ):
        return jsonify({"ok": False, "error": "invalid_request"}), 422
    target = valid_target_version(payload.get("target_version"))
    confirm_interrupt = payload.get("confirm_interrupt", False)
    if target is None or not isinstance(confirm_interrupt, bool):
        return jsonify({"ok": False, "error": "invalid_request"}), 422
    if not is_desktop_managed_runtime():
        return jsonify({"ok": False, "error": "not_desktop_managed"}), 409

    version = await asyncio.to_thread(api.get_version_info)
    if (
        version.get("managed_by") != "desktop"
        or version.get("has_update") is not True
        or version.get("latest") != target
    ):
        return jsonify({"ok": False, "error": "no_update_available"}), 409

    interruptions = await count_upgrade_interruptions()
    if not confirm_interrupt and interruptions.requires_confirmation:
        return _upgrade_confirmation_response(interruptions)

    try:
        decision = await asyncio.to_thread(create_or_reuse_desktop_update_request, target)
    except DesktopUpdateRequestError as exc:
        return jsonify({"ok": False, "error": exc.code}), 409
    if decision.needs_nudge:
        broker.publish(
            "desktop.update.requested",
            {"request_id": decision.request["request_id"]},
        )

    acknowledged = await _wait_for_desktop_update_ack(
        decision.request["request_id"]
    )
    if acknowledged is None:
        await asyncio.to_thread(expire_desktop_update_request, decision.request["request_id"])
        return (
            jsonify({"ok": False, "error": "desktop_shell_unavailable"}),
            503,
        )
    status, remote = acknowledged
    if (
        remote["phase"] == "failed"
        and remote["error_code"] == "update_in_progress"
    ):
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "update_in_progress",
                    "request_id": remote["request_id"],
                }
            ),
            409,
        )
    if remote["phase"] == "expired":
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "desktop_shell_unavailable",
                    "request_id": remote["request_id"],
                }
            ),
            503,
        )
    return jsonify(
        {
            "ok": True,
            "request_id": remote["request_id"],
            "delivery": (
                "install" if "install" in status.get("host_actions", []) or status["remote_install_allowed"] else "prompt"
            ),
        }
    )


# =============================================================================
# POST Endpoints
# =============================================================================


# Serializes the restart in-flight check + scheduling below. The UI server runs
# requests concurrently, so without this two near-simultaneous restart requests
# could both pass the check before either seeds restart_status.json, scheduling
# two supervisors that race on the same pid files + lock.
_RESTART_CONTROL_LOCK = threading.Lock()
# How long a restart status whose job cannot be verified is treated as in
# flight: a just-seeded, pid-less status (its supervisor is still starting up),
# or a live pid whose identity cannot be read. Past this such a status is stale
# and must NOT block restarts.
_RESTART_SEED_GRACE_SECONDS = 60.0


def _restart_in_flight() -> bool:
    """True only when a restart is genuinely still running, so a stale status
    can never permanently block Web restarts."""
    from vibe import runtime
    from vibe.upgrade import restart_record_is_pending

    path = runtime.get_restart_status_path()
    status = runtime.read_json(path) or {}
    sup_pid = status.get("supervisor_pid")
    if isinstance(sup_pid, int) and not runtime.pid_alive(sup_pid):
        # A job that has exited runs no restart, whatever its status says.
        return False
    # A live pid is the job only while its recorded identity matches: a pid
    # reclaimed by an unrelated process (notably across a reboot) would
    # otherwise keep blocking restarts until that process exits.
    return restart_record_is_pending(status, path, grace_seconds=_RESTART_SEED_GRACE_SECONDS)


def _runtime_refusal_payload(action: str, refusal: "DesktopRuntimeClaimRefused") -> dict[str, Any]:
    return {
        "ok": False,
        "error": f"{action} refused: {refusal}",
        "code": f"{action}_refused",
        "part": refusal.part,
        "reason": refusal.reason,
    }


def _schedule_service_restart_for_config_fallback() -> dict[str, Any]:
    from vibe import runtime
    from vibe.restart_supervisor import mark_pending_restart, schedule_restart

    # The restart job refuses too; asking first keeps the runtime from being
    # marked restarting for a restart that will not happen.
    refusal = runtime.desktop_provenance_refusal(include_ui=False)
    if refusal is not None:
        return _runtime_refusal_payload("restart", refusal)

    def _schedule_restart() -> dict[str, Any]:
        restart = schedule_restart(delay_seconds=0.0, trigger="web-ui-config", scope="service")
        if restart.get('ok') is not False:
            status = runtime.read_status()
            runtime.write_status("restarting", "restarting", status.get("service_pid"), status.get("ui_pid"))
        return restart

    with _RESTART_CONTROL_LOCK:
        if _restart_in_flight():
            restart_status = runtime.read_json(runtime.get_restart_status_path()) or {}
            pending = mark_pending_restart(
                trigger="web-ui-config-pending",
                scope="service",
                reason="restart_in_progress",
                restart_job_id=restart_status.get("job_id"),
            )
            if not _restart_in_flight():
                try:
                    from vibe.restart_supervisor import _pending_restart_path

                    _pending_restart_path().unlink(missing_ok=True)
                except OSError:
                    logger.debug("Failed to remove stale pending restart marker", exc_info=True)
                restart = _schedule_restart()
                if restart.get('ok') is False:
                    return restart
                return {
                    "ok": True,
                    "restart": restart,
                    "code": "restart_scheduled_after_in_flight_finished",
                }
            return {
                "ok": True,
                "pending_restart": pending,
                "restart": restart_status,
                "code": "restart_pending_after_in_progress",
            }
        restart = _schedule_restart()
    return restart if restart.get('ok') is False else {"ok": True, "restart": restart}


def _save_config_and_runtime_decisions(
    payload: dict, *, user_context: Any = None, direct_origin_writer: bool = False,
) -> tuple[V2Config, bool, bool, bool, list[str]]:
    from vibe import api
    from vibe import remote_access

    # Compare against the actual writer transaction's base. Both save and
    # rotation prepare credentials before locking; rotation rechecks the binding.
    base = []
    config = api.save_config(payload, generic_remote_access=True, user_context=user_context,
                             direct_origin_writer=direct_origin_writer, _capture_base=base)
    previous_config = base[0]
    previous_cloud = previous_config.remote_access.vibe_cloud if previous_config is not None else None
    current_cloud = config.remote_access.vibe_cloud
    old_instance_id = str(previous_cloud.instance_id or "") if previous_cloud is not None else ""
    instance_changed = bool(old_instance_id and old_instance_id != str(current_cloud.instance_id or ""))
    pairing_disabled = previous_cloud and previous_cloud.enabled and not current_cloud.enabled
    if instance_changed or pairing_disabled:
        try:
            from storage import remote_access_authorization_service

            remote_access_authorization_service.delete_for_instance(old_instance_id)
        except Exception:
            logger.warning("Old remote authorization cleanup failed after config save", exc_info=True)
    reconcile_remote = _remote_access_settings_changed(previous_config, config, payload)
    if reconcile_remote and _should_rotate_remote_session_secret(previous_config, config, payload):
        remote_access.rotate_session_secret(config)
        config = V2Config.load()
    return (
        config,
        reconcile_remote,
        _platform_runtime_fields_changed(previous_config, config, payload),
        _activity_streaming_flag_touched(payload),
        _changed_agent_backend_runtimes(previous_config, config, payload),
    )

_DEVICE_LISTENER: str | None = None
_UI_RUNTIME_ACTIVE = False


def _ensure_remote_access_monitoring(config: V2Config | None = None, *, binding_changed: bool = False) -> bool:
    if not _UI_RUNTIME_ACTIVE:
        return False
    try:
        monitor_ready = _start_remote_monitors(config)
    finally:
        address_ready = _start_instance_address(binding_changed=binding_changed)
    return bool(monitor_ready and address_ready)


def _on_claim_bound() -> bool:
    # Worker admission is separate from pairing success. This callback does not
    # request a connector, retry a pairing, or supply a target to the address worker.
    try:
        return _ensure_remote_access_monitoring(binding_changed=True)
    except Exception:
        logger.warning("Could not activate workers for the published binding")
        return False


def _start_remote_monitors(config, *, startup=False):
    from vibe import connection_runtime, connection_settings, remote_access

    try:
        if startup:
            try:
                connection_settings.adopt_host_enrollment()
            except (OSError, ValueError, connection_settings.ConnectionError):
                logger.warning('Could not adopt host relay enrollment; leaving relay eligibility unchanged')
            try:
                connection_runtime.recover_startup()
                config = V2Config.load()  # storage may have been repaired
            except (OSError, ValueError, connection_settings.ConnectionError):
                logger.warning('Could not read connection recovery state during UI startup')
    finally:
        # An optional settings artifact must not disable the recovery worker,
        # heartbeat or auth polling. The worker guards each tick itself.
        try:
            connection_runtime.start()
        finally:
            monitor_ready = remote_access.start_runtime_monitoring(config)
    return monitor_ready


@app.route("/api/control", methods=["POST"])
def control():
    from vibe import runtime
    from vibe.cli import _stop_opencode_server
    from vibe.restart_supervisor import schedule_restart

    payload = request.json or {}
    action = payload.get("action")
    status = runtime.read_status()
    status["last_action"] = action
    if action == "status":
        failure = runtime.service_start_failure()
        if failure and (
            "startup_refusal" in failure
            or failure.get("code") == runtime.SERVICE_START_FAILURE_NATIVE_LEASE_UNSAFE
        ):
            return jsonify({"ok": True, "action": action, "status": _web_runtime_status()})
    if action == "start":
        invoked_at = time.time()
        runtime.ensure_config()
        try:
            service_pid = runtime.start_service()
        except runtime.DesktopRuntimeClaimRefused as refusal:
            # The service running here is another Runtime's: it is left
            # running, and the person is told why nothing started.
            return (
                jsonify({**_runtime_refusal_payload("start", refusal), "action": action, "status": runtime.read_status()}),
                409,
            )
        except RuntimeError:
            failure = runtime.service_start_failure(since=invoked_at, language=_request_ui_language())
            if not failure or (
                "startup_refusal" not in failure
                and failure.get("code") != runtime.SERVICE_START_FAILURE_NATIVE_LEASE_UNSAFE
            ):
                raise
            return jsonify({"ok": False, "action": action, "error": failure["detail"], "status": _web_runtime_status()}), 409
        runtime.write_status("running", "started", service_pid, status.get("ui_pid"))
    elif action == "stop":
        runtime.write_status("stopping", "stopping", status.get("service_pid"), status.get("ui_pid"))
        stopped, error = _stop_runtime_process_or_error(paths.get_runtime_pid_path(), "Vibe service")
        if not stopped:
            runtime.write_status("error", error, status.get("service_pid"), status.get("ui_pid"))
            return jsonify({"ok": False, "action": action, "error": error, "status": runtime.read_status()}), 500
        _stop_opencode_server()
        runtime.write_status("stopped", "stopped", None, status.get("ui_pid"))
    elif action == "restart":
        # Scope defaults to "all" (full restart) so the manual Dashboard /
        # Settings → Service restart buttons keep restarting BOTH processes
        # (a UI host/port change needs the UI server itself to come back up).
        # Only the platform-config flow opts into "service" (keep the Web UI up).
        scope = payload.get("scope") if payload.get("scope") in ("all", "service") else "all"
        # Reject overlapping restarts: a service-only restart leaves the Web UI
        # up, so a user (or another tab) could fire a second restart while the
        # first supervisor is still bouncing the service — two jobs would race
        # on the same pid files + lock. The check + schedule are held under one
        # process lock so two concurrent requests can't both slip through.
        with _RESTART_CONTROL_LOCK:
            if _restart_in_flight():
                return (
                    jsonify(
                        {
                            "ok": False,
                            "action": action,
                            "error": "a restart is already in progress",
                            "code": "restart_in_progress",
                            "status": runtime.read_status(),
                        }
                    ),
                    409,
                )
            refusal = runtime.desktop_provenance_refusal(include_ui=scope != "service")
            if refusal is not None:
                return (
                    jsonify({**_runtime_refusal_payload("restart", refusal), "action": action, "status": runtime.read_status()}),
                    409,
                )
            result = schedule_restart(delay_seconds=0.0, trigger='web-ui', scope=scope)
            if result.get('ok') is False:
                return jsonify(_remote_failure(result)), 503
            runtime.write_status('restarting', 'restarting', status.get('service_pid'), status.get('ui_pid'))
        return jsonify({"ok": True, "action": action, "restart": result, "status": runtime.read_status()})
    return jsonify({"ok": True, "action": action, "status": runtime.read_status()})


# Serializes storage slimming job state and single-flight status cache.
# Lock order invariant: whenever both locks are needed, ALWAYS acquire
# _RESTART_CONTROL_LOCK first and _STORAGE_SLIM_LOCK second.
_STORAGE_SLIM_LOCK = threading.Lock()
_STORAGE_SLIM_CACHE_TTL_SECONDS = 60.0
_STORAGE_ONLINE_MAX_BATCHES = 40
_STORAGE_SLIM_CACHE_GENERATION = 0
_STORAGE_SLIM_CACHE_ENTRY: dict[str, Any] | None = None
_STORAGE_SLIM_SCAN_IN_FLIGHT: dict[str, threading.Event] = {}
_STORAGE_SLIM_ONLINE_DB_KEY: str | None = None
_STORAGE_SLIM_ONLINE_JOB: dict[str, Any] = _default_storage_online_job()
_STORAGE_SLIM_ONLINE_ERROR_META: tuple[str, dict[str, Any]] | None = None
_STORAGE_SLIM_ONLINE_CANCEL_EVENT: threading.Event | None = None
_STORAGE_SLIM_ONLINE_THREAD: threading.Thread | None = None


@app.route("/api/config", methods=["POST"])
async def config_post():
    from vibe import api
    from vibe import internal_client
    from vibe import remote_access

    # The decoded body, not the usual ``request.json or {}``: this route's two
    # validators already require a JSON object — ``editor_config_write_payload``
    # for an Editor, ``api.save_config`` for everyone — and that coercion turns
    # every falsy body (``null``, ``[]``, ``false``, ``0``, ``""``, or none at
    # all) into an empty patch before either of them sees it, so a malformed
    # write saved nothing and answered 200. Passing the value through keeps one
    # property — a config write is an object — instead of an enumeration of the
    # falsy shapes that happen to exist today.
    payload = request.json
    authorization_context = getattr(g, "authorization_context", None)
    # Editors keep their preference-only schema; managers can save ordinary
    # settings. api.save_config protects admission/pairing at the locked writer.
    non_owner_write = (
        authorization_context is not None and not authorization_context.can_manage_instance
    )
    if non_owner_write:
        try:
            payload = api.editor_config_write_payload(payload)
        except ValueError as exc:
            code = api.editor_config_write_error_code(exc)
            return jsonify({"ok": False, "error": {"code": code, "message": code}}), 400
    remote_access_runtime = None
    try:
        (
            config,
            should_reconcile_remote_access,
            should_reconcile_platforms,
            should_reconcile_activity_streaming,
            changed_agent_backends,
        ) = await asyncio.to_thread(
            _save_config_and_runtime_decisions,
            payload,
            user_context=authorization_context,
            direct_origin_writer=_is_direct_loopback_connection(),
        )
    except api.NetworkSettingsForbidden as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403
    except ValueError as exc:
        # Same chokepoint as the allowlist rejection above: a non-owner write
        # answers with a stable code whichever layer refused it, including
        # value validation raised deep inside ``V2Config.from_payload``. Owner
        # saves keep the descriptive message the Settings pages already show.
        if non_owner_write:
            code = api.editor_config_write_error_code(exc)
            return jsonify({"ok": False, "error": {"code": code, "message": code}}), 400
        message = str(exc)
        return jsonify({"ok": False, "error": message, "message": message}), 400
    if should_reconcile_remote_access:
        remote_access_runtime = await asyncio.to_thread(remote_access.reconcile)
    await asyncio.to_thread(_ensure_remote_access_monitoring, config)
    try:
        from vibe import direct_lifecycle

        direct_lifecycle.notify_config_changed(config)
    except Exception:
        logger.debug("Direct lifecycle config handoff failed")
    activity_streaming_runtime = None
    if should_reconcile_activity_streaming:
        try:
            result = await internal_client.invalidate_activity_streaming()
            body = result.get("body") or {}
            hot_reconciled = result.get("status_code") == 200 and bool(body.get("ok"))
            activity_streaming_runtime = {
                "ok": hot_reconciled,
                "hot_reconciled": hot_reconciled,
                "body": body,
            }
        except internal_client.InternalServerUnavailable as exc:
            # The controller's bounded cache remains the degradation path; the
            # persisted setting is still authoritative and self-heals within its TTL.
            activity_streaming_runtime = {
                "ok": False,
                "hot_reconciled": False,
                "error": str(exc),
            }
    platform_runtime = None
    if should_reconcile_platforms:
        try:
            result = await internal_client.reconcile_platforms()
            platform_runtime = {
                "ok": result.get("status_code") == 200 and bool((result.get("body") or {}).get("ok")),
                "hot_reconciled": result.get("status_code") == 200 and bool((result.get("body") or {}).get("ok")),
                "body": result.get("body") or {},
            }
        except internal_client.InternalServerUnavailable as exc:
            platform_runtime = {"ok": False, "hot_reconciled": False, "error": str(exc)}
        if not platform_runtime.get("ok"):
            restart_result = await asyncio.to_thread(_schedule_service_restart_for_config_fallback)
            platform_runtime["restart_scheduled"] = bool(restart_result.get("ok"))
            if restart_result.get("ok"):
                platform_runtime["restart"] = restart_result.get("restart")
            else:
                platform_runtime["restart_error"] = restart_result.get("error")
                platform_runtime["restart_code"] = restart_result.get("code")
    agent_backend_runtime = None
    if changed_agent_backends:
        try:
            result = await internal_client.reconcile_agent_backends(changed_agent_backends)
            body = result.get("body") or {}
            hot_reconciled = result.get("status_code") == 200 and bool(body.get("ok"))
            agent_backend_runtime = {
                "ok": hot_reconciled,
                "hot_reconciled": hot_reconciled,
                "backends": changed_agent_backends,
                "body": body,
            }
        except internal_client.InternalServerUnavailable as exc:
            agent_backend_runtime = {
                "ok": False,
                "hot_reconciled": False,
                "backends": changed_agent_backends,
                "error": str(exc),
            }

        if not agent_backend_runtime.get("ok"):
            from vibe import runtime

            service_running = await asyncio.to_thread(runtime.service_process_running)
            if service_running:
                if platform_runtime and platform_runtime.get("restart_scheduled"):
                    agent_backend_runtime["restart_scheduled"] = True
                    if platform_runtime.get("restart"):
                        agent_backend_runtime["restart"] = platform_runtime["restart"]
                else:
                    restart_result = await asyncio.to_thread(_schedule_service_restart_for_config_fallback)
                    agent_backend_runtime["restart_scheduled"] = bool(restart_result.get("ok"))
                    if restart_result.get("ok"):
                        agent_backend_runtime["restart"] = restart_result.get("restart")
                    else:
                        agent_backend_runtime["restart_error"] = restart_result.get("error")
                        agent_backend_runtime["restart_code"] = restart_result.get("code")
            else:
                agent_backend_runtime["apply_on_next_start"] = True
    if agent_backend_runtime is not None:
        from vibe import api

        for backend in changed_agent_backends:
            api.record_backend_apply_receipt(backend, {
                "ok": bool(agent_backend_runtime.get("hot_reconciled") or agent_backend_runtime.get("apply_on_next_start")),
                "message": agent_backend_runtime.get("restart_error") or agent_backend_runtime.get("error"),
            })
    authorization_context = getattr(g, "authorization_context", None)
    response_payload = _config_api_payload_for_context(config, authorization_context)
    if remote_access_runtime is not None:
        response_payload["remote_access_runtime"] = _remote_status_for_viewer(remote_access_runtime)
    if platform_runtime is not None:
        response_payload["platform_runtime"] = platform_runtime
    if activity_streaming_runtime is not None:
        response_payload["activity_streaming_runtime"] = activity_streaming_runtime
    if agent_backend_runtime is not None:
        response_payload["agent_backend_runtime"] = agent_backend_runtime
    return jsonify(response_payload)


@app.route("/api/remote-access/direct/suspend", methods=["POST"])
def remote_access_direct_suspend():
    """Stop the UI-owned direct path before another process discards its certs."""

    if not _is_cli_direct_suspend_request():
        return jsonify({"ok": False, "error": "direct_suspend_forbidden"}), 403
    from vibe import direct_lifecycle

    token = direct_lifecycle.suspend_for_pairing_change(timeout_seconds=10.0)
    if token is not False:
        return jsonify({"ok": True, "stopped": True, **({"token": token} if isinstance(token, str) else {})})
    return jsonify({"ok": False, "error": "direct_suspend_unavailable"}), 503


@app.route("/api/remote-access/direct/release", methods=["POST"])
def remote_access_direct_release():
    """Undo that stop when the binding change it fenced was refused and nothing changed."""

    if not _is_cli_direct_suspend_request():
        return jsonify({"ok": False, "error": "direct_suspend_forbidden"}), 403
    from vibe import direct_lifecycle

    body = request.json
    token = body.get("token") if isinstance(body, dict) and set(body) == {"token"} else None
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
        return jsonify({"ok": False, "error": "invalid_request"}), 400
    direct_lifecycle.release_pairing_suspension(token)
    return jsonify({"ok": True})


def _remote_status_for_viewer(payload: dict) -> dict:
    """Only managers see the instance opt-in; rendezvous and stream path are separate."""
    context = _request_authorization_context()
    return payload if manages(context) else {k: v for k, v in payload.items() if k != "direct"}


@app.route("/api/remote-access/status", methods=["GET"])
def remote_access_status():
    from vibe import remote_access

    config = _load_remote_access_config()
    client_colo = None
    remote_request = bool(
        config is not None
        and _is_remote_access_request(config)
    )
    if remote_request:
        from vibe import cloudflare_network

        # CF-Ray is diagnostic-only input. It never participates in access
        # control or route recovery, so a locally spoofed value can at most
        # change the caller's own displayed ingress location.
        client_colo = cloudflare_network.parse_cf_ray_colo(request.headers.get("CF-Ray"))
    status_payload = remote_access.status(
        config,
        client_colo=client_colo,
        client_access="remote" if remote_request else "local",
        include_network_path=True,
    )
    if remote_request:
        # Keep host internals (cloudflared PID, absolute binary path/version)
        # local-only. The Remote Access page itself is used across the tunnel,
        # so the projection must still carry the fields that page renders:
        # connector health, saved tunnel controls, quality, and the network
        # path that owns the "Technical details" disclosure.
        status_payload = {
            key: status_payload[key]
            for key in _REMOTE_ACCESS_STATUS_PUBLIC_FIELDS
            if key in status_payload
        }
    authorization_context = getattr(g, "authorization_context", None)
    if authorization_context is not None and authorization_context.can_manage_access_members:
        status_payload["pending_pairing"] = remote_access.pending_pairing_status(config)
    return jsonify(_remote_status_for_viewer(status_payload))


@app.route("/api/direct/rendezvous", methods=["POST"])
def direct_rendezvous():
    """Tell an authenticated remote client how to dial this instance directly.

    Contract: docs/plans/remote-direct-rendezvous.md. The answer is public
    endpoint information bound to the caller's remote session; it is not a
    credential and grants nothing by itself.
    """

    from vibe import direct_rendezvous as rendezvous_state

    config = _load_remote_access_config()
    session = getattr(g, "remote_session_payload", None)
    subject = str((session or {}).get("sub") or "").strip()
    if config is None or not subject:
        # A local or setup-host request has no remote session to bind to and no
        # use for a direct path.
        return jsonify({"ok": False, "error": "remote_session_required"}), 403
    payload = request.json
    if (
        not isinstance(payload, dict)
        or payload.get("version") != rendezvous_state.RENDEZVOUS_VERSION
        or not rendezvous_state.is_endpoint_id(payload.get("client_endpoint_id"))
    ):
        return jsonify({"ok": False, "error": "invalid_request"}), 400

    instance_id = config.remote_access.vibe_cloud.instance_id
    hostname = _remote_access_public_host(config) or ""
    if _effective_normalized_host() != hostname:
        # The direct path serves the managed hostname only. A session on a
        # custom hostname keeps using the tunnel.
        result = rendezvous_state.unavailable(
            instance_id=instance_id,
            hostname=hostname,
            reason="hostname_not_direct",
        )
    else:
        auth = getattr(g, "authorization_context", None)
        identity = getattr(g, "remote_session_identity", None)
        registered_session = None
        session_kind = None
        if identity and identity.get("sub") == subject and identity.get("browser_session_id") and identity.get("_device_binding"):
            from sqlalchemy.exc import SQLAlchemyError
            from storage import device_registry

            registered_session = (identity["_device_binding"], identity["browser_session_id"])
            # The native sign-in and this WebView need not send the same UA.
            # Use the registered session's kind, never a hint in this report.
            try:
                session_kind = device_registry.session_kind(registered_session[0], subject, registered_session[1])
            except (OSError, SQLAlchemyError):
                pass  # Optional diagnostic; don't deny an otherwise valid offer.
        result = rendezvous_state.rendezvous.offer(
            session=registered_session, session_kind=session_kind,
            is_owner=auth is not None and auth.has_role("owner"),
            instance_id=instance_id,
            hostname=hostname,
            subject=subject,
            client_endpoint_id=payload["client_endpoint_id"],
        )
    rendezvous_state.log_listener_faults(payload.get("listener_faults"))
    rendezvous_state.log_leg_faults(payload.get("leg_faults"))
    rendezvous_state.log_path_use(payload.get("path_use"))
    rendezvous_state.log_path_guard(payload.get("path_guard"))
    rendezvous_state.log_public_faults(payload.get("public_faults"))
    rendezvous_state.log_route_fallbacks(payload.get("route_fallbacks"))
    rendezvous_state.log_startup(payload.get("startup"))
    rendezvous_state.log_handovers(payload.get("handovers"))
    rendezvous_state.log_slow_store_removals(payload.get("slow_store_removals_ms"))
    if "returns" in payload:
        try:
            rendezvous_state.log_returns(payload["returns"])
        except Exception:
            pass  # A failed diagnostic must not cost the client its offer.
    if "turn_card" in payload:
        try:
            rendezvous_state.log_turn_card(payload["turn_card"])
        except Exception:
            pass  # A failed diagnostic must not cost the client its offer.
    response = jsonify(result)
    response.headers["Cache-Control"] = "no-store"
    return response


def _desktop_local_response(operation):
    from vibe.desktop_local_instance import LocalInstanceError

    try:
        response = jsonify(operation())
    except LocalInstanceError as exc:
        response = jsonify({"ok": False, "error": exc.code})
        response.status_code = exc.status
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/desktop/local-instance", methods=["GET"])
def desktop_local_instance_get():
    from vibe import desktop_local_instance

    if not _is_direct_loopback_connection():
        return jsonify({"ok": False, "error": "direct_loopback_required"}), 403
    return _desktop_local_response(desktop_local_instance.describe)


@app.route("/api/desktop/local-instance/prepare", methods=["POST"])
def desktop_local_instance_prepare():
    from vibe import desktop_local_instance

    if not _is_direct_loopback_connection() or not _same_origin(
        _request_origin(request.headers.get("Origin")) or "", request.host_url.rstrip("/")
    ):
        return jsonify({"ok": False, "error": "direct_loopback_required"}), 403
    payload = request.json
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "invalid_request"}), 400
    return _desktop_local_response(lambda: desktop_local_instance.prepare(
        payload.get("account_id"), payload.get("expected_binding_revision"),
    ))


# This versioned POST is made by the native local jar, not by a browser. No
# forwarded/represented identity headers (even unfamiliar ones) are part of its protocol.
_DESKTOP_ADMISSION_HEADERS = frozenset({
    "host", "origin", "cookie", "x-vibe-csrf-token", "content-type", "content-length",
    "accept", "accept-encoding", "user-agent", "connection",
})


@app.post(desktop_claim_admission.ADMISSION_ROUTE, include_in_schema=False)
async def desktop_claim_acknowledge(starlette_request: FastAPIRequest):
    async def handler():
        headers = starlette_request.headers
        origin = headers.get("origin")
        peer = _request_peer_address()
        auth = _request_authorization_context()
        if (auth is None or not auth.is_instance_owner or auth.is_remote
                or _is_mutation_guard_exempt() or _is_direct_ingress_request() or not _is_direct_loopback_connection()
                or peer is None or not peer.is_loopback or request.query_string
                or starlette_request.scope["scheme"] != "http" or not desktop_claim_admission.literal_origin(origin)
                or origin != "http://" + request.host or not set(headers).issubset(_DESKTOP_ADMISSION_HEADERS)
                or len(headers.raw) != len(set(headers))
                or headers.get("cookie") != f"{CSRF_COOKIE_NAME}={headers.get(CSRF_HEADER_NAME, '')}"):
            return Response(status_code=403)
        # The shared mutation hook has already required the matching CSRF header and cookie.
        if (headers.get("content-type") != "application/json"
                or not re.fullmatch(r"[1-9][0-9]{0,2}", headers.get("content-length", ""))
                or int(headers["content-length"]) > 256):
            return Response(status_code=400)
        body = bytearray()
        async for chunk in starlette_request.stream():
            if len(body) + len(chunk) > 256:
                return Response(status_code=400)
            body.extend(chunk)
        if len(body) != int(headers["content-length"]):
            return Response(status_code=400)
        try:
            pairs = json.loads(body, object_pairs_hook=tuple)
        except (ValueError, RecursionError):
            return Response(status_code=400)
        if not isinstance(pairs, tuple) or len(pairs) != 1 or pairs[0][0] != "challenge":
            return Response(status_code=400)
        admitted = await asyncio.to_thread(desktop_claim_admission.acknowledge, origin, pairs[0][1])
        if not admitted:
            return Response(status_code=409)
        # The page of this Avibe offers the choices of a login. Older Desktop shells overlook the header.
        return Response(status_code=204, headers={"X-Avibe-Page-Choices": "1"})

    return await app.dispatch_native_request(starlette_request, handler, parse_json=False)


def _direct_rebind_denial():
    from vibe.authorization import current_invocation_authority

    if _is_direct_ingress_request() or not _is_direct_loopback_connection():
        return "direct_loopback_required"
    if (getattr(_request_authorization_context(), "is_remote", False) or current_invocation_authority() is not None
            or "X-Avibe-Delegated-Caller" in request.headers):
        return "local_operator_required"
    return None


def _claim_route(operation, *, constrained=False):
    from vibe.desktop_local_instance import LocalInstanceError
    from vibe.personal_claim_client import ClaimError
    from vibe.personal_claims import rebind_claims, redirect_claims

    if constrained:
        reason = _direct_rebind_denial()
        if reason:
            return jsonify({"state": "error", "code": reason}), 403
        if request.method == "POST":
            if request.headers.get("Origin") != request.host_url.rstrip("/"):
                return jsonify({"state": "error", "code": "invalid_origin"}), 403
            if request.headers.get("Content-Type", "").partition(";")[0].strip().lower() != "application/json":
                return jsonify({"state": "error", "code": "invalid_request"}), 400
            cookie, token = request.cookies.get(CSRF_COOKIE_NAME, ""), request.headers.get(CSRF_HEADER_NAME, "")
            if not token or not token.isascii() or not cookie.isascii() or not hmac.compare_digest(token, cookie):
                return jsonify({"state": "error", "code": "invalid_csrf"}), 403
    denied = _access_administration_forbidden()
    if denied is not None:
        return denied
    try:
        return operation(rebind_claims if constrained else redirect_claims)
    except LocalInstanceError as exc:
        return jsonify({"state": "error", "code": exc.code}), exc.status
    except ClaimError as exc:
        status = {"invalid_request": 400, "invalid_return": 403, "claim_unavailable": 404,
                  "rate_limited": 429, "control_plane_unreachable": 503}.get(exc.code, 409)
        body = {"state": "error", "code": exc.code}
        if exc.code == "claim_in_progress" and exc.claim_id:
            body.update(claim_id=exc.claim_id, expires_at=exc.expires_at)
        if exc.retry_after:
            body["retry_after_seconds"] = exc.retry_after
        response = jsonify(body)
        if exc.retry_after:
            response.headers["Retry-After"] = str(exc.retry_after)
        return response, status


@app.route("/api/remote-access/claims", methods=["POST"])
def personal_claim_start():
    return _start_redirect_claim(constrained=False)


@app.route("/api/remote-access/rebind", methods=["GET"])
def rebind_status():
    return _claim_route(lambda service: jsonify(service.overview()), constrained=True)


@app.route("/api/remote-access/rebind/sign-in", methods=["POST"])
def sign_in_again_start():
    """A damaged binding gets its Avibe back: a link to avibe.bot, opened by the person at this computer."""
    from vibe.personal_claim_client import ClaimError
    from vibe.personal_claims import sign_in_claims

    def start(_service):
        if not isinstance(request.json, dict) or set(request.json) - {"locale"}:
            raise ClaimError("invalid_request")
        return jsonify(sign_in_claims.start(request.json.get("locale", "en"), on_bound=_on_claim_bound)), 201

    return _claim_route(start, constrained=True)


@app.route("/api/remote-access/rebind/sign-in/<claim_id>", methods=["GET"])
def sign_in_again_state(claim_id):
    from vibe.personal_claims import sign_in_claims

    return _claim_route(lambda _service: jsonify(sign_in_claims.state(claim_id)), constrained=True)


@app.route("/api/remote-access/rebind/sign-in/<claim_id>/cancel", methods=["POST"])
def sign_in_again_cancel(claim_id):
    from vibe.personal_claims import sign_in_claims

    return _claim_route(lambda _service: jsonify(sign_in_claims.cancel(claim_id)), constrained=True)


@app.route("/api/remote-access/rebind/claims", methods=["POST"])
def rebind_claim_start():
    return _start_redirect_claim(constrained=True)


def _start_redirect_claim(*, constrained):
    from vibe.personal_claim_client import ClaimError

    def start(service):
        origin = request.host_url.rstrip("/")
        if request.headers.get("Origin") != origin:
            raise ClaimError("invalid_request")
        if not isinstance(request.json, dict) or set(request.json) - {"locale"}:
            raise ClaimError("invalid_request")
        # Loopback or an admitted private setup host; any forwarding (proxy, tunnel) needs link mode.
        admitted = _is_local_request(_load_remote_access_config()) and not _has_forwarded_metadata()
        body, nonce = service.start(origin, request.json.get("locale", "en"), admitted_owner=admitted,
                                    on_bound=_on_claim_bound if constrained else service_claim_binding.current())
        response = jsonify(body)
        response.set_cookie("avibe_rebind_browser" if constrained else "avibe_claim_browser", nonce,
                            httponly=True, samesite="lax", path="/remote/claim/callback",
                            expires=datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00")))
        if constrained:
            from vibe.personal_claims import reset_browser_token
            response.set_cookie('avibe_rebind_initiator', reset_browser_token(nonce), httponly=True, samesite='strict',
                                path='/api/remote-access/rebind/claims/' + body['claim_id'] + '/reset',
                                secure=request.is_secure,
                                expires=datetime.fromisoformat(body['expires_at'].replace('Z', '+00:00')))
        return response, 201

    return _claim_route(start, constrained=constrained)


@app.route("/api/remote-access/claims/<claim_id>", methods=["GET"])
def personal_claim_state(claim_id):
    return _claim_route(lambda service: jsonify(service.state(claim_id)))


@app.route("/api/remote-access/rebind/claims/<claim_id>", methods=["GET"])
def rebind_claim_state(claim_id):
    return _claim_route(lambda service: jsonify(service.state(claim_id)), constrained=True)


@app.route('/api/remote-access/rebind/claims/<claim_id>/reset/preview', methods=['POST'])
def rebind_reset_preview(claim_id):
    return _rebind_reset_route(claim_id, preview=True)


@app.route('/api/remote-access/rebind/claims/<claim_id>/reset', methods=['POST'])
def rebind_reset_confirm(claim_id):
    return _rebind_reset_route(claim_id, preview=False)


@app.route('/api/remote-access/rebind/claims/<claim_id>/reset/unbind/preview', methods=['POST'])
def rebind_unbind_preview(claim_id):
    return _rebind_reset_route(claim_id, preview=True, action='unbind')


@app.route('/api/remote-access/rebind/claims/<claim_id>/reset/unbind', methods=['POST'])
def rebind_unbind_confirm(claim_id):
    return _rebind_reset_route(claim_id, preview=False, action='unbind')


@app.route('/api/remote-access/rebind/claims/<claim_id>/reset/local-after-refusal/preview', methods=['POST'])
def rebind_local_refusal_preview(claim_id):
    return _rebind_reset_route(claim_id, preview=True, action='local_after_refusal')


@app.route('/api/remote-access/rebind/claims/<claim_id>/reset/local-after-refusal', methods=['POST'])
def rebind_local_refusal_confirm(claim_id):
    return _rebind_reset_route(claim_id, preview=False, action='local_after_refusal')


def _rebind_reset_route(claim_id, *, preview, action='legacy'):
    from vibe.personal_claim_client import ClaimError

    def reset(service):
        body = request.json
        if (not isinstance(body, dict) or (body != {} if preview else
                set(body) != {'confirmation_id'} or not isinstance(body['confirmation_id'], str) or not body['confirmation_id'])):
            raise ClaimError('invalid_request')
        tokens = [value for line in request.headers.getlist('cookie') for item in line.split(';')
                  for name, _, value in [item.strip().partition('=')] if name == 'avibe_rebind_initiator']
        if len(tokens) != 1:
            raise ClaimError('reset_not_eligible')
        result = service.reset_request(claim_id, request.host_url.rstrip('/'), tokens[0], action=action,
                                       confirmation=body.get('confirmation_id'))
        return jsonify(result), 202 if result.get('state') in ('unbinding', 'resetting') else 200

    return _claim_route(reset, constrained=True)


@app.route("/api/remote-access/rebind/claims/<claim_id>/cancel", methods=["POST"])
def rebind_claim_cancel(claim_id):
    return _cancel_redirect_claim(claim_id, constrained=True)


@app.route("/api/remote-access/claims/<claim_id>/cancel", methods=["POST"])
def personal_claim_cancel(claim_id):
    return _cancel_redirect_claim(claim_id, constrained=False)


def _cancel_redirect_claim(claim_id, *, constrained):
    from vibe.personal_claim_client import ClaimError

    def cancel(service):
        if request.headers.get("Origin") != request.host_url.rstrip("/") or request.json != {}:
            raise ClaimError("invalid_request")
        return jsonify(service.cancel(claim_id))

    return _claim_route(cancel, constrained=constrained)


@app.route("/remote/claim/callback", methods=["GET"])
def personal_claim_callback():
    from vibe.personal_claim_client import ClaimError

    from vibe.personal_claims import callback_service

    def callback(_service):
        fields = list(request.args.multi_items())
        cookies = [(name, value) for line in request.headers.getlist("cookie")
                   for item in line.split(";") for name, _, value in [item.strip().partition("=")]]
        try:
            ids = [value for name, value in fields if name == "claim_id"]
            if len(ids) != 1:
                raise ClaimError("invalid_return")
            service = callback_service(ids[0])
            cookie_name = service.callback_fields(
                ids[0], fields, cookies, request.host_url.rstrip("/"), direct=_direct_rebind_denial() is None,
            )
        except ClaimError as exc:
            # Never echo browser inputs or clear the real initiator's nonce on a bad navigation.
            code = "claim_unavailable" if exc.code == "claim_unavailable" else "invalid_return"
            response = redirect("/settings/remote-access?claim_error=" + code, code=303)
        else:
            response = redirect("/settings/remote-access", code=303)
            response.delete_cookie(cookie_name, path="/remote/claim/callback")
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    return _claim_route(callback)


@app.route("/api/remote-access/vibe-cloud/pair", methods=["POST"])
def remote_access_vibe_cloud_pair():
    from vibe import remote_access

    authorization_context = getattr(g, "authorization_context", None)
    if authorization_context is None or not authorization_context.can_manage_access_members:
        return jsonify({"ok": False, "error": "instance_access_forbidden"}), 403
    payload = request.json or {}
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "invalid_request"}), 400
    local_pair = not _is_direct_ingress_request() and _is_direct_loopback_connection()
    desktop = {}
    if "desktop_enrollment" in payload:
        if not local_pair or not _same_origin(
            _request_origin(request.headers.get("Origin")) or "", request.host_url.rstrip("/")
        ):
            return jsonify({"ok": False, "error": "direct_loopback_required"}), 403
        if not isinstance(payload["desktop_enrollment"], dict):
            return jsonify({"ok": False, "error": "invalid_request"}), 400
        if any(
            key in payload and not isinstance(payload[key], str)
            for key in ("pairing_key", "backend_url", "device_name")
        ):
            return jsonify({"ok": False, "error": "invalid_request"}), 400
        desktop["desktop_enrollment"] = payload["desktop_enrollment"]
    elif not local_pair:
        from vibe import desktop_local_instance as local
        try:
            if remote_access._bound_http_pair_forbidden(local._config(), local._pending()):
                return jsonify({"ok": False, "error": "local_operator_required"}), 403
        except (OSError, local.LocalInstanceError):
            return jsonify({"ok": False, "error": "pairing_recovery_unavailable"}), 503
        # Check again under the writer lock, before any one-time redeem or keyless replay.
        desktop["unbound_only"] = True
    result = remote_access.pair(
        payload.get("pairing_key", ""),
        payload.get("backend_url", "https://avibe.bot"),
        payload.get("device_name", "avibe"),
        **desktop,
    )
    if result.get("ok"):
        # A keyless local Resume can finish a sealed rebind after its claim worker
        # stopped. Only the protected pairing result can identify this transition.
        if result.get("binding_disposition") in ("existing", "new"):
            _on_claim_bound()
        else:
            _ensure_remote_access_monitoring()
    response = jsonify(result)
    response.headers["Cache-Control"] = "no-store"
    if result.get("error") == "local_operator_required":
        return response, 403
    conflict = result.get("error") in {"local_binding_changed", "local_instance_conflict"}
    return response, 200 if result.get("ok") else (409 if conflict else 400)


@app.route("/api/remote-access/start", methods=["POST"])
def remote_access_start():
    from vibe import remote_access

    result = remote_access.start()
    if result.get('status') == 503:
        return jsonify(_remote_failure(_remote_status_for_viewer(result))), 503
    if result.get("ok"):
        _ensure_remote_access_monitoring()
    return jsonify(_remote_status_for_viewer(result)), 200 if result.get("ok") else 400


@app.route("/api/remote-access/stop", methods=["POST"])
def remote_access_stop():
    from vibe import remote_access

    result = remote_access.stop()
    return jsonify(_remote_status_for_viewer(result)), 200 if result.get("ok") else 400


@app.route("/api/remote-access/optimize-route", methods=["POST"])
def remote_access_optimize_route():
    from vibe import remote_access

    result = remote_access.optimize_route()
    return jsonify(_remote_status_for_viewer(result)), 202 if result.get("ok") else 409


@app.route("/api/remote-access/network-interfaces", methods=["GET"])
def remote_access_network_interfaces():
    from vibe import remote_access

    return jsonify(remote_access.network_interfaces())


@app.route("/api/remote-access/settings", methods=["POST"])
async def remote_access_settings():
    from vibe import remote_access

    payload = request.json or {}
    result = _remote_status_for_viewer(await asyncio.to_thread(remote_access.apply_settings, payload))
    if result.get("ok"):
        await asyncio.to_thread(_ensure_remote_access_monitoring)
        return jsonify(result)
    status_code = 400 if result.get("error") == "remote_access_settings_invalid" else 409
    return jsonify(result), status_code


@app.route("/api/remote-access/diagnostics", methods=["POST"])
async def remote_access_diagnostics():
    from vibe import remote_access

    payload = request.json or {}
    if payload:
        if payload != {"operation": "snapshot"}:
            return jsonify({"ok": False, "error": "remote_access_diagnostics_invalid"}), 400
        # Existing Member/Owner + auth/CSRF admission; no probes, config write,
        # public status projection, or request-facing lifecycle controls.
        return jsonify({"ok": True, "request_counts": _request_counters.snapshot(enabled=_request_counting_enabled())})

    try:
        result = await asyncio.to_thread(remote_access.connectivity_diagnostics)
    except Exception as exc:
        logger.warning("Tunnel connectivity diagnostics failed", exc_info=True)
        result = {
            "ok": False,
            "error": "remote_access_diagnostics_failed",
            "detail": str(exc),
        }
    return jsonify(result), 200 if result.get("ok") else 409


@app.route("/auth/login", methods=["GET"])
def remote_access_login():
    from vibe import remote_access

    config = _load_remote_access_config()
    if config is None or not _is_remote_access_request(config):
        return jsonify({"error": "remote_access_not_enabled"}), 400
    cloud, custody = resolve_remote_access(config)
    if custody.error:
        return jsonify(_remote_failure({'error': custody.error})), 503
    if not cloud.enabled:
        return jsonify({"error": "remote_access_disabled"}), 503
    if not cloud.session_secret:
        return jsonify({"error": "remote_access_session_secret_missing"}), 503

    next_target = _safe_remote_redirect_target(request.args.get("next"))
    identity = remote_access.parse_session_identity(
        config,
        request.cookies.get(remote_access.SESSION_COOKIE_NAME),
        allow_revoked=True,
    )
    if identity is not None:
        resolution = remote_access.resolve_current_authorization(
            config,
            identity,
            refresh_revoked=True,
        )
        if resolution.state == "revoked":
            return jsonify({"error": "remote_access_revoked"}), 403
        if resolution.state == "unavailable":
            return jsonify({"error": "remote_access_authorization_unavailable"}), 503
    else:
        resolution = None
    if resolution is not None and resolution.current:
        return redirect(next_target)
    if _auth_rate_limited():
        return _auth_rate_limit_response()
    return _redirect_to_vibe_cloud_login(config, next_target=next_target)


@app.route("/auth/callback", methods=["GET"])
def remote_access_auth_callback():
    from storage.device_account_signout import AccountSessionSignedOut, AccountSignInEnded
    from vibe import remote_access

    callback_started = int(time.time())
    config = _load_remote_access_config()
    if config is None or not _is_remote_access_request(config):
        return jsonify({"error": "remote_access_not_enabled"}), 400
    cloud, custody = resolve_remote_access(config)
    if custody.error:
        return jsonify(_remote_failure({'error': custody.error})), 503
    if not cloud.enabled:
        return jsonify({"error": "remote_access_disabled"}), 400
    if not cloud.session_secret:
        return jsonify({'error': 'remote_access_session_secret_missing'}), 503
    # Unauthenticated endpoint: bound floods before any store lookup / logging.
    if _auth_rate_limited():
        return _auth_rate_limit_response()
    url_state_token = _oauth_callback_arg("state")
    cookie_state = _read_oauth_cookie(cloud.signing_secret, request.cookies.get(REMOTE_OAUTH_COOKIE_NAME))
    url_state = _read_oauth_state(cloud.signing_secret, url_state_token)
    # Single-use: consume any server-side handshake for this verified state id, even
    # when we ultimately use the cookie, so the store stays clean.
    store_record = remote_access.pop_oauth_handshake(url_state.get("r")) if url_state else None

    # Prefer the cookie when it matches the URL state (strong per-browser binding,
    # the normal-browser path). Fall back to the server-side handshake when the
    # cookie is missing or carries a different state — the iOS standalone PWA case,
    # where the authorize step runs in a separate in-app-browser context and the
    # cookie desyncs from the state the user actually approved.
    if cookie_state and cookie_state.get("state") == url_state_token:
        code_verifier = cookie_state["code_verifier"]
        handshake_nonce = cookie_state.get("nonce")
        next_target = cookie_state.get("next")
        redirect_uri = str(cookie_state.get("redirect_uri") or cloud.redirect_uri)
    elif store_record is not None and _oauth_store_record_device_bound(cloud.signing_secret, store_record):
        # Store-fallback for the iOS standalone PWA case, where the handshake cookie's
        # state desyncs (authorize ran in a separate in-app-browser context). Gated on
        # the stable device cookie matching the handshake record, which proves this is
        # the same browser that started the flow — so a bare code+state callback URL
        # can't be replayed in another browser (closes login-CSRF). The PWA carries the
        # device cookie unchanged across the excursion, so recovery still succeeds.
        logger.debug("oauth callback recovered via server-side handshake (device-bound, desynced cookie context)")
        code_verifier = store_record["code_verifier"]
        handshake_nonce = store_record.get("nonce")
        next_target = store_record.get("next")
        redirect_uri = str(store_record.get("redirect_uri") or cloud.redirect_uri)
    else:
        # Neither the cookie nor the server-side store yielded the handshake.
        # Rate-limited: this branch is unauthenticated-reachable.
        _log_oauth_diag(
            "state_check_failed",
            "oauth state check failed: cookie_parsed=%s cookie_state_rid=%s url_state_rid=%s url_state_valid=%s",
            cookie_state is not None,
            _peek_oauth_state_rid(cookie_state.get("state")) if cookie_state else None,
            _peek_oauth_state_rid(url_state_token),
            url_state is not None,
        )
        retry_response = _restart_vibe_cloud_login_from_state(config, url_state_token)
        if retry_response is not None:
            return retry_response
        # Auto-retry exhausted (or the state is undecodable): show the re-login page,
        # recovering the original destination from the signed state when possible.
        next_target = url_state.get("next") if url_state else "/"
        return _oauth_callback_error_response("invalid_oauth_state", next_target=next_target)
    try:
        result = remote_access.exchange_oauth_code(
            config,
            _oauth_callback_arg("code") or "",
            code_verifier,
            redirect_uri=redirect_uri,
        )
        claims = result["claims"]
        session_claims = result.get("session_claims")
        if not isinstance(session_claims, dict):
            raise remote_access.OAuthCodeExchangeError("invalid_session_claims")
    except Exception as exc:
        # Unauthenticated-reachable (valid handshake + bad code), so rate-limited.
        _log_oauth_callback_failure("code_exchange", exc)
        error, diagnostics = _oauth_exchange_error_diagnostics(exc)
        return _oauth_callback_error_response(error, next_target=next_target, diagnostics=diagnostics)
    if claims.get("nonce") != handshake_nonce:
        return _oauth_callback_error_response("invalid_oauth_nonce", next_target=next_target)
    from vibe.account_session_revoke import verified_reference
    try:
        session_cookie = remote_access.make_session_cookie(
            config,
            str(claims.get("email", "")),
            str(claims.get("sub", "")),
            session_claims=session_claims,
            device_headers=request.headers,
            account_session_ref=verified_reference(claims),
            account_enroll_before=callback_started + remote_access.OAUTH_HANDSHAKE_TTL_SECONDS,
            # The session this browser already holds, proved only by its own cookie on this request.
            previous=remote_access.same_browser_session(
                config, request.cookies.get(remote_access.SESSION_COOKIE_NAME), str(claims.get("sub", ""))),
            # The signed-out session this browser's own cookie names: an owner sign-out to finish.
            owner_signed_out=remote_access.signed_out_session(
                config, request.cookies.get(remote_access.SESSION_COOKIE_NAME)),
        )
    except AccountSignInEnded:
        # Committed here: avibe.bot's sign-out of this account session is queued (the worker may
        # not have sent it yet, or will not for a refused pairing). The old cookie goes too.
        response = _oauth_callback_error_response('account_session_signed_out', next_target=next_target, status=403)
        response.delete_cookie(remote_access.SESSION_COOKIE_NAME, path="/", secure=True, httponly=True, samesite="Lax")
        return response
    except AccountSessionSignedOut:
        return _oauth_callback_error_response('account_session_signed_out', next_target=next_target, status=403)
    except Exception as exc:
        _log_oauth_callback_failure("session_cookie", exc)
        error, diagnostics = _oauth_exchange_error_diagnostics(exc)
        return _oauth_callback_error_response(error, next_target=next_target, diagnostics=diagnostics)
    response = Response(status=302)
    response.headers["Location"] = _safe_remote_redirect_target(next_target)
    response.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        session_cookie,
        httponly=True,
        secure=True,
        samesite="Lax",
        path="/",
        max_age=remote_access.session_cookie_max_age(session_cookie),
    )
    response.delete_cookie(REMOTE_OAUTH_COOKIE_NAME, path="/", secure=True, samesite="Lax")
    _observe_device_proof(response, config, session_cookie=session_cookie)
    return response


def _remote_author_id(subject: Any) -> str | None:
    """The principal ``_trusted_browser_author_key`` writes a Cloud subject's rows as."""

    subject = str(subject or "").strip()
    return f"remote:{subject}" if subject else None


def _device_viewer():
    """Only authenticated remote subjects and direct loopback may administer devices."""
    from vibe import remote_access

    context = _request_authorization_context()
    identity = getattr(g, 'remote_session_identity', None)
    if context and context.is_remote and identity and context.subject == identity['sub']:
        return (identity['_device_binding'], context.subject, context.is_instance_owner, identity['browser_session_id'])
    if context and context.is_instance_owner and _is_direct_loopback_connection():
        config = _load_remote_access_config()
        paired = config and config.remote_access.vibe_cloud.is_runtime_paired()
        return (remote_access.device_binding(config) if paired else '', None, True, None)
    return None


def _device_issuer_scope(viewer):
    from vibe.account_session_revoke import pairing_epoch
    from vibe.remote_access import device_binding
    binding, _, _, caller = viewer
    config = _load_remote_access_config()
    if config and (binding == device_binding(config) or (not binding and not caller)):
        return pairing_epoch(config)
    return None


def _device_owner_scope(viewer):
    config = _load_remote_access_config()
    if not config or not viewer[0]:
        return None,None
    instance = config.remote_access.vibe_cloud.instance_id
    if not viewer[2]:
        return instance,None
    context = _request_authorization_context()
    if viewer[3]:
        return instance,context.email.casefold() if context.email and context.instance_id==instance else None
    from vibe import permissions
    try:
        answer = permissions.get_current_permissions(config)
        if answer.source == 'live' and answer.projection['instance']['id']==instance:
            return instance,(answer.projection['access']['owner'].get('email') or '').casefold() or None
    except permissions.PermissionsError:
        pass
    return instance,None


# What the owner's Health data was read for is shown on an issuer answer no older than this.
_DEVICE_READ_OWNER_RECENT_SECONDS = 180


def _device_read_owner(config, instance, session, *, allow_cold_lookup=True):
    """The instance's owner for a read, and whether the issuer named it recently. No call for a caller.

    The owner is the one the issuer last named. A signed-in reader gets it only when it is that
    owner. With nothing remembered yet, the owner's own session (owner by ownership, not by a
    granted role) names itself; at this computer, where nobody is signed in, the issuer is asked
    that once and the answer kept.
    """
    from core.handlers.mobile_health import context_is_owner, live_owner, remembered_owner
    from core.mobile_health_contract import MobileError

    try:
        owner, age = remembered_owner(config)
    except MobileError:
        owner, age = None, float('inf')
    if session is None:
        if owner is None and not allow_cold_lookup:
            return {}, False
        if owner is None:
            try:
                owner, age = live_owner(config), 0
            except MobileError:
                return {}, False
        return owner, age <= _DEVICE_READ_OWNER_RECENT_SECONDS
    if owner is not None:
        return (owner, age <= _DEVICE_READ_OWNER_RECENT_SECONDS) if context_is_owner(session, owner) else ({}, False)
    if session.instance_access_source == 'owner' and session.subject and session.instance_id == instance:
        return {'id': instance, 'name': instance, 'owner': (session.email or '').casefold(), 'owner_subject': session.subject}, False
    return {}, False


def _device_read_scope(viewer):
    """What a Devices read works from: the owner scope, the Health link's owner, the history bit,
    and the owner under whom Health reads may be listed.

    All of it comes from the session that was admitted and from what this instance remembers. A
    read asks the issuer nothing about the caller and writes nothing; a grant withdrawn a moment
    ago is caught by the session's ordinary check, as it is for conversations and files. Changes
    and Health data keep their own proof (`_device_health_access`, `_device_health_identity`).
    What the owner's Health data was read for is listed only on a recent issuer answer.
    """
    from core.mobile_health_authority import require_health_authority
    from core.mobile_health_contract import MobileError
    from storage.mobile_store import has_health_history, mobile_store_path
    from vibe.authorization import current_invocation_authority
    from vibe.binding_admission import reset_in_progress

    remote = bool(viewer[3])
    if not remote and reset_in_progress():
        return (None, None), {}, {}, {}
    context = _request_authorization_context()
    config = _load_remote_access_config()
    instance = config.remote_access.vibe_cloud.instance_id if config and viewer[0] else None
    owner, recent = (_device_read_owner(config, instance, context if remote else None,
                                        allow_cold_lookup=not device_channel_release.SHIPS_V1)
                     if instance and viewer[2] else ({}, False))
    if remote:
        email = context.email.casefold() if viewer[2] and context.email and context.instance_id == instance else None
    else:
        email = owner.get('owner') or None
    fields = {}
    if (context and context.can_read_instance and current_invocation_authority() is None
            and 'X-Avibe-Delegated-Caller' not in request.headers and 'X-Vibe-Delegated-Change' not in request.headers
            and (remote or _is_direct_loopback_connection())):
        try:
            require_health_authority(context)
            # A switched read resolves history inside the admitted registry snapshot.
            fields = {'health_history': None if device_channel_release.SHIPS_V1 else has_health_history()}
        except MobileError:
            pass
    # Without Health admission, or without a Health store, the list names no Health link. (The
    # device channel keeps its store elsewhere and decides that itself.)
    identity = owner if fields and owner and (device_channel_release.SHIPS_V1 or mobile_store_path().exists()) else {}
    return ((instance, email) if instance else (None, None)), identity, fields, identity if recent else {}


def _beside(function, *args):
    """Start one issuer round trip beside another. Returns the call that joins it.

    The answer belongs to the request that started it and is never kept past it; a request that
    ends first leaves the lookup to finish unread.
    """
    import contextvars
    from concurrent.futures import Future

    future = Future()

    def run():
        try:
            future.set_result(function(*args))
        except BaseException as exc:  # handed to the joiner, as the inline call would have raised it
            future.set_exception(exc)

    threading.Thread(target=contextvars.copy_context().run, args=(run,), name='devices-issuer', daemon=True).start()
    return future.result


@contextmanager
def _device_health_access(viewer, *, clearing=False):
    """Prove direct human instance access before private I/O; fence logout and re-pair."""
    from vibe.system_secrets import remote_config_lock as config_file_lock
    from core.handlers.mobile_health import context_is_owner, live_owner
    from core.mobile_health_contract import MobileError
    from storage.db import get_cached_sqlite_engine
    from storage.device_functions import DeviceError, live_caller
    from storage.remote_access_authorization_service import current_instance_binding_generation
    from vibe.account_session_revoke import pairing_epoch
    from vibe import remote_access
    from vibe.authorization import context_from_session_payload, current_invocation_authority
    from vibe.binding_admission import reset_in_progress

    context = _request_authorization_context()
    denied = DeviceError('device_access_forbidden', 403)
    if (not viewer or not context or not context.can_read_instance
            or current_invocation_authority() is not None or 'X-Avibe-Delegated-Caller' in request.headers
            or 'X-Vibe-Delegated-Change' in request.headers):
        raise denied
    binding, subject, _, sid = viewer
    if not context.is_remote:
        if sid or not _is_direct_loopback_connection() or reset_in_progress():
            raise denied
        if clearing:
            with config_file_lock():
                if reset_in_progress() or _device_viewer() != viewer:
                    raise denied
                yield context, None, None
        else:
            yield context, None, None
        return
    browser = getattr(g, 'remote_session_identity', None)
    if not browser or not sid or not binding or not subject or context.subject != subject:
        raise denied

    def fence(config):
        epoch = pairing_epoch(config)
        if (not epoch or not config.remote_access.vibe_cloud.enabled or reset_in_progress()
                or remote_access.device_binding(config) != binding
                or context.instance_id != config.remote_access.vibe_cloud.instance_id):
            return None
        return epoch, current_instance_binding_generation(ensure=False)

    engine = get_cached_sqlite_engine(synchronous_full=clearing)
    config = _load_remote_access_config()
    before = fence(config)
    if before is None:
        raise denied
    with engine.connect() as conn:
        live_caller(conn, viewer, int(time.time()))
    # Both answers come from the issuer on this request. The owner projection is asked beside the
    # caller's own proof instead of after it, for a caller who came in as the owner; it is read
    # below only once that proof has admitted an owner.
    owner_lookup = (_beside(live_owner, config)
                    if not clearing and viewer[2] and context.instance_access_source == 'owner' else None)
    answer = remote_access.resolve_current_authorization(config, browser, require_live=True)
    if answer.state == 'revoked':
        raise DeviceError('remote_access_revoked', 403)
    if answer.state == 'invalid_identity' or answer.reason == 'instance_binding_changed':
        raise DeviceError('remote_access_authorization_changed', 403)
    if not answer.current:
        raise denied
    live = context_from_session_payload(answer.payload)
    if not live.can_read_instance or live.subject != subject or live.instance_id != context.instance_id:
        raise denied

    # Only the catalog's existing detailed Health rows need a separately verified owner.
    # An unavailable owner projection cannot veto the history bit or full erasure.
    identity = {}
    if owner_lookup is not None and live.is_instance_owner and live.instance_access_source == 'owner':
        try:
            candidate = owner_lookup()
            if candidate.get('owner_subject') and context_is_owner(live, candidate):
                identity = candidate
        except MobileError:
            pass
    # Lock order matches binding publication, session sign-out and enrollment migration:
    # config -> shared registry -> private store. No cloud lookup under either lock.
    with config_file_lock(), engine.begin() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        locked_config = _load_remote_access_config()
        after = fence(locked_config)
        if not after or after[0] != before[0]:
            raise DeviceError('remote_access_authorization_changed', 403)
        now = int(time.time())
        live_caller(conn, viewer, now)
        if not remote_access.live_authorization_is_current(locked_config, answer.payload, now=now):
            raise DeviceError('remote_access_authorization_changed', 403)
        if after != before:
            # A legacy installation can discover its first durable kind during this very lookup.
            # Its still-authorized ordinary list survives; no Health operation spans generations.
            if before[1] == 0 and not (viewer[2] and not live.is_instance_owner):
                raise denied
            raise DeviceError('remote_access_authorization_changed', 403)
        yield live, conn, identity


@contextmanager
def _paired_device_read(viewer):
    """Bind a general Devices read to its admitted caller; never refresh a grant here."""
    from vibe.system_secrets import remote_config_lock as config_file_lock
    from core.handlers.devices import _preflight_read
    from storage.device_functions import DeviceError, live_caller
    from vibe.authorization import current_invocation_authority
    from vibe.binding_admission import reset_in_progress
    from vibe.remote_access import device_binding

    context = _request_authorization_context()
    denied = DeviceError('device_access_forbidden', 403)
    if (not context or not context.can_read_instance or current_invocation_authority() is not None
            or 'X-Avibe-Delegated-Caller' in request.headers or 'X-Vibe-Delegated-Change' in request.headers):
        raise denied
    with config_file_lock(), _preflight_read() as conn:
        config = _load_remote_access_config()
        if (not config or reset_in_progress() or _device_viewer() != viewer or not viewer[0]
                or device_binding(config) != viewer[0]):
            raise denied
        instance = config.remote_access.vibe_cloud.instance_id
        if context.is_remote:
            if not viewer[3] or context.instance_id != instance or context.subject != viewer[1]:
                raise denied
        elif viewer[3] or not _is_direct_loopback_connection():
            raise denied
        live_caller(conn, viewer, int(time.time()))
        owner = viewer[2] and context.is_instance_owner
        identity, recent = (_device_read_owner(config, instance, context if context.is_remote else None,
                                               allow_cold_lookup=False) if owner else ({}, False))
        email = (context.email if context.is_remote else identity.get('owner')) if owner else None
        # Health audit entries need the remembered issuer identity, not a role or an email alone.
        health = identity if (recent and identity.get('owner_subject') and identity.get('id') == instance
                              and (not context.is_remote or context.instance_access_source == 'owner')) else {}
        yield conn, context, (instance, (email or '').casefold() or None), health


@contextmanager
def _paired_device_catalog(viewer, *, write=False, require_health=False):
    """Bind the signed viewer, account and verified storage to this one catalog operation."""
    import sqlite3
    from vibe.system_secrets import remote_config_lock as config_file_lock
    from contextlib import nullcontext
    from sqlalchemy.exc import SQLAlchemyError
    from core.mobile_health_contract import MobileError
    from core.handlers.mobile_health import live_owner
    from storage.device_channel_registry import settings_writer
    from storage.device_cutover import CutoverNotReady, open_paired_source
    from storage.device_functions import DeviceError
    from core.handlers.devices import _preflight_read
    from vibe.device_storage_state import current_state, recheck_state
    sampled = current_state()
    try:
        with _device_health_access(viewer) as (context, reg, identity):
            allowed = bool(viewer[2] and context.is_instance_owner)
            scoped_viewer = viewer[0],viewer[1],allowed,viewer[3]
            if reg is None:
                from core.handlers.devices import _scope
                from vibe.binding_admission import reset_in_progress
                config = _load_remote_access_config()
                expected = _scope(config)
                if allowed:
                    try:
                        identity = live_owner(config)
                    except MobileError:
                        if require_health:
                            raise
                        identity = {}
                    if identity and identity['id'] != expected[0]:
                        raise DeviceError('device_access_forbidden',403)
            if require_health and not (allowed and identity and identity.get('owner_subject')):
                raise DeviceError('device_access_forbidden',403)
            transaction = nullcontext(reg) if reg is not None else settings_writer() if write else _preflight_read()
            with (config_file_lock() if reg is None else nullcontext()), transaction as conn:
                if reg is None and (reset_in_progress() or _scope(_load_remote_access_config()) != expected
                                    or _device_viewer() != viewer):
                    raise DeviceError('device_access_forbidden',403)
                instance = expected[0] if reg is None else context.instance_id
                owner_email = ((identity or {}).get('owner') if reg is None else context.email) if allowed else None
                scope = instance, (owner_email or '').casefold() or None
                health = identity if allowed and identity and identity.get('owner_subject') else {}
                from storage.device_health_source import require_transfer_settled
                require_transfer_settled(conn)
                if recheck_state(sampled, conn).state != 'ready':
                    raise DeviceError('device_channel_not_ready', 503)
                yield conn, scoped_viewer, health, open_paired_source(conn), scope
    except SQLAlchemyError:
        raise DeviceError('device_access_forbidden',403) from None
    except (OSError, sqlite3.Error, CutoverNotReady):
        raise DeviceError('private_storage_unavailable',503) from None
    except MobileError as exc:
        raise DeviceError(exc.code, exc.status) from None


def _device_health_identity(viewer):
    """Verify Health separately from the unchanged general device permissions."""
    from core.handlers.mobile_health import current_identity, context_is_owner
    from core.mobile_health_contract import MobileError
    from storage.mobile_store import MobileStore, mobile_store_path
    if not viewer or not viewer[2] or not mobile_store_path().exists():
        return {}
    try:
        identity = current_identity(MobileStore(), retire=False)
    except MobileError:
        return {}
    if viewer[3] and not context_is_owner(_request_authorization_context(), identity):
        return {}
    return identity


def _network_access_external(config):
    if (_is_containerized_runtime() or _env_flag_enabled('VIBE_REMOTE_ALLOW_DOCKER_LOOPBACK_PEERS')
            or os.environ.get('VIBE_REMOTE_DOCKER_LOOPBACK_BIND_HOST')):
        return 'network_access_container_managed'
    if _trusted_public_origin_entries(config):
        return 'network_access_proxy_managed'
    return None


def _setup_network_open(config, listeners):
    from config.v2_config import config_recovery_refusal
    from vibe.runtime import effective_ui_bind_host

    if config_recovery_refusal(config, 'ui') or _network_access_external(config):
        return None
    target = ui_network_access.loopback_target(listeners, config.ui.setup_port)
    if target is None:
        return None
    setup = _normalized_host(config.ui.setup_host)
    addresses = {item.address for item in listeners}
    if _is_loopback_host(setup):
        return False if all(address.is_loopback for address in addresses) else None
    effective = _normalized_host(effective_ui_bind_host(config))
    try:
        expected = ipaddress.ip_address('0.0.0.0' if effective == '*' else effective)
    except ValueError:
        return None
    if expected not in addresses or any(a != expected and not a.is_loopback for a in addresses):
        return None
    if not _is_wildcard_setup_host(setup):
        try:
            requested = ipaddress.ip_address(setup)
        except ValueError:
            return None
        if not _is_private_address(requested) or requested.is_multicast or requested.is_unspecified:
            return None
        if expected == requested and not _is_tunnel_wildcard_bind(config):
            return True
        # A tunnel-widened socket needs the specific local interface and a
        # usable peer network; the wildcard by itself is not an open path.
        return True if (_local_interface_network(requested) is not None
                        and _setup_host_trust_network(requested) is not None) else None
    # Wildcard admission uses a real private interface, not just an RFC1918 Host.
    # Overlay enrollment alone does not prove an authorized remote peer exists.
    try:
        for interface_name, records in psutil.net_if_addrs().items():
            for item in records:
                if item.family not in (socket.AF_INET, socket.AF_INET6):
                    continue
                address = ipaddress.ip_address(item.address.split('%', 1)[0])
                if (address.version == expected.version and not address.is_loopback and not address.is_unspecified
                        and not address.is_multicast and _is_private_address(address)
                        and not _is_tailscale_overlay_address(address)
                        and _allows_wildcard_setup_host_trust(interface_name, address)
                        and (network := _local_interface_network(address)) is not None
                        and network.num_addresses > 1):
                    return True
    except (OSError, ValueError, psutil.Error):
        pass
    return None


def _host_network_fields(listeners):
    config, state = position_snapshot()
    if state is BindingState.BOUND:
        return {}
    return {'network_open': _setup_network_open(config, listeners) if state is BindingState.UNBOUND else None}


class _NetworkAccessError(Exception):
    def __init__(self, code, status=409):
        self.code = code
        self.status = status


def _restrict_network_access(listeners):
    from config.v2_config import config_file_lock, config_recovery_refusal

    # Never mutate the cached snapshot or seed a default from a missing file.
    # Hold the same lock as binding publication through the one-field write.
    with config_file_lock():
        config = V2Config.load()
        state = binding_state(config)
        if state is BindingState.BOUND:
            raise _NetworkAccessError('network_access_bound')
        if state is not BindingState.UNBOUND or config_recovery_refusal(config, 'ui'):
            raise _NetworkAccessError('network_access_state_unavailable', 503)
        external = _network_access_external(config)
        if external:
            raise _NetworkAccessError(external)
        target = ui_network_access.loopback_target(listeners, config.ui.setup_port)
        if target is None:
            raise _NetworkAccessError('network_access_listener_unavailable', 503)
        # A LAN caller authorized before a concurrent change cannot overwrite
        # that change as Owner. Check using this transaction's fresh config.
        if not _is_local_request(config):
            raise _NetworkAccessError('network_access_not_admitted', 403)
        if config.ui.setup_host != target:
            config.ui.setup_host = target
            try:
                config.save()
            except Exception as exc:
                raise _NetworkAccessError('network_access_save_failed', 503) from exc
        return target, config.ui.setup_port


class _NetworkRestrictionResponse(JSONResponse):
    def __init__(self, target, port):
        super().__init__({'ok': True, 'mode': 'this_computer'}, headers={'Cache-Control': 'no-store', 'Connection': 'close'})
        self.target, self.port = target, port

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Best-effort cleanup, including on transport failure. Admission is
            # already committed and never hinges on this client's receipt.
            config, state = await asyncio.to_thread(position_snapshot)
            if (state is BindingState.UNBOUND and config.ui.setup_host == self.target
                    and config.ui.setup_port == self.port):
                listeners = ui_network_access.active_listeners(_server)
                if ui_network_access.loopback_target(listeners, self.port) == self.target:
                    ui_network_access.close_redundant(listeners, self.target)


@app.post('/api/devices/host/network-access', include_in_schema=False)
async def restrict_host_network(starlette_request: FastAPIRequest):
    async def handler():
        if request.json != {'mode': 'this_computer'}:
            return jsonify({'error': 'invalid_network_access_mode'}), 400
        listeners = ui_network_access.active_listeners(_server)
        try:
            target, port = await asyncio.to_thread(_restrict_network_access, listeners)
        except _NetworkAccessError as exc:
            return jsonify({'error': exc.code}), exc.status
        except Exception:
            logger.exception('Unable to read UI network access state')
            return jsonify({'error': 'network_access_state_unavailable'}), 503
        return _NetworkRestrictionResponse(target, port)

    return await _dispatch_native_ui_request(starlette_request, handler)


def _owner_proxy_fields():
    config, _ = position_snapshot()
    policy = declared_proxy.listener_policy(config)
    return policy.projection() if policy is not None else {}


def _device_owner_fields():
    from vibe import binding_unbind
    fields = _owner_proxy_fields()
    state = binding_unbind.device_state(_load_remote_access_config())
    return {**fields, 'unbind': state} if state is not None else fields


@app.route('/api/devices', methods=['GET'])
async def device_list():
    from storage import device_catalog
    from storage.device_functions import DeviceError
    from vibe import __version__

    viewer = _device_viewer()
    host = {'id': 'host', 'kind': 'host', 'group': 'mine', 'display_name': socket.gethostname(), 'app_version': __version__,
            'account': None, 'system_version': None, 'signed_in_at': None, 'last_active_at': None,
            'push_only': False, 'current_path': None, 'current': bool(viewer and not viewer[3]), 'capabilities': {'push_enabled': False}}
    host['functions'] = []
    storage_state = None
    storage_fields = {}
    if device_channel_release.SHIPS_V1:
        from vibe.device_storage_state import current_state_async
        storage_state = await current_state_async()
        storage_fields['device_storage'] = storage_state.localized(_request_ui_language())
        storage_fields['device_clear_action'] = None  # An advertised route is not a grant.
    if viewer is None:
        host.update(await asyncio.to_thread(_host_network_fields, ui_network_access.active_listeners(_server)))
        config = _load_remote_access_config()
        if config and binding_state(config) is BindingState.UNBOUND and _is_setup_host_request(config):
            context = _request_authorization_context()
            fields = await asyncio.to_thread(_device_owner_fields) if context and context.is_instance_owner else {}
            return jsonify({'mine': [host], 'others': [], 'unattributed': [], 'bulk_action': None, 'recent_sign_outs': [], **fields, **storage_fields})
        return jsonify({'error': 'device_access_forbidden'}), 403
    binding, subject, _, caller = viewer
    from storage.db import get_cached_sqlite_engine
    from vibe.direct_rendezvous import rendezvous
    from vibe.sse_broker import broker

    paths = rendezvous.session_paths(binding)
    for key in broker.tunnel_sessions(binding):
        paths.setdefault(key, {"kind": "tunnel", "family": None, "rtt_ms": None})

    def load():
        import sqlite3
        from core.mobile_health_contract import ChannelRegistryUnavailable, MobileError
        from storage.device_account_signout import recent
        from storage.importer import ensure_sqlite_state

        ensure_sqlite_state()
        scope, identity, fields, _ = _device_read_scope(viewer)

        def snapshot(conn, health_identity, **storage):
            now = int(time.time())
            snap = device_catalog.snapshot(conn, viewer, *scope, now, paths=paths, health_identity=health_identity,
                                           **storage)
            sign_outs = recent(conn, _device_issuer_scope(viewer) or binding, subject, viewer[2], now)
            return *snap, sign_outs, viewer[2]

        def paired_catalog(reg, identity):
            from contextlib import closing
            from storage.device_legacy_provider import catalog_store
            try:
                with catalog_store(reg) as store:
                    history = False
                    if store is not None and identity and identity.get('owner_subject') and identity['id'] == scope[0]:
                        from storage.device_health_history_owner import HistoryOwner
                        owner = HistoryOwner.capture(reg, scope[0], identity['owner_subject'], identity.get('owner'))
                        with closing(store.open_reader(5)) as private:
                            private.row_factory = sqlite3.Row  # open_reader already pinned this transaction
                            eligible, params = owner.predicate(private)
                            history = private.execute('SELECT 1 FROM health_days h JOIN devices d ON d.id=h.device_id '
                                                      f'WHERE {eligible} LIMIT 1', params).fetchone() is not None
                    return *snapshot(reg, identity or {}, paired_store=store), {'health_history': history}
            except ChannelRegistryUnavailable:
                raise  # never widen authorization on a registry failure
            except (MobileError, sqlite3.Error, OSError):
                return *snapshot(reg, identity or {}, paired_store=None), {'health_history': None}

        with get_cached_sqlite_engine().connect() as conn:
            conn.exec_driver_sql('BEGIN')
            if storage_state is not None and storage_state.state != 'ready':
                return *snapshot(conn, {}, paired_store=None), fields
            if device_channel_release.SHIPS_V1 and fields:
                return paired_catalog(conn, identity)
            try:
                return *snapshot(conn, identity), fields
            except ChannelRegistryUnavailable:
                raise  # The same catalog read cannot serve as a Health fallback.
            except (MobileError, sqlite3.Error, OSError):
                # A private-store problem must not take the rest of the Devices page down.
                return *snapshot(conn, {}), fields
    try:
        rows, _, unlinked, history, owner, health_fields = await asyncio.to_thread(load)
    except DeviceError as exc:
        return jsonify({'error':exc.code}),exc.status
    if owner:
        host.update(await asyncio.to_thread(_host_network_fields, ui_network_access.active_listeners(_server)))
    groups = {'mine': [host] if owner else [], 'others': [], 'unattributed': []}
    for row in rows.values():
        if row['kind'] == 'browser_extension':
            name = row['display_name']
            if name in {None, '', 'Browser extension'}:
                name = t('remote_access.browser_extension_device_name', _request_ui_language())
            row = {**row, 'kind': 'browser', 'display_name': name}
        groups[row['group']].append(row)
    if owner and _desktop_computer_use_supported():
        from vibe import internal_client
        status = await asyncio.to_thread(effective_computer_use_status)
        effective = status.status if status.status in ('ready','off','needs_permission') else 'unavailable'
        if effective=='ready' and await internal_client.health_identity() is None:
            effective = 'unavailable'
        host['functions'] = [{'kind':'computerUse','fixed':True,'can_change':False,'on':status.enabled,'status':effective}]
    fields = await asyncio.to_thread(_device_owner_fields) if owner else {}
    if storage_state is not None and 'health_history' in health_fields:
        from vibe.binding_admission import reset_in_progress
        context = _request_authorization_context()
        if not reset_in_progress() and context:
            if storage_state.state == 'ready':
                storage_fields['device_clear_action'] = {'method': 'POST', 'path': '/api/devices/health/clear'}
            elif (storage_state.state == 'unusable' and 'next' in storage_fields['device_storage']
                  and context.has_role('member')):
                storage_fields['device_clear_action'] = {'method': 'POST', 'path': '/api/devices/storage/clear'}
    return jsonify({**groups, **fields, **storage_fields, **health_fields, 'unlinked_health':unlinked, 'recent_sign_outs':history, 'bulk_action': ('other_sessions' if caller else 'all_remote') if binding else None})


@app.post('/api/devices/storage/clear', include_in_schema=False)
async def device_storage_clear(starlette_request: FastAPIRequest):
    async def handler():
        from contextlib import ExitStack, nullcontext
        import sqlite3
        from sqlalchemy.exc import SQLAlchemyError
        from core.mobile_health_authority import admitted_health_command
        from core.mobile_health_contract import MobileError
        from storage import device_pool_erase as pool
        from storage.device_channel_registry import settings_writer
        from storage.device_functions import DeviceError
        from storage.lock import MigrationLockTimeout
        from vibe import binding_admission as binding
        from vibe.device_storage_state import current_state, recheck_state

        viewer = _device_viewer()
        original = _request_authorization_context()

        def clear():
            if not device_channel_release.SHIPS_V1 or not original or not original.has_role('member'):
                raise DeviceError('device_access_forbidden', 403)
            sampled = current_state()
            with binding.admitted('pairing'), ExitStack() as operation:
                with _device_health_access(viewer, clearing=True) as (live, reg, _), admitted_health_command(live):
                    if not live.has_role('member'):
                        raise DeviceError('device_access_forbidden', 403)
                    if sampled.state != 'unusable':
                        raise DeviceError('device_storage_not_unusable', 409)
                    # Nonblocking, shared with the ordinary service's optional move. Keep it
                    # through completion; a concurrent start may not stage a retiring root.
                    operation.enter_context(pool.exclude_move())
                    with (settings_writer() if reg is None else nullcontext(reg)) as writer:
                        if recheck_state(sampled, writer).state != 'unusable':
                            raise DeviceError('device_storage_not_unusable', 409)
                        item = pool.begin(writer)
                # Consent to erase this exact entry is durable, not a lookup of a path later.
                pool.fence(item)
                operation.close()  # The retired entry no longer needs the migration lock.
                pool.cleanup(clear=True)
            return {'ok': True, 'purged': True}

        try:
            result = await asyncio.to_thread(clear)
        except (DeviceError, MobileError) as exc:
            return jsonify({'error': exc.code}), exc.status
        except (binding.OperationBusy, SQLAlchemyError):
            return jsonify({'error': 'device_access_forbidden'}), 403
        except (OSError, sqlite3.Error, MigrationLockTimeout):
            return jsonify({'error': 'private_storage_unavailable'}), 503
        response = jsonify(result)
        response.headers['Cache-Control'] = 'no-store'
        return response

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.post('/api/devices/health/clear', include_in_schema=False)
async def device_health_clear(starlette_request: FastAPIRequest):
    async def handler():
        import sqlite3
        from sqlalchemy.exc import SQLAlchemyError
        from core.mobile_health_authority import admitted_health_command
        from core.mobile_health_contract import MobileError
        from storage.device_functions import DeviceError
        from storage.device_cutover_admission import CutoverNotReady
        from storage.mobile_store import MobileStore, existing_mobile_store_path, publish_mobile_schedule_changed

        viewer = _device_viewer()

        def clear():
            if device_channel_release.SHIPS_V1:
                from storage import device_health_retirement as retire
                from storage.device_channel_registry import settings_writer
                from core.handlers.device_health_transaction import changed
                from storage.device_cutover import open_paired_source
                from vibe.device_storage_state import current_state, recheck_state
                sampled = current_state()
                def begin(reg):
                    if recheck_state(sampled, reg).state != 'ready':
                        raise MobileError('private_storage_unavailable', 503)
                    return retire.begin_erase(reg,caller='devices',source=retire.paired(reg,open_paired_source))
                with _device_health_access(viewer, clearing=True) as (context, reg, _), admitted_health_command(context):
                    if sampled.state != 'ready':
                        raise MobileError('private_storage_unavailable', 503)
                    if reg is None:
                        with settings_writer() as reg:
                            intent = begin(reg)
                    else:
                        intent = begin(reg)
                retire.finish_erase(intent,open_source=open_paired_source)
                changed()
                return {'ok':True, 'purged':True}
            with _device_health_access(viewer, clearing=True) as (context, _, _), admitted_health_command(context):
                path = existing_mobile_store_path()
                if path is None:
                    return {'ok': True, 'purged': True}
                result = MobileStore(path, existing_only=True).revoke(caller='devices', notify=False)
            # Controller notification is IPC. Never wait for it with the logout or pairing lock held.
            publish_mobile_schedule_changed()
            return {'ok': True, **result}

        try:
            result = await asyncio.to_thread(clear)
        except (DeviceError, MobileError) as exc:
            return jsonify({'error': exc.code}), exc.status
        except SQLAlchemyError:
            # An unreadable registry cannot prove the original SID / binding is still current.
            return jsonify({'error': 'device_access_forbidden'}), 403
        except (OSError, sqlite3.Error, CutoverNotReady):
            return jsonify({'error': 'private_storage_unavailable'}), 503
        response = jsonify(result)
        response.headers['Cache-Control'] = 'no-store'
        return response

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.route('/api/devices/<device_id>/notifications', methods=['PUT'])
@app.route('/api/devices/<device_id>/schedule', methods=['PUT'])
@app.route('/api/devices/<device_id>/health', methods=['GET'])
@app.route('/api/devices/<device_id>/health/revoke', methods=['POST'])
@app.route('/api/devices/unlinked-health/<device_id>/revoke', methods=['POST'])
def device_function(device_id):
    import sqlite3
    from storage import device_catalog
    from storage.db import get_cached_sqlite_engine
    from storage.device_functions import DeviceError
    viewer = _device_viewer()
    if not viewer or not viewer[0]:
        return jsonify({'error':'device_access_forbidden'}),403
    if not device_channel_release.SHIPS_V1:
        scope = _device_owner_scope(viewer)
        health_identity = _device_health_identity(viewer)
    else:
        health_identity = {}
    if request.method=='PUT' and (not isinstance(request.json,dict) or set(request.json)!={'on'} or type(request.json['on']) is not bool):
        return jsonify({'error':'invalid_device_function'}),400
    kind = 'unlinkedHealth' if request.path.startswith('/api/devices/unlinked-health/') else request.path.split('/')[4]
    try:
        channel_writer = request.method != 'GET' and device_channel_release.SHIPS_V1
        if device_channel_release.SHIPS_V1 and kind in ('health','unlinkedHealth'):
            from storage import device_health_retirement as retire
            from storage.device_cutover import CutoverNotReady, open_paired_source
            from core.mobile_health_contract import MobileError
            from core.handlers.device_health_transaction import changed
            with _paired_device_catalog(viewer, write=channel_writer, require_health=True) as (conn, viewer, identity, source, scope):
                now = int(time.time())
                if not channel_writer:
                    rows,_,_ = device_catalog.snapshot(conn,viewer,*scope,now,health_identity=identity,paired_store=source.existing_store())
                    feature = next((f for f in rows.get(device_id,{}).get('functions',[]) if f['kind']=='health'),None)
                    if feature is None:
                        raise DeviceError('device_not_found',404)
                    return jsonify({'function':feature})
                result = device_catalog.change(conn,viewer,*scope,device_id,kind,False,now,health_identity=identity,source=source)
                obligation = retire.pending_withdrawal(conn)
            try:
                retire.finish_withdrawal(obligation,open_source=open_paired_source)
            except (OSError, sqlite3.Error, CutoverNotReady):
                raise DeviceError('private_storage_unavailable',503) from None
            except MobileError as exc:
                raise DeviceError(exc.code,exc.status) from None
            finally:
                changed()
            return jsonify(result)
        if channel_writer:
            scope = _device_owner_scope(viewer)
            from storage.device_channel_registry import settings_writer
            transaction = settings_writer()
        else:
            transaction = get_cached_sqlite_engine().begin()
        with transaction as conn:
            now = int(time.time())
            if not channel_writer:
                conn.exec_driver_sql('BEGIN' if request.method=='GET' else 'BEGIN IMMEDIATE')
            if request.method=='GET':
                rows,_,_ = device_catalog.snapshot(conn,viewer,*scope,now,health_identity=health_identity)
                feature = next((x for x in rows.get(device_id,{}).get('functions',[]) if x['kind']=='health'),None)
                if not feature:
                    raise DeviceError('device_not_found',404)
                result = {'function':feature}
            else:
                result = device_catalog.change(conn,viewer,*scope,device_id,kind,request.json['on'] if request.method=='PUT' else False,now,health_identity=health_identity)
        return jsonify(result)
    except DeviceError as exc:
        return jsonify({'error':exc.code}),exc.status


@app.route('/api/devices/activity', methods=['GET'])
@app.route('/api/devices/<device_id>/health/reads', methods=['GET'])
def device_activity_list(device_id=None):
    from storage import device_activity_feed
    from storage.db import get_cached_sqlite_engine
    from storage.device_functions import DeviceError
    viewer = _device_viewer()
    if not viewer or not viewer[0]:
        return jsonify({'error':'device_access_forbidden'}),403
    try:
        limit = int(request.args.get('limit','25'))
    except ValueError:
        return jsonify({'error':'invalid_activity_limit'}),400
    if not device_channel_release.SHIPS_V1:
        if device_id is None:
            # The activity list is a read like the device list: no issuer call. What Health data
            # was read for is on it only while the issuer's naming of the owner is recent.
            scope, _, _, health_identity = _device_read_scope(viewer)
        else:
            # A device's Health reads are Health data: the owner is asked of the issuer, as before.
            scope, health_identity = _device_owner_scope(viewer), _device_health_identity(viewer)
    try:
        options = dict(limit=limit,raw_cursor=request.args.get('cursor'),device=device_id or request.args.get('device_id'),health_only=device_id is not None)
        if device_channel_release.SHIPS_V1 and device_id is None:
            with _paired_device_read(viewer) as (conn, context, scope, identity):
                result = device_activity_feed.list_page(conn, viewer, context, *scope, health_identity=identity,
                                                        paired_activity=True, **options)
        elif device_channel_release.SHIPS_V1:
            with _paired_device_catalog(viewer,require_health=True) as (conn, viewer, identity, source, scope):
                result = device_activity_feed.list_page(conn,viewer,_request_authorization_context(),*scope,
                                                        health_identity=identity,source=source,**options)
        else:
            with get_cached_sqlite_engine().connect() as conn:
                conn.exec_driver_sql('BEGIN')
                result = device_activity_feed.list_page(conn,viewer,_request_authorization_context(),*scope,
                                                        health_identity=health_identity,**options)
        response = jsonify(result)
        response.headers['Cache-Control']='no-store'
        return response
    except DeviceError as exc:
        return jsonify({'error':exc.code}),exc.status


@app.route('/api/devices/requests/pending', methods=['GET'])
def device_pending_requests_list():
    from storage import device_pending_requests
    from storage.device_functions import DeviceError
    from vibe.account_session_revoke import pairing_epoch

    viewer = _device_viewer()
    if not viewer or not viewer[0]:
        return jsonify({'error': 'device_access_forbidden'}), 403
    if not device_channel_release.SHIPS_V1:
        response = jsonify({'requests': []})
        response.headers['Cache-Control'] = 'no-store'
        return response
    try:
        with _paired_device_read(viewer) as (conn, context, scope, _identity):
            config = _load_remote_access_config()
            epoch = pairing_epoch(config) if config else None
            if not epoch:
                items = []
            else:
                items = device_pending_requests.list_pending(
                    conn, viewer, context, *scope, pairing_epoch=epoch
                )
        response = jsonify({'requests': items})
        response.headers['Cache-Control'] = 'no-store'
        return response
    except DeviceError as exc:
        return jsonify({'error': exc.code}), exc.status


@app.route('/api/devices/self', methods=['POST'])
def device_self_description():
    from storage import device_registry
    from vibe.device_metadata import self_description

    viewer = _device_viewer()
    if viewer is None or not viewer[3]:
        return jsonify({'error': 'remote_session_required'}), 403
    body = request.json
    has_ticket = isinstance(body, dict) and 'health_binding_ticket' in body
    try:
        report = self_description({k: v for k, v in body.items() if k != 'health_binding_ticket'} if has_ticket else body)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    binding, subject, _, caller = viewer
    if has_ticket:
        if device_channel_release.SHIPS_V1:
            from vibe.ui_mobile_routes import retired_device_response
            return retired_device_response()
        from core.mobile_health_contract import MobileError
        from sqlalchemy.exc import SQLAlchemyError
        from storage import device_health_tickets
        from storage.mobile_store import MobileStore, mobile_store_path
        import sqlite3

        try:
            if not mobile_store_path().exists():
                return jsonify({'error': 'health_binding_not_accepted'}), 403
            status, code = device_health_tickets.redeem(MobileStore(), viewer, _request_authorization_context(),
                report, body['health_binding_ticket'], int(time.time()))
        except (MobileError, sqlite3.Error, SQLAlchemyError, OSError):
            return jsonify({'error': 'health_binding_unavailable'}), 503
        if code:
            response = jsonify({'error': code})
            if status == 429:
                response.headers['Retry-After'] = '60'
            return response, status
        return jsonify({'ok': True})
    status = device_registry.describe_self(binding, subject, caller, report, int(time.time()))
    if status != 200:
        return jsonify({'error': {404:'device_not_found', 409:'installation_mismatch', 429:'device_report_rate_limited'}[status]}), status
    direct_path_use.counts.note_client(
        (str(subject), str(caller)),
        direct_path_use.client_from_session_kind(report.get("kind")),
    )
    return jsonify({'ok': True})


@app.route('/api/devices/<device_id>/sign-out', methods=['POST'])
@app.route('/api/devices/sign-out-others', methods=['POST'])
def device_sign_out(device_id=None):
    from storage import device_registry
    from storage.importer import ensure_sqlite_state
    from vibe import remote_access

    viewer = _device_viewer()
    if viewer is None:
        return jsonify({'error': 'device_access_forbidden'}), 403
    binding, subject, owner, caller = viewer
    if not binding and not (owner and device_id and device_id.startswith('p.')):
        return jsonify({'error': 'device_access_forbidden'}), 403
    if device_id == 'host':
        return jsonify({'error': 'host_has_no_session'}), 400
    ensure_sqlite_state()
    issuer_scope = _device_issuer_scope(viewer)
    host_epoch = issuer_scope if binding and not caller else None
    try:
        context = _request_authorization_context()
        delegate = bool(binding and owner and (not caller or context.instance_access_source == 'owner'))
        retired_channel_devices = set() if device_channel_release.SHIPS_V1 else None
        selection = {}
        if retired_channel_devices is not None:
            from storage.device_cutover import open_paired_source
            selection['open_source'] = open_paired_source
        ids, count, results, deferred = device_registry.sign_out(binding, subject, owner=owner, caller=caller, device_id=device_id,
                                      retired_channel_devices=retired_channel_devices, **selection,
                                      now=int(time.time()), lifetime=remote_access.SESSION_ABSOLUTE_TTL_SECONDS,
                                      delegate=delegate, host_epoch=host_epoch, receipt_scope=issuer_scope,
                                      # Only the real owner's action (or this computer): never a
                                      # maintenance admin's, which has the owner role but not the source.
                                      by_owner=delegate)
    except PermissionError:
        return jsonify({'error': 'session_revoked'}), 403
    if device_id is not None and not (ids or results or (retired_channel_devices and device_id in retired_channel_devices)):
        return jsonify({'error': 'device_not_found'}), 404
    for sid in ids:
        remote_access.publish_browser_session_revoked(sid)
    result = {'ok': True, 'revoked_sessions': count, 'sign_out_results': results}
    if deferred or (binding and not caller and ids):
        # Conditional local cleanup is unconfirmed; never reveal whether this scope had a Health pairing.
        result['health_cleanup_pending'] = True
    response = jsonify(result)
    if caller in ids:
        _clear_remote_browser_cookie(response)
    return response


_unbind_confirmations = {}
_unbind_confirmation_lock = threading.Lock()


def _unbind_request(*, preview, damaged=False):
    from vibe import binding_admission, binding_reset
    from vibe.authorization import current_invocation_authority
    from vibe.personal_claim_client import ClaimError

    def answer(body, status):
        return _instance_address_response(body, status)

    if damaged:
        if _direct_rebind_denial() or not getattr(_request_authorization_context(), 'is_instance_owner', False):
            return answer({'error': 'local_operator_required'}, 403)
        viewer = ('damaged-reset', None, True, None)
    else:
        viewer = _device_viewer()
    if (not viewer or not viewer[2] or current_invocation_authority() is not None
            or 'X-Avibe-Delegated-Caller' in request.headers):
        return answer({'error': 'owner_required'}, 403)
    origin = _current_origin()
    csrf = request.headers.get(CSRF_HEADER_NAME, '')
    cookie = request.cookies.get(CSRF_COOKIE_NAME, '')
    if (request.headers.getlist('Origin') != [origin] or not csrf or not csrf.isascii() or not cookie.isascii()
            or not hmac.compare_digest(csrf, cookie)):
        return answer({'error': 'browser_confirmation_required'}, 403)
    if request.headers.get('Content-Type', '').partition(';')[0].strip().lower() != 'application/json':
        return answer({'error': 'invalid_request'}, 400)
    body = request.json
    if not isinstance(body, dict) or set(body) != (set() if preview else {'confirmation_id'}):
        return answer({'error': 'invalid_request'}, 400)
    actor = (damaged, *viewer, origin, hashlib.sha256(csrf.encode()).digest())
    try:
        if preview:
            evidence = binding_reset.damaged_snapshot() if damaged else binding_reset.unbind_snapshot()
            key = secrets.token_urlsafe(32)
            with _unbind_confirmation_lock:
                now = time.monotonic()
                for old in list(_unbind_confirmations):
                    if _unbind_confirmations[old][0] <= now:
                        del _unbind_confirmations[old]
                if len(_unbind_confirmations) >= 256:
                    return answer({'error': 'rate_limited'}, 429)
                _unbind_confirmations[key] = (now + 120, actor, evidence)
            preview_body = {'confirmation_id': key, 'instance_id': evidence['instance']}
            if damaged:
                preview_body['has_synced_health_data'] = evidence['has_synced_health_data']
            return answer(preview_body, 200)
        key = body['confirmation_id']
        with _unbind_confirmation_lock:
            entry = _unbind_confirmations.get(key) if isinstance(key, str) and len(key) <= 64 else None
            if not entry or entry[0] <= time.monotonic() or entry[1] != actor:
                return answer({'error': 'confirmation_expired'}, 409)
            del _unbind_confirmations[key]
        if damaged:
            return answer(binding_reset.reset_damaged(entry[2]), 202)
        return answer(binding_reset.accept_unbind(entry[2]), 202)
    except binding_admission.OperationBusy:
        return answer({'error': 'operation_in_progress'}, 409)
    except ClaimError as exc:
        return answer({'error': exc.code}, 409)


@app.route('/api/remote-access/rebind/damaged-reset/preview', methods=['POST'])
def damaged_reset_preview():
    return _unbind_request(preview=True, damaged=True)


@app.route('/api/remote-access/rebind/damaged-reset', methods=['POST'])
def damaged_reset_commit():
    return _unbind_request(preview=False, damaged=True)


@app.route('/api/remote-access/unbind/preview', methods=['POST'])
def unbind_preview():
    return _unbind_request(preview=True)


@app.route('/api/remote-access/unbind/commit', methods=['POST'])
def unbind_commit():
    return _unbind_request(preview=False)


def _instance_address_actor() -> tuple[str, ...] | None:
    """Who may change this Avibe's address: its current Owner, or this computer itself.

    The Owner by current authorization, not the role at sign-in; or a direct
    loopback connection. Never the LAN setup host, a forwarding proxy or the
    Docker probe (docs/plans/instance-address-change.md A1).
    """

    viewer = _device_viewer()
    if viewer is None or not viewer[2]:
        return None
    return ("remote", viewer[3]) if viewer[3] else ("loopback",)


def _instance_address_response(payload: dict, status: int = 200):
    response = jsonify(payload)
    response.headers["Cache-Control"] = "no-store"
    return response, status


def _instance_address_error(error: instance_address.AddressError):
    return _instance_address_response({"ok": False, "error": error.code, **error.extra}, error.status)


@app.route("/api/instance-address", methods=["GET"])
def instance_address_get():
    if _instance_address_actor() is None:
        return _instance_address_response({"ok": False, "error": "owner_required"}, 403)
    return _instance_address_response(instance_address.describe())


@app.route("/api/instance-address/preview", methods=["POST"])
def instance_address_preview():
    actor = _instance_address_actor()
    if actor is None:
        return _instance_address_response({"ok": False, "error": "owner_required"}, 403)
    payload = request.json
    try:
        return _instance_address_response(
            instance_address.preview(payload.get("prefix") if isinstance(payload, dict) else None, actor)
        )
    except instance_address.AddressError as error:
        return _instance_address_error(error)


@app.route("/api/instance-address/change", methods=["POST"])
def instance_address_change():
    actor = _instance_address_actor()
    if actor is None:
        return _instance_address_response({"ok": False, "error": "owner_required"}, 403)
    _start_instance_address()
    payload = request.json
    try:
        status, body = instance_address.change(
            payload.get("confirmation_id") if isinstance(payload, dict) else None, actor,
            ui_language=_request_notice_language(),
        )
    except instance_address.AddressError as error:
        return _instance_address_error(error)
    return _instance_address_response(body, status)


def _session_experiments(context) -> dict[str, bool]:
    from vibe import mailboxes
    from vibe.authorization import InstanceAuthorizationError

    if not context.can_read_instance:
        return {'revise_latest': False}
    flags = {'revise_latest': context.has_role('member'), 'topic_list': True}
    try:
        engine = _existing_projects_engine()
        if engine is None:
            return flags
        with engine.connect() as conn:
            if mailboxes.letters_released(conn):
                try:
                    _mail_owner(context)
                except InstanceAuthorizationError:
                    pass
                else:
                    flags['letters'] = True
    except Exception:
        # Bootstrap also runs before the instance database is available.
        logger.debug('Session experiments unavailable during bootstrap', exc_info=True)
    return flags


@app.route("/api/session", methods=["GET"])
def api_session():
    from vibe import remote_access
    from vibe.authorization import context_from_session_payload, instance_owner_context

    config = _load_remote_access_config()
    instance_kind = None
    if config is not None:
        configured_instance_kind = config.remote_access.vibe_cloud.instance_kind
        if configured_instance_kind in {"personal", "organization"}:
            instance_kind = configured_instance_kind
    if config is None or not _is_remote_access_request(config):
        if not _is_local_request(config) and not (
            binding_state(config) is BindingState.UNBOUND and _is_loopback_origin_proxy_request()
        ):
            return jsonify({'ok': False, 'error': 'remote_access_host_mismatch'}), 503
        context = instance_owner_context()
        response = jsonify(
            {
                "remote": False,
                "instance_kind": instance_kind,
                "instance_role": "owner",
                **_session_experiments(context),
                "capabilities": context.capability_projection(),
                "event_stream_transport": "websocket-sse-v1",
                # The principal this browser's Chat rows are written as, so the
                # UI can recognise them as its own. Only a direct loopback
                # browser is ``local``; a LAN setup host is not remote either,
                # but it is not the machine owner and writes no local author.
                "author_id": "local" if _is_direct_loopback_connection() else None,
            }
        )
    else:
        _, custody = resolve_remote_access(config)
        if custody.error:
            return jsonify(_remote_failure({'ok': False, 'error': custody.error})), 503
        identity = remote_access.parse_session_identity(
            config,
            request.cookies.get(remote_access.SESSION_COOKIE_NAME),
            allow_revoked=True,
        )
        if identity is None:
            response = jsonify({"remote": True, "authenticated": False})
        else:
            resolution = remote_access.resolve_current_authorization(config, identity)
            if resolution.policy in {"personal", "organization"}:
                instance_kind = resolution.policy
            if resolution.state == "unavailable":
                response = jsonify(
                    {
                        "remote": True,
                        "authenticated": True,
                        "email": str(identity.get("email", "")),
                        "sub": str(identity.get("sub", "")),
                        "author_id": _remote_author_id(identity.get("sub")),
                        "instance_kind": instance_kind,
                        "authorization_state": "unavailable",
                    }
                )
            elif resolution.state == "revoked":
                response = jsonify(
                    {
                        "remote": True,
                        "authenticated": True,
                        "email": str(identity.get("email", "")),
                        "sub": str(identity.get("sub", "")),
                        "author_id": _remote_author_id(identity.get("sub")),
                        "instance_kind": instance_kind,
                        "authorization_state": "revoked",
                    }
                )
            elif not resolution.current:
                response = jsonify({"remote": True, "authenticated": False})
            else:
                payload = resolution.payload
                context = context_from_session_payload(payload)
                # This route passes no gate; it is the page's routine session check.
                _note_remote_path_use(identity, owner=context.is_instance_owner)
                response = jsonify(
                    {
                        "remote": True,
                        "authenticated": True,
                        "email": str(payload.get("email", "")),
                        "sub": str(payload.get("sub", "")),
                        "author_id": _remote_author_id(payload.get("sub")),
                        "instance_kind": instance_kind,
                        "instance_role": context.instance_role,
                        "capabilities": context.capability_projection(),
                        **_session_experiments(context),
                        "event_stream_transport": "websocket-sse-v1",
                        "authorization_state": "current",
                        "instance_id": config.remote_access.vibe_cloud.instance_id,
                        "authorization_policy": resolution.policy,
                        # Exactly the signed exp of the cookie this request
                        # carried: this route is auth-exempt and never renews
                        # it, so no later value can be reported.
                        "session_expires_at": int(identity["exp"]),
                        "access_digest": _reader_access_digest(context),
                    }
                )
    # Identity payload must never be cached by intermediaries (Cloudflare etc.).
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Vary"] = "Cookie"
    return response


def _remote_resource_access_context():
    """Resolve the signed remote session required by local ACL metadata APIs."""

    from storage import resource_access_service

    config = _load_remote_access_config()
    if (
        config is None
        or not config.remote_access.vibe_cloud.enabled
        or not _is_remote_access_request(config)
    ):
        return None, None, None
    payload = _resolved_remote_session_payload(config)
    if payload is None:
        return config, None, None
    return config, payload, resource_access_service.current_resource_context(
        payload,
        is_remote=True,
    )


@app.route("/api/cloud/token", methods=["GET"])
def api_cloud_token():
    """Broker a short-lived avibe.bot token for the workbench frontend so it
    can call the cloud directly (no tunnel relay). Exempt from the auth redirect
    (like ``/api/session``) and self-checks the caller: a remote-access browser
    gets a token for its signed-in user, and a direct same-origin loopback
    browser on this machine gets one whose principal is this paired device.
    Returns 503 ``cloud_unavailable`` for any other caller, without pairing, or
    when the mint fails, so the frontend cleanly falls back to the local relay."""
    from vibe import remote_access

    config = _load_remote_access_config()
    if config is None:
        return jsonify({"error": "cloud_unavailable"}), 503
    cookie_value = request.cookies.get(remote_access.SESSION_COOKIE_NAME)
    identity = remote_access.parse_session_identity(config, cookie_value, allow_revoked=True)
    resolution = remote_access.resolve_current_authorization(config, identity) if identity is not None else None
    if resolution is None or resolution.state == "invalid_identity":
        # Local-origin requests never carry the avibe.bot session cookie, so a
        # missing identity is the expected state there, not an expired remote
        # session. Emitting the login-required signal would trip the frontend's
        # global auth-recovery redirect to ``/auth/login``, which the local
        # host rejects with ``remote_access_not_enabled`` (issue #1491).
        # Degrade to the documented ``cloud_unavailable`` fallback instead;
        # only genuine remote-access requests get the login signal.
        if not _is_remote_access_request(config):
            # The machine's own Workbench (a local browser or the desktop
            # shell) acts as the instance owner, so it receives a token whose
            # principal is this paired device. Without one it has no realtime
            # voice. Proxies, LAN setup hosts, and pages without same-origin
            # evidence keep the relay fallback.
            if not _is_direct_loopback_browser_request():
                return jsonify({"error": "cloud_unavailable"}), 503
            # The token only reaches avibe.bot's voice routes (scope ``asr``).
            if _voice_consent_for(_voice_consent_user_key()) != "granted":
                return _voice_consent_required_response()
            local_result = remote_access.cloud_token_for_local_device(config)
            if local_result is None:
                return jsonify({"error": "cloud_unavailable"}), 503
            return _cloud_token_response(local_result)
        return jsonify({"ok": False, "error": "remote_access_login_required"}), 401
    if resolution.state == "revoked":
        return jsonify({"ok": False, "error": "remote_access_revoked"}), 403
    if resolution.state == "unavailable":
        return jsonify(
            {"ok": False, "error": "remote_access_authorization_unavailable"}
        ), 503
    if not resolution.current:
        return jsonify({"error": "cloud_unavailable"}), 503
    sub = resolution.payload.get("sub") if isinstance(resolution.payload, dict) else None
    if _voice_consent_for(f"remote:{sub}" if isinstance(sub, str) and sub else None) != "granted":
        return _voice_consent_required_response()
    result = remote_access.cloud_token_for_authorization(config, resolution.payload)
    if result is None:
        return jsonify({"error": "cloud_unavailable"}), 503
    return _cloud_token_response(result)


def _cloud_token_response(result: dict[str, Any]):
    response = jsonify(result)
    # Bearer material must never be cached by intermediaries (Cloudflare etc.).
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Vary"] = "Cookie"
    return response


@app.route("/auth/logout", methods=["POST"])
def remote_access_logout():
    from storage import device_proofs
    from vibe import remote_access

    config = _load_remote_access_config()
    # Desktop can retire an obsolete path without the user signing out.
    # This only spares the proof; the session still ends by the usual route.
    keep = request.headers.get("X-Avibe-Device-Proof") == "keep"
    session_cookie = request.cookies.get(remote_access.SESSION_COOKIE_NAME)
    proof_cookie = request.cookies.get(device_proofs.COOKIE)
    custody_unavailable = bool(config is not None and resolve_remote_access(config)[1].error)
    proof = None if (keep or custody_unavailable) else device_proofs.logout_target(config, proof_cookie)
    # Any validly signed, unexpired session cookie is signed out, even one the
    # sign-out lookup reports as revoked: that lookup also answers "revoked"
    # when it fails, and the sign-out must then be recorded or reported.
    identity = (
        remote_access.parse_session_identity(
            config,
            session_cookie,
            allow_revoked=True,
        )
        if config is not None and not custody_unavailable
        else None
    )
    revocation_recorded = not (custody_unavailable and (session_cookie or (proof_cookie and not keep)))
    deferred = False
    signed_in = False
    if identity is not None:
        # Read before recording: a session already signed out keeps its Push.
        signed_in = remote_access.session_identity_is_current(identity)
        revocation_recorded, deferred = remote_access.revoke_browser_session_with_cleanup(
            identity, logout=not keep, proof=proof,
        )
    elif proof:
        device_proofs.forget_cookie(proof)
    if signed_in:
        body = request.json if isinstance(request.json, dict) else {}
        device_id = body.get("device_id")
        endpoint = body.get("endpoint")
        try:
            from storage import web_push_service

            engine = _projects_engine()
            with engine.begin() as conn:
                web_push_service.disable_device_subscription(
                    conn,
                    user_key=f"remote:{identity['sub']}",
                    device_id=device_id if isinstance(device_id, str) else None,
                    endpoint=endpoint if isinstance(endpoint, str) else None,
                )
        except Exception:
            logger.warning("remote logout could not disable browser Push", exc_info=True)
    # The cookie is cleared either way; a sign-out that could not be recorded
    # says so, because a copy of the cookie would still be accepted.
    if revocation_recorded:
        response = jsonify({"ok": True, **({"health_cleanup_pending": True} if deferred else {})})
    else:
        response = jsonify({"ok": False, "error": "remote_logout_unavailable"})
        response.status_code = 503
    _clear_remote_browser_cookie(response, keep_proof=keep)
    return response


def _clear_remote_browser_cookie(response, *, keep_proof=False):
    from vibe import remote_access

    g.remote_session_renew = None
    g.remote_session_logout = True
    from storage import device_proofs
    if not keep_proof and device_proofs.COOKIE in request.cookies:
        response.delete_cookie(device_proofs.COOKIE, path="/", secure=True, httponly=True, samesite="Lax")
    response.delete_cookie(
        remote_access.SESSION_COOKIE_NAME,
        path="/",
        secure=True,
        httponly=True,
        samesite="Lax",
    )
    response.headers["Cache-Control"] = "no-store"


@app.route("/api/ui/reload", methods=["POST"])
async def ui_reload():
    from starlette.concurrency import run_in_threadpool

    context = _request_authorization_context()
    owner = bool(context and context.is_instance_owner)
    # asyncio's listener objects belong to this loop. Pass immutable observed
    # endpoints to the worker; disk/config locks and subprocess I/O stay off it.
    server = _server
    listeners = () if owner else ui_network_access.active_listeners(server)
    return await run_in_threadpool(_dispatch_ui_reload, owner, server, listeners)


def _dispatch_ui_reload(owner, server, listeners):
    from vibe import runtime

    from vibe.desktop_runtime import normalize_desktop_port
    payload = request.json
    if not isinstance(payload, dict) or 'host' not in payload or 'port' not in payload:
        return jsonify({"error": "host_and_port_required"}), 400
    host = payload['host']
    if not isinstance(host, str):
        return jsonify({"error": "invalid_host"}), 400
    host = host.strip()
    if host.lower() == 'localhost':
        host = 'localhost'
    elif host != '*':
        try:
            if '%' in host:
                raise ValueError
            if host.startswith('[') and host.endswith(']'):
                host = str(ipaddress.IPv6Address(host[1:-1]))
            else:
                host = str(ipaddress.ip_address(host))
        except ValueError:
            # A configured local DNS name is also a bind target. Validate
            # labels without resolving them or using them for authorization.
            try:
                ascii_host = host.encode('idna').decode('ascii')
            except UnicodeError:
                return jsonify({"error": "invalid_host"}), 400
            name = ascii_host.removesuffix('.')
            labels = name.split('.')
            if (not name or len(name) > 253 or labels[-1].isdigit()
                    or any(not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label)
                           for label in labels)):
                return jsonify({"error": "invalid_host"}), 400
            host = ascii_host
    try:
        port = normalize_desktop_port(payload['port'])
    except ValueError:
        return jsonify({"error": "invalid_port"}), 400

    from core.services import settings as settings_service
    from config import paths as config_paths
    import sys

    def spawn(bind_host):
        status = runtime.read_status()
        pid = runtime.spawn_background(
            runtime.ui_server_argv(sys.executable, bind_host, port),
            config_paths.get_runtime_ui_pid_path(),
            "ui_stdout.log",
            "ui_stderr.log",
        )
        runtime.write_status(
            status.get("state", "running"), status.get("detail"), status.get("service_pid"), pid,
        )

    def retire_old_server():
        time.sleep(0.2)
        if server is not None:
            if hasattr(server, "should_exit"):
                server.should_exit = True
            else:
                shutdown = getattr(server, "shutdown", None)
                if callable(shutdown):
                    shutdown()

    if owner:
        try:
            current_config = settings_service.load_config()
        except Exception:
            current_config = None
        bind_host = runtime.effective_ui_bind_host(current_config, requested_host=host) if current_config is not None else host

        def restart():
            spawn(bind_host)
            retire_old_server()

        threading.Thread(target=restart).start()
    else:
        from config.v2_config import config_file_lock, config_recovery_refusal

        refused = jsonify({"ok": False, "error": "listener_change_requires_owner"}), 403
        with config_file_lock():
            try:
                current_config = settings_service.load_config()
                if config_recovery_refusal(current_config, 'ui', 'remote_access'):
                    return refused
                target = ui_network_access.matching_reload_target(listeners, current_config, host, port)
            except (ValueError, TypeError, AttributeError, OSError):
                return refused
            if target is None or server is not _server or getattr(server, 'should_exit', True):
                return refused
            # No delayed task may substitute a later config/DNS result. Launch
            # only with the verified literal while the saved target is locked.
            spawn(target)
        threading.Thread(target=retire_old_server).start()
    return jsonify({"ok": True, "host": host, "port": port})


@app.route("/api/settings", methods=["POST"])
def settings_post():
    from vibe import api
    from storage.settings_service import ScopeAgentUnavailableError, StaleScopeAgentBindingError

    payload = request.json or {}
    try:
        return jsonify(api.save_settings(payload, user_context=_request_authorization_context()))
    except StaleScopeAgentBindingError as exc:
        return _settings_conflict_response(exc)
    except ScopeAgentUnavailableError as exc:
        return _scope_agent_unavailable_response(exc)


@app.post("/api/settings/thread", include_in_schema=False)
async def thread_settings_post(starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api
        from storage.settings_service import ScopeAgentUnavailableError, StaleScopeAgentBindingError

        body = await starlette_request.body()
        payload = await starlette_request.json() if body else {}
        try:
            return await asyncio.to_thread(
                api.save_thread_settings,
                payload if isinstance(payload, dict) else {},
                user_context=_request_authorization_context(),
            )
        except StaleScopeAgentBindingError as exc:
            return _settings_conflict_response(exc)
        except ScopeAgentUnavailableError as exc:
            return _scope_agent_unavailable_response(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


async def _scope_needs_new_session(result: dict) -> bool | None:
    """The controller's answer for the saved scope; None when it cannot answer now."""
    from vibe import internal_client

    try:
        return await internal_client.scope_session_hint(
            platform=str(result.get("platform") or ""),
            scope=str(result.get("scope") or ""),
            native_id=str(result.get("id") or ""),
            thread_id=str(result.get("thread_id") or ""),
        )
    except Exception as exc:
        logger.debug("Scope session hint unavailable: %s", exc)
        return None


@app.patch("/api/settings/scope", include_in_schema=False)
async def scope_settings_patch(starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api
        from storage.settings_service import ScopeAgentUnavailableError, ScopeBotUnavailableError, StaleScopeAgentBindingError

        body = await starlette_request.body()
        payload = await starlette_request.json() if body else {}
        payload = payload if isinstance(payload, dict) else {}
        user_context = _request_authorization_context()
        try:
            result = await asyncio.to_thread(api.patch_scope_settings, payload, user_context=user_context)
            changes = payload.get("changes")
            if isinstance(changes, dict) and "routing" in changes and not result["settings"].get("expected_bot_handle"):
                result["needs_new_session"] = await _scope_needs_new_session(result)
            return result
        except ScopeBotUnavailableError as exc:
            return _coded_error_response(
                exc.code, t("error.bots.bot_not_found", _request_ui_language(), handle=exc.handle),
                400, details={"handle": exc.handle},
            )
        except api.ScopeSettingsRequestError as exc:
            return _coded_error_response(exc.code, exc.message, exc.status)
        except StaleScopeAgentBindingError as exc:
            return _settings_conflict_response(exc)
        except ScopeAgentUnavailableError as exc:
            return _scope_agent_unavailable_response(exc)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.delete("/api/settings/thread", include_in_schema=False)
async def thread_settings_delete(starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        query = starlette_request.query_params
        return api.delete_thread_settings(
            query.get("platform", ""),
            query.get("channel_id", ""),
            query.get("thread_id", ""),
            user_context=_request_authorization_context(),
        )

    return await _dispatch_native_ui_request(starlette_request, handler)


def _im_verification_response(payload: dict, result: dict):
    # The verifier uses the stored credential iff no token was supplied.
    context = _request_authorization_context()
    if result.get("ok") and not payload.get("bot_token") and not manages(context):
        return jsonify({"ok": True})
    return jsonify(result)


@app.route("/api/slack/auth_test", methods=["POST"])
def slack_auth_test():
    from vibe import api

    payload = request.json or {}
    result = api.slack_auth_test(
        payload.get("bot_token", ""),
        proxy_url=payload.get("proxy_url"),
    )
    return _im_verification_response(payload, result)


@app.route("/api/slack/channels", methods=["POST"])
def slack_channels():
    from vibe import api

    payload = request.json or {}
    return jsonify(
        api.list_channels(
            payload.get("bot_token", ""),
            browse_all=payload.get("browse_all", False),
            force=payload.get("force", False) or request.args.get("force") == "1",
            include_not_returned=bool(payload.get("include_not_returned", False)),
        )
    )


@app.route("/api/discord/auth_test", methods=["POST"])
async def discord_auth_test():
    from vibe import api

    payload = request.json or {}
    result = await api.discord_auth_test_async(
        payload.get("bot_token", ""),
        proxy_url=payload.get("proxy_url"),
    )
    return _im_verification_response(payload, result)


@app.route("/api/discord/guilds", methods=["POST"])
async def discord_guilds():
    from vibe import api

    payload = request.json or {}
    return jsonify(await api.discord_list_guilds_async(payload.get("bot_token", "")))


@app.route("/api/discord/channels", methods=["POST"])
def discord_channels():
    from vibe import api

    payload = request.json or {}
    return jsonify(
        api.discord_list_channels(
            payload.get("bot_token", ""),
            payload.get("guild_id", ""),
            force=payload.get("force", False) or request.args.get("force") == "1",
            include_not_returned=bool(payload.get("include_not_returned", False)),
        )
    )


@app.route("/api/channels/delete", methods=["POST"])
def channels_delete():
    from vibe import api

    payload = request.json or {}
    # Channel-only by design: forward the requested scope_type so a non-channel
    # request is explicitly rejected at this boundary (api.delete_channel_scope
    # returns an error for anything other than "channel") rather than silently
    # deleting the channel scope that happens to share the id.
    return jsonify(
        api.delete_channel_scope(
            payload.get("platform", ""),
            payload.get("id", ""),
            scope_type=payload.get("scope_type", "channel"),
            user_context=_request_authorization_context(),
        )
    )


@app.route("/api/telegram/auth_test", methods=["POST"])
async def telegram_auth_test():
    from vibe import api

    payload = request.json or {}
    result = await api.telegram_auth_test_async(
        payload.get("bot_token", ""),
        proxy_url=payload.get("proxy_url")
    )
    return _im_verification_response(payload, result)


@app.route("/api/telegram/chats", methods=["POST"])
def telegram_chats():
    from vibe import api

    payload = request.json or {}
    return jsonify(
        api.telegram_list_chats(
            include_private=payload.get("include_private", False),
            include_not_returned=bool(payload.get("include_not_returned", False)),
        )
    )


# WeChat auth singleton
_wechat_auth_manager = None


def _get_wechat_auth():
    global _wechat_auth_manager
    if _wechat_auth_manager is None:
        from modules.im.wechat_auth import WeChatAuthManager

        _wechat_auth_manager = WeChatAuthManager()
    return _wechat_auth_manager


def _load_wechat_local_tokens() -> list[str]:
    try:
        from core.services import settings as settings_service

        config = settings_service.load_config()
    except Exception:
        logger.warning("Failed to load WeChat local token list for QR login", exc_info=True)
        return []
    from vibe.system_secrets import consumer_value
    token = consumer_value(config, "sys.im.wechat.default.bot_token")
    if isinstance(token, str) and token.strip():
        return [token.strip()]
    return []


def _schedule_wechat_qr_login_restart() -> dict:
    """Schedule a managed restart after QR-login credentials are persisted."""
    from vibe.restart_supervisor import schedule_restart

    return schedule_restart(delay_seconds=2.0, trigger="wechat-qr-login")


def _persist_wechat_qr_credentials(result: dict) -> None:
    token = result.get("bot_token")
    if not isinstance(token, str) or not token.strip():
        return

    from vibe import api as vibe_api

    # save_config owns both the lock-fresh section merge and the enabled-list
    # operation. In particular do not hold config.lock during custody IPC.
    wechat = {"bot_token": token.strip()}
    if isinstance(result.get("base_url"), str) and result["base_url"].strip():
        wechat["base_url"] = result["base_url"].strip()
    vibe_api.save_config({"wechat": wechat, "__avibe_list_ops": {"platforms.enabled": {"add": ["wechat"]}}})


WECHAT_QR_LOGIN_BASE_URL = "https://ilinkai.weixin.qq.com"


@app.route("/api/wechat/qr_login/start", methods=["POST"])
async def wechat_qr_login_start():
    """Start WeChat QR code login flow."""
    auth = _get_wechat_auth()

    result = await auth.start_login(
        base_url=WECHAT_QR_LOGIN_BASE_URL,
        local_token_list=await asyncio.to_thread(_load_wechat_local_tokens),
    )
    if result.get("ok") is False:
        return jsonify(result), 500
    return jsonify(result)


@app.route("/api/wechat/qr_login/poll", methods=["POST"])
async def wechat_qr_login_poll():
    """Poll WeChat QR code login status."""
    payload = request.json or {}
    session_key = payload.get("session_key", "")
    if not session_key:
        return jsonify({"error": "session_key required"}), 400
    verify_code = payload.get("verify_code")
    if verify_code is not None and not isinstance(verify_code, str):
        return jsonify({"error": "invalid_verify_code"}), 400

    auth = _get_wechat_auth()
    result = await auth.poll_status(session_key, verify_code=verify_code)
    if result.get("ok") is False:
        return jsonify(result), 500

    # If confirmed, auto-bind the WeChat user
    if result.get("status") == "confirmed" and result.get("bot_token") and result.get("user_id"):
        user_id = result["user_id"]

        try:
            # The persistence helper takes the cross-process config
            # lock and does synchronous file/DB work — keep it off the
            # ASGI event loop so other UI requests don't stall while it
            # waits on the lock.
            await asyncio.to_thread(_persist_wechat_qr_credentials, result)
        except Exception as exc:
            logger.error("Failed to persist WeChat QR credentials: %s", exc)
            return jsonify({"ok": False, "error": "failed_to_persist_wechat_credentials"}), 500

        # Auto-bind user
        try:
            from vibe import api as vibe_api

            vibe_api.auto_bind_wechat_user(user_id)
        except Exception as e:
            logger.warning("Failed to auto-bind WeChat user: %s", e)

        try:
            # Scheduling waits on the activation lock, on a macOS session probe
            # and, outside the desktop session, on the service: off the loop.
            restart = await asyncio.to_thread(_schedule_wechat_qr_login_restart)
            logger.info("Scheduled service restart after WeChat QR login: %s", restart.get("job_id"))
        except Exception as exc:
            logger.warning("Failed to schedule service restart after WeChat QR login: %s", exc)

    return jsonify(result)


@app.route("/api/doctor", methods=["POST"])
def doctor_post():
    from core.services import settings as settings_service
    from vibe.cli import _doctor

    payload = request.json or {}
    deep = _parse_explicit_bool(payload.get("deep")) or _parse_explicit_bool(request.args.get("deep"))
    result = _doctor(deep=deep, language=settings_service.load_config_or_default().language)
    return jsonify(_filter_doctor_report_for_caller(result, allow_vault_agent=_can_read_vault_agent_status()))


@app.route("/api/internal/read-stats", methods=["POST"])
def ui_read_stats():
    if not _is_cli_read_stats_request():
        return jsonify({"ok": False}), 403
    return jsonify(requested_read_stats())


@app.route("/api/logs", methods=["POST"])
@track_read_op("ui_logs_read")
def logs():
    payload = request.json or {}
    try:
        lines = max(int(payload.get("lines", 500)), 1)
    except (TypeError, ValueError):
        lines = 500
    selected_source = payload.get("source", "service")
    sources = _resolve_log_sources()
    source_map = {source["key"]: source for source in sources}
    active_source = source_map.get(selected_source) or source_map["all"]

    try:
        aggregated_logs: list[dict[str, Any]] = []
        aggregated_total = 0
        for source in sources:
            if source["key"] == "all":
                continue
            # LogsPanel displays exact badges for all sources. Only count
            # unselected generations; never parse or format their entries.
            requested = active_source["key"] in ("all", source["key"])
            source_logs, total = _read_log_entries(Path(source["path"]), source["key"], lines if requested else 0)
            source["total"] = total
            aggregated_logs.extend(source_logs)
            aggregated_total += total
            if source["key"] == active_source["key"]:
                source["logs"] = source_logs
                active_logs = source_logs
                active_total = total
            else:
                source["logs"] = []
        sources[0]["total"] = aggregated_total
        sources[0]["logs"] = []
        if active_source["key"] == "all":
            active_logs = sorted(
                aggregated_logs,
                key=lambda entry: (
                    int(entry.get("_sort_ns", 0)),
                    int(entry.get("_sort_index", 0)),
                    entry.get("source") or "",
                    entry.get("logger") or "",
                ),
            )
            if len(active_logs) > lines:
                active_logs = active_logs[-lines:]
            active_total = aggregated_total
        return jsonify(
            {
                "source": active_source["key"],
                "logs": _serialize_log_entries(active_logs),
                "total": active_total,
                "sources": sources,
            }
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/opencode/options", methods=["POST"])
async def opencode_options():
    from vibe import api

    payload = request.json or {}
    result = await api.opencode_options_async(payload.get("cwd", "."))
    return jsonify(result)


# A published Avibe release as PyPI and the release index name it (`3.2.8`, `3.2.8rc1`).
_RELEASE_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+){1,3}(?:(?:a|b|rc)[0-9]+)?(?:\.post[0-9]+)?(?:\.dev[0-9]+)?")


@app.route("/api/upgrade", methods=["POST"])
async def upgrade():
    from vibe import api
    from vibe.upgrade_interruptions import count_upgrade_interruptions

    payload = request.json or {}
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "invalid_request"}), 422
    confirm_interrupt = payload.get("confirm_interrupt")
    if "confirm_interrupt" in payload and not isinstance(confirm_interrupt, bool):
        return jsonify({"ok": False, "error": "invalid_request"}), 422
    # The version the panel shows; missing, from an older page, installs the unprompted offer.
    target = payload.get("target_version")
    if "target_version" in payload and not (isinstance(target, str) and _RELEASE_VERSION.fullmatch(target)):
        return jsonify({"ok": False, "error": "invalid_request"}), 422
    # No interruption confirmation or device-hold hint can make this install safe.
    if refusal := await asyncio.to_thread(api.self_update_refusal):
        return jsonify(refusal)
    # Missing preserves the released endpoint: old Workbenches continue without
    # acquiring a new confirmation contract.
    if confirm_interrupt is False:
        interruptions = await count_upgrade_interruptions()
        if interruptions.requires_confirmation:
            return _upgrade_confirmation_response(interruptions)
    result = await asyncio.to_thread(api.do_upgrade, target_version=target)
    return jsonify(result)


@app.route("/api/opencode/setup-permission", methods=["POST"])
def opencode_setup_permission():
    from vibe import api

    return jsonify(api.setup_opencode_permission())


@app.route("/api/opencode/permission-status", methods=["GET"])
def opencode_permission_status():
    # Cheap, read-only check (no OpenCode server start) so the setup wizard can
    # hide the write-allow affordance once opencode.json already grants it —
    # mirroring the Settings provider page, which derives the same flag from the
    # heavier provider probe.
    from vibe import api

    return jsonify(api.opencode_permission_status())


@app.route("/api/claude/agents", methods=["GET"])
def claude_agents():
    from vibe import api

    cwd = request.args.get("cwd")
    if cwd:
        # Expand ~ first, then check if absolute
        expanded = Path(cwd).expanduser()
        if not expanded.is_absolute():
            cwd = str(get_working_dir() / cwd)
        else:
            cwd = str(expanded)

    return jsonify(api.claude_agents(cwd))


@app.route("/api/codex/agents", methods=["GET"])
def codex_agents():
    from vibe import api

    cwd = request.args.get("cwd")
    if cwd:
        expanded = Path(cwd).expanduser()
        if not expanded.is_absolute():
            cwd = str(get_working_dir() / cwd)
        else:
            cwd = str(expanded)

    return jsonify(api.codex_agents(cwd))


@app.route("/api/claude/models", methods=["GET"])
def claude_models():
    from vibe import api

    return jsonify(api.claude_models())


@app.route("/api/codex/models", methods=["GET"])
def codex_models():
    from vibe import api

    return jsonify(api.codex_models())


@app.get("/api/antigravity/models", include_in_schema=False)
async def antigravity_models(starlette_request: FastAPIRequest):
    async def handler():
        from vibe import api

        return jsonify(await asyncio.to_thread(api.antigravity_models))

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.route("/api/agent/<name>/install", methods=["POST"])
def agent_install(name):
    """Install an agent CLI tool (opencode, claude, codex)."""
    if name not in NATIVE_CLI_BACKENDS:
        return jsonify({"ok": False, "message": f"Unknown agent: {name}"}), 400

    from vibe import api

    body = request.json if name == "opencode" else None
    upgrade = body.get("upgrade") if isinstance(body, dict) else None
    result = api.start_agent_install_job(name, upgrade=upgrade) if upgrade is not None else api.start_agent_install_job(name)
    return jsonify(result)


@app.route("/api/agent/<name>/install/<job_id>", methods=["GET"])
def agent_install_status(name, job_id):
    """Poll a background agent CLI install/upgrade job."""
    if name not in NATIVE_CLI_BACKENDS:
        return jsonify({"ok": False, "message": f"Unknown agent: {name}"}), 400

    from vibe import api

    result = api.get_agent_install_job(job_id, backend=name)
    status = 404 if not result.get("ok") and result.get("error") == "job_not_found" else 200
    return jsonify(result), status


@app.route("/api/browse", methods=["POST"])
async def browse_directory():
    """List sub-directories of a given path for the directory picker UI."""
    from core.file_browser_work import BrowserTimeout, file_work
    from vibe import api, ui_files_routes

    payload = request.json or {}
    try:
        return jsonify(await file_work(
            api.browse_directory, payload.get("path") or "~", directory=True, quick=True,
            show_hidden=bool(payload.get("show_hidden", False)),
        ))
    except BrowserTimeout as exc:
        return ui_files_routes._file_browser_error_response(exc)


@app.route("/api/browse/favorites", methods=["GET"])
async def browse_favorites():
    """OS-appropriate quick-access directories for the directory picker."""
    from vibe import api

    return jsonify(await api.browse_favorites())


# =============================================================================
# Workbench: Projects + folder-picker helpers
# =============================================================================
# Projects are stored as avibe scopes (platform='avibe', scope_type='project')
# with the local folder path on ``scope_settings.workdir``. See
# ``storage/projects_service.py`` for the CRUD semantics; the routes below
# are a thin REST surface over the same service so the workbench UI and any
# future CLI both round-trip the same shape.


def _projects_engine():
    from storage.db import get_cached_sqlite_engine

    return get_cached_sqlite_engine()


def _existing_projects_engine():
    """Cached writer engine for an already-present state database, or None before first start."""
    from storage.db import resolve_sqlite_path

    db_path = resolve_sqlite_path(paths.get_sqlite_state_path())
    try:
        if db_path.stat().st_size == 0:
            return None
    except FileNotFoundError:
        return None
    return _projects_engine()


async def _session_db(connection_scope, operation, *args, **kwargs):
    """Open, use and return the connection on one worker; never carry it across an await."""
    def run():
        with connection_scope() as conn:
            return operation(conn, *args, **kwargs)

    return await asyncio.to_thread(run)


def _reader_access_digest(context) -> str | None:
    """``project_access_service.reader_access_digest`` for ``/api/session``.

    None when it cannot be computed now: the client then keeps what it holds
    until its next check, rather than clearing on a transient failure.
    """
    from storage import project_access_service

    try:
        engine = _existing_projects_engine()
        if engine is None:
            return None
        with engine.connect() as conn:
            return project_access_service.reader_access_digest(conn, context)
    except Exception:
        logger.warning("Reader access digest unavailable", exc_info=True)
        return None


def _accessible_project_scope_ids_for_context(conn, context) -> list[str] | None:
    """Return a principal's readable Project scopes; managers need no SQL filter."""
    from storage import project_access_service

    if context is None or _has_runtime_management_access(context):
        return None
    return sorted(
        project_access_service.project_scope_id(project_id)
        for project_id in project_access_service.accessible_project_ids(conn, context)
    )


def _hidden_bot_session_ids(conn, context) -> list[str]:
    """Bot Sessions this reader may not see: all of them for a non-Owner, a removed Bot's for the Owner."""
    from core.bots import hidden_bot_session_ids

    return hidden_bot_session_ids(conn, context)


def _request_accessible_project_scope_ids(conn) -> list[str] | None:
    return _accessible_project_scope_ids_for_context(
        conn,
        getattr(g, "authorization_context", None),
    )


@app.route("/api/global-prompts", methods=["GET"])
def global_prompts_get():
    """Read every backend's *global* instructions file for the editor.

    The global twin of the per-project AGENTS.md editor: each backend's
    user-level prompt file (vibey→~/.avibe/AGENTS.md, claude→~/.claude/CLAUDE.md,
    codex→~/.codex/AGENTS.md, opencode→~/.config/opencode/AGENTS.md) that it
    puts ahead of every system prompt.
    """
    from vibe.global_agents_md import read_all_global_agents_md

    return jsonify({"backends": read_all_global_agents_md()})


@app.route("/api/global-prompts", methods=["PUT"])
def global_prompts_save():
    """Write content to one or more backends' global instructions files.

    Body ``{"content": str, "backends": ["claude", ...]}``: a single id backs
    per-backend Save, the full set backs one-click Sync. Unknown ids are
    rejected before any write so a bad request can't half-apply.
    """
    from vibe.global_agents_md import write_many_global_agents_md

    payload = request.json or {}
    content = payload.get("content")
    if content is None:
        return jsonify({"error": "content is required"}), 400
    backends = payload.get("backends")
    if not isinstance(backends, list) or not backends:
        return jsonify({"error": "backends must be a non-empty list"}), 400
    try:
        result = write_many_global_agents_md(backends, str(content))
    except ValueError as err:
        return jsonify({"error": str(err)}), 400
    return jsonify({"ok": True, "backends": result})


@app.route("/api/browse/mkdir", methods=["POST"])
async def browse_mkdir():
    """Create a new folder for the directory picker.

    Used by the workbench folder picker's "New Folder" button. Errors
    when the target already exists so the UI never silently selects
    someone else's data dir.
    """

    from core.file_browser_work import BrowserTimeout, file_work
    from storage import projects_service
    from vibe import ui_files_routes

    payload = request.json or {}
    path = (payload.get("path") or "").strip()
    if not path:
        return jsonify({"error": "path is required"}), 400
    try:
        resolved = await file_work(projects_service.make_directory, path, write=True)
    except BrowserTimeout as exc:
        return ui_files_routes._file_browser_error_response(exc)
    except FileExistsError:
        return jsonify({"error": f"Folder already exists: {path}"}), 409
    except OSError as err:
        return jsonify({"error": str(err)}), 400
    return jsonify({"path": resolved}), 201


# =============================================================================
# Workbench: Sessions + Messages + Inbox
# =============================================================================
# All endpoints below talk directly to the SQLite store via the workbench
# service modules — ORM all the way down, no CLI shell-outs.
# ``project_id`` (short ``proj_<hex>`` form) is the public id; we expand to
# the full scope_id ``avibe::project::proj_xxx`` inside.


def _project_to_scope_id(project_id: str) -> str:
    return f"avibe::project::{project_id}"


@app.get("/api/topic-list", include_in_schema=False)
@app.get("/api/topic-list/page", include_in_schema=False)
@app.get("/api/topic-list/search", include_in_schema=False)
@app.get("/api/topic-list/row/{session_id}", include_in_schema=False)
async def topic_list_read(starlette_request: FastAPIRequest):
    from storage import topic_list

    async def handler():
        context = _request_authorization_context()
        if not context or not context.can_read_instance:
            return jsonify({"code": "forbidden"}), 403
        args = starlette_request.query_params
        sid = starlette_request.path_params.get("session_id")

        def read(conn):
            # SQLite's legacy transaction mode doesn't BEGIN on SELECT. Pin
            # permission checks, sort keys, counts and message bodies together.
            conn.exec_driver_sql("BEGIN")
            if sid is not None:
                return topic_list.read_row(conn, context, sid)
            if starlette_request.url.path.endswith("/page"):
                if "partner" in args:
                    if "place" in args:
                        raise topic_list.ListError(400, "invalid_place")
                    return topic_list.partner_page(conn, context, args["partner"],
                                                   limit=args.get("limit", "3"), cursor=args.get("cursor"))
                return topic_list.snapshot(conn, context, place=args.get("place", ""),
                                           limit=args.get("limit", "30"), cursor=args.get("cursor"))
            if starlette_request.url.path.endswith("/search"):
                return topic_list.search(conn, context, q=args.get("q", ""),
                                         limit=args.get("limit", "12"), exclude=args.get("exclude") or None)
            return topic_list.snapshot(conn, context, opened=args.getlist("open"))

        try:
            return jsonify(await _session_db(lambda: _projects_engine().connect(), read))
        except topic_list.ListError as exc:
            return jsonify({"code": exc.code}), exc.status

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.get("/api/archived-chats", include_in_schema=False)
async def archived_chats_read(starlette_request: FastAPIRequest):
    from storage import topic_list

    async def handler():
        context = _request_authorization_context()
        if not context or not context.can_read_instance:
            return jsonify({"code": "forbidden"}), 403
        args = starlette_request.query_params

        def read(conn):
            conn.exec_driver_sql("BEGIN")  # pin roles, count, keys and blockers together
            return topic_list.archived_chats(
                conn,
                context,
                limit=args.get("limit", "30"),
                cursor=args.get("cursor"),
                q=args.get("q"),
            )

        try:
            return jsonify(await _session_db(lambda: _projects_engine().connect(), read))
        except topic_list.ListError as exc:
            return jsonify({"code": exc.code}), exc.status

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.route("/api/sessions", methods=["GET"])
def sessions_list():
    from core.services import sessions as workbench_sessions_service

    project_id = request.args.get("project_id")
    scope_id = _project_to_scope_id(project_id) if project_id else None
    status = request.args.get("status") or "active"
    try:
        limit = int(request.args.get("limit") or 50)
    except (TypeError, ValueError):
        limit = 50
    before_id = request.args.get("before_id") or None
    # ``q`` powers the chat composer ``#``-mention global title search.
    title_query = request.args.get("q") or None
    unscoped = request.args.get("unscoped") == "1"

    engine = _projects_engine()
    with track_read_op("ui_sessions_list") as span, engine.connect() as conn:
        result = workbench_sessions_service.list_sessions(
            conn,
            unscoped=unscoped,
            scope_id=scope_id,
            status=status,
            limit=limit,
            before_id=before_id,
            title_query=title_query,
            authorization_context=getattr(g, "authorization_context", None),
        )
        span.rows = len(result.get("sessions") or ())
    return jsonify(result)


@app.route("/api/workbench/projects-bootstrap", methods=["GET"])
@track_read_op("ui_sessions_list")
def workbench_projects_bootstrap():
    """Projects tree payload with optional first/restored session pages.

    The sidebar and mobile projects page share one provider. This endpoint lets
    that provider refresh projects and any already-expanded project windows with
    one tunnel round-trip, while preserving the dedicated `/api/sessions`
    endpoint for normal pagination.
    """
    from core.services import sessions as workbench_sessions_service
    from storage import projects_service

    include_archived = request.args.get("include_archived") in {"1", "true", "yes"}
    status = request.args.get("status") or "active"
    try:
        limit = int(request.args.get("limit") or 8)
    except (TypeError, ValueError):
        limit = 8
    project_ids = [value.strip() for value in request.args.getlist("project_id") if value.strip()]

    engine = _projects_engine()
    with engine.connect() as conn:
        authorization_context = getattr(g, "authorization_context", None)
        projects = projects_service.list_projects(
            conn,
            include_archived=include_archived,
            navigation_order=True,
            authorization_context=authorization_context,
        )
        project_id_set = {project["id"] for project in projects}
        sessions: dict[str, Any] = {}
        for project_id in project_ids:
            if project_id not in project_id_set:
                continue
            sessions[project_id] = workbench_sessions_service.list_sessions(
                conn,
                scope_id=_project_to_scope_id(project_id),
                status=status,
                limit=limit,
                authorization_context=authorization_context,
            )
    return jsonify({"projects": projects, "sessions": sessions})


@app.route("/api/sessions", methods=["POST"])
def sessions_create():
    from core.services import sessions as workbench_sessions_service
    from storage.configured_assistants import ConfiguredAssistantRefusal
    from vibe.sse_broker import broker

    payload = request.json or {}
    from storage import empty_topic

    reuse_empty = bool(payload.get("reuse_empty"))
    opened_empty = bool(payload.get("opened_empty") or reuse_empty)
    raw_exclude = payload.get("exclude_session_ids")
    exclude_ids = (
        tuple(item.strip() for item in raw_exclude[:64] if isinstance(item, str) and item.strip())
        if isinstance(raw_exclude, list)
        else ()
    )
    if 'partner' in payload and payload.get('project_id') is not None and not isinstance(payload['project_id'], str):
        return jsonify({'code': 'invalid_project'}), 400
    project_id = (payload.get("project_id") or "").strip()
    agent_backend = (payload.get("agent_backend") or "").strip()
    agent_id = payload.get("agent_id")
    agent_name = payload.get("agent_name")
    if 'partner' in payload:
        from storage import topic_list
        from storage.topic_list import ListError
        context = _request_authorization_context()
        try:
            with _projects_engine().begin() as conn:
                session = topic_list.create(
                    conn,
                    context,
                    payload['partner'],
                    project_id or None,
                    opened_empty=opened_empty,
                    reuse_empty=reuse_empty,
                    exclude_ids=exclude_ids,
                )
        except ListError as exc:
            return jsonify({'code': exc.code}), exc.status
        except LookupError as exc:
            return jsonify({'code': str(exc)}), 409
        activity = {'session_id': session['id'], 'scope_id': session['scope_id'], 'event': 'created'}
        if opened_empty and empty_topic.opened_empty_by(session.get('metadata')) is not None:
            activity['only_user_key'] = empty_topic.creator_key(context)
        broker.publish('session.activity', activity)
        return jsonify(session), 201
    root = "project_id" in payload and payload["project_id"] is None
    if not project_id and not root:
        return jsonify({"error": "project_id is required"}), 400
    # When the caller doesn't pin a backend/agent (a plain "new chat"), leave
    # agent_backend empty rather than stamping a concrete backend onto the
    # session. A stamped backend is treated by message_handler as an explicit
    # legacy override and bypasses resolve_vibe_agent_for_context(), so the
    # user's configured default Vibe Agent (and its model/system prompt) would
    # be ignored. Leaving it empty lets the shared resolver pick the default
    # Vibe Agent — including default_agent_name — at dispatch time.

    scope_id = None if root else _project_to_scope_id(project_id)
    metadata = dict(payload.get("metadata")) if isinstance(payload.get("metadata"), dict) else {}
    empty_topic.strip_client_markers(metadata)
    auth_context = getattr(g, "authorization_context", None)
    has_explicit_settings = bool(
        (payload.get("title") or "").strip()
        or payload.get("model") is not None
        or payload.get("reasoning_effort") is not None
        or payload.get("speed") is not None
        or payload.get("agent_variant") is not None
    )
    allow_empty_lifecycle = opened_empty and not has_explicit_settings
    if allow_empty_lifecycle:
        empty_topic.stamp_opened_empty(metadata, auth_context)
    engine = _projects_engine()
    try:
        with engine.begin() as conn:
            from storage.agent_session_rows import reserve_write_lock

            reserve_write_lock(conn)
            workdir = None
            if root:
                from core.vibe_agents import ensure_default_agent_access
                from storage import sessions_service

                context = getattr(g, "authorization_context", None)
                if not _has_runtime_management_access(context):
                    raise workbench_sessions_service.ProjectAccessDeniedError
                if not agent_id and not agent_name:
                    default = ensure_default_agent_access(conn, user_context=context)
                    if default is None:
                        return _coded_error_response(
                            "root_chat_default_agent_missing", t("error.rootChatDefaultAgentMissing", _request_ui_language()), 404,
                        )
                    agent_id = default.id
            if agent_id or agent_name:
                identity = _workbench_selected_identity(conn, None if root else project_id, agent_id, agent_name)
                agent_id = identity["id"]
                agent_name = identity["name"]
                agent_backend = identity["backend"]
            if root:
                from config.workdirs import ensure_workdir

                try:
                    workdir = sessions_service.root_chat_workdir()
                    ensure_workdir(workdir)
                except (OSError, RuntimeError) as err:
                    return _coded_error_response(
                        "root_chat_workdir_unavailable", t("error.rootChatWorkdirUnavailable", _request_ui_language()),
                        403 if isinstance(err, PermissionError) else 500,
                    )
            reused_id = None
            if reuse_empty and allow_empty_lifecycle:
                from sqlalchemy import and_, select
                from storage import project_access_service as _pas
                from storage.agent_session_rows import normalize_workdir, snapshot_scope_workdir
                from storage.models import agents, scope_settings, scopes

                reuse_agent_id, reuse_agent_name, reuse_agent_backend = agent_id, agent_name, (agent_backend or None)
                reuse_agent_variant = payload.get("agent_variant")
                reuse_model = None
                reuse_reasoning_effort = None
                expected_workdir = normalize_workdir(workdir) if root else None
                skip_reuse = False
                if not root:
                    if conn.scalar(select(scopes.c.id).where(scopes.c.id == scope_id)) is None:
                        raise workbench_sessions_service.ProjectNotFoundError(project_id)
                    if not _pas.can_chat_project(conn, auth_context, project_id):
                        raise workbench_sessions_service.ProjectAccessDeniedError
                    if not _pas.is_active_project(conn, project_id):
                        raise workbench_sessions_service.ProjectArchivedError(project_id)
                    expected_workdir = snapshot_scope_workdir(conn, scope_id) or normalize_workdir(os.getcwd())
                    # Mirror create_session's Project default inheritance (outerjoin enabled agents
                    # for backend, since Project settings write scope_settings.agent_name). If the
                    # advisory default is inaccessible to this caller, fall through to create_session's
                    # own access-fallback logic instead of refusing the request with 403.
                    if not reuse_agent_id and not reuse_agent_name and not reuse_agent_backend:
                        proj_default = conn.execute(
                            select(
                                scope_settings.c.agent_name,
                                agents.c.backend.label("agent_backend"),
                                scope_settings.c.agent_variant,
                                scope_settings.c.model,
                                scope_settings.c.reasoning_effort,
                            )
                            .select_from(
                                scope_settings.outerjoin(
                                    agents,
                                    and_(
                                        agents.c.name == scope_settings.c.agent_name,
                                        agents.c.enabled == 1,
                                        agents.c.archived_at.is_(None),
                                    ),
                                )
                            )
                            .where(scope_settings.c.scope_id == scope_id)
                        ).first()
                        if proj_default and proj_default.agent_name and proj_default.agent_backend:
                            try:
                                resolved = _workbench_selected_identity(conn, project_id, None, proj_default.agent_name)
                                reuse_agent_id = resolved["id"]
                                reuse_agent_name = resolved["name"]
                                reuse_agent_backend = resolved["backend"]
                            except LookupError:
                                reuse_agent_name = proj_default.agent_name
                                reuse_agent_backend = proj_default.agent_backend
                            except (PermissionError, ConfiguredAssistantRefusal):
                                skip_reuse = True
                            if not skip_reuse:
                                if reuse_agent_variant is None:
                                    reuse_agent_variant = proj_default.agent_variant
                                reuse_model = proj_default.model
                                reuse_reasoning_effort = proj_default.reasoning_effort
                if not skip_reuse:
                    expected_variant = reuse_agent_variant or reuse_agent_backend or "default"
                    reused_id = empty_topic.find_reusable(
                        conn,
                        auth_context,
                        scope_id=scope_id,
                        partner_agent_id=None,
                        agent_id=reuse_agent_id,
                        agent_name=reuse_agent_name,
                        agent_backend=reuse_agent_backend,
                        expected_agent_variant=expected_variant,
                        expected_model=reuse_model,
                        expected_reasoning_effort=reuse_reasoning_effort,
                        expected_workdir=expected_workdir,
                        exclude_ids=exclude_ids,
                    )
            if reused_id is not None:
                session = workbench_sessions_service.get_session(
                    conn, reused_id, authorization_context=auth_context,
                )
            else:
                session = workbench_sessions_service.create_session(
                    conn,
                    scope_id=scope_id,
                    workdir_prepared=root,
                    agent_backend=agent_backend,
                    agent_id=agent_id,
                    agent_name=agent_name,
                    agent_variant=payload.get("agent_variant"),
                    model=payload.get("model"),
                    reasoning_effort=payload.get("reasoning_effort"),
                    title=payload.get("title"),
                    workdir=workdir,
                    metadata=metadata,
                    speed=payload.get("speed"),
                    authorization_context=auth_context,
                )
                if allow_empty_lifecycle:
                    empty_topic.record_opened_empty(conn, auth_context, session)
    except ConfiguredAssistantRefusal as err:
        return _assistant_refusal_response(err, starting=True)
    except workbench_sessions_service.ProjectNotFoundError as err:
        return _coded_error_response(err.code, t("error.projectNotFound", _request_ui_language()), 404)
    except LookupError as err:
        return jsonify({"error": str(err)}), 404
    except ValueError as err:
        return jsonify({"error": str(err)}), 400
    except workbench_sessions_service.ProjectAccessDeniedError as err:
        code = err.code
        message = _topic_list_web_t(
            "error.projectAccessDenied",
            _request_ui_language(),
        )
        return _coded_error_response(code, message, 403)
    except workbench_sessions_service.ProjectArchivedError as err:
        # 409 like ``session_archived``: the project is there and the caller may use
        # it, but its archived state refuses the write. 403 stays for access.
        return _coded_error_response(
            err.code,
            _topic_list_web_t(
                "error.projectArchived",
                _request_ui_language(),
            ),
            409,
        )
    except PermissionError as err:
        return jsonify({"error": str(err)}), 403
    activity = {"session_id": session["id"], "scope_id": session["scope_id"], "event": "created"}
    if opened_empty and empty_topic.opened_empty_by(session.get("metadata")) is not None:
        activity["only_user_key"] = empty_topic.creator_key(auth_context)
    broker.publish("session.activity", activity)
    return jsonify(session), 201


@app.route("/api/desktop-mini/session", methods=["POST"])
def desktop_mini_session_ensure():
    """The caller's desktop mini conversation with the built-in Agent, created on first use.

    Interim rule until sessions get a built-in ``main`` type: see
    docs/plans/2026-10-12-desktop-mini-main-agent.md §10.1.
    """
    from core.services import sessions as workbench_sessions_service
    from core.vibe_agents import VibeAgentAccessError, VibeAgentStore
    from storage.workbench_sessions_service import NoChatProjectError, ensure_desktop_mini_session
    from vibe.sse_broker import broker

    store = VibeAgentStore(track_changes=False)
    try:
        vibey = store.get_builtin_default_agent_for_backend("vibey")
    finally:
        store.close()
    lang = _request_ui_language()
    if vibey is None:
        return _coded_error_response("builtin_agent_unavailable", t("desktopMini.builtinAgentUnavailable", lang), 409)
    authorization_context = getattr(g, "authorization_context", None)
    engine = _projects_engine()
    try:
        with engine.begin() as conn:
            session = ensure_desktop_mini_session(
                conn,
                agent_name=vibey.name,
                title=t("desktopMini.sessionTitle", lang),
                authorization_context=authorization_context,
            )
            can_chat = _session_can_chat(conn, authorization_context, session["id"])
    except NoChatProjectError:
        return _coded_error_response(NoChatProjectError.code, t("desktopMini.noChatProject", lang), 409)
    except (VibeAgentAccessError, workbench_sessions_service.ProjectAccessDeniedError):
        return _coded_error_response(
            "project_access_denied",
            _topic_list_web_t(
                "error.projectAccessDenied",
                lang,
            ),
            403,
        )
    broker.publish("session.activity", {"session_id": session["id"], "scope_id": session["scope_id"], "event": "created"})
    return jsonify({**session, "capabilities": {"can_chat": can_chat}})


def _main_bot_unavailable_code(exc: Exception) -> str | None:
    from core.bots import BotError
    from storage.workbench_sessions_service import MainSessionArchivedError, MainSessionInvariantError

    if isinstance(exc, (MainSessionArchivedError, MainSessionInvariantError)):
        return exc.code
    if isinstance(exc, BotError) and exc.code == "bot_main_unavailable":
        return "builtin_agent_unavailable"
    return None


def _main_bot_conflict(code: str):
    key = {
        "builtin_agent_unavailable": "desktopMini.builtinAgentUnavailable",
        "main_session_archived": "desktopMini.mainSessionArchived",
        "main_session_invalid": "desktopMini.mainSessionInvalid",
    }[code]
    return _coded_error_response(code, t(key, _request_ui_language()), 409)


@app.route("/api/sessions/main", methods=["GET"])
@binding_notice.then_tell
def sessions_main():
    """Return the main Bot's ``ses_main``, creating it on first use (``docs/plans/bots.md`` D9)."""

    from core.bots import BotError, BotService
    from core.services import sessions as workbench_sessions_service
    from core.vibe_agents import VibeAgentAccessError
    from vibe.authorization import InstanceAuthorizationError
    from storage.workbench_sessions_service import (
        MAIN_SESSION_ID,
        MainSessionArchivedError,
        MainSessionInvariantError,
    )

    lang = _request_ui_language()
    authorization_context = getattr(g, "authorization_context", None)
    try:
        with BotService() as service:
            service.ensure_main_bot(authorization_context=authorization_context)
        engine = _projects_engine()
        with engine.connect() as conn:
            session = workbench_sessions_service.get_session(
                conn, MAIN_SESSION_ID, authorization_context=authorization_context
            )
    except InstanceAuthorizationError:
        return jsonify(
            {"ok": False, "error": "instance_access_forbidden", "required_role": "owner"}
        ), 403
    except BotError:
        return _main_bot_conflict("builtin_agent_unavailable")
    except (VibeAgentAccessError, workbench_sessions_service.ProjectAccessDeniedError):
        return _coded_error_response("project_access_denied", t("error.projectAccessDenied", lang), 403)
    except (MainSessionArchivedError, MainSessionInvariantError) as exc:
        return _main_bot_conflict(exc.code)
    return jsonify(
        {
            "session": session,
            "capabilities": {
                "can_chat": bool(getattr(authorization_context, "can_chat", False)),
            },
        }
    )


def _bot_manager_context():
    from vibe.authorization import require_instance_role

    return require_instance_role(getattr(g, "authorization_context", None), "member")


def _bot_owner_context():
    """Voice hardware alone, until the switches open (tests/test_owner_only.py)."""
    from vibe.authorization import require_instance_role

    return require_instance_role(getattr(g, "authorization_context", None), "owner")


def _session_fork_error_response(err: Exception, *, topic_list: bool = False):
    """Map a ``SessionForkError`` to its machine code, in the STRUCTURED body.

    ``session_archived`` here is the same terminal fact the PATCH route answers, so it
    must reach the Web UI's shared archived-session convergence the same way: the flat
    shape this used to emit fed the human sentence to callers as the code, which left
    ``archivedConflictSessionId`` blind and every mutating control live after a
    permanent refusal. See ``_coded_error_response`` — every code here needs the same
    treatment, so the whole mapping goes through it rather than one patched branch.
    """
    from core.services import settings as settings_service
    from core.services.session_fork import (
        SESSION_AGENT_UNAVAILABLE_CODE,
        SESSION_AGENT_UNAVAILABLE_I18N_KEY,
    )

    message = str(err)
    if getattr(err, "code", None) == SESSION_AGENT_UNAVAILABLE_CODE:
        lang = settings_service.load_config_or_default().language
        key = SESSION_AGENT_UNAVAILABLE_I18N_KEY
        return _coded_error_response(
            SESSION_AGENT_UNAVAILABLE_CODE,
            _topic_list_web_t(f"{key}.message", lang, topic_list=topic_list),
            409,
            hint=t(f"{key}.hint", lang),
            **getattr(err, "details", {}),
        )
    if "id not found" in message:
        return _coded_error_response("session_not_found", message, 404)
    if "is archived" in message:
        return _coded_error_response("session_archived", message, 409)
    if "no native session id" in message:
        return _coded_error_response("session_not_bound", message, 409)
    if "backend cannot be forked" in message:
        return _coded_error_response("session_backend_unsupported", message, 409)
    if "backend does not match" in message:
        return _coded_error_response("session_backend_mismatch", message, 409)
    return _coded_error_response("session_fork_failed", message, 400)


async def _session_turn_state_for_fork(session_id: str) -> dict[str, bool]:
    """Authoritative best-effort live turn check for fork trimming.

    ``agent_status`` can be stale after crashes/restarts. Treat any live
    in-flight turn as a trim candidate; backend-specific reservation code then
    verifies whether a safe native boundary exists before it persists trim
    metadata.
    """

    from vibe import internal_client

    try:
        turn_result = await internal_client.turn_state(session_id)
    except (internal_client.InternalServerUnavailable, internal_client.InternalServerTimeout):
        return {"in_flight": False, "native_turn_started": False}
    body = turn_result.get("body") or {}
    in_flight = bool(body.get("in_flight"))
    native_turn_started = bool(body.get("native_turn_started"))
    return {
        "in_flight": in_flight,
        "native_turn_started": native_turn_started,
        "trim_latest_running_turn": in_flight,
    }


def _reserve_forked_session_for_ui(
    session_id: str,
    *,
    trim_latest_running_turn: bool,
    native_turn_started: bool,
    authorization_context,
) -> dict:
    from core.services import sessions as workbench_sessions_service
    from core.services import settings as settings_service
    from core.services.session_fork import reserve_forked_session

    title_lang = settings_service.load_config_or_default().language
    result = reserve_forked_session(
        source_session_id=session_id,
        title_lang=title_lang,
        trim_latest_running_turn=trim_latest_running_turn,
        native_turn_started=native_turn_started,
        authorization_context=authorization_context,
    )
    engine = _projects_engine()
    with engine.connect() as conn:
        return workbench_sessions_service.get_session(
            conn,
            result.session_id,
            authorization_context=authorization_context,
        )


@app.route("/api/sessions/<session_id>/fork", methods=["POST"])
async def sessions_fork(session_id: str):
    from core.services.session_fork import SessionForkError
    from vibe.sse_broker import broker

    try:
        authorization_context = getattr(g, "authorization_context", None)
        fork_turn_state = await _session_turn_state_for_fork(session_id)
        session = await asyncio.to_thread(
            _reserve_forked_session_for_ui,
            session_id,
            trim_latest_running_turn=bool(fork_turn_state.get("trim_latest_running_turn")),
            native_turn_started=bool(fork_turn_state.get("native_turn_started")),
            authorization_context=authorization_context,
        )
    except SessionForkError as err:
        return _session_fork_error_response(err, topic_list=True)
    except LookupError as err:
        # Same coded shape as the branch above: this is the same route answering the
        # same ``session_not_found`` code from a different exception type.
        return _coded_error_response("session_not_found", str(err), 404)

    broker.publish("session.activity", {"session_id": session["id"], "scope_id": session["scope_id"], "event": "created"})
    return jsonify(session), 201


async def _person_of(session_id: str) -> str | None:
    """Whose Turn, queue, model and memory a chat has: its own Session's, or its partner's in a topic."""
    if not is_partner_topic(session_id):
        return session_id
    from storage.rooms import person_of

    return await _session_db(lambda: _projects_engine().connect(), person_of, session_id)


def _for_room(body: dict, session_id: str) -> dict:
    """The controller answers for the person. The page asked for this room, and knows only the shown ids."""
    ids = {key: shown_id(body[key]) for key in ("delivery_id", "message_id") if isinstance(body.get(key), str)}
    return {**body, **ids, **({"session_id": session_id} if "session_id" in body else {})}


def _nobody_there():
    """The partner of this topic was removed. What was said stays readable."""
    return jsonify({"ok": False, "code": "bot_unavailable"}), 409


def _session_can_chat(conn, authorization_context, session_id: str) -> bool:
    """Project-level chat grant for this principal on this session.

    Same rule as session bootstrap: the effective project role must be editor.
    """
    from storage import project_access_service

    return bool(authorization_context and project_access_service.can_chat_session(
        conn, authorization_context, session_id, bot_conversation=True,
    ))


@app.route("/api/sessions/<session_id>", methods=["GET"])
def sessions_get(session_id: str):
    from core.services import sessions as workbench_sessions_service

    authorization_context = getattr(g, "authorization_context", None)
    engine = _projects_engine()
    try:
        with engine.connect() as conn:
            session = workbench_sessions_service.get_session(
                conn,
                session_id,
                authorization_context=authorization_context,
                bot_conversation=True,
            )
            return jsonify(
                {
                    **session,
                    "capabilities": {
                        "can_chat": _session_can_chat(
                            conn, authorization_context, session_id
                        ),
                    },
                }
            )
    except LookupError as err:
        return jsonify({"error": str(err)}), 404


def _session_runtime_projection(
    body: dict[str, Any] | None,
    *,
    pending_input_count: int | None = None,
    controller_available: bool | None = True,
    authorization_context=None,
    shared_bot: bool = False,
) -> dict[str, Any]:
    """Normalize the controller's orthogonal Session runtime axes for the UI."""

    payload = body if isinstance(body, dict) else {}
    raw_foreground = str(payload.get("foreground") or "").strip()
    if raw_foreground not in {"idle", "running"}:
        if controller_available is None:
            foreground = "unknown"
        else:
            foreground = "running" if bool(payload.get("in_flight")) else "idle"
    else:
        foreground = raw_foreground

    raw_connection = str(payload.get("connection") or "").strip()
    if raw_connection not in {"connected", "reconnecting", "disconnected", "unknown"}:
        raw_connection = "disconnected" if controller_available is False else "unknown"

    if pending_input_count is None:
        try:
            pending_input_count = max(0, int(payload.get("pending_input_count") or 0))
        except (TypeError, ValueError):
            pending_input_count = 0
    try:
        pending_output_count = max(
            0,
            int(payload.get("pending_activity_output_count") or 0),
        )
    except (TypeError, ValueError):
        pending_output_count = 0
    raw_activities = payload.get("background_activities")
    activities = (
        [dict(item) for item in raw_activities if isinstance(item, dict)]
        if isinstance(raw_activities, list)
        else []
    )
    if shared_bot:
        activities = []
        pending_output_count = pending_input_count = 0
    elif authorization_context is not None and not authorization_context.has_role("member"):
        activities = [
            item for item in activities if item.get("item_kind") == "backend_activity"
        ]
    projection: dict[str, Any] = {
        # Retained as a read-only compatibility alias for older clients.
        "in_flight": None if foreground == "unknown" else foreground == "running",
        "foreground": foreground,
        "native_turn_started": bool(payload.get("native_turn_started")),
        "pending_input_count": pending_input_count,
        "background_activities": activities,
        "pending_activity_output_count": pending_output_count,
        "connection": raw_connection,
    }
    backend = str(payload.get("backend") or "").strip()
    if backend:
        projection["backend"] = backend
    waits = payload.get("model_recovery")
    if foreground == "running" and isinstance(waits, list) and not shared_bot:
        from core.handlers.model_hub.retry import ENGINE_HAS_NO_ROOM, ENGINE_MISSING

        # The page draws neither the provider nor the reason, so neither leaves this computer. That the engine
        # is still being fetched, or finds no room, is no provider's matter, and has words of its own on the page.
        projection["model_recovery"] = [
            {**wait, "source_id": None, "reason": wait.get("reason") if wait.get("reason") in {ENGINE_MISSING, ENGINE_HAS_NO_ROOM} else None}
            for wait in waits if isinstance(wait, dict)
        ]
    return projection


def _active_unmaterialized_input(conn, session_id: str, authorization_context=None) -> dict[str, Any] | None:
    """Project the active claimed Delivery as a temporary transcript row."""

    from storage import message_deliveries
    from storage.sender_identity import attach_sender_labels

    turn = message_deliveries.active_turn(conn, place(conn, session_id).person)
    if turn is None:
        return None
    payload = message_deliveries.claimed_workbench_message_payload(
        conn,
        str(turn["id"]),
    )
    if not _queue_item_for_context(conn, session_id, payload, authorization_context):
        return None
    from storage.messages_service import left_out

    if left_out(conn, session_id, payload["type"], authorization_context):
        return None
    payload = message_deliveries.public_delivery_payload(payload, conn, authorization_context)
    payload.update(
        projection="claimed_delivery",
        delivered_at=turn.get("started_at") or turn.get("created_at"),
        read_at=None,
    )
    # This row joins a transcript whose durable rows were already enriched by
    # ``messages_service``, so it has to carry the same identity fields or the
    # sender would appear only once the Delivery materializes. Attached after
    # the public projection, which rewrites metadata rather than allow-listing
    # fields.
    return attach_sender_labels(conn, [payload])[0]


def _append_active_input(
    messages_result: dict[str, Any],
    active_input: dict[str, Any] | None,
) -> dict[str, Any]:
    """Keep a claimed input visible until native acceptance materializes it."""

    if active_input is None:
        return messages_result
    current = list(messages_result.get("messages") or [])
    if any(str(row.get("id") or "") == str(active_input["id"]) for row in current):
        return messages_result
    current.append(active_input)
    current.sort(
        key=lambda row: (
            str(row.get("delivered_at") or row.get("created_at") or ""),
            str(row.get("id") or ""),
        )
    )
    return {**messages_result, "messages": current}


@app.route("/api/sessions/<session_id>/bootstrap", methods=["GET"])
async def sessions_bootstrap(session_id: str):
    """First-screen payload for the Workbench Chat page.

    This combines the read-only resources ChatPage needs on initial load so a
    remote UI does not pay one tunnel round-trip per independent widget.
    Reconnect/gap recovery still uses the smaller dedicated endpoints so those
    reads can bypass cache precisely.
    """
    from vibe import internal_client

    authorization_context = getattr(g, "authorization_context", None)
    # turn_state can repair a running projection. Even for owners, resolve
    # existence and access before dispatching any controller work.
    try:
        session = await asyncio.to_thread(_bootstrap_session, session_id, authorization_context)
    except LookupError as err:
        return jsonify({"error": str(err)}), 404

    async def runtime():
        if (person := await _person_of(session_id)) is None:
            return {}, True
        try:
            turn_result = await internal_client.turn_state(person)
            return turn_result.get("body") or {}, True
        except internal_client.InternalServerUnavailable:
            return None, False
        except internal_client.InternalServerTimeout:
            return None, None

    turn_task = asyncio.create_task(runtime())
    read_task = asyncio.create_task(asyncio.to_thread(_read_session_bootstrap, session_id, authorization_context, session))
    try:
        (payload, shared_bot), (turn_body, controller_available) = await asyncio.gather(
            asyncio.shield(read_task), asyncio.shield(turn_task),
        )
    except BaseException:
        # Cancelling to_thread would discard our handle without stopping SQLite.
        # Cancel only IPC and drain both, even across repeated disconnects.
        turn_task.cancel()
        drain = asyncio.gather(read_task, turn_task, return_exceptions=True)
        while not drain.done():
            try:
                await asyncio.shield(drain)
            except asyncio.CancelledError:
                continue
        raise
    if payload is None:
        return jsonify({'code': 'not_found'}), 404
    payload["turn_state"] = _session_runtime_projection(
        turn_body, pending_input_count=_web_pending_input_count(payload["queued"]),
        controller_available=controller_available, authorization_context=authorization_context,
        shared_bot=shared_bot,
    )
    return jsonify(payload)


def _bootstrap_session(session_id, authorization_context):
    from core.services import sessions as workbench_sessions_service

    with _projects_engine().connect() as conn:
        return workbench_sessions_service.get_session(
            conn, session_id, authorization_context=authorization_context, bot_conversation=True,
        )


_bootstrap_config_cache = None


def _bootstrap_config(authorization_context):
    """Detach the private client template before applying any role redactions."""
    from copy import deepcopy
    from config.platform_registry import platform_descriptors
    from core.services import settings
    from modules.agents import catalog
    from vibe import api

    global _bootstrap_config_cache
    if settings.load_config_or_default is not _default_config_reader or V2Config.load != _DEFAULT_CONFIG_LOAD:
        return _config_payload_for_context(settings.load_config_or_default(), authorization_context)
    try:
        token = V2Config.read_revision_token()
    except FileNotFoundError:
        return _config_payload_for_context(settings.load_config_or_default(), authorization_context)

    # Setup and pairing are presence checks over this config and the static
    # registries. The machine name is live, independent of the file revision.
    hostname = api._system_hostname()
    key = (
        token, hostname, tuple(platform_descriptors()), tuple(catalog.agent_backend_descriptors()),
        api.client_config_payload, V2Config.setup_state, V2Config.platform_catalog, catalog.agent_backend_catalog_payload,
    )
    cached = _bootstrap_config_cache
    if cached is not None and cached[0] == key:
        return _filter_client_config(deepcopy(cached[1]), authorization_context)
    config = settings.load_config_or_default()
    payload = api.client_config_payload(config)
    # Never certify a load racing replacement/deletion as the earlier revision.
    if not config.load_warnings and payload.get("ui", {}).get("system_hostname") == hostname:
        try:
            if V2Config.read_revision_token() is token:
                _bootstrap_config_cache = key, deepcopy(payload)
        except OSError:
            pass
    return _filter_client_config(payload, authorization_context)


@track_read_op("ui_messages_tail")
def _read_session_bootstrap(session_id, authorization_context, session):
    from storage import messages_service
    from storage.agent_session_rows import is_bot_session
    from vibe import api as vibe_api

    engine = _projects_engine()
    with engine.connect() as conn:
        conn.exec_driver_sql('BEGIN')  # The messages, the one a Turn has just taken, and the queue, all of one moment.
        if is_partner_topic(session_id):
            from storage.project_access_service import can_read_partner_history
            if not can_read_partner_history(conn, authorization_context, session_id):
                return None, False
        can_chat = _session_can_chat(conn, authorization_context, session_id)
        shared_bot = bool(authorization_context and not manages(authorization_context) and is_bot_session(conn, place(conn, session_id).person))
        if can_chat:
            accessible_scope_ids = _accessible_project_scope_ids_for_context(conn, authorization_context)
            hidden_session_ids = _hidden_bot_session_ids(conn, authorization_context)
            unread_summary = messages_service.session_unread_summary(
                conn,
                session_id,
                topics=can_read_partner_topic(conn, authorization_context),
                platform="avibe",
                scope_ids=accessible_scope_ids,
                include_visible_bots=bool(authorization_context and authorization_context.can_read_instance),
                hidden_session_ids=hidden_session_ids,
            )
        else:
            unread_summary = {"unread_count": 0, "first_unread_message_id": None}
        details_hidden = messages_service.details_hidden(conn, session_id, authorization_context)
        messages_result = messages_service.list_session_messages(
            conn,
            session_id=session_id,
            limit=50,
            types=messages_service.shown_types(details_hidden),
            authorization_context=authorization_context,
            tail=True,
        )
        counted = messages_service.counted(conn, session_id, details_hidden, authorization_context)
        messages_result = _append_active_input(
            messages_result,
            _active_unmaterialized_input(conn, session_id, authorization_context),
        )
        from storage import message_deliveries

        queued = (
            _web_conversation_queue(conn, session_id, authorization_context)
            if can_chat
            else []
        )
        can_access_draft = can_chat
        draft = (
            message_deliveries.get_draft_state(conn, session_id, authorization_context)
            if can_access_draft
            else None
        )
        restore_points_payload = None
        context_rewrite_payload = None
        if manages(authorization_context):
            try:
                from core.handlers.restore_points import return_available
                from storage import restore_points as restore_points_store

                enabled = bool(restore_points_store.enabled(conn))
                restore_points_payload = {
                    "enabled": enabled,
                    "return_available": enabled and return_available(session),
                }
            except Exception:
                restore_points_payload = {"enabled": False, "return_available": False}
            try:
                from storage import context_rewrite as context_rewrite_store

                context_rewrite_payload = {
                    "enabled": bool(context_rewrite_store.enabled(conn)),
                }
            except Exception:
                context_rewrite_payload = {"enabled": False}

    agents_payload = {"agents": [], "default_agent_name": None}
    if can_chat:
        try:
            # Disabled and archived Agents too: a reply keeps the name of the Agent
            # that wrote it, which may have been disabled since. Pickers offer only
            # enabled ones.
            agents_payload = vibe_api.get_vibe_agents(
                include_disabled=True,
                include_archived=True,
            )
        except Exception:
            logger.exception("sessions_bootstrap: failed to load Vibe Agents")

    try:
        config_payload = _bootstrap_config(authorization_context)
    except Exception:
        logger.exception("sessions_bootstrap: failed to load config")
        config_payload = None

    return {
        "session": session,
        "capabilities": {"can_chat": can_chat},
        "agents": agents_payload.get("agents") or [],
        "default_agent_name": agents_payload.get("default_agent_name"),
        "config": config_payload,
        "messages": messages_result["messages"],
        **counted,
        "next_after_id": messages_result.get("next_after_id"),
        "next_before_id": messages_result.get("next_before_id"),
        "queued": queued,
        "draft": _session_draft_payload(draft) if can_access_draft else {"text": ""},
        "unread_count": unread_summary["unread_count"],
        "first_unread_message_id": unread_summary["first_unread_message_id"],
        **({"restore_points": restore_points_payload} if restore_points_payload is not None else {}),
        **({"context_rewrite": context_rewrite_payload} if context_rewrite_payload is not None else {}),
    }, shared_bot


def _session_archived_response(*, topic_list: bool = False):
    """Shared 409 payload for a write refused because the session is archived.

    The shared ``_coded_error_response`` shape: the code MUST survive the Web UI's
    parser or the read-only convergence never fires at all (see that builder for the
    mechanism this refusal depends on).

    The ``message`` comes from ``vibe/i18n`` (AGENTS.md §6) rather than an English
    literal: direct API/CLI consumers read it verbatim, and a Web UI client without
    the ``errors.session_archived`` key falls back to it too.
    """
    from core.services import sessions as workbench_sessions_service

    if topic_list:
        from config.v2_config import V2Config

        try:
            lang = V2Config.load().language
        except Exception:
            lang = "en"
        message = _topic_list_web_t(workbench_sessions_service.SESSION_ARCHIVED_I18N_KEY, lang, topic_list=True)
    else:
        message = workbench_sessions_service.session_archived_message()
    return _coded_error_response("session_archived", message, 409)


#: The archive/edit refusal's copy: the row exists to receive notices and cannot be
#: torn down or re-labelled. Used by the DELETE and PATCH guards.
RESERVED_SESSION_PROTECTED_I18N_KEY = "harness.notice.workspaceSessionProtected"
# A Bot's Session, ``ses_main`` included (``docs/plans/bots.md`` D5): no archive, no rename.
MAIN_SESSION_PROTECTED_I18N_KEY = "error.bots.sessionProtected"


def _is_bot_session(session_id: str) -> bool:
    """Whether a Bot owns ``session_id`` (``ses_<handle>`` or a promoted chat's kept id)."""
    from storage.agent_session_rows import is_bot_session

    with _projects_engine().connect() as conn:
        return is_bot_session(conn, session_id)


def _bot_handle_for_session(session_id: str) -> str | None:
    """Resolve the Bot handle for ``session_id``, if a Bot owns it."""
    from storage.agent_session_rows import bot_handle_for_session

    with _projects_engine().connect() as conn:
        return bot_handle_for_session(conn, session_id)


def _is_reserved_bot_session(session_id: str) -> bool:
    """Whether a Bot's Session is still reserved from archive: its Bot's Agent was not deleted."""
    from storage.agent_session_rows import is_reserved_bot_session

    with _projects_engine().connect() as conn:
        return is_reserved_bot_session(conn, session_id)
#: The send refusal's copy. A SEPARATE key on purpose: "cannot be archived or modified"
#: is not an answer to "why did my message not send", and the composer's own inert-state
#: notice has to say the same thing this body says.
RESERVED_SESSION_READ_ONLY_I18N_KEY = "harness.notice.workspaceSessionReadOnly"


def _reserved_session_response(i18n_key: str, *, code: str = "reserved_session"):
    """Shared 403 payload for a write refused because the RUNTIME reserves the session.

    Third instance of the same three lines (DELETE teardown, PATCH edit, and now the
    messages POST), so it is extracted rather than copied again. The refusal is 403 and
    not the archive's 409: this is not a lifecycle state the caller could wait out, it is
    a row the caller does not own.

    One ``code`` for all three (``reserved_session``) so a Web UI client resolves one
    ``errors.*`` entry, with the per-verb sentence chosen by ``i18n_key`` — the same split
    the archived refusal uses (global ``errors.session_archived`` plus per-verb
    ``chat.archived.*`` copy). ``storage`` raises the machine ``code`` and carries no
    user-facing text, because the configured language is only resolvable up here.
    """
    from core.services import settings as settings_service

    lang = settings_service.load_config_or_default().language
    return _coded_error_response(code, t(i18n_key, lang), 403)


def _backend_locked_response(err):
    """Shared 409 payload for a rejected cross-backend session change.

    Coded shape for the same reason as the archived 409, and specifically BECAUSE it
    shares a route with it: ``sessions_update`` deliberately answers the terminal
    ``session_archived`` ahead of this *retryable* ``backend_locked`` so a client can
    tell a permanent refusal from one worth retrying — which it cannot do while either
    code is being replaced by its own error sentence. The lock's detail fields stay
    top-level, where their existing consumers read them.
    """
    return _coded_error_response(
        "backend_locked",
        str(err),
        409,
        current_backend=err.current_backend,
        requested_backend=err.requested_backend,
    )


def _backend_supply_blocked(backend: str) -> bool:
    """Whether the Model Hub leaves ``backend`` no model to run on now. Blocking."""
    from config.v2_config import hub_supply_block
    from core.services import settings as settings_service

    return hub_supply_block(backend, settings_service.load_config_or_default().model_hub) is not None


def _builtin_agent_for_backend(backend: str):
    """The backend's enabled built-in Agent, or None. Blocking."""
    from core.vibe_agents import VibeAgentStore

    store = VibeAgentStore(track_changes=False)
    try:
        return store.get_builtin_default_agent_for_backend(backend)
    finally:
        store.close()


async def _backend_switch_preflight(engine, session_id: str, requested_backend, *, require_controller: bool = False):
    """Ask the controller whether the session may change to ``requested_backend``.

    Returns ``(refusal, runtime_idle_through_turn)``: a ready error response, or the
    turn watermark ``update_session`` commits the switch against. The watermark is
    read BEFORE the controller is asked, so the switch commits only if no turn
    started since and the controller's answer still holds then. A BOUND session
    switches by replacing its native conversation, so the old backend's runtime
    must also be settled: a detached background Activity (or its undelivered
    output) would keep working on the replaced conversation. Only the controller
    knows, so an unreachable controller refuses that switch instead of assuming idle,
    as it refuses any switch when ``require_controller``.
    """
    from core.services import sessions as workbench_sessions_service
    from vibe import internal_client

    auth_context = getattr(g, "authorization_context", None)

    def read_watermark(conn):
        return (
            workbench_sessions_service.get_session(conn, session_id, authorization_context=auth_context),
            workbench_sessions_service.latest_session_turn_id(conn, session_id),
        )

    try:
        current, runtime_idle_through_turn = await _session_db(engine.connect, read_watermark)
    except LookupError as err:
        return (jsonify({"error": str(err)}), 404), None
    if str(requested_backend or "") == str(current.get("agent_backend") or "") and not require_controller:
        return None, runtime_idle_through_turn
    bound_switch = bool(current.get("native_session_id")) and bool(current.get("agent_backend"))
    try:
        turn_result = await internal_client.turn_state(session_id)
        turn_body = turn_result.get("body") or {}
        in_flight = bool(turn_body.get("in_flight"))
        runtime_busy = _backend_runtime_busy(turn_body)
    except (internal_client.InternalServerUnavailable, internal_client.InternalServerTimeout):
        if bound_switch or require_controller:
            from core.services import settings as settings_service

            lang = settings_service.load_config_or_default().language
            return _coded_error_response(
                "controller_unavailable", t("errors.sessionControllerUnavailable", lang), 503
            ), None
        in_flight = False
        runtime_busy = False
    if in_flight:
        return _backend_locked_response(
            workbench_sessions_service.SessionBackendLockedError(
                session_id=session_id,
                current_backend=current.get("agent_backend"),
                requested_backend=requested_backend,
            )
        ), None
    if bound_switch and runtime_busy:
        return _backend_busy_response(
            current_backend=current.get("agent_backend"),
            requested_backend=requested_backend,
            topic_list=True,
        ), None
    return None, runtime_idle_through_turn


def _backend_runtime_busy(turn_state: dict) -> bool:
    """Whether the controller reports backend work outside a turn for the session.

    Harness items in the same list (Watches, Tasks, delegated runs) are durable and
    follow the session to its new backend; only process-local backend Activities
    and their unclaimed output belong to the runtime a switch leaves behind.
    """
    activities = turn_state.get("background_activities") or []
    if any(isinstance(item, dict) and item.get("item_kind") == "backend_activity" for item in activities):
        return True
    try:
        return int(turn_state.get("pending_activity_output_count") or 0) > 0
    except (TypeError, ValueError):
        return True


def _backend_busy_response(*, current_backend, requested_backend, topic_list: bool = False):
    """Retryable 409 for a backend switch the old runtime's background work blocks."""
    from core.services import settings as settings_service

    lang = settings_service.load_config_or_default().language
    return _coded_error_response(
        "backend_busy",
        _topic_list_web_t("errors.sessionBackendBusy", lang, topic_list=topic_list),
        409,
        current_backend=current_backend,
        requested_backend=requested_backend,
    )


def _publish_session_update_activity(
    broker,
    *,
    session_id: str,
    session: dict,
    previous_session: dict | None = None,
    became_non_empty: bool = False,
) -> None:
    """Publish one canonical title/placement reconciliation sequence."""
    if became_non_empty:
        broker.publish(
            "session.activity",
            {"session_id": session_id, "scope_id": session.get("scope_id"), "event": "created"},
        )
    broker.publish(
        "session.activity",
        {
            "session_id": session_id,
            "scope_id": session.get("scope_id"),
            "event": "updated",
            "title": session.get("title"),
            "visibility": session.get("visibility"),
            "pinned": bool(session.get("pinned")),
        },
    )
    if previous_session is None:
        return

    previous_scope_id = previous_session.get("scope_id")
    current_scope_id = session.get("scope_id")
    if previous_scope_id != current_scope_id and session.get("visibility") == previous_session.get("visibility") in {"foreground", "topic"}:
        from storage import project_access_service as access

        if all(
            scope is None or access.project_id_from_scope_id(scope) for scope in (previous_scope_id, current_scope_id)
        ):
            broker.publish("session.activity", {
                "event": "moved", "session_id": session_id,
                "project_id": access.project_id_from_scope_id(current_scope_id),
                "previous_project_id": access.project_id_from_scope_id(previous_scope_id),
            })
            return
    placement_changed = (
        previous_scope_id != current_scope_id
        or previous_session.get("visibility") != session.get("visibility")
    )
    if not placement_changed:
        return

    # The current sidebar listener patches title-only `updated` events, then
    # reconciles project windows for ordering activity. Reconcile the old scope
    # to remove the row, and treat a foreground row in its new scope as newly
    # visible so an empty loaded project also fetches it.
    if previous_scope_id and (
        previous_scope_id != current_scope_id or session.get("visibility") == "background"
    ):
        broker.publish(
            "session.activity",
            {
                "session_id": session_id,
                "scope_id": previous_scope_id,
                "event": "user_message",
                "reason": "session_placement_changed",
            },
        )
    if current_scope_id and session.get("visibility") == "foreground":
        broker.publish(
            "session.activity",
            {
                "session_id": session_id,
                "scope_id": current_scope_id,
                "event": "created",
                "reason": "session_placement_changed",
            },
        )


_PERSON_FIELDS = frozenset({"model", "reasoning_effort", "speed"})


@app.route("/api/sessions/<session_id>", methods=["PATCH"])
async def sessions_update(session_id: str):
    from core.services import sessions as workbench_sessions_service
    from core.vibe_agents import AgentIsBotError
    from storage import topic_list
    from storage.workbench_sessions_service import BOT_SESSION_UPDATABLE_FIELDS
    from vibe import internal_client
    from vibe.sse_broker import broker

    payload = request.json or {}
    if is_partner_topic(session_id):
        if payload == {"status": "active"}:
            return await _restore_session(session_id, wrapped=False)
        if not isinstance(payload, dict):
            return jsonify({"code": TOPIC_NOT_RUNNABLE}), 409
        if set(payload) & _PERSON_FIELDS:
            # Whoever answers here has one model in all its rooms.
            if set(payload) - _PERSON_FIELDS:
                return jsonify({"code": TOPIC_NOT_RUNNABLE}), 409
            if (person := await _person_of(session_id)) is None:
                return _nobody_there()
            answer = await sessions_update(person)
            if (answer[1] if isinstance(answer, tuple) else answer.status_code) != 200:
                return answer
            return jsonify(await asyncio.to_thread(_bootstrap_session, session_id, _request_authorization_context()))
        if set(payload) - {"title", "pinned", "project_id", "confirm_shared"}:
            return jsonify({"code": TOPIC_NOT_RUNNABLE}), 409
    if isinstance(payload, dict) and "project_id" in payload:
        context = _request_authorization_context()

        def move():
            binding = position_snapshot()
            with _projects_engine().begin() as conn:
                return topic_list.move(conn, context, session_id, payload, binding)

        try:
            result, event = await asyncio.to_thread(move)
        except topic_list.ListError as exc:
            return jsonify({"code": exc.code}), exc.status
        if event is not None:
            broker.publish("session.activity", event)
        return jsonify(result)
    updatable = {
        key: payload[key]
        for key in (
            "title",
            "agent_id",
            "agent_name",
            "agent_backend",
            "agent_variant",
            "model",
            "reasoning_effort",
            "speed",
            "visibility",
            "pinned",
            "scope_id",
        )
        if key in payload
    }
    if not updatable:
        return jsonify({"error": "no updatable fields supplied"}), 400
    if not set(updatable).issubset(BOT_SESSION_UPDATABLE_FIELDS) and await asyncio.to_thread(_is_bot_session, session_id):
        return _reserved_session_response(
            MAIN_SESSION_PROTECTED_I18N_KEY,
            code="reserved_session",
        )

    engine = await asyncio.to_thread(_projects_engine)
    # Archive is TERMINAL, so it outranks every transient conflict below — most
    # importantly the cross-backend lock preflight, which consults the controller
    # and would answer a retryable ``backend_locked`` for an archived row whose
    # in-flight turn is still unwinding: ``archive_session`` cannot cancel that turn
    # inside its transaction, so the DELETE route commits the archive first and
    # cancels best-effort afterwards (``_archive_cancel_turn``). A stale
    # cross-backend PATCH landing in that window used to have its terminal state
    # masked, leaving the client unable to recognize ``session_archived`` and
    # converge. Short-circuit here so the archive conflict always wins.
    #
    # Same shared write-guard the messages POST uses. A MISSING session reads
    # ``False``, so the 404s below are unchanged, and every non-archived PATCH pays
    # only one indexed read and keeps its existing preflight ordering.
    if await _session_db(engine.connect, workbench_sessions_service.is_session_archived, session_id):
        return _session_archived_response(topic_list=await _topic_copy_for_session(session_id))
    should_check_backend_lock = "agent_backend" in updatable
    requested_backend = updatable.get("agent_backend")
    identity_requested = "agent_id" in updatable or "agent_name" in updatable
    if identity_requested and not (updatable.get("agent_id") or updatable.get("agent_name")):
        updatable["agent_id"] = None
        updatable["agent_name"] = None
    if identity_requested and (updatable.get("agent_id") or updatable.get("agent_name")):
        def read_backend(conn):
            from storage.agent_session_rows import reserve_write_lock

            reserve_write_lock(conn)
            return workbench_sessions_service.require_enabled_agent_identity(
                conn, agent_id=updatable.get("agent_id"), agent_name=updatable.get("agent_name"),
            )["backend"]

        try:
            requested_backend = await _session_db(engine.begin, read_backend)
            should_check_backend_lock = True
        except LookupError as err:
            return jsonify({"error": str(err)}), 404
    # The row's ``agent_status`` lags turn acceptance: ``SessionTurnManager.submit``
    # registers the in-flight gate synchronously, but ``running`` is only written
    # once dispatch starts — so a cross-backend switch landing in that startup
    # window would pass the row-status guard and then be silently undone by the
    # bind-time backend backfill. Consult the controller's authoritative in-flight
    # registry first; an unreachable/slow controller falls through to the
    # row-status guard inside ``update_session`` (best effort).
    runtime_idle_through_turn = None
    if should_check_backend_lock:
        refusal, runtime_idle_through_turn = await _backend_switch_preflight(engine, session_id, requested_backend)
        if refusal is not None:
            return refusal

    def commit_update():
        with engine.begin() as conn:
            from storage.agent_session_rows import reserve_write_lock

            reserve_write_lock(conn)
            if "scope_id" in updatable:
                # The old raw scope edit must not bypass shared confirmation.
                # CLI scope moves use the storage service, not this web route.
                raise topic_list.ListError(400, "invalid_payload")
            if identity_requested and (updatable.get("agent_id") or updatable.get("agent_name")):
                identity = workbench_sessions_service.require_enabled_agent_identity(
                    conn,
                    agent_id=updatable.get("agent_id"),
                    agent_name=updatable.get("agent_name"),
                )
                updatable["agent_id"] = identity["id"]
                updatable["agent_name"] = identity["name"]
                updatable["agent_backend"] = identity["backend"]
                updatable.setdefault("agent_variant", identity["backend"])
            from sqlalchemy import select
            from storage import empty_topic
            from storage.models import agent_sessions

            auth_context = getattr(g, "authorization_context", None)
            was_empty = (
                empty_topic.opened_empty_by(
                    conn.scalar(select(agent_sessions.c.metadata_json).where(agent_sessions.c.id == session_id))
                )
                is not None
            )
            previous_session = (
                workbench_sessions_service.get_session(conn, session_id, authorization_context=auth_context)
                if {"visibility", "scope_id"}.intersection(updatable)
                else None
            )
            session = workbench_sessions_service.update_session(
                conn,
                session_id,
                runtime_idle_through_turn=runtime_idle_through_turn,
                authorization_context=auth_context,
                **updatable,
            )
            became_non_empty = was_empty and empty_topic.opened_empty_by(session.get("metadata")) is None
        return session, previous_session, became_non_empty

    try:
        session, previous_session, became_non_empty = await asyncio.to_thread(commit_update)
    except topic_list.ListError as exc:
        return jsonify({"code": exc.code}), exc.status
    except LookupError as err:
        return jsonify({"error": str(err)}), 404
    except workbench_sessions_service.SessionArchivedError:
        # Archive is terminal — the read-only chat UI relies on this backstop. The
        # short-circuit above already answers the common case; this catches a
        # session archived BETWEEN that read and this write, and keeps the service
        # guard authoritative rather than trusting the route's preflight.
        return _session_archived_response(topic_list=await _topic_copy_for_session(session_id))
    except workbench_sessions_service.ReservedSessionError as err:
        # The reserved workspace-notifications session refuses modification the
        # same way it refuses archive: a flipped visibility or title would
        # un-project the system surface until the next heal. Mirror the DELETE
        # route's 403 + localized copy so the two guards read as one contract.
        return _reserved_session_response(
            MAIN_SESSION_PROTECTED_I18N_KEY
            if await asyncio.to_thread(_is_bot_session, session_id)
            else RESERVED_SESSION_PROTECTED_I18N_KEY,
            code=getattr(err, "code", "reserved_session"),
        )
    except AgentIsBotError as err:
        return _agent_is_bot_response(err.agent_name)
    except ValueError as err:
        return jsonify({"error": str(err)}), 400
    except PermissionError as err:
        return jsonify({"error": str(err)}), 403
    except workbench_sessions_service.SessionBackendLockedError as err:
        # A session is pinned to its backend once it has a conversation (or a
        # running turn); the UI may switch the agent within the same backend,
        # but not across backends.
        return _backend_locked_response(err)
    # Broadcast so other surfaces (e.g. the sidebar session list) reflect the
    # edit live. The local CLI route below uses this same sequence after its
    # out-of-process DB write.
    if "model" in updatable:
        await _wake_quota_after_selection(session_id)
    from vibe.inbox_bridge import publish_bot_update

    handle = await asyncio.to_thread(_bot_handle_for_session, session_id)
    if handle and updatable.keys() & {"model", "reasoning_effort", "speed"}:
        if await asyncio.to_thread(publish_bot_update, handle, from_chat=True):
            return jsonify(session)
    _publish_session_update_activity(
        broker,
        session_id=session_id,
        session=session,
        previous_session=previous_session,
        became_non_empty=became_non_empty,
    )
    return jsonify(session)


async def _wake_quota_after_selection(session_id: str) -> None:
    """An update is a hint, not admission. A missed hint is covered by the delivery scan."""
    from storage.quota_continuations import pending
    from vibe import internal_client

    def parked_id():
        with engine.connect() as conn:
            row = pending(conn, session_id)
            return row["id"] if row and row["state"] == "queued" else None

    try:
        engine = _projects_engine()
        if delivery_id := await asyncio.to_thread(parked_id):
            await internal_client.dispatch_async({"session_id": session_id, "user_message_id": delivery_id}, timeout=1)
    except Exception:
        logger.warning("Quota wake after selection failed")


@app.route("/api/sessions/<session_id>/cli-activity", methods=["POST"])
async def sessions_cli_activity(session_id: str):
    """Internal: a local CLI (e.g. ``vibe session update``) already wrote the DB in
    its own process, so it can't reach this in-process SSE broker. It pings here and
    we re-read the row and broadcast the SAME ``session.activity`` `updated` event the
    Web PATCH emits, so open surfaces (sidebar title, etc.) reflect the change live
    without a refresh. Authed by the local CLI token (see _is_cli_session_activity_request);
    publish-only — never writes — and never exposed to browsers."""
    if not _is_cli_session_activity_request():
        return jsonify({"error": "forbidden"}), 403
    from core.services import sessions as workbench_sessions_service
    from vibe.sse_broker import broker

    payload = request.json or {}
    if payload.get("event") == "queue_updated":
        broker.publish("queue.updated", {"session_id": session_id})
        return jsonify({"ok": True})

    if person := await _person_of(session_id):
        await _wake_quota_after_selection(person)
    previous_session = None
    if "previous_scope_id" in payload and "previous_visibility" in payload:
        previous_session = {
            "scope_id": payload.get("previous_scope_id"),
            "visibility": payload.get("previous_visibility"),
        }

    def read_selection():
        with _projects_engine().connect() as conn:
            return workbench_sessions_service.get_session(conn, session_id)

    try:
        session = await asyncio.to_thread(read_selection)
    except LookupError:
        return jsonify({"error": "not found"}), 404
    from vibe.inbox_bridge import publish_bot_update

    handle = await asyncio.to_thread(_bot_handle_for_session, session_id)
    if handle and await asyncio.to_thread(publish_bot_update, handle, from_chat=True):
        return jsonify({"ok": True})
    _publish_session_update_activity(
        broker,
        session_id=session_id,
        session=session,
        previous_session=previous_session,
    )
    return jsonify({"ok": True})


@app.route("/api/sessions/<session_id>/restore", methods=["POST"])
async def sessions_restore(session_id: str):
    return await _restore_session(session_id, wrapped=True)


def _publish_restored(session: dict) -> None:
    from storage import empty_topic
    from vibe.sse_broker import broker

    activity = {
        "session_id": session["id"], "event": "restored", "visibility": session["visibility"],
        "scope_id": session["scope_id"], "project_id": session["project_id"],
    }
    owner_key = empty_topic.opened_empty_by(session.get("metadata"))
    if owner_key is not None:
        activity["only_user_key"] = owner_key
    broker.publish("session.activity", activity)


async def _restore_session(session_id: str, *, wrapped: bool):
    from storage import workbench_sessions_service as sessions
    from storage.background import run_update_event_transaction

    payload = request.get_json(silent=True) if hasattr(request, "get_json") else request.json
    undo = bool(isinstance(payload, dict) and payload.get("undo") is True)
    raw_undo_token = payload.get("undo_token") if isinstance(payload, dict) else None
    undo_token = raw_undo_token.strip() if isinstance(raw_undo_token, str) and raw_undo_token.strip() else None
    engine = await asyncio.to_thread(_projects_engine)
    try:
        session = await _session_db(
            lambda: run_update_event_transaction(engine), sessions.restore_session, session_id,
            authorization_context=getattr(g, "authorization_context", None),
            undo=undo,
            undo_token=undo_token,
        )
    except sessions.RestoreError as err:
        return jsonify({"code": err.code}), err.status
    except LookupError:
        return jsonify({"code": "not_found"}), 404
    except PermissionError:
        return jsonify({"code": "forbidden"}), 403
    if session.pop("restored", False):
        _publish_restored(session)
    return jsonify({"session": session} if wrapped else session)


@app.route("/api/sessions/<session_id>/archive-preview", methods=["GET"])
def sessions_archive_preview(session_id: str):
    """Resources archiving reclaims and whether it takes a live Show Page offline."""
    from core.services import sessions as workbench_sessions_service
    from sqlalchemy import select
    from storage.models import show_pages

    engine = _projects_engine()
    try:
        with engine.connect() as conn:
            workbench_sessions_service.get_session(
                conn,
                session_id,
                authorization_context=getattr(g, "authorization_context", None),
            )
            counts = workbench_sessions_service.count_bound_resources(conn, session_id)
            online = conn.scalar(select(show_pages.c.session_id).where(
                show_pages.c.session_id == session_id, show_pages.c.offline_at.is_(None),
            )) is not None
    except LookupError as err:
        return jsonify({"error": str(err)}), 404
    return jsonify({**counts, "show_page_online": online})


def _publish_session_archived(session_id: str) -> None:
    """Tell mounted clients a Session is archived, as the archive handler does after its commit."""
    from vibe.sse_broker import broker

    broker.publish("session.activity", {"session_id": session_id, "scope_id": None, "event": "archived"})


async def _archive_cancel_turn(session_id: str, archive_turn_id: str | None = None) -> None:
    """Best-effort, background cancel of an in-flight turn for a just-archived
    session — kept off the archive request path so a slow/refused backend
    interrupt never delays the response or broadcast."""
    from vibe import internal_client

    try:
        if archive_turn_id is None:
            await internal_client.cancel_dispatch(session_id)
        else:
            await internal_client.cancel_dispatch(session_id, archive_turn_id=archive_turn_id)
    except internal_client.InternalServerUnavailable:
        pass
    except Exception:
        logger.debug("archive: cancel in-flight turn failed for %s", session_id, exc_info=True)


def _session_archive_unavailable_response(*, topic_list: bool = False):
    """Fail closed when the controller cannot own the archive lifecycle."""

    from core.services import settings as settings_service

    lang = settings_service.load_config_or_default().language
    return _coded_error_response(
        "session_archive_unavailable",
        _topic_list_web_t("error.sessionArchiveUnavailable", lang, topic_list=topic_list),
        503,
    )


async def _archive_release_vault_scopes(session_id: str, revoked_vault_scopes: list[dict[str, str]]) -> None:
    from vibe import api

    try:
        await asyncio.to_thread(
            api.release_vault_agent_scopes,
            revoked_vault_scopes,
            reason=f"archive_session:{session_id}",
        )
    except Exception:
        logger.debug("archive: resident-agent grant release failed for %s", session_id, exc_info=True)


async def _archive_publish_definition_updates(reclaimed: dict[str, Any]) -> None:
    definition_types = [
        definition_type
        for definition_type, key in (("scheduled", "tasks"), ("watch", "watches"))
        if reclaimed.get(key)
    ]
    if not definition_types:
        return
    from core.inbox_events import publish_definitions_updated

    await asyncio.gather(
        *(
            asyncio.to_thread(
                publish_definitions_updated,
                definition_type=definition_type,
            )
            for definition_type in definition_types
        )
    )


async def _archive_publish_run_updates(
    session_id: str,
    reclaimed: dict[str, Any],
) -> None:
    """Wake post-commit Run consumers for archive cancellation writes."""

    if not reclaimed.get("runs"):
        return
    from core.inbox_events import RUNS_UPDATED_EVENT
    from vibe import internal_client

    try:
        await internal_client.publish_event(
            RUNS_UPDATED_EVENT,
            {"session_id": session_id, "reason": "session_archived"},
            timeout=1.5,
        )
    except internal_client.InternalServerUnavailable:
        pass
    except Exception:
        logger.debug(
            "archive: run update publish failed for %s",
            session_id,
            exc_info=True,
        )


async def _partner_topic_archive(session_id: str):
    from storage.background import run_update_event_transaction
    from storage.workbench_sessions_service import set_partner_topic_archived
    from vibe.sse_broker import broker

    context = _request_authorization_context()

    def commit():
        with run_update_event_transaction(_projects_engine()) as conn:
            return set_partner_topic_archived(conn, session_id, True, authorization_context=context)

    try:
        session = await asyncio.to_thread(commit)
    except LookupError:
        return jsonify({"code": "not_found"}), 404
    broker.publish("session.activity", {"session_id": session_id, "scope_id": session["scope_id"],
                                        "event": "archived"})
    return jsonify(session)


@app.route("/api/sessions/<session_id>/empty", methods=["DELETE"])
async def sessions_discard_empty(session_id: str):
    """Silently delete an untouched empty topic opened by the caller; any message, reuse, or edit wins."""
    from storage import empty_topic
    from vibe.sse_broker import broker

    context = getattr(g, "authorization_context", None)
    token = request.args.get("token")
    if token is None:
        body = request.json
        if isinstance(body, dict) and isinstance(body.get("token"), str):
            token = body["token"]

    def discard():
        engine = _projects_engine()
        with engine.begin() as conn:
            return empty_topic.discard_if_empty(conn, context, session_id, token=token)

    deleted, scope_id, owner_key = await asyncio.to_thread(discard)
    if deleted:
        empty_topic.note_public_committed(_projects_engine(), session_id)
        activity = {"session_id": session_id, "scope_id": scope_id, "event": "deleted"}
        if owner_key:
            activity["only_user_key"] = owner_key
        broker.publish("session.activity", activity)
    return jsonify({"ok": True, "deleted": bool(deleted)})


@app.route("/api/sessions/<session_id>", methods=["DELETE"])
async def sessions_archive(session_id: str):
    """Permanently archive a session and reclaim its bound resources.

    For an active row, the controller owns the terminal session write. If the
    controller seam itself is unavailable, archive fails closed.

    The DB-level teardown (status, tasks/watches, runs, Show Page) is atomic in
    ``archive_session``. Cancelling an in-flight chat turn lives in the controller
    process, so we fire it best-effort in the BACKGROUND after the commit — the
    session is already archived + guarded, so a turn that slips through just
    writes into hidden history rather than re-surfacing the session.
    """
    from core.services import sessions as workbench_sessions_service
    from core.show_pages import ShowPageError, require_show_page_management
    from sqlalchemy import select
    from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID
    from storage.models import show_pages
    from vibe.sse_broker import broker

    if is_partner_topic(session_id):
        return await _partner_topic_archive(session_id)
    engine = await asyncio.to_thread(_projects_engine)
    if str(session_id) == WORKSPACE_NOTICE_SESSION_ID:
        return _reserved_session_response(
            RESERVED_SESSION_PROTECTED_I18N_KEY,
            code="reserved_session",
        )
    if await asyncio.to_thread(_is_reserved_bot_session, session_id):
        return _reserved_session_response(
            MAIN_SESSION_PROTECTED_I18N_KEY,
            code="reserved_session",
        )

    def read_existing():
        with engine.connect() as conn:
            existing_session = workbench_sessions_service.get_session(
                conn,
                session_id,
                authorization_context=getattr(g, "authorization_context", None),
            )
            page_exists = conn.execute(
                select(show_pages.c.session_id).where(
                    show_pages.c.session_id == session_id
                )
            ).scalar_one_or_none()
            if page_exists is not None:
                require_show_page_management(
                    conn,
                    session_id,
                    user_context=getattr(g, "authorization_context", None),
                )
        return existing_session

    try:
        existing_session = await asyncio.to_thread(read_existing)
    except LookupError as err:
        return jsonify({"error": str(err)}), 404
    except ShowPageError as err:
        return _coded_error_response(err.code, str(err), 403)
    if existing_session.get("status") == "archived":
        try:
            session = await _session_db(
                engine.begin, workbench_sessions_service.archive_session, session_id,
                authorization_context=getattr(g, "authorization_context", None),
            )
        except LookupError as err:
            return jsonify({"error": str(err)}), 404
        except PermissionError as err:
            code = getattr(err, "code", "forbidden")
            if code == "reserved_session":
                return _reserved_session_response(
                    MAIN_SESSION_PROTECTED_I18N_KEY
                    if await asyncio.to_thread(_is_bot_session, session_id)
                    else RESERVED_SESSION_PROTECTED_I18N_KEY,
                    code=code,
                )
            return _coded_error_response(code, str(err), 403)
    else:
        from vibe import internal_client

        try:
            from storage import empty_topic as _archive_empty_topic

            archive_auth = getattr(g, "authorization_context", None)
            if archive_auth is not None and _archive_empty_topic.opened_empty_by(existing_session.get("metadata")) is not None:
                archive_result = await internal_client.archive_session(
                    session_id,
                    authorization_context=archive_auth,
                )
            else:
                archive_result = await internal_client.archive_session(session_id)
        except (
            internal_client.InternalServerUnavailable,
            internal_client.InternalServerTimeout,
        ):
            return _session_archive_unavailable_response(topic_list=await _topic_copy_for_session(session_id))
        except Exception:
            logger.debug(
                "archive: controller lifecycle failed for %s",
                session_id,
                exc_info=True,
            )
            return _session_archive_unavailable_response(topic_list=await _topic_copy_for_session(session_id))

        status_code = archive_result.get("status_code")
        body = archive_result.get("body")
        body = body if isinstance(body, dict) else {}
        if status_code == 404 and body.get("error") == "session_not_found":
            return jsonify({"error": f"Session not found: {session_id}"}), 404
        if status_code == 403 and body.get("error") == "reserved_session":
            return _reserved_session_response(
                MAIN_SESSION_PROTECTED_I18N_KEY
                if await asyncio.to_thread(_is_bot_session, session_id)
                else RESERVED_SESSION_PROTECTED_I18N_KEY,
                code="reserved_session",
            )
        candidate = body.get("session")
        if (
            status_code != 200
            or body.get("ok") is not True
            or not isinstance(candidate, dict)
            or candidate.get("id") != session_id
            or candidate.get("status") != "archived"
        ):
            return _session_archive_unavailable_response(topic_list=await _topic_copy_for_session(session_id))
        session = candidate

    revoked_vault_scopes = session.pop("revoked_vault_grant_scopes", [])
    reclaimed = session.get("reclaimed") or {}
    await asyncio.gather(
        _archive_publish_definition_updates(reclaimed),
        _archive_publish_run_updates(session_id, reclaimed),
    )

    # Broadcast + return immediately — the archive is already committed. Other
    # mounted clients (sidebars, tabs) drop the row live and leave the chat if
    # they're viewing it (mirrors the rename 'updated' event). Keep untouched
    # private empty-session archives scoped strictly to their creator.
    from storage import empty_topic as _empty_topic

    archive_activity = {"session_id": session_id, "scope_id": session.get("scope_id"), "event": "archived"}
    if (private_owner := _empty_topic.opened_empty_by(session.get("metadata"))) is not None:
        archive_activity["only_user_key"] = private_owner
    broker.publish("session.activity", archive_activity)

    # Fire-and-forget the in-flight-turn cancel: the cancel client waits up to 30s
    # for the backend interrupt, so awaiting it here would hang the confirm dialog
    # and delay the broadcast for a teardown that has already committed.
    loop = asyncio.get_running_loop()
    if revoked_vault_scopes:
        loop.create_task(_archive_release_vault_scopes(session_id, revoked_vault_scopes))
    if "archive_turn_id" not in session:  # older controller: preserve its best-effort Stop
        loop.create_task(_archive_cancel_turn(session_id))
    elif archive_turn_id := session.pop("archive_turn_id"):
        loop.create_task(_archive_cancel_turn(session_id, archive_turn_id))

    return jsonify(session)


@app.route("/api/sessions/<session_id>/messages", methods=["GET"])
@track_read_op("ui_messages_tail")
def sessions_messages_list(session_id: str):
    from core.services import sessions as workbench_sessions_service
    from storage import messages_service

    after_id = request.args.get("after_id") or None
    try:
        limit = int(request.args.get("limit") or 50)
    except (TypeError, ValueError):
        limit = 50
    before_id = request.args.get("before_id") or None
    # ``around_id`` centers the window on a specific message (search deep-link
    # jump); it takes precedence over after/before/tail in the service.
    around_id = request.args.get("around_id") or None
    # Legacy IM caller contexts may carry only the platform-native message id;
    # storage resolves it to the durable row before applying cursor pagination.
    around_native_id = request.args.get("around_native_id") or None
    around_native_platform = request.args.get("around_native_platform") or None
    around_turn_id = request.args.get("around_turn_id") or None
    around_run_id = request.args.get("around_run_id") or None
    # ``tail=1`` returns the most-recent window (for the Chat page's gap recovery)
    # instead of the oldest page.
    tail = request.args.get("tail") == "1"

    engine = _projects_engine()
    authorization_context = getattr(g, "authorization_context", None)
    with engine.connect() as conn:
        # One moment for the messages and the one a Turn has just taken: accepted in between, it would be in neither.
        conn.exec_driver_sql('BEGIN')
        try:
            workbench_sessions_service.get_session(
                conn,
                session_id,
                authorization_context=authorization_context,
                bot_conversation=True,
            )
        except LookupError as err:
            return jsonify({"error": str(err)}), 404
        # Chat transcript = the dialogue + turn-terminal markers. avibe turns
        # persist intermediate assistant / tool_call rows (unified store) that we
        # keep OUT of the conversation view, but ``notify`` rows are kept: a
        # terminal notify (e.g. an agent run that failed and stopped without a
        # result) marks the end of that turn and must stay visible.
        details_hidden = messages_service.details_hidden(conn, session_id, authorization_context)
        result = messages_service.list_session_messages(
            conn,
            session_id=session_id,
            after_id=after_id,
            before_id=before_id,
            around_id=around_id,
            around_native_id=around_native_id,
            around_native_platform=around_native_platform,
            around_turn_id=around_turn_id,
            around_run_id=around_run_id,
            limit=limit,
            types=messages_service.shown_types(details_hidden),
            authorization_context=authorization_context,
            tail=tail,
        )
        result.update(messages_service.counted(conn, session_id, details_hidden, authorization_context))
        if tail and not any(
            (after_id, before_id, around_id, around_native_id, around_turn_id, around_run_id)
        ):
            result = _append_active_input(
                result,
                _active_unmaterialized_input(conn, session_id, authorization_context),
            )
    return jsonify(result)


@app.get('/api/sessions/{session_id}/messages/{message_id}/versions', include_in_schema=False)
async def session_message_versions(session_id: str, message_id: str, starlette_request: FastAPIRequest):
    from core.services import sessions
    from storage import messages_service

    def handler():
        context = g.authorization_context
        with _projects_engine().connect() as conn:
            # Session access, the visible row and its history must agree even during a withdrawal.
            conn.exec_driver_sql('BEGIN')
            try:
                sessions.get_session(conn, session_id, authorization_context=context, bot_conversation=True)
            except LookupError:
                result = None
            else:
                result = messages_service.message_versions(conn, session_id, message_id, authorization_context=context)
        if result is None:
            return jsonify({'ok': False, 'error': 'not_found'}), 404
        return jsonify(result)

    return await _dispatch_native_ui_request(starlette_request, handler)


@app.route("/api/sessions/<session_id>/messages/find", methods=["GET"])
def sessions_messages_find(session_id: str):
    """Case-insensitive substring find within one session's rendered transcript.

    Uses the same session authorization check as ``sessions_messages_list`` and
    returns chronological ``{matches: [{message_id, count}], total}`` with
    provisional per-message occurrence counts (reconciled by the client once a
    message is loaded) so the UI can navigate unloaded history via ``?around_id=``.
    """
    from core.services import sessions as workbench_sessions_service
    from storage import messages_service

    query = request.args.get("q") or ""
    include_harness = request.args.get("include_harness") not in {"0", "false", "no"}

    engine = _projects_engine()
    authorization_context = getattr(g, "authorization_context", None)
    with engine.connect() as conn:
        if is_partner_topic(session_id):
            conn.exec_driver_sql('BEGIN')
        try:
            workbench_sessions_service.get_session(
                conn,
                session_id,
                authorization_context=authorization_context,
                bot_conversation=True,
            )
        except LookupError as err:
            return jsonify({"error": str(err)}), 404
        result = messages_service.find_in_session(
            conn,
            session_id=session_id,
            query=query,
            include_harness=include_harness,
            authorization_context=authorization_context,
        )
    return jsonify(result)


@app.route("/api/sessions/<session_id>/activity", methods=["GET"])
def sessions_activity(session_id: str):
    """Turn-grouped agent activity for the Chat Activity panel.

    Two modes on one route (mirrors the ``chat_message_font_size`` /
    ``show_agent_activity`` display feature; the panel is a display-only view of
    already-persisted rows — no gating here, the gate is the UI toggle):

    * no query params → SUMMARY: ``{"groups": [{id, anchor_message_id, status,
      steps, started_at, ended_at, duration_ms}, ...]}`` — one entry per turn that
      produced ≥1 activity row, WITHOUT the row text. Loaded once when the Chat
      opens so past turns can show their collapsed chip.
    * ``?group_id=<id>`` → DETAIL: that one group plus ``"rows": [{id, kind,
      text, created_at}, ...]`` (``kind`` is ``assistant`` | ``tool_call``) — the
      lazy expand. 404 when the group id is unknown.

    ``status`` ∈ ``done`` | ``failed`` | ``interrupted``. See
    ``storage/agent_activity_service.py`` for the grouping contract and the
    bounded-scan window.
    """
    from core.services import sessions as workbench_sessions_service
    from storage import agent_activity_service

    group_id = request.args.get("group_id") or None
    engine = _projects_engine()
    authorization_context = getattr(g, "authorization_context", None)
    with engine.connect() as conn:
        if is_partner_topic(session_id):
            conn.exec_driver_sql('BEGIN')
        try:
            workbench_sessions_service.get_session(
                conn,
                session_id,
                authorization_context=authorization_context,
                bot_conversation=True,
            )
        except LookupError as err:
            return jsonify({"error": str(err)}), 404
        if group_id:
            group = agent_activity_service.get_turn_group(
                conn,
                session_id=session_id,
                group_id=group_id,
                authorization_context=authorization_context,
            )
            if group is None:
                return jsonify({"error": "activity group not found"}), 404
            if authorization_context and not manages(authorization_context):
                from storage.agent_session_rows import is_bot_session

                if is_bot_session(conn, session_id):
                    # Chat grants the persisted activity timeline, not raw tool text
                    # from the Bot's private memory/work and background runtime.
                    group = {**group, "rows": []}
            return jsonify(group)
        with track_read_op("ui_turn_summaries") as span:
            result = agent_activity_service.list_turn_groups(
                conn, session_id=session_id, authorization_context=authorization_context)
            span.rows = len(result.get("groups") or ())
    return jsonify(result)


@app.route("/api/search/messages", methods=["GET"])
def search_messages_list():
    """Global message-content search across Workbench sessions, grouped by session.

    Substring (case-insensitive) search over ``content_text`` for ``platform
    ='avibe'`` user prompts + agent ``result`` replies. Archived sessions are
    excluded by default; ``include_archived=1`` opts them in, and each returned
    session group carries ``archived`` so the client can mark and open them
    read-only. Messages under an archived PROJECT stay excluded either way.
    ``q`` is the query, ``limit`` caps the matched-message scan. The
    remote-access host guard + auth run in the global ``before_request`` hooks
    (same as the messages list), so this handler just delegates to the service.
    """
    from storage import messages_service

    query = request.args.get("q") or ""
    include_archived = request.args.get("include_archived") in {"1", "true", "yes"}
    try:
        limit = int(request.args.get("limit") or 50)
    except (TypeError, ValueError):
        limit = 50

    engine = _projects_engine()
    with engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")  # Project grants and search hits must share a snapshot.
        result = messages_service.search_messages(
            conn,
            authorization_context=g.authorization_context,
            query=query,
            limit=limit,
            include_archived=include_archived,
            scope_ids=_request_accessible_project_scope_ids(conn),
            include_visible_bots=g.authorization_context.can_read_instance,
            hidden_session_ids=_hidden_bot_session_ids(conn, getattr(g, "authorization_context", None)),
        )
    return jsonify(result)


# =============================================================================
# Workbench: File Browser
# =============================================================================


_FILE_UPLOAD_MULTIPART_OVERHEAD_BYTES = 1024 * 1024
_FILE_UPLOAD_FIELD_MAX_BYTES = 4096


def _validate_file_upload_content_length(headers: Any, max_file_bytes: int) -> None:
    from core.file_browser_service import FileBrowserError

    raw_length = headers.get("content-length")
    if raw_length is None:
        return
    try:
        length = int(raw_length)
    except (TypeError, ValueError) as exc:
        raise FileBrowserError("fs_error", "Invalid Content-Length", 400) from exc
    if length < 0:
        raise FileBrowserError("fs_error", "Invalid Content-Length", 400)
    if length > max_file_bytes + _FILE_UPLOAD_MULTIPART_OVERHEAD_BYTES:
        raise FileBrowserError("too_large", "File is too large", 413)


class _FileUploadMultiPartParser(MultiPartParser):
    def __init__(
        self,
        *args: Any,
        max_file_bytes: int,
        max_field_bytes: int,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._max_file_bytes = max_file_bytes
        self._max_field_bytes = max_field_bytes
        self._current_file_bytes = 0

    def on_part_begin(self) -> None:
        self._current_file_bytes = 0
        super().on_part_begin()

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        chunk_len = end - start
        if self._current_part.file is None:
            if len(self._current_part.data) + chunk_len > self._max_field_bytes:
                raise MultiPartException("Form field is too large.")
        else:
            self._current_file_bytes += chunk_len
            if self._current_file_bytes > self._max_file_bytes:
                raise MultiPartException("File is too large.")
        super().on_part_data(data, start, end)


async def _parse_file_upload_form(starlette_request: FastAPIRequest, *, max_file_bytes: int):
    content_type = starlette_request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "multipart/form-data":
        from core.file_browser_service import FileBrowserError

        raise FileBrowserError("invalid_name", "File is required", 400)
    parser_kwargs: dict[str, Any] = {"max_files": 1, "max_fields": 3}
    if "max_part_size" in inspect.signature(MultiPartParser).parameters:
        parser_kwargs["max_part_size"] = _FILE_UPLOAD_FIELD_MAX_BYTES
    parser = _FileUploadMultiPartParser(
        starlette_request.headers,
        starlette_request.stream(),
        max_file_bytes=max_file_bytes,
        max_field_bytes=_FILE_UPLOAD_FIELD_MAX_BYTES,
        **parser_kwargs,
    )
    return await parser.parse()


async def _dispatch_native_ui_request(starlette_request: FastAPIRequest, handler: Callable[[], Any]):
    return await app.dispatch_native_request(starlette_request, handler)


def _show_page_icon_upload_error(code: str, message: str):
    # Structured 4xx for the icon upload (§7.1j) — mirrors _dock_error_response so the
    # Web UI's shared handler localizes via errors.<code> and falls back to `message`.
    # Every failure is a client/policy error (bad type/size, missing file, unknown
    # page), so the endpoint answers a clear 4xx — never a 500.
    status = {
        "show_page_not_found": 404,
        "session_not_found": 404,
        "resource_access_forbidden": 403,
        "icon_too_large": 413,
        "invalid_icon_type": 415,
    }.get(code, 400)
    return _coded_error_response(code, message, status)


@app.post("/api/show-pages/{session_id}/icon", include_in_schema=False)
async def show_page_icon_upload(session_id: str, starlette_request: FastAPIRequest):
    # Icon self-serve upload (§7.1j): the multipart sibling of the GET icon endpoint
    # (that one is a compat @app.route; the compat layer parses JSON, not multipart, so
    # the upload is a native FastAPI route reusing the shared file-upload machinery —
    # parser cap + Content-Length guard). Auth/CSRF ride the native dispatch hooks.
    # Contract: a structured 4xx on ANY bad input, never a 500 (the icon is decorative).
    async def handler():
        from core.file_browser_service import FileBrowserError
        from core.show_pages import ShowPageError
        from vibe import api
        from vibe.sse_broker import broker

        try:
            _validate_file_upload_content_length(starlette_request.headers, SHOW_PAGE_ICON_MAX_UPLOAD_BYTES)
            form = await _parse_file_upload_form(
                starlette_request, max_file_bytes=SHOW_PAGE_ICON_MAX_UPLOAD_BYTES
            )
            try:
                upload = form.get("file")
                if not isinstance(upload, StarletteUploadFile):
                    raise ShowPageError("An icon file is required.", code="icon_required")
                await upload.seek(0)
                data = await upload.read()
                result = await asyncio.to_thread(
                    api.upload_show_page_icon,
                    session_id,
                    data,
                    filename=upload.filename,
                    content_type=upload.content_type,
                    user_context=_request_authorization_context(),
                )
                result = _show_page_response_for_request(
                    result,
                    _request_authorization_context(),
                )
                # Broadcast so EVERY already-mounted inventory (Dock, WindowLayer, mobile
                # drawer, app search) reloads and picks up the new icon_version — the
                # optimistic mergePage only updates the Library instance that uploaded
                # (§7.1j review P2). Reuses the existing "show page changed → reload"
                # signal that those surfaces already listen for.
                broker.publish(
                    "session.activity",
                    {"session_id": session_id, "scope_id": None, "event": "show_event"},
                )
                return jsonify(result)
            finally:
                await form.close()
        except MultiPartException as exc:
            message = str(exc)
            code = "icon_too_large" if "too large" in message.lower() else "invalid_icon"
            return _show_page_icon_upload_error(code, message)
        except StarletteHTTPException as exc:
            return _show_page_icon_upload_error("invalid_icon", str(exc.detail))
        except FileBrowserError as exc:
            # _parse_file_upload_form raises this for a non-multipart body; the
            # Content-Length guard raises it with code "too_large" (413) BEFORE parsing a
            # very large body — that must keep the documented icon_too_large/413 path
            # instead of collapsing to a generic 400 (§7.1j review P3).
            code = "icon_too_large" if exc.code == "too_large" else "invalid_icon"
            return _show_page_icon_upload_error(code, exc.message)
        except ShowPageError as exc:
            return _show_page_icon_upload_error(getattr(exc, "code", "invalid_icon"), str(exc))
        except Exception as exc:
            from storage.migrations import ServiceUpdatePending

            if isinstance(exc, ServiceUpdatePending):
                raise
            # A genuine server-side write fault (disk full, permission). The icon is
            # decorative, so answer a clear 4xx (never 500 per §7.1j) and log the cause.
            logger.exception("show page icon upload failed")
            return _show_page_icon_upload_error("icon_write_failed", "Could not save the icon; please try again.")

    return await _dispatch_native_ui_request(starlette_request, handler)


# Content types the media proxy is willing to serve ``inline``, plus every audio/* and
# video/* type (``core.media_types.is_inline_safe_type``). Anything else —
# text/html, image/svg+xml, xml, application/octet-stream, unknown — is forced to
# ``attachment`` so a preview-open of agent-produced ACTIVE content can't execute
# script on the UI origin (``nosniff`` doesn't help when the type IS active).
# ``<img>`` ignores Content-Disposition, so inline image rendering still works.
_INLINE_SAFE_MEDIA_TYPES = {
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/avif",
    "image/bmp",
    "image/x-icon",
    "image/heic",
    "image/heif",
    "application/pdf",
    "text/plain",
}


@app.route("/api/media/<token>", methods=["GET"])
async def media_get(token: str):
    """Serve a registered chat-media file (agent reply / upload) by opaque token.

    Only files minted into ``media_objects`` are reachable. Tokens stay stable
    within their referencing session, and the row's Project/session scope is
    authorized on every request. Lives under ``/api/*`` so the remote-access
    auth middleware already gates it, and a same-origin ``<img>`` / anchor GET
    carries the session cookie. Defaults to ``inline`` (so images render in
    ``<img>`` and PDFs preview); ``?download=1`` forces an attachment download.
    """
    from core.mail_files import named

    return await (_letter_file_response if named(token) else _registered_media_response)(token)


async def _letter_file_response(token: str):
    """A file that came with a letter: to whoever may open the letter on his pages, decided by the letter alone.

    It has this address because the chat's viewer, its file card and the apps save from here."""
    from vibe.authorization import InstanceAuthorizationError
    from vibe.mail_friends import request_friends

    context = _request_authorization_context()
    try:
        await asyncio.to_thread(_mail_owner, context)
        found, _ = await asyncio.to_thread(request_friends, _projects_engine, context, "file", {"id": token})
    except InstanceAuthorizationError:
        found = {}
    response = await media_step(found["path"], _serve_letter_file, found["path"]) if "path" in found else None
    if response is None:
        response = jsonify({"error": "not_found"}), 404
    return response


def _serve_letter_file(path: str):
    """A picture is one by its own bytes. Everything else a mail brings can be saved, and never opens on this origin."""
    from core.mail_files import picture

    try:
        with open(path, "rb") as data:
            seen = picture(data)
    except OSError:
        return None
    response = _serve_media_row(dict(local_path=path), mime_type=seen[0] if seen else "application/octet-stream")
    if not isinstance(response, tuple):
        response.headers["Cache-Control"] = "private, no-store"
    return response


def _media_row_show_page_access_allowed(context: Any, row: dict[str, Any]) -> bool:
    """Whether *context* may still read a Show annotation's screenshot bytes.

    A `show_annotation` screenshot is part of the page it was drawn on, so it
    inherits the page's ``/show`` admission (the §3.2 Instance Viewer gate)
    rather than only the Project/session role the rest of the media proxy
    checks. Without this the media token outlives the access that produced it:
    a caller who saw the Workbench once keeps its screenshot readable after
    their Instance role is revoked, and an email-grant ``/p`` visitor never
    reaches the annotation bytes at all.

    Media from any other source is unaffected and keeps the Project/session
    authorization below as its only gate.
    """

    if (row.get("source") or "") != "show_annotation":
        return True
    session_id = row.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        # Fail closed: an annotation screenshot with no page to check against
        # cannot be authorized, and serving it would be the exact bypass above.
        return False
    return _show_page_resource_access_allowed(context, session_id)


def _request_can_read_media_row(conn, token: str, row: dict[str, Any]) -> bool:
    from storage import media_service, project_access_service
    from storage.agent_session_rows import is_bot_session

    context = getattr(g, "authorization_context", None)
    if not _media_row_show_page_access_allowed(context, row):
        return False
    if (row.get("source") or "") == "show_annotation":
        # §3.2: annotation media inherits the /show Instance Viewer gate alone
        # (already applied by _media_row_show_page_access_allowed). The
        # Project/session role below must not stack on top, or an admitted
        # Instance Viewer who is outside the page's Project loses the screenshot.
        return True
    privileged = context is None or _has_runtime_management_access(context)
    session_ids = media_service.referenced_session_ids(conn, token)
    if not session_ids and row.get("session_id"):
        session_ids = [row["session_id"]]
    if session_ids:
        from vibe.authorization import instance_owner_context

        return any(
            (privileged and not is_partner_topic(session_id) and not is_bot_session(conn, session_id))
            or project_access_service.role_allows(
                project_access_service.get_effective_session_role(
                    conn, context or instance_owner_context(), session_id, bot_conversation=True,
                ),
                "viewer",
            )
            for session_id in session_ids
        )
    return privileged or (
        (project_id := project_access_service.project_id_from_scope_id(row.get("scope_id"))) is not None
        and project_access_service.can_read_project(conn, context, project_id)
    )


def _registered_media_etag(
    file_stat: os.stat_result,
    *,
    canonical_path: str,
    mime_type: str,
    disposition: str,
    filename: str,
) -> str:
    hasher = hashlib.sha256()
    for part in (
        file_stat.st_dev,
        file_stat.st_ino,
        file_stat.st_mtime_ns,
        file_stat.st_size,
        canonical_path,
        mime_type,
        disposition,
        filename,
    ):
        raw = str(part).encode("utf-8", errors="surrogateescape")
        hasher.update(f"{len(raw)}:".encode("ascii"))
        hasher.update(raw)
        hasher.update(b"\x00")
    return f'"{hasher.hexdigest()[:24]}"'


def _joined_request_header(headers: Any, name: str) -> str | None:
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        values = [value for value in getlist(name) if value]
        return ", ".join(values) if values else None
    value = headers.get(name)
    return value if value else None


def _authorized_media_row(
    token: str,
    *,
    expected_session_id: str | None = None,
    expected_source: str | None = None,
    public_show_page: bool = False,
):
    from storage import media_service

    engine = _projects_engine()
    with engine.connect() as conn:
        row = media_service.get_by_token(conn, token)
        matches_expected_session = (
            expected_session_id is None
            or bool(row)
            and (
                row.get("session_id") == expected_session_id
                or media_service.is_referenced_by_session(conn, token, expected_session_id)
            )
        )
        matches_expected_source = (
            expected_source is None
            or bool(row)
            and row.get("source") == expected_source
        )
        public_show_page_validated = bool(
            public_show_page
            and expected_session_id
            and expected_source == "show_annotation"
            and matches_expected_session
            and matches_expected_source
        )
        if row and not public_show_page_validated and not _request_can_read_media_row(
            conn,
            token,
            row,
        ):
            row = None
    if not row or media_service.is_closed(row) or not matches_expected_session or not matches_expected_source:
        return None
    return row


async def _registered_media_response(token: str, **expected):
    row = await asyncio.to_thread(_authorized_media_row, token, **expected)
    if row:
        response = await media_step(row['local_path'], _serve_media_row, row)
        if response is not None:
            return response
    return jsonify({"error": "not_found"}), 404


def _serve_media_row(row, *, mime_type: str | None = None):
    from urllib.parse import quote

    stored = row["local_path"]
    from core.mobile_storage_boundary import is_mobile_private_path

    if is_mobile_private_path(stored):
        return jsonify({"error": "not_found"}), 404
    try:
        candidate = Path(stored).resolve(strict=True)
    except (OSError, ValueError):
        return jsonify({"error": "not_found"}), 404
    # Re-validate at serve time: ``stored`` is the canonical (symlink-free) path
    # captured at registration. If it now resolves elsewhere — a symlink swapped
    # in to escape to e.g. ~/.vibe_remote/config.json — or is no longer a regular
    # file, refuse (closes the mint→click TOCTOU window).
    if str(candidate) != stored or not candidate.is_file():
        return jsonify({"error": "not_found"}), 404
    from core.media_types import is_inline_safe_type, resolve_media_row_type

    mime_type = mime_type or resolve_media_row_type(row.get("content_type"), str(candidate))
    try:
        require_non_database_file(candidate)
    except OSError:
        return jsonify({"error": "not_found"}), 404
    try:
        file_stat = candidate.stat()
    except OSError:
        return jsonify({"error": "not_found"}), 404
    if not stat.S_ISREG(file_stat.st_mode):
        return jsonify({"error": "not_found"}), 404
    filename = row.get("file_name") or candidate.name
    # Force download for non-allowlisted (active) types even without ?download=1,
    # so previewing an agent-produced HTML/SVG can't run script on this origin.
    # The same ``mime_type`` is sent as Content-Type (with nosniff), so an inline response is always
    # rendered as exactly the type it was judged by — even when an upload's declared type is wrong.
    force_download = request.args.get("download") == "1" or not is_inline_safe_type(mime_type, _INLINE_SAFE_MEDIA_TYPES)
    disposition = "attachment" if force_download else "inline"
    etag = _registered_media_etag(
        file_stat,
        canonical_path=str(candidate),
        mime_type=mime_type,
        disposition=disposition,
        filename=filename,
    )
    if (
        request.method in {"GET", "HEAD"}
        and not (request.headers.get("range") or "").strip()
        and ui_static_compression.if_none_match_matches(
            _joined_request_header(request.headers, "if-none-match"),
            etag,
        )
    ):
        return Response(
            content=b"",
            status_code=304,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Cache-Control": "private, no-cache",
                "ETag": etag,
                "Vary": "Cookie",
                "Accept-Ranges": "bytes",
            },
        )
    response = MediaFileResponse(candidate, media_type=mime_type, stat_result=file_stat)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    # Authorization is checked on every request and can change independently of
    # the opaque token. ``private, no-cache`` prevents shared caching and forces
    # revalidation on every request so revoked tokens or switched remote
    # identities cannot reuse bytes without passing the live auth checks above.
    response.headers["Cache-Control"] = "private, no-cache"
    response.headers["ETag"] = etag
    response.headers["Vary"] = "Cookie"
    response.headers["Content-Disposition"] = f"{disposition}; filename*=UTF-8''{quote(filename)}"
    return response


@app.route("/api/media/<token>/meta", methods=["GET"])
def media_meta(token: str):
    """Lightweight metadata for a media token so the UI file card can show the
    name / type / size without downloading the file. Same token gate as the
    file route."""
    from core.media_types import resolve_media_row_type
    from storage import media_service

    engine = _projects_engine()
    with engine.connect() as conn:
        row = media_service.get_by_token(conn, token)
        if row and not _request_can_read_media_row(conn, token, row):
            row = None
    if not row or media_service.is_closed(row):
        return jsonify({"error": "not_found"}), 404
    return jsonify(
        {
            "kind": row.get("kind"),
            "name": row.get("file_name"),
            "content_type": resolve_media_row_type(row.get("content_type"), row.get("file_name") or ""),
            "ext": row.get("file_ext"),
            "size": row.get("size_bytes"),
            "width": row.get("width_px"),
            "height": row.get("height_px"),
        }
    )


_WORKBENCH_ATTACHMENT_ERROR_CODES = {
    "session_not_found",
    "file_required",
    "empty_file",
    "too_large",
    "invalid_upload",
    "upload_failed",
}


async def _workbench_attachment_error(code: str, status: int):
    from core.workbench_media import MAX_WORKBENCH_ATTACHMENT_BYTES
    from core.services import settings as settings_service

    message_code = code if code in _WORKBENCH_ATTACHMENT_ERROR_CODES else "invalid_upload"
    config = await asyncio.to_thread(settings_service.load_config_or_default)
    extra: dict[str, Any] = {}
    if code == "too_large":
        extra["max_file_bytes"] = MAX_WORKBENCH_ATTACHMENT_BYTES
    return _coded_error_response(
        code,
        t(f"error.workbenchAttachment.{message_code}", config.language),
        status,
        **extra,
    )


def _workbench_attachment_response(result: Any):
    from core.workbench_media import upload_card

    card = upload_card(result.token, result.name, result.mime, result.size, result.kind, result.width, result.height)
    return jsonify(card), 201 if result.created else 200


@app.post("/api/sessions/{session_id}/attachments", include_in_schema=False)
async def sessions_attachments_create(session_id: str, starlette_request: FastAPIRequest):
    """Stream a user upload into the session's media store.

    Multipart is the current browser contract. Base64 JSON remains accepted so
    a page opened before a service upgrade can finish uploading without a forced
    refresh; it should not be used by new clients.
    """

    async def handler():
        from core import workbench_media
        from core.file_browser_service import FileBrowserError
        from core.services import sessions as workbench_sessions_service

        def load_session():
            engine = _projects_engine()
            with engine.connect() as conn:
                session = workbench_sessions_service.get_session(
                    conn, session_id, authorization_context=getattr(g, "authorization_context", None), bot_conversation=True,
                )
            return engine, session

        try:
            engine, session = await asyncio.to_thread(load_session)
        except LookupError:
            return await _workbench_attachment_error("session_not_found", 404)

        form = None
        try:
            source = None
            legacy_data_b64 = None
            content_type = starlette_request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type == "multipart/form-data":
                _validate_file_upload_content_length(
                    starlette_request.headers,
                    workbench_media.MAX_WORKBENCH_ATTACHMENT_BYTES,
                )
                form = await _parse_file_upload_form(
                    starlette_request,
                    max_file_bytes=workbench_media.MAX_WORKBENCH_ATTACHMENT_BYTES,
                )
                upload = form.get("file")
                if not isinstance(upload, StarletteUploadFile):
                    return await _workbench_attachment_error("file_required", 400)
                await upload.seek(0)
                source = upload.file
                name = upload.filename
                mime = upload.content_type
                upload_id = form.get("upload_id")
            elif is_json_content_type(content_type):
                payload = request.json or {}
                data_b64 = payload.get("data") or ""
                if not isinstance(data_b64, str) or not data_b64:
                    return await _workbench_attachment_error("file_required", 400)
                legacy_data_b64 = data_b64
                name = payload.get("name")
                mime = payload.get("mime") or payload.get("content_type")
                upload_id = payload.get("upload_id")
            else:
                return await _workbench_attachment_error("invalid_upload", 415)

            stable_upload_id = workbench_media.normalize_workbench_upload_id(upload_id)

            def persist_attachment():
                attachment_source = source
                if legacy_data_b64 is not None:
                    attachment_source = workbench_media.decode_legacy_workbench_attachment(
                        legacy_data_b64
                    )
                if attachment_source is None:
                    raise workbench_media.WorkbenchAttachmentUploadError(
                        "file_required",
                        "File is required",
                        400,
                    )
                with workbench_media.workbench_attachment_upload_lock(
                    session_id, stable_upload_id
                ):
                    result = None
                    try:
                        with engine.begin() as conn:
                            result = workbench_media.materialize_workbench_attachment(
                                conn,
                                scope_id=session["scope_id"],
                                session_id=session_id,
                                file_name=name,
                                content_type=mime,
                                source=attachment_source,
                                upload_id=stable_upload_id,
                            )
                        return result
                    except Exception:
                        # Registration and commit are one logical publish. Keep
                        # rollback under the same key lock so a waiting retry
                        # cannot recreate this path before cleanup completes.
                        if result is not None and result.created:
                            Path(result.path).unlink(missing_ok=True)
                        raise

            result = await asyncio.to_thread(persist_attachment)
            return _workbench_attachment_response(result)
        except workbench_media.WorkbenchAttachmentUploadError as exc:
            return await _workbench_attachment_error(exc.code, exc.status)
        except MultiPartException as exc:
            if "too large" in str(exc).lower():
                return await _workbench_attachment_error("too_large", 413)
            return await _workbench_attachment_error("invalid_upload", 400)
        except FileBrowserError as exc:
            code = "too_large" if exc.code == "too_large" else "invalid_upload"
            return await _workbench_attachment_error(code, exc.status_code)
        except StarletteHTTPException:
            return await _workbench_attachment_error("invalid_upload", 400)
        except Exception as exc:
            from storage.migrations import ServiceUpdatePending

            if isinstance(exc, ServiceUpdatePending):
                raise
            logger.exception("workbench attachment upload failed for session %s", session_id)
            return await _workbench_attachment_error("upload_failed", 500)
        finally:
            if form is not None:
                await form.close()

    return await _dispatch_native_ui_request(starlette_request, handler)


def _publish_visible_input_message(
    row: dict[str, Any],
    *,
    session_id: str,
    scope_id: str | None,
    activity_event: str = "user_message",
) -> dict[str, Any]:
    """Publish one already-visible input row through the shared fan-out."""
    from vibe.sse_broker import broker

    broker.publish("message.new", row)
    broker.publish(
        "session.activity",
        {"session_id": session_id, "scope_id": scope_id, "event": activity_event},
    )
    _publish_inbox_session_update(session_id)
    return row


def _publish_inbox_session_update(session_id: str) -> None:
    from storage import messages_service
    from vibe.sse_broker import broker

    try:
        with _projects_engine().connect() as conn:
            inbox_row = messages_service.get_inbox_session(conn, session_id, platform="avibe")
        if inbox_row is not None:
            broker.publish("inbox.session.updated", inbox_row)
    except Exception:
        logger.debug("inbox.session.updated publish failed", exc_info=True)


def _require_workbench_send_target(conn, session, user_context):
    from core.vibe_agents import AgentUnavailableError, VibeAgentStore, ensure_agent_selection_access, ensure_session_agent_access
    from storage.configured_assistants import assistant_refusal, configured_id

    # On pre-integration releases the general default resolver can substitute
    # an enabled Agent. Check an explicit configured default before that lookup.
    if not any(session.get(k) for k in ('agent_id', 'agent_name', 'agent_backend')):
        default = VibeAgentStore._default_agent_name(conn)
        if configured_id(default):
            refusal = assistant_refusal(conn, default)
            if refusal is not None:
                # Only disclose unavailability to someone entitled to the Agent.
                # A healthy default is advisory: principal-specific selection below
                # may choose a different, accessible Agent for this unpinned Session.
                ensure_agent_selection_access(conn, agent_id=default, user_context=user_context)
                raise refusal

    try:
        selected = ensure_session_agent_access(conn, session, user_context=user_context, bot_conversation=True)
    except AgentUnavailableError as exc:
        # The strict default resolver can refuse before checking the Agent ACL.
        if not configured_id(exc.agent_name):
            raise
        ensure_agent_selection_access(conn, agent_id=exc.agent_name, user_context=user_context)
        refusal = assistant_refusal(conn, exc.agent_name)
        if refusal is not None:
            raise refusal from exc
        raise
    backend = selected.backend if selected is not None else session.get('agent_backend')
    if selected is None and configured_id(backend):
        # Even a backend-only historical Session must not disclose an assistant's
        # display name to someone who cannot use its Agent resource.
        ensure_agent_selection_access(conn, agent_id=backend, user_context=user_context)
    refusal = assistant_refusal(conn, backend, agent_name=selected.name if selected is not None else None)
    if refusal is not None:
        raise refusal


def _workbench_selected_identity(conn, project_id, agent_id, agent_name):
    """Explain a stale configured selection only to an authorized project caller."""
    from core.services import sessions as workbench_sessions_service
    from core.vibe_agents import ensure_agent_selection_access
    from storage import project_access_service
    from storage.configured_assistants import assistant_refusal, configured_id

    try:
        identity = workbench_sessions_service.require_enabled_agent_identity(conn, agent_id=agent_id, agent_name=agent_name)
    except LookupError:
        identity = None
    else:
        if not configured_id(identity['backend']):
            return identity
    authorization = getattr(g, 'authorization_context', None)
    if authorization is not None and not _has_runtime_management_access(authorization) and not project_access_service.can_chat_project(conn, authorization, project_id):
        raise workbench_sessions_service.ProjectAccessDeniedError
    _, _, user_context = _remote_resource_access_context()
    selected = ensure_agent_selection_access(conn, agent_id=agent_id, agent_name=agent_name, user_context=user_context)
    if selected is not None:
        refusal = assistant_refusal(conn, selected.backend, agent_name=selected.name)
        if refusal is not None:
            raise refusal
    if identity is None:
        # A mismatched or unresolvable pair is not evidence of a deleted assistant.
        if configured_id(agent_id) or configured_id(agent_name):
            raise LookupError('Agent not found')
        return workbench_sessions_service.require_enabled_agent_identity(conn, agent_id=agent_id, agent_name=agent_name)
    return identity


def _assistant_refusal_response(refusal, *, starting=False):
    language = _request_ui_language()
    message = refusal.render(lambda key, **fields: t(key, language, **fields), starting=starting)
    return _coded_error_response(refusal.code, message, 409)


def _load_workbench_send_target(engine, session_id: str, *, continuing: bool = False):
    """Resolve the room, and the Session and Agent access of whoever answers in it, for a person's message or action."""
    from core.services import sessions as workbench_sessions_service

    with engine.connect() as conn:
        authorization = getattr(g, "authorization_context", None)
        session = workbench_sessions_service.get_session(
            conn, session_id, authorization_context=authorization, bot_conversation=True,
        )
        if authorization is not None and not _session_can_chat(conn, authorization, session_id):
            raise PermissionError("session chat access denied")
        _, _, user_context = _remote_resource_access_context()
        where = place(conn, session_id)
        answers = session
        if where.topic and where.person:
            answers = workbench_sessions_service.get_session(
                conn, where.person, authorization_context=authorization, bot_conversation=True,
            )
        # A continue-on-backend action checks its replacement Agent instead.
        if not continuing and where.person:
            _require_workbench_send_target(conn, answers, user_context)
    return session, user_context, where, answers


def _taken_message(body: dict, *, pending: bool = True):
    """An uncertain wake does not undo a durable send."""
    return jsonify({**body, **({'dispatch_pending': True} if pending else {})}), 200


def _person_input_metadata(conn, person: str, given: dict, web_push_user_key: str | None):
    """What the instance itself knows of a person's input: who, with which rights, from which device."""
    from storage import message_deliveries, resource_access_service
    from storage.agent_session_rows import visible_bot_session_agent_id
    from vibe.input_source import resolve_input

    metadata = resource_access_service.metadata_with_resource_user_context(
        {**given, "_web_push_user_key": web_push_user_key}, getattr(g, "authorization_context", None),
    )
    remote_authority = metadata.get(resource_access_service.RESOURCE_USER_CONTEXT_METADATA_KEY)
    if isinstance(remote_authority, dict) and visible_bot_session_agent_id(conn, person) is not None:
        identity = getattr(g, "remote_session_identity", None) or {}
        remote_authority[message_deliveries.WEB_BOT_CONVERSATION] = {
            key: identity[key]
            for key in (
                "sub", "browser_session_id", "authorization_ref", "_device_binding",
                "exp", "auth_time", "claims_issued_at", "iat",
            )
            if key in identity
        }
    # Overwrite caller-supplied resolved facts, including retries from old clients.
    surface_hint = metadata.pop("input_surface", None)
    resolved_input = resolve_input(
        conn, identity=getattr(g, "remote_session_identity", None),
        authorization=getattr(g, "authorization_context", None),
        client_hint=request.headers.get("X-Avibe-Input-Source"),
        surface_hint=surface_hint,
    )
    metadata["terminal_source"] = resolved_input.terminal
    return metadata, resolved_input


def _publish_updated(engine, session_id: str, message_ids) -> None:
    from storage import messages_service
    from vibe.sse_broker import broker

    with engine.connect() as conn:
        rows = [messages_service.get_message(conn, each, session_id=session_id, include_local_error_detail=True) for each in message_ids]
    for row in rows:
        # A board answer can target a private reply-tool mirror, never a chat update.
        if row is not None and row.get('type') in messages_service.TRANSCRIPT_TYPES:
            broker.publish('message.updated', row)


@app.route('/api/todos', methods=['GET'])
@app.route('/api/keeps', methods=['GET'])
def message_marks():
    from storage import message_todos

    context = g.authorization_context
    todo = request.path == '/api/todos'
    if todo and not manages(context):
        return jsonify({'error': 'forbidden'}), 403
    with _projects_engine().connect() as conn:
        conn.exec_driver_sql('BEGIN')
        return jsonify((message_todos.listed if todo else message_todos.keeps)(conn, context))


@app.route('/api/sessions/<session_id>/messages/<message_id>/todo', methods=['PUT'])
@app.route('/api/sessions/<session_id>/messages/<message_id>/keep', methods=['PUT'])
def sessions_message_mark(session_id: str, message_id: str):
    from storage import message_todos, message_reactions
    from vibe.sse_broker import broker

    context, engine = g.authorization_context, _projects_engine()
    todo = request.path.endswith('/todo')
    if todo and not manages(context):
        return jsonify({'error': 'forbidden'}), 403
    web_push_user_key, author_id, settled = _web_push_user_key(), _workbench_author_id(), []

    def tell(n, before):
        from core import todos
        from storage.rooms import place

        where = place(conn, session_id)
        metadata, _ = _person_input_metadata(conn, where.person, {}, web_push_user_key)
        scope_id = conn.exec_driver_sql('SELECT scope_id FROM agent_sessions WHERE id=?', (where.person,)).scalar()
        speaker = {'scope_id': scope_id, 'author_id': author_id, 'metadata': metadata, 'steer': _steer_session_messages_enabled()}
        if before and before['kind'] == 'ending':
            from core.topic_ending import on_the_list

            if (done := on_the_list(conn, context, session_id, message_id, request.json.get('waits'), lambda *_: speaker)) is not None:
                return settled.extend(done)
        todos.changed(conn, where, session_id, message_id, n, todos.state(before, n), message_reactions.person(context), speaker)

    try:
        with engine.begin() as conn:
            result, changed = message_todos.change(conn, context, session_id, message_id, request.json, todo=todo, tell=tell if todo else None)
    except LookupError:
        return jsonify({'error': 'not_found'}), 404
    except ValueError as exc:
        code = str(exc)
        return jsonify({'error': {'code': code}}), 409 if code in ('message_changed', 'topic_ended', 'already_handled') else 400
    if changed:
        if todo:
            message_todos.publish(engine, session_id)
            _reaction_teller.wake()
            _publish_updated(engine, session_id, settled)
        else:
            broker.publish('keeps.changed', {'person': message_reactions.person(context)})
    return jsonify(result)


@app.route("/api/sessions/<session_id>/messages/<message_id>/reaction", methods=["PUT"])
async def sessions_message_reaction(session_id: str, message_id: str):
    """Put an emoji on a message, change it, or take it back (``emoji: null``): one of each person. With ``words``
    (``text``, and ``nth``, which of the places where it stands) on these words of a partner's message.

    Whoever may write in the chat may do it. It stands there at once; the partner is told a little later.
    On a message of an ended topic too, which it does not bring back.
    """
    from core import reactions
    from core.reaction_emojis import known
    from storage import message_reactions, messages_service
    from storage.agent_session_rows import reserve_write_lock, session_is_runtime_owned
    from storage.background import run_update_event_transaction
    from storage.topic_list import put_away
    from vibe.sse_broker import broker

    payload = request.json
    if not isinstance(payload, dict) or "emoji" not in payload:
        return jsonify({"error": "emoji is required"}), 400
    wished, seen, words = payload["emoji"], payload.get("revision"), payload.get("words")
    if words is not None and not (isinstance(words, dict) and isinstance(words.get("text"), str) and type(words.get("nth")) is int):
        return jsonify({"error": "words need text and nth"}), 400
    emoji = known(wished) if wished is not None else None
    if wished is not None and emoji is None:
        return _coded_error_response("unknown_emoji", "This emoji cannot be put on a message.", 400)
    engine = _projects_engine()
    authorization = getattr(g, "authorization_context", None)

    def put():
        session, _, where, answers = _load_workbench_send_target(engine, session_id)
        if session_is_runtime_owned(session_id=session_id, visibility=session.get("visibility")):
            return None
        archived = session.get("status") == "archived"
        if archived and not where.topic:
            raise PermissionError("session is archived")
        web_push_user_key, author_id = _web_push_user_key(), _workbench_author_id()
        with run_update_event_transaction(engine) as conn:
            reserve_write_lock(conn)
            if archived and any(topic["project_archived"] for topic in put_away(conn, [session_id])):
                raise PermissionError("session is archived")
            target = reactions.target(conn, session_id, message_id)
            if not target:
                return None
            # ✅ on words he has not seen would be a yes to them. What he takes back needs no words.
            if emoji and type(seen) is int and seen < (json.loads(target["content_json"] or "{}").get("revision") or 0):
                return False
            speaker = None
            if where.person:
                metadata, _ = _person_input_metadata(conn, where.person, {}, web_push_user_key)
                speaker = {"scope_id": answers["scope_id"], "author_id": author_id, "metadata": metadata,
                           "steer": _steer_session_messages_enabled()}
            who = message_reactions.person(authorization)
            if words is None:
                changed = reactions.put(conn, where, session_id, message_id, who, emoji, speaker=speaker)
            elif target["author"] != "agent":
                return None
            else:
                changed = reactions.put_on_words(conn, where, session_id, target, who, emoji, words["text"], words["nth"], speaker=speaker)
        with engine.connect() as conn:
            return messages_service.get_message(conn, message_id, session_id=session_id, authorization_context=authorization), changed, reactions.at_hand(conn, who)

    try:
        done = await asyncio.to_thread(put)
    except LookupError as error:
        return jsonify({"error": str(error)}), 404
    except PermissionError as error:
        return _coded_error_response("session_send_forbidden", str(error), 403)
    if done is False:
        return _coded_error_response("message_changed", "This message has just changed.", 409)
    if done is None or done[0] is None:
        return _coded_error_response("not_found", "There is no such message in this chat.", 404)
    row, changed, at_hand = done
    if changed is None:
        return _coded_error_response("words_not_found", "These words do not stand in the message.", 409)
    if changed:
        _reaction_teller.wake()
        try:
            broker.publish("message.updated", row)
        except Exception:
            logger.warning("Could not publish a reaction", exc_info=True)
    return jsonify({"message_id": message_id, "reactions": row.get("reactions") or [], "marks": row.get("marks") or [],
                    "reactions_count": row.get("reactions_count", 0), "at_hand": at_hand})


@app.route("/api/sessions/<session_id>/messages", methods=["POST"])
async def sessions_messages_create(session_id: str):
    """Persist a user message and fire-and-forget the agent turn.

    Reserves the user's row, then asks the controller to start the turn
    (``/internal/dispatch_async``, 202). The agent's reply — and any
    notify/result — arrives over the persistent ``message.new`` session
    stream, not this response, so the HTTP request returns immediately and a
    closed browser tab can't cancel an in-flight turn. The controller
    atomically either starts the turn (we then promote the row to ``user``)
    or, when a turn is already running, promotes it to ``queued`` itself
    (send-while-busy). The legacy per-turn ``?stream=1`` SSE proxy was retired
    in Step 6 — the session-scoped stream replaced it.

    ``retry_for`` is a notice-bound action. Its input and idempotency identity
    are derived from durable server state; it never consumes the composer draft.
    """

    from core.agent_input import is_voice_input
    from core.services import sessions as workbench_sessions_service
    from storage.configured_assistants import ConfiguredAssistantRefusal
    from core.web_push_notifications import (
        WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA,
        web_push_authorization_context_record,
    )
    from modules.im.message_facts import workbench_message_kind
    from storage import messages_service, resource_access_service
    from storage.agent_session_rows import session_is_runtime_owned
    from vibe import internal_client

    from core import message_answers
    from storage.message_deliveries import human_text

    payload = request.json or {}
    retry_for = payload.get("retry_for")
    # Retry offers only "Continue with Vibey". Other switches belong to the Session picker.
    continue_on_backend = payload.get("continue_on_backend")
    if continue_on_backend is not None and (retry_for is None or continue_on_backend != "vibey"):
        return jsonify({"error": "invalid continue_on_backend"}), 400
    if retry_for is not None:
        if not isinstance(retry_for, str) or not retry_for.strip():
            return jsonify({"error": "invalid retry_for"}), 400
        # This is an action, not a caller-supplied replacement prompt. Do not
        # accept attachments, identities, or quick-reply metadata alongside it.
        payload = {"text": "continue"}
    # Answer attribution is a server fact, never a caller hint, even for a plain send.
    incoming_metadata = payload.get('metadata') or {}
    if not isinstance(incoming_metadata, dict):
        return _coded_error_response('invalid_answer', 'invalid_answer', 400)
    from storage import revision_replies
    incoming_metadata.pop('answers_message', None)
    incoming_metadata.pop('_answer_reference', None)
    incoming_metadata.pop(revision_replies.FACTS, None)
    incoming_metadata.pop(message_reactions.TICKED, None)
    held = incoming_metadata.pop('held_revision', None)
    held_above = incoming_metadata.pop('held_revisions', None)
    payload['metadata'] = incoming_metadata
    # Both the answer fingerprint and the composer key precede the delivery snapshot.
    for part in (payload, payload.get("content")):
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            part["text"] = human_text(part["text"])
    try:
        answer = message_answers.parse(payload)
    except (ValueError, TypeError, AttributeError):
        return _coded_error_response("invalid_answer", "invalid_answer", 400)
    native_answer = answer is not None and not answer.legacy
    text = payload.get("text")
    content = payload.get("content")
    if isinstance(content, dict):
        for private in (message_quotes.KEY, message_quotes.PASSAGES, 'quote', 'passages'):
            content.pop(private, None)
        if isinstance(content.get("references"), list):
            # Never persist private contact nicknames in delivery/message snapshots;
            # read-time enrichment resolves live names solely for the personal owner.
            content["references"] = [
                {k: v for k, v in ref.items() if k != "display_name"}
                if isinstance(ref, dict) and ref.get("kind") == "mail"
                else ref
                for ref in content["references"]
            ]
    quote, passages = (payload.get('quote'), payload.get('passages')) if not retry_for else (None, None)
    if text is None and not content:
        return jsonify({"error": "text or content is required"}), 400
    # A quick-reply click tags the row with the agent message it answers.
    quick_reply_for = (payload.get("metadata") or {}).get("quick_reply_for")
    answer_action = bool(quick_reply_for or payload.get("in_reply_to"))
    # Send again on an unconfirmed message is not a composer submit: what the person is typing stays.
    keep_draft = payload.get("keep_draft") is True
    message_kind = workbench_message_kind(payload, quick_reply_for)
    if retry_for:
        message_kind = "quick_reply"
    def request_identity():
        return _web_push_user_key(), _workbench_author_id(), _projects_engine()

    web_push_user_key, workbench_author_id, engine = await asyncio.to_thread(request_identity)
    web_push_authorization_context = web_push_authorization_context_record(
        web_push_user_key,
        getattr(g, "authorization_context", None),
    )

    try:
        # ``session_id`` is the room: what is said, drafted and answered stands there.
        # ``where.person`` is the Session whose Turn takes it. In a main chat they are one.
        session, user_context, where, answers = await asyncio.to_thread(
            _load_workbench_send_target, engine, session_id, continuing=continue_on_backend is not None,
        )
    except ConfiguredAssistantRefusal as err:
        return _assistant_refusal_response(err)
    except LookupError as err:
        if native_answer:
            return jsonify({"answer": answer.receipt("not_found")}), 404
        return jsonify({"error": str(err)}), 404
    except PermissionError as err:
        if native_answer:
            return jsonify({"answer": answer.receipt("forbidden")}), 403
        return _coded_error_response("session_send_forbidden", str(err), 403)

    # A stale tab cannot start a turn in an archived or runtime-owned Session,
    # even though the reserved workspace-notifications row appears in the inbox.
    if session.get("status") == "archived" and not where.topic:  # An ended topic comes back with his words, below.
        if native_answer:
            return jsonify({"answer": answer.receipt("stale")}), 409
        return _session_archived_response(topic_list=await _topic_copy_for_session(session_id))
    if session_is_runtime_owned(session_id=session_id, visibility=session.get("visibility")):
        return _reserved_session_response(RESERVED_SESSION_READ_ONLY_I18N_KEY)
    if where.person is None:
        return _nobody_there()

    continue_agent = None
    continue_idle_through_turn = None
    if continue_on_backend is not None:
        if _is_bot_session(where.person):
            return jsonify({"ok": False, "error": "instance_access_forbidden"}), 403
        from core.vibe_agents import VibeAgentAccessError, ensure_agent_selection_access

        # The store's constructor checks and prefills state: off the event loop.
        continue_agent = await asyncio.to_thread(_builtin_agent_for_backend, continue_on_backend)
        # The notice may be older than the state it was offered for: recheck, at the
        # click, the same answers the offer was made from (``_builtin_vibey_available``).
        if continue_agent is None or await asyncio.to_thread(_backend_supply_blocked, continue_on_backend):
            return _coded_error_response(
                "continue_agent_unavailable",
                _topic_list_web_t(
                    "errors.sessionContinueAgentUnavailable",
                    _request_ui_language(),
                    backend=display_name_for_backend(continue_on_backend),
                ),
                409,
            )
        try:
            await _session_db(engine.connect, ensure_agent_selection_access, agent_id=continue_agent.id, user_context=user_context)
        except VibeAgentAccessError as err:
            return _coded_error_response("session_send_forbidden", str(err), 403)
        # The switch commits only with the controller there to run the input it
        # retries: committing it for a dispatch that cannot happen would move the
        # session for nothing.
        refusal, continue_idle_through_turn = await _backend_switch_preflight(
            engine, session_id, continue_agent.backend, require_controller=True
        )
        if refusal is not None:
            return refusal

    dispatch_text = (
        (text if isinstance(text, str) else None)
        or (content.get("text") if isinstance(content, dict) else None)
        or ""
    )

    # Resolve uploaded-attachment refs (media tokens the browser holds) to local
    # file specs the agent turn can read. Done here (not in the browser) so a
    # filesystem path never leaves the server.
    attachment_specs: list = []
    raw_attachments = content.get("attachments") if isinstance(content, dict) else None
    if raw_attachments:
        from core.workbench_media import resolve_attachment_specs

        attachment_specs = await _session_db(
            engine.connect, resolve_attachment_specs, session_id=session_id, attachments=raw_attachments,
        )

    # Do not freeze a reply or advance a draft for an empty composer. Retry
    # resolves its retained input later; old file-only answers still need their
    # operation replay check before refusing a fresh retired shape.
    if not retry_for and not answer and not dispatch_text.strip() and not attachment_specs:
        return jsonify({'error': 'empty submission'}), 400

    switched: dict[str, Any] = {}

    reserved_answer = answer

    from storage.background import run_update_event_transaction

    def _publish_answered_message() -> None:
        if reserved_answer is not None:
            _publish_updated(engine, session_id, [reserved_answer.request_id])

    def _delivery_response_payload(row: dict, conn) -> dict:
        from storage import message_deliveries

        payload = message_deliveries.public_delivery_payload(row, conn, getattr(g, "authorization_context", None))
        if row["state"] in ENQUEUED_SUBMISSION_STATES or row["state"] == "reserved":
            payload["queued"] = True
        if row["state"] == "queued":
            payload["type"] = "queued"
        return payload

    def _replay(existing: dict, conn) -> dict:
        from storage import message_deliveries

        state = existing["state"]
        # Accepted segments can share one transcript Message. Return its
        # canonical id, while preserving this segment's delivery_id.
        accepted = (
            messages_service.get_message(conn, shown_id(existing["message_id"]), session_id=session_id,
                                         authorization_context=getattr(g, "authorization_context", None))
            if existing.get("message_id") else None
        )
        body = accepted or _delivery_response_payload(existing, conn)
        body.update(
            delivery_id=shown_id(existing["id"]), delivery_state=state, duplicate=True,
            draft=_session_draft_payload(message_deliveries.get_draft_state(conn, session_id, getattr(g, "authorization_context", None))),
            draft_advanced=False,
        )
        status = 200 if accepted else 202
        if state == "reserved":
            if message_deliveries.last_history_event(existing).get("kind") != "web_replay":
                message_deliveries.cas_delivery(
                    conn, existing["id"], expected_version=existing["version"], expected_states=("reserved",),
                    values={}, history_event={"kind": "web_replay"},
                )
            return {"_response": {"body": body, "pending": True}}
        if state == "retired":
            body["dispatch_error"] = "dispatch_failed"
            status = 409
        return {"_response": {"body": body, "status": status}}

    quota_wake = False
    reopened = None

    def _persist_user_row() -> dict | None:
        """Atomically persist one unaccepted submission as a Delivery."""
        nonlocal reserved_answer, quota_wake, message_kind, reopened

        from dataclasses import replace

        from core import reactions
        from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
        from storage import message_deliveries, topic_list, turn_speech
        from storage.agent_session_rows import is_bot_session, reserve_write_lock, visible_bot_session_agent_id
        from storage.optional_step import StepFailed, optional_step

        # Read before the writer reservation, never inside it.
        steer_user_input = _steer_session_messages_enabled()
        if retry_for:
            from core.services import settings as settings_service

            # The durable display shares the failure notice's owner language.
            retry_language = settings_service.load_config_or_default().language
        authorization, certain = getattr(g, "authorization_context", None), []
        if passages and isinstance(text, str):  # Many long messages may have to be read for it.
            with engine.connect() as conn:
                certain = message_quotes.passages(conn, session_id, text, passages, authorization)
        letter = _letter_to_quote(session_id, quote)
        with run_update_event_transaction(engine) as conn:
            reserve_write_lock(conn)
            ended = workbench_sessions_service.is_session_archived(conn, session_id)
            if ended and not where.topic:
                return None
            reply = None if retry_for else revision_replies.admission(session_id, authorization, held, held_above)
            if continue_agent is None:
                current_session = workbench_sessions_service.get_session(
                    conn, session_id, authorization_context=authorization, bot_conversation=True,
                    **({'reply_admission': reply} if reply is not None else {}),
                )
                if authorization is not None and not _session_can_chat(conn, authorization, session_id):
                    raise PermissionError("session chat access denied")
                _require_workbench_send_target(conn, answers if where.topic else current_session, user_context)
            if answer is not None and answer.quick and where.topic:
                from core.topic_ending import press

                def speaker(conn, where):
                    metadata, _ = _person_input_metadata(conn, where.person, {}, web_push_user_key)
                    return {"scope_id": answers["scope_id"], "author_id": workbench_author_id, "metadata": metadata,
                            "steer": steer_user_input}

                if (pressed := press(conn, authorization, session_id, answer.request_id, answer.choice, speaker)) is not None:
                    done = pressed["outcome"] == "accepted"  # No input for the partner, and no Turn.
                    # What "Undo" on the page has to hand over, so that an old one takes no later end back.
                    token = (((pressed.get("session") or {}).get("metadata") or {}).get("archived") or {}).get("token")
                    return {"_response": {"status": 200 if done else 409, "settled": pressed.get("settled"), "ended": pressed.get("session"),
                                          "body": {"answer": {**answer.receipt(pressed["outcome"]), "choice": pressed.get("choice"),
                                                              **({"undo_token": token} if token else {})}}}}
            if answer is not None:
                refused = message_answers.prepare(
                    conn, session_id, web_push_user_key, answer, context=authorization, reply=reply, person=where.person,
                )
                if refused is not None and refused.get("legacy_passthrough"):
                    # Released clients dispatch unmatched targets/options as ordinary input.
                    reserved_answer = None
                    if refused.get('private_target'):
                        # Dispatch the words only, without forwarding a hidden message reference.
                        incoming_metadata.pop('quick_reply_for', None)
                        message_kind = workbench_message_kind(payload, None)
                        if reply is not None:
                            reply.hint = None
                elif refused is not None:
                    # A repeated operation has an answer receipt, not a second input.
                    if refused['body'].get('dispatch_error') == 'dispatch_pending':
                        prior = message_deliveries.get_delivery(
                            conn, heard_id(session_id, refused['body']['answer']['delivery_id']))
                        if prior and room_of(prior) == session_id and prior['state'] == 'reserved':
                            replay = _replay(prior, conn)
                            replay['_response']['body'].update(refused['body'])
                            return replay
                    return {"_response": refused}
            # The notice action has its own durable identity. Ordinary sends take
            # their 24h key under the same write lock as the new reservation.
            client_id = (payload.get("metadata") or {}).get("client_message_id")
            reader = _notification_user_key_for_context(authorization)
            # Only the direct owner's resend is one action across devices. Keep
            # the actual sender for admission, attribution and notifications.
            owner_resend = (
                isinstance(client_id, str) and client_id.startswith("resend:")
                and authorization is not None and authorization.can_change_owner_machine_settings
            )

            def composer_key(actor):
                return message_deliveries.composer_delivery_key(
                    session_id, actor, client_id,
                    text=dispatch_text, content=content if isinstance(content, dict) else None, quote=quote, passages=passages,
                    answer_to=answer.request_id if answer else None,
                    message_kind=message_kind, voice=is_voice_input(payload.get("metadata")),
                )

            def bring_back():
                nonlocal reopened
                if ended and (reopened := workbench_sessions_service.reopen_topic(conn, session_id, authorization)) is None:
                    raise workbench_sessions_service.SessionArchivedError(session_id)  # Its Project is archived.

            # Bound answers own operation-level receipts.
            dedupe_key = composer_key("owner" if owner_resend else reader) if reserved_answer is None else None
            if dedupe_key is not None:
                existing = message_deliveries.existing_composer_delivery(conn, dedupe_key)
                if owner_resend and existing is None:
                    # A receipt written before upgrade still has its device key.
                    existing = message_deliveries.existing_composer_delivery(conn, composer_key(reader))
                if existing is not None:
                    retried = message_deliveries.reserve_rejected_composer_delivery(conn, existing)
                    if retried is None:
                        return _replay(existing, conn)
                    bring_back()
                    # Only the request that reclaimed the definitive rejection may
                    # wake the controller. This is not a second submit or draft clear.
                    return {
                        **_delivery_response_payload(retried, conn),
                        "draft": _session_draft_payload(message_deliveries.get_draft_state(conn, session_id, authorization)),
                        "draft_advanced": False,
                    }
            bring_back()
            delivery_id = heard_id(session_id, message_deliveries.new_delivery_id())
            message_metadata, resolved_input = _person_input_metadata(
                conn, where.person, payload.get("metadata") or {}, web_push_user_key,
            )
            if reply is not None:
                reply.load(conn)
                if reply.unverified:
                    message_metadata.pop('quick_reply_for', None)
                    incoming_metadata.pop('quick_reply_for', None)
                    message_kind = workbench_message_kind(payload, None)
            message_metadata.pop(WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA, None)
            if web_push_authorization_context is not None:
                message_metadata[WEB_PUSH_AUTHORIZATION_CONTEXTS_METADATA] = [
                    web_push_authorization_context
                ]
            stored = content if isinstance(content, dict) else None
            # Only a choice that counts: what an old page sends for a button that is gone is said to other words by now.
            button = (message_quotes.pressed(conn, session_id, reserved_answer.request_id, reply.held_of(reserved_answer.request_id) if reply else None)
                      if reserved_answer and reserved_answer.quick and not (reply and reply.unverified) else None)
            if button:
                stored = {**(stored or {}), message_quotes.KEY: button}
            elif quote is not None:
                stored = {**(stored or {}), message_quotes.KEY: message_quotes.capture(conn, session_id, quote, letter=letter)}
            if certain:
                stored = {**(stored or {}), message_quotes.PASSAGES: certain}
            envelope = InputEnvelope(
                session_id=where.person,
                room_id=where.topic,
                scope_id=answers["scope_id"],
                sender=InputSender("user", workbench_author_id, payload.get("author_name")),
                kind="user",
                provenance=InputProvenance(
                    source="failure_retry" if retry_for else "web_composer",
                    here=resolved_input.here if not retry_for else None,
                ),
                dispatch_text=dispatch_text,
                text=text if isinstance(text, str) else None,
                content=stored,
                metadata=message_metadata,
                message_kind=message_kind,
                to_bot=is_bot_session(conn, where.person),
                # A Turn from before topics came on answers with its end, in the main chat only.
                next_turn=bool(where.topic and not turn_speech.live_marked(conn, where.person)),
                steer_user_input=steer_user_input,
            )
            from core.backend_failure_retry import existing_retry

            # A repeated click resolves to the retry it already made, without moving
            # the session again (the user may have picked another Agent since).
            if continue_agent is not None and existing_retry(conn, session_id, retry_for) is None:
                # Same switch the Chat header's picker makes, with its guards; a
                # refused retry below rolls it back with everything else.
                switched["session"] = workbench_sessions_service.update_session(
                    conn,
                    session_id,
                    agent_id=continue_agent.id,
                    agent_name=continue_agent.name,
                    agent_backend=continue_agent.backend,
                    agent_variant=continue_agent.backend,
                    model=continue_agent.model,
                    reasoning_effort=continue_agent.reasoning_effort,
                    runtime_idle_through_turn=continue_idle_through_turn,
                    authorization_context=getattr(g, "authorization_context", None),
                )
            if retry_for:
                from core.backend_failure_retry import reserve_retry

                row = reserve_retry(
                    conn,
                    session_id=where.person,
                    notice_id=retry_for,
                    envelope=envelope,
                    language=retry_language,
                    authorization=authorization,
                )
                # Only the live Retry lookup can supply this owner.
                quota_wake = row.get("dedupe_key") == f"quota:{where.person}"
            else:
                from storage import empty_topic

                if empty_topic.mark_non_empty(conn, session_id):
                    switched["became_non_empty_scope_id"] = current_session.get("scope_id")
                    switched["became_non_empty"] = True
                if where.topic and topic_list.title_from_first_words(conn, current_session, dispatch_text, attachment_specs):
                    # Every list that shows it hears its first name.
                    switched["session"] = workbench_sessions_service.get_session(conn, session_id, authorization_context=authorization)
                if where.topic and ((dispatch_text or "").strip() or attachment_specs):
                    workbench_sessions_service.emit_person_topic_opened_line(
                        conn, session_id, authorization_context=authorization,
                    )
                witnessed = reply is not None and (reply.head is not None or reply.target is not None or bool(reply.older))
                ticked, bind = [], None
                try:
                    with optional_step(conn):  # Nothing about an emoji keeps his words back.
                        ticked, bind = reactions.along(conn, session_id, message_reactions.person(authorization))
                except StepFailed:
                    logger.warning("Could not tell of the emojis with the words", exc_info=True)
                if ticked:
                    envelope = replace(envelope, metadata={**(envelope.metadata or {}), message_reactions.TICKED: ticked})
                row = admit_input(
                    conn, envelope, delivery_id=delivery_id, dedupe_key=dedupe_key,
                    admission_context={revision_replies.FACTS: True, **({revision_replies.OLDER: reply.older} if reply.older else {})} if witnessed else None,
                ).delivery
                if ticked and row["id"] == delivery_id:
                    try:
                        with optional_step(conn):
                            bind(delivery_id)
                    except StepFailed:
                        logger.warning("Emojis told with the words are still owed", exc_info=True)
                if witnessed:
                    try:
                        reply.freeze(conn, row, reserved_answer)
                    except Exception as exc:
                        # Do not commit a Delivery without the freeze it requires.
                        raise revision_replies.ReservationFailed from exc
            if reserved_answer is not None:
                message_answers.bind(conn, session_id, web_push_user_key, reserved_answer, row['id'],
                                     unverified=bool(reply and reply.unverified))
            if not retry_for and (reserved_answer or quote or certain):
                from storage import message_todos

                try:
                    with optional_step(conn):
                        card = reserved_answer.request_id if reserved_answer and not (reply and reply.unverified) else None
                        message_todos.remember(conn, session_id, row['id'], card,
                                               (stored or {}).get(message_quotes.KEY) if quote else None, certain,
                                               button=bool(card and reserved_answer.quick))
                except StepFailed:
                    logger.warning('Could not associate an answer with its to-do', exc_info=True)
            if not (answer_action or retry_for or keep_draft) and message_deliveries.owns_draft(authorization):
                message_deliveries.set_draft(conn, session_id, None)
            draft = message_deliveries.get_draft_state(conn, session_id, authorization)
            workbench_sessions_service.touch_session(conn, session_id)
            result = message_deliveries.public_delivery_payload(row, conn, authorization)
        result["draft"] = _session_draft_payload(draft)
        result["draft_advanced"] = not bool(answer_action or retry_for or keep_draft)
        return result

    # Reserve the row FIRST (pending), then decide by the dispatch outcome.
    from core.backend_failure_retry import RetryUnavailable

    try:
        message = await asyncio.to_thread(_persist_user_row)
    except revision_replies.ReservationFailed as exc:
        logger.error('Revision reservation rolled back: %s', type(exc.__cause__).__name__)
        return _coded_error_response('unavailable', 'unavailable', 503)
    except ConfiguredAssistantRefusal as err:
        return _assistant_refusal_response(err)
    except RetryUnavailable as error:
        return _coded_error_response(error.code, error.code, 409)
    except workbench_sessions_service.SessionArchivedError:
        return _session_archived_response(topic_list=await _topic_copy_for_session(session_id))
    except workbench_sessions_service.SessionBackendLockedError as err:
        return _backend_locked_response(err)
    except (ValueError, LookupError) as err:
        if answer is not None and isinstance(err, LookupError):
            if native_answer:
                return jsonify({"answer": answer.receipt("not_found")}), 404
            return jsonify({"error": str(err)}), 404
        if continue_agent is None:
            raise
        return jsonify({"error": str(err)}), 400
    except PermissionError as err:
        if native_answer:
            return jsonify({"answer": answer.receipt("forbidden")}), 403
        if answer is not None:
            return _coded_error_response("session_send_forbidden", str(err), 403)
        if continue_agent is None:
            return _coded_error_response("session_send_forbidden", str(err), 403)
        return jsonify({"error": str(err)}), 403
    if message is not None and "_response" in message:
        result = message["_response"]
        if result.get("pending"):
            return _taken_message(result["body"])
        if result.get("publish_answer"):
            try:
                await asyncio.to_thread(_publish_answered_message)
            except Exception:
                logger.warning("Could not publish replayed answer", exc_info=True)
        if result.get("settled"):
            from storage import message_todos
            from vibe.sse_broker import broker

            message_todos.publish(engine, session_id)
            try:
                await asyncio.to_thread(_publish_updated, engine, session_id, result["settled"])
            except Exception:
                logger.warning("Could not publish a decided question", exc_info=True)
            if result["ended"]:
                broker.publish("session.activity", {"session_id": session_id, "scope_id": result["ended"]["scope_id"], "event": "archived"})
        return jsonify(result["body"]), result["status"]
    if message is None:
        # Archived between the pre-flight check and the reservation — stay terminal.
        if native_answer:
            return jsonify({"answer": answer.receipt("stale")}), 409
        return _session_archived_response(topic_list=await _topic_copy_for_session(session_id))
    if reopened is not None:
        _publish_restored(reopened)
    # A page knows only the shown id. The controller and the Delivery know the one it was taken under.
    taken = heard_id(session_id, str(message["id"]))
    if switched.get("became_non_empty"):
        from vibe.sse_broker import broker

        try:
            broker.publish(
                "session.activity",
                {"session_id": session_id, "scope_id": switched.get("became_non_empty_scope_id"), "event": "created"},
            )
        except Exception:
            logger.warning("Could not publish newly populated Session", exc_info=True)
    if switched.get("session") is not None:
        from vibe.sse_broker import broker

        try:
            _publish_session_update_activity(broker, session_id=session_id, session=switched["session"])
        except Exception:
            logger.warning("Could not publish the changed Session", exc_info=True)
    if retry_for:
        # Retained pre-write input comes from its immutable Delivery, including
        # attachments. The controller independently reconstructs the same input.
        content = message.get("content") or {}
        dispatch_text = message.get("dispatch_text") or message.get("text") or ""
        from core.workbench_media import resolve_attachment_specs

        attachment_specs = await _session_db(
            engine.connect, resolve_attachment_specs, session_id=session_id, attachments=content.get("attachments") or [],
        )
    from storage import message_deliveries

    internal_resume = bool(
        retry_for and message_deliveries.is_vibey_resume_payload(message)
    )
    if (
        not dispatch_text.strip()
        and not attachment_specs
        and not (retry_for and message.get("state") == "accepted")
        and not internal_resume
        and not quota_wake
    ):
        from storage import message_deliveries

        await _session_db(
            lambda: run_update_event_transaction(engine), message_deliveries.retire_reserved, where.person, taken,
            reason='empty_submission',
        )
        return jsonify({"error": "empty submission"}), 400
    # Session/page-scoped model (the web Chat): fire-and-forget the turn; the
    # reply arrives over ``message.new``. The controller atomically either lets
    # the turn start (we then promote the row to user) or — if a turn is already
    # running — promotes this row to queued itself (send-while-busy), so we never
    # write a second row and there's no enqueue/flush race and no transcript flash.
    dispatch_payload = {
        "session_id": where.person,
        "text": dispatch_text,
        "scope_id": answers["scope_id"],
        "user_message_id": taken,
        "display_text": message.get("text") or "",
        "content": content if isinstance(content, dict) else None,
        "metadata": payload.get("metadata") or {},
        "author_id": workbench_author_id,
        "author_name": payload.get("author_name"),
        "files": attachment_specs,
        "message_id": taken,
        "message_kind": message_kind,
    }

    if quota_wake:
        dispatch_payload = {"session_id": where.person, "user_message_id": taken}

    def _accepted_message_id(current: dict):
        if current["state"] == "accepted" or (status == 202 and body.get("delivery_state") == "accepted"):
            return shown_id(current.get("message_id") or body.get("message_id") or message["id"])
        return None

    def _read_accepted(conn, accepted_id):
        return messages_service.get_message(conn, accepted_id, session_id=session_id,
                                            authorization_context=getattr(g, "authorization_context", None))

    def _current_delivery_response() -> tuple[dict, dict | None]:
        from storage import message_deliveries
        from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID

        with engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")  # Its state, and whether the next Turn begins with it, are of one moment.
            current = message_deliveries.get_delivery(conn, taken)
            if current is None:
                return {**message, "state": "retired"}, None
            held_retry = retry_for and current["state"] == "queued" and message_deliveries.failure_retry_state(current) == "reserved"
            materialized_payload = (
                message_deliveries.execution_delivery_payload(conn, current)
                if current is not None and current.get("snapshot_json") is None and current.get("message_id")
                else None
            )
            # A workspace-addressed notice retries in the Session its failure names
            # (``core.backend_failure_retry``); its row stays in the workspace Session.
            retry_notice = (
                messages_service.get_message(conn, retry_for, include_local_error_detail=True)
                if retry_for else None
            )
            if retry_notice is not None and retry_notice.get("session_id") not in {
                session_id, WORKSPACE_NOTICE_SESSION_ID,
            }:
                retry_notice = None
            payload = _delivery_response_payload(materialized_payload or current, conn)
            accepted = None
            # An answer must still be read back after its separate acknowledgement commits.
            if reserved_answer is None and payload["state"] != "retired" and (accepted_id := _accepted_message_id(payload)):
                try:
                    accepted = _read_accepted(conn, accepted_id)
                except Exception as exc:
                    logger.warning("Could not read accepted Message %s: %s", accepted_id, type(exc).__name__)
        if held_retry:
            payload["_held_retry"] = True
        payload["draft"] = message["draft"]
        payload["draft_advanced"] = message["draft_advanced"]
        if retry_notice is not None:
            from vibe.sse_broker import broker

            payload["retry_notice"] = {
                **retry_notice,
                "metadata": message_deliveries.public_message_metadata(
                    retry_notice.get("metadata"),
                    include_local_error_detail=_has_runtime_management_access(
                        getattr(g, "authorization_context", None),
                    ),
                ),
            }
            # An upsert of an existing notice is not new user communication.
            try:
                broker.publish("message.updated", retry_notice)
            except Exception:
                logger.warning("Could not publish retry notice", exc_info=True)
        return payload, accepted

    def _retire_unclaimed_delivery(reason: str) -> bool:
        from storage import message_deliveries
        from storage.agent_session_rows import reserve_write_lock

        with run_update_event_transaction(engine) as conn:
            reserve_write_lock(conn)
            retired = message_deliveries.retire_reserved(
                conn,
                where.person,
                taken,
                reason=reason,
            )
            if reserved_answer is not None and retired:
                message_answers.failed(conn, session_id, web_push_user_key, reserved_answer, taken, reason)
        return retired

    try:
        result = await internal_client.dispatch_async(dispatch_payload)
        status = result.get("status_code")
        body = result.get("body") or {}
        if not isinstance(body, dict) or not isinstance(status, int):
            raise ValueError("invalid dispatch response")
        body = _for_room(body, session_id)
    except Exception as exc:
        # Even a missing socket leaves a durable input for startup and periodic recovery.
        logger.warning("Wake unconfirmed for Delivery %s: %s", message["id"], type(exc).__name__)
        status, body = None, {}

    rejected = status is not None and status >= 400 and (body.get("ok") is False or body.get("error") or body.get("code"))
    retired = False
    if rejected:
        try:
            retired = await asyncio.to_thread(_retire_unclaimed_delivery, f"internal_dispatch_rejected_{status}")
        except Exception as exc:
            # A rolled-back retirement still leaves the reservation recoverable.
            logger.warning("Could not retire Delivery %s: %s", message["id"], type(exc).__name__)
    try:
        current, accepted = await asyncio.to_thread(_current_delivery_response)
    except Exception as exc:
        logger.warning("Could not refresh Delivery %s: %s", message["id"], type(exc).__name__)
        current, accepted = dict(message), None
        if retired:
            current["state"] = "retired"
        elif not rejected:
            status = None
        current["_held_retry"] = bool(retry_for and message["state"] == "queued")
    held_retry = current.pop("_held_retry", False)
    state = current["state"]
    if state in ("reserved", "retired") and not retry_for:
        from vibe.sse_broker import broker

        try:
            broker.publish("queue.updated", {"session_id": session_id})
        except Exception:
            logger.warning("Could not refresh the committed queue", exc_info=True)
    if state == "retired":
        if status == 202 and not retry_for:
            # Stop may have won after admission. It is not a refused send.
            return jsonify({**current, **body}), 202
        if retry_for and status == 409:
            return jsonify({**current, **body}), 409
        if retry_for and not rejected:
            return jsonify({**current, "code": "retry_stale", "error": "retry_stale"}), 409
        return jsonify({**current, "dispatch_error": "dispatch_failed", "detail": body}), 502 if rejected else 409

    pending = status != 202 or body.get("delivery_state") == "reserved"
    if pending and held_retry:
        # The original hold predates this Retry click. Keep the action available.
        if status == 409:
            return jsonify({**current, **body}), 409
        return jsonify({**current, "dispatch_error": "dispatch_failed" if rejected else "internal_unavailable"}), 502

    answer_receipt = None
    if reserved_answer is not None and state in ADMITTED_DELIVERY_STATES:
        def acknowledge():
            from storage.agent_session_rows import reserve_write_lock

            with engine.begin() as conn:
                reserve_write_lock(conn)
                receipt, changed = message_answers.acknowledge(
                    conn, session_id, web_push_user_key, reserved_answer, taken,
                )
            return receipt, changed

        try:
            answer_receipt, newly_acknowledged = await asyncio.to_thread(acknowledge)
            if newly_acknowledged:
                await asyncio.to_thread(_publish_answered_message)
        except Exception:
            logger.warning("Answer receipt can be recovered by operation id", exc_info=True)
            pending = True
    if reserved_answer is not None:
        current["answer"] = answer_receipt or reserved_answer.receipt(None, message["id"])
        if not answer_receipt:
            current["dispatch_error"] = "dispatch_pending"  # Native operation receipt contract.
    if accepted_id := _accepted_message_id(current):
        if reserved_answer is not None:
            try:
                accepted = await _session_db(engine.connect, _read_accepted, accepted_id)
            except Exception as exc:
                logger.warning("Could not read accepted Message %s: %s", accepted_id, type(exc).__name__)
                accepted = None
        if accepted is not None:
            response = {
                **accepted, **(body if status == 202 else {}),
                "delivery_id": message["id"], "state": "accepted", "delivery_state": "accepted",
                "message_id": accepted_id, "queued": False,
                **{key: current[key] for key in ("draft", "draft_advanced", "answer", "retry_notice") if key in current},
            }
            return _taken_message(response) if pending else (jsonify(response), 201)
        pending = True
    if pending:
        return _taken_message({**current, "delivery_state": state, "queued": state == "reserved" or bool(current.get("queued"))})
    # The row was read after the dispatch had answered: a Turn may have taken in between what waited then.
    if state not in ENQUEUED_SUBMISSION_STATES:
        body = {**body, "queued": False}
    return jsonify({**current, **body}), 202


def _is_browser_handover_response(path):
    return re.fullmatch(r"/api/sessions/[^/]+/browser-handovers(?:/[^/]+/take-back)?", path) is not None


async def _browser_handover_refusal_code(scope):
    from core import browser_channel_runtime
    from vibe.browser_channel_setting import chat_access_refusal

    projection = scope.get(browser_channel_runtime.ACCOUNT_PROJECTION)
    if projection is None or projection.audience is None:
        return None
    return await asyncio.to_thread(chat_access_refusal, *projection.audience)


app.add_middleware(browser_channel_runtime.AccountOutput, path="/api/sessions/",
                   path_filter=_is_browser_handover_response, refusal_code=_browser_handover_refusal_code)
app.add_middleware(browser_channel_runtime.AccountOutput, path=browser_channel_runtime.RELAY_CONNECTION_PATH,
                   path_filter=lambda path: path == browser_channel_runtime.RELAY_CONNECTION_PATH, relay=True)

@app.route("/api/sessions/<session_id>/browser-handovers", methods=["GET"])
@app.route("/api/sessions/<session_id>/browser-handovers/<hold_id>/take-back", methods=["POST"])
async def sessions_browser_handovers(session_id: str, hold_id: str | None = None):
    import httpx

    from core import browser_channel_runtime, device_channel_release
    from core.mobile_health_contract import MobileError
    from storage import project_access_service, rooms
    from vibe import internal_client

    scope = request._request.scope
    projection = scope[browser_channel_runtime.ACCOUNT_PROJECTION]
    authority = _request_authorization_context()
    if authority is None or not authority.can_chat:
        return projection.reject("forbidden", 403)
    payload = {}
    if authority.is_remote:
        if not authority.subject or not authority.instance_id:
            return projection.reject("forbidden", 403)
        payload.update(subject=authority.subject, instance_id=authority.instance_id)
    elif (not authority.is_instance_owner or authority.subject is not None or authority.instance_id is not None
          or not _is_direct_loopback_connection()):
        return projection.reject("forbidden", 403)
    else:
        # Only the gateway can assert a direct local owner. The controller
        # resolves the paired Personal owner from the grant and local registry.
        payload["local_owner"] = True
    allowed = await _session_db(_projects_engine().connect, _session_can_chat, authority, session_id)
    if not allowed:
        return projection.reject("not_found", 404)

    def where(conn):
        return rooms.place(conn, session_id).person or session_id, project_access_service.can_read_partner_topic(conn, authority)

    # The browser is lent to the partner. Who reads its topics sees each card in its room; anybody else has all of his here.
    payload["session_id"], reads_topics = await _session_db(_projects_engine().connect, where)
    if reads_topics and hold_id is None:
        payload["room"] = session_id
    # The outer output fence uses this only to distinguish a proven Off from
    # a temporary unavailable response for this authorized projection.
    identity = getattr(g, "remote_session_identity", None) or {}
    projection.audience = authority.instance_id, identity.get("_device_binding")
    if hold_id is not None:
        payload["hold_id"] = hold_id
    try:
        projection.generation = await asyncio.to_thread(
            device_channel_release.select_browser_controller, projection.generation,
        )
        result = await internal_client.browser_channel_request("chat", payload, generation=projection.generation)
    except MobileError as exc:
        code = await _browser_handover_refusal_code(scope) if exc.status == 503 else None
        if code == "not_found":
            return projection.reject(code, 404)
        if code == "browser_access_disabled":
            return projection.reject(code, 503)
        return projection.reject(exc.code, exc.status)
    except (internal_client.InternalServerUnavailable, httpx.TransportError):
        return projection.reject("internal_unavailable", 503)
    response = jsonify(result)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/sessions/<session_id>/reset", methods=["POST"])
async def sessions_reset(session_id: str):
    """Authorize a Workbench user action before contacting the live Turn owner."""
    from storage.configured_assistants import ConfiguredAssistantRefusal
    from vibe import internal_client

    authority = getattr(g, "authorization_context", None)
    if authority is None:
        return jsonify({"ok": False, "code": "remote_access_login_required"}), 401
    if not authority.can_chat:
        return jsonify({"ok": False, "code": "forbidden"}), 403
    if request.json not in (None, {}):
        return jsonify({"ok": False, "code": "invalid_request"}), 400
    try:
        session, *_ = await asyncio.to_thread(_load_workbench_send_target, _projects_engine(), session_id)
    except ConfiguredAssistantRefusal as err:
        return _assistant_refusal_response(err)
    except LookupError:
        return jsonify({"ok": False, "code": "not_found"}), 404
    except PermissionError as err:
        return _coded_error_response("agent_access_forbidden", str(err), 403)
    if session.get("status") == "archived" and not is_partner_topic(session_id):  # It is the partner that forgets.
        return _session_archived_response(topic_list=await _topic_copy_for_session(session_id))
    if (person := await _person_of(session_id)) is None:
        return _nobody_there()
    try:
        result = await internal_client.reset_bot_conversation(person, language=_request_ui_language())
    except internal_client.InternalServerUnavailable:
        result = {"status_code": 503, "body": {"ok": False, "code": "session_reset_unavailable"}}
    status = result["status_code"]
    body = result["body"]
    if body.get("code") in {"session_reset_not_bot", "session_reset_unsupported_backend", "session_reset_busy",
                           "session_reset_point_busy", "session_reset_stop_failed", "session_reset_unavailable"}:
        body["message"] = t(f"error.conversationReset.{body['code']}", _request_ui_language())
    # The page draws the line of the room it stands in.
    body.update(body.pop("topics", {}).get(session_id, {}))
    return jsonify(body), status


@app.route("/api/sessions/<session_id>/quota-continuations/<delivery_id>/cancel", methods=["POST"])
async def sessions_cancel_quota_continuation(session_id: str, delivery_id: str):
    """Same Session-control authorization as Stop, but never interrupt a running Turn."""
    from vibe import internal_client

    if (person := await _person_of(session_id)) is None:
        return _nobody_there()
    try:
        result = await internal_client.cancel_quota_continuation(person, delivery_id)
    except (internal_client.InternalServerUnavailable, internal_client.InternalServerTimeout):
        return jsonify({"ok": False, "code": "internal_unavailable"}), 503
    if result.get("ok"):
        return jsonify(result), 200
    if result.get("code") == "stale_quota_continuation":
        return jsonify(result), 409
    return jsonify({"ok": False, "code": "internal_unavailable"}), 503


@app.route("/api/sessions/<session_id>/cancel", methods=["POST"])
async def sessions_cancel(session_id: str):
    """Stop an in-flight ``dispatch_turn`` for this session.

    Proxies to ``POST /internal/cancel/<session_id>`` on the controller's
    Unix socket. Falls back to a 503 if the socket is unreachable so
    the UI can show a sensible "cannot stop right now" state instead
    of pretending the cancel succeeded.
    """

    from vibe import internal_client

    logger.info("Workbench Stop requested for session=%s", session_id)

    if (person := await _person_of(session_id)) is None:
        return _nobody_there()
    try:
        result = await internal_client.cancel_dispatch(person, person_stop=True)
    except internal_client.InternalServerUnavailable as exc:
        return jsonify({"ok": False, "code": "internal_unavailable", "detail": str(exc)}), 503
    status = result.get("status_code", 500)
    body = result.get("body") or {}
    body.setdefault("ok", status == 200)
    body.setdefault("recovered_agent_status", False)
    logger.info(
        "Workbench Stop settled for session=%s status=%s outcome=%s code=%s",
        session_id,
        status,
        body.get("status"),
        body.get("code"),
    )
    return jsonify(body), status


@app.route("/api/sessions/<session_id>/mark-unread", methods=["POST"])
@app.route("/api/sessions/<session_id>/mark-read", methods=["POST"])
def sessions_mark_read(session_id: str):
    from core.notification_categories import (
        categories_for_unread,
        current_bot_session_ids,
        split_unread_counts,
    )
    from core.notification_preferences import (
        badge_total as notification_badge_total,
        get_notification_preferences,
    )
    from core.services import sessions as workbench_sessions_service
    from core import web_push_notifications
    from storage import messages_service, revision_display
    from vibe.sse_broker import broker

    marking = request.path.endswith("/mark-unread")
    marked_unread = []
    payload = {} if marking else request.json or {}
    until_message_id = payload.get("until_message_id")
    authorization_context = getattr(g, "authorization_context", None)
    seen = revision_display.seen_candidates(authorization_context, session_id, payload.get('seen_revisions'))
    user_key = _web_push_user_key()

    engine = _projects_engine()
    try:
        with engine.connect() as conn:
            # Validate session access and check whether mark_session_read would
            # actually update any row on a read-only snapshot first. When 0 rows
            # match (e.g. focusing an already-read chat), compute the response
            # in this same snapshot and skip acquiring a SQLite write lock.
            conn.exec_driver_sql("BEGIN")
            session = workbench_sessions_service.get_session(
                conn,
                session_id,
                authorization_context=authorization_context,
                bot_conversation=True,
            )
            if payload.get('mark_read') is False and 'on_screen' in payload and not seen:
                if not authorization_context.is_remote or (
                    authorization_context.subject and user_key == f'remote:{authorization_context.subject}'
                ):
                    try:
                        conn.rollback()  # A concurrent Turn commit can invalidate the access snapshot for writes.
                        conn.exec_driver_sql('BEGIN IMMEDIATE')
                        web_push_notifications.record_on_screen(conn, session_id, user_key, payload['on_screen'])
                        conn.commit()
                    except Exception:
                        logger.warning('web push: could not record displayed messages')
                return jsonify({'updated': 0})
            should_write = marking or payload.get('mark_read') is not False and messages_service.has_unread_for_mark_read(
                conn, session_id, until_message_id=until_message_id
            )
            accessible_scope_ids = _request_accessible_project_scope_ids(conn)
            hidden_session_ids = _hidden_bot_session_ids(conn, authorization_context)
            if seen and not revision_display.Projection(conn, authorization_context).enabled:
                seen = []
            if not should_write:
                unread_counts, unread_by_session = messages_service.unread_summary(
                    conn, marked_unread=marked_unread,
                    topics=can_read_partner_topic(conn, authorization_context),
                    platform="avibe",
                    scope_ids=accessible_scope_ids,
                    include_visible_bots=authorization_context.can_read_instance,
                    hidden_session_ids=hidden_session_ids,
                )
                bots = current_bot_session_ids(conn)
                letters = web_push_notifications.first_letters(conn, authorization_context)
    except LookupError as err:
        return jsonify({"error": str(err)}), 404

    updated = 0
    before_target: dict[str, int] = {}
    if should_write:
        with engine.begin() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            topics = can_read_partner_topic(conn, authorization_context)
            # Only this Session's badge can change. Count it on the same
            # reader/platform projection, not from UPDATE rowcount (which
            # includes other platforms and non-badge agent messages).
            from storage.agent_session_rows import is_bot_session as _row_is_bot_session

            before_target = messages_service.unread_counts_by_session(
                conn, platform="avibe", scope_ids=accessible_scope_ids,
                topics=topics, include_marks=True,
                hidden_session_ids=hidden_session_ids, only_session=session_id,
                only_session_is_bot=is_bot_session_id(session_id) or _row_is_bot_session(conn, session_id),
                include_visible_bots=authorization_context.can_read_instance,
            )
            if marking and not before_target:
                updated = messages_service.mark_session_unread(conn, session_id, topics=topics)
            elif not marking:
                updated = messages_service.mark_session_read(conn, session_id, until_message_id=until_message_id)
            if seen:
                revision_display.mark_seen(conn, session_id, seen)

        # Commit mark_session_read above before reading aggregate unread counts so
        # SQLite's write lock is released immediately instead of being held across
        # the post-update unread_summary query.
        with engine.connect() as conn:
            # Keep unread_counts, unread_by_session, and bot classification on one
            # consistent SQLite read snapshot without acquiring a write lock.
            conn.exec_driver_sql("BEGIN")
            unread_counts, unread_by_session = messages_service.unread_summary(
                conn, marked_unread=marked_unread,
                topics=can_read_partner_topic(conn, authorization_context),
                platform="avibe",
                scope_ids=accessible_scope_ids,
                include_visible_bots=authorization_context.can_read_instance,
                hidden_session_ids=hidden_session_ids,
            )
            bots = current_bot_session_ids(conn)
            letters = web_push_notifications.first_letters(conn, authorization_context)
    elif seen:
        # A second device may have consumed the badge before this one saw the edit.
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql('BEGIN IMMEDIATE')
                revision_display.mark_seen(conn, session_id, seen)
        except Exception:
            logger.warning('Could not record displayed revisions')
    preferences = get_notification_preferences(user_key)
    unread_by_category = split_unread_counts(unread_by_session, bot_session_ids=bots)
    category_by_session = categories_for_unread(unread_by_session, bot_session_ids=bots)
    current_badge_total = notification_badge_total(
        unread_by_category,
        preferences,
        letters,
    )
    counts = dict(marked_unread=marked_unread, unread_counts=unread_counts, unread_by_session=unread_by_session,
                  category_by_session=category_by_session, unread_by_category=unread_by_category, badge_total=current_badge_total)
    if updated:
        # Another owner device may count this category even when the reader muted it.
        # This is only a wake-up hint; the worker checks current grants before expanding.
        if user_key == "local" or (authorization_context.is_instance_owner and authorization_context.instance_access_source == "owner"):
            reconcile = before_target.get(session_id, 0) != unread_by_session.get(session_id, 0)
        else:
            previous = dict(unread_by_session)
            previous[session_id] = before_target.get(session_id, 0)
            reconcile = current_badge_total != notification_badge_total(
                split_unread_counts(previous, bot_session_ids=bots), preferences, letters,
            )
        broker.publish(
            "inbox.unread.changed",
            {
                "session_id": session_id,
                "scope_id": session["scope_id"],
                "delta": updated if marking else -updated,
                **counts,
            },
        )
        if reconcile:
            try:
                web_push_notifications.schedule_badge_reconciliation(
                    user_key,
                    authorization_context,
                )
            except Exception:
                logger.warning(
                    "web push badge: could not schedule post-read reconciliation",
                    exc_info=True,
                )
    return jsonify({"updated": updated, **counts})


@app.route("/api/sessions/<session_id>/turn-state", methods=["GET"])
async def sessions_turn_state(session_id: str):
    """Return independent foreground, Inbox, Activity, and connection facts."""
    from vibe import internal_client

    person = await _person_of(session_id)
    try:
        result = await internal_client.turn_state(person) if person else {}
    except internal_client.InternalServerUnavailable:
        return jsonify(
            _session_runtime_projection(
                None,
                controller_available=False,
                authorization_context=getattr(g, "authorization_context", None),
            )
        )
    except internal_client.InternalServerTimeout:
        return (
            jsonify(
                {
                    "error": {
                        "code": "turn_state_timeout",
                        "message": "Turn state probe timed out",
                    },
                }
            ),
            504,
        )
    body = result.get("body") or {}
    authority = getattr(g, "authorization_context", None)
    shared_bot = bool(authority and not manages(authority) and _is_bot_session(person))
    own_pending = None
    if person != session_id or _is_bot_session(session_id):  # The partner's queue holds what was said in all its rooms.
        own_pending = 0
        if authority is None or authority.can_chat:
            rows = await _session_db(_projects_engine().connect, _web_conversation_queue, session_id, authority)
            own_pending = _web_pending_input_count(rows)
    projection = _session_runtime_projection(
        body,
        authorization_context=authority,
        shared_bot=shared_bot,
        pending_input_count=own_pending,
    )
    projection["recovered_agent_status"] = bool(
        body.get("recovered_agent_status", False)
    )
    return jsonify(projection)


def _queue_item_for_context(conn, session_id, row, context) -> bool:
    """Whether ``row`` was said in this room. What a partner has not taken in yet is for who may write to it."""
    from storage.agent_session_rows import is_bot_session

    if not row or room_of(row) != session_id or (not row.get("room_id") and row["id"].startswith(TOPIC_INPUT)):
        return False
    return context is None or manages(context) or not is_bot_session(conn, session_id)


def _web_pending_input_count(queued: list[dict]) -> int:
    """What waits. A message on its way into this Turn, or one the next begins with, does not."""
    return sum(not (row.get("unconfirmed") or row.get("next_turn") or row["state"] in ("pending_steer", "steering")) for row in queued)


def _web_conversation_queue(conn, session_id, context) -> list[dict]:
    from storage import message_deliveries
    from storage.background import _sqlite_read_snapshot
    from storage.sender_identity import attach_sender_labels

    with _sqlite_read_snapshot(conn):  # The rows, and whether the next Turn begins with them, are of one moment.
        rows = message_deliveries.list_queued(conn, queue_of(conn, session_id), include_steering=True)
    visible = [row for row in rows if _queue_item_for_context(conn, session_id, row, context)]
    visible = message_deliveries.public_delivery_payloads(visible, conn, context)
    attach_sender_labels(conn, [row for row in visible if row["state"] == "reserved" or row.get("next_turn")])
    return visible


@app.route("/api/sessions/<session_id>/queue", methods=["GET"])
def sessions_queue_list(session_id: str):
    """Pending send-while-busy messages for a session (shown above the composer)."""
    with _projects_engine().connect() as conn:
        queued = _web_conversation_queue(conn, session_id, getattr(g, "authorization_context", None))
    return jsonify({"queued": queued})


@app.route("/api/sessions/<session_id>/queue/<message_id>", methods=["DELETE"])
def sessions_queue_remove(session_id: str, message_id: str):
    """Drop a queued message or dismiss an unconfirmed input. ``recall=1``: only one that nobody has got, its words are used again."""
    from storage import message_deliveries, seen_messages
    from storage.agent_session_rows import reserve_write_lock
    from storage.background import run_update_event_transaction
    from vibe.sse_broker import broker

    engine = _projects_engine()
    with run_update_event_transaction(engine) as conn:
        reserve_write_lock(conn)
        context = getattr(g, "authorization_context", None)
        message_id = heard_id(session_id, message_id)
        row = message_deliveries.get_delivery(conn, message_id)
        if not _queue_item_for_context(conn, session_id, row, context):
            return jsonify({"removed": False})
        if row["state"] == "retired":
            removed = request.args.get("recall") != "1" and message_deliveries.dismiss_unconfirmed_steer(conn, row)
        elif row["state"] == "reserved" and message_deliveries.is_web_composer_input(row):
            removed = message_deliveries.retire_reserved(conn, row["session_id"], message_id, reason="queue_remove")
        else:
            removed = message_deliveries.retire_queued_with_run(conn, row["session_id"], message_id)
        eyes = None
        if removed:
            with seen_messages.aside(conn):
                eyes = seen_messages.points_at(conn, session_id)
    if removed:
        # The message before it, as it stands now, before the pages read the queue anew: the eyes are on it again, or it is over.
        _publish_updated(engine, session_id, [eyes] if eyes else [])
        broker.publish("queue.updated", {"session_id": session_id})
    # ``taken``: it is on its way to the Agent or there already. Of a steer without a receipt nobody knows.
    taken = not removed and (row["state"] in ("claimed", "pending_steer", "steering", "interrupt_waiting", "accepted")
                             or row["state"] == "reserved" and bool(row.get("current_attempt_id")))
    return jsonify({"removed": bool(removed), **({"taken": True} if taken else {})})


@app.route("/api/sessions/<session_id>/queue/<message_id>/send-now", methods=["POST"])
async def sessions_queue_send_now(session_id: str, message_id: str):
    """Promote the exact queue head represented by the clicked row."""
    from vibe import internal_client

    message_id = heard_id(session_id, message_id)
    if (person := await _person_of(session_id)) is None:
        return _nobody_there()
    try:
        result = await internal_client.send_now(
            person,
            expected_delivery_id=message_id,
        )
    except internal_client.InternalServerUnavailable as exc:
        return jsonify({"ok": False, "code": "internal_unavailable", "detail": str(exc)}), 503
    status = result.get("status_code", 500)
    body = _for_room(result.get("body") or {}, session_id)
    body.setdefault("ok", status < 400)
    return jsonify(body), status


def _session_draft_payload(draft: dict | None) -> dict:
    return {
        "text": (draft or {}).get("text") or "",
        "updated_at": (draft or {}).get("updated_at"),
        **{key: draft[key] for key in ('quote', 'passages') if draft and key in draft},
    }


@app.route("/api/sessions/<session_id>/draft", methods=["GET"])
def sessions_draft_get(session_id: str):
    """The session's saved unsent compose text (restored on open / device switch)."""
    from sqlalchemy import select
    from storage import empty_topic, message_deliveries
    from storage.models import agent_sessions

    auth_context = getattr(g, "authorization_context", None)
    engine = _projects_engine()
    with engine.connect() as conn:
        meta_json = conn.scalar(
            select(agent_sessions.c.metadata_json).where(agent_sessions.c.id == session_id)
        )
        if meta_json is not None and not empty_topic.visible_to_context(meta_json, auth_context):
            return jsonify({"error": f"Session not found: {session_id}"}), 404
        draft = message_deliveries.get_draft_state(conn, session_id, auth_context)
    return jsonify(_session_draft_payload(draft))


@app.route("/api/sessions/<session_id>/draft", methods=["PUT"])
def sessions_draft_set(session_id: str):
    """Upsert the session's draft (debounced from the composer). Blank clears it."""
    from core.services import sessions as workbench_sessions_service
    from storage import message_deliveries
    from storage.agent_session_rows import reserve_write_lock

    payload = request.json or {}
    text = payload.get("text")
    expected_supplied = "expected_updated_at" in payload
    expected_updated_at = payload.get("expected_updated_at")
    if expected_supplied and expected_updated_at is not None and not isinstance(expected_updated_at, str):
        return jsonify({"ok": False, "code": "invalid_expected_updated_at"}), 400
    engine = _projects_engine()
    letter = _letter_to_quote(session_id, payload.get('quote'))
    try:
        with engine.begin() as conn:
            # The version read and its update are one CAS decision. Reserving
            # SQLite's writer slot before either read prevents a concurrent
            # commit from turning this transaction's snapshot into BUSY_SNAPSHOT.
            reserve_write_lock(conn)
            from storage.agent_session_rows import is_bot_session

            if is_bot_session(conn, session_id):
                session = workbench_sessions_service.get_session(
                    conn, session_id, authorization_context=getattr(g, "authorization_context", None), bot_conversation=True,
                )
            else:
                session = workbench_sessions_service.get_session(
                    conn, session_id, authorization_context=getattr(g, "authorization_context", None),
                )
            # Archive is terminal: drop a late/debounced draft save (e.g. the
            # composer flushing as it unmounts right after archive) so it can't
            # recreate a draft on a session whose drafts were just reclaimed.
            if session.get("status") == "archived" and not is_partner_topic(session_id):
                current = message_deliveries.get_draft_state(conn, session_id, getattr(g, "authorization_context", None))
                return jsonify({"ok": True, "stored": False, "draft": _session_draft_payload(current)})
            current = message_deliveries.get_draft_state(conn, session_id, getattr(g, "authorization_context", None))
            if not message_deliveries.owns_draft(getattr(g, "authorization_context", None)):
                # Not stored: the page reads the blank answer as unsaved and keeps the text in its browser.
                return jsonify({"ok": True, "stored": False, "draft": _session_draft_payload(current)})
            current_updated_at = (current or {}).get("updated_at")
            if (
                (not expected_supplied and current_updated_at is not None)
                or (expected_supplied and current_updated_at != expected_updated_at)
            ):
                return jsonify(
                    {
                        "ok": False,
                        "code": "draft_conflict",
                        "draft": _session_draft_payload(current),
                    }
                ), 409
            message_deliveries.set_draft(
                conn,
                session_id,
                text if isinstance(text, str) else None,
                quote=payload.get('quote', None if 'passages' in payload else ...), previous=current_updated_at,
                passages=payload.get('passages'), letter=letter,
            )
            saved = message_deliveries.get_draft_state(conn, session_id, getattr(g, "authorization_context", None))
    except LookupError as err:
        return jsonify({"error": str(err)}), 404
    return jsonify({"ok": True, "draft": _session_draft_payload(saved)})


def _workbench_event_data(payload: str) -> dict[str, Any] | None:
    try:
        envelope = json.loads(payload)
    except (TypeError, json.JSONDecodeError):
        return None
    data = envelope.get("data") if isinstance(envelope, dict) else None
    return data if isinstance(data, dict) else None


def _workbench_event_heartbeat_interval_ms() -> int:
    return int(WORKBENCH_EVENT_HEARTBEAT_INTERVAL_S * 1000)


def _workbench_event_connected_frame(
    sub_id: int,
    *,
    via: str = "other",
    address_receipt: str | None = None,
    ping: bool = False,
    folder_owner: bool = False,
) -> str:
    """The handshake: this subscription's id, and the cadence it is owed.

    Carrying the cadence here is what lets a client hold a brand-new stream to a
    deadline. The promise arrives before the first heartbeat does, so a stream
    that opens and then goes silent has something to have broken -- without it,
    the client's only options are to trust an unproven stream for a whole window
    or to watchdog servers that never promised anything.

    A declaration, never proof: a server too old to send this field is simply
    never held to a cadence, and a client must still wait for a heartbeat before
    believing the stream is carrying events.

    ``via`` says how this very stream reached the server: ``"direct"`` when it
    entered through the direct ingress, ``"other"`` for any other listener
    (the tunnel, the LAN, or loopback). Only the stream's own scope can answer
    that; it holds for this stream alone and is reported again on reconnect.

    ``ping`` is ``True`` only on WebSocket event streams that answer a literal
    ``"ping"`` text frame with a heartbeat frame (opt-in so older servers never
    receive a client frame and close with 1008).
    """
    interval_ms = _workbench_event_heartbeat_interval_ms()
    data: dict[str, Any] = {"sub_id": sub_id, "interval_ms": interval_ms, "via": via}
    if folder_owner:
        from vibe.inbox_bridge import silent_folders

        data["silent_folders"] = silent_folders
    if ping:
        data["ping"] = True
    if address_receipt:
        # What this session posts back after clearing a retired address; held in
        # page memory so a tab that sleeps through the change can still report.
        data["address_receipt"] = address_receipt
    return f"event: connected\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def _address_retired_frame(destination: str, receipt: str | None) -> str:
    """The last frame of a stream whose Host stopped being this Avibe's address.

    Produced by the stream itself for its own connection, never published: only
    a page that held an authorized session at the switch learns the new origin.
    """

    data: dict[str, Any] = {"moved_to": destination}
    if receipt:
        data["receipt"] = receipt
    return f"event: {instance_address.ADDRESS_RETIRED_EVENT}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def _workbench_event_heartbeat_frame() -> str:
    """A frame whose only job is to be seen.

    An SSE comment keeps proxies awake but never reaches ``EventSource``, so a
    client watching a quiet stream cannot distinguish it from a socket that died
    while the tab was suspended -- iOS in particular leaves such a stream in a
    zombie ``OPEN`` state with no ``error``. Carrying the cadence lets the client
    size its own staleness tolerance from the server that sets it, rather than
    duplicating the interval on both sides -- which is also why the interval
    belongs in the payload even though nothing else here needs a body.
    """
    interval_ms = _workbench_event_heartbeat_interval_ms()
    return f'event: heartbeat\ndata: {{"interval_ms":{interval_ms}}}\n\n'


_ACCOUNT_EVENTS = frozenset({"notifications.preferences.updated", "voice.consent.updated"})
_BOT_MESSAGE_EVENTS = frozenset({"message.new", "message.updated"})
_BOT_CHAT_EVENTS = _BOT_MESSAGE_EVENTS | frozenset({
    "inbox.session.updated", "inbox.unread.changed",
    "session.activity", "session.status", "turn.start", "turn.end",
})


def _workbench_event_visible_to_context(context, event_type: str, payload: str) -> bool:
    if event_type == 'todos.changed' and not manages(context):
        return False
    if event_type == 'keeps.changed':
        from storage.message_reactions import person

        return bool(context and (_workbench_event_data(payload) or {}).get('person') == person(context))
    if event_type == 'folders.changed':
        return bool(context and context.can_change_owner_machine_settings)
    if event_type in _ACCOUNT_EVENTS:
        data = _workbench_event_data(payload)
        return bool(
            data is not None
            and data.get("user_key") == _notification_user_key_for_context(context)
        )
    if event_type in {"bots.changed", "experiments.changed"}:
        return context is None or context.can_read_instance
    data = _workbench_event_data(payload)
    only_user_key = data.get("only_user_key") if isinstance(data, dict) else None
    if isinstance(only_user_key, str) and only_user_key:
        return only_user_key == _notification_user_key_for_context(context)
    session_id = data.get("session_id") if data is not None else None
    if event_type == "session.activity" and isinstance(session_id, str) and session_id:
        from sqlalchemy import select
        from storage import empty_topic
        from storage.models import agent_sessions

        engine = _projects_engine()
        if empty_topic.may_be_private(engine, session_id):
            with engine.connect() as conn:
                meta_json = conn.scalar(
                    select(agent_sessions.c.metadata_json).where(agent_sessions.c.id == session_id)
                )
            if meta_json is not None:
                if empty_topic.opened_empty_by(meta_json) is None:
                    empty_topic.note_public_committed(engine, session_id)
                elif not empty_topic.visible_to_context(meta_json, context):
                    return False
    step = event_type in _BOT_MESSAGE_EVENTS and data is not None and data.get('type') in ('assistant', 'tool_call')
    if data and event_type in _BOT_MESSAGE_EVENTS and str(data.get('id') or '').startswith(TOPIC_INPUT) and not step:
        return False  # What a partner remembers of a topic. Its steps are told in its main chat, below.
    if is_partner_topic(session_id) and event_type != "show.event":  # Its page has a rule of its own, below.
        # What still waits and its page are for who may work in it. Everything else, whoever reads the topic.
        if (step or event_type == 'queue.updated' or data.get('event') == 'show_event') and not manages(context):
            return False
        return _partner_topic_event_allowed(context, None if event_type.startswith('inbox.') else session_id)
    if event_type != "show.event":
        from storage.agent_session_rows import is_bot_session, visible_bot_session_agent_id

        # Only `ses_<handle>` Bots can be hidden removed Bots for a manager; promoted chats return to
        # ordinary visible chats on removal. Viewers must still run the Bot gate on kept Session ids.
        if is_bot_session_id(session_id) or (
            session_id and not is_partner_topic(session_id) and context is not None and not manages(context)
        ):
            with _projects_engine().connect() as conn:
                if is_bot_session(conn, session_id):
                    if visible_bot_session_agent_id(conn, session_id) is None:
                        return False
                    if step:
                        from storage.agent_activity_service import private_steps

                        metadata = data.get('metadata')
                        tid = metadata.get('turn_id') if isinstance(metadata, dict) else None
                        if private_steps(conn, session_id, context, (tid,)):
                            return False
                    if context is not None and not manages(context):
                        if event_type in _BOT_MESSAGE_EVENTS:
                            from storage.messages_service import TRANSCRIPT_TYPES

                            # The bus also publishes private assistant/tool activity
                            # as message.new. Match the HTTP transcript, not the topic.
                            if data.get("type") not in TRANSCRIPT_TYPES:
                                return False
                        return event_type in _BOT_CHAT_EVENTS and context.can_read_instance
                elif step and context is not None and not manages(context):
                    from storage.agent_activity_service import private_steps

                    metadata = data.get("metadata")
                    tid = metadata.get("turn_id") if isinstance(metadata, dict) else None
                    if private_steps(conn, session_id, context, (tid,)):
                        return False
    if context is None:
        return True
    if event_type == "show.event":
        # A Show Page's Workbench stream follows §3.2 Instance Viewer admission,
        # so any Instance role sees its page's live events while an email-grant
        # ``/p`` visitor never receives annotation text or attachment metadata.
        # Fail closed when the frame has no session to check.
        data = _workbench_event_data(payload)
        session_id = data.get("session_id") if data else None
        if not isinstance(session_id, str) or not session_id:
            return False
        if not _show_page_resource_access_allowed(context, session_id):
            return False
        # Show Page event visibility is intentionally independent from Project
        # ACL. Project ACL gates page creation/editing, while §3.2 instance
        # admission gates Viewer reads and live event delivery.
        return context.has_role("viewer")
    if _has_runtime_management_access(context):
        return True
    if event_type in {"authorization.changed", "workbench.events.bridge.status"}:
        return True
    if event_type in INSTANCE_SCOPED_REFETCH_EVENTS:
        # Instance-wide invalidations: the recipient refetches an endpoint that
        # re-applies its own authority, so they bypass the session/scope filter
        # below even when a publisher attaches an optional session id. What the
        # frame may CARRY is decided by ``_workbench_event_payload_for_context``.
        return True
    data = _workbench_event_data(payload)
    if event_type == "projects.changed":
        # This global invalidation is safe only while it carries no project data.
        return context.has_role("viewer") and data == {}
    if data is None:
        return False

    from storage import project_access_service

    engine = _projects_engine()
    with engine.connect() as conn:
        session_id = data.get("session_id")
        if isinstance(session_id, str) and session_id:
            return project_access_service.role_allows(
                project_access_service.get_effective_session_role(
                    conn,
                    context,
                    session_id,
                ),
                "viewer",
            )
        project_id = project_access_service.project_id_from_scope_id(data.get("scope_id"))
        if project_id is not None:
            return project_access_service.can_read_project(conn, context, project_id)
    return False


def _workbench_event_payload_for_context(context, event_type: str, payload: str, *, list_conn=None) -> str | None:
    """Project-filter aggregate payloads whose values depend on the recipient.

    Returns ``None`` when the event cannot be projected safely for this
    recipient, in which case the caller drops the frame.
    """
    if event_type == 'keeps.changed':
        return json.dumps({'type': event_type, 'data': {}})
    if event_type == "bots.changed" and context is not None and not manages(context):
        data = _workbench_event_data(payload)
        stripped = {"order_only": True} if isinstance(data, dict) and data.get("order_only") is True else {}
        return json.dumps({"type": event_type, "data": stripped}, separators=(",", ":"))

    if event_type in _BOT_MESSAGE_EVENTS:
        from core.mention_resolution import (
            enrich_message_rows_in_conn,
            extract_mail_mention_addresses,
            extract_mention_candidates,
        )
        from storage.message_deliveries import public_message_metadata
        from storage.messages_service import TOPIC_LIFECYCLE_EVENTS
        from storage.sender_identity import attach_topic_actors

        try:
            envelope = json.loads(payload)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(envelope, dict) or not isinstance(envelope.get("data"), dict):
            return None
        data = dict(envelope["data"])
        changed = False
        had_topic_actor = data.pop("topic_actor", None) is not None
        if had_topic_actor:
            changed = True
        if data.pop('quote', None) is not None:
            with _projects_engine().connect() as conn:
                message_quotes.saved(conn, [(data.get('session_id'), data)], context)
            changed = True
        if (data.pop('reactions', None), data.pop('marks', None)) != (None, None):
            # Which one is the reader's own depends on the reader.
            with _projects_engine().connect() as conn:
                message_reactions.attach(conn, [data], context)
            changed = True
        if data.get('type') in ('harness', 'annotation') and not manages(context):
            from storage.messages_service import project_triggers

            with _projects_engine().connect() as conn:
                if project_triggers(conn, [data], context):
                    return json.dumps({'type': event_type, 'data': data}, separators=(',', ':'))
        if 'revision' in data or 'withdrawn' in data:
            from storage import revision_display
            with _projects_engine().connect() as conn:
                if not revision_display.Projection(conn, context).enabled:
                    # Without a revision the client cannot fence an old frame.
                    # Drop superseded words rather than stripping their fence.
                    if 'revision' in data:
                        current = conn.exec_driver_sql('''SELECT json_extract(content_json,'$.revision')
                            FROM messages WHERE id=? AND session_id=?''', (data.get('id'), data.get('session_id'))).scalar()
                        if current != data['revision']:
                            return None
                    for key in revision_display.FIELDS:
                        data.pop(key, None)
            changed = True
        if "metadata" in data:
            data["metadata"] = public_message_metadata(
                data.get("metadata"),
                include_local_error_detail=_has_runtime_management_access(context),
            )
            changed = True
        if context is not None and isinstance(data.get("scope_id"), str) and data["scope_id"]:
            from storage.messages_service import redact_inaccessible_message_scopes
            from vibe.authorization import AuthorizationContext

            if isinstance(context, AuthorizationContext) and not manages(context):
                with _projects_engine().connect() as conn:
                    if redact_inaccessible_message_scopes(conn, [data], context):
                        changed = True
        text = data.get("text")
        author = str(data.get("author") or "").strip()
        content = data.get("content") if isinstance(data.get("content"), dict) else None
        has_refs = bool(content and isinstance(content.get("references"), list) and content["references"])
        needs_resolve = (
            author in {"agent", "harness"}
            and isinstance(text, str)
            and (
                any(
                    extract_mention_candidates(
                        text, include_bare_sessions=True, unwrap_mention_code_spans=True
                    )
                )
                or bool(extract_mail_mention_addresses(text, unwrap_mention_code_spans=True))
            )
        ) or has_refs or (isinstance(text, str) and "@<mail:" in text)
        event_name = (data.get("metadata") or {}).get("event") if isinstance(data.get("metadata"), dict) else None
        is_topic_lifecycle = author == "system" and data.get("type") == "notify" and event_name in TOPIC_LIFECYCLE_EVENTS
        if needs_resolve or is_topic_lifecycle:
            try:
                with _projects_engine().connect() as conn:
                    if needs_resolve:
                        enrich_message_rows_in_conn(
                            conn, [data], authorization_context=context
                        )
                    if is_topic_lifecycle:
                        attach_topic_actors(conn, [data], authorization_context=context)
                changed = True
            except Exception:
                logger.debug("workbench event: mention enrichment failed", exc_info=True)
        if not changed:
            return payload
        return json.dumps(
            {
                **envelope,
                "data": data,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
    if event_type == "inbox.session.updated":
        from contextlib import nullcontext
        from core.mention_resolution import enrich_inbox_previews_in_conn

        try:
            envelope = json.loads(payload)
        except (TypeError, json.JSONDecodeError):
            return payload
        data = envelope.get("data") if isinstance(envelope, dict) else None
        if not isinstance(data, dict) or not isinstance(data.get('session_id'), str) or not data['session_id'].strip():
            logger.warning('Dropping Inbox event without a Session')
            return None
        if 'revision' in data or 'preview_message_id' in data:
            # Broker cards contain no sender identity. Rehydrate the visible
            # winner for this recipient, independently of the preview revision.
            from storage import revision_display, messages_service
            try:
                with (nullcontext(list_conn) if list_conn is not None else _projects_engine().connect()) as conn:
                    data = messages_service.get_inbox_session(
                        conn, data['session_id'], authorization_context=context, include_sentence=list_conn is not None,
                    )
            except Exception:
                logger.warning('Dropping unprojectable Inbox card', exc_info=True)
                return None
            if not data:
                return None
            if not manages(context):
                for key in (*revision_display.FIELDS, 'message_id'):
                    data.pop(key, None)
            envelope['data'] = data
            return json.dumps(envelope, ensure_ascii=False, separators=(',', ':'))
        # Compatibility with preview-only frames.
        data.pop('sentence', None)
        data.pop("summary", None)
        preview = data.get("preview_text")
        if "preview_text" in data:
            # A marker inside an image alt or code span may become the first line
            # after stripping Markdown. Never send a previous reader's summary.
            data["summary"] = None
            try:
                lookup = context is not None and isinstance(preview, str) and ("@" in preview or "#" in preview)
                with (_projects_engine().connect() if lookup else nullcontext()) as conn:
                    enrich_inbox_previews_in_conn(conn, [data], authorization_context=context)
            except Exception:
                logger.debug("workbench event: inbox preview mention render failed", exc_info=True)
        data.pop("_summary_end", None)
        return json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
    if event_type in INSTANCE_SCOPED_REFETCH_EVENTS and not _has_runtime_management_access(context):
        # Below runtime management the frame is a bare signal: consumers refetch
        # and ignore the body, while publishers attach identifiers (session ids,
        # ``vaults.updated``'s secret name) that this recipient's own read
        # endpoints may filter out. Reducing the class, not one field, keeps a
        # future publisher field from disclosing by default.
        return json.dumps({"type": event_type, "data": {}}, separators=(",", ":"))
    if (
        event_type == "show.event"
        and context is not None
        and context.is_remote
    ):
        # A Show annotation event carries the absolute host path of its
        # materialized screenshot. Every remote recipient reads the image by
        # attachment id, so the path is useless to them and only discloses
        # the host's directory layout — drop it for every remote reader
        # and drop the whole frame
        # if it cannot be projected. Host-path redaction is transport safety,
        # independent of Instance role or Organization membership.
        try:
            envelope = json.loads(payload)
        except (TypeError, json.JSONDecodeError):
            return None
        data = envelope.get("data") if isinstance(envelope, dict) else None
        if not isinstance(data, dict):
            return None
        return json.dumps(
            {**envelope, "data": _remote_safe_show_event_payload(data)},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    if event_type != "inbox.unread.changed":
        return payload
    try:
        envelope = json.loads(payload)
    except (TypeError, json.JSONDecodeError):
        return payload
    data = envelope.get("data") if isinstance(envelope, dict) else None
    if not isinstance(data, dict):
        return payload

    from core.notification_categories import (
        categories_for_unread,
        current_bot_session_ids,
        split_unread_counts,
    )
    from core.notification_preferences import (
        badge_total as notification_badge_total,
        get_notification_preferences,
    )
    from core.web_push_notifications import first_letters
    from storage import messages_service

    engine = _projects_engine()
    with engine.connect() as conn:
        # Project access, both unread maps and Bot classification must agree.
        conn.exec_driver_sql("BEGIN")
        scope_ids = _accessible_project_scope_ids_for_context(conn, context)
        hidden_session_ids = _hidden_bot_session_ids(conn, context)
        marked_unread = []
        unread_counts, unread_by_session = messages_service.unread_summary(
            conn, marked_unread=marked_unread,
            topics=can_read_partner_topic(conn, context),
            platform="avibe",
            scope_ids=scope_ids,
            include_visible_bots=context is None or context.can_read_instance,
            hidden_session_ids=hidden_session_ids,
        )
        bots = current_bot_session_ids(conn)
        unread_by_category = split_unread_counts(
            unread_by_session,
            bot_session_ids=bots,
        )
        category_by_session = categories_for_unread(
            unread_by_session,
            bot_session_ids=bots,
        )
        from storage import topic_list

        try:
            data["unread_projects"] = topic_list.unread_places(conn, unread_by_session, context=context)
        except Exception:
            logger.debug("Topic unread projection unavailable", exc_info=True)
        current_badge_total = notification_badge_total(
            unread_by_category,
            get_notification_preferences(_notification_user_key_for_context(context)),
            first_letters(conn, context),
        )
    return json.dumps(
        {
            **envelope,
            "data": {
                **data,
                "marked_unread": marked_unread,
                "unread_counts": unread_counts,
                "unread_by_session": unread_by_session,
                "category_by_session": category_by_session,
                "unread_by_category": unread_by_category,
                "badge_total": current_badge_total,
            },
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _local_owner_event_passes_through(context, event_type: str, payload: str, topic_engine) -> bool:
    """Only after topic admission, and only for local owners. No I/O here."""
    if event_type in {'folders.changed', 'keeps.changed', 'todos.changed'} or event_type in _ACCOUNT_EVENTS or event_type in _BOT_MESSAGE_EVENTS:
        return False
    if event_type in {"inbox.session.updated", "inbox.unread.changed"}:
        return False
    if event_type == "show.event":
        return context is None  # explicit contexts must check the Show session
    if context is None and event_type in INSTANCE_SCOPED_REFETCH_EVENTS:
        return False  # an omitted context still gets bare refetch signals
    if event_type == "bots.changed":
        return True
    # Even an owner cannot see a removed Bot, and partner topics check
    # per-context visibility on the worker. Any topic can carry a Bot session;
    # leave catalog lookups and large envelope parsing off-loop.
    if len(payload) > 64 * 1024:
        return False
    data = _workbench_event_data(payload)
    if data is None or is_bot_session_id(data.get("session_id")) or is_partner_topic(data.get("session_id")):
        return False
    if data.get("only_user_key"):
        return False
    if event_type == "session.activity":
        from storage import empty_topic

        # Private empty sessions must always run through worker visibility and strip only_user_key,
        # even when the local owner stream omits an explicit context.
        if empty_topic.may_be_private(topic_engine, data.get("session_id")):
            return False
        if data.get("event") == "moved" or topic_engine is None:
            return False
        if context is not None:
            return False
    return True


def _partner_topic_event_allowed(context, sid):
    from storage import project_access_service

    with _projects_engine().connect() as conn:
        if sid is None:
            return project_access_service.can_read_partner_topic(conn, context)
        return project_access_service.can_read_partner_history(conn, context, sid)


@track_read_op("ui_sse_enrichment")
def _workbench_payload_for_delivery(context, event_type, payload):
    # Per-event disclosure is independent of a socket's stable admission. Both
    # operations can block on SQLite; keep them on one worker, in this order.
    from storage import empty_topic, topic_list

    # A transient read error at stream startup must not disable projection
    # until reconnect. Retry on the worker only, never on the publisher loop.
    if event_type in {"session.activity", "inbox.session.updated", "inbox.unread.changed"}:
        try:
            empty_topic.subscribe(_projects_engine())
        except Exception:
            logger.debug("Empty topic cache unavailable at delivery", exc_info=True)
    if event_type == "session.activity":
        data = _workbench_event_data(payload)
        if data and data.get("event") == "moved":
            from storage import project_access_service

            if not context or not context.can_read_instance:
                return None
            topic = is_partner_topic(data["session_id"])
            owner = manages(context)
            moved = {"event": "moved", "session_id": data["session_id"]}
            has_project_key = "previous_project_id" in data or "project_id" in data
            with _projects_engine().connect() as conn:
                for key in ("previous_project_id", "project_id"):
                    if has_project_key and key not in data:
                        continue
                    pid = data.get(key)
                    if topic and not owner and (not pid or not project_access_service.is_active_project(conn, pid)):
                        continue
                    if topic and not owner and key == 'project_id' and pid != project_access_service.get_session_project_id(conn, data['session_id']):
                        continue
                    if owner or (pid and project_access_service.can_read_project(conn, context, pid)):
                        moved[key] = pid
            if len(moved) == 2:
                return None
            return json.dumps({"type": event_type, "data": moved}, separators=(",", ":"))
    if not _workbench_event_visible_to_context(context, event_type, payload):
        return None
    if event_type == "session.activity":
        raw_data = _workbench_event_data(payload)
        if isinstance(raw_data, dict) and "only_user_key" in raw_data:
            stripped = {k: v for k, v in raw_data.items() if k != "only_user_key"}
            payload = json.dumps({**json.loads(payload), "data": stripped}, separators=(",", ":"))

    live_rows = (
        context is not None
        and event_type in {'session.activity', 'inbox.session.updated'}
    )
    if not live_rows:
        return _workbench_event_payload_for_context(context, event_type, payload)
    projected = None
    card = None
    try:
        with _projects_engine().connect() as conn:
            projected = _workbench_event_payload_for_context(context, event_type, payload, list_conn=conn)
            data = _workbench_event_data(projected) if projected else None
            if not data:
                return projected
            card = data if event_type == 'inbox.session.updated' and 'sentence' in data else None
            fields = topic_list.activity_fields(
                conn, context, data.get('session_id'), card=card,
                answer=event_type == 'inbox.session.updated' or data.get('event') in ('user_message', 'show_event'),
                archived=data.get('event') == 'archived',
            )
    except Exception:
        logger.warning('List projection unavailable', exc_info=True)
        # Placement is optional; a failed list read must not swallow a
        # lifecycle event or the independently projected Inbox card.
        if not projected:
            return _workbench_event_payload_for_context(context, event_type, payload) if event_type == 'session.activity' else None
        fields = {}
    if card is not None:
        data.pop('sentence')
    elif not fields:
        return projected
    return json.dumps({**json.loads(projected), "data": {**data, **fields}}, separators=(",", ":"))


@app.route("/api/events", methods=["GET"])
async def workbench_events():
    """Server-Sent Events stream for the workbench."""
    return await _workbench_events_stream(ping_supported=False)


async def _workbench_events_stream(*, ping_supported: bool = False):
    """Server-Sent Events stream for the workbench.

    Browsers open this once and keep it open; the route streams JSON
    events (message.new, session.activity, inbox.unread.changed) as
    they happen elsewhere in the app, plus a ``heartbeat`` event every
    ``WORKBENCH_EVENT_HEARTBEAT_INTERVAL_S`` so Cloudflare-style proxies
    don't kill the idle TCP connection and the client can tell a quiet
    stream from a dead one.

    Native FastAPI ``StreamingResponse`` so the loop stays async and
    each browser only costs one task, not one OS thread.
    """

    import asyncio

    from vibe.event_websocket import EventStreamResponse
    from vibe.show_live_authority import ShowAccessEnded

    from core.inbox_events import WORKBENCH_EVENTS_BRIDGE_STATUS_EVENT
    from vibe.authorization import AuthorizationContext, can_receive_workbench_event, instance_owner_context
    from vibe.inbox_bridge import is_bridge_connected
    from vibe.sse_broker import SSE_BROKER_CLOSED_EVENT, broker

    from storage import empty_topic

    def subscribe_topics():
        engine = _projects_engine()
        empty_topic.subscribe(engine)
        return engine

    try:
        topic_engine = await asyncio.to_thread(subscribe_topics)
    except Exception:
        topic_engine = None
        logger.debug("Empty topic cache unavailable at subscription", exc_info=True)

    stream_via = "direct" if _is_direct_ingress_request() else "other"
    authorization_context = getattr(g, "authorization_context", None)
    remote_session_identity = getattr(g, "remote_session_identity", None)
    remote_session_payload = getattr(g, "remote_session_payload", None)
    fence = getattr(g, "workbench_stream_fence", None)
    # The local HTTP and WebSocket admission hook installs an explicit Owner;
    # standalone streams may omit it. Never infer local access from role alone.
    local_owner = (
        remote_session_payload is None and remote_session_identity is None and fence is None
        and (
            authorization_context is None
            or (type(authorization_context) is AuthorizationContext and authorization_context == instance_owner_context())
        )
    )
    # The public name this stream was admitted under: its own Host, or the one a
    # trusted proxy forwards while it rewrites Host to a local address.
    stream_host = _effective_normalized_host()
    address_receipt = None
    if remote_session_payload is not None:
        browser_session_id = (remote_session_identity or {}).get("browser_session_id")
        if isinstance(browser_session_id, str) and instance_address.is_managed_name(stream_host):
            address_receipt = await asyncio.to_thread(instance_address.receipt_for_session, browser_session_id)

    def address_retired_frame() -> str | None:
        # Checked before the session, and again after every wait for the
        # session's authorization (the address can change during that wait, and
        # the session then fails for that very reason): at an address change the
        # page must be told where this Avibe went, not that it was signed out.
        destination = instance_address.retired_destination(stream_host)
        return _address_retired_frame(destination, address_receipt) if destination else None

    async def check():
        if remote_session_payload is not None:
            if fence is None:
                raise ShowAccessEnded("unavailable")
            await fence.check()

    async def check_accept():
        try:
            await check()
        except ShowAccessEnded as exc:
            return _authorization_websocket_close_code(exc.state)
        return None

    ping_wakeup = object()
    ping_pending = False
    live_queue = None

    def request_ping():
        # Only wake this socket's writer. It formats and fences the heartbeat
        # just like a periodic one. A full/nonempty queue needs no wakeup.
        nonlocal ping_pending
        if not ping_pending:
            ping_pending = True
            if live_queue is not None and live_queue.empty():
                live_queue.put_nowait((ping_wakeup, None))

    async def generate():
        nonlocal live_queue, ping_pending
        sub_id, queue = broker.subscribe(user_key=_notification_user_key_for_context(authorization_context))
        live_queue = queue
        # Baselined here, before anything can suspend or reach the client. A
        # fresh subscription is owed everything from this instant on, so the
        # count is 0 by construction -- reading it late looked equivalent and is
        # not: the authorization await and the handshake below are suspension
        # points, and the client can finish its connect catch-up while this
        # generator is parked between them. A burst discarded in that window
        # would then become the baseline and never be reported.
        last_dropped = broker.dropped_count(sub_id)
        try:
            retired = address_retired_frame()
            if retired is not None:
                yield retired
                return
            await check()
            if (stream_via == "other" and remote_session_payload and remote_session_identity
                    and remote_session_identity.get("sub") == remote_session_payload.get("sub")
                    and remote_session_identity.get("_device_binding") and remote_session_identity.get("browser_session_id")):
                broker.mark_remote_tunnel(sub_id, remote_session_identity["_device_binding"],
                                         remote_session_identity["sub"], remote_session_identity["browser_session_id"])
            # First chunk = handshake + sub_id so the client can include it in
            # subsequent debug logs / cancel calls if we ever need them.
            yield ": stream connected\n\n"
            frame = _workbench_event_connected_frame(
                sub_id, via=stream_via, address_receipt=address_receipt, ping=ping_supported,
                folder_owner=bool(authorization_context and authorization_context.can_change_owner_machine_settings),
            )
            await check()
            yield frame
            payload = json.dumps(
                {
                    "type": WORKBENCH_EVENTS_BRIDGE_STATUS_EVENT,
                    "data": {"connected": is_bridge_connected()},
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            frame = f"event: {WORKBENCH_EVENTS_BRIDGE_STATUS_EVENT}\ndata: {payload}\n\n"
            await check()
            yield frame
            last_heartbeat_at = time.monotonic()
            while True:
                retired = address_retired_frame()
                if retired is not None:
                    yield retired
                    return
                # A subscriber that lost an event is not a subscriber any more,
                # so end its stream and let it reconnect: the fresh subscription
                # gets an empty queue and the client's reconnect path already
                # catches consumers up exactly once, with backoff if the load
                # that overflowed the queue is still going. Announcing the hole
                # on this stream instead looks cheaper and is not -- the queue
                # stays full, so the next iteration finds another discard and
                # announces again, starving the payload frames it was warning
                # about. Reopening is the actual repair here, unlike the
                # controller leg, which announces in place because a new socket
                # would inherit the same severed bridge.
                #
                # Checked before the heartbeat: a heartbeat claims this stream is
                # worth trusting, which stopped being true.
                dropped = broker.dropped_count(sub_id)
                if dropped > last_dropped:
                    logger.warning(
                        "workbench events: ending subscriber %s after %s dropped event(s)",
                        sub_id,
                        dropped - last_dropped,
                    )
                    return
                # A fixed cadence, deliberately not "only when the queue went
                # quiet". Data frames are no proof of life to a client that may
                # be filtered out of all of them, and one unconditional clock
                # means each side has exactly one thing to stamp.
                since_heartbeat = time.monotonic() - last_heartbeat_at
                periodic = since_heartbeat >= WORKBENCH_EVENT_HEARTBEAT_INTERVAL_S
                if periodic or ping_pending:
                    ping_pending = False
                    frame = _workbench_event_heartbeat_frame()
                    await check()
                    yield frame
                    if periodic:
                        last_heartbeat_at = time.monotonic()
                    continue
                try:
                    # Floored so an event arriving just short of the deadline
                    # cannot spin this loop; the heartbeat is at most that late.
                    event_type, payload = await asyncio.wait_for(
                        queue.get(),
                        timeout=max(0.25, WORKBENCH_EVENT_HEARTBEAT_INTERVAL_S - since_heartbeat),
                    )
                    if event_type is ping_wakeup:
                        continue
                    if event_type == SSE_BROKER_CLOSED_EVENT:
                        return
                    if event_type == instance_address.ADDRESS_RETIRED_EVENT:
                        # Only this stream itself may say so, for its own Host; a
                        # published event of this name is never delivered.
                        continue
                    retired = address_retired_frame()
                    if retired is not None:
                        yield retired
                        return
                    if not can_receive_workbench_event(authorization_context, event_type):
                        if event_type == "authorization.session-revoked":
                            await check()
                        continue
                    if not local_owner or not _local_owner_event_passes_through(
                        authorization_context, event_type, payload, topic_engine,
                    ):
                        payload = await asyncio.to_thread(
                            _workbench_payload_for_delivery, authorization_context, event_type, payload,
                        )
                    if payload is None:
                        continue
                    if (
                        event_type == "authorization.changed"
                        and authorization_context is not None
                        and not _has_runtime_management_access(authorization_context)
                    ):
                        payload = json.dumps(
                            {
                                "type": "authorization.changed",
                                "data": {"project_ids": []},
                            },
                            separators=(",", ":"),
                        )
                    frame = f"event: {event_type}\ndata: {payload}\n\n"
                    await check()
                    yield event_chunk(frame)
                except asyncio.TimeoutError:
                    # Nothing to forward. Loop round so the heartbeat is emitted
                    # by the one branch that owns it, after a fresh auth check.
                    continue
        except ShowAccessEnded as exc:
            response.websocket_close_code = _authorization_websocket_close_code(exc.state)
            yield address_retired_frame() or _remote_authorization_sse_frame(exc.state)
        finally:
            live_queue = None
            broker.unsubscribe(sub_id)

    response = EventStreamResponse(
        generate(), check_accept=check_accept, request_ping=request_ping if ping_supported else None,
        media_type="text/event-stream",
        headers={
            # Disable nginx/cloudflare body buffering on the response side
            # so chunks reach the client immediately.
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "X-Accel-Buffering": "no",
        },
    )
    return response


@app.route("/api/inbox", methods=["GET"])
def inbox_list():
    """Per-session ("Slack-like") inbox feed: one row per conversation, newest
    activity first. Defaults to avibe-only per workbench scope."""

    from storage import messages_service
    from core.notification_categories import (
        categories_for_unread,
        current_bot_session_ids,
        normalize_category,
        split_unread_counts,
    )
    from core.notification_preferences import badge_total, get_notification_preferences
    from core import reactions

    platform = request.args.get("platform") or "avibe"
    scope_filter = platform if platform != "all" else None
    unread_only = request.args.get("unread_only") in {"1", "true", "yes"}
    counts_only = request.args.get("counts_only") in {"1", "true", "yes"}
    try:
        limit = int(request.args.get("limit") or 30)
    except (TypeError, ValueError):
        limit = 30
    before = request.args.get("before") or None
    # Targeted single-session fetch: lets a client (e.g. the Inbox visibility
    # reconcile) guarantee one specific session's row is (re)loaded even when its
    # activity sorts past the paged window.
    only_session = request.args.get("session") or None
    try:
        category = normalize_category(request.args.get("category"))
    except ValueError as exc:
        return jsonify({"ok": False, "error": "invalid_category", "message": str(exc)}), 400

    engine = _projects_engine()
    with track_read_op("ui_inbox_list") as span, engine.connect() as conn:
        # Keep card admission and pagination-independent badges on one SQLite
        # read snapshot. sqlite3 legacy mode doesn't start one for SELECT.
        conn.exec_driver_sql("BEGIN")
        accessible_scope_ids = _request_accessible_project_scope_ids(conn)
        context = getattr(g, "authorization_context", None)
        hidden_session_ids = _hidden_bot_session_ids(conn, context)
        include_visible_bots = context is None or context.can_read_instance
        from storage.project_access_service import can_read_partner_topic
        topics = can_read_partner_topic(conn, context)
        marked_unread = []
        per_session = messages_service.unread_counts_by_session(
            conn, topics=topics, platform=scope_filter, scope_ids=accessible_scope_ids,
            include_marks=True, marked_unread=marked_unread,
            include_visible_bots=include_visible_bots, hidden_session_ids=hidden_session_ids,
        )
        if counts_only and only_session is None:
            # Badge/unread-only callers (Desktop notification shell, push service
            # worker, non-feed routes) discard ``sessions`` and only read the
            # pagination-independent unread/badge fields.
            result = {"sessions": [], "next_cursor": None}
        else:
            result = messages_service.list_inbox_sessions(
                conn,
                unread_by_session=per_session, topics=topics,
                platform=scope_filter,
                unread_only=unread_only,
                limit=limit,
                before=before,
                only_session=only_session,
                scope_ids=accessible_scope_ids,
                include_visible_bots=include_visible_bots,
                hidden_session_ids=hidden_session_ids,
                category=category,
                authorization_context=getattr(g, "authorization_context", None),
                resolve_mentions=True,
            )
        span.rows = len(result.get("sessions") or ())
        result["marked_unread"] = marked_unread
        result["unread_by_session"] = per_session
        seen = messages_service.seen_by_session(
            conn, topics=topics, scope_ids=accessible_scope_ids,
            include_visible_bots=include_visible_bots, hidden_session_ids=hidden_session_ids,
        )
        result["seen_by_session"] = {chat: pointer["at"] for chat, pointer in seen.items()}
        result["seen_waiting"] = [chat for chat, pointer in seen.items() if pointer.get("waits")]
        result["at_hand"] = reactions.at_hand(conn, message_reactions.person(context))
        result["unread_total"] = sum(per_session.values())
        result["unread_sessions"] = len(per_session)
        bots = current_bot_session_ids(conn)
        category_counts = split_unread_counts(
            per_session,
            bot_session_ids=bots,
        )
        result["category_by_session"] = categories_for_unread(
            per_session,
            bot_session_ids=bots,
        )
        result["unread_by_category"] = category_counts
        if context is None or context.is_instance_owner:  # Beside the conversations, under a name of its own: the page adds it to each of its sums.
            from core import mail_key_notices

            result["first_letters"] = mail_key_notices.rows(conn)
        result["badge_total"] = badge_total(
            category_counts,
            get_notification_preferences(_web_push_user_key()),
            len(result.get("first_letters", ())),
        )
    return jsonify(result)


# =============================================================================
# User & Bind Code Endpoints
# =============================================================================


@app.route("/api/users", methods=["GET"])
def users_get():
    from vibe import api

    return jsonify(api.get_users(request.args.get("platform") or None))


@app.route("/api/users", methods=["POST"])
def users_post():
    from vibe import api
    from storage.settings_service import ScopeAgentUnavailableError, StaleScopeAgentBindingError

    payload = request.json or {}
    try:
        return jsonify(api.save_users(payload, user_context=_request_authorization_context()))
    except StaleScopeAgentBindingError as exc:
        return _settings_conflict_response(exc)
    except ScopeAgentUnavailableError as exc:
        return _scope_agent_unavailable_response(exc)


@app.route("/api/users/<user_id>/admin", methods=["POST"])
def users_toggle_admin(user_id):
    from vibe import api

    forbidden = _access_administration_forbidden()
    if forbidden is not None:
        return forbidden
    payload = request.json or {}
    return jsonify(api.toggle_admin(user_id, payload.get("is_admin", False), payload.get("platform") or None))


@app.route("/api/users/<user_id>", methods=["DELETE"])
def users_delete(user_id):
    from vibe import api

    forbidden = _access_administration_forbidden()
    if forbidden is not None:
        return forbidden
    result = api.remove_user(user_id, request.args.get("platform") or None, user_context=_request_authorization_context())
    if not result.get("ok"):
        return jsonify(result), 400
    return jsonify(result)


@app.route("/api/bind-codes", methods=["GET"])
def bind_codes_get():
    from vibe import api

    # The listing carries the codes themselves, so reading it mints access.
    forbidden = _access_administration_forbidden()
    if forbidden is not None:
        return forbidden
    return jsonify(api.get_bind_codes())


@app.route("/api/bind-codes", methods=["POST"])
def bind_codes_post():
    from vibe import api

    forbidden = _access_administration_forbidden()
    if forbidden is not None:
        return forbidden
    payload = request.json or {}
    result = api.create_bind_code(
        code_type=payload.get("type", "one_time"),
        expires_at=payload.get("expires_at"),
    )
    if not result.get("ok"):
        return jsonify(result), 400
    return jsonify(result)


@app.route("/api/bind-codes/<code>", methods=["DELETE"])
def bind_codes_delete(code):
    from vibe import api

    forbidden = _access_administration_forbidden()
    if forbidden is not None:
        return forbidden
    result = api.delete_bind_code(code)
    if not result.get("ok"):
        return jsonify(result), 404
    return jsonify(result)


@app.route("/api/setup/first-bind-code", methods=["GET"])
def setup_first_bind_code():
    from vibe import api

    # Named "setup", but it mints a live bind code rather than reporting state.
    forbidden = _access_administration_forbidden()
    if forbidden is not None:
        return forbidden
    return jsonify(api.get_first_bind_code())


# =============================================================================
# E2E Test-Only Endpoints (gated by E2E_TEST_MODE env var)
# =============================================================================

if os.environ.get("E2E_TEST_MODE", "").lower() in ("true", "1", "yes"):
    logger.warning(
        "E2E_TEST_MODE is ENABLED. /e2e/* endpoints are registered. "
        "These endpoints allow unauthenticated config mutation. "
        "Do NOT enable in production."
    )

    @app.route("/e2e/simulate-interaction", methods=["POST"])
    def e2e_simulate_interaction():
        """Simulate a modal submission via the settings/config APIs.

        Only registered when E2E_TEST_MODE=true.

        NOTE: Button clicks (cmd_settings, cmd_routing, etc.) should be
        triggered by sending text commands via Bot B (/settings, /routing, etc.).
        This endpoint handles modal *submissions* that Bot B cannot trigger
        because they require UI interaction (select dropdowns, click Save).

        The UI server and the service process are separate processes, so this
        endpoint operates through the SettingsStore (shared JSON file) rather
        than invoking the controller directly.

        JSON fields:
            action (str):       "settings_submit" | "routing_submit" | "cwd_submit"
            modal_values (dict): the values to submit
        """
        payload = request.json or {}
        action = payload.get("action", "")
        modal_values = payload.get("modal_values", {})

        if not action:
            return jsonify({"ok": False, "error": "action required"}), 400

        try:
            if action == "settings_submit":
                # Merge settings into existing store (not wholesale replace)
                from config.v2_settings import ChannelSettings, normalize_show_message_types
                from core.services import settings as settings_service
                from vibe.api import _parse_routing
                from vibe.api import _current_platform

                settings_key = modal_values.get("settings_key") or modal_values.get("channel_id")
                if not settings_key:
                    return jsonify({"ok": False, "error": "settings_key or channel_id required in modal_values"}), 400

                store = settings_service.reload_settings_store()
                platform = _current_platform()
                ch = store.find_channel(settings_key, platform=platform)
                if not ch:
                    ch = ChannelSettings(enabled=True)
                    store.update_channel(settings_key, ch, platform=platform)

                if "show_message_types" in modal_values:
                    ch.show_message_types = normalize_show_message_types(modal_values["show_message_types"])
                if "custom_cwd" in modal_values:
                    ch.custom_cwd = modal_values["custom_cwd"]
                if "require_mention" in modal_values:
                    ch.require_mention = modal_values["require_mention"]
                if "routing" in modal_values:
                    ch.routing = _parse_routing(modal_values["routing"])

                store.save()
                return jsonify({"ok": True, "action": action})

            elif action == "routing_submit":
                # Write routing config for a specific channel/user
                channel_id = modal_values.get("channel_id") or modal_values.get("settings_key")
                if not channel_id:
                    return jsonify({"ok": False, "error": "channel_id required in modal_values"}), 400

                from core.services import settings as settings_service

                store = settings_service.reload_settings_store()
                from vibe.api import _current_platform

                platform = _current_platform()
                ch = store.find_channel(channel_id, platform=platform)
                if ch:
                    from config.v2_settings import RoutingSettings

                    ch.routing = RoutingSettings(
                        agent_name=_routing_name_for_backend(modal_values.get("backend", "opencode")),
                        model=(
                            modal_values.get("model")
                            or modal_values.get("opencode_model")
                            or modal_values.get("claude_model")
                            or modal_values.get("codex_model")
                        ),
                        reasoning_effort=(
                            modal_values.get("reasoning_effort")
                            or modal_values.get("opencode_reasoning_effort")
                            or modal_values.get("claude_reasoning_effort")
                            or modal_values.get("codex_reasoning_effort")
                        ),
                        opencode_agent=modal_values.get("opencode_agent"),
                        claude_agent=modal_values.get("claude_agent"),
                        codex_agent=modal_values.get("codex_agent"),
                        antigravity_agent=modal_values.get("antigravity_agent"),
                    )
                    store.save()
                    return jsonify({"ok": True, "action": action})
                else:
                    return jsonify({"ok": False, "error": f"channel {channel_id} not found in settings"}), 404

            elif action == "cwd_submit":
                # Merge CWD into existing config (load → modify → save)
                from vibe import api as vibe_api

                # Patch-write shape (#1458 stage ③): only the field
                # this modal owns.
                result = vibe_api.save_config(
                    {"runtime": {"default_cwd": modal_values.get("cwd", "/tmp")}}
                )
                return jsonify({"ok": True, "action": action})

            else:
                return jsonify({"ok": False, "error": f"unknown action: {action}"}), 400

        except Exception as e:
            logger.exception("E2E simulate-interaction failed")
            return jsonify({"ok": False, "error": str(e)}), 500

    @app.route("/e2e/ping", methods=["GET"])
    def e2e_ping():
        """Simple check that E2E test mode is active."""
        return jsonify({"ok": True, "e2e_test_mode": True})

    logger.info("E2E_TEST_MODE enabled: /e2e/* endpoints registered")


# =============================================================================
# Static Files (SPA)
# =============================================================================


def _show_page_offline_response():
    html = """<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Show Page Offline</title>
    <style>
      body { margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 24px; box-sizing: border-box; font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #f7f8fb; color: #172033; }
      main { width: min(560px, 100%); border: 1px solid rgba(23, 32, 51, 0.12); border-radius: 12px; background: white; padding: 32px; box-shadow: 0 20px 60px rgba(23, 32, 51, 0.10); }
      h1 { margin: 0; font-size: clamp(28px, 7vw, 42px); line-height: 1.05; letter-spacing: 0; }
      p { margin: 14px 0 0; line-height: 1.65; color: #526078; }
    </style>
  </head>
  <body>
    <main>
      <h1>This Show Page is offline</h1>
      <p>The page owner has taken this page offline. The link is no longer available.</p>
    </main>
  </body>
</html>
"""
    return Response(html, status=401, mimetype="text/html; charset=utf-8")


def _show_page_accept_quality(accept: str, target: str) -> float:
    """Return the preferred quality for a response media type."""
    target_type, target_subtype = target.split("/", 1)
    best_specificity = -1
    best_quality = 0.0
    for item in accept.split(","):
        parts = [part.strip() for part in item.split(";")]
        media_range = parts[0].lower()
        if "/" not in media_range:
            continue
        range_type, range_subtype = media_range.split("/", 1)
        if range_type not in {target_type, "*"} or range_subtype not in {target_subtype, "*"}:
            continue
        specificity = (range_type != "*") + (range_subtype != "*")
        quality = 1.0
        for parameter in parts[1:]:
            name, separator, value = parameter.partition("=")
            if name.strip().lower() != "q" or not separator:
                continue
            try:
                quality = float(value.strip().strip('"'))
            except ValueError:
                quality = 0.0
            break
        if not 0.0 <= quality <= 1.0:
            quality = 0.0
        if specificity > best_specificity:
            best_specificity = specificity
            best_quality = quality
    return best_quality


def _wants_page(conn: HTTPConnection, *, form_post: bool = False) -> bool:
    """Negotiate a representation, never identity, access or session renewal."""
    method = conn.scope['method']
    if method not in {'GET', 'HEAD'} and not (form_post and method == 'POST'):
        return False
    conn.state.varies_page = True
    accept = ','.join(conn.headers.getlist('accept')).strip()
    media = {item.partition(';')[0].strip().lower() for item in accept.split(',')}
    quality = _show_page_accept_quality(accept, 'text/html')
    if 'text/html' in media or 'application/xhtml+xml' in media:
        if 'application/xhtml+xml' in media and 'text/html' not in media:
            quality = _show_page_accept_quality(accept, 'application/xhtml+xml')
        return (quality > 0 and not _show_page_accepts_markdown_value(accept)
                and ('application/json' not in media or quality > _show_page_accept_quality(accept, 'application/json')))
    if accept and (media != {'*/*'} or not quality):
        return False
    dest = conn.headers.get('sec-fetch-dest', '').strip().lower()
    if dest:
        return dest in {'document', 'iframe'}
    return conn.headers.get('sec-fetch-mode', '').strip().lower() == 'navigate'


def _show_page_accepts_markdown_value(accept: str) -> bool:
    """Choose Markdown only when explicitly requested over HTML."""
    explicitly_requested = any(
        item.split(";", 1)[0].strip().lower() == "text/markdown"
        for item in accept.split(",")
    )
    if not explicitly_requested:
        return False
    markdown_quality = _show_page_accept_quality(accept, "text/markdown")
    html_quality = _show_page_accept_quality(accept, "text/html")
    return markdown_quality > 0.0 and markdown_quality >= html_quality


_PUBLIC_SHOW_REPRESENTATION_HEADERS = (
    "Accept",
    "Sec-Fetch-Dest",
    "Sec-Fetch-Mode",
    "User-Agent",
)
_SHOW_PAGE_CRAWLER_USER_AGENT_RE = re.compile(
    r"(?:bot\b|crawler|spider|slurp|claudebot|perplexitybot|"
    r"anthropic-ai|cohere-ai|google-extended|bytespider)",
    re.IGNORECASE,
)
_SHOW_PAGE_KNOWN_NON_BROWSER_USER_AGENT_RE = re.compile(
    r"(?:chatgpt-user|claude-user|perplexity-user|mistralai-user|powershell/)",
    re.IGNORECASE,
)
_SHOW_PAGE_BROWSER_USER_AGENT_RE = re.compile(
    r"(?:mozilla/|applewebkit/|chrome/|chromium/|firefox/|safari/|edg/|opr/)",
    re.IGNORECASE,
)
_SHOW_PAGE_AGENT_OR_CLI_USER_AGENT_RE = re.compile(
    r"(?:curl/|wget/|httpie/|python-requests/|python-httpx/|go-http-client/|"
    r"libwww-perl/|powershell/|openai|anthropic|claude|perplexity|cohere|agent)",
    re.IGNORECASE,
)


def _public_show_page_explicit_representation(accept: str) -> str | None:
    """Return an explicit Show representation choice, if the header makes one."""
    media_types = {
        item.split(";", 1)[0].strip().lower()
        for item in accept.split(",")
    }
    markdown_quality = _show_page_accept_quality(accept, "text/markdown")
    html_quality = max(
        _show_page_accept_quality(accept, "text/html"),
        _show_page_accept_quality(accept, "application/xhtml+xml"),
    )
    html_explicit = bool({"text/html", "application/xhtml+xml"} & media_types)
    if (
        _show_page_accepts_markdown_value(accept)
        and (not html_explicit or markdown_quality >= html_quality)
    ):
        return "markdown"
    if html_explicit and html_quality > 0.0:
        return "html"
    if "text/markdown" in media_types:
        # An explicit Markdown range that loses quality negotiation (including
        # q=0) must not be turned back into Markdown by implicit client inference.
        return "html"
    return None


def _public_show_page_prefers_markdown(starlette_request: FastAPIRequest) -> bool:
    explicit = _public_show_page_explicit_representation(
        starlette_request.headers.get("accept", "")
    )
    if explicit is not None:
        return explicit == "markdown"

    # Fetch Metadata is a strong browser-shaped signal. Any supplied mode or
    # destination is conservatively kept on the interactive HTML surface,
    # including incomplete or contradictory browser requests.
    if (
        starlette_request.headers.get("sec-fetch-mode", "").strip()
        or starlette_request.headers.get("sec-fetch-dest", "").strip()
    ):
        return False

    user_agent = starlette_request.headers.get("user-agent", "").strip()
    if _SHOW_PAGE_CRAWLER_USER_AGENT_RE.search(user_agent):
        return True
    # User-initiated Agent fetchers and PowerShell deliberately use
    # browser-compatible UA prefixes. Their product tokens are more specific
    # than the surrounding Mozilla/WebKit tokens.
    if _SHOW_PAGE_KNOWN_NON_BROWSER_USER_AGENT_RE.search(user_agent):
        return True
    if _SHOW_PAGE_BROWSER_USER_AGENT_RE.search(user_agent):
        return False
    if _SHOW_PAGE_AGENT_OR_CLI_USER_AGENT_RE.search(user_agent):
        return True
    return True


def _show_page_not_found_html_response():
    language = _request_ui_language()
    title = html.escape(t("show.pageUnavailable.title", language), quote=True)
    heading = html.escape(t("show.pageUnavailable.heading", language))
    message = html.escape(t("show.pageUnavailable.message", language))
    html_body = """<!doctype html>
<html lang="__LANGUAGE__">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>__TITLE__</title>
    <style>
      body { margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 24px; box-sizing: border-box; font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #f7f8fb; color: #172033; }
      main { width: min(560px, 100%); border: 1px solid rgba(23, 32, 51, 0.12); border-radius: 12px; background: white; padding: 32px; box-shadow: 0 20px 60px rgba(23, 32, 51, 0.10); }
      h1 { margin: 0; font-size: clamp(28px, 7vw, 42px); line-height: 1.05; letter-spacing: 0; }
      p { margin: 14px 0 0; line-height: 1.65; color: #526078; }
    </style>
  </head>
  <body>
    <main>
      <h1>__HEADING__</h1>
      <p>__MESSAGE__</p>
    </main>
  </body>
</html>
""".replace("__LANGUAGE__", language).replace("__TITLE__", title).replace("__HEADING__", heading).replace("__MESSAGE__", message)
    response = Response(html_body, status=404, mimetype="text/html; charset=utf-8")
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _show_page_not_found_response():
    if _wants_page(request._request):
        response = _show_page_not_found_html_response()
    else:
        response = _show_page_file_not_found_response()
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Accept, Sec-Fetch-Dest, Sec-Fetch-Mode"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.method == "HEAD":
        response.body = b""
    return response


def _show_page_access_denied_html_response(*, include_back_link: bool = True):
    language = _request_ui_language()
    title = html.escape(t("show.pageAccessDenied.title", language), quote=True)
    heading = html.escape(t("show.pageAccessDenied.heading", language))
    message = html.escape(t("show.pageAccessDenied.message", language))
    back = html.escape(t("show.pageAccessDenied.back", language))
    back_link = f'<a href="/">{back}</a>' if include_back_link else ""
    html_body = """<!doctype html>
<html lang="__LANGUAGE__">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>__TITLE__</title>
    <style>
      body { margin: 0; min-height: 100vh; display: grid; place-items: center; padding: 24px; box-sizing: border-box; font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #f7f8fb; color: #172033; }
      main { width: min(560px, 100%); border: 1px solid rgba(23, 32, 51, 0.12); border-radius: 12px; background: white; padding: 32px; box-shadow: 0 20px 60px rgba(23, 32, 51, 0.10); }
      h1 { margin: 0; font-size: clamp(28px, 7vw, 42px); line-height: 1.05; letter-spacing: 0; }
      p { margin: 14px 0 0; line-height: 1.65; color: #526078; }
      a { display: inline-block; margin-top: 22px; color: #3157d5; font-weight: 600; text-decoration: none; }
      a:hover { text-decoration: underline; }
    </style>
  </head>
  <body>
    <main>
      <h1>__HEADING__</h1>
      <p>__MESSAGE__</p>
      __BACK_LINK__
    </main>
  </body>
</html>
""".replace("__LANGUAGE__", language).replace("__TITLE__", title).replace("__HEADING__", heading).replace("__MESSAGE__", message).replace("__BACK_LINK__", back_link)
    response = Response(html_body, status=403, mimetype="text/html; charset=utf-8")
    return _with_limited_show_policy(response)


def _show_page_access_denied_response(*, include_back_link: bool = True):
    if _wants_page(request._request):
        return _show_page_access_denied_html_response(include_back_link=include_back_link)
    response = jsonify({"error": "show_access_forbidden"})
    response.status_code = 403
    return _with_limited_show_policy(response)


def _show_page_file_not_found_response():
    response = jsonify({"error": "not_found"})
    response.status_code = 404
    return response


def _show_page_runtime_unavailable_response(reason: str):
    return jsonify({"error": "show_runtime_unavailable", "reason": reason}), 503


def _show_page_runtime_timeout_response():
    return jsonify({"error": "show_runtime_request_timeout"}), 504


def _is_show_page_api_handler_path(asset_path: str) -> bool:
    relative = (asset_path or "").strip("/")
    return relative == "api" or relative.startswith("api/")


def _is_show_system_entry_asset(asset_path: str) -> bool:
    relative = (asset_path or "").strip("/")
    return relative in {
        _SHOW_SYSTEM_ENTRY_MANIFEST,
        _SHOW_SYSTEM_ENTRY_ICON,
    }


def _is_show_api_asset(asset_path: str) -> bool:
    relative = (asset_path or "").strip("/")
    if _is_show_page_api_handler_path(asset_path):
        return True
    if relative == "__show/annotation.js":
        return False
    return relative == "__show" or relative.startswith("__show/")


def _is_show_annotation_asset(asset_path: str) -> bool:
    return (asset_path or "").strip("/") == "__show/annotation.js"


def _show_page_runtime_error_response(asset_path: str, exc: Exception):
    from core.show_runtime import ShowRuntimeRequestTimeoutError, ShowRuntimeUnavailableError

    if _is_show_page_api_handler_path(asset_path) and isinstance(
        exc,
        ShowRuntimeRequestTimeoutError,
    ):
        return _show_page_runtime_timeout_response()
    if not isinstance(exc, ShowRuntimeUnavailableError):
        raise AssertionError("Show Runtime error response requires owner-published evidence")
    return _show_page_runtime_unavailable_response(exc.reason)


def _is_show_page_entry_asset(asset_path: str) -> bool:
    relative = (asset_path or "").strip("/")
    return relative in {"", "index.html"}


def _is_show_page_spa_route_request(asset_path: str, starlette_request: FastAPIRequest) -> bool:
    if starlette_request.method not in {"GET", "HEAD"}:
        return False
    relative = _decode_show_page_asset_path(asset_path)
    if relative in {"", "index.html"}:
        return True
    accept = starlette_request.headers.get('accept', '')
    if _is_show_page_non_document_path(relative):
        # Keep the existing explicit-HTML behavior for asset URLs, not a new metadata fallback.
        return relative.strip('/').partition('/')[0] not in {'api', '__show'} and 'text/html' in accept.lower()
    return _show_page_accepts_markdown_value(accept) or _wants_page(starlette_request)


def _is_public_show_page_document_candidate(
    asset_path: str,
    starlette_request: FastAPIRequest,
) -> bool:
    if starlette_request.method not in {"GET", "HEAD"}:
        return False
    if not _is_show_page_entry_asset(asset_path) and _is_show_page_non_document_path(asset_path):
        return False
    relative = _decode_show_page_asset_path(asset_path)
    segments = [segment for segment in relative.split("/") if segment]
    return not segments or segments[0] not in {"api", "__show"}


def _is_public_show_page_markdown_request(
    asset_path: str,
    starlette_request: FastAPIRequest,
) -> bool:
    return (
        _is_public_show_page_document_candidate(asset_path, starlette_request)
        and _public_show_page_prefers_markdown(starlette_request)
    )


def _is_show_page_non_document_path(asset_path: str) -> bool:
    relative = _decode_show_page_asset_path(asset_path)
    segments = [segment for segment in relative.split("/") if segment]
    if not segments:
        return False
    if segments[0] in {
        "api",
        "assets",
        "src",
        "node_modules",
        "__show",
        "__events",
        "__vite_hmr",
        "@fs",
        "@id",
        "@vite",
        "@react-refresh",
    }:
        return True
    return Path(segments[-1]).suffix.lower() in _SHOW_PAGE_ASSET_SUFFIXES


def _is_show_page_markdown_request(
    asset_path: str,
    starlette_request: FastAPIRequest,
) -> bool:
    if not _show_page_accepts_markdown_value(starlette_request.headers.get("accept", "")):
        return False
    fetch_destination = starlette_request.headers.get("sec-fetch-dest", "").strip().lower()
    if fetch_destination and fetch_destination not in {"document", "empty", "iframe"}:
        return False
    if not _is_show_page_entry_asset(asset_path) and _is_show_page_non_document_path(asset_path):
        return False
    return _is_show_page_spa_route_request(asset_path, starlette_request)


def _is_private_show_page_markdown_request() -> bool:
    match = re.match(r"^/show/[^/]+(?:/(.*))?$", request.path or "")
    if match is None:
        return False
    return _is_show_page_markdown_request(
        match.group(1) or "",
        request._request,
    )


def _show_page_markdown_target_is_document(session_id: str, asset_path: str) -> bool:
    if _is_show_page_entry_asset(asset_path):
        return True
    return not _show_page_runtime_asset_exists(
        session_id,
        asset_path,
    ) or _show_page_runtime_document_exists(session_id, asset_path)


def _show_page_runtime_asset_exists(session_id: str, asset_path: str) -> bool:
    relative = _decode_show_page_asset_path(asset_path)
    if not relative:
        return False
    workspace = paths.get_show_page_dir(session_id)
    try:
        for candidate in (workspace / relative, workspace / "public" / relative):
            if candidate.is_file() or (candidate.is_dir() and (candidate / "index.html").is_file()):
                return True
    except OSError:
        return False
    return False


def _show_page_runtime_document_exists(session_id: str, asset_path: str) -> bool:
    relative = _decode_show_page_asset_path(asset_path)
    if not relative:
        return False
    workspace = paths.get_show_page_dir(session_id)
    try:
        for candidate in (workspace / relative, workspace / "public" / relative):
            if candidate.is_file() and candidate.suffix.lower() in {".htm", ".html"}:
                return True
            if candidate.is_dir() and (candidate / "index.html").is_file():
                return True
    except OSError:
        return False
    return False


def _decode_show_page_asset_path(asset_path: str) -> str:
    decoded = (asset_path or "").strip("/")
    for _ in range(3):
        updated = unquote(decoded)
        if updated == decoded:
            break
        decoded = updated
    return decoded.replace("\\", "/")


def _is_show_page_dot_path(asset_path: str) -> bool:
    decoded = _decode_show_page_asset_path(asset_path)
    return any(segment.startswith(".") for segment in decoded.split("/") if segment)


def _is_show_runtime_sensitive_file_segment(segment: str) -> bool:
    lowered = segment.lower()
    return (
        lowered == ".git"
        or lowered == ".env"
        or lowered.startswith(".env.")
        or lowered.endswith((".pem", ".crt", ".key"))
    )


def _is_show_page_runtime_denied_path(
    asset_path: str,
    *,
    session_id: str,
    confine_to_workspace: bool = False,
) -> bool:
    from core.mobile_storage_boundary import is_mobile_private_path
    from core.show_runtime_address import decoded_path

    decoded = decoded_path(asset_path)
    if decoded is None or decoded.startswith("/"):
        return True
    if not decoded.startswith("@fs/") and is_mobile_private_path(
        paths.get_show_page_dir(session_id) / decoded,
    ):
        return True
    segments = [segment for segment in decoded.split("/") if segment]
    if any(_is_show_runtime_sensitive_file_segment(segment) for segment in segments):
        return True
    if any(segment in {".", ".."} for segment in segments):
        return True
    # Vite `@fs/<abs>` paths can be non-dot (e.g. a workspace symlink `evil.txt`),
    # so classify them fully here rather than through the dot-segment fast path.
    if decoded.startswith("@fs/"):
        return _is_denied_show_page_at_fs_path(
            decoded,
            session_id=session_id,
            confine_to_workspace=confine_to_workspace,
        )
    dot_segments = [index for index, segment in enumerate(segments) if segment.startswith(".")]
    if not dot_segments:
        return False
    # A non-@fs dot path is private unless it is an optimized Vite dependency.
    vite_dependency = (
        (len(segments) >= 4 and segments[:3] == ["node_modules", ".vite", "deps"] and dot_segments == [1])
        or (len(segments) >= 3 and segments[:2] == [".vite", "deps"] and dot_segments == [0])
    )
    return not vite_dependency


def _is_denied_show_page_at_fs_path(decoded: str, *, session_id: str, confine_to_workspace: bool) -> bool:
    # Recover the absolute filesystem path from Vite's `/@fs/<abs>` convention,
    # mirroring Vite's own fsPathFromId. This route stripped the URL's single
    # leading slash, so a POSIX request arrives as `@fs/home/...` (restore the
    # slash); `@fs//home/...` (double slash) and `@fs/C:/...` (Windows drive)
    # already carry an absolute path, so leave those intact — prepending a slash
    # to `C:/...` would corrupt the Windows path. Parsing with `removeprefix("@fs/")`
    # alone dropped the single POSIX slash and mis-read a real request as relative,
    # denying legitimate external deps (notably the Vite HMR client's `env.mjs`) so
    # nothing mounted on the private `/show/` surface. Every genuine @fs URL is
    # absolute, so restore the slash unconditionally — a workspace path that merely
    # contains `vite-cache/deps` must still reach the workspace/escape checks below,
    # not slip through the relative allowance.
    fs_remainder = decoded.removeprefix("@fs/")
    if (
        fs_remainder
        and not fs_remainder.startswith("/")
        and not re.match(r"^[A-Za-z]:", fs_remainder)
    ):
        fs_remainder = "/" + fs_remainder
    # Collapse redundant leading POSIX slashes (e.g. an `@fs///<ws>/x` request
    # arrives here as `//<ws>/x`). pathlib keeps a `//` prefix in its parts and
    # os.path.normpath preserves it, so without this the workspace-prefix checks
    # below would miss both spellings while Vite still serves the collapsed path —
    # reopening the escape. A Windows drive/UNC path never starts with `/`.
    if fs_remainder.startswith("//"):
        fs_remainder = "/" + fs_remainder.lstrip("/")
    fs_path = Path(fs_remainder)
    if not fs_path.is_absolute():
        # A synthetic/relative @fs form (prewarming/tests). Allow only relocated
        # Vite cache deps; otherwise deny so a hidden path can't be proxied here.
        return not _is_relocated_vite_dep_path(decoded)

    from core.mobile_storage_boundary import is_mobile_private_path

    if is_mobile_private_path(fs_path):
        return True
    workspace = paths.get_show_page_dir(session_id).resolve(strict=False)
    target = fs_path.resolve(strict=False)  # follows symlinks, like the runtime will
    try:
        workspace_relative = target.relative_to(workspace)
    except ValueError:
        # The resolved target is outside the workspace. Untrusted viewers must not
        # read through a workspace file that symlinks OUT of the workspace (a
        # symlink escape), so confine them to the workspace. That covers the PUBLIC
        # surface and any REMOTE viewer of the private `/show/` surface: remote
        # collaborators reach the page over the tunnel and must never be able to
        # read out-of-Project disk files through an authored symlink. Local Owner
        # authoring keeps the escape — an agent may legitimately symlink a disk file
        # into its own page — and a genuine dependency path (its parent is literally
        # outside the workspace) is still deferred to the Show Runtime's fs
        # allowlist on every surface.
        if confine_to_workspace:
            # Compare the requested path lexically (symlinks NOT followed here;
            # `..` was already rejected): a request ROOTED in the workspace whose
            # real target escapes it is a symlink escape — via a symlinked file OR
            # a symlinked directory in the path — so deny it. Match against the
            # workspace under both its resolved and unresolved spelling so a
            # symlinked AVIBE_HOME ancestor can't be used to dodge the prefix test.
            # A genuine dependency (rooted outside the workspace under either
            # spelling) still defers to the runtime.
            requested = Path(os.path.normpath(str(fs_path)))
            for ws_spelling in {workspace, paths.get_show_page_dir(session_id)}:
                try:
                    requested.relative_to(ws_spelling)
                    return True
                except ValueError:
                    continue
        # Outside the workspace: defer to the Show Runtime, which owns the
        # authoritative fs allowlist for its dependency/cache roots — the default
        # `~/.avibe/runtime`, a custom `VIBE_SHOW_RUNTIME_BIN` provider (e.g. an
        # nvm/global install), per-session extras — and still denies sensitive
        # filenames and non-allowlisted paths there. avibe cannot enumerate those
        # roots without breaking supported providers, so it enforces only what it
        # can decide authoritatively: the sensitive-filename check (caller) and the
        # workspace-internal dot-path check below.
        return False
    return any(part.startswith(".") for part in workspace_relative.parts)


def _show_page_runtime_failure_evidence(exc: "ShowRuntimeUnavailableError"):
    return (
        exc.reason,
        exc.failure_class,
        exc.recovery_action,
    )


def _log_show_runtime_unavailable(reason: str, *, public: bool, fallback: bool) -> None:
    if fallback:
        target = "fallback public Show Page response" if public else "fallback Show Page response"
    else:
        target = "static public Show Page" if public else "static Show Page"
    message = f"Show runtime unavailable (%s); serving {target}"
    logger.warning(message, reason, exc_info=True)


def _show_page_recovery_response(
    session_id: str,
    *,
    reason: str,
    failure_class,
    recovery_action,
    retry_authorized: bool,
):
    from core.show_pages import show_page_runtime_recovery_html

    response = Response(
        show_page_runtime_recovery_html(
            session_id,
            reason=reason,
            failure_class=failure_class,
            recovery_action=recovery_action,
            retry_authorized=retry_authorized,
            language=_request_ui_language(),
        ),
        status=200,
        mimetype="text/html; charset=utf-8",
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Avibe-Show-Recovery"] = "1"
    response.headers["X-Avibe-Show-Recovery-Reason"] = reason
    response.headers["X-Avibe-Show-Recovery-Class"] = failure_class.value
    return response


def _show_page_file_response(root: Path, asset_path: str):
    relative = (asset_path or "").strip("/")
    if not relative:
        relative = "index.html"
    decoded = _decode_show_page_asset_path(relative)
    segments = [segment for segment in decoded.split("/") if segment]
    if _is_show_page_dot_path(decoded) or any(
        _is_show_runtime_sensitive_file_segment(segment) for segment in segments
    ):
        return _show_page_file_not_found_response()
    from core.mobile_storage_boundary import is_mobile_private_path

    raw_candidate = root / decoded
    if is_mobile_private_path(raw_candidate):
        return _show_page_file_not_found_response()
    candidate = raw_candidate.resolve()
    root_resolved = root.resolve()
    if candidate != root_resolved and root_resolved not in candidate.parents:
        return _show_page_file_not_found_response()
    try:
        file_stat = candidate.stat()
        if not stat.S_ISREG(file_stat.st_mode):
            return _show_page_file_not_found_response()
        require_non_database_file(candidate)
    except OSError:
        return _show_page_file_not_found_response()
    mime_type, _ = mimetypes.guess_type(str(candidate))
    response = MediaFileResponse(candidate, media_type=mime_type or "application/octet-stream", stat_result=file_stat)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


async def _show_page_static_response(root: Path, asset_path: str):
    try:
        return await read_folder(root, functools.partial(_show_page_file_response, root, asset_path))
    except FolderTimeout:
        return _show_page_file_not_found_response()


async def _show_page_runtime_failure_response(
    page_dir: Path,
    session_id: str,
    asset_path: str,
    starlette_request: FastAPIRequest,
    *,
    reason: str,
    failure_class,
    recovery_action,
    retry_authorized: bool,
):
    if not _is_show_page_spa_route_request(asset_path, starlette_request):
        return None
    if not _is_show_page_entry_asset(asset_path):
        static_response = await _show_page_static_response(page_dir, asset_path)
        if static_response.status_code != 404:
            return static_response
    return _show_page_recovery_response(
        session_id,
        reason=reason,
        failure_class=failure_class,
        recovery_action=recovery_action,
        retry_authorized=retry_authorized,
    )


def _show_session_event_error_response(exc: Exception):
    code = getattr(exc, "code", "show_session_event_failed")
    status = (
        404
        if code == "session_not_found"
        else 409
        if code == "event_id_conflict"
        else 403
        if code == "session_access_forbidden"
        else 400
    )
    return jsonify({"ok": False, "code": code, "error": str(exc)}), status


def _show_session_event_store():
    from core.show_session_events import ShowSessionEventStore

    return ShowSessionEventStore()


def _list_show_session_events(session_id: str, *, after_id: str | None, limit: int):
    # Replay also uses this per batch: never retain a store across a frame yield.
    with closing(_show_session_event_store()) as store:
        return store.list(session_id, after_id=after_id, limit=limit)


def _show_events_payload_from_request() -> dict[str, Any]:
    payload = request.json
    return payload if isinstance(payload, dict) else {}


def _last_event_id_from_request() -> str | None:
    value = request.headers.get("Last-Event-ID")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _show_event_write_authorized(session_id: str) -> bool:
    token = request.headers.get(SHOW_EVENT_WRITE_TOKEN_HEADER)
    if not token:
        return False
    try:
        expected = show_event_write_token(session_id)
    except Exception:
        return False
    return hmac.compare_digest(token, expected)


def _public_show_event_write_authorized(share_id: str, session_id: str) -> bool:
    token = request.headers.get(SHOW_EVENT_WRITE_TOKEN_HEADER)
    if not token:
        return False
    try:
        expected = show_public_event_write_token(share_id, session_id)
    except Exception:
        return False
    return hmac.compare_digest(token, expected)


def _public_show_referer_matches(share_id: str) -> bool:
    referer = request.headers.get("Referer")
    if not referer:
        return False
    expected_path = f"/p/{quote(share_id, safe='')}/"
    return urlsplit(referer).path.startswith(expected_path)


def _sanitize_public_show_event_payload(payload: dict[str, Any]) -> dict[str, Any]:
    sanitized = dict(payload)
    for key in ("id", "sessionId", "session_id"):
        sanitized.pop(key, None)
    for key in ("payload", "annotation", "mark"):
        nested = sanitized.get(key)
        if isinstance(nested, dict):
            sanitized[key] = {
                nested_key: value
                for nested_key, value in nested.items()
                if nested_key not in {"sessionId", "session_id"}
            }
    return sanitized


def _show_annotation_capability(
    *,
    author: dict[str, str] | None,
    page: ShowPage,
    public_share_id: str | None = None,
    context: Any,
) -> bool:
    """Return whether this request may write and dispatch Show annotations.

    The current device-side authorization boundary is the validated Workbench
    session, represented by ``author``. Page
    visibility and the share/session binding remain independent structural
    checks so a future ACL can extend the author decision without changing the
    event pipeline.
    """
    if author is None or page.visibility == VISIBILITY_OFFLINE:
        return False
    # A mark on the page of a partner's topic is said in that topic, also on a page that everybody may read.
    if is_partner_topic(page.session_id) and not _show_page_resource_access_allowed(context, page.session_id):
        return False
    if public_share_id is not None:
        return page.visibility == VISIBILITY_PUBLIC and page.share_id == public_share_id
    return page.visibility in {
        VISIBILITY_PRIVATE,
        VISIBILITY_LIMITED,
        VISIBILITY_PUBLIC,
    }


def _show_public_editor_context():
    from vibe.authorization import context_from_session_payload, instance_owner_context

    config = _load_remote_access_config()
    if config is not None:
        session = _resolved_remote_session_payload(config)
        context = context_from_session_payload(session) if session is not None else None
        if context is not None:
            return context if context.has_role("member") else None
        if config.remote_access.vibe_cloud.enabled:
            return None
    if not (_is_local_request(config) or (binding_state(config) is BindingState.UNBOUND and _is_loopback_origin_proxy_request())):
        return None
    return instance_owner_context()


def _show_public_authenticated_context(config: V2Config | None):
    from vibe.authorization import context_from_session_payload

    session = _resolved_remote_session_payload(config) if config is not None else None
    return context_from_session_payload(session) if session is not None else None


def _show_access_visitor_from_context(context: Any):
    from core.show_pages import ShowAccessVisitor, normalize_show_access_email

    if context is None:
        return None
    normalized_email = ""
    if context.email:
        try:
            normalized_email = normalize_show_access_email(context.email)
        except (TypeError, ValueError):
            normalized_email = ""
    return ShowAccessVisitor(
        normalized_email=normalized_email,
        organization_id=context.organization_id,
        organization_member_id=context.organization_member_id,
        organization_role=context.organization_role,
        group_ids=frozenset(context.group_ids or ()),
    )


def _limited_show_access_grant(access: Any, visitor: Any):
    from core.show_pages import limited_show_access_grant

    if access is None or visitor is None:
        return None
    return limited_show_access_grant(access, visitor)


def _limited_show_access_admits(access: Any, visitor: Any) -> bool:
    return _limited_show_access_grant(access, visitor) is not None


def _limited_show_access_grant_is_current(access: Any, grant: Any) -> bool:
    from core.show_pages import limited_show_access_grant_is_current

    return access is not None and limited_show_access_grant_is_current(access, grant)


def _show_limited_viewer_is_allowed(
    context: Any,
    access: Any,
) -> bool:
    allowlisted = _limited_show_access_admits(
        access, _show_access_visitor_from_context(context)
    )
    return allowlisted


def _show_public_author_from_context(context: Any) -> dict[str, str] | None:
    """Project one validated public Editor context into its display author.

    The author is a rendering of the authority, not a second source of it, so
    the write path resolves the context once and derives both from that object.
    """

    if context is None:
        return None
    if context.is_remote:
        return {"kind": "user", "email": context.email} if context.email else None
    return {"kind": "local"}


async def _show_public_request_author() -> dict[str, str] | None:
    """Resolve and project in one step, for the read-only public surfaces."""

    return _show_public_author_from_context(
        await asyncio.to_thread(_show_public_editor_context)
    )


def _show_request_author() -> dict[str, str] | None:
    from vibe.authorization import context_from_session_payload

    context = getattr(g, "authorization_context", None)
    if context is not None:
        if not context.has_role("member"):
            return None
        if context.is_remote:
            return {"kind": "user", "email": context.email} if context.email else None
        return {"kind": "local"}

    config = _load_remote_access_config()
    if config is not None:
        session = _resolved_remote_session_payload(config)
        context = (
            context_from_session_payload(session)
            if session is not None
            else None
        )
        if context is not None:
            email = str(session.get("email", "")).strip()
            if email and context.has_role("member"):
                return {"kind": "user", "email": email}
            return None

    return {"kind": "local"}


def _show_me_response(
    author: dict[str, str] | None,
    *,
    can_annotate: bool | None = None,
    write_token: str | None = None,
):
    authenticated = author is not None
    capability = authenticated if can_annotate is None else bool(can_annotate)
    payload = {"authenticated": authenticated, "canAnnotate": capability}
    if capability and write_token:
        payload["writeToken"] = write_token
    response = jsonify(payload)
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Vary"] = "Cookie"
    return response


async def _show_event_response_from_payload(
    session_id: str,
    payload: dict[str, Any],
    *,
    author: dict[str, str] | None = None,
    public: bool = False,
    public_share_id: str | None = None,
    allow_dispatch: bool = True,
    authorization_context: Any = None,
):
    context = getattr(g, "authorization_context", None)
    is_remote_caller = context is not None and context.is_remote
    if is_remote_caller or public:
        # A remote caller — whether an authenticated editor on the HTML route or
        # a public share visitor — may only author human input: a typed intent or
        # an annotation lifecycle event, plus resolving a mark the Agent drew.
        # Every other supported type (`assistant.mark.*`, `system.*`,
        # `assistant.page.*`) is Agent/system provenance: `ShowSessionEventStore`
        # derives the actor from the type and would persist it as `author="agent"`,
        # so accepting one from across the tunnel lets a collaborator forge Agent
        # or system activity and corrupt the shared transcript. This is the same
        # human-event / mark-resolution allowlist the public route enforces; the
        # local CLI callers keep the full supported set.
        event_type = str(payload.get("type") or "").strip()
        if event_type not in HUMAN_EVENT_TYPES and event_type != "assistant.mark.resolved":
            return _unsupported_show_event_type_response()
    remote = not public and _is_remote_show_page_request()
    if show_event_payload_session_mismatch(session_id, payload):
        return (
            jsonify(
                {
                    "ok": False,
                    "code": "session_mismatch",
                    "error": "Show event sessionId must match the URL session.",
                }
            ),
            400,
        )
    # The share route has no validated request context of its own — its visitor
    # is whoever the link admitted, not whoever this process would otherwise
    # resolve to — so it resolves that visitor once at its own boundary and hands
    # the object down. Resolving again here would let the identity that admitted
    # the write differ from the identity the deferred turn is stored under.
    event_context = context if context is not None else authorization_context
    if public and event_context is None:
        return jsonify({"ok": False, "code": "public_show_events_login_required"}), 403

    def append_event():
        with closing(_show_session_event_store()) as store:
            # Only append failures map to event errors; open/close failures propagate.
            try:
                event = store.append(
                    session_id,
                    payload,
                    author=author,
                    reserve_dispatch=allow_dispatch,
                    authorization_context=event_context,
                )
            except Exception as exc:
                return None, _show_session_event_error_response(exc)
            return event, None

    event_payload, error_response = await asyncio.to_thread(append_event)
    if error_response is not None:
        return error_response
    if restored := event_payload.pop("restored", None):
        _publish_restored(restored)
    await asyncio.to_thread(_publish_show_session_event, event_payload)
    if allow_dispatch and show_event_requests_dispatch(event_payload):
        # The internal endpoint returns after SessionTurnManager has either
        # started or queued the turn. Settle the pending transcript row before
        # acknowledging the Show event so a successful POST cannot strand it.
        dispatch_outcome = await _run_show_event_dispatch(event_payload)
        if dispatch_outcome is _ShowEventDispatchOutcome.IN_FLIGHT:
            return (
                jsonify(
                    {
                        "ok": True,
                        "dispatch_pending": True,
                        "event": _show_event_response_payload(
                            event_payload,
                            public=public,
                            public_share_id=public_share_id,
                            remote=remote,
                        ),
                    }
                ),
                202,
            )
        if dispatch_outcome is _ShowEventDispatchOutcome.FAILED:
            exc = _show_event_dispatch_error()
            return (
                jsonify(
                    {
                        "ok": False,
                        "code": exc.code,
                        "error": str(exc),
                        "event": _show_event_response_payload(
                            event_payload,
                            public=public,
                            public_share_id=public_share_id,
                            remote=remote,
                        ),
                    }
                ),
                502,
            )
    return (
        jsonify(
            {
                "ok": True,
                "event": _show_event_response_payload(
                    event_payload,
                    public=public,
                    public_share_id=public_share_id,
                    remote=remote,
                ),
            }
        ),
        201,
    )


def record_local_show_event(
    session_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    store = _show_session_event_store()
    try:
        event_payload = store.append(session_id, payload, reserve_dispatch=True)
    finally:
        store.close()
    if restored := event_payload.pop("restored", None):
        _publish_restored(restored)
    _publish_show_session_event(event_payload)
    if show_event_requests_dispatch(event_payload):
        # The internal endpoint returns after the manager accepts or queues the
        # turn, so local CLI callers can settle the reservation synchronously
        # without waiting for the agent turn itself.
        dispatch_outcome = asyncio.run(_run_show_event_dispatch(event_payload))
        if dispatch_outcome is _ShowEventDispatchOutcome.IN_FLIGHT:
            raise _show_event_dispatch_pending_error()
        if dispatch_outcome is _ShowEventDispatchOutcome.FAILED:
            raise _show_event_dispatch_error()
    return event_payload


def _publish_show_session_event(event_payload: dict[str, Any]) -> None:
    from storage import messages_service
    from vibe.sse_broker import broker

    broker.publish("show.event", event_payload)
    message = event_payload.get("message")
    if show_event_requests_dispatch(event_payload):
        return
    if (
        isinstance(message, dict)
        and message.get("type") in messages_service.TRANSCRIPT_TYPES
    ):
        broker.publish("message.new", message)
        if message.get('type') == messages_service.ANNOTATION_TYPE and event_payload.get('session_id'):
            _publish_inbox_session_update(event_payload['session_id'])
    broker.publish(
        "session.activity",
        {
            "session_id": event_payload.get("session_id"),
            "scope_id": event_payload.get("scope_id"),
            "event": "show_event",
        },
    )


async def _run_show_event_dispatch(
    event_payload: dict[str, Any],
) -> _ShowEventDispatchOutcome:
    from vibe import internal_client

    session_id = event_payload.get("session_id")
    scope_id = event_payload.get("scope_id")
    event_id = event_payload.get("id")
    if (
        not isinstance(session_id, str)
        or not session_id
        or not isinstance(event_id, str)
        or not event_id
    ):
        return _ShowEventDispatchOutcome.FAILED

    delivery = event_payload.get("delivery")
    if not isinstance(delivery, dict):
        return _ShowEventDispatchOutcome.FAILED
    delivery_state = str(delivery.get("state") or "")
    if delivery_state in ADMITTED_DELIVERY_STATES:
        return _ShowEventDispatchOutcome.ACCEPTED
    if delivery_state != "reserved":
        return _ShowEventDispatchOutcome.FAILED

    dispatch_text = _show_event_dispatch_text(event_payload)
    if not dispatch_text.strip():
        await asyncio.to_thread(_retire_show_event_reservation, event_payload, reason="empty_dispatch")
        return _ShowEventDispatchOutcome.FAILED

    dispatch_payload = {
        "session_id": await _person_of(session_id),
        "text": dispatch_text,
        "scope_id": scope_id,
        "user_message_id": heard_id(session_id, delivery["id"]),
        "display_text": delivery.get("text") or "",
        "content": delivery.get("content") or {},
        "metadata": delivery.get("metadata") or {},
        "show_event_id": event_id,
        "files": [],
    }

    try:
        result = await internal_client.dispatch_async(
            dispatch_payload,
            timeout=None,
        )
    # Only acceptance makes the reservation transcript-visible. A timed-out CLI
    # uses that transition as its retry/dedupe signal.
    except internal_client.InternalServerTimeout as exc:
        logger.warning(
            "show event dispatch still pending for session %s: %s",
            session_id,
            exc,
        )
        return _ShowEventDispatchOutcome.IN_FLIGHT
    except internal_client.InternalServerUnavailable as exc:
        logger.warning(
            "show event dispatch unavailable for session %s: %s",
            session_id,
            exc,
        )
        await asyncio.to_thread(_retire_show_event_reservation, event_payload, reason="dispatch_unavailable")
        return _ShowEventDispatchOutcome.FAILED
    except Exception:  # pragma: no cover - defensive
        logger.exception("show event dispatch acceptance is unknown")
        return _ShowEventDispatchOutcome.IN_FLIGHT

    status = result.get("status_code", 500)
    body = result.get("body") or {}
    if status != 202:
        logger.warning(
            "show event dispatch failed for session %s: status=%s",
            session_id,
            status,
        )
        await asyncio.to_thread(
            _retire_show_event_reservation,
            event_payload,
            reason=f"dispatch_rejected_{status}",
        )
        return _ShowEventDispatchOutcome.FAILED
    settled = await asyncio.to_thread(_settle_show_event_message, event_payload)
    state = str((settled or {}).get("state") or body.get("delivery_state") or "")
    if state in ADMITTED_DELIVERY_STATES:
        return _ShowEventDispatchOutcome.ACCEPTED
    return _ShowEventDispatchOutcome.IN_FLIGHT


def _retire_show_event_reservation(
    event_payload: dict[str, Any],
    *,
    reason: str,
) -> bool:
    from storage import message_deliveries

    session_id = str(event_payload.get("session_id") or "").strip()
    delivery = event_payload.get("delivery")
    delivery_id = str(delivery.get("id") or "").strip() if isinstance(delivery, dict) else ""
    referenced_delivery_id = str(event_payload.get("delivery_id") or "").strip()
    if (
        not session_id
        or not delivery_id
        or referenced_delivery_id != delivery_id
    ):
        return False
    with _projects_engine().begin() as conn:
        retired = message_deliveries.retire_reserved(
            conn,
            place(conn, session_id).person or session_id,
            heard_id(session_id, delivery_id),
            reason=reason,
        )
    if retired:
        _settle_show_event_message(event_payload)
    return retired


def _settle_show_event_message(
    event_payload: dict[str, Any],
) -> dict[str, Any] | None:
    session_id = event_payload.get("session_id")
    event_id = event_payload.get("id")
    if not isinstance(session_id, str) or not session_id:
        return None
    if not isinstance(event_id, str) or not event_id:
        return None

    with closing(_show_session_event_store()) as store:
        settled_event = store.get_event(session_id, event_id)
    if settled_event is None:
        return None
    event_payload.update(settled_event)
    delivery = settled_event.get("delivery")
    if isinstance(delivery, dict) and delivery.get("state") == "queued":
        from vibe.sse_broker import broker

        broker.publish(
            "queue.updated",
            {
                "session_id": session_id,
                "scope_id": event_payload.get("scope_id"),
            },
        )
    return delivery if isinstance(delivery, dict) else None


def _show_event_dispatch_error() -> ShowSessionEventError:
    return localized_show_event_error("show_event_dispatch_failed")


def _show_event_dispatch_pending_error() -> ShowSessionEventError:
    return localized_show_event_error("show_event_dispatch_pending")


def _unsupported_show_event_type_response():
    error = localized_show_event_error("unsupported_event_type")
    return _coded_error_response(
        error.code,
        str(error),
        400,
    )


def _show_event_dispatch_text(event_payload: dict[str, Any]) -> str:
    delivery = event_payload.get("delivery")
    if isinstance(delivery, dict):
        return str(delivery.get("dispatch_text") or "").strip()
    return _legacy_show_event_dispatch_text(event_payload)


def _legacy_show_event_dispatch_text(event_payload: dict[str, Any]) -> str:
    transcript_text = str(event_payload.get("transcript_text") or "").strip()
    if event_payload.get("type") != "human.annotation.created":
        return transcript_text

    from core.show_session_events import show_reply_command

    event_id = str(event_payload.get("id") or "").strip()
    if not event_id:
        return transcript_text
    room = str(event_payload.get("session_id") or "")
    topic = room if is_partner_topic(room) else None
    lines = [transcript_text, "", f"Show event id: {event_id}"]
    payload = event_payload.get("payload")
    intent = "comment"
    if isinstance(payload, dict):
        intent = str(payload.get("intent") or "").strip() or "comment"
    if intent in {"question", "comment"}:
        lines.extend(
            [
                "",
                "如需在页面上原位回应，可执行：",
                f"  {show_reply_command(event_id, topic)} --message-file - <<'MSG_END'",
                "<你的回答>",
                "MSG_END",
                "（也可以直接修改页面内容来响应，按场景选择。）",
            ]
        )
    return "\n".join(lines)


def _remote_safe_show_event_payload(event_payload: dict[str, Any]) -> dict[str, Any]:
    """Drop the absolute host screenshot path from one Show event.

    ``ShowSessionEventStore`` records ``payload.screenshot.path`` as a local
    filesystem path so local tooling can read the materialized image. A remote
    subscriber reads the same bytes through its attachment id, so the path is
    useless to it and only discloses the host's directory layout — the public
    Show projection strips it for exactly that reason, and any authorized remote
    reader (workbench SSE, private Show page events, its own POST echo) must get
    the same treatment.
    """

    payload = event_payload.get("payload")
    if not isinstance(payload, dict):
        return event_payload
    screenshot = payload.get("screenshot")
    if not isinstance(screenshot, dict) or "path" not in screenshot:
        return event_payload
    local_path = screenshot.get("path")
    safe_screenshot = {key: value for key, value in screenshot.items() if key != "path"}
    safe_event = {**event_payload, "payload": {**payload, "screenshot": safe_screenshot}}
    transcript_text = safe_event.get("transcript_text")
    if isinstance(local_path, str) and local_path and isinstance(transcript_text, str):
        safe_reference = str(safe_screenshot.get("attachmentId") or "screenshot attachment")
        safe_event["transcript_text"] = transcript_text.replace(local_path, safe_reference)
    return safe_event


def _show_event_response_payload(
    event_payload: dict[str, Any],
    *,
    public: bool = False,
    public_share_id: str | None = None,
    remote: bool = False,
) -> dict[str, Any]:
    if not public:
        return _remote_safe_show_event_payload(event_payload) if remote else event_payload
    public_event = {
        key: value
        for key, value in event_payload.items()
        if key
        not in {
            "session_id",
            "scope_id",
            "message_id",
            "message",
            "delivery_id",
            "delivery",
        }
    }
    payload = public_event.get("payload")
    if isinstance(payload, dict):
        public_payload = dict(payload)
        author = public_payload.get("author")
        if isinstance(author, dict) and "email" in author:
            public_payload["author"] = {key: value for key, value in author.items() if key != "email"}
        screenshot = public_payload.get("screenshot")
        if isinstance(screenshot, dict):
            local_path = screenshot.get("path")
            public_screenshot = {key: value for key, value in screenshot.items() if key != "path"}
            attachment_id = public_screenshot.get("attachmentId")
            if (
                public_share_id
                and isinstance(local_path, str)
                and local_path
                and isinstance(attachment_id, str)
                and attachment_id
            ):
                public_screenshot["url"] = (
                    f"/p/{quote(public_share_id, safe='')}/__show/media/{quote(attachment_id, safe='')}"
                )
            public_payload["screenshot"] = public_screenshot
            transcript_text = public_event.get("transcript_text")
            if isinstance(local_path, str) and local_path and isinstance(transcript_text, str):
                public_ref = str(public_screenshot.get("attachmentId") or "screenshot attachment")
                public_event["transcript_text"] = transcript_text.replace(local_path, public_ref)
        public_event["payload"] = public_payload
    return public_event


def _show_dispatch_response_payload(
    event_payload: dict[str, Any],
    *,
    public: bool = False,
) -> dict[str, Any]:
    if not public:
        return event_payload
    return {
        key: _redact_public_dispatch_value(value)
        for key, value in event_payload.items()
        if key
        not in {
            "session_id",
            "scope_id",
            "message_id",
            "message",
            "user_message_id",
        }
    }


def _redact_public_dispatch_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _redact_public_dispatch_value(nested)
            for key, nested in value.items()
            if key
            not in {
                "session_id",
                "scope_id",
                "message_id",
                "message",
                "user_message_id",
            }
        }
    if isinstance(value, list):
        return [_redact_public_dispatch_value(item) for item in value]
    return value


def _show_events_list_payload(
    payload: dict[str, Any],
    *,
    public: bool = False,
    public_share_id: str | None = None,
    remote: bool = False,
) -> dict[str, Any]:
    if not public and not remote:
        return payload
    return {
        **payload,
        "events": [
            _show_event_response_payload(
                event_payload,
                public=public,
                public_share_id=public_share_id,
                remote=remote,
            )
            for event_payload in payload.get("events", [])
            if isinstance(event_payload, dict)
        ],
    }


async def _show_events_stream(
    session_id: str,
    *,
    after_id: str | None = None,
    public: bool = False,
    public_share_id: str | None = None,
    remote: bool = False,
    authorization_context: Any = None,
    fence=None,
):
    from vibe.event_websocket import EventStreamResponse
    from vibe.show_live_authority import ShowAccessEnded, ShowFence
    from vibe.sse_broker import SSE_BROKER_CLOSED_EVENT, broker

    if fence is None:
        fence = ShowFence(session_id, share_id=public_share_id)
        if remote or (public and not public_share_id):
            fence.terminal = "unavailable"
    if not public and not _show_page_resource_access_allowed(authorization_context, session_id):
        fence.terminal = "revoked"

    def format_event(payload):
        return _sse_frame("show.event", _show_event_response_payload(
            payload, public=public, public_share_id=public_share_id, remote=remote,
        ))

    async def generate():
        sub_id, queue = broker.subscribe_show(session_id)
        replayed_ids: set[str] = set()
        try:
            await fence.check()
            yield ": show events connected\n\n"
            cursor = after_id
            while True:
                batch = await asyncio.to_thread(
                    _list_show_session_events, session_id, after_id=cursor, limit=500,
                )
                for payload in batch["events"]:
                    if isinstance(payload.get("id"), str):
                        replayed_ids.add(payload["id"])
                    frame = format_event(payload)
                    await fence.check()
                    yield frame
                cursor = batch.get("next_after_id")
                if not batch["events"] or not cursor:
                    break
            while True:
                try:
                    kind, raw = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    frame = ": ping\n\n"
                else:
                    if kind == SSE_BROKER_CLOSED_EVENT:
                        return
                    if kind in {"authorization.changed", "authorization.session-revoked"}:
                        await fence.check()
                        continue
                    payload = json.loads(raw)["data"]
                    if payload.get("session_id") != session_id:
                        continue
                    if kind == "show.event":
                        event_id = payload.get("id")
                        if isinstance(event_id, str):
                            if event_id in replayed_ids:
                                continue
                            replayed_ids.add(event_id)
                        frame = format_event(payload)
                    elif kind == "show.dispatch":
                        frame = _sse_frame(kind, _show_dispatch_response_payload(payload, public=public))
                    else:
                        continue
                await fence.check()
                yield frame
        except ShowAccessEnded as exc:
            response.websocket_close_code = _authorization_websocket_close_code(exc.state)
            yield _remote_authorization_sse_frame(exc.state)
        finally:
            broker.unsubscribe(sub_id)

    def _sse_frame(event_type: str, data: Any) -> str | bytes:
        event_id = data.get("id") if isinstance(data, dict) else None
        prefix = f"id: {event_id}\n" if isinstance(event_id, str) and event_id else ""
        return event_chunk(f"{prefix}event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n")

    async def check_accept():
        try:
            await fence.check()
        except ShowAccessEnded as exc:
            return _authorization_websocket_close_code(exc.state)
        return None

    response = EventStreamResponse(
        generate(), check_accept=check_accept,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
    return response


async def _show_events_response(
    session_id: str,
    *,
    public: bool = False,
    public_share_id: str | None = None,
):
    # Resolve the projection before the SSE generator loses request context.
    authorization_context = None if public else getattr(g, "authorization_context", None)
    remote = not public and _is_remote_show_page_request()
    if request.method == "GET":
        if request.args.get("stream") == "1":
            return await _show_events_stream(
                session_id,
                after_id=request.args.get("after_id") or _last_event_id_from_request(),
                public=public,
                public_share_id=public_share_id,
                remote=remote,
                authorization_context=authorization_context,
                fence=getattr(g, "show_stream_fence", None) if not public else None,
            )
        try:
            limit = int(request.args.get("limit") or 100)
        except (TypeError, ValueError):
            limit = 100
        payload = await asyncio.to_thread(
            _list_show_session_events, session_id, after_id=request.args.get("after_id") or None, limit=limit,
        )
        return jsonify(
            _show_events_list_payload(
                payload,
                public=public,
                public_share_id=public_share_id,
                remote=remote,
            )
        )

    if request.method != "POST":
        return jsonify({"ok": False, "code": "method_not_allowed"}), 405
    if not _show_event_write_authorized(session_id):
        return jsonify({"ok": False, "code": "show_event_write_forbidden"}), 403

    return await _show_event_response_from_payload(
        session_id,
        _show_events_payload_from_request(),
        author=_show_request_author(),
    )


@app.route("/api/show/sessions/<session_id>/events", methods=["POST"])
async def show_session_events_create(session_id: str):
    if not _is_cli_show_event_request():
        return jsonify({"ok": False, "code": "forbidden"}), 403
    return await _show_event_response_from_payload(session_id, _show_events_payload_from_request())


@app.route("/api/show/sessions/<session_id>/prewarm", methods=["POST"])
async def show_session_prewarm(session_id: str):
    if not _is_cli_show_event_request():
        return jsonify({"ok": False, "code": "forbidden"}), 403
    payload = _show_events_payload_from_request()
    from core.show_runtime import ShowRuntimeContext, prewarm_show_page_session

    try:
        context = ShowRuntimeContext(payload.get("context"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "code": "invalid_show_runtime_context"}), 400

    result = await prewarm_show_page_session(session_id, context=context)
    status_code = 200 if result.available else 202
    return jsonify({"ok": result.available, "reason": result.reason, "base_url": result.base_url}), status_code


@app.route(f"{_SHOW_RUNTIME_VENDOR_PREFIX}/<path:vendor_path>", methods=["GET", "HEAD"])
async def show_runtime_vendor_asset(vendor_path: str):
    """Proxy the runtime's shared, content-hashed vendor bundle.

    The runtime serves the vendor at the session-independent path
    `/_show-runtime/vendor/<hash>/<file>` and references it from the import map it
    injects into every Show Page, so the same URL is requested by both the authed
    `/show/<id>/` surface and the anonymous public `/p/<share>/` surface. We forward
    this prefix verbatim (never under a per-session base) and, because the content
    hash is in the path, mark successful responses immutable for a year.

    This route is reachable without authentication, so its path must never leave the
    vendor prefix. Dot segments survive `quote()` and the HTTP client normalizes them
    before sending, which would rebase the request onto the runtime's unauthenticated
    session routes. Vendor files never use dot-prefixed segments, so reject them all.
    """
    if _is_show_page_dot_path(vendor_path):
        return _show_page_not_found_response()
    runtime_path = f"{_SHOW_RUNTIME_VENDOR_PREFIX}/{quote(vendor_path, safe='/@:-._~')}"
    if request._request.url.query:
        runtime_path = f"{runtime_path}?{request._request.url.query}"
    from core.show_runtime import ShowRuntimeUnavailableError, get_show_runtime_manager

    forwarded_headers = _show_runtime_forwarded_headers(request._request.headers)
    try:
        proxied = await get_show_runtime_manager().request_global(
            request.method,
            runtime_path,
            headers=forwarded_headers,
            body=None,
        )
    except ShowRuntimeUnavailableError as exc:
        return _show_page_runtime_unavailable_response(exc.reason)
    if proxied.status_code == 404 and not proxied.headers.get("content-type"):
        return _show_page_not_found_response()
    response_headers = {
        key: value
        for key, value in proxied.headers.items()
        if key.lower() in _SHOW_RUNTIME_RESPONSE_HEADER_ALLOWLIST
    }
    response_headers["X-Content-Type-Options"] = "nosniff"
    response_headers["Referrer-Policy"] = "no-referrer"
    if 200 <= proxied.status_code < 300:
        _remove_response_header(response_headers, "cache-control")
        _remove_response_header(response_headers, "set-cookie")
        response_headers["Cache-Control"] = _SHOW_RUNTIME_IMMUTABLE_CACHE_CONTROL
    content = _compress_response_content(proxied.content, response_headers, request._request)
    return FastAPIResponse(content=content, status_code=proxied.status_code, headers=response_headers)


@app.route(_SHOW_RUNTIME_PUBLIC_CLIENT_SHIM_PATH, methods=["GET", "HEAD"])
def show_runtime_public_client_shim():
    content = b"""
const styles = new Map();

export function createHotContext() {
  return {
    data: {},
    accept() {},
    decline() {},
    dispose() {},
    invalidate() {},
    on() {},
    prune() {},
    send() {},
  };
}

export function updateStyle(id, css) {
  let style = styles.get(id);
  if (!style) {
    style = document.createElement("style");
    style.setAttribute("type", "text/css");
    style.setAttribute("data-vite-dev-id", id);
    document.head.appendChild(style);
    styles.set(id, style);
  }
  style.textContent = css;
}

export function removeStyle(id) {
  const style = styles.get(id);
  if (style) {
    style.remove();
    styles.delete(id);
  }
}
"""
    return FastAPIResponse(
        content=content.strip(),
        media_type="text/javascript",
        headers={
            "Cache-Control": _SHOW_RUNTIME_IMMUTABLE_CACHE_CONTROL,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


@app.route(_SHOW_RUNTIME_PUBLIC_REACT_REFRESH_SHIM_PATH, methods=["GET", "HEAD"])
def show_runtime_public_react_refresh_shim():
    content = b"""
function identity(type) {
  return type;
}

function noop() {}

export function injectIntoGlobalHook(target) {
  const scope = target || globalThis;
  scope.$RefreshReg$ = scope.$RefreshReg$ || noop;
  scope.$RefreshSig$ = scope.$RefreshSig$ || (() => identity);
}

export const register = noop;
export const performReactRefresh = noop;
export const createSignatureFunctionForTransform = () => identity;
export const isLikelyComponentType = () => false;
export const getFamilyByType = () => undefined;
export const __hmr_import = () => Promise.resolve({});
export const registerExportsForReactRefresh = noop;
export const validateRefreshBoundaryAndEnqueueUpdate = () => undefined;
"""
    return FastAPIResponse(
        content=content.strip(),
        media_type="text/javascript",
        headers={
            "Cache-Control": _SHOW_RUNTIME_IMMUTABLE_CACHE_CONTROL,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


def _show_runtime_public_client_shim_response(asset_path: str):
    normalized = (asset_path or "").strip("/")
    if normalized == "@vite/client":
        return show_runtime_public_client_shim()
    if normalized == "@react-refresh":
        return show_runtime_public_react_refresh_shim()
    return None


_SHOW_PAGE_MARKDOWN_ERROR_I18N_KEYS = {
    "authentication_required": "show.markdown.errors.authenticationRequired",
    "forbidden": "show.markdown.errors.forbidden",
    "page_offline": "show.markdown.errors.pageOffline",
    "renderer_unavailable": "show.markdown.errors.rendererUnavailable",
    "render_timeout": "show.markdown.errors.renderTimeout",
    "render_failed": "show.markdown.errors.renderFailed",
    "session_unknown": "show.markdown.errors.sessionUnknown",
}


def _show_page_markdown_error_response(
    code: str,
    status_code: int,
    message: str | None = None,
):
    if message is None:
        key = _SHOW_PAGE_MARKDOWN_ERROR_I18N_KEYS.get(code, "show.markdown.errors.renderFailed")
        message = t(key, _request_ui_language())
    response = jsonify({"error": {"code": code, "message": message}})
    response.status_code = status_code
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = _append_vary_header(response.headers.get("Vary"), "Accept")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _show_page_markdown_runtime_error_response(proxied: Any):
    expected_codes = {
        400: {"invalid_target"},
        404: {"session_unknown"},
        502: {"render_failed", "output_too_large", "router_not_ssr_capable"},
        503: {"renderer_unavailable"},
        504: {"render_timeout"},
    }
    try:
        payload = proxied.json()
    except (UnicodeDecodeError, ValueError):
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    if (
        proxied.status_code in expected_codes
        and isinstance(code, str)
        and code in expected_codes[proxied.status_code]
        and isinstance(message, str)
        and message
    ):
        return _show_page_markdown_error_response(code, proxied.status_code, message)
    if proxied.status_code == 404:
        return _show_page_markdown_error_response("renderer_unavailable", 503)
    fallback_codes = {
        502: "render_failed",
        503: "renderer_unavailable",
        504: "render_timeout",
    }
    fallback_code = fallback_codes.get(proxied.status_code, "render_failed")
    fallback_status = proxied.status_code if proxied.status_code in fallback_codes else 502
    return _show_page_markdown_error_response(fallback_code, fallback_status)


def _show_page_markdown_render_target(
    asset_path: str,
    starlette_request: FastAPIRequest,
) -> str:
    relative = _decode_show_page_asset_path(asset_path)
    target = f"/{quote(relative, safe='/@:-._~')}" if relative else "/"
    if asset_path and asset_path.endswith("/") and target != "/":
        target = f"{target}/"
    if starlette_request.url.query:
        target = f"{target}?{starlette_request.url.query}"
    return target


async def _show_page_markdown_runtime_response(
    session_id: str,
    asset_path: str,
    starlette_request: FastAPIRequest,
    *,
    external_prefix: str | None = None,
    runtime_retry_authorized: bool = False,
):
    from core.show_runtime import (
        SHOW_RUNTIME_REQUEST_TIMEOUT_SECONDS,
        ShowRuntimeContext,
        ShowRuntimeProtocolEnvelope,
        ShowRuntimeRequestTimeoutError,
        get_show_runtime_manager,
    )
    from httpx import ReadTimeout

    manager = get_show_runtime_manager()
    automatic = not (
        runtime_retry_authorized
        and starlette_request.headers.get("X-Avibe-Show-Recovery-Retry") == "1"
    )
    try:
        if not await manager.supports_render_markdown(automatic=automatic):
            return _show_page_markdown_error_response("renderer_unavailable", 503)
    except Exception:
        logger.debug("Show Runtime Markdown capability probe unavailable", exc_info=True)
        return _show_page_markdown_error_response("renderer_unavailable", 503)

    session_part = quote(session_id, safe="")
    runtime_path = f"/sessions/{session_part}/render-markdown"
    base_path = (
        f"{external_prefix.rstrip('/')}/"
        if external_prefix
        else f"/show/{session_part}/"
    )
    context = ShowRuntimeContext.SHARED if external_prefix else ShowRuntimeContext.PRIVATE
    envelope = ShowRuntimeProtocolEnvelope(context)
    render_target = _show_page_markdown_render_target(asset_path, starlette_request)
    forwarded_headers = _show_runtime_forwarded_headers(starlette_request.headers)
    try:
        proxied = await manager.request(
            "GET",
            runtime_path,
            envelope=envelope,
            headers=forwarded_headers,
            body=None,
            base_path=base_path,
            render_target=render_target,
            timeout_seconds=SHOW_RUNTIME_REQUEST_TIMEOUT_SECONDS,
            automatic=automatic,
        )
    except (ReadTimeout, ShowRuntimeRequestTimeoutError):
        logger.debug("Show Runtime Markdown request timed out", exc_info=True)
        return _show_page_markdown_error_response("render_timeout", 504)
    except Exception:
        logger.debug("Show Runtime Markdown request unavailable", exc_info=True)
        return _show_page_markdown_error_response("renderer_unavailable", 503)

    if proxied.status_code != 200:
        return _show_page_markdown_runtime_error_response(proxied)

    response_headers = {
        key: value
        for key, value in proxied.headers.items()
        if key.lower() in _SHOW_RUNTIME_RESPONSE_HEADER_ALLOWLIST
    }
    content_type = _response_header(response_headers, "content-type") or ""
    if content_type.split(";", 1)[0].strip().lower() != "text/markdown":
        return _show_page_markdown_error_response("render_failed", 502)
    if "charset=" not in content_type.lower():
        _set_response_header(response_headers, "Content-Type", "text/markdown; charset=utf-8")
    _mark_show_runtime_document_no_store(response_headers)
    _set_response_header(
        response_headers,
        "Vary",
        _append_vary_header(_response_header(response_headers, "vary"), "Accept"),
    )
    response_headers["X-Content-Type-Options"] = "nosniff"
    response_headers["Referrer-Policy"] = "no-referrer"
    content = _compress_response_content(proxied.content, response_headers, starlette_request)
    if starlette_request.method == "HEAD":
        content = b""
    return FastAPIResponse(content=content, status_code=200, headers=response_headers)


async def _show_page_runtime_response(
    session_id: str,
    asset_path: str,
    starlette_request: FastAPIRequest,
    *,
    external_prefix: str | None = None,
    inject_show_config: bool = False,
    show_authenticated: bool = False,
    runtime_retry_authorized: bool = False,
    show_config_session_id: str | None = None,
    include_annotation_bootstrap: bool = True,
):
    from core.show_runtime import (
        ShowRuntimeContext,
        ShowRuntimeProtocolEnvelope,
        get_show_runtime_manager,
    )

    starlette_request.state.show_session = session_id
    session_part = quote(session_id, safe="")

    def runtime_app_path(relative_asset_path: str) -> str:
        asset_part = quote(relative_asset_path.lstrip("/"), safe="/@:-._~")
        path = f"/sessions/{session_part}/app/"
        if asset_part:
            path = f"{path}{asset_part}"
        if starlette_request.url.query:
            path = f"{path}?{starlette_request.url.query}"
        return path

    forwarded_headers = _show_runtime_forwarded_headers(starlette_request.headers)
    # Files retain their own cache policy. Only history fallback depends on document negotiation.
    history_path = (starlette_request.method in {'GET', 'HEAD'} and not _is_show_page_entry_asset(asset_path)
                    and not _is_show_page_non_document_path(asset_path))
    if history_path:
        exists = await _read_show_page(session_id, _show_page_runtime_asset_exists, session_id, asset_path)
        if exists is None:
            return _show_page_not_found_response()
        if exists:
            history_path = False
            starlette_request.state.varies_page = False
    served_entry_fallback = history_path and _is_show_page_spa_route_request(asset_path, starlette_request)
    runtime_path = runtime_app_path("" if served_entry_fallback else asset_path)
    context = ShowRuntimeContext.SHARED if external_prefix else ShowRuntimeContext.PRIVATE
    envelope = ShowRuntimeProtocolEnvelope(context)
    body = await starlette_request.body()
    request_started = time.monotonic()
    manager = get_show_runtime_manager()
    request_options: dict[str, float] = {}
    is_handler = _is_show_page_api_handler_path(asset_path)
    if is_handler:
        from core.services import settings as settings_service

        config = await asyncio.to_thread(settings_service.load_config_or_default)
        request_options["timeout_seconds"] = config.runtime.show_page_api_timeout_seconds
    proxied = await manager.request(
        starlette_request.method,
        runtime_path,
        envelope=envelope,
        headers=forwarded_headers,
        body=body or None,
        automatic=not (
            runtime_retry_authorized
            and starlette_request.headers.get("X-Avibe-Show-Recovery-Retry") == "1"
        ),
        **request_options,
    )
    proxy_duration_ms = int((time.monotonic() - request_started) * 1000)
    if proxy_duration_ms >= SHOW_RUNTIME_SLOW_REQUEST_MS and _is_show_page_non_document_path(asset_path):
        logger.info("Show Runtime proxy %s %s session=%s asset=%s status=%s duration_ms=%s",
                    starlette_request.method, runtime_path.split("?", 1)[0], session_id, asset_path,
                    proxied.status_code, proxy_duration_ms)
    if proxied.status_code == 404 and not proxied.headers.get("content-type"):
        return _show_page_not_found_response()
    response_headers = {
        key: value
        for key, value in proxied.headers.items()
        if key.lower() in _SHOW_RUNTIME_RESPONSE_HEADER_ALLOWLIST
    }
    _rewrite_show_runtime_url_headers(
        response_headers,
        session_id=session_id,
        external_prefix=external_prefix,
    )
    response_headers["X-Content-Type-Options"] = "nosniff"
    response_headers["Referrer-Policy"] = "no-referrer"
    if is_handler:
        # A handler supplies data, not an app entry document, regardless of MIME type.
        response_headers["Content-Security-Policy"] = "sandbox"
    content = proxied.content
    inject_document = _should_inject_show_runtime_config(
        proxied.status_code, response_headers, content, inject_show_config=inject_show_config,
    )
    if proxied.status_code == 200 and external_prefix:
        # Public `/p/<share>/` surface only: rewrite the runtime's internal
        # `/show/<id>/` paths to the public base and neutralize Vite's HMR client /
        # React Fast Refresh so anonymous viewers don't open a live dev socket. The
        # shared vendor bundle is referenced via the runtime's import map at the
        # session-independent `/_show-runtime/vendor/...` path, so it is untouched here.
        content = _rewrite_public_show_runtime_private_paths(
            content,
            response_headers,
            session_id=session_id,
            external_prefix=external_prefix,
        )
        content = _rewrite_public_show_runtime_client(content, response_headers, external_prefix=external_prefix)
    write_cookie_path = None
    if inject_document:
        base_path = f"{external_prefix.rstrip('/')}/" if external_prefix else f"/show/{quote(session_id, safe='')}/"
        content_stamp = None
        if external_prefix is None and show_authenticated:
            write_cookie_path = base_path
            content_stamp = await _read_show_page(session_id, _show_page_content_stamp, session_id)
        content = _inject_show_runtime_config(
            content,
            show_config_session_id or session_id,
            base_path=base_path,
            authenticated=show_authenticated,
            include_write_token=write_cookie_path is not None,
            content_stamp=content_stamp,
            include_annotation_bootstrap=include_annotation_bootstrap,
        )
        content = _inject_show_system_entry(
            content,
            title=_show_page_title(session_id, _request_ui_language()),
            icon_url=await _show_system_entry_icon_url(
                base_path=base_path,
                session_id=session_id,
            ),
            base_path=base_path,
        )
        if external_prefix:
            response_headers["Referrer-Policy"] = "same-origin"
        _mark_show_runtime_document_no_store(response_headers)
    elif (_is_show_page_entry_asset(asset_path) or served_entry_fallback) and 200 <= proxied.status_code < 300:
        # The entry document is per-session/per-share dynamic (it embeds the import map
        # and base path); never let it be cached. App modules and per-session deps keep
        # the runtime's own cache headers (Vite marks optimized deps immutable).
        _mark_show_runtime_document_no_store(response_headers)
    content = _compress_response_content(content, response_headers, starlette_request)
    response = FastAPIResponse(content=content, status_code=proxied.status_code, headers=response_headers)
    if write_cookie_path is not None:
        # Older scaffolds read this fallback when the document loads. Subsequent
        # asset responses must neither renew it nor clear it.
        response.set_cookie(
            SHOW_EVENT_WRITE_TOKEN_COOKIE,
            show_event_write_token(session_id),
            httponly=False,
            secure=request.is_secure,
            samesite="Strict",
            path=write_cookie_path,
        )
    return response


def _should_inject_show_runtime_config(
    status_code: int,
    headers: dict[str, str],
    content: bytes,
    *,
    inject_show_config: bool,
) -> bool:
    if not inject_show_config or status_code != 200:
        return False
    if _show_response_is_attachment(_response_header(headers, "content-disposition")):
        return False
    mime = (_response_header(headers, "content-type") or "").partition(";")[0]
    if mime.strip().lower() != "text/html":
        return False
    # Vite can serve a public file before the SPA fallback, even at index.html.
    # Check the runtime's static validator before any public URL rewrites strip it.
    if (_response_header(headers, "etag") or "").startswith('W/"show:'):
        return False
    if b"importmap" not in content:
        return False
    try:
        _ShowImportMapParser().feed(content.decode("utf-8"))
    except UnicodeDecodeError:
        return False
    except _ShowImportMapParser.Found as found:
        try:
            mapping = json.loads(found.args[0])
        except (ValueError, RecursionError):
            return False
        imports = mapping.get("imports") if isinstance(mapping, dict) else None
        # Bare imports left external by the annotation bootstrap build.
        return isinstance(imports, dict) and all(
            isinstance(imports.get(name), str) and imports[name].startswith(f"{_SHOW_RUNTIME_VENDOR_PREFIX}/")
            for name in ("react", "react-dom", "react-dom/client", "react/jsx-runtime")
        )
    return False


class _ShowImportMapParser(HTMLParser):
    """Stop at the runtime's head-prepended map, not markup quoted in comments or JS."""

    class Found(Exception):
        pass

    inert_depth = 0
    in_map = False
    data = ""
    _INERT = {"template", "noscript", "textarea", "title", "iframe", "xmp", "noembed", "noframes"}

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in self._INERT:
            self.inert_depth += 1
        if tag == "script" and not self.inert_depth:
            attributes = dict(attrs)
            self.in_map = attributes.get("type") == "importmap" and "src" not in attributes

    def handle_data(self, data: str) -> None:
        if self.in_map:
            self.data = data

    def handle_endtag(self, tag: str) -> None:
        if tag in self._INERT and self.inert_depth:
            self.inert_depth -= 1
        if tag == "script" and self.in_map:
            raise self.Found(self.data)


def _mark_show_runtime_document_no_store(headers: dict[str, str]) -> None:
    for name in ("cache-control", "etag", "expires", "last-modified", "content-length"):
        _remove_response_header(headers, name)
    headers["Cache-Control"] = "no-store"


def _compress_response_content(content: bytes, headers: dict[str, str], starlette_request: FastAPIRequest) -> bytes:
    if len(content) < _SHOW_RUNTIME_COMPRESSIBLE_MIN_BYTES:
        return content
    if _response_header(headers, "content-encoding"):
        return content
    if _show_response_is_attachment(_response_header(headers, "content-disposition")):
        return content
    if starlette_request.headers.get("upgrade", "").lower() == "websocket":
        return content
    content_type = _response_header(headers, "content-type") or ""
    if not _show_response_is_compressible(content_type):
        return content
    _set_response_header(headers, "Vary", _append_vary_header(_response_header(headers, "vary"), "Accept-Encoding"))
    if not _accept_encoding_allows_gzip(starlette_request.headers.get("accept-encoding")):
        return content
    compressed = gzip.compress(content, compresslevel=6)
    if len(compressed) >= len(content):
        return content
    _remove_response_header(headers, "content-length")
    _remove_response_header(headers, "etag")
    _set_response_header(headers, "Content-Encoding", "gzip")
    _set_response_header(headers, "Content-Length", str(len(compressed)))
    return compressed


def _compress_materialized_api_response(response: Response) -> Response:
    if not (request.path or "").startswith("/api/"):
        return response
    body = getattr(response, "body", None)
    if body is None:
        return response
    if not isinstance(body, bytes | bytearray | memoryview):
        return response
    content = bytes(body)
    compressed = _compress_response_content(content, response.headers, request._request)
    if compressed is content:
        return response
    response.body = compressed
    return response


def _accept_encoding_allows_gzip(accept_encoding: str | None) -> bool:
    return ui_static_compression.accept_encoding_allows(accept_encoding, "gzip")


def _set_response_header(headers: dict[str, str], name: str, value: str) -> None:
    _remove_response_header(headers, name)
    headers[name] = value


def _append_vary_header(existing: str | None, value: str) -> str:
    values = [item.strip() for item in (existing or "").split(",") if item.strip()]
    if not any(item.lower() == value.lower() for item in values):
        values.append(value)
    return ", ".join(values)


def _show_response_is_compressible(content_type: str | None) -> bool:
    if not content_type:
        return False
    lowered = content_type.lower()
    if "text/event-stream" in lowered:
        return False
    return any(
        marker in lowered
        for marker in (
            "javascript",
            "ecmascript",
            "text/",
            "json",
            "css",
            "svg",
            "xml",
        )
    )


def _show_response_is_rewritable_show_runtime_source(content_type: str | None) -> bool:
    return (
        _show_response_is_javascript(content_type)
        or _show_response_is_html(content_type)
        or bool(content_type and "text/css" in content_type.lower())
    )


def _rewrite_public_show_runtime_client(
    content: bytes,
    headers: dict[str, str],
    *,
    external_prefix: str | None,
) -> bytes:
    if not external_prefix:
        return content
    content_type = _response_header(headers, "content-type") or ""
    if not _show_response_is_rewritable_show_runtime_source(content_type):
        return content
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return content
    public_prefix = f"{external_prefix.rstrip('/')}/"
    rewritten = text.replace(f"{public_prefix}@vite/client", _SHOW_RUNTIME_PUBLIC_CLIENT_SHIM_PATH)
    rewritten = rewritten.replace(f"{public_prefix}@react-refresh", _SHOW_RUNTIME_PUBLIC_REACT_REFRESH_SHIM_PATH)
    if rewritten == text:
        return content
    _mark_show_runtime_document_no_store(headers)
    return rewritten.encode("utf-8")


def _rewrite_public_show_runtime_private_paths(
    content: bytes,
    headers: dict[str, str],
    *,
    session_id: str,
    external_prefix: str | None,
) -> bytes:
    if not external_prefix:
        return content
    content_type = _response_header(headers, "content-type") or ""
    if not _show_response_is_rewritable_show_runtime_source(content_type):
        return content
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return content
    private_prefix = f"/show/{quote(session_id, safe='')}/"
    public_prefix = f"{external_prefix.rstrip('/')}/"
    # Only rewrite the private prefix where it is a genuine URL reference, not
    # where the same "/show/<session>/" substring is embedded inside an absolute
    # Vite /@fs/<realpath> filesystem path (e.g.
    # /@fs/<home>/.avibe/show/<session>/src/App.tsx). A blind str.replace would
    # also corrupt that fs path -> the module 404s and is served as index.html
    # -> MIME error -> the app never mounts (blank public Show Page). A genuine
    # URL reference of the prefix is preceded by a quote / paren / = / comma /
    # whitespace / start, whereas the embedded fs occurrence is preceded by an
    # alphanumeric path-component char (the "e" in ".avibe"); the negative
    # lookbehind (note: "/" is deliberately NOT excluded) skips only the latter.
    rewritten = re.sub(
        r"(?<![A-Za-z0-9._~-])" + re.escape(private_prefix),
        public_prefix,
        text,
    )
    if rewritten == text:
        return content
    _mark_show_runtime_document_no_store(headers)
    return rewritten.encode("utf-8")


def _show_response_is_javascript(content_type: str | None) -> bool:
    if not content_type:
        return False
    lowered = content_type.lower()
    return "javascript" in lowered or "ecmascript" in lowered


def _is_show_runtime_immutable_asset(relative_asset_path: str) -> bool:
    if relative_asset_path.startswith(".vite/deps/"):
        return True
    if relative_asset_path.startswith("node_modules/.vite/deps/"):
        return True
    if relative_asset_path.startswith("@fs/") and _is_relocated_vite_dep_path(relative_asset_path):
        return True
    return False


def _is_relocated_vite_dep_path(relative_asset_path: str) -> bool:
    return (
        "/deps/" in relative_asset_path
        and (
            "/vite-cache/" in relative_asset_path
            or "/.vite-cache/" in relative_asset_path
        )
    )


def _is_show_runtime_immutable_asset_path(asset_path: str) -> bool:
    return _is_show_runtime_immutable_asset((asset_path or "").strip("/"))


def _is_current_show_runtime_immutable_asset_request() -> bool:
    if (request.path or "").startswith(f"{_SHOW_RUNTIME_VENDOR_PREFIX}/"):
        return True
    path = (request.path or "").strip("/")
    parts = path.split("/", 2)
    if len(parts) < 3 or parts[0] not in {"show", "p"}:
        return False
    return _is_show_runtime_immutable_asset_path(parts[2])


def _is_current_immutable_static_asset_request() -> bool:
    return (request.path or "").startswith("/assets/") or _is_current_show_runtime_immutable_asset_request()


def _remove_response_header(headers: dict[str, str], name: str) -> None:
    normalized = name.lower()
    for key in list(headers):
        if key.lower() == normalized:
            del headers[key]


def _response_header(headers: dict[str, str], name: str) -> str | None:
    normalized = name.lower()
    for key, value in headers.items():
        if key.lower() == normalized:
            return value
    return None


def _show_response_is_html(content_type: str | None) -> bool:
    return bool(content_type and "text/html" in content_type.lower())


def _show_response_is_attachment(content_disposition: str | None) -> bool:
    return bool(content_disposition and content_disposition.lstrip().lower().startswith("attachment"))


def _show_runtime_config_payload(
    session_id: str,
    *,
    base_path: str,
    authenticated: bool,
    include_write_token: bool,
    content_stamp: str | None = None,
) -> dict[str, Any]:
    events_path = f"{base_path}__show/events"
    payload: dict[str, Any] = {
        "sessionId": session_id,
        "basePath": base_path,
        "eventsPath": events_path,
        "streamPath": f"{events_path}?stream=1",
        "eventStreamTransport": "websocket-sse-v1",
        "annotation": {
            "authenticated": authenticated,
            "mePath": "__show/me",
        },
    }
    if include_write_token:
        payload["writeToken"] = show_event_write_token(session_id)
        if content_stamp:
            payload["contentStamp"] = content_stamp
    return payload


def _show_page_content_stamp(session_id: str) -> str | None:
    """Changes when the page's source changes: index.html or anything in src/.

    A page that reconnects its HMR socket after the background compares this
    with a fresh entry document and reloads once if the source moved meanwhile.
    Data the page's own API writes elsewhere in the workspace does not count.
    """
    root = paths.get_show_page_dir(session_id)
    count = 0
    latest = 0
    pending = [root / "src"]
    try:
        latest = (root / "index.html").stat().st_mtime_ns
        count = 1
    except OSError:
        pass
    while pending and count < 5000:
        directory = pending.pop()
        try:
            latest = max(latest, directory.stat().st_mtime_ns)
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
                    continue
                latest = max(latest, entry.stat(follow_symlinks=False).st_mtime_ns)
            except OSError:
                continue
            count += 1
    return f"{count}-{latest}" if count else None


# Vite's HMR client reloads the page whenever its socket closes and the server
# answers a ping again. A phone drops every socket when the App or browser goes
# to the background, so each return reloaded an already-loaded Show Page and
# lost its state. This wraps only the `vite-hmr` socket: a drop after the page
# has been hidden reconnects quietly, so Vite never sees it. A drop while the
# page stayed visible (a runtime restart), or a reconnect that does not open,
# still reaches Vite, which then pings and reloads as before. After a quiet
# reconnect the page reloads once only if its source changed while it was
# away (see _show_page_content_stamp), so an Agent's edit is not missed. Runs
# before the page's first module script, so it is in place when Vite opens
# its socket.
_SHOW_HMR_RESUME_SCRIPT = """
(function(){
  var Native=globalThis.WebSocket;
  if(typeof Native!=='function'||Native.__avibeShowHmrResume)return;
  var hides=0;
  var shownAt=0;
  function hidden(){return document.visibilityState==='hidden';}
  function noteHide(){hides+=1;}
  document.addEventListener('visibilitychange',function(){if(hidden())noteHide();else shownAt=Date.now();});
  window.addEventListener('pagehide',noteHide);
  document.addEventListener('freeze',noteHide);
  function whenVisible(run){
    if(!hidden()){run();return;}
    document.addEventListener('visibilitychange',function wait(){
      if(hidden())return;
      document.removeEventListener('visibilitychange',wait);
      run();
    });
  }
  function isHmr(protocols){
    return protocols==='vite-hmr'||(Array.isArray(protocols)&&protocols.indexOf('vite-hmr')>=0);
  }
  function closeEvent(source){
    var init={code:source.code,reason:source.reason,wasClean:source.wasClean};
    if(typeof CloseEvent==='function')return new CloseEvent('close',init);
    return Object.assign(new Event('close'),init);
  }
  function resumable(url,protocols){
    var self=new EventTarget();
    var current=null;
    var pending=[];
    var closedByPage=false;
    self.CONNECTING=0;self.OPEN=1;self.CLOSING=2;self.CLOSED=3;
    Object.defineProperty(self,'readyState',{get:function(){return current?current.readyState:3;}});
    Object.defineProperty(self,'url',{get:function(){return current?current.url:String(url);}});
    Object.defineProperty(self,'protocol',{get:function(){return current?current.protocol:'';}});
    self.send=function(data){
      if(current&&current.readyState===1)current.send(data);
      else pending.push(data);
    };
    self.close=function(code,reason){closedByPage=true;if(current)current.close(code,reason);};
    var show=globalThis.__AVIBE_SHOW__||{};
    var baselineTimer=null;
    function withSourceStamp(run){
      if(!show.contentStamp||!show.basePath||typeof fetch!=='function')return;
      fetch(show.basePath,{cache:'no-store',credentials:'same-origin'})
        .then(function(response){return response.ok?response.text():'';})
        .then(function(html){
          var match=/"contentStamp":"([^"]*)"/.exec(html);
          if(match)run(match[1]);
        })
        .catch(function(){});
    }
    function reloadIfSourceChanged(){
      withSourceStamp(function(stamp){if(stamp!==show.contentStamp)location.reload();});
    }
    // An update Vite applied live is source the page already shows: move the
    // baseline so the next return does not reload for it.
    function refreshBaseline(socket){
      clearTimeout(baselineTimer);
      baselineTimer=setTimeout(function(){
        withSourceStamp(function(stamp){
          if(current===socket&&socket.readyState===1)show.contentStamp=stamp;
        });
      },300);
    }
    function connect(reconnecting){
      var socket=new Native(url,protocols);
      var opened=false;
      var hidesAtOpen=hides;
      current=socket;
      socket.addEventListener('open',function(){
        opened=true;
        hidesAtOpen=hides;
        var queued=pending;pending=[];
        queued.forEach(function(data){socket.send(data);});
        if(!reconnecting)self.dispatchEvent(new Event('open'));
        else reloadIfSourceChanged();
      });
      socket.addEventListener('message',function(event){
        if(current!==socket)return;
        if(typeof event.data==='string'&&event.data.indexOf('"type":"update"')>=0)refreshBaseline(socket);
        self.dispatchEvent(new MessageEvent('message',{data:event.data}));
      });
      socket.addEventListener('error',function(){
        if(current===socket&&!reconnecting)self.dispatchEvent(new Event('error'));
      });
      socket.addEventListener('close',function(event){
        if(current!==socket)return;
        clearTimeout(baselineTimer);
        // A background drop arrives while hidden or right after the return.
        // A reconnect that a second trip away dropped before it opened gets
        // another try; any other drop is Vite's to handle.
        var away=hidden()||(hides!==hidesAtOpen&&Date.now()-shownAt<10000);
        if((opened||reconnecting)&&!closedByPage&&away){
          whenVisible(function(){if(current===socket)connect(true);});
          return;
        }
        self.dispatchEvent(closeEvent(event));
      });
    }
    connect(false);
    return self;
  }
  function ShowWebSocket(url,protocols){
    if(isHmr(protocols))return resumable(url,protocols);
    return arguments.length>1?new Native(url,protocols):new Native(url);
  }
  ShowWebSocket.prototype=Native.prototype;
  ShowWebSocket.CONNECTING=0;ShowWebSocket.OPEN=1;ShowWebSocket.CLOSING=2;ShowWebSocket.CLOSED=3;
  ShowWebSocket.__avibeShowHmrResume=true;
  globalThis.WebSocket=ShowWebSocket;
}());
"""


def _show_runtime_config_script(
    session_id: str,
    *,
    base_path: str,
    authenticated: bool,
    include_write_token: bool,
    content_stamp: str | None = None,
) -> str:
    payload = json.dumps(
        _show_runtime_config_payload(
            session_id,
            base_path=base_path,
            authenticated=authenticated,
            include_write_token=include_write_token,
            content_stamp=content_stamp,
        ),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return (
        "<script>"
        "(function(){"
        f"var next={payload};"
        "globalThis.__AVIBE_SHOW__=Object.assign({},globalThis.__AVIBE_SHOW__||{},next);"
        "function parentNavigate(){"
        "try{"
        "var candidate=window.parent!==window&&window.parent.__AVIBE_PWA_NAVIGATE_SAME_ORIGIN__;"
        "return typeof candidate==='function'?candidate:null;"
        "}catch(_){return null;}"
        "}"
        "function isIosStandalone(){"
        "var ua=navigator.userAgent||'';"
        "var ios=/iP(hone|ad|od)/.test(ua)||(navigator.platform==='MacIntel'&&navigator.maxTouchPoints>1);"
        "return ios&&(navigator.standalone===true||(window.matchMedia&&window.matchMedia('(display-mode: standalone)').matches));"
        "}"
        "document.addEventListener('click',function(event){"
        "var bridge=parentNavigate();"
        "if(!bridge&&!isIosStandalone())return;"
        "var element=event.target instanceof Element?event.target:null;"
        "var anchor=element&&element.closest('a[href]');"
        "if(!anchor||String(anchor.target).toLowerCase()!=='_blank'||anchor.hasAttribute('download'))return;"
        "var target;try{target=new URL(anchor.href,window.location.href);}catch(_){return;}"
        "if(target.origin!==window.location.origin||!/^https?:$/.test(target.protocol))return;"
        "event.preventDefault();event.stopImmediatePropagation();"
        "var path=target.pathname+target.search+target.hash;"
        "var base=String(next.basePath||'');"
        "var withinShow=base&&(target.pathname===base.slice(0,-1)||target.pathname.indexOf(base)===0);"
        "if(window.parent!==window&&!withinShow&&bridge){bridge(target.href);return;}"
        "window.location.assign(path);"
        "},true);"
        "}());"
        f"{_SHOW_HMR_RESUME_SCRIPT}"
        "</script>"
    )


def _inject_show_runtime_config(
    content: bytes,
    session_id: str,
    *,
    base_path: str,
    authenticated: bool,
    include_write_token: bool,
    content_stamp: str | None = None,
    include_annotation_bootstrap: bool = True,
) -> bytes:
    try:
        html = content.decode("utf-8")
    except UnicodeDecodeError:
        return content
    script = _show_runtime_config_script(
        session_id,
        base_path=base_path,
        authenticated=authenticated,
        include_write_token=include_write_token,
        content_stamp=content_stamp,
    )
    bootstrap = (
        f'<script type="module" src="{base_path}__show/annotation.js"></script>'
        if include_annotation_bootstrap
        else ""
    )
    module_match = _SHOW_RUNTIME_MODULE_SCRIPT_RE.search(html)
    if module_match:
        html = f"{html[: module_match.start()]}{script}\n    {html[module_match.start() :]}"
    elif "</head>" in html:
        html = html.replace("</head>", f"{script}\n  </head>", 1)
    elif "</body>" in html:
        html = html.replace("</body>", f"{script}\n  </body>", 1)
    else:
        html = f"{script}\n{html}"
    if bootstrap:
        if "</body>" in html:
            html = html.replace("</body>", f"{bootstrap}\n  </body>", 1)
        elif "</html>" in html:
            html = html.replace("</html>", f"{bootstrap}\n</html>", 1)
        else:
            html = f"{html}\n{bootstrap}"
    return html.encode("utf-8")


def _show_page_title(session_id: str, language: str) -> str:
    from storage.sessions_service import read_session_display_meta

    try:
        meta = read_session_display_meta([session_id])
    except Exception:
        meta = {}
    title = str((meta.get(session_id) or {}).get("title") or "").strip()
    return title or t("show.systemEntry.defaultTitle", language)


def _inject_show_system_entry(
    content: bytes,
    *,
    title: str,
    icon_url: str,
    base_path: str,
) -> bytes:
    """Add Safari's native install metadata; Avibe draws no install prompt of its own."""
    try:
        document = content.decode("utf-8")
    except UnicodeDecodeError:
        return content
    base = base_path.rstrip("/") + "/"
    tags = (
        f'<link rel="manifest" href="{html.escape(base + _SHOW_SYSTEM_ENTRY_MANIFEST, quote=True)}" crossorigin="use-credentials">'
        f'<link rel="apple-touch-icon" href="{html.escape(icon_url, quote=True)}">'
        f'<meta name="apple-mobile-web-app-capable" content="yes">'
        f'<meta name="mobile-web-app-capable" content="yes">'
        f'<meta name="apple-mobile-web-app-title" content="{html.escape(title, quote=True)}">'
    )
    # Locate a real token, not a head-shaped string inside a comment or a
    # quoted attribute. Keep the prologue/doctype and all authored bytes intact.
    # Without an explicit head, metadata opens the browser's implicit head.
    line_starts = [0] + [match.end() for match in re.finditer("\n", document)]

    class InsertionPointFound(Exception):
        pass

    class HeadInsertionPoint(HTMLParser):
        def document_offset(self) -> int:
            line, column = self.getpos()
            return line_starts[line - 1] + column

        def handle_starttag(self, tag: str, attrs: list) -> None:
            if tag != "html":
                position = self.document_offset()
                if tag == "head":
                    position += len(self.get_starttag_text())
                raise InsertionPointFound(position)

        def handle_endtag(self, tag: str) -> None:
            raise InsertionPointFound(self.document_offset())

        def handle_data(self, data: str) -> None:
            prefix = "\ufeff" if self.document_offset() == 0 and data.startswith("\ufeff") else ""
            remaining = data[len(prefix):].lstrip(" \t\r\n\f")
            if remaining:
                raise InsertionPointFound(self.document_offset() + len(data) - len(remaining))

        def handle_entityref(self, name: str) -> None:
            raise InsertionPointFound(self.document_offset())

        handle_charref = handle_entityref

    parser = HeadInsertionPoint(convert_charrefs=False)
    position = len(document)
    try:
        parser.feed(document)
        parser.close()
    except InsertionPointFound as found:
        # Stop at the head boundary; authored scripts/body need no parsing.
        position = found.args[0]
    document = f"{document[:position]}{tags}{document[position:]}"
    return document.encode("utf-8")


async def _show_system_entry_icon_url(
    *,
    base_path: str,
    session_id: str,
) -> str:
    from core.show_pages import show_page_icon_version

    version = await _read_show_page(session_id, show_page_icon_version, session_id)
    if not version:
        return "/apple-touch-icon.png"
    return f"{base_path.rstrip('/')}/{_SHOW_SYSTEM_ENTRY_ICON}?v={quote(version, safe='')}"


async def _show_system_entry_response(
    page: ShowPage,
    asset_path: str,
    *,
    base_path: str,
    language: str,
):
    relative = (asset_path or "").strip("/")
    if relative == _SHOW_SYSTEM_ENTRY_MANIFEST:
        from core.show_pages import show_page_web_app_manifest

        manifest = show_page_web_app_manifest(
            title=_show_page_title(page.session_id, language),
            start_url=base_path,
            scope=base_path,
            icon_url=await _show_system_entry_icon_url(base_path=base_path, session_id=page.session_id),
        )
        response = Response(
            json.dumps(manifest, ensure_ascii=False, separators=(",", ":")),
            mimetype="application/manifest+json",
        )
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Vary"] = "Cookie"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response
    if relative == _SHOW_SYSTEM_ENTRY_ICON:
        from core.show_pages import ShowPageError, read_show_page_icon

        try:
            result = await _read_show_page(
                page.session_id, read_show_page_icon, page.session_id, request.args.get("v", "")
            )
        except (ShowPageError, OSError, ValueError):
            result = None
        if result is None:
            return _show_page_icon_not_found()
        data, content_type = result
        response = Response(data, mimetype=content_type)
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Content-Security-Policy"] = "sandbox"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
    return _show_page_file_not_found_response()


def _rewrite_show_runtime_url_headers(
    headers: dict[str, str],
    *,
    session_id: str,
    external_prefix: str | None,
) -> None:
    for header in ("location", "sourcemap", "x-sourcemap"):
        value = _response_header(headers, header)
        if value is None:
            continue
        _set_response_header(
            headers,
            header,
            _rewrite_show_runtime_url(session_id, value, external_prefix=external_prefix),
        )


def _rewrite_show_runtime_url(session_id: str, value: str, *, external_prefix: str | None = None) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme or parsed.netloc) and not _is_local_show_runtime_url(parsed):
        return value
    internal_prefix = f"/sessions/{quote(session_id, safe='')}/app"
    private_prefix = f"/show/{quote(session_id, safe='')}"
    resolved_external_prefix = (external_prefix or private_prefix).rstrip("/")
    if parsed.path == internal_prefix:
        public_path = f"{resolved_external_prefix}/"
    elif parsed.path.startswith(f"{internal_prefix}/"):
        suffix = parsed.path[len(internal_prefix) :].lstrip("/")
        public_path = f"{resolved_external_prefix}/{suffix}"
    elif external_prefix and parsed.path == private_prefix:
        public_path = f"{resolved_external_prefix}/"
    elif external_prefix and parsed.path.startswith(f"{private_prefix}/"):
        suffix = parsed.path[len(private_prefix) :].lstrip("/")
        public_path = f"{resolved_external_prefix}/{suffix}"
    else:
        return value
    return urlunsplit(("", "", public_path, parsed.query, parsed.fragment))


def _is_local_show_runtime_url(parsed) -> bool:
    if parsed.scheme.lower() != "http":
        return False
    hostname = parsed.hostname
    if not hostname:
        return False
    if hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _add_show_frame_ancestors(response: Response, ancestors: str) -> None:
    # Keep any instance-owned document sandbox when applying the route's framing policy.
    policy = response.headers.get("Content-Security-Policy")
    directive = f"frame-ancestors {ancestors}"
    response.headers["Content-Security-Policy"] = f"{policy}; {directive}" if policy else directive


def _with_show_page_headers(response: Response, session_id: str, *, clear_write_cookie: bool) -> Response:
    # 'self' (not 'none') so the workbench can frame a Show Page in the chat
    # view — same origin as the page — while cross-origin clickjacking stays
    # blocked. Direct navigation is unaffected (frame-ancestors only governs
    # framing).
    _add_show_frame_ancestors(response, "'self'")
    if clear_write_cookie:
        response.delete_cookie(SHOW_EVENT_WRITE_TOKEN_COOKIE, path=f"/show/{quote(session_id, safe='')}/")
    return response


async def sweep_orphan_show_runtime_servers_on_startup() -> None:
    """Reap a Show Runtime server left bound to the workspace root by a prior UI
    server process that died without running its shutdown hook (SIGKILL / crash).

    The Node ``cli.js`` runtime is a child of THIS UI server process. On a hard
    death it is reparented to init and keeps serving stale code on its old port
    (avibe#813). ``vibe`` only spawns a new UI server when no healthy one exists,
    so at startup any runtime still on the root is an orphan and safe to sweep.

    Offloaded to a thread so the psutil scan + terminate/kill never blocks the
    event loop (and thus /health readiness) during startup."""
    started = time.monotonic()
    from core.show_runtime import sweep_orphan_show_runtime_servers

    try:
        await asyncio.to_thread(sweep_orphan_show_runtime_servers)
    except Exception:
        logger.debug("startup show runtime orphan sweep skipped", exc_info=True)
    finally:
        logger.info("UI startup phase=orphan_sweep duration_ms=%d", round((time.monotonic() - started) * 1000))


def stop_show_runtime_on_shutdown() -> None:
    from core.show_runtime import stop_show_runtime_manager, sweep_orphan_show_runtime_servers

    # Stop the tracked child (its process group, incl. esbuild workers), then sweep
    # the workspace root so any untracked stray from an earlier respawn is reaped too.
    stop_show_runtime_manager()
    try:
        sweep_orphan_show_runtime_servers()
    except Exception:
        logger.debug("shutdown show runtime orphan sweep skipped", exc_info=True)


@app.route("/show/<session_id>")
def redirect_private_show_page_to_canonical_path(session_id):
    from core.show_pages import ShowPageError, ShowPageStore

    store = ShowPageStore()
    try:
        try:
            page = store.require_access(
                session_id,
                user_context=_request_authorization_context(),
            )
        except ShowPageError as exc:
            if exc.code == "resource_access_forbidden":
                return _show_page_access_forbidden_response()
            return _show_page_not_found_response()
        # The authenticated editor surface accepts every configured audience;
        # offline still redirects to the explanatory offline page.
        if page.visibility not in {"private", "limited", "public", "offline"}:
            return _show_page_not_found_response()
        return redirect(f"/show/{quote(session_id, safe='')}/")
    finally:
        store.close()


@app.route("/show/<session_id>/", defaults={"asset_path": ""})
@app.route(
    "/show/<session_id>/",
    defaults={"asset_path": ""},
    methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
)
@app.route(
    "/show/<session_id>/<path:asset_path>",
    methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
)
async def serve_private_show_page(session_id, asset_path):
    from core.show_pages import ShowPageError

    authorization_context = _request_authorization_context()
    runtime_retry_authorized = bool(authorization_context and authorization_context.can_manage_instance)
    markdown_requested = _is_show_page_markdown_request(asset_path, request._request)
    try:
        page = await _show_page_store_call(
            lambda store: store.require_access(session_id, user_context=authorization_context)
        )
    except ShowPageError as exc:
        if exc.code == "resource_access_forbidden":
            if markdown_requested:
                return _show_page_markdown_error_response("forbidden", 403)
            return _show_page_access_forbidden_response()
        if markdown_requested:
            return _show_page_markdown_error_response("session_unknown", 404)
        return _show_page_not_found_response()
    if page.visibility == "offline":
        if markdown_requested:
            return _show_page_markdown_error_response("page_offline", 404)
        return _show_page_offline_response()
    # The Workbench editor route serves every online audience mode. This is
    # no new anonymous exposure: `/show` stays behind Workbench and resource
    # authorization, while `/p` owns shared navigation admission. `offline`
    # (handled above) and unexpected states still fail closed.
    if page.visibility not in {"private", "limited", "public"}:
        if markdown_requested:
            return _show_page_markdown_error_response("session_unknown", 404)
        return _show_page_not_found_response()
    if _is_show_system_entry_asset(asset_path):
        return await _show_system_entry_response(
            page,
            asset_path,
            base_path=f"/show/{quote(page.session_id, safe='')}/",
            language=_request_ui_language(),
        )
    # A remote viewer is an untrusted viewer even on the private surface: keep
    # its asset reads inside the page workspace so an authored symlink cannot
    # serve out-of-Project disk files across the tunnel.
    if await _read_show_page(
        page.session_id, _is_show_page_runtime_denied_path, asset_path, on_timeout=True,
        session_id=page.session_id,
        confine_to_workspace=_is_remote_show_page_request(),
    ):
        if markdown_requested:
            return _show_page_markdown_error_response("session_unknown", 404)
        return _show_page_not_found_response()
    show_author = _show_request_author()
    can_annotate = _show_annotation_capability(
        author=show_author,
        page=page,
        context=authorization_context,
    )
    # §3.2: /show reads admit every Instance Viewer, but the route forwards
    # mutation methods straight to Show Runtime — keep Viewers read-only.
    if request.method not in {"GET", "HEAD"} and not _show_page_mutation_allowed(
        authorization_context
    ):
        return _show_page_access_forbidden_response()
    markdown_requested = markdown_requested and await _read_show_page(
        page.session_id, _show_page_markdown_target_is_document, page.session_id, asset_path,
    )
    if markdown_requested is None:
        return _show_page_markdown_error_response("session_unknown", 404)
    if markdown_requested:
        return await _show_page_markdown_runtime_response(
            page.session_id,
            asset_path,
            request._request,
            runtime_retry_authorized=runtime_retry_authorized,
        )
    if asset_path.strip("/") == "__show/me":
        if request.method not in {"GET", "HEAD"}:
            return jsonify({"ok": False, "code": "method_not_allowed"}), 405
        return _show_me_response(
            show_author,
            can_annotate=can_annotate,
            write_token=show_event_write_token(page.session_id) if can_annotate else None,
        )
    if asset_path.strip("/") in {"__show/events", "__events"}:
        return await _show_events_response(page.session_id)
    page_dir = await _prepare_show_page(page.session_id)
    if page_dir is None:
        return _show_page_not_found_response()
    response = None
    if request.method in {"GET", "HEAD"} or _is_show_api_asset(asset_path):
        from core.show_runtime import (
            ShowRuntimeRequestTimeoutError,
            ShowRuntimeUnavailableError,
        )

        try:
            starlette_request = request._request
            response = await _show_page_runtime_response(
                page.session_id,
                asset_path,
                starlette_request,
                inject_show_config=request.method == "GET" and not _is_show_api_asset(asset_path),
                show_authenticated=can_annotate,
                runtime_retry_authorized=runtime_retry_authorized,
            )
        except (ShowRuntimeUnavailableError, ShowRuntimeRequestTimeoutError) as exc:
            if isinstance(exc, ShowRuntimeRequestTimeoutError):
                return _show_page_runtime_error_response(asset_path, exc)
            reason, failure_class, recovery_action = _show_page_runtime_failure_evidence(exc)
            if _is_show_api_asset(asset_path) or _is_show_annotation_asset(asset_path):
                return _show_page_runtime_error_response(asset_path, exc)
            response = await _show_page_runtime_failure_response(
                page_dir,
                page.session_id,
                asset_path,
                request._request,
                reason=reason,
                failure_class=failure_class,
                recovery_action=recovery_action,
                retry_authorized=runtime_retry_authorized,
            )
            _log_show_runtime_unavailable(reason, public=False, fallback=response is not None)
    if response is None:
        response = await _show_page_static_response(page_dir, asset_path)
    if request.method in {"GET", "HEAD"}:
        if _is_show_runtime_immutable_asset_path(asset_path):
            return response
        return _with_show_page_headers(response, page.session_id, clear_write_cookie=not can_annotate)
    return response


def _show_identity_error_response(error: str, status: int):
    response = jsonify({"ok": False, "error": error})
    response.status_code = status
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _show_identity_not_found_response():
    """Hide whether a share exists when identity admission is denied."""
    if _wants_page(request._request, form_post=True):
        return _show_page_not_found_html_response()
    response = jsonify({"error": "not_found"})
    response.status_code = 404
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _show_identity_error_status(error: str, *, default: int = 400) -> int:
    if error == "identity_unavailable":
        return 503
    if error == "identity_not_verified":
        return 403
    return default


async def _read_show_identity_callback_body(
    starlette_request: FastAPIRequest,
) -> bytes:
    from vibe.show_identity import MAX_CALLBACK_BODY_BYTES, ShowIdentityError

    body = bytearray()
    async for chunk in starlette_request.stream():
        if len(body) + len(chunk) > MAX_CALLBACK_BODY_BYTES:
            raise ShowIdentityError("invalid_callback")
        body.extend(chunk)
    return bytes(body)


async def _show_identity_callback_fields() -> dict[str, str]:
    from vibe.show_identity import MAX_CALLBACK_BODY_BYTES, ShowIdentityError

    content_type = request.headers.get("content-type", "")
    if content_type.split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
        raise ShowIdentityError("invalid_callback")
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            parsed_content_length = int(content_length)
            if parsed_content_length < 0 or parsed_content_length > MAX_CALLBACK_BODY_BYTES:
                raise ShowIdentityError("invalid_callback")
        except ValueError as exc:
            raise ShowIdentityError("invalid_callback") from exc
    body = await _read_show_identity_callback_body(request._request)
    try:
        pairs = parse_qsl(
            body.decode("utf-8"),
            keep_blank_values=True,
            strict_parsing=True,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise ShowIdentityError("invalid_callback") from exc
    fields: dict[str, str] = {}
    for key, value in pairs:
        if key in fields:
            raise ShowIdentityError("invalid_callback")
        fields[key] = value
    if set(fields) not in ({"state", "assertion"}, {"state", "error"}):
        raise ShowIdentityError("invalid_callback")
    if any(not value for value in fields.values()):
        raise ShowIdentityError("invalid_callback")
    return fields


def _show_guest_lease(
    config: V2Config | None,
    share_id: str,
    cookies: Any = None,
    request_host: str | None = None,
):
    from core.show_pages import ShowPageError
    from vibe import show_identity

    if config is None:
        return None
    cookie_jar = request.cookies if cookies is None else cookies
    if request_host is None:
        request_host = _effective_request_host()
    try:
        return show_identity.read_show_guest_lease(
            config,
            cookie_jar.get(show_identity.show_guest_cookie_name(share_id)),
            request_host=request_host,
            expected_share_id=share_id,
        )
    except (ShowPageError, show_identity.ShowIdentityError):
        return None


def _with_limited_show_policy(response: Response) -> Response:
    response.headers["Cache-Control"] = "private, no-store"
    vary = response.headers.get("Vary", "")
    vary_values = {value.strip() for value in vary.split(",") if value.strip()}
    vary_values.add("Cookie")
    response.headers["Vary"] = ", ".join(sorted(vary_values))
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    _add_show_frame_ancestors(response, "'none'")
    return response


def _show_limited_not_found_response():
    return _with_limited_show_policy(_show_page_not_found_response())


@app.route("/auth/show-identity/callback", methods=["POST"])
async def complete_show_identity_login():
    from vibe import show_identity

    if _auth_rate_limited():
        return _auth_rate_limit_response()
    config = await asyncio.to_thread(_load_remote_access_config)
    if config is None:
        return _show_identity_error_response("identity_unavailable", 503)
    try:
        fields = await _show_identity_callback_fields()
        callback_origin = _current_origin()
        state = await asyncio.to_thread(
            show_identity.read_show_identity_state,
            config,
            fields.get("state"),
            callback_origin=callback_origin,
        )
        if "error" in fields:
            if fields["error"] not in {"identity_not_verified", "identity_unavailable"}:
                raise show_identity.ShowIdentityError("invalid_callback")
            if fields["error"] == "identity_not_verified":
                return _show_identity_not_found_response()
            return _show_identity_error_response(
                fields["error"],
                _show_identity_error_status(fields["error"]),
            )
        identity = await asyncio.to_thread(
            show_identity.verify_show_identity_assertion,
            config,
            fields.get("assertion"),
            expected_nonce=state.nonce,
        )
    except show_identity.ShowIdentityError as exc:
        return _show_identity_error_response(
            exc.reason,
            _show_identity_error_status(exc.reason),
        )
    except Exception:
        logger.warning("Show identity callback failed", exc_info=True)
        return _show_identity_error_response("identity_unavailable", 503)

    # Keep the access recheck and consumption of the in-memory replay entry
    # together, without an await between admission and issuing the lease.
    def finish_login(store):
        page = store.get_by_share_id(state.share_id)
        if page is None:
            return _show_identity_not_found_response()
        if page.visibility == "offline":
            return _show_identity_not_found_response()
        access = store.get_access(page.session_id)
        if access is None:
            return _show_identity_not_found_response()
        if access.access_mode == "public":
            if page.visibility != "public":
                return _show_identity_not_found_response()
            try:
                show_identity.consume_verified_show_identity(identity)
            except show_identity.ShowIdentityError as exc:
                return _show_identity_error_response(
                    exc.reason,
                    _show_identity_error_status(exc.reason),
                )
            return redirect(state.return_target, code=303)
        grant = _limited_show_access_grant(access, identity.visitor())
        if (
            access.access_mode != "limited"
            or page.visibility != "limited"
            or access.share_id != state.share_id
            or grant is None
        ):
            return _show_identity_not_found_response()

        try:
            show_identity.consume_verified_show_identity(identity)
            lease = show_identity.make_show_guest_lease(
                config,
                request_host=_effective_request_host(),
                page_id=page.session_id,
                share_id=state.share_id,
                normalized_email=identity.normalized_email,
                grant=grant,
            )
        except show_identity.ShowIdentityError as exc:
            if exc.reason == "invalid_lease":
                return _show_identity_error_response("identity_unavailable", 503)
            return _show_identity_error_response(
                exc.reason,
                _show_identity_error_status(exc.reason),
            )
        response = redirect(state.return_target, code=303)
        response.set_cookie(
            show_identity.show_guest_cookie_name(state.share_id),
            lease,
            httponly=True,
            secure=True,
            samesite="Lax",
            path=show_identity.show_guest_cookie_path(state.share_id),
        )
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    return await _show_page_store_call(finish_login)


@app.route("/p/<share_id>")
def redirect_public_show_page_to_canonical_path(share_id):
    from core.show_pages import ShowPageStore

    config = _load_remote_access_config()
    lease = _show_guest_lease(config, share_id)
    store = ShowPageStore()
    try:
        page = store.get_by_share_id(share_id)
        if page is None and lease is not None:
            # A lease preserves an already-admitted browser across audience and
            # share-link changes. New visitors cannot resolve the retired link;
            # explicit offline is the only immediate availability withdrawal.
            page = store.get(lease.page_id)
        if page is None:
            return _show_page_not_found_response()
        if lease is None and page.visibility not in {"public", "limited", "offline"}:
            return _show_page_not_found_response()
        return redirect(f"/p/{quote(share_id, safe='')}/")
    finally:
        store.close()


def _show_server_api_result(status_code: int):
    # No handler payload, error, response headers or browser tokens cross back
    # through this ingress. The HTTP status is the receipt protocol.
    response = (
        FastAPIResponse(content=b"") if status_code in {204, 205}
        else jsonify({"ok": True} if 200 <= status_code < 300 else {"error": "show_server_api_rejected"})
    )
    response.status_code = status_code
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


async def _serve_show_server_api(starlette_request: FastAPIRequest, registration):
    from core import show_api
    from core.show_runtime import (
        ShowRuntimeContext, ShowRuntimeProtocolEnvelope, ShowRuntimeRequestTimeoutError,
        ShowRuntimeResponseLimitError, ShowRuntimeUnavailableError, get_show_runtime_manager,
    )

    try:
        headers = show_api.server_api_headers(starlette_request, registration)
        body = await show_api.read_server_api_body(starlette_request, registration)
        # Revalidate after waiting for the body: publication or the manifest may
        # have been revoked. Use the same resolver, never a second admission rule.
        current = await asyncio.to_thread(
            show_api.resolve_server_api, starlette_request.scope.get("raw_path", b""), "POST",
            starlette_request.scope.get("query_string", b""),
        )
        if current != registration:
            return _show_server_api_result(404)
        proxied = await get_show_runtime_manager().request(
            "POST", f"/sessions/{quote(registration.session_id, safe='')}/app/{registration.path}",
            envelope=ShowRuntimeProtocolEnvelope(ShowRuntimeContext.SHARED),
            headers=headers, body=body, base_path=f"/p/{registration.share_id}/",
            start_if_needed=False, max_response_bytes=show_api.MAX_RESPONSE_BYTES,
            timeout_seconds=show_api.TOTAL_TIMEOUT_SECONDS,
        )
        status = proxied.status_code
        if not (200 <= status < 300 or 400 <= status < 600):
            status = 502
        return _show_server_api_result(status)
    except show_api.ServerAPIRequestError as exc:
        return _show_server_api_result(exc.status_code)
    except ShowRuntimeResponseLimitError:
        return _show_server_api_result(502)
    except ShowRuntimeRequestTimeoutError:
        return _show_server_api_result(504)
    except ShowRuntimeUnavailableError:
        return _show_server_api_result(503)
    except Exception:
        logger.warning("Show server API request failed")
        return _show_server_api_result(503)


@app.post("/p/{share_id}/{asset_path:path}", include_in_schema=False)
async def public_show_post(starlette_request: FastAPIRequest, share_id: str, asset_path: str):
    from core.show_api import TOTAL_TIMEOUT_SECONDS, is_server_api_path

    candidate = is_server_api_path(
        starlette_request.scope.get("raw_path", b""), "POST", starlette_request.scope.get("query_string", b""),
    )
    starlette_request.state.show_server_api_candidate = candidate
    starlette_request.state.show_server_api_pending = candidate
    browser_admitted = asyncio.Event()

    async def handler():
        registration = getattr(starlette_request.state, "show_server_api_registration", None)
        if registration is not None:
            return await _serve_show_server_api(starlette_request, registration)
        browser_admitted.set()
        # Preserve legacy JSON validation for non-opted-in browser POSTs, after
        # the normal request protection hooks have made their decisions.
        request._body_present = bool(await starlette_request.body())
        await request.load_json()
        return await serve_public_show_page(share_id, asset_path)

    dispatch = app.dispatch_native_request(starlette_request, handler, parse_json=False)
    if not candidate:
        return await dispatch
    # Bound the entire admission, including the first storage lookup and all
    # preceding hooks. Once normal browser admission is established, preserve
    # that route's existing configured timeout instead of imposing ingress's.
    dispatch_task = asyncio.create_task(dispatch)
    browser_task = asyncio.create_task(browser_admitted.wait())
    try:
        done, _ = await asyncio.wait(
            (dispatch_task, browser_task), timeout=TOTAL_TIMEOUT_SECONDS, return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            return _show_server_api_result(504)
        return await dispatch_task
    finally:
        for task in (dispatch_task, browser_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(dispatch_task, browser_task, return_exceptions=True)


@app.route(
    "/p/<share_id>/",
    defaults={"asset_path": ""},
    methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
)
@app.route(
    "/p/<share_id>/<path:asset_path>",
    methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
)
async def serve_public_show_page(share_id, asset_path):
    from core.show_pages import ShowPageError
    from vibe import show_identity

    representation_candidate = _is_public_show_page_document_candidate(
        asset_path,
        request._request,
    )
    request._request.state.public_show_representation_varies = representation_candidate
    markdown_requested = _is_public_show_page_markdown_request(asset_path, request._request)
    config = await asyncio.to_thread(_load_remote_access_config)
    lease = await asyncio.to_thread(
        _show_guest_lease,
        config,
        share_id,
        dict(request.cookies),
        _effective_request_host(),
    )
    request._request.state.public_show_representation_varies_cookie = lease is not None
    editor_admitted = False
    limited_authenticated = False
    page = await _show_page_store_call(lambda store: store.get_by_share_id(share_id))
    if page is None and lease is not None:
        page = await _show_page_store_call(lambda store: store.get(lease.page_id))
        if page is not None:
            access = await _show_page_store_call(lambda store: store.get_access(page.session_id))
            if access is None or access.share_id != share_id:
                if markdown_requested:
                    return _show_page_markdown_error_response("session_unknown", 404)
                return _show_limited_not_found_response()
    if page is None:
        if markdown_requested:
            return _show_page_markdown_error_response("session_unknown", 404)
        return _show_page_not_found_response()
    if page.visibility == "limited":
        request._request.state.public_show_representation_varies_cookie = True
    system_entry_asset = _is_show_system_entry_asset(asset_path)
    limited_guest = (
        lease is not None
        and lease.page_id == page.session_id
        and page.visibility != "public"
    )
    if page.visibility == "offline":
        if markdown_requested:
            return _show_page_markdown_error_response("page_offline", 404)
        return _show_page_offline_response()
    runtime_path_denied = await _read_show_page(
        page.session_id, _is_show_page_runtime_denied_path, asset_path, on_timeout=True,
        session_id=page.session_id,
        confine_to_workspace=True,
    )
    if not runtime_path_denied:
        representation_candidate = representation_candidate and await _read_show_page(
            page.session_id, _show_page_markdown_target_is_document, page.session_id, asset_path,
        )
        if representation_candidate is None:
            if markdown_requested:
                return _show_page_markdown_error_response("session_unknown", 404)
            return _show_page_not_found_response()
        request._request.state.public_show_representation_varies = (
            representation_candidate
        )
        markdown_requested = markdown_requested and representation_candidate
    is_spa_navigation = markdown_requested or system_entry_asset or _is_show_page_spa_route_request(
        asset_path,
        request._request,
    )
    admission_navigation_method = request.method == "GET" or (
        markdown_requested and request.method == "HEAD"
    )
    if page.visibility != "public" and is_spa_navigation:
        editor_context = await asyncio.to_thread(_show_public_editor_context)
        if editor_context is not None:
            try:
                await _show_page_store_call(
                    lambda store: store.require_access(page.session_id, user_context=editor_context)
                )
            except ShowPageError:
                pass
            else:
                if markdown_requested:
                    editor_admitted = True
                else:
                    private_target = f"/show/{quote(page.session_id, safe='')}/"
                    if asset_path:
                        private_target += quote(asset_path.lstrip("/"), safe="/@:-._~")
                    query = urlsplit(request.full_path).query
                    if query:
                        private_target = f"{private_target}?{query}"
                    return redirect(private_target)
    if limited_guest:
        # A guest lease does not grant a grace period after access changes.
        # Already-rendered pages are not proactively closed, but every
        # subsequent request must match the current local access record.
        access = await _show_page_store_call(lambda store: store.get_access(page.session_id))
        lease_is_current = (
            access is not None
            and page.visibility == "limited"
            and access.access_mode == "limited"
            and access.share_id == share_id
            and _limited_show_access_grant_is_current(access, lease.grant)
        )
        if not lease_is_current:
            current_limited_binding = (
                access is not None
                and page.visibility == "limited"
                and access.access_mode == "limited"
                and access.share_id == share_id
            )
            if current_limited_binding:
                authenticated_context = await asyncio.to_thread(
                    _show_public_authenticated_context,
                    config,
                )
                if (
                    authenticated_context is not None
                    and admission_navigation_method
                    and is_spa_navigation
                    and (markdown_requested or _wants_page(request._request))
                ):
                    if not _show_limited_viewer_is_allowed(
                        authenticated_context,
                        access,
                    ):
                        if markdown_requested:
                            return _show_page_markdown_error_response("forbidden", 403)
                        return _show_page_access_denied_response(
                            include_back_link=True
                        )
                    # The current identity may be allowed again, but the
                    # old lease must not be treated as valid guest access.
                    limited_guest = False
                    limited_authenticated = markdown_requested
                else:
                    if markdown_requested:
                        return _show_page_markdown_error_response("session_unknown", 404)
                    return _show_limited_not_found_response()
            else:
                if markdown_requested:
                    return _show_page_markdown_error_response("session_unknown", 404)
                return _show_limited_not_found_response()
    if page.visibility == "limited":
        if not limited_guest and not editor_admitted and not limited_authenticated:
            if not admission_navigation_method or not is_spa_navigation:
                if markdown_requested:
                    return _show_page_markdown_error_response("session_unknown", 404)
                return _show_page_not_found_response()
            authenticated_context = await asyncio.to_thread(
                _show_public_authenticated_context,
                config,
            )
            if authenticated_context is not None:
                access = await _show_page_store_call(lambda store: store.get_access(page.session_id))
                if not _show_limited_viewer_is_allowed(
                    authenticated_context,
                    access,
                ):
                    if markdown_requested:
                        return _show_page_markdown_error_response("forbidden", 403)
                    return _show_page_access_denied_response(
                        include_back_link=True
                    )
                if markdown_requested:
                    limited_authenticated = True
            elif markdown_requested:
                return _show_page_markdown_error_response("authentication_required", 401)
            if not limited_authenticated:
                if config is None:
                    return _show_identity_error_response("identity_unavailable", 503)
                return_target = request.full_path if request.query_string else request.path
                callback_origin = _current_origin()
                try:
                    authorization_url = await asyncio.to_thread(
                        show_identity.begin_show_identity_authorization,
                        config,
                        callback_origin=callback_origin,
                        share_id=share_id,
                        return_target=return_target,
                    )
                except show_identity.ShowIdentityError:
                    return _show_identity_error_response("identity_unavailable", 503)
                response = redirect(authorization_url)
                response.headers["Cache-Control"] = "private, no-store"
                response.headers["Referrer-Policy"] = "no-referrer"
                return response
    if not limited_guest and not editor_admitted and not limited_authenticated and page.visibility != "public":
        if markdown_requested:
            return _show_page_markdown_error_response("session_unknown", 404)
        return _show_page_not_found_response()
    if system_entry_asset:
        response = await _show_system_entry_response(
            page,
            asset_path,
            base_path=f"/p/{quote(share_id, safe='')}/",
            language=_request_ui_language(),
        )
        return _with_limited_show_policy(response) if limited_guest else response
    if runtime_path_denied:
        if markdown_requested:
            return _show_page_markdown_error_response("session_unknown", 404)
        return _show_page_not_found_response()
    if markdown_requested:
        return await _show_page_markdown_runtime_response(
            page.session_id,
            asset_path,
            request._request,
            external_prefix=f"/p/{quote(share_id, safe='')}",
        )
    if asset_path.strip("/") == "__show/me":
        if request.method not in {"GET", "HEAD"}:
            return jsonify({"ok": False, "code": "method_not_allowed"}), 405
        author = None if limited_guest else await _show_public_request_author()
        can_annotate = _show_annotation_capability(
            author=author,
            page=page,
            public_share_id=share_id,
            context=await asyncio.to_thread(_show_public_editor_context),
        ) if not limited_guest else False
        response = _show_me_response(
            author,
            can_annotate=can_annotate,
            write_token=(
                show_public_event_write_token(share_id, page.session_id) if can_annotate else None
            ),
        )
        return _with_limited_show_policy(response) if limited_guest else response
    if asset_path.strip("/").startswith("__show/media/"):
        if limited_guest:
            return _show_page_file_not_found_response()
        if request.method not in {"GET", "HEAD"}:
            return jsonify({"ok": False, "code": "method_not_allowed"}), 405
        token = asset_path.strip("/").removeprefix("__show/media/")
        if not token or "/" in token:
            return _show_page_file_not_found_response()
        return await _registered_media_response(
            token,
            expected_session_id=page.session_id,
            expected_source="show_annotation",
            public_show_page=True,
        )
    if asset_path.strip("/") in {"__show/events", "__events"}:
        if limited_guest:
            return _show_page_file_not_found_response()
        if request.method == "GET":
            return await _show_events_response(
                page.session_id,
                public=True,
                public_share_id=share_id,
            )
        if request.method != "POST":
            return jsonify({"ok": False, "code": "method_not_allowed"}), 405
        # One resolution for the whole write: the admission decision below,
        # the display author, and the authority the event is stored under all
        # come from this object, so they cannot describe different people.
        write_context = await asyncio.to_thread(_show_public_editor_context)
        author = _show_public_author_from_context(write_context)
        if author is None:
            return jsonify({"ok": False, "code": "public_show_events_login_required"}), 403
        can_annotate = _show_annotation_capability(
            author=author,
            page=page,
            public_share_id=share_id,
            context=write_context,
        )
        if not can_annotate:
            return jsonify({"ok": False, "code": "public_show_events_forbidden"}), 403
        if not _public_show_referer_matches(share_id):
            return jsonify({"ok": False, "code": "public_show_events_origin_mismatch"}), 403
        if not _public_show_event_write_authorized(share_id, page.session_id):
            return jsonify({"ok": False, "code": "show_event_write_forbidden"}), 403
        payload = _sanitize_public_show_event_payload(_show_events_payload_from_request())
        event_type = str(payload.get("type") or "").strip()
        if event_type not in HUMAN_EVENT_TYPES and event_type != "assistant.mark.resolved":
            return _unsupported_show_event_type_response()
        return await _show_event_response_from_payload(
            page.session_id,
            payload,
            author=author,
            public=True,
            public_share_id=share_id,
            allow_dispatch=can_annotate,
            authorization_context=write_context,
        )
    if request.method in {"GET", "HEAD"}:
        if shim_response := _show_runtime_public_client_shim_response(asset_path):
            return shim_response
        if limited_guest and _is_show_annotation_asset(asset_path):
            return _show_page_file_not_found_response()
    page_dir = await _prepare_show_page(page.session_id)
    if page_dir is None:
        return _show_page_not_found_response()
    response = None
    if request.method in {"GET", "HEAD"} or _is_show_api_asset(asset_path):
        from core.show_runtime import (
            ShowRuntimeRequestTimeoutError,
            ShowRuntimeUnavailableError,
        )

        try:
            starlette_request = request._request
            show_authenticated = False
            if not limited_guest:
                show_authenticated = await _show_public_request_author() is not None
            response = await _show_page_runtime_response(
                page.session_id,
                asset_path,
                starlette_request,
                external_prefix=f"/p/{quote(share_id, safe='')}",
                inject_show_config=request.method == "GET" and not _is_show_api_asset(asset_path),
                show_authenticated=show_authenticated,
                runtime_retry_authorized=False,
                show_config_session_id=share_id,
                include_annotation_bootstrap=not limited_guest,
            )
        except (ShowRuntimeUnavailableError, ShowRuntimeRequestTimeoutError) as exc:
            if isinstance(exc, ShowRuntimeRequestTimeoutError):
                return _show_page_runtime_error_response(asset_path, exc)
            reason, failure_class, recovery_action = _show_page_runtime_failure_evidence(exc)
            if _is_show_api_asset(asset_path) or _is_show_annotation_asset(asset_path):
                return _show_page_runtime_error_response(asset_path, exc)
            response = await _show_page_runtime_failure_response(
                page_dir,
                page.session_id,
                asset_path,
                request._request,
                reason=reason,
                failure_class=failure_class,
                recovery_action=recovery_action,
                retry_authorized=False,
            )
            _log_show_runtime_unavailable(reason, public=True, fallback=response is not None)
    if response is None:
        response = await _show_page_static_response(page_dir, asset_path)
    if limited_guest:
        return _with_limited_show_policy(response)
    if request.method in {"GET", "HEAD"}:
        if _is_show_runtime_immutable_asset_path(asset_path):
            return response
        return _with_show_page_headers(response, page.session_id, clear_write_cookie=True)
    return response


def _ui_static_file_response(
    resolved_path: Path,
    *,
    content_type: str,
    cache_control: str,
    allowed_sidecar_root: Path | None = None,
) -> Response:
    return ui_static_compression.build_static_file_response(
        resolved_path,
        content_type=content_type,
        cache_control=cache_control,
        method=request.method,
        accept_encoding=request.headers.get("accept-encoding"),
        if_none_match=request.headers.get("if-none-match"),
        range_header=request.headers.get("range"),
        allowed_sidecar_root=allowed_sidecar_root,
    )


def _mark_workbench_document(response: Response) -> Response:
    # Stamp the actual index response, not merely its request. If middleware
    # substitutes another document before send, it cannot inherit admission.
    if request.method == 'GET':
        stamp = secrets.token_hex(16)
        request._request.scope['avibe.workbench_document']['stamp'] = stamp
        response.headers['X-Avibe-Workbench'] = stamp
    return response


@app.route("/", defaults={"path": ""}, methods=["GET", "HEAD"])
@app.route("/<path:path>", methods=["GET", "HEAD"])
def serve_static(path):
    """Serve static files from ui/dist, with SPA fallback to index.html."""
    # Unknown API paths are not client-side navigation routes.
    if path == "api" or path.startswith("api/"):
        return jsonify({"error": "not_found"}), 404
    # Precompressed Brotli sidecars are served only via Accept-Encoding negotiation.
    if path.rstrip("/").lower().endswith(".br"):
        return jsonify({"error": "not_found"}), 404
    ui_dist = get_ui_dist_path()
    ui_dist_resolved = ui_dist.resolve()
    assets_root = (ui_dist_resolved / "assets").resolve()
    index_resolved = ui_dist_resolved / "index.html"

    if path.startswith("assets/"):
        file_path = ui_dist / path
    elif not path or path == "index.html":
        file_path = ui_dist / "index.html"
    else:
        file_path = ui_dist / path

    resolved_path = file_path.resolve()

    # Security check: ensure path is within ui_dist
    if ui_dist_resolved not in resolved_path.parents and resolved_path != ui_dist_resolved:
        return jsonify({"error": "not_found"}), 404

    is_archived_asset = False
    if not (resolved_path.exists() and resolved_path.is_file()) and path.startswith("assets/"):
        # A page loaded before an upgrade still requests its own build's chunks.
        archived_path = ui_asset_archive.find_archived_asset(path.removeprefix("assets/"))
        if archived_path is not None:
            resolved_path = archived_path
            is_archived_asset = True

    if resolved_path.exists() and resolved_path.is_file():
        if resolved_path.name.lower().endswith(".br"):
            return jsonify({"error": "not_found"}), 404
        is_index_document = (not is_archived_asset) and resolved_path == index_resolved
        is_current_asset = (
            (not is_archived_asset)
            and resolved_path != assets_root
            and resolved_path.is_relative_to(assets_root)
        )
        allowed_sidecar_root: Path | None = None
        if is_current_asset:
            allowed_sidecar_root = assets_root
        elif is_archived_asset:
            allowed_sidecar_root = ui_asset_archive.archived_files_dir()

        mime_type, _ = mimetypes.guess_type(str(resolved_path))
        if is_index_document:
            cache_control = "no-store, private"
            ui_asset_archive.record_served_build(ui_dist)
        elif is_current_asset or is_archived_asset:
            cache_control = "public, max-age=31536000, immutable"
        else:
            cache_control = "public, max-age=3600"
        response = _ui_static_file_response(
            resolved_path,
            content_type=mime_type or "application/octet-stream",
            cache_control=cache_control,
            allowed_sidecar_root=allowed_sidecar_root,
        )
        if device_channel_release.SHIPS_V1 and path in {'', 'index.html'} and is_index_document:
            return _mark_workbench_document(response)
        return response

    # SPA fallback: serve index.html for routes without file extension
    if "." not in path:
        index_path = ui_dist / "index.html"
        if index_path.exists():
            if request.args.get("from") == "notification":
                # The platform opened a tapped notification's own URL
                # (push-sw.js ``navigate``). Ids and paths only.
                logger.info(
                    "web push: notification opened %r msg=%r",
                    f"/{path}"[:200],
                    (request.args.get("msg") or "")[:80],
                )
            ui_asset_archive.record_served_build(ui_dist)
            index_resolved = index_path.resolve()
            response = _ui_static_file_response(
                index_resolved,
                content_type='text/html',
                cache_control='no-store, private',
                allowed_sidecar_root=None,
            )
            if (device_channel_release.SHIPS_V1 and not _is_show_page_response_path('/' + path) and path != 'assets' and not path.startswith('assets/')
                    and index_resolved == ui_dist_resolved / 'index.html'):
                return _mark_workbench_document(response)
            return response

    return jsonify({"error": "not_found"}), 404


# =============================================================================
# Server Entry Point
# =============================================================================


def _reconcile_remote_access_for_ui_start(config: V2Config | None) -> None:
    if config is None:
        return
    try:
        from vibe import remote_access

        result = remote_access.restore_connector()
        if isinstance(result, dict) and result.get("ok") is False:
            logger.warning("Remote access reconcile after UI start failed: %s", result.get("error"))
    except Exception:
        logger.warning("Failed to reconcile remote access after UI start", exc_info=True)


# --- Realtime inbox bridge --------------------------------------------------
# Relays the controller's cross-process inbox events into the local SSE broker
# (see vibe/inbox_bridge.py). One task per UI-server process, owned by the ASGI
# lifecycle so it starts after the loop is alive and is cancelled cleanly on
# shutdown/reload instead of leaking a pending task.

_inbox_bridge_task: "asyncio.Task | None" = None
_startup_dependency_reconcile_task: "asyncio.Task | None" = None
_terminal_service: TerminalService | None = None
_direct_lifecycle: Any | None = None


async def _start_direct_lifecycle() -> None:
    global _direct_lifecycle
    from vibe.direct_lifecycle import DirectAccessLifecycle, register_active_lifecycle

    if _direct_lifecycle is None:
        _request_counters.reset()
        try:
            lifecycle = DirectAccessLifecycle(app)
            await lifecycle.start()
            _direct_lifecycle = lifecycle
            register_active_lifecycle(lifecycle)
        except Exception:
            # Optional direct access never prevents the ordinary Web UI/tunnel.
            logger.warning("Direct access lifecycle startup failed")


async def _stop_direct_lifecycle() -> None:
    global _direct_lifecycle
    lifecycle, _direct_lifecycle = _direct_lifecycle, None
    if lifecycle is not None:
        await lifecycle.stop()


async def _start_inbox_bridge() -> None:
    global _inbox_bridge_task
    from vibe.inbox_bridge import run_inbox_bridge

    if _inbox_bridge_task is None or _inbox_bridge_task.done():
        _inbox_bridge_task = asyncio.create_task(run_inbox_bridge(), name="inbox-events-bridge")


async def _stop_inbox_bridge() -> None:
    global _inbox_bridge_task
    task, _inbox_bridge_task = _inbox_bridge_task, None
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug("inbox bridge shutdown raised", exc_info=True)


_account_signout_task: asyncio.Task | None = None


async def _start_account_signout_worker():
    from vibe.account_signout_worker import serve
    global _account_signout_task
    if _account_signout_task is None or _account_signout_task.done():
        _account_signout_task = asyncio.create_task(serve(_load_remote_access_config), name='account-session-sign-out')


async def _stop_account_signout_worker():
    global _account_signout_task
    task, _account_signout_task = _account_signout_task, None
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _start_mail_ring() -> None:
    if app.mail_ring is None:
        ring = MailRing()
        ring.start()
        app.mail_ring = ring


async def _stop_mail_ring() -> None:
    ring, app.mail_ring = app.mail_ring, None
    if ring is not None:
        ring.stop()


# On a fresh install the service makes the database. An engine opened before would take it for missing for good.
_reaction_teller = ReactionTeller(lambda: _projects_engine() if paths.get_sqlite_state_path().exists() else None)
app.add_event_handler("startup", _reaction_teller.start)
app.add_event_handler("shutdown", _reaction_teller.stop)
app.add_event_handler("startup", _start_mail_ring)
app.add_event_handler("shutdown", _stop_mail_ring)
app.add_event_handler('startup', _start_account_signout_worker)
app.add_event_handler('shutdown', _stop_account_signout_worker)
app.add_event_handler("startup", _start_direct_lifecycle)
app.add_event_handler("shutdown", _stop_direct_lifecycle)
app.add_event_handler("startup", _start_inbox_bridge)
app.add_event_handler("shutdown", _stop_inbox_bridge)


def get_terminal_service() -> TerminalService:
    global _terminal_service
    if _terminal_service is None:
        _terminal_service = TerminalService(
            idle_timeout_seconds=_env_int(TERMINAL_IDLE_TIMEOUT_ENV, 3600),
            max_sessions=_env_int(TERMINAL_MAX_SESSIONS_ENV, 8),
        )
    return _terminal_service


async def _start_terminal_service() -> None:
    if _terminal_enabled():
        get_terminal_service().start_reaper()


async def _stop_terminal_service() -> None:
    global _terminal_service
    service, _terminal_service = _terminal_service, None
    if service is not None:
        await service.shutdown()


app.add_event_handler("startup", _start_terminal_service)
app.add_event_handler("shutdown", _stop_terminal_service)


async def _wait_for_ui_host_ready() -> None:
    """Do not mutate managed dependencies until Uvicorn accepts traffic."""

    from vibe import runtime

    while _server is None or not bool(getattr(_server, "started", False)):
        await asyncio.sleep(0.05)
    while await asyncio.to_thread(runtime.database_migration_in_progress):
        await asyncio.sleep(1)


async def _reconcile_startup_dependencies_task(*, warm_feeds: bool = False) -> None:
    start = time.monotonic()
    try:
        await _wait_for_ui_host_ready()
        from vibe import api

        if warm_feeds:
            from vibe.upgrade import warm_version_feeds

            warm_version_feeds()
        result = await asyncio.to_thread(api.reconcile_startup_dependencies)
        show_runtime = result.get("show_runtime") if isinstance(result.get("show_runtime"), dict) else {}
        policy = show_runtime.get("policy") if isinstance(show_runtime.get("policy"), dict) else {}
        install = show_runtime.get("install") if isinstance(show_runtime.get("install"), dict) else {}
        if policy.get("state") == "allowed" and install.get("state") == "installed":
            from core.show_runtime import (
                ShowRuntimeContext,
                prewarm_show_page_session,
                prewarm_show_runtime,
            )

            prewarm = await prewarm_show_runtime()
            show_runtime["prewarmed"] = prewarm.available
            if not prewarm.available:
                show_runtime["reason"] = prewarm.reason or show_runtime.get("reason")
                result["ok"] = False
            else:
                targets = await asyncio.to_thread(api.startup_show_page_prewarm_targets)
                page_results = []
                for page in targets.get("pages") or []:
                    session_id = str(page.get("session_id") or "")
                    if not session_id:
                        continue
                    try:
                        context = ShowRuntimeContext(page.get("context"))
                    except (TypeError, ValueError):
                        page_results.append(
                            {
                                "session_id": session_id,
                                "ok": False,
                                "reason": "invalid_show_runtime_context",
                            }
                        )
                        continue
                    session_prewarm = await prewarm_show_page_session(
                        session_id,
                        context=context,
                    )
                    page_results.append(
                        {
                            "session_id": session_id,
                            "ok": session_prewarm.available,
                            "reason": session_prewarm.reason,
                        }
                    )
                show_runtime["session_prewarm"] = {
                    "limit": targets.get("limit"),
                    "count": len(page_results),
                    "ok": sum(1 for item in page_results if item.get("ok")),
                    "failed": sum(1 for item in page_results if not item.get("ok")),
                }
        duration_ms = int((time.monotonic() - start) * 1000)
        if result.get("skipped"):
            logger.info(
                "Startup dependency reconcile skipped in %sms: %s",
                duration_ms,
                result.get("reason") or "skipped",
            )
        elif result.get("ok"):
            logger.info("Startup dependencies reconciled in %sms", duration_ms)
        else:
            askill = result.get("askill") if isinstance(result.get("askill"), dict) else {}
            model_hub_engine = (
                result.get("model_hub_engine")
                if isinstance(result.get("model_hub_engine"), dict)
                else {}
            )
            logger.warning(
                "Startup dependency reconcile completed with issues in %sms: "
                "askill=%s model_hub_engine=%s show_runtime=%s",
                duration_ms,
                askill.get("message") or askill.get("status") or askill.get("ok"),
                model_hub_engine.get("message")
                or model_hub_engine.get("reason")
                or model_hub_engine.get("status")
                or model_hub_engine.get("ok"),
                show_runtime.get("reason") or show_runtime.get("status") or show_runtime.get("ok"),
            )
    except Exception:
        duration_ms = int((time.monotonic() - start) * 1000)
        logger.warning("Startup dependency reconcile raised after %sms", duration_ms, exc_info=True)


async def _start_startup_dependency_reconcile() -> None:
    global _startup_dependency_reconcile_task
    if _startup_dependency_reconcile_task is None or _startup_dependency_reconcile_task.done():
        _startup_dependency_reconcile_task = asyncio.create_task(
            # Only the serving runtime should initiate remote update discovery,
            # never a standalone ASGI client or dependency reconciliation.
            _reconcile_startup_dependencies_task(warm_feeds=_UI_RUNTIME_ACTIVE),
            name="startup-dependency-reconcile",
        )


async def _stop_startup_dependency_reconcile() -> None:
    global _startup_dependency_reconcile_task
    task, _startup_dependency_reconcile_task = _startup_dependency_reconcile_task, None
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug("startup dependency reconcile shutdown raised", exc_info=True)


app.add_event_handler("startup", sweep_orphan_show_runtime_servers_on_startup)
app.add_event_handler("startup", _start_startup_dependency_reconcile)
app.add_event_handler("shutdown", _stop_startup_dependency_reconcile)
app.add_event_handler("shutdown", stop_show_runtime_on_shutdown)


def drain_desktop_backend_installs_on_shutdown() -> None:
    """Stop the backend installer trees this UI started, so none outlives it."""

    from vibe.desktop_backends import drain_desktop_backend_installs

    try:
        drained = drain_desktop_backend_installs()
    except Exception:
        logger.error("Failed to drain desktop backend installs on shutdown", exc_info=True)
        return
    if not drained:
        logger.error("Desktop backend installer processes are still running at shutdown")


# A stop signal reaches handle_exit first; uvicorn then waits for open
# connections before running lifespan shutdown, and a managed stop escalates to
# SIGKILL well before a long-lived stream closes. Exits that set should_exit
# directly still pass through lifespan shutdown.
app.add_event_handler("shutdown", drain_desktop_backend_installs_on_shutdown)
app.add_event_handler("shutdown", drain_storage_slimming_on_shutdown)


def _create_ui_server(config):
    import uvicorn

    class _UIServer(uvicorn.Server):
        async def startup(self, sockets=None):
            started = time.monotonic()
            local_origin.install(self.config)
            await super().startup(sockets=sockets)
            logger.info(
                "UI startup phase=lifespan_and_listen duration_ms=%d started=%s",
                round((time.monotonic() - started) * 1000), self.started,
            )

        def handle_exit(self, sig, frame) -> None:
            from vibe.sse_broker import broker

            broker.close_all()
            super().handle_exit(sig, frame)
            drain_desktop_backend_installs_on_shutdown()
            drain_storage_slimming_on_shutdown()

    return _UIServer(config)


# cloudflared holds idle origin connections in a pool for up to
# --proxy-keepalive-timeout (default 1m30s) and reuses them for later requests.
# uvicorn's own default is 5s, so the origin closes connections the tunnel still
# considers reusable: a request handed to one while it is being torn down loses
# the race, cloudflared reports "connection reset by peer", and the browser sees
# a 502 even though the server is healthy. Outliving the upstream pool keeps
# idle teardown on the proxy side, where it cannot collide with a live request.
# The same reasoning covers any reverse proxy in front of the UI; nginx's
# keepalive_timeout default (75s) is also below this value.
_CLOUDFLARED_PROXY_KEEPALIVE_TIMEOUT_SECONDS = 90
_UI_KEEPALIVE_TIMEOUT_SECONDS = 120


def _bind_ui_socket(host: str, port: int, *, exclusive: bool = False) -> socket.socket:
    family = socket.AF_INET6 if host and ":" in host else socket.AF_INET
    sock = socket.socket(family)
    try:
        if exclusive and sys.platform == "win32":
            # Winsock SO_REUSEADDR can take over another process's listener.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.set_inheritable(True)
        return sock
    except OSError:
        sock.close()
        raise


def _bind_ui_sockets(host: str, port: int, *, exclusive: bool = False) -> list[socket.socket]:
    from vibe.desktop_runtime import ui_listener_hosts

    bind = functools.partial(_bind_ui_socket, exclusive=True) if exclusive else _bind_ui_socket
    sockets: list[socket.socket] = []
    try:
        for listener_host in ui_listener_hosts(host):
            sockets.append(bind(listener_host, port))
    except OSError:
        for sock in sockets:
            sock.close()
        raise
    return sockets


def run_ui_server(host: str, port: int) -> None:
    """Start the FastAPI UI server."""

    global _UI_RUNTIME_ACTIVE, _server
    import time
    import uvicorn
    from vibe import runtime

    entered = time.monotonic()
    bind_result_value = os.environ.pop(runtime._UI_BIND_RESULT_ENV, None)
    bind_result = Path(bind_result_value) if bind_result_value else None
    # Direct/container entry and reload must pass the same admission boundary
    # as start_ui, before config reconciliation or any serving/background work.
    runtime.register_ui_start()
    from vibe.device_cutover_handoff import publish_page_entry
    publish_page_entry()
    # A page that embeds many frames opens hundreds of files at once.
    from vibe.process_limits import raise_open_file_limit

    raise_open_file_limit()
    paths.ensure_data_dirs()
    config = None
    config_load_error = None
    try:
        from core.services import settings as settings_service

        config = settings_service.load_config()
    except FileNotFoundError:
        pass
    except Exception as exc:
        config_load_error = exc

    device_channel_release.configure_browser_channel_at_startup()
    _register_browser_routes(app)
    _configure_ui_logging(getattr(getattr(config, "runtime", None), "log_level", "INFO"))
    monitors_started = time.monotonic()
    try:
        if config_load_error is not None:
            logger.warning("Skipping UI startup reconciliation because config load failed: %s", config_load_error)
        if config is not None:
            try:
                _start_remote_monitors(config, startup=True)
            except Exception:
                logger.warning("Failed to start remote access status heartbeat", exc_info=True)
            _start_instance_address()
        elif config_load_error is None:
            # A fresh UI can precede its first config file. Link/Desktop may publish
            # from another process; policy workers must notice before any UI restart.
            from vibe import connection_runtime, remote_access
            connection_runtime.start()  # an external Link does not call the UI setup hook
            try:
                remote_access.start_tunnel_quality_monitor()  # also owns CLI connector requests
            except Exception:
                logger.warning("Failed to start the tunnel monitor", exc_info=True)
            remote_access.start_authorization_revision_polling()
            remote_access.start_resource_acl_sync_polling()
            # The pollers above forward address hints; without its worker a
            # pairing published later by another process would never have an
            # address change applied.
            _start_instance_address()
        bind_started = time.monotonic()
        print(f"UI Server running at http://{host}:{port}")

        # Retry binding in case of TIME_WAIT or port still held by old server during reload
        for attempt in range(10):
            bound_sockets: list[socket.socket] = []
            try:
                uvicorn_config = uvicorn.Config(
                    app,
                    host=host,
                    port=port,
                    log_config=None,
                    access_log=False,
                    # Position admission uses the TCP peer; Avibe interprets
                    # explicitly trusted forwarded origins itself.
                    proxy_headers=False,
                    loop="asyncio",
                    lifespan="on",
                    workers=1,
                    timeout_keep_alive=_UI_KEEPALIVE_TIMEOUT_SECONDS,
                )
                bound_sockets = _bind_ui_sockets(host, port, exclusive=bind_result is not None)
                if bind_result is not None:
                    # On some platforms bind alone doesn't exclude another
                    # socket with SO_REUSEADDR. Claim every listener first.
                    for bound_socket in bound_sockets:
                        bound_socket.listen(uvicorn_config.backlog)
                    bind_result.write_text("listening", encoding="ascii")
                    bind_result = None
                bound = time.monotonic()
                _server = _create_ui_server(uvicorn_config)
                # Reconcile remote_access in the background so cloudflared download/
                # connector start does not block /health and the rest of the UI
                # from coming up after restart/reload.
                threading.Thread(
                    target=_reconcile_remote_access_for_ui_start,
                    args=(config,),
                    daemon=True,
                    name="remote-access-reconcile-on-start",
                ).start()
                from storage.web_push_cutover import serving_listener
                with serving_listener(), serving_device_listener():
                    _UI_RUNTIME_ACTIVE = True
                    try:
                        with service_claim_binding.serving(_on_claim_bound):
                            logger.info(
                                "UI startup phase=pre_serve registration_config_ms=%d monitors_ms=%d bind_ms=%d listeners_ms=%d",
                                round((monitors_started - entered) * 1000), round((bind_started - monitors_started) * 1000),
                                round((bound - bind_started) * 1000), round((time.monotonic() - bound) * 1000),
                            )
                            _server.run(sockets=bound_sockets)
                    finally:
                        _UI_RUNTIME_ACTIVE = False
                break
            except OSError as e:
                for bound_socket in bound_sockets:
                    bound_socket.close()
                address_in_use = e.errno in (48, 98)  # Existing macOS/Linux bind retries.
                if bind_result is not None:
                    address_in_use |= e.errno == errno.EADDRINUSE
                    if sys.platform == "win32":
                        # An exclusive wildcard socket can make a specific
                        # bind fail with WSAEACCES rather than WSAEADDRINUSE.
                        winerror = getattr(e, "winerror", None) or e.errno
                        address_in_use |= winerror in (10013, 10048)
                if address_in_use and attempt < 9:
                    print(f"Port {port} in use, retrying in 1s... (attempt {attempt + 1})")
                    time.sleep(1)
                else:
                    if address_in_use and bind_result is not None:
                        bind_result.write_text("in_use", encoding="ascii")
                    raise
    finally:
        shutdown_service_logging()
