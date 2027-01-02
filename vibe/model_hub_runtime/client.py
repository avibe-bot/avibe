from __future__ import annotations

import asyncio
import errno
import http.client
import io
import json
import logging
import re
import socket
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import format_datetime, parsedate_to_datetime
from typing import Any, AsyncIterator, BinaryIO, Literal, Mapping, TypeVar, cast

import aiohttp
import ijson

from config.v2_config import normalize_model_hub_base_url
from core.handlers.model_hub.adapter import (
    CLAUDE_UNIFIED_RATE_LIMIT_HEADER_NAMES,
    DiscoveredModel,
    ENGINE_TRANSPORT_TIMEOUT_SECONDS,
    InvokeCancelledError,
    ProbeText,
    RawCallOutcome,
    RawOutcomeKind,
    RESPONSE_CORRELATION_HEADER_NAMES,
    UpstreamRejection,
    sanitize_response_correlation_ids,
)
from core.anthropic_thread_errors import THREAD_UNSUPPORTED, thread_error_fields
from core.handlers.model_hub.async_owner import run_owned_in_thread
from core.handlers.model_hub.classification import (
    UPSTREAM_DIAGNOSTIC_CODES,
    UPSTREAM_MACHINE_ERROR_CODES,
    UPSTREAM_POLICY_CODES,
)
from core.handlers.model_hub.events import bounded_diagnostic_detail
from core.handlers.model_hub.hosted_images import IMAGE_RESPONSE_MAX_BYTES
from core.handlers.model_hub.json_wire import (
    JSONEvent,
    JSONPath,
    JSONScope,
    project_json_reader,
)
from core.handlers.model_hub.request import FORWARDED_CALLER_HEADERS, OPENCODE_SESSION_CALLER_HEADER
from core.os_errors import local_os_errno
from core.handlers.model_hub.stream_wire import (
    GOOGLE_ERROR_STATUS_MACHINE_CODES,
    ErrorEnvelopePath,
    ProtocolObservation,
    ProtocolSSEState,
    ProtocolUsageReport,
    ServedTier,
    observe_buffered_protocol_response,
)
from vibe.model_hub_runtime.api_key_vendors import (
    anthropic_api_key_header,
    anthropic_api_root,
    google_api_base_url,
    is_opencode_go_endpoint,
    official_api_key_base_url,
    official_api_key_base_urls,
    validate_api_key_auth_scheme,
)
from vibe.model_hub_runtime.probe_large import diagnostic_input
from vibe.model_hub_runtime.probe_body import display_body
from vibe.model_hub_runtime.probe_text import project_probe_text
from vibe.model_hub_runtime.state import SourceRecord


_STREAM_CHUNK_BYTES = 64 * 1024
# The engine answers a failed upstream connection itself, before any upstream
# response, with exactly its own generic envelope and Go's transport error text.
# That is a network fact, not an upstream server verdict.
_ENGINE_TRANSPORT_FAILURE = re.compile(
    r"\b(?:dial|read|write) (?:tcp|udp)\b|i/o timeout|connection reset by peer|"
    r"connection refused|broken pipe|\bunexpected EOF\b|: EOF$|TLS handshake timeout|"
    r"Client\.Timeout exceeded|context deadline exceeded|timeout awaiting response headers|"
    r"http2: (?:client connection lost|server sent GOAWAY)|server closed idle connection|"
    r"no such host|network is unreachable|proxyconnect|x509: certificate signed by unknown authority"
)
# Inside a stream the upstream had accepted, the engine names the loss in its generic class and in Go's words. The frame
# is not retained there, so class, code and the whole message are the evidence. These are all the messages seen; a
# GOAWAY with any other code may be the provider slowing us down.
_ENGINE_STREAM_CLASSES = frozenset({(("api_error",), ()), (("server_error",), ("internal_server_error",))})
_ENGINE_STREAM_LOST = re.compile(
    r"unexpected EOF|http2: client connection lost|"
    r"stream error: stream ID \d+; INTERNAL_ERROR; received from peer|"
    r"http2: server sent GOAWAY and closed the connection; LastStreamID=\d+, ErrCode=NO_ERROR, debug=\"\"|"
    r"read tcp \S+->\S+: read: (?:connection reset by peer|operation timed out|connection timed out)|"
    r"upstream stream closed before any chunk carried finish_reason"
)
# For a Responses stream that closed before its terminal, and for an upstream 408, the engine has a code of its own,
# always beside the type ``server_error``. It is read here only: no diagnostic code that is kept or shown.
_DROPPED_STREAM_CODE = "request_timeout"
# This threshold only selects memory or a temporary file; it never rejects or
# truncates upstream response bytes.
_PRELUDE_MEMORY_BYTES = 256 * 1024
# A buffered answer is spooled whole before it is read. An image answer, served or refused, is bounded while it
# downloads, so a relay that never stops cannot fill the disk before the image call rejects it
# (vibey-hosted-tools.md §7.4).
_BUFFERED_RESPONSE_MAX_BYTES: Mapping[str, int] = {
    "openai_images": IMAGE_RESPONSE_MAX_BYTES, "google_images": IMAGE_RESPONSE_MAX_BYTES,
}
# The machine code of an answer cut at that bound; L1's own, never an upstream's.
RESPONSE_TOO_LARGE = "response_too_large"
# Only a complete registry can be negative evidence; an oversized one is unknown.
_REGISTERED_MODEL_LIST_MAX_BYTES = 4 * 1024 * 1024
# Startup-only grace window for CLIProxyAPI's async route registration after
# reporting ready. Bounded from EngineConnection.ready_at so steady-state
# misses never wait or retry.
MODEL_HUB_STARTUP_ROUTE_GRACE_SECONDS = 5.0
_STARTUP_ROUTE_POLL_INTERVAL_SECONDS = 0.05
# So long after its start a model the engine does not know is taken for one it has not registered yet.
_STILL_STARTING_SECONDS = 600.0
_ERROR_OBSERVATION_BYTES = 256 * 1024
# Projecting a response body that has already arrived is local work. It has
# its own budget so the client's connection budget never limits it.
_LOCAL_PROJECTION_TIMEOUT_SECONDS = ENGINE_TRANSPORT_TIMEOUT_SECONDS
# A streamed response that sends the gateway no byte for this long is stalled.
# The engine sets no timeout once its upstream is connected, so the gateway,
# its downstream client, bounds it. The 120 s bound only covers pairs whose
# untranslated streams were measured to keep sending in every phase.
# Anthropic sends a ping every 10 s, even while a relay buffers a tool
# call's input, and OpenAI's Responses events never paused for more than 36 s,
# including before the first event of a cold 250K-token prompt. The engine
# holds SSE comments and its translators drop heartbeats, so an xAI tool call
# or a translated stream can be silent for minutes while healthy
# (docs/plans/model-hub-inference-deadlines.md, "Stream idle bound").
_STREAM_IDLE_TIMEOUT_SECONDS = 120.0
_STREAM_IDLE_BOUNDED_SOURCES = frozenset({("anthropic", "anthropic"), ("openai", "openai_responses")})
# One provisional pre-body deadline across Vibey routes. Only a previously
# cut Source/model gets the full caller bound on ordinary re-entry.
_VIBEY_FIRST_BYTE_SECONDS = 300.0
# A Google subscription hop with another runnable Source of the same model
# behind it may be cut sooner; the last Source, retries, relays and everything
# after the first byte keep the existing bounds.
_VIBEY_FALLBACK_FIRST_BYTE_SECONDS = 150.0
# Across 1,737 successful Vibey Gemini streams (2026-12-15 19:53 to 12-16 10:20 UTC+8),
# even the longest whole request was ~240 s, an upper bound on silence. Leave
# headroom: transcoding can drop heartbeats during healthy long thinking.
_VIBEY_GEMINI_OUTPUT_IDLE_SECONDS = 300.0
_OFFICIAL_BASE_URLS = official_api_key_base_urls()
logger = logging.getLogger(__name__)
_ProjectedJSON = TypeVar("_ProjectedJSON")
_IOResult = TypeVar("_IOResult")

_ENGINE_HEADER_VALUE_MAX_LENGTH = 128
_RETRY_AFTER_MS_MAX = 365 * 24 * 60 * 60 * 1000
_CLAUDE_RATE_LIMIT_STATUS_VALUES = frozenset({"allowed", "allowed_warning", "rejected"})
_CLAUDE_RATE_LIMIT_STATUS_HEADERS = frozenset({
    "anthropic-ratelimit-unified-status",
    "anthropic-ratelimit-unified-5h-status",
    "anthropic-ratelimit-unified-7d-status",
    "anthropic-ratelimit-unified-7d_oi-status",
    "anthropic-ratelimit-unified-overage-status",
})
_CLAUDE_RATE_LIMIT_RESET_HEADERS = frozenset({
    "anthropic-ratelimit-unified-5h-reset",
    "anthropic-ratelimit-unified-7d-reset",
    "anthropic-ratelimit-unified-7d_oi-reset",
    "anthropic-ratelimit-unified-reset",
    "anthropic-ratelimit-unified-overage-reset",
})
_CLAUDE_RATE_LIMIT_UTILIZATION_HEADERS = frozenset({
    "anthropic-ratelimit-unified-5h-utilization",
    "anthropic-ratelimit-unified-7d-utilization",
})

# The engine forwards an upstream's response headers (``passthrough-headers``),
# minus hop-by-hop ones, and on errors it filters nothing. Avibe reads only these
# allowlisted names and builds every gateway response from its own headers, so no
# other upstream header (``set-cookie``, organization ids, rate-limit details)
# reaches Vibey, the Web UI or a gateway client. Correlation values are projected
# again by ``sanitize_response_correlation_ids`` before they cross the outcome
# boundary.
ENGINE_RESPONSE_HEADER_ALLOW_LIST: frozenset[str] = frozenset(
    {
        "retry-after",
        "retry-after-ms",
        *RESPONSE_CORRELATION_HEADER_NAMES,
        *CLAUDE_UNIFIED_RATE_LIMIT_HEADER_NAMES,
    }
)


def _allowed_engine_header(headers: Mapping[str, str], name: str) -> str | None:
    """Read one exact allowlisted engine header case-insensitively."""

    normalized_name = name.lower()
    if normalized_name not in ENGINE_RESPONSE_HEADER_ALLOW_LIST:
        return None
    for header_name, value in headers.items():
        if isinstance(header_name, str) and header_name.lower() == normalized_name:
            return value if isinstance(value, str) else None
    return None


def _bounded_ascii_header_value(value: object) -> str | None:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > _ENGINE_HEADER_VALUE_MAX_LENGTH
        or not value.isascii()
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)
    ):
        return None
    return value.strip() or None


def _retry_after_ms_value(headers: Mapping[str, str]) -> int | None:
    raw = _bounded_ascii_header_value(_allowed_engine_header(headers, "Retry-After-Ms"))
    if raw is None or not raw.isdecimal():
        return None
    try:
        milliseconds = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return milliseconds if milliseconds <= _RETRY_AFTER_MS_MAX else None


def _normalize_claude_rate_limit_header(name: str, value: object) -> str | None:
    normalized = _bounded_ascii_header_value(value)
    if normalized is None:
        return None
    if name in _CLAUDE_RATE_LIMIT_STATUS_HEADERS:
        normalized = normalized.lower()
        return normalized if normalized in _CLAUDE_RATE_LIMIT_STATUS_VALUES else None
    if name in _CLAUDE_RATE_LIMIT_RESET_HEADERS:
        try:
            numeric = Decimal(normalized)
            if numeric.is_finite() and numeric > 0:
                return normalized
        except (ArithmeticError, ValueError):
            pass
        try:
            parsed = datetime.fromisoformat(normalized.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return normalized
        except ValueError:
            pass
        try:
            parsed = parsedate_to_datetime(normalized)
            if parsed.tzinfo is not None:
                return normalized
        except (TypeError, ValueError, IndexError, OverflowError):
            pass
        return None
    if name in _CLAUDE_RATE_LIMIT_UTILIZATION_HEADERS:
        try:
            numeric = Decimal(normalized)
        except (ArithmeticError, ValueError):
            return None
        return normalized if numeric.is_finite() and numeric >= 0 else None
    return normalized


def _allowed_claude_rate_limit_headers(
    headers: Mapping[str, str],
) -> tuple[tuple[str, str], ...]:
    """Project only validated, exact Claude unified rate-limit fields."""

    retained: dict[str, str] = {}
    for raw_name, raw_value in headers.items():
        if not isinstance(raw_name, str):
            continue
        name = raw_name.lower()
        if name not in CLAUDE_UNIFIED_RATE_LIMIT_HEADER_NAMES or name in retained:
            continue
        value = _normalize_claude_rate_limit_header(name, raw_value)
        if value is not None:
            retained[name] = value
    return tuple(sorted(retained.items()))


def upstream_api_url(root: str, path: str, protocol: str | None = None) -> str:
    """Resolve a standard v1 endpoint from either an origin or an API root.

    An Anthropic root is the one the engine calls (``anthropic_api_root``):
    the endpoint keeps its ``/v1``, so a probe reaches the URL every later
    call through the engine does.
    """

    if protocol == "anthropic":
        resolved = normalize_model_hub_base_url(anthropic_api_root(root), append_path=path)
        assert resolved is not None
        return resolved
    normalized = normalize_model_hub_base_url(root)
    assert normalized is not None
    root_path = urllib.parse.urlsplit(normalized).path.rstrip("/")
    append_path = path if not root_path else path.removeprefix("/v1")
    resolved = normalize_model_hub_base_url(normalized, append_path=append_path)
    assert resolved is not None
    return resolved


class EngineClientError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_type: str | None = None,
        error_code: str | None = None,
        error_candidates: tuple[str, ...] = (),
        os_errno: int | None = None,
        upstream_detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.upstream_detail = upstream_detail
        self.status_code = status_code
        self.error_type = error_type
        self.error_code = error_code
        self.error_candidates = error_candidates
        self.os_errno = os_errno


class _StreamPrelude:
    """Per-invocation byte owner that spills pre-output data out of memory."""

    def __init__(
        self,
        *,
        memory_limit: int | None = None,
    ) -> None:
        self._memory_limit = _PRELUDE_MEMORY_BYTES if memory_limit is None else memory_limit
        self._memory = bytearray()
        self._file: BinaryIO | None = None
        self._stored_bytes = 0
        self._closed = False

    @property
    def in_memory_bytes(self) -> int:
        return len(self._memory)

    @property
    def spilled(self) -> bool:
        return self._file is not None

    @property
    def stored_bytes(self) -> int:
        return self._stored_bytes

    @property
    def closed(self) -> bool:
        return self._closed

    def write(self, data: bytes) -> None:
        if self._closed:
            raise RuntimeError("stream prelude is closed")
        if self._file is None and len(self._memory) + len(data) <= self._memory_limit:
            self._memory.extend(data)
            self._stored_bytes += len(data)
            return
        if self._file is None:
            self._file = tempfile.TemporaryFile()
            self._file.write(self._memory)
            self._memory.clear()
        self._file.write(data)
        self._stored_bytes += len(data)

    async def write_async(self, data: bytes) -> None:
        if self._file is None and len(self._memory) + len(data) <= self._memory_limit:
            self.write(data)
            return
        await run_owned_in_thread(self.write, data)

    async def chunks(self) -> AsyncIterator[bytes]:
        if self._closed:
            return
        if self._file is None:
            if self._memory:
                yield bytes(self._memory)
            return
        await run_owned_in_thread(self._file.seek, 0)
        while chunk := await run_owned_in_thread(self._file.read, _STREAM_CHUNK_BYTES):
            yield chunk

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._memory.clear()
        if self._file is not None:
            self._file.close()
            self._file = None

    def reader(self) -> BinaryIO:
        """Return the body from its beginning without copying spilled bytes."""

        if self._closed:
            raise RuntimeError("stream prelude is closed")
        if self._file is None:
            return io.BytesIO(self._memory)
        self._file.seek(0)
        return self._file

    def prefix(self, limit: int) -> bytes:
        """Return bounded diagnostic bytes without changing response ownership."""

        if self._closed:
            return b""
        if self._file is None:
            return bytes(self._memory[:limit])
        self._file.seek(0)
        return self._file.read(limit)

    async def prefix_async(self, limit: int) -> bytes:
        if self._file is None:
            return self.prefix(limit)
        return await run_owned_in_thread(self.prefix, limit)


class _DeadlineReader:
    """Keep local response projection inside the request's absolute deadline."""

    def __init__(self, reader: BinaryIO, deadline: float) -> None:
        self._reader = reader
        self._deadline = deadline

    def _check_deadline(self) -> None:
        if time.monotonic() >= self._deadline:
            raise asyncio.TimeoutError("engine API response exceeded its request deadline")

    def read(self, size: int = -1) -> bytes:
        self._check_deadline()
        payload = self._reader.read(size)
        self._check_deadline()
        return payload

    def readinto(self, buffer: bytearray) -> int | None:
        self._check_deadline()
        readinto = getattr(self._reader, "readinto", None)
        if readinto is None:
            payload = self._reader.read(len(buffer))
            count = len(payload)
            buffer[:count] = payload
        else:
            count = readinto(buffer)
        self._check_deadline()
        return count

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._reader.seek(offset, whence)

    def tell(self) -> int:
        return self._reader.tell()

    def readable(self) -> bool:
        return self._reader.readable()

    def seekable(self) -> bool:
        return self._reader.seekable()


@dataclass(frozen=True)
class EngineConnection:
    base_url: str
    management_key: str = field(repr=False)
    gateway_token: str = field(repr=False)
    ready_at: float | None = None


@dataclass(frozen=True)
class EngineHealthFailure:
    path: str
    reason: Literal["timeout", "http_error", "invalid_response", "unavailable"]
    elapsed_seconds: float
    http_status: int | None = None
    os_errno: int | None = None


class EngineInvokeHandle:
    """Concrete InvokeHandle with one-shot streaming ownership."""

    def __init__(
        self,
        *,
        stream: AsyncIterator[bytes] | None,
        outcome: asyncio.Future[RawCallOutcome],
        stream_closer: Callable[[], Awaitable[None]] | None = None,
        observed: ProtocolSSEState | None = None,
        model_id: str | None = None,
        source_id: str | None = None,
    ) -> None:
        self._model_id = model_id
        self._source_id = source_id
        self._stream = stream
        self._outcome = outcome
        self._stream_closer = stream_closer
        self._observed = observed
        self._close_lock = asyncio.Lock()
        self._stream_closed = False
        self.engine_release: str | None = None
        self.engine_disowned = False
        self._withdrawn = False
        self.probe_display: Callable[[], Awaitable[ProbeText]] | None = None

    def withdraw(self) -> Awaitable[None]:
        """Publish the local terminal result BEFORE async stream cleanup.

        A stuck close must not postpone the five-minute recall signal or make
        settlement await an upstream response that will never arrive.
        """
        self._withdrawn = True
        if not self._outcome.done():
            self._outcome.set_result(_outcome(
                kind=RawOutcomeKind.NETWORK_ERROR, error_code="engine_withdrawn",
                stream_started=bool(self._observed and self._observed.model_output_started),
                model_id=self._model_id or "unknown", source=None, source_id=self._source_id,
            ))
        return self.close_stream()

    @property
    def stream(self) -> AsyncIterator[bytes] | None:
        return self._stream

    @property
    def observed(self) -> ProtocolSSEState | None:
        return self._observed

    @property
    def outcome_available(self) -> bool:
        return self._outcome.done()

    async def close_stream(self) -> None:
        async with self._close_lock:
            if self._stream_closed:
                return
            try:
                stream_close = getattr(self._stream, "aclose", None)
                if stream_close is not None:
                    await stream_close()
            finally:
                if self._stream_closer is not None:
                    await self._stream_closer()
                self._stream_closed = True
                self.probe_display = None

    async def outcome(self) -> RawCallOutcome:
        result = await asyncio.shield(self._outcome)
        result = replace(result, engine_release=self.engine_release or result.engine_release)
        if self._withdrawn:
            return replace(result, kind=RawOutcomeKind.NETWORK_ERROR, error_code="engine_withdrawn")
        return result


class EngineClient:
    """Narrow loopback-only client for the engine data and management APIs."""

    def __init__(
        self,
        connection: EngineConnection,
        *,
        timeout: float = ENGINE_TRANSPORT_TIMEOUT_SECONDS,
    ) -> None:
        parsed = urllib.parse.urlparse(connection.base_url)
        if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.username or parsed.password:
            raise ValueError("engine client requires a credential-free 127.0.0.1 URL")
        self.connection = connection
        self.timeout = timeout
        self.health_failure: EngineHealthFailure | None = None

    def health(self) -> bool:
        self.health_failure = None
        for path, projector, headers in (
            ("/v1/models", _project_models_health, {"Authorization": f"Bearer {self.connection.gateway_token}"}),
            ("/v0/management/config", _project_root_map, {"X-Management-Key": self.connection.management_key}),
        ):
            started_at = time.monotonic()
            try:
                valid = self._request_json_projection(
                    "GET", path, projector, headers=headers, timeout=min(self.timeout, 1.0),
                )
            except EngineClientError as exc:
                reason = (
                    "http_error" if exc.status_code is not None
                    else "timeout" if exc.error_type == "TimeoutError"
                    else "invalid_response" if exc.error_type == "invalid_json"
                    else "unavailable"
                )
                self.health_failure = EngineHealthFailure(
                    path, reason, time.monotonic() - started_at, exc.status_code,
                    os_errno=local_os_errno(exc),
                )
                return False
            if not valid:
                self.health_failure = EngineHealthFailure(
                    path, "invalid_response", time.monotonic() - started_at,
                )
                return False
        return True

    def management_request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        payload: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("management path must be relative to the allowlisted API root")
        return self._request_json(
            method,
            f"/v0/management{path}",
            query=query,
            payload=payload,
            headers={"X-Management-Key": self.connection.management_key},
            timeout=timeout,
        )

    def credential_models_v8(self, name: str, *, timeout: float) -> dict[str, Any]:
        return self._request_json('GET', '/v8/management/credentials/models', query={'name': name},
                                  headers={'X-Management-Key': self.connection.management_key}, timeout=timeout)

    def credential_inventory_v8(self) -> dict[str, Any]:
        """A status read, separate from v0's frozen auth-files and OAuth flow fingerprints."""
        return self._request_json(
            "GET", "/v8/management/credentials",
            headers={"X-Management-Key": self.connection.management_key}, timeout=2.0,
        )

    def put_config_yaml(self, text: str, *, timeout: float | None = None) -> dict[str, Any]:
        """Replace the running engine config through its hot-reload endpoint."""
        return self._request_json_projection(
            "PUT",
            "/v0/management/config.yaml",
            _load_json_object,
            data=text.encode(),
            content_type="application/yaml",
            headers={"X-Management-Key": self.connection.management_key},
            timeout=timeout,
        )

    def list_model_ids(self, *, timeout: float | None = None) -> frozenset[str]:
        payload = self._request_json_projection(
            "GET",
            "/v1/models",
            _load_json_object,
            headers={"Authorization": f"Bearer {self.connection.gateway_token}"},
            timeout=timeout,
            complete_body_limit=_REGISTERED_MODEL_LIST_MAX_BYTES,
        )
        entries = payload.get("data")
        # CPA's non-paginated OpenAI envelope. A new/paginated shape is an
        # unknown registry, not evidence that the rows it omitted are absent.
        if set(payload) != {"object", "data"} or payload["object"] != "list" or not isinstance(entries, list):
            raise EngineClientError("engine API returned an invalid model list", error_type="invalid_json")
        ids: set[str] = set()
        for row in entries:
            model = row.get("id") if isinstance(row, dict) else None
            if not isinstance(model, str) or not model or model != model.strip():
                raise EngineClientError("engine API returned an invalid model id", error_type="invalid_json")
            ids.add(model)
        return frozenset(ids)

    def list_model_names(self, *, timeout: float | None = None) -> dict[str, str]:
        """Routed model ID to registered display name.

        CPA's default OpenAI listing drops display names; its Grok-client
        listing keeps the routed ID and names every provider's registration.
        """
        payload = self._request_json(
            "GET",
            "/v1/models",
            headers={
                "Authorization": f"Bearer {self.connection.gateway_token}",
                "User-Agent": "grok-shell",
            },
            timeout=timeout,
        )
        entries = payload.get("data")
        if not isinstance(entries, list):
            raise EngineClientError("engine API returned an invalid payload", error_type="invalid_json")
        return {
            str(entry["id"]): str(entry.get("name") or "")
            for entry in entries
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
        }

    async def invoke(
        self,
        source: SourceRecord,
        model_id: str,
        request: Mapping[str, Any],
        *,
        stream: bool,
        request_protocol: str | None = None,
        request_headers: Mapping[str, str] | None = None,
        on_transport_done: Callable[[], None] | None = None,
        on_request_sent: Callable[[], None] | None = None,
        prepare_startup_retry: Callable[[], Callable[[], None] | None] | None = None,
        probe_secrets: tuple[str, ...] | None = None,
        silence_bound_s: float | None = None,
        on_encoded: Callable[[int], None] | None = None,
    ) -> EngineInvokeHandle:
        """Send one request to the engine.

        ``silence_bound_s`` is the byte-silence bound a caller hands over for a
        stream the measured Source table leaves unbounded; ``None`` leaves it so.
        """

        buffer_responses = getattr(request, "buffer_responses", False)
        request_protocol = request_protocol or source.protocol
        bound = _BUFFERED_RESPONSE_MAX_BYTES.get(request_protocol)
        if request_protocol == "google_images":
            # Same native path, error envelope and usage as Google chat; only the download bound differs.
            request_protocol = "google"
        body = dict(request)
        routed_model = f"{source.prefix}/{model_id}"
        if request_protocol == "google":
            # CPA (MIT), sdk/api/handlers/gemini/gemini_handlers.go at
            # c404af96: model/action live in the path; alt=sse selects framing.
            action = "streamGenerateContent" if stream else "generateContent"
            endpoint = (
                f"/v1beta/models/{urllib.parse.quote(source.prefix, safe='')}/"
                f"{urllib.parse.quote(model_id, safe='')}:{action}"
            )
            if stream:
                endpoint += "?alt=sse"
            body.pop("model", None)
            body.pop("stream", None)
        elif request_protocol == "openai_images":
            # Reference images make an edit (vibey-hosted-tools.md §7.4). An images call is
            # always buffered, and names no stream: not every images endpoint reads one.
            endpoint = "/v1/images/edits" if "images" in body or "image" in body else "/v1/images/generations"
            body["model"] = routed_model
        else:
            endpoint = _endpoint_for_protocol(request_protocol)
            body["model"] = routed_model
            body["stream"] = stream
        # CPA interprets X-Session-Id beyond the configured Go header mapping.
        # Gate on this attempt's selected source, not the caller's alias or a
        # previous hop, without stripping metadata a later Go attempt needs.
        forwarded = FORWARDED_CALLER_HEADERS
        if source.protocol == "openai_chat" and is_opencode_go_endpoint(
            source.base_url or official_api_key_base_url(source.vendor)
        ):
            forwarded = forwarded | {OPENCODE_SESSION_CALLER_HEADER}
        headers = {
            key.lower(): value
            for key, value in (request_headers or {}).items()
            if key.lower() in forwarded
        }
        headers.update(
            {
                "Authorization": f"Bearer {self.connection.gateway_token}",
                "Content-Type": "application/json",
            }
        )
        if request_protocol == "anthropic":
            headers.setdefault("anthropic-version", "2023-06-01")

        measured = False
        idle_bound: float | None = None
        first_response_bound: float | None = None
        manual_read_bound: float | None = None
        wait = getattr(request, "vibey_stream", None) if stream and silence_bound_s is not None else None
        patient_retry = wait is not None and (source.source_id, model_id) in wait.cut_hops
        short_wait = wait is not None and not wait.patient and not patient_retry
        if stream:
            measured = (
                request_protocol == source.protocol
                and (source.vendor, source.protocol) in _STREAM_IDLE_BOUNDED_SOURCES
            )
            # One deadline through headers AND the first body byte. A ping is
            # enough; no model output is required. Never shorten the recovery
            # send, or change the byte-idle rules after that first read.
            idle_bound = _STREAM_IDLE_TIMEOUT_SECONDS if measured else silence_bound_s
            first_response_bound = idle_bound
            if silence_bound_s is not None:
                first_response_bound = silence_bound_s
                if short_wait:
                    first_byte_bound = _VIBEY_FIRST_BYTE_SECONDS
                    if getattr(request, "short_first_byte", False):
                        first_byte_bound = min(first_byte_bound, _VIBEY_FALLBACK_FIRST_BYTE_SECONDS)
                    first_response_bound = min(silence_bound_s, first_byte_bound)
            if measured:
                manual_read_bound = idle_bound
        timeout = aiohttp.ClientTimeout(
            total=None,
            connect=self.timeout,
            sock_connect=self.timeout,
            # Measured streams use explicit per-phase reads below: their first
            # response may use the caller's larger prelude budget, while later
            # reads retain the measured inter-byte bound.
            sock_read=None if measured else idle_bound,
        )
        # Connecting to the local engine is bounded. Once connected, inference
        # can take any duration; completion, transport failure, or owner
        # cancellation ends it. A stream whose upstream keeps sending must keep
        # sending, though: from the request on, every byte restarts its idle
        # bound, and one that runs out closes the engine connection, which
        # cancels the upstream request. A buffered response sends nothing until
        # it is complete, so it has none.
        # A body can carry megabytes of images: encoded off the controller loop.
        def encode_body() -> bytes:
            try:
                return json.dumps(body, ensure_ascii=False).encode("utf-8")
            except UnicodeEncodeError:
                # A lone surrogate needs the previous ASCII-escaped representation.
                return json.dumps(body).encode("utf-8")

        encoded = await run_owned_in_thread(encode_body)
        if on_encoded is not None:
            on_encoded(len(encoded))
        active_request_sent = on_request_sent

        def consume_request_sent() -> None:
            nonlocal active_request_sent
            callback = active_request_sent
            if callback is not None:
                active_request_sent = None
                callback()

        trace_configs: list[aiohttp.TraceConfig] = []
        if on_request_sent is not None or prepare_startup_retry is not None or wait is not None:
            # CPA resolves the route as soon as it reads the body, while a
            # config write only applies after its 150ms reload debounce, so a
            # body written to the loopback socket precedes any route removal.
            # CPA sends no earlier acknowledgment: response headers wait for
            # the upstream's first chunk, which a save must never wait on.
            trace = aiohttp.TraceConfig()

            async def request_sent(*_args: Any) -> None:
                if wait is not None:
                    # The local engine owns the upstream connection. We only see its first response chunk.
                    wait.waiting_for = "provider_first_byte"
                consume_request_sent()

            trace.on_request_chunk_sent.append(request_sent)
            trace_configs.append(trace)
        session = aiohttp.ClientSession(timeout=timeout, trust_env=False, trace_configs=trace_configs)
        started = time.monotonic()
        prelude_deadline = started + first_response_bound if first_response_bound is not None else None
        if wait is not None:
            policy = 'patient' if patient_retry else 'short' if short_wait else 'full'
            hop = dict(source_id=source.source_id, policy=policy, limit_ms=round(first_response_bound * 1000),
                       first_byte_ms=None, first_output_ms=None, cut_ms=None)
            wait.hops.append(hop)
        response: aiohttp.ClientResponse | None = None
        retry_after: str | None = None
        quota_reset_advice: str | None = None
        retry_after_ms: int | None = None
        response_received_at: datetime | None = None
        response_correlation_ids: tuple[tuple[str, str], ...] = ()
        claude_rate_limit_headers: tuple[tuple[str, str], ...] = ()
        first_received = False
        model_output_started = False
        ownership_transferred = False
        transport_transferred = False
        prelude: _StreamPrelude | None = None
        # Held here rather than inside the prelude reader so every way out of this
        # call can still see what the wire already reported. A stream that reports
        # usage before its first model output — Anthropic's `message_start` does —
        # and then fails has already been billed for those input tokens.
        wire_state: ProtocolSSEState | None = None

        def ended(outcome: RawCallOutcome, spool: _StreamPrelude | None = None) -> EngineInvokeHandle:
            """Finish a call whose body never becomes the gateway's to forward.

            The sole exit for that population, so the tokens the wire reported are
            attached in one place instead of at each construction site: the resolver
            meters exactly what this returns, and an outcome that lost its report on
            the way out is a call the vendor billed and the ledger never saw.
            """

            if outcome.usage is None and wire_state is not None and wire_state.usage is not None:
                outcome = replace(outcome, usage=wire_state.usage)
            if wire_state is not None and wire_state.model_output_started:
                outcome = replace(outcome, recovery_verified=True)
            if response_correlation_ids:
                outcome = replace(outcome, response_correlation_ids=response_correlation_ids)
            if response_received_at is not None:
                outcome = replace(
                    outcome,
                    retry_after=retry_after,
                    retry_after_ms=retry_after_ms,
                    quota_reset_advice=quota_reset_advice,
                    response_received_at=response_received_at,
                    claude_rate_limit_headers=claude_rate_limit_headers,
                )
            nonlocal ownership_transferred
            handle = completed_handle(outcome)
            if spool is not None and probe_secrets is not None:
                # The handle owns the spool; rendering is local settlement, not wire I/O.
                async def show():
                    if outcome.kind is RawOutcomeKind.NETWORK_ERROR and outcome.upstream_detail:
                        reasons = _ENGINE_TRANSPORT_FAILURE.findall(outcome.upstream_detail)
                        return ProbeText(error_message=reasons[-1] if reasons else None)
                    async with handle._close_lock:
                        if handle._stream_closed:
                            return ProbeText()
                        return await run_owned_in_thread(project, spool, outcome)

                async def release():
                    spool.close()

                handle.probe_display = show
                handle._stream_closer = release
                ownership_transferred = True
            return handle

        def project(spool, outcome):
            secrets = (*probe_secrets, self.connection.gateway_token, self.connection.management_key) if probe_secrets else ()
            try:
                payload, shortened = diagnostic_input(spool.reader(), spool.stored_bytes, secrets, outcome.model_id)
                return project_probe_text(payload, request_protocol, outcome, secrets, shortened)
            except (OSError, UnicodeError, ValueError, RecursionError, OverflowError):
                return ProbeText()

        def cut(status: int) -> EngineInvokeHandle:
            # A local cut, like a transport failure: nothing past the bound was read or observed.
            return ended(_outcome(
                kind=RawOutcomeKind.NETWORK_ERROR,
                source=source,
                model_id=model_id,
                http_status=status,
                error_code=RESPONSE_TOO_LARGE,
                message="upstream response exceeded its bound",
            ))

        try:
            startup_retried = False
            while True:
                if wait is not None:
                    wait.waiting_for = "connection"
                request = session.post(
                    self._url(endpoint),
                    data=encoded,
                    headers=headers,
                    allow_redirects=False,
                )
                if first_response_bound is None:
                    response = await request
                else:
                    remaining = max(0.001, (prelude_deadline or time.monotonic()) - time.monotonic())
                    response = await _await_engine_io(request, timeout=remaining)
                response_correlation_ids = sanitize_response_correlation_ids(response.headers)
                if response.status < 300:
                    break
                # A local registration miss or retryable HTTP error is not the first stream byte.
                if wait is not None:
                    wait.waiting_for = "free_slot"
                response_received_at = datetime.now(timezone.utc)
                retry_after = _allowed_engine_header(response.headers, "Retry-After")
                retry_after_ms = _retry_after_ms_value(response.headers)
                if retry_after is not None and (
                    len(retry_after) > _ENGINE_HEADER_VALUE_MAX_LENGTH or not retry_after.isascii()
                ):
                    retry_after = None
                if source.vendor == "anthropic":
                    claude_rate_limit_headers = _allowed_claude_rate_limit_headers(response.headers)
                error_body = prelude = _StreamPrelude()
                display_spool = None
                try:
                    await _await_engine_io(
                        _read_response_into(response.content, error_body, max_bytes=bound),
                        timeout=self.timeout,
                    )
                    observed_payload = await _observe_buffered_protocol_response_async(
                        observe_buffered_protocol_response,
                        request_protocol,
                        error_body,
                        machine_error_codes=_WIRE_ERROR_CODES,
                        deadline=time.monotonic() + _LOCAL_PROJECTION_TIMEOUT_SECONDS,
                    )
                    payload = await error_body.prefix_async(_ERROR_OBSERVATION_BYTES)
                    # A partial scalar can be a credential prefix. Only a complete
                    # read can transfer the spool to the display projection.
                    display_spool = error_body
                except (asyncio.TimeoutError, aiohttp.ClientError):
                    payload = b""
                    observed_payload = ProtocolObservation()
                except _ResponseTooLarge:
                    response.close()
                    await session.close()
                    return cut(response.status)
                if retry_after is None or response.status == 429:
                    quota_reset_advice = observed_payload.quota_reset_advice or _upstream_reset_advice(
                        payload, observed_payload.error_envelope_paths or (("error",),),
                    )
                if retry_after is None:
                    retry_after = quota_reset_advice
                registration_error = (
                    _local_model_registration_error(response.status, payload, routed_model=routed_model)
                    if len(payload) == error_body.stored_bytes else None
                )
                if registration_error is not None:
                    model_miss = registration_error == "model_unavailable"
                    status = response.status
                    startup_disowned = False
                    if model_miss and not startup_retried:
                        startup_deadline = self._startup_route_deadline(prelude_deadline)
                        if startup_deadline is not None:
                            consume_request_sent()
                            response.close()
                            response = None
                            prelude.close()
                            prelude = None
                            wait_result = await self._wait_for_startup_route(
                                session,
                                routed_model,
                                deadline=startup_deadline,
                            )
                            startup_disowned = wait_result == "disowned"
                            if wait_result == "registered" and time.monotonic() < startup_deadline:
                                retry_request_sent = (
                                    prepare_startup_retry() if prepare_startup_retry is not None else None
                                )
                                if prepare_startup_retry is None or retry_request_sent is not None:
                                    active_request_sent = retry_request_sent
                                    startup_retried = True
                                    retry_after = None
                                    quota_reset_advice = None
                                    retry_after_ms = None
                                    response_received_at = None
                                    response_correlation_ids = ()
                                    claude_rate_limit_headers = ()
                                    logger.info(
                                        "Model Hub engine startup route registered for source=%s model=%s; retrying once",
                                        source.source_id,
                                        model_id,
                                    )
                                    continue
                    outcome = _outcome(
                        kind=RawOutcomeKind.HTTP_ERROR if model_miss else RawOutcomeKind.NETWORK_ERROR,
                        source=source,
                        model_id=model_id,
                        http_status=status,
                        error_code=None if model_miss else "engine_down",
                        message="engine has not registered the routed model",
                        local_model_unregistered=model_miss,
                        engine_still_starting=model_miss and self.connection.ready_at is not None
                        and time.monotonic() - self.connection.ready_at < _STILL_STARTING_SECONDS,
                    )
                    if response is not None:
                        response.close()
                    await session.close()
                    handle = ended(outcome)
                    if startup_disowned:
                        handle.engine_disowned = True
                    return handle
                if response.status == 401 and await self._engine_refuses_gateway_key(session):
                    # The engine itself refused Avibe's key, so no upstream judged
                    # the Source's credential and nothing was sent past the engine.
                    response.close()
                    await session.close()
                    return ended(_outcome(
                        kind=RawOutcomeKind.NETWORK_ERROR,
                        source=source,
                        model_id=model_id,
                        http_status=response.status,
                        error_code="engine_down",
                        message="engine refused Avibe's gateway key",
                    ))
                outcome = _reduce_protocol_observation(
                    replace(
                        observed_payload,
                        outcome="failed_terminal",
                        error_payload=payload,
                        error_envelope_paths=(
                            observed_payload.error_envelope_paths or _HTTP_ERROR_ENVELOPE_PATHS
                        ),
                        message=f"upstream returned HTTP {response.status}",
                        recovery_verified=False,
                    ),
                    source=source,
                    model_id=model_id,
                    http_status=response.status,
                    stream_started=False,
                    response_correlation_ids=response_correlation_ids,
                )
                assert outcome is not None
                response.close()
                await session.close()
                return ended(outcome, display_spool)

            first_read_timeout = (
                None
                if prelude_deadline is None
                else max(0.001, prelude_deadline - time.monotonic())
            )
            first = await _read_content_chunk(response.content, timeout=first_read_timeout)
            if not first:
                response.close()
                await session.close()
                return ended(
                    _outcome(
                        kind=RawOutcomeKind.NETWORK_ERROR,
                        source=source,
                        model_id=model_id,
                        http_status=response.status,
                        message="upstream response ended before a protocol terminal event",
                    )
                )
            first_received = True
            if wait is not None:
                wait.stop_watching()
                hop['first_byte_ms'] = round((time.monotonic() - started) * 1000)
            if not stream:
                buffered_body = _StreamPrelude()
                prelude = buffered_body
                await buffered_body.write_async(first)
                try:
                    await _read_response_into(
                        response.content, buffered_body, max_bytes=None if bound is None else bound - len(first),
                    )
                except _ResponseTooLarge:
                    response.close()
                    await session.close()
                    buffered_body.close()
                    return cut(response.status)
                observation = await _observe_buffered_protocol_response_async(
                    observe_buffered_protocol_response,
                    request_protocol,
                    buffered_body,
                    machine_error_codes=_WIRE_ERROR_CODES,
                    deadline=time.monotonic() + _LOCAL_PROJECTION_TIMEOUT_SECONDS,
                )
                outcome = _reduce_protocol_observation(
                    observation,
                    source=source,
                    model_id=model_id,
                    http_status=response.status,
                    stream_started=observation.outcome == "served",
                    response_correlation_ids=response_correlation_ids,
                )
                assert outcome is not None
                response.close()
                await session.close()
                if probe_secrets is not None:
                    return ended(outcome, buffered_body)
                ownership_transferred = True
                if outcome.kind != RawOutcomeKind.SUCCESS:
                    buffered_body.close()
                    return ended(outcome)
                return buffered_prelude_handle(
                    buffered_body,
                    outcome,
                    None,
                )

            prelude = _StreamPrelude()
            wire_state = ProtocolSSEState(request_protocol)
            prelude_outcome = await _read_stream_prelude(
                response=response,
                first=first,
                prelude=prelude,
                wire_state=wire_state,
                source=source,
                model_id=model_id,
                read_timeout=manual_read_bound,
                response_correlation_ids=response_correlation_ids,
            )
            model_output_started = wire_state.model_output_started
            if wait is not None and model_output_started:
                hop['first_output_ms'] = round((time.monotonic() - started) * 1000)
            if prelude_outcome is not None:
                response.close()
                await session.close()
                if prelude_outcome.kind == RawOutcomeKind.SUCCESS or (
                    buffer_responses and prelude_outcome.responses_transport_failure
                ):
                    # Preserve this exact pre-output error for the same gateway spool,
                    # final-error delivery and attempt settlement as a later terminal.
                    handle = buffered_prelude_handle(prelude, prelude_outcome, wire_state)
                    ownership_transferred = True
                    return handle
                prelude.close()
                return ended(prelude_outcome)

            # Only Vibey supplies a silence bound. Keep it through the entire
            # prelude; after model output the Hub can interrupt but not replay.
            if (
                silence_bound_s is not None
                and source.vendor == "gemini"
                and request_protocol == source.protocol
                and (source.protocol == "openai_chat" or source.protocol == "google" and source.base_url is None)
            ):
                manual_read_bound = min(silence_bound_s, _VIBEY_GEMINI_OUTPUT_IDLE_SECONDS)

            loop = asyncio.get_running_loop()
            outcome_future: asyncio.Future[RawCallOutcome] = loop.create_future()
            response_stream = _response_stream(
                response=response,
                session=session,
                prelude=prelude,
                source=source,
                model_id=model_id,
                protocol=request_protocol,
                read_timeout=manual_read_bound,
                outcome_future=outcome_future,
                wire_state=wire_state,
                on_transport_done=on_transport_done,
                response_correlation_ids=response_correlation_ids,
            )

            async def close_response_stream() -> None:
                prelude.close()
                response.close()
                try:
                    await session.close()
                finally:
                    if on_transport_done is not None:
                        on_transport_done()
                outcome = _observed_stream_terminal_outcome(
                    wire_state,
                    source,
                    model_id,
                    response.status,
                )
                if outcome is not None:
                    outcome = replace(outcome, response_correlation_ids=response_correlation_ids)
                if outcome is not None and not outcome_future.done():
                    outcome_future.set_result(outcome)

            handle = EngineInvokeHandle(
                stream=response_stream,
                outcome=outcome_future,
                stream_closer=close_response_stream,
                observed=wire_state,
                model_id=model_id,
                source_id=source.source_id,
            )
            ownership_transferred = True
            transport_transferred = True
            return handle
        except asyncio.CancelledError as cancelled:
            if wire_state is not None:
                raise InvokeCancelledError(wire_state) from cancelled
            raise
        except asyncio.TimeoutError as exc:
            # On the patient retry aiohttp's own socket timer can tie our
            # deadline. An earlier connection error, a non-2xx error body
            # and later byte-idle failures are not first-byte cuts.
            if (wait is not None and not first_received and response_received_at is None
                    and prelude_deadline is not None and first_response_bound is not None
                    and (isinstance(exc, _ReadDeadline) or time.monotonic() >= prelude_deadline)):
                hop['cut_ms'] = round(first_response_bound * 1000)
                wait.early_cut = short_wait
            logger.warning("Model Hub engine request for source %s timed out: %s", source.source_id, exc)
            if response is not None:
                response.close()
            await session.close()
            return ended(
                _outcome(
                    kind=RawOutcomeKind.TIMEOUT,
                    source=source,
                    model_id=model_id,
                    http_status=response.status if response is not None and first_received else None,
                    message="upstream request timed out",
                    stream_started=(
                        wire_state.model_output_started
                        if stream and wire_state is not None
                        else model_output_started if stream else False
                    ),
                )
            )
        except (aiohttp.ClientError, OSError) as exc:
            if response is not None:
                response.close()
            await session.close()
            return ended(
                _outcome(
                    kind=RawOutcomeKind.NETWORK_ERROR,
                    source=source,
                    model_id=model_id,
                    error_code="engine_down",
                    os_errno=local_os_errno(exc),
                    http_status=response.status if response is not None and first_received else None,
                    message=(
                        "local response replay failed"
                        if isinstance(exc, OSError)
                        else "upstream request failed"
                    ),
                    stream_started=(
                        wire_state.model_output_started
                        if stream and wire_state is not None
                        else model_output_started if stream else False
                    ),
                )
            )
        finally:
            try:
                if not ownership_transferred:
                    if prelude is not None:
                        prelude.close()
                    if response is not None:
                        response.close()
                    await session.close()
            finally:
                consume_request_sent()
                if not transport_transferred and on_transport_done is not None:
                    on_transport_done()

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        payload: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        return self._request_json_projection(
            method,
            path,
            _load_json_object,
            query=query,
            payload=payload,
            headers=headers,
            timeout=timeout,
        )

    def _request_json_projection(
        self,
        method: str,
        path: str,
        projector: Callable[[BinaryIO], _ProjectedJSON],
        *,
        query: Mapping[str, str] | None = None,
        payload: Mapping[str, Any] | None = None,
        data: bytes | None = None,
        content_type: str = "application/json",
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        complete_body_limit: int | None = None,
    ) -> _ProjectedJSON:
        url = self._url(path, query=query)
        request_timeout = timeout or self.timeout
        deadline = time.monotonic() + request_timeout
        if payload is not None:
            data = json.dumps(payload, separators=(",", ":")).encode()
        request_headers = dict(headers or {})
        if data is not None:
            request_headers["Content-Type"] = content_type
        request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
        try:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                _NoRedirectHandler(),
            )
            with opener.open(request, timeout=request_timeout) as response:
                with tempfile.SpooledTemporaryFile(max_size=_PRELUDE_MEMORY_BYTES) as response_body:
                    if complete_body_limit is not None and (response.status != 200 or "Content-Range" in response.headers):
                        raise EngineClientError("incomplete engine response")
                    _copy_sync_response(response, response_body, deadline=deadline, limit=complete_body_limit)
                    response_body.seek(0)
                    try:
                        return _project_before_deadline(
                            response_body,
                            projector,
                            deadline=deadline,
                        )
                    except (ijson.JSONError, UnicodeDecodeError, ValueError, OverflowError):
                        raise EngineClientError(
                            "engine API returned an invalid payload",
                            error_type="invalid_json",
                        ) from None
        except urllib.error.HTTPError as exc:
            if complete_body_limit is not None:
                exc.close()
                raise EngineClientError("engine API refused the read", status_code=exc.code) from None
            try:
                with tempfile.SpooledTemporaryFile(max_size=_PRELUDE_MEMORY_BYTES) as response_body:
                    _copy_sync_response(exc, response_body, deadline=deadline)
                    response_body.seek(0)
                    if (path == '/v8/management/credentials/models' and exc.code == 404
                            and response_body.read(32).strip() == b'404 page not found'):
                        # Gin's unregistered route, not a registered handler's missing credential.
                        raise EngineClientError('unsupported credential models route', status_code=404, error_code='unsupported_route')
                    response_body.seek(0)
                    error_type, error_code, error_candidates = _project_before_deadline(
                        response_body,
                        _project_raw_error_fields,
                        deadline=deadline,
                    )
            except (asyncio.TimeoutError, TimeoutError, socket.timeout, OSError) as read_error:
                raise EngineClientError(
                    "engine API is unavailable",
                    error_type=type(read_error).__name__,
                    os_errno=local_os_errno(read_error),
                ) from None
            raise EngineClientError(
                f"engine API returned HTTP {exc.code}",
                status_code=exc.code,
                error_type=error_type,
                error_code=error_code,
                error_candidates=error_candidates,
            ) from None
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            asyncio.TimeoutError,
            TimeoutError,
            socket.timeout,
            OSError,
        ) as exc:
            raise EngineClientError(
                "engine API is unavailable", error_type=type(exc).__name__,
                os_errno=local_os_errno(exc),
            ) from None

    def _startup_route_deadline(self, prelude_deadline: float | None) -> float | None:
        ready_at = self.connection.ready_at
        if ready_at is None:
            return None
        deadline = ready_at + MODEL_HUB_STARTUP_ROUTE_GRACE_SECONDS
        if prelude_deadline is not None:
            deadline = min(deadline, prelude_deadline)
        return deadline if time.monotonic() < deadline else None

    async def _wait_for_startup_route(
        self,
        session: aiohttp.ClientSession,
        routed_model: str,
        *,
        deadline: float,
    ) -> Literal["registered", "not_registered", "disowned"]:
        """Poll ``/v1/models`` until ``routed_model`` registers, disowns, or ``deadline`` expires."""

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "not_registered"
            request_timeout = max(0.001, min(self.timeout, 1.0, remaining))
            try:
                async with session.get(
                    self._url("/v1/models"),
                    headers={"Authorization": f"Bearer {self.connection.gateway_token}"},
                    timeout=aiohttp.ClientTimeout(total=request_timeout),
                    allow_redirects=False,
                ) as witness:
                    if witness.status in {401, 403, 404}:
                        return "disowned"
                    if witness.status == 200 and "Content-Range" not in witness.headers:
                        read_remaining = deadline - time.monotonic()
                        if read_remaining <= 0:
                            return "not_registered"
                        raw = await _await_engine_io(
                            _read_bounded_bytes(
                                witness.content,
                                max_bytes=_REGISTERED_MODEL_LIST_MAX_BYTES,
                            ),
                            timeout=min(request_timeout, read_remaining),
                        )
                        if await _await_model_list_contains(
                            raw,
                            routed_model,
                            deadline=deadline,
                        ):
                            return "registered"
            except aiohttp.ClientConnectorError as exc:
                if local_os_errno(exc) == errno.ECONNREFUSED:
                    return "disowned"
            except (asyncio.TimeoutError, aiohttp.ClientError, _ResponseTooLarge, OSError):
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "not_registered"
            await asyncio.sleep(min(_STARTUP_ROUTE_POLL_INTERVAL_SECONDS, remaining))

    async def _engine_refuses_gateway_key(self, session: aiohttp.ClientSession) -> bool:
        """Whether the engine itself refuses Avibe's gateway key (#2755).

        A 401 body cannot tell the engine's refusal from an upstream's: the engine
        passes an upstream's JSON error body through unchanged, so a relay
        answering ``{"error":"Invalid API key"}`` reads exactly like the engine's
        own access check. ``/v1/models`` is answered by the engine alone, so the
        same key refused there is the engine's refusal. A witness that cannot be
        asked proves nothing, and the 401 stays the upstream's.
        """

        try:
            async with session.get(
                self._url("/v1/models"),
                headers={"Authorization": f"Bearer {self.connection.gateway_token}"},
                timeout=aiohttp.ClientTimeout(total=min(self.timeout, 2.0)),
                allow_redirects=False,
            ) as witness:
                return witness.status == 401
        except (asyncio.TimeoutError, aiohttp.ClientError):
            return False

    def _url(self, path: str, *, query: Mapping[str, str] | None = None) -> str:
        url = f"{self.connection.base_url.rstrip('/')}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        return url


async def _model_discovery_http_error(response: aiohttp.ClientResponse, secret: str | None) -> EngineClientError:
    """Read bounded provider context without exposing a credential or replacing its status."""

    detail = None
    try:
        # A rejected listing does not need the unbounded inventory reader. Ignore
        # oversized/partial bodies, and preserve the known status on read failure.
        limit = 64 * 1024
        try:
            payload = await response.content.readexactly(limit + 1)
        except asyncio.IncompleteReadError as exc:
            payload = exc.partial
        if len(payload) <= limit:
            detail = _upstream_error_detail(payload, (("error",), ()), secret=secret)
    except (asyncio.TimeoutError, aiohttp.ClientError, OSError):
        pass
    return EngineClientError(
        f"model discovery returned HTTP {response.status}",
        status_code=response.status,
        upstream_detail=detail,
    )


async def probe_models(
    *,
    vendor: str,
    protocol: str,
    base_url: str | None,
    secret: str | None,
    auth_scheme: str | None = None,
    timeout: float = 15.0,
    first_page_only: bool = False,
) -> tuple[DiscoveredModel, ...]:
    """Probe the one allowlisted models path without redirecting credentials.

    ``secret=None`` sends no credential at all. It is not an altered or
    fabricated one -- there is no token to guess wrong and no other valid key to
    collide with -- so what it answers is unambiguous: a listing that still
    arrives belongs to anyone who asks and therefore attests to no credential.
    ``first_page_only`` bounds that control to one request on paginated protocols;
    credential-bearing inventory still reads every page.
    """
    normalized_vendor = vendor.strip().lower()
    validate_api_key_auth_scheme(normalized_vendor, protocol, base_url, secret, auth_scheme)
    root = base_url or _OFFICIAL_BASE_URLS.get(normalized_vendor)
    if not root:
        raise EngineClientError("source requires a base URL for model discovery")
    if protocol == "google":
        return await _probe_google_models(
            root, secret=secret, timeout=timeout, first_page_only=first_page_only,
        )
    try:
        url = upstream_api_url(root, "/v1/models", protocol)
        credential = {} if secret is None else (
            anthropic_api_key_header(root, secret) if protocol == "anthropic" else {"Authorization": f"Bearer {secret}"}
        )
    except (TypeError, ValueError):
        raise EngineClientError("source base URL is invalid")
    assert url is not None
    headers = {"Accept": "application/json", **credential}
    if protocol == "anthropic":
        # The version header is part of the interface, not the credential, so it
        # stays on the uncredentialed request: it must differ in exactly one way.
        headers["anthropic-version"] = "2023-06-01"
    deadline = time.monotonic() + timeout
    client_timeout = aiohttp.ClientTimeout(total=timeout, ceil_threshold=float("inf"))
    try:
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            async with session.get(url, headers=headers, allow_redirects=False) as response:
                if response.status >= 300:
                    raise await _model_discovery_http_error(response, secret)
                with tempfile.SpooledTemporaryFile(max_size=_PRELUDE_MEMORY_BYTES) as payload:
                    while chunk := await response.content.read(_STREAM_CHUNK_BYTES):
                        await run_owned_in_thread(payload.write, chunk)
                    projected = await run_owned_in_thread(
                        _project_model_inventory_before_deadline,
                        payload,
                        deadline=deadline,
                    )
    except asyncio.TimeoutError:
        raise EngineClientError("model discovery timed out", error_type="timeout") from None
    except aiohttp.ClientError:
        raise EngineClientError("model discovery failed", error_type="network_error") from None
    except OSError as exc:
        raise EngineClientError(
            "model discovery failed",
            error_type=type(exc).__name__,
        ) from None
    if projected is None:
        raise EngineClientError("model discovery returned an invalid payload")
    data_seen, data_is_array, data_models, fallback_seen, fallback_is_array, fallback_models = projected
    if data_seen:
        if not data_is_array:
            raise EngineClientError("model discovery returned an invalid payload")
        return tuple(data_models)
    if not fallback_seen or not fallback_is_array:
        raise EngineClientError("model discovery returned an invalid payload")
    return tuple(fallback_models)


#: Where ``/v1/models`` listings state a model's context length: OpenRouter, Groq, Mistral, vLLM, Anthropic.
_LISTED_CONTEXT_FIELDS = ("context_length", "context_window", "max_context_length", "max_model_len", "max_input_tokens")


_StatedContext = dict[tuple[JSONScope, str], int]


def _keep_context(stated: _StatedContext, scope: JSONScope, field: str, event: JSONEvent, value: object) -> None:
    if event == "replace":
        stated.pop((scope, field), None)
    elif event == "scalar" and type(value) is int and value > 0:
        stated[scope, field] = value


def _context_by_model(names: Mapping[JSONScope, str], stated: _StatedContext) -> dict[str, int]:
    """The length stated for each model; of several, the smallest."""
    lengths: dict[str, int] = {}
    for (scope, _field), length in stated.items():
        if (name := names.get(scope)) is not None:
            lengths[name] = min(length, lengths.get(name, length))
    return lengths


def _project_google_inventory(
    reader: BinaryIO,
) -> tuple[tuple[DiscoveredModel, ...], str | None]:
    """Project routing identities, each model's ``thinking`` flag and input limit, and the continuation token.

    The ``models/`` collection is required on the wire, never part of the routing identity. Google's ``thinking:
    true`` ("Whether the model supports thinking") is its reasoning signal, carried as the ``reasoning`` parameter
    the tier ladder reads from every other listing; a model without it states nothing.
    """
    names: dict[JSONScope, str] = {}
    context: _StatedContext = {}
    thinking: set[JSONScope] = set()
    objects: set[JSONScope] = set()
    valid_root = False
    valid_models = False
    page_token: str | None = None
    valid_token = True

    def visit(path: JSONPath, event: JSONEvent, value: object, scope: JSONScope) -> None:
        nonlocal valid_root, valid_models, page_token, valid_token
        if path == () and event == "start_map":
            valid_root = True
        elif path == ("models",):
            if event == "replace":
                names.clear()
                context.clear()
                thinking.clear()
                objects.clear()
                valid_models = False
            elif event != "nonempty":
                valid_models = event == "start_array"
        elif path == ("models", "*"):
            if event == "replace":
                names.pop(scope, None)
                thinking.discard(scope)
            elif event in {"start_map", "scalar", "start_array"}:
                objects.add(scope)
        elif path == ("models", "*", "name"):
            if event == "replace":
                names.pop(scope, None)
            elif event == "scalar" and isinstance(value, str) and value.startswith("models/") and value[7:]:
                names[scope] = value[7:]
        elif path == ("models", "*", "thinking"):
            if event == "scalar" and value is True:
                thinking.add(scope)
            else:
                thinking.discard(scope)
        elif path == ("models", "*", "inputTokenLimit"):
            _keep_context(context, scope, path[2], event, value)
        elif path == ("nextPageToken",):
            if event == "replace":
                page_token, valid_token = None, True
            elif event != "nonempty":
                valid_token = event == "scalar" and isinstance(value, str)
                page_token = (value or None) if valid_token else None

    parsed = project_json_reader(
        reader,
        {(), ("models",), ("models", "*"), ("models", "*", "name"), ("models", "*", "thinking"),
         ("models", "*", "inputTokenLimit"), ("nextPageToken",)},
        visit,
        lossless_string_paths={("models", "*", "name"), ("nextPageToken",)},
    )
    if not parsed or not valid_root or not valid_models or not valid_token or objects != names.keys():
        raise EngineClientError("model discovery returned an invalid Google payload")
    thinking_names = {names[scope] for scope in thinking if scope in names}
    lengths = _context_by_model(names, context)
    return tuple(
        DiscoveredModel(
            id=name,
            supported_parameters=("reasoning",) if name in thinking_names else None,
            context_window=lengths.get(name),
        )
        for name in dict.fromkeys(names.values())
    ), page_token


async def _probe_google_models(
    root: str, *, secret: str | None, timeout: float,
    first_page_only: bool = False,
) -> tuple[DiscoveredModel, ...]:
    """Follow only page tokens on the same declared, credential-gated endpoint."""
    try:
        url = google_api_base_url(root) + "/v1beta/models"
    except (TypeError, ValueError):
        raise EngineClientError("source base URL is invalid") from None
    headers = {"Accept": "application/json"}
    if secret is not None:
        headers["x-goog-api-key"] = secret
    deadline = time.monotonic() + timeout
    models: dict[str, DiscoveredModel] = {}
    seen_tokens: set[str] = set()
    page_token: str | None = None
    try:
        async with aiohttp.ClientSession(trust_env=False) as session:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                async with session.get(
                    url, headers=headers, params={"pageToken": page_token} if page_token else {},
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=remaining, ceil_threshold=float("inf")),
                ) as response:
                    if response.status >= 300:
                        raise await _model_discovery_http_error(response, secret)
                    with tempfile.SpooledTemporaryFile(max_size=_PRELUDE_MEMORY_BYTES) as body:
                        while chunk := await response.content.read(_STREAM_CHUNK_BYTES):
                            await run_owned_in_thread(body.write, chunk)
                        await run_owned_in_thread(body.seek, 0)
                        page, page_token = await run_owned_in_thread(
                            _project_before_deadline, body, _project_google_inventory, deadline=deadline,
                        )
                models.update((model.id, model) for model in page)
                if first_page_only or page_token is None:
                    return tuple(models.values())
                if page_token in seen_tokens:
                    raise EngineClientError("model discovery repeated a Google page token")
                seen_tokens.add(page_token)
    except asyncio.TimeoutError:
        raise EngineClientError("model discovery timed out", error_type="timeout") from None
    except (aiohttp.ClientError, OSError):
        raise EngineClientError("model discovery failed", error_type="network_error") from None


def _project_model_inventory(
    reader: BinaryIO,
) -> tuple[
    bool,
    bool,
    list[DiscoveredModel],
    bool,
    bool,
    list[DiscoveredModel],
] | None:
    paths = {
        (),
        ("data",),
        ("data", "*"),
        ("data", "*", "id"),
        ("data", "*", "supported_parameters"),
        ("data", "*", "supported_parameters", "*"),
        ("models",),
        ("models", "*"),
        ("models", "*", "id"),
        ("models", "*", "supported_parameters"),
        ("models", "*", "supported_parameters", "*"),
        *((member, "*", field) for member in ("data", "models") for field in _LISTED_CONTEXT_FIELDS),
    }
    root_is_map = False
    data_seen = False
    data_is_array = False
    fallback_seen = False
    fallback_is_array = False
    data_models: dict[JSONScope, str] = {}
    fallback_models: dict[JSONScope, str] = {}
    invalid_data_models: set[JSONScope] = set()
    invalid_fallback_models: set[JSONScope] = set()
    data_supported_seen: set[JSONScope] = set()
    fallback_supported_seen: set[JSONScope] = set()
    data_supported_arrays: set[JSONScope] = set()
    fallback_supported_arrays: set[JSONScope] = set()
    data_supported: dict[JSONScope, dict[int, str]] = {}
    fallback_supported: dict[JSONScope, dict[int, str]] = {}
    invalid_data_supported: set[JSONScope] = set()
    invalid_fallback_supported: set[JSONScope] = set()
    data_context: _StatedContext = {}
    fallback_context: _StatedContext = {}

    def visit(
        path: JSONPath,
        event: JSONEvent,
        value: object | None,
        scope: JSONScope,
    ) -> None:
        nonlocal root_is_map, data_seen, data_is_array, fallback_seen, fallback_is_array
        if path == () and event == "start_map":
            root_is_map = True
        elif path == ("data",):
            if event == "replace":
                data_models.clear()
                data_context.clear()
                invalid_data_models.clear()
                data_supported_seen.clear()
                data_supported_arrays.clear()
                data_supported.clear()
                invalid_data_supported.clear()
            data_seen = True
            if event != "nonempty":
                data_is_array = event == "start_array"
        elif path == ("models",):
            if event == "replace":
                fallback_models.clear()
                fallback_context.clear()
                invalid_fallback_models.clear()
                fallback_supported_seen.clear()
                fallback_supported_arrays.clear()
                fallback_supported.clear()
                invalid_fallback_supported.clear()
            fallback_seen = True
            if event != "nonempty":
                fallback_is_array = event == "start_array"
        elif path[2:] and path[2] in _LISTED_CONTEXT_FIELDS:
            _keep_context(data_context if path[0] == "data" else fallback_context, scope, path[2], event, value)
        elif path in {("data", "*"), ("data", "*", "id")}:
            if event == "replace":
                data_models.pop(scope, None)
                invalid_data_models.discard(scope)
            elif event == "elided_string":
                invalid_data_models.add(scope)
            elif event == "scalar" and isinstance(value, str) and value:
                data_models[scope] = value
        elif path in {("models", "*"), ("models", "*", "id")}:
            if event == "replace":
                fallback_models.pop(scope, None)
                invalid_fallback_models.discard(scope)
            elif event == "elided_string":
                invalid_fallback_models.add(scope)
            elif event == "scalar" and isinstance(value, str) and value:
                fallback_models[scope] = value

        elif path in {
            ("data", "*", "supported_parameters"),
            ("models", "*", "supported_parameters"),
        }:
            seen = data_supported_seen if path[0] == "data" else fallback_supported_seen
            arrays = data_supported_arrays if path[0] == "data" else fallback_supported_arrays
            values = data_supported if path[0] == "data" else fallback_supported
            invalid = invalid_data_supported if path[0] == "data" else invalid_fallback_supported
            if event == "replace":
                values.pop(scope, None)
                invalid.discard(scope)
                arrays.discard(scope)
            seen.add(scope)
            if event == "start_array":
                arrays.add(scope)
            elif event not in {"replace", "nonempty"}:
                invalid.add(scope)
        elif path in {
            ("data", "*", "supported_parameters", "*"),
            ("models", "*", "supported_parameters", "*"),
        }:
            model_scope = scope[:-1]
            values = data_supported if path[0] == "data" else fallback_supported
            invalid = invalid_data_supported if path[0] == "data" else invalid_fallback_supported
            if event == "scalar" and isinstance(value, str) and value:
                values.setdefault(model_scope, {})[scope[-1]] = value
            elif event in {"scalar", "elided_string", "start_map", "start_array"}:
                invalid.add(model_scope)

    def ordered_unique(
        values: Mapping[JSONScope, str],
        supported_seen: set[JSONScope],
        supported_arrays: set[JSONScope],
        supported: Mapping[JSONScope, Mapping[int, str]],
        invalid_supported: set[JSONScope],
        stated_context: _StatedContext,
    ) -> list[DiscoveredModel]:
        context = _context_by_model(values, stated_context)
        result: list[DiscoveredModel] = []
        seen: set[str] = set()
        for scope in sorted(values):
            value = values[scope]
            if value in seen:
                continue
            seen.add(value)
            parameters = None
            if (
                scope in supported_seen
                and scope in supported_arrays
                and scope not in invalid_supported
            ):
                parameters = tuple(
                    parameter
                    for _index, parameter in sorted(supported.get(scope, {}).items())
                )
                parameters = tuple(dict.fromkeys(parameters))
            result.append(
                DiscoveredModel(
                    id=value,
                    supported_parameters=parameters,
                    context_window=context.get(value),
                )
            )
        return result

    # IDs select routes; supported parameters feed the reasoning-tier consumer.
    # Neither is a diagnostic copy that can be elided without changing behavior.
    lossless_paths = {
        (member, *suffix)
        for member in ("data", "models")
        for suffix in (("*",), ("*", "id"), ("*", "supported_parameters", "*"))
    }
    if not project_json_reader(
        reader, paths, visit, lossless_string_paths=lossless_paths
    ) or not root_is_map:
        return None
    if (data_seen and invalid_data_models) or (
        not data_seen and fallback_seen and invalid_fallback_models
    ):
        return None
    return (
        data_seen,
        data_is_array,
        ordered_unique(
            data_models,
            data_supported_seen,
            data_supported_arrays,
            data_supported,
            invalid_data_supported,
            data_context,
        ),
        fallback_seen,
        fallback_is_array,
        ordered_unique(
            fallback_models,
            fallback_supported_seen,
            fallback_supported_arrays,
            fallback_supported,
            invalid_fallback_supported,
            fallback_context,
        ),
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def _project_before_deadline(
    reader: BinaryIO,
    projector: Callable[[BinaryIO], _ProjectedJSON],
    *,
    deadline: float,
) -> _ProjectedJSON:
    guarded = _DeadlineReader(reader, deadline)
    guarded._check_deadline()
    projected = projector(cast(BinaryIO, guarded))
    guarded._check_deadline()
    return projected


async def _observe_buffered_protocol_response_async(
    projector: Callable[..., ProtocolObservation],
    protocol: str,
    prelude: _StreamPrelude,
    *,
    machine_error_codes: frozenset[str],
    deadline: float,
) -> ProtocolObservation:
    """Drain the finite local projection before its reader can be closed."""

    return await run_owned_in_thread(
        _project_buffered_protocol_response,
        projector,
        protocol,
        prelude,
        machine_error_codes=machine_error_codes,
        deadline=deadline,
    )


def _project_buffered_protocol_response(
    projector: Callable[..., ProtocolObservation],
    protocol: str,
    prelude: _StreamPrelude,
    *,
    machine_error_codes: frozenset[str],
    deadline: float,
) -> ProtocolObservation:
    return _project_before_deadline(
        prelude.reader(),
        lambda reader: projector(
            protocol,
            reader,
            machine_error_codes=machine_error_codes,
        ),
        deadline=deadline,
    )


def _project_model_inventory_before_deadline(
    payload: BinaryIO,
    *,
    deadline: float,
) -> tuple[
    bool,
    bool,
    list[DiscoveredModel],
    bool,
    bool,
    list[DiscoveredModel],
] | None:
    payload.seek(0)
    return _project_before_deadline(
        payload,
        _project_model_inventory,
        deadline=deadline,
    )


def engine_disowned_call(outcome: RawCallOutcome) -> bool:
    """Whether a call ended on the engine itself showing it may not run Avibe's config.

    It refused Avibe's gateway key, returned its local image-handler rejection, or
    refused the connection on the port Avibe gave it. A missing chat model alone
    says nothing about the engine's health or ownership. The owner checks the
    engine before the next call instead of trusting its last health check.
    """

    if outcome.kind is not RawOutcomeKind.NETWORK_ERROR:
        return False
    return (outcome.error_code == "engine_down" and outcome.http_status in (400, 401)) or (
        outcome.os_errno == errno.ECONNREFUSED
    )


def _local_model_registration_error(
    status: int,
    payload: bytes,
    *,
    routed_model: str,
) -> str | None:
    """Identify CLIProxyAPI's local pre-egress model registry rejection.

    CLIProxyAPI (sdk/api/handlers/handlers_routing.go at c404af96 and in v8)
    answers a model it has not registered with 400
    ``{"error":{"message":"unknown provider for model <prefix>/<model>",
    "type":"invalid_request_error","code":"model_not_found","param":"model"}}``;
    its Claude surface rebuilds that as ``{"type":"error","error":{"type":
    "invalid_request_error","message":...}}``. The routed model is Avibe's own
    ``<prefix>/<model>``, so the exact message names a local registration gap,
    not an upstream rejection.
    """

    if status != 400:
        return None
    try:
        decoded = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(decoded, dict) or ("type" in decoded and decoded["type"] != "error"):
        return None
    error = decoded.get("error")
    error_type, error_code, _ = _raw_error_fields(payload)
    if not isinstance(error, dict) or error_type != "invalid_request_error":
        return None
    message = error.get("message")
    if message == f"unknown provider for model {routed_model}" and (
        ("type" in decoded and "code" not in error)
        or (error_code == "model_not_found" and error.get("param") == "model")
    ):
        return "model_unavailable"
    # The image handler's local endpoint rejection is a distinct, unchanged contract.
    if isinstance(message, str) and message.startswith(
        f"Model {routed_model} is not supported on /v1/images/generations or /v1/images/edits."
    ):
        return "engine_down"
    return None


def _copy_sync_response(
    source: BinaryIO,
    target: BinaryIO,
    *,
    deadline: float,
    limit: int | None = None,
) -> None:
    # HTTPResponse.read(size) can quietly return EOF before Content-Length,
    # even after a syntactically complete JSON prefix. A bounded registry
    # read checks framing too; read1 rechecks the deadline between receives.
    expected = getattr(source, "length", None) if limit is not None else None
    if limit is not None and expected is not None and expected > limit:
        raise EngineClientError("engine response exceeds read limit")
    size = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("engine API response exceeded its request deadline")
        _set_sync_response_timeout(source, remaining)
        chunk = (source.read(_STREAM_CHUNK_BYTES) if limit is None
                 else source.read1(min(_STREAM_CHUNK_BYTES, limit + 1 - size)))
        if not chunk:
            if expected is not None and size != expected:
                raise EngineClientError("incomplete engine response")
            return
        if limit is not None:
            size += len(chunk)
            if size > limit:
                raise EngineClientError("engine response exceeds read limit")
        target.write(chunk)


def _set_sync_response_timeout(source: BinaryIO, timeout: float) -> None:
    fp = getattr(source, "fp", None)
    raw = getattr(fp, "raw", None)
    response_socket = getattr(raw, "_sock", None)
    if response_socket is not None:
        response_socket.settimeout(max(timeout, 0.001))


def _model_list_contains(raw: bytes, routed_model: str, deadline: float) -> bool:
    try:
        payload = _project_before_deadline(io.BytesIO(raw), _load_json_object, deadline=deadline)
    except (
        asyncio.TimeoutError,
        ijson.JSONError,
        UnicodeDecodeError,
        ValueError,
        OverflowError,
        RecursionError,
        OSError,
    ):
        return False
    entries = payload.get("data")
    if payload.get("object") != "list" or not isinstance(entries, list):
        return False
    for row in entries:
        if time.monotonic() >= deadline:
            return False
        if isinstance(row, dict) and row.get("id") == routed_model:
            return time.monotonic() < deadline
    return False


async def _await_model_list_contains(
    raw: bytes,
    routed_model: str,
    *,
    deadline: float,
) -> bool:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    task = asyncio.create_task(
        asyncio.to_thread(_model_list_contains, raw, routed_model, deadline)
    )

    def _consume_result(done_task: asyncio.Task[bool]) -> None:
        if not done_task.cancelled():
            done_task.exception()

    try:
        done, _ = await asyncio.wait({task}, timeout=remaining)
        if not done:
            task.cancel()
            task.add_done_callback(_consume_result)
            return False
        return task.result()
    except BaseException:
        task.cancel()
        task.add_done_callback(_consume_result)
        raise


async def _read_bounded_bytes(
    content: aiohttp.StreamReader,
    *,
    max_bytes: int,
) -> bytes:
    buf = bytearray()
    while chunk := await content.read(_STREAM_CHUNK_BYTES):
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise _ResponseTooLarge
    return bytes(buf)


def _load_json_object(reader: BinaryIO) -> dict[str, Any]:
    if reader.read(3) != b"\xef\xbb\xbf":
        reader.seek(0)
    items = ijson.items(reader, "")
    try:
        decoded = next(items)
    except StopIteration:
        raise ValueError("empty JSON document") from None
    try:
        next(items)
    except StopIteration:
        pass
    else:
        raise ValueError("multiple JSON documents")
    if not isinstance(decoded, dict):
        raise ValueError("root JSON value is not an object")
    containers: list[dict[str, Any] | list[Any]] = [decoded]
    while containers:
        container = containers.pop()
        entries = container.items() if isinstance(container, dict) else enumerate(container)
        for key, value in entries:
            if isinstance(value, Decimal):
                container[key] = float(value)
            elif isinstance(value, (dict, list)):
                containers.append(value)
    return decoded


def _project_models_health(reader: BinaryIO) -> bool:
    root_is_map = False
    object_value: object | None = None

    def visit(
        path: JSONPath,
        event: JSONEvent,
        value: object | None,
        _scope: JSONScope,
    ) -> None:
        nonlocal root_is_map, object_value
        if path == () and event == "start_map":
            root_is_map = True
        elif path == ("object",):
            if event == "replace":
                object_value = None
            elif event == "scalar":
                object_value = value

    if not project_json_reader(reader, {(), ("object",)}, visit):
        raise ValueError("invalid models health response")
    return root_is_map and object_value == "list"


def _project_root_map(reader: BinaryIO) -> bool:
    root_is_map = False

    def visit(
        path: JSONPath,
        event: JSONEvent,
        _value: object | None,
        _scope: JSONScope,
    ) -> None:
        nonlocal root_is_map
        if path == () and event in {"start_map", "start_array", "scalar"}:
            root_is_map = event == "start_map"

    if not project_json_reader(reader, {()}, visit):
        raise ValueError("invalid JSON response")
    return root_is_map


# Where an HTTP error body that matched none of its protocol's envelopes may
# still carry one: Google answers its REST and OpenAI-compatible endpoints with
# the RPC envelope wrapped in a one-element array.
_HTTP_ERROR_ENVELOPE_PATHS: tuple[ErrorEnvelopePath, ...] = (("error",), ("*", "error"))


def _project_raw_error_fields(
    reader: BinaryIO,
    envelope_paths: tuple[ErrorEnvelopePath, ...] = (("error",),),
) -> tuple[str | None, str | None, tuple[str, ...]]:
    fields = ("type", "code", "status")
    selected_paths = {
        path
        for envelope_path in envelope_paths
        for path in (envelope_path, *((*envelope_path, field) for field in fields))
    }
    maps: set[ErrorEnvelopePath] = set()
    values: dict[JSONPath, object] = {}

    def visit(
        path: JSONPath,
        event: JSONEvent,
        value: object | None,
        _scope: JSONScope,
    ) -> None:
        for envelope_path in envelope_paths:
            if path == envelope_path:
                if event == "replace":
                    maps.discard(envelope_path)
                    for field in fields:
                        values.pop((*envelope_path, field), None)
                elif event == "start_map":
                    maps.add(envelope_path)
                elif event == "start_array":
                    maps.discard(envelope_path)
            elif path in {(*envelope_path, field) for field in fields}:
                if event == "replace":
                    values.pop(path, None)
                elif event == "scalar":
                    values[path] = value

    if not project_json_reader(reader, selected_paths, visit):
        return None, None, ()
    types = [
        code
        for path in envelope_paths
        if path in maps
        if (code := _safe_error_code(values.get((*path, "type")))) is not None
    ]

    def envelope_code(path: ErrorEnvelopePath) -> str | None:
        value = values.get((*path, "code"))
        if type(value) is int and isinstance(values.get((*path, "status")), str):
            # A Google RPC envelope names its class by HTTP status, as native Gemini errors do.
            value = GOOGLE_ERROR_STATUS_MACHINE_CODES.get(value)
        return _safe_error_code(value)

    codes = [
        code
        for path in envelope_paths
        if path in maps
        if (code := envelope_code(path)) is not None
    ]
    candidates = tuple(dict.fromkeys((*types, *codes)))
    return types[0] if types else None, codes[0] if codes else None, candidates


class _ResponseTooLarge(Exception):
    """A response grew past the bound its request protocol sets."""


class _ReadDeadline(asyncio.TimeoutError):
    """Our explicit read budget elapsed, not a transport's own timeout."""


async def _await_engine_io(awaitable: Awaitable[_IOResult], *, timeout: float | None) -> _IOResult:
    """Bound one I/O wait without losing owner cancellation to a completed read.

    Python 3.10/3.11 wait_for can swallow cancellation if its inner task has
    just completed. wait keeps owner cancellation authoritative; we still own
    and drain the I/O task before its session or response can be closed.
    """

    if timeout is None:
        return await awaitable
    operation = asyncio.ensure_future(awaitable)
    try:
        done, _ = await asyncio.wait({operation}, timeout=timeout)
        if not done:
            raise _ReadDeadline
        return operation.result()
    except BaseException:
        operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
        raise


async def _read_content_chunk(
    content: aiohttp.StreamReader,
    *,
    timeout: float | None,
) -> bytes:
    """Read one engine chunk, optionally applying a caller-owned idle bound."""

    return await _await_engine_io(content.read(_STREAM_CHUNK_BYTES), timeout=timeout)


async def _read_response_into(
    content: aiohttp.StreamReader,
    target: _StreamPrelude,
    *,
    max_bytes: int | None = None,
) -> None:
    received = 0
    while chunk := await content.read(_STREAM_CHUNK_BYTES):
        received += len(chunk)
        if max_bytes is not None and received > max_bytes:
            # Stop reading: what is past the bound is never written anywhere.
            raise _ResponseTooLarge
        await target.write_async(chunk)


async def _read_stream_prelude(
    *,
    response: aiohttp.ClientResponse,
    first: bytes,
    prelude: _StreamPrelude,
    wire_state: ProtocolSSEState,
    source: SourceRecord,
    model_id: str,
    read_timeout: float | None,
    response_correlation_ids: tuple[tuple[str, str], ...] = (),
) -> RawCallOutcome | None:
    """Buffer transport metadata until the sole first-model-output fact.

    The tracker belongs to the caller: this coroutine can also end by raising a
    transport error, and what the wire reported before that has to survive the
    raise for the call to be metered.
    """

    await _received(first, prelude=prelude, wire_state=wire_state)
    while not wire_state.model_output_started:
        outcome = _observed_stream_terminal_outcome(
            wire_state,
            source,
            model_id,
            response.status,
        )
        if outcome is not None:
            return replace(outcome, response_correlation_ids=response_correlation_ids)
        chunk = await _read_content_chunk(response.content, timeout=read_timeout)
        if not chunk:
            completion = _observed_stream_terminal_outcome(
                wire_state,
                source,
                model_id,
                response.status,
            )
            if completion is not None:
                return replace(completion, response_correlation_ids=response_correlation_ids)
            return _prelude_ended_outcome(
                source, model_id, response.status, response_correlation_ids=response_correlation_ids,
            )
        await _received(chunk, prelude=prelude, wire_state=wire_state)
    return None


async def _received(
    chunk: bytes,
    *,
    prelude: _StreamPrelude,
    wire_state: ProtocolSSEState,
) -> None:
    """Observe delivered bytes, then retain their exact replay without truncation."""

    await wire_state.observe_async(chunk)
    await prelude.write_async(chunk)


def _prelude_ended_outcome(
    source: SourceRecord,
    model_id: str,
    http_status: int,
    response_correlation_ids: tuple[tuple[str, str], ...] = (),
) -> RawCallOutcome:
    return _outcome(
        kind=RawOutcomeKind.NETWORK_ERROR,
        source=source,
        model_id=model_id,
        http_status=http_status,
        message="upstream stream ended before model output",
        response_correlation_ids=response_correlation_ids,
    )


async def _response_stream(
    *,
    response: aiohttp.ClientResponse,
    session: aiohttp.ClientSession,
    prelude: _StreamPrelude,
    source: SourceRecord,
    model_id: str,
    protocol: str,
    read_timeout: float | None,
    outcome_future: asyncio.Future[RawCallOutcome],
    wire_state: ProtocolSSEState,
    response_correlation_ids: tuple[tuple[str, str], ...] = (),
    on_transport_done: Callable[[], None] | None = None,
) -> AsyncIterator[bytes]:
    outcome: RawCallOutcome | None = None
    try:
        async for chunk in prelude.chunks():
            yield chunk
        prelude.close()
        while chunk := await _read_content_chunk(response.content, timeout=read_timeout):
            if chunk:
                await wire_state.observe_async(chunk)
                yield chunk
        outcome = _observed_stream_terminal_outcome(
            wire_state,
            source,
            model_id,
            response.status,
        )
        if outcome is None:
            outcome = _outcome(
                kind=RawOutcomeKind.NETWORK_ERROR,
                source=source,
                model_id=model_id,
                http_status=response.status,
                message="upstream stream ended before a protocol terminal event",
                stream_started=wire_state.model_output_started,
            )
    except asyncio.TimeoutError as exc:
        outcome = _observed_stream_terminal_outcome(
            wire_state,
            source,
            model_id,
            response.status,
        )
        if outcome is None:
            logger.warning(
                "Model Hub engine stream for source %s timed out after model output: %s", source.source_id, exc,
            )
            outcome = _outcome(
                kind=RawOutcomeKind.TIMEOUT,
                source=source,
                model_id=model_id,
                http_status=response.status,
                message="upstream response timed out after streaming started",
                stream_started=wire_state.model_output_started,
            )
    except (aiohttp.ClientError, OSError) as exc:
        outcome = _observed_stream_terminal_outcome(
            wire_state,
            source,
            model_id,
            response.status,
        )
        if outcome is not None:
            logger.debug("ignoring transport error after protocol terminal marker")
        else:
            outcome = _outcome(
                kind=RawOutcomeKind.NETWORK_ERROR,
                source=source,
                model_id=model_id,
                http_status=response.status,
                error_code="engine_down",
                os_errno=local_os_errno(exc),
                message="upstream response failed after streaming started",
                stream_started=wire_state.model_output_started,
            )
    finally:
        if outcome is None:
            outcome = _observed_stream_terminal_outcome(
                wire_state,
                source,
                model_id,
                response.status,
            )
        if outcome is not None:
            outcome = replace(outcome, response_correlation_ids=response_correlation_ids)
        prelude.close()
        response.close()
        try:
            await session.close()
        finally:
            if on_transport_done is not None:
                on_transport_done()
        if outcome is not None and not outcome_future.done():
            if wire_state.model_output_started:
                outcome = replace(outcome, recovery_verified=True)
            outcome_future.set_result(outcome)


def _observed_stream_terminal_outcome(
    wire_state: ProtocolSSEState,
    source: SourceRecord,
    model_id: str,
    http_status: int,
) -> RawCallOutcome | None:
    observation = wire_state.terminal_observation()
    outcome = _reduce_protocol_observation(
        observation,
        source=source,
        model_id=model_id,
        http_status=http_status,
        stream_started=wire_state.model_output_started,
        streamed=True,
    )
    if outcome is not None and http_status == 200 and wire_state.responses_transport_failure:
        return replace(outcome, responses_transport_failure=True)
    return outcome


def _reduce_protocol_observation(
    observation: ProtocolObservation | None,
    *,
    source: SourceRecord,
    model_id: str,
    http_status: int | None,
    stream_started: bool,
    response_correlation_ids: tuple[tuple[str, str], ...] = (),
    streamed: bool = False,
) -> RawCallOutcome | None:
    """Sole conversion from protocol observations to runtime call outcomes.

    Every branch carries the observation's token report onward, including the
    error ones: a vendor that reported tokens billed for them whether or not the
    response ended well, and this is the only hop where a call that settles
    without ever handing its body downstream can still report them.
    """

    if observation is None or observation.outcome is None:
        return None
    if observation.outcome == "served":
        return _outcome(
            kind=RawOutcomeKind.SUCCESS,
            source=source,
            model_id=model_id,
            http_status=http_status,
            stream_started=stream_started,
            response_correlation_ids=response_correlation_ids,
            usage=observation.usage,
            recovery_verified=observation.recovery_verified,
            hosted_tools=observation.hosted_tools,
            served_tier=observation.served_tier,
        )
    if observation.outcome == "failed_terminal":
        projected_types = tuple(
            code
            for value in observation.error_type_candidates
            if (code := _safe_error_code(value)) is not None
        )
        projected_codes = tuple(
            code
            for value in observation.error_code_candidates
            if (code := _safe_error_code(value)) is not None
        )
        if projected_types or projected_codes:
            error_type = projected_types[0] if projected_types else None
            error_code = projected_codes[0] if projected_codes else None
            candidates = tuple(dict.fromkeys((*projected_types, *projected_codes)))
        else:
            error_type, error_code, candidates = _raw_error_fields(
                observation.error_payload or b"",
                observation.error_envelope_paths,
            )
        upstream_detail = (
            bounded_diagnostic_detail(observation.error_message)
            if observation.error_message is not None
            else _upstream_error_detail(
                observation.error_payload or b"",
                observation.error_envelope_paths or (("error",),),
            )
        )
        observed_thread_fields = (
            thread_error_fields(
                400 if http_status == 200 else http_status,
                observation.error_payload or b"",
                message=observation.error_message,
            )
            if source.protocol == "anthropic" else {}
        )
        # The thread code is a protocol receipt, not a general Model Hub
        # diagnostic code. Check the wire fact before the latter allowlist.
        if (
            source.protocol == "anthropic" and http_status in (200, 400, 404)
            and THREAD_UNSUPPORTED in observation.error_code_candidates
        ):
            observed_thread_fields["error_code"] = THREAD_UNSUPPORTED
        if observed_thread_fields.get("error_code") == THREAD_UNSUPPORTED:
            # The adapter gets a closed code in the Hub receipt. Do not store
            # or display arbitrary provider text from this error.
            upstream_detail = None
        thread_fields = observed_thread_fields if not (
            stream_started or (http_status == 200 and observation.usage is not None)
        ) else {}
        if (
            http_status is not None and http_status >= 500
            and observation.error_payload
            and _engine_transport_failure(observation.error_payload, observation.error_envelope_paths)
        ):
            # The generic type is the engine's label for its own failure, so no
            # machine code is carried that could outrank the network fact. Its
            # status is the engine's too: no upstream answered.
            return _outcome(
                kind=RawOutcomeKind.NETWORK_ERROR,
                source=source,
                model_id=model_id,
                message="engine could not reach the upstream",
                stream_started=stream_started,
                response_correlation_ids=response_correlation_ids,
                usage=observation.usage,
                recovery_verified=observation.recovery_verified,
                upstream_detail=upstream_detail,
            )
        outcome = _outcome(
            kind=RawOutcomeKind.HTTP_ERROR,
            source=source,
            model_id=model_id,
            http_status=http_status,
            error_type=error_type,
            error_code=error_code,
            error_candidates=candidates,
            engine_auth_unavailable=(http_status == 503 and display_body(
                observation.error_payload or b"", (), status=503,
            )[0].credential_error == "auth_unavailable"),
            upstream_policy_code=next(
                (code for code in observation.error_code_candidates if code in UPSTREAM_POLICY_CODES), None
            ),
            message=observation.message or "upstream returned a protocol error event",
            stream_started=stream_started,
            response_correlation_ids=response_correlation_ids,
            usage=observation.usage,
            recovery_verified=observation.recovery_verified,
            upstream_detail=upstream_detail,
            thread_error_fields=tuple(thread_fields.items()),
            dropped_stream=_is_dropped_stream(http_status, observation, streamed=streamed),
            rejection=_upstream_rejection(
                http_status,
                stream_started,
                error_code,
                error_type,
                observation.error_payload or b"",
                observation.error_envelope_paths or (("error",),),
                observation.error_message,
                observation.error_code_candidates,
            ),
        )
        if observation.quota_reset_advice is None:
            return outcome
        # An error inside an accepted response has no header receipt: its reset counts from the frame that named it.
        return replace(
            outcome, quota_reset_advice=observation.quota_reset_advice,
            response_received_at=observation.quota_observed_at or datetime.now(timezone.utc),
        )
    return _outcome(
        kind=RawOutcomeKind.PROTOCOL_ERROR,
        source=source,
        model_id=model_id,
        http_status=http_status,
        message=observation.message or "upstream emitted invalid protocol data",
        stream_started=stream_started,
        response_correlation_ids=response_correlation_ids,
        usage=observation.usage,
        recovery_verified=observation.recovery_verified,
    )


def _is_dropped_stream(http_status: int | None, observation: ProtocolObservation, *, streamed: bool) -> bool:
    """Whether the engine itself reports a lost connection, in one of its own shapes.

    Any other class, words or status (an overload, a 5xx) are a verdict of their own and keep their rest.
    """

    # A root ``type: error`` selects the envelope and names no class.
    types = tuple(value for value in observation.error_type_candidates if value != "error")
    shape = types, observation.error_code_candidates
    if shape == (("server_error",), (_DROPPED_STREAM_CODE,)):
        return http_status == 408 or (streamed and http_status == 200)
    return (
        streamed and http_status == 200 and shape in _ENGINE_STREAM_CLASSES
        and _ENGINE_STREAM_LOST.fullmatch(observation.error_message or "") is not None
    )


def _engine_transport_failure(payload: bytes, envelope_paths: tuple[ErrorEnvelopePath, ...]) -> bool:
    """Whether an error body is exactly the engine's own envelope for a transport failure.

    An upstream that answered adds its own fields (a request id, a specific code),
    so only a body equal to one of the engine's two shapes qualifies.
    """

    try:
        document = json.loads(payload)
    except (UnicodeDecodeError, ValueError):
        return False
    for path in envelope_paths or (("error",),):
        message: object = document
        for key in (*path, "message"):
            message = message.get(key) if isinstance(message, dict) else None
        if not isinstance(message, str) or not _ENGINE_TRANSPORT_FAILURE.search(message):
            continue
        if document in (
            {"type": "error", "error": {"type": "api_error", "message": message}},
            {"error": {"type": "server_error", "code": "internal_server_error", "message": message}},
        ):
            return True
    return False


def _protocol_error_outcome(
    observation: ProtocolObservation,
    source: SourceRecord,
    model_id: str,
    http_status: int | None,
    stream_started: bool,
) -> RawCallOutcome:
    outcome = _reduce_protocol_observation(
        observation,
        source=source,
        model_id=model_id,
        http_status=http_status,
        stream_started=stream_started,
    )
    assert outcome is not None and outcome.kind is RawOutcomeKind.PROTOCOL_ERROR
    return outcome


def completed_handle(outcome: RawCallOutcome, *, observed: ProtocolSSEState | None = None) -> EngineInvokeHandle:
    future = asyncio.get_running_loop().create_future()
    future.set_result(outcome)
    return EngineInvokeHandle(stream=None, outcome=future, observed=observed)


def buffered_prelude_handle(
    prelude: _StreamPrelude,
    outcome: RawCallOutcome,
    observed: ProtocolSSEState | None,
) -> EngineInvokeHandle:
    async def body() -> AsyncIterator[bytes]:
        try:
            async for chunk in prelude.chunks():
                yield chunk
        finally:
            prelude.close()

    async def close() -> None:
        prelude.close()

    future = asyncio.get_running_loop().create_future()
    future.set_result(outcome)
    return EngineInvokeHandle(
        stream=body(),
        outcome=future,
        stream_closer=close,
        observed=observed,
    )


def _outcome(
    *,
    kind: RawOutcomeKind,
    source: SourceRecord | None,
    model_id: str,
    source_id: str | None = None,
    http_status: int | None = None,
    error_code: str | None = None,
    error_type: str | None = None,
    error_candidates: tuple[str, ...] = (),
    upstream_policy_code: str | None = None,
    message: str | None = None,
    stream_started: bool = False,
    usage: ProtocolUsageReport | None = None,
    recovery_verified: bool = False,
    response_correlation_ids: tuple[tuple[str, str], ...] = (),
    upstream_detail: str | None = None,
    os_errno: int | None = None,
    thread_error_fields: tuple[tuple[str, str], ...] = (),
    rejection: UpstreamRejection | None = None,
    hosted_tools: frozenset[str] = frozenset(),
    served_tier: ServedTier | None = None,
    local_model_unregistered: bool = False,
    engine_still_starting: bool = False,
    engine_auth_unavailable: bool = False,
    dropped_stream: bool = False,
) -> RawCallOutcome:
    return RawCallOutcome(
        kind=kind,
        http_status=http_status,
        error_code=error_code,
        redacted_message=message,
        stream_started=stream_started,
        model_id=model_id,
        source_id=source.source_id if source is not None else source_id or "unknown",
        error_type=error_type,
        error_candidates=error_candidates,
        upstream_policy_code=upstream_policy_code,
        usage=usage,
        recovery_verified=recovery_verified,
        response_correlation_ids=response_correlation_ids,
        upstream_detail=upstream_detail,
        os_errno=os_errno,
        thread_error_fields=thread_error_fields,
        rejection=rejection,
        hosted_tools=hosted_tools,
        served_tier=served_tier,
        local_model_unregistered=local_model_unregistered,
        engine_still_starting=engine_still_starting,
        engine_auth_unavailable=engine_auth_unavailable,
        dropped_stream=dropped_stream,
    )


def _endpoint_for_protocol(protocol: str) -> str:
    if protocol == "anthropic":
        return "/v1/messages"
    if protocol == "openai_responses":
        return "/v1/responses"
    if protocol == "openai_chat":
        return "/v1/chat/completions"
    raise ValueError("unsupported source protocol")


def _raw_error_fields(
    payload: bytes,
    envelope_paths: tuple[ErrorEnvelopePath, ...] = (("error",),),
) -> tuple[str | None, str | None, tuple[str, ...]]:
    return _project_raw_error_fields(io.BytesIO(payload), envelope_paths)


def _upstream_error_detail(
    payload: bytes,
    envelope_paths: tuple[ErrorEnvelopePath, ...],
    *,
    secret: str | None = None,
) -> str | None:
    """Project the first envelope's ``message`` as bounded, redacted display text.

    Credentialed discovery bounds the body before calling this with its exact
    secret. Decode those messages losslessly so JSON escaping or truncation
    cannot hide the credential from redaction, then apply the display bound.
    """

    message_paths = tuple((*path, "message") for path in envelope_paths)
    values: dict[JSONPath, str] = {}

    def visit(
        path: JSONPath,
        event: JSONEvent,
        value: object | None,
        _scope: JSONScope,
    ) -> None:
        if event == "replace":
            values.pop(path, None)
        elif event == "scalar" and isinstance(value, str):
            values[path] = value

    if not payload or not project_json_reader(
        io.BytesIO(payload), message_paths, visit,
        lossless_string_paths=message_paths if secret else (),
    ):
        return None
    for path in message_paths:
        message = values.get(path, "")
        if secret:
            message = message.replace(secret, "[redacted]")
        text = bounded_diagnostic_detail(message)
        if text:
            return text
    return None


_REJECTION_TOKEN = re.compile(r"[A-Za-z0-9_.\[\]-]{1,64}")
_REJECTION_MESSAGE_SCAN_CHARS = 2000
_INVALID_VALUE_MESSAGE = re.compile(r"Invalid value: '([A-Za-z0-9_.-]{1,64})'")
_UNSUPPORTED_TOOL_TYPE_MESSAGE = re.compile(r"Unsupported tool type: ([A-Za-z0-9_.-]{1,64})")
# Anthropic puts both names in backticks ("Invalid `encrypted_content` in `search_result` block"); a relay may not.
_INVALID_ENCRYPTED_CONTENT_MESSAGE = re.compile(r"Invalid `?encrypted_content`? in `?([a-z_]{1,64})`? block")
# Gemini's refusal of Google Search on a model that cannot run it next to functions (measured 2026-10-27 on
# gemini-2.5-flash and gemini-3-pro-image-preview: "Tool call context circulation is not enabled for models/…"),
# named by the overlay's declaration type.
_GOOGLE_SEARCH_REFUSAL_MESSAGE = re.compile(r"Tool call context circulation is not enabled")
# Gemini's refusal of a thinking level its model does not take (measured 2026-12-16 on gemini-4-carbon: "Thinking level
# XHIGH is not supported for this model"). It names the level in Google's enum case; the wire sends it lower-cased.
_GOOGLE_THINKING_LEVEL_MESSAGE = re.compile(r"Thinking level ([A-Za-z_]{1,32}) is not supported")


# OpenAI's code for a history another account encrypted (openai/codex#13724), and the name the engine gives it on the
# way (``codexStatusErrorClassification``). A fact of the wire that only ``_upstream_rejection`` reads: no routing rule,
# no diagnostic code that is kept or shown.
_FOREIGN_HISTORY_CODES = frozenset({"invalid_encrypted_content", "thinking_signature_invalid"})
_WIRE_ERROR_CODES = UPSTREAM_DIAGNOSTIC_CODES | _FOREIGN_HISTORY_CODES | {_DROPPED_STREAM_CODE}


def _upstream_rejection(
    http_status: int | None,
    stream_started: bool,
    error_code: str | None,
    error_type: str | None,
    payload: bytes,
    envelope_paths: tuple[ErrorEnvelopePath, ...],
    message: str | None,
    codes: tuple[str, ...] = (),
) -> UpstreamRejection | None:
    """Project a 400 before output into the closed tokens the evidence rules read.

    The machine code and type come from the one extractor (``_raw_error_fields``
    and its projection); this adds only the first envelope's ``param`` and the
    single token each recognized message names. The prose itself never leaves.
    """

    if http_status != 400 or stream_started:
        return None
    names = ("param", "message")
    paths = tuple((*path, name) for path in envelope_paths for name in names)
    values: dict[JSONPath, str] = {}

    def visit(path: JSONPath, event: JSONEvent, value: object | None, _scope: JSONScope) -> None:
        if event == "replace":
            values.pop(path, None)
        elif event == "scalar" and isinstance(value, str):
            values[path] = value

    if payload:
        project_json_reader(io.BytesIO(payload), paths, visit)
    envelope = next(
        (path for path in envelope_paths if any((*path, name) in values for name in names)),
        None,
    )
    fields = {name: values.get((*envelope, name)) for name in names} if envelope is not None else {}
    text = (fields.get("message") or message or "")[:_REJECTION_MESSAGE_SCAN_CHARS]

    def token(value: object) -> str | None:
        return value if isinstance(value, str) and _REJECTION_TOKEN.fullmatch(value) else None

    def named(pattern: re.Pattern[str]) -> str | None:
        found = pattern.search(text)
        return found.group(1) if found else None

    return UpstreamRejection(
        status=400,
        code=token(error_code),
        error_type=token(error_type),
        param=token(fields.get("param")),
        invalid_value=named(_INVALID_VALUE_MESSAGE) or (named(_GOOGLE_THINKING_LEVEL_MESSAGE) or "").lower() or None,
        unsupported_tool_type=named(_UNSUPPORTED_TOOL_TYPE_MESSAGE) or (
            "google_search" if _GOOGLE_SEARCH_REFUSAL_MESSAGE.search(text) else None
        ),
        invalid_encrypted_content_block=named(_INVALID_ENCRYPTED_CONTENT_MESSAGE),
        foreign_encrypted_content=not _FOREIGN_HISTORY_CODES.isdisjoint(codes),
    )


def _upstream_reset_advice(
    payload: bytes,
    envelope_paths: tuple[ErrorEnvelopePath, ...],
) -> str | None:
    """Project a usage cap's own reset as Retry-After advice, in that header's syntax.

    A ChatGPT subscription past its cap answers 429 ``usage_limit_reached`` with
    ``resets_at`` (Unix seconds) and ``resets_in_seconds`` in the error envelope
    and no header. The first becomes an HTTP-date and the second delay-seconds;
    L2 validates either exactly like the header. Only that envelope's reset is
    advice: the same field names in any other error say nothing about when the
    Source can serve again.
    """

    fields = ("type", "resets_at", "resets_in_seconds")
    reset_paths = tuple((*path, field) for path in envelope_paths for field in fields)
    values: dict[JSONPath, object] = {}

    def visit(
        path: JSONPath,
        event: JSONEvent,
        value: object | None,
        _scope: JSONScope,
    ) -> None:
        if event == "replace":
            values.pop(path, None)
        elif event == "scalar":
            values[path] = value

    if not payload or not project_json_reader(io.BytesIO(payload), reset_paths, visit):
        return None
    for path in envelope_paths:
        if values.get((*path, "type")) != "usage_limit_reached":
            continue
        resets_at = values.get((*path, "resets_at"))
        if type(resets_at) is int and resets_at > 0:
            try:
                return format_datetime(datetime.fromtimestamp(resets_at, timezone.utc), usegmt=True)
            except (OverflowError, OSError, ValueError):
                pass
        resets_in_seconds = values.get((*path, "resets_in_seconds"))
        if type(resets_in_seconds) is int and resets_in_seconds >= 0:
            return str(resets_in_seconds)
    return None


def _safe_error_code(value: object) -> str | None:
    if not isinstance(value, str) or value not in UPSTREAM_MACHINE_ERROR_CODES:
        return None
    return value
