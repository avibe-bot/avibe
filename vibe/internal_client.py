"""HTTP clients for the Controller's cross-platform control IPC.

C5 of Plan 2 (see ``docs/plans/workbench-dispatch-architecture.md``).
The UI server runs as its own subprocess; this module is how it reaches
``core.internal_server`` to start agent turns and observe their lifecycle.

Single responsibility: keep all the endpoint discovery / httpx-transport /
SSE-parsing boilerplate out of the UI route bodies. Routes call
``dispatch_async(...)`` to start a fire-and-forget turn (the reply arrives over
the persistent ``message.new`` session stream, not the response),
``stream_events(...)`` to subscribe to the controller's event feed, and
``cancel_dispatch`` / ``send_now`` / ``turn_state`` / ``health`` for the
turn-control surface — each raising ``InternalServerUnavailable`` so the route
can degrade gracefully.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import socket
import stat
import sys
import weakref
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Optional

from core import control_ipc
from core.mobile_health_contract import MobileError

if TYPE_CHECKING:
    import httpx
    from vibe._unix_http import UnixResponse

logger = logging.getLogger(__name__)
_OWNER_ONLY_SOCKET_MODES = frozenset({0o600, 0o700})
_CHECK_POSIX_SOCKET_MODE = os.name != "nt"

# A transport deadline shorter than the operation it wraps turns a slow
# success into a reported failure while the controller keeps working, and
# leaves the caller free to retry into the unfinished operation. Both of these
# must therefore stay outside the bound of the work they wait on;
# ``tests/test_internal_client_timeouts.py`` asserts the relationship against
# the sources below rather than trusting these numbers to stay in step.
#

class InternalServerUnavailable(Exception):
    """Raised when the dispatch socket cannot be reached before acceptance."""


class InternalServerTimeout(Exception):
    """Raised when the internal server accepts a probe but does not answer in time."""


class BrowserChannelRouteUnavailable(MobileError):
    """The authenticated private request never reached a browser IPC handler."""

    def __init__(self):
        super().__init__("device_channel_not_ready", 404)


def __getattr__(name: str) -> Any:
    # Preserve module-qualified transport overrides without loading httpx on CLI startup.
    if name == "httpx":
        import httpx
        return httpx
    raise AttributeError(name)


def default_socket_path() -> Path:
    """Mirror ``core.internal_server.default_socket_path`` without an
    import cycle.

    ``core.internal_server`` lives in the controller process and we
    deliberately don't import controller-side modules from the UI
    server. Duplicating the one-line path-derivation keeps the
    boundaries clean.
    """

    return control_ipc.default_unix_socket_path()


def _platform_name() -> str:
    return os.name


def _resolve_endpoint(socket_path: Optional[Path]) -> control_ipc.ControlIpcClientEndpoint:
    platform_name = _platform_name()
    if socket_path is not None or platform_name != "nt":
        return control_ipc.ControlIpcClientEndpoint(
            transport="unix",
            socket_path=_verified_socket_path(socket_path),
        )
    try:
        endpoint = control_ipc.resolve_client_endpoint(
            platform_name=platform_name,
            socket_path=socket_path,
        )
    except control_ipc.ControlIpcDescriptorError as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return endpoint


async def _resolve_endpoint_async(
    socket_path: Optional[Path],
) -> control_ipc.ControlIpcClientEndpoint:
    """Keep endpoint discovery and filesystem checks off the UI event loop."""

    import asyncio

    return await asyncio.to_thread(_resolve_endpoint, socket_path)


def _async_transport(endpoint: control_ipc.ControlIpcClientEndpoint) -> httpx.AsyncBaseTransport:
    import httpx

    if endpoint.transport == "unix":
        return httpx.AsyncHTTPTransport(uds=str(endpoint.socket_path))
    return httpx.AsyncHTTPTransport()


def _sync_transport(endpoint: control_ipc.ControlIpcClientEndpoint) -> httpx.BaseTransport:
    import httpx

    if endpoint.transport == "unix":
        return httpx.HTTPTransport(uds=str(endpoint.socket_path))
    return httpx.HTTPTransport()


def _sync_request(
    endpoint: control_ipc.ControlIpcClientEndpoint,
    method: str,
    path: str,
    *,
    timeout: float | None,
    connect: float,
    payload: dict[str, Any] | None = None,
    content: bytes | None = None,
) -> httpx.Response | UnixResponse:
    """Submit once; distinguish failed connection from loss after submission.

    Cold POSIX commands need only a single HTTP exchange. Keep the existing
    transport (including any overrides) in processes already using httpx and
    for Windows and authenticated TCP endpoints.
    """
    if (
        endpoint.transport == "unix"
        and endpoint.socket_path is not None
        and _platform_name() == "posix"
        and hasattr(socket, "AF_UNIX")
        and "httpx" not in sys.modules
    ):
        from http.client import HTTPException

        from vibe._unix_http import UnixHTTPConnection

        if payload is not None:
            content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        headers = endpoint.headers
        if content is not None:
            headers["Content-Type"] = "application/json"
        connection = UnixHTTPConnection(endpoint.socket_path, connect, timeout)
        try:
            try:
                connection.connect()
            except OSError as exc:
                raise InternalServerUnavailable(str(exc)) from exc
            try:
                return connection.exchange(method, path, content, headers)
            except (OSError, HTTPException) as exc:
                raise InternalServerTimeout(str(exc)) from exc
        finally:
            connection.close()

    import httpx

    try:
        client = httpx.Client(
            transport=_sync_transport(endpoint), base_url=endpoint.base_url, headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=connect),
        )
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    try:
        with client:
            if method == "GET":
                return client.get(path)
            if content is not None:
                return client.post(path, content=content, headers={"Content-Type": "application/json"})
            return client.post(path, json=payload)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerTimeout(str(exc)) from exc


def _validate_response(
    response: httpx.Response | UnixResponse,
    endpoint: control_ipc.ControlIpcClientEndpoint,
) -> None:
    descriptor = endpoint.descriptor
    if descriptor is None:
        return
    if response.status_code == 401:
        raise InternalServerUnavailable("control IPC authentication was rejected")
    response_instance = response.headers.get(control_ipc.CONTROL_IPC_INSTANCE_HEADER)
    if not control_ipc.response_instance_matches(descriptor, response_instance):
        raise InternalServerUnavailable("control IPC response came from a stale instance")


def _verified_socket_path(socket_path: Optional[Path]) -> Path:
    """Return an owner-only controller socket without following filesystem links."""

    return _verified_socket(socket_path)[0]


def _verified_socket(socket_path: Optional[Path]) -> tuple[Path, os.stat_result]:
    target = (socket_path or default_socket_path()).expanduser()
    try:
        info = target.lstat()
    except FileNotFoundError as exc:
        raise InternalServerUnavailable(f"dispatch socket missing at {target}") from exc
    except OSError as exc:
        raise InternalServerUnavailable(f"dispatch socket cannot be inspected at {target}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISSOCK(info.st_mode):
        raise InternalServerUnavailable(f"dispatch socket is unsafe at {target}")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise InternalServerUnavailable(f"dispatch socket owner mismatch at {target}")
    if _CHECK_POSIX_SOCKET_MODE and stat.S_IMODE(info.st_mode) not in _OWNER_ONLY_SOCKET_MODES:
        raise InternalServerUnavailable(f"dispatch socket mode mismatch at {target}")
    return target, info


# An open socket can itself hold the event loop alive. Only active callers and
# the loop's idle timer task own a strong reference, never this registry.
_unary_clients: weakref.WeakValueDictionary[int, _UnaryClient] = weakref.WeakValueDictionary()


_UnaryKey = tuple[control_ipc.ControlIpcClientEndpoint, tuple[int, int, int] | None]


def _resolve_generation(socket_path: Optional[Path]) -> _UnaryKey:
    if socket_path is None and _platform_name() == "nt":
        # Frozen endpoint equality includes host, port, instance ID and bearer token.
        return _resolve_endpoint(None), None
    # Use the same lstat as the owner and mode checks, not a second lookup.
    target, info = _verified_socket(socket_path)
    return control_ipc.ControlIpcClientEndpoint(transport="unix", socket_path=target), (
        info.st_dev, info.st_ino, info.st_ctime_ns,
    )


def _discard_cookies():
    # http.cookiejar also imports urllib.request; only the async pool uses it.
    from http.cookiejar import CookieJar, DefaultCookiePolicy

    class DiscardCookies(DefaultCookiePolicy):
        def set_ok(self, cookie, request) -> bool:
            return False

        def return_ok(self, cookie, request) -> bool:
            return False

    return CookieJar(policy=DiscardCookies())


class _UnaryClient:
    def __init__(self, key: _UnaryKey) -> None:
        import asyncio
        import httpx

        endpoint, _ = key
        self.key = key
        self.client = httpx.AsyncClient(
            transport=_async_transport(endpoint), base_url=endpoint.base_url, headers=endpoint.headers,
            cookies=_discard_cookies(),
        )
        self.active = 0
        self.retired = False
        self.used = False
        loop = asyncio.get_running_loop()
        self.loop = weakref.ref(loop)
        self.last_use = loop.time()
        # Do not keep a request context alive between probes.
        self.reaper = contextvars.Context().run(loop.create_task, self._expire())

    async def _expire(self) -> None:
        import asyncio

        try:
            while True:
                await asyncio.sleep(5)
                if not self.active and asyncio.get_running_loop().time() - self.last_use >= 5:
                    break
        finally:
            # asyncio.run also cancels this task on loop shutdown.
            await self.retire()

    async def retire(self) -> None:
        import asyncio

        if not self.retired:
            self.retired = True
            loop_id = id(self.loop())
            if _unary_clients.get(loop_id) is self:
                _unary_clients.pop(loop_id, None)
            if self.reaper is not asyncio.current_task():
                self.reaper.cancel()
        if not self.active and not self.client.is_closed:
            try:
                await self.client.aclose()
            except Exception:
                # Cleanup must not replace a probe result or abort a new generation.
                logger.debug("Failed to close retired control IPC client", exc_info=True)


async def _unary_get(path: str, socket_path: Optional[Path], timeout: httpx.Timeout) -> httpx.Response:
    """Only health and turn-state GETs share transport. Revalidate on every attempt."""
    import asyncio
    import httpx

    loop = asyncio.get_running_loop()
    for attempt in range(2):
        key = await asyncio.to_thread(_resolve_generation, socket_path)
        endpoint, _ = key
        holder = _unary_clients.get(id(loop))
        previous = None
        if holder is None or holder.loop() is not loop or holder.key != key:
            previous = holder
            holder = _UnaryClient(key)
            _unary_clients[id(loop)] = holder
        holder.active += 1
        reused = holder.used
        try:
            if previous is not None and previous.loop() is loop:
                await previous.retire()
            response = await holder.client.get(path, timeout=timeout)
            _validate_response(response, endpoint)
            holder.used = True
            return response
        except (httpx.TransportError, OSError, InternalServerUnavailable) as exc:
            await holder.retire()
            # Only retry a dropped keep-alive, never an auth failure or timeout.
            dropped = isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError))
            if attempt or not reused or not dropped:
                raise
        finally:
            holder.active -= 1
            holder.last_use = loop.time()
            if holder.retired:
                await holder.retire()


async def stream_dispatch(
    payload: dict[str, Any],
    *,
    socket_path: Optional[Path] = None,
    timeout: float = 1800.0,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """Send a dispatch request and yield the turn's SSE events as they arrive.

    Each yielded tuple is ``(event_name, parsed_data)`` — e.g. ``("turn.start",
    {...})``, ``("turn.chunk", {...})``, ``("turn.end", {...})``. The caller
    re-encodes them for the browser. Raises ``InternalServerUnavailable`` for
    connect-time failures so the caller can degrade.

    NB: the web **Chat** page no longer uses this (it's fire-and-forget +
    ``message.new``); this streaming round-trip backs the **Show-page** dispatch
    flow (``_run_show_event_dispatch`` re-publishes each event as ``show.dispatch``).
    """

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)

    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url, headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=5.0),
        ) as client:
            try:
                stream = client.stream("POST", "/internal/dispatch", json=payload)
            except (httpx.TransportError, OSError) as exc:
                raise InternalServerUnavailable(str(exc)) from exc

            async with stream as resp:
                _validate_response(resp, endpoint)
                if resp.status_code >= 400:
                    detail = await resp.aread()
                    raise InternalServerUnavailable(
                        f"dispatch endpoint returned {resp.status_code}: {detail!r}"
                    )

                current_event: Optional[str] = None
                async for line in resp.aiter_lines():
                    if not line:
                        # Blank line ends an SSE event block; reset the
                        # event-name buffer so a missing ``event:`` field
                        # on the next block defaults to ``message``.
                        current_event = None
                        continue
                    if line.startswith("event:"):
                        current_event = line.split(":", 1)[1].strip()
                    elif line.startswith("data:"):
                        raw = line[5:].lstrip()
                        try:
                            parsed = json.loads(raw)
                        except json.JSONDecodeError:
                            logger.warning("internal_client: invalid SSE data line %r", raw)
                            continue
                        yield (current_event or "message", parsed)
    except InternalServerUnavailable:
        raise
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
async def stream_events(
    *,
    socket_path: Optional[Path] = None,
) -> AsyncIterator[tuple[str, Any]]:
    """Subscribe to the controller's long-lived ``GET /internal/events`` feed.

    Yields ``(event_name, parsed_data)`` for each event, e.g.
    ``("inbox.session.updated", {...inbox row...})``. The read timeout is
    disabled (the connection is meant to stay open); raises
    ``InternalServerUnavailable`` on connect failure so the UI server's
    subscriber loop can back off and reconnect.
    """

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(None, connect=5.0),
        ) as client:
            try:
                stream = client.stream("GET", "/internal/events")
            except (httpx.TransportError, OSError) as exc:
                raise InternalServerUnavailable(str(exc)) from exc

            async with stream as resp:
                _validate_response(resp, endpoint)
                if resp.status_code >= 400:
                    detail = await resp.aread()
                    raise InternalServerUnavailable(
                        f"events endpoint returned {resp.status_code}: {detail!r}"
                    )

                current_event: Optional[str] = None
                async for line in resp.aiter_lines():
                    if not line:
                        current_event = None
                        continue
                    if line.startswith("event:"):
                        current_event = line.split(":", 1)[1].strip()
                    elif line.startswith("data:"):
                        raw = line[5:].lstrip()
                        try:
                            parsed = json.loads(raw)
                        except json.JSONDecodeError:
                            logger.warning("internal_client: invalid SSE data line %r", raw)
                            continue
                        yield (current_event or "message", parsed)
    except InternalServerUnavailable:
        raise
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc


async def publish_event(
    event_type: str,
    data: dict[str, Any],
    *,
    socket_path: Optional[Path] = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Ask the Controller process to publish an allowlisted SSE notification."""

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=2.0),
        ) as client:
            resp = await client.post("/internal/events", json={"type": event_type, "data": data})
            _validate_response(resp, endpoint)
            if resp.status_code >= 400:
                detail = await resp.aread()
                raise InternalServerUnavailable(f"events publish returned {resp.status_code}: {detail!r}")
            return resp.json()
    except InternalServerUnavailable:
        raise
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc


def publish_event_sync(
    event_type: str,
    data: dict[str, Any],
    *,
    socket_path: Optional[Path] = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Synchronous wrapper for CLI/child-process notification publishers."""

    endpoint = _resolve_endpoint(socket_path)
    try:
        resp = _sync_request(endpoint, "POST", "/internal/events", timeout=timeout, connect=2.0,
                             payload={"type": event_type, "data": data})
    except InternalServerTimeout as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    _validate_response(resp, endpoint)
    if resp.status_code >= 400:
        raise InternalServerUnavailable(f"events publish returned {resp.status_code}: {resp.content!r}")
    return resp.json()


def control_request_sync(
    payload: dict[str, Any],
    *,
    timeout: Optional[float],
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Submit once. Only a failed connection or explicit rejection proves no execution.

    ``timeout`` bounds the exchange after connecting; ``None`` waits for the
    service's own bound. Connecting is always bounded.
    """
    from core.control_requests import failure, validate_result

    try:
        content = json.dumps(payload, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        return failure("invalid_control_request", str(exc))
    endpoint = _resolve_endpoint(socket_path)
    try:
        response = _sync_request(endpoint, "POST", "/internal/control", timeout=timeout, connect=5.0, content=content)
    except InternalServerTimeout as exc:
        raise InternalServerTimeout("Control request may have executed; do not replay it") from exc
    # Both are pre-handler refusals: auth middleware, or an older service
    # without this endpoint. Never fall back to direct SQLite or auto-start.
    if response.status_code in {401, 404}:
        return failure("service_unavailable", "The service did not accept this control request")
    try:
        _validate_response(response, endpoint)
        return validate_result(response.json())
    except (InternalServerUnavailable, ValueError) as exc:
        raise InternalServerTimeout("Control response is ambiguous; do not replay the request") from exc


def record_skill_observation_sync(
    observation: dict[str, Any], *, socket_path: Optional[Path] = None,
    timeout: float = 0.25,
) -> dict[str, Any]:
    """Best-effort queue submission; the response is not a durable receipt."""
    endpoint = _resolve_endpoint(socket_path)
    try:
        response = _sync_request(endpoint, "POST", "/internal/skill-observations", timeout=timeout,
                                 connect=timeout, payload=observation)
    except (InternalServerUnavailable, InternalServerTimeout) as exc:
        raise InternalServerUnavailable("Skill observation transport unavailable") from exc
    _validate_response(response, endpoint)
    if response.status_code != 202:
        raise InternalServerUnavailable("Skill observation rejected")
    return response.json()


def computer_use_sync(
    *,
    caller_session_id: str,
    tool: str,
    arguments: dict[str, Any],
    socket_path: Optional[Path] = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Run one Controller-owned Computer Use request for the caller's active Turn.

    The Controller owns the active-Turn check. Once IPC connects, a transport
    failure is acceptance-ambiguous because the driver operation may already
    have completed, so callers receive the same observe-before-retry error as
    a response timeout.
    """

    endpoint = _resolve_endpoint(socket_path)
    payload = {
        "caller_session_id": caller_session_id,
        "tool": tool,
        "arguments": arguments,
    }
    try:
        response = _sync_request(endpoint, "POST", "/internal/computer-use", timeout=timeout, connect=5.0, payload=payload)
    except InternalServerTimeout as exc:
        raise InternalServerTimeout(
            f"Computer Use request may have completed; observe again before retrying: {exc}"
        ) from exc
    _validate_response(response, endpoint)
    body = response.json() if response.content else {}
    if not isinstance(body, dict):
        raise InternalServerUnavailable("computer-use endpoint returned invalid JSON")
    return {"status_code": response.status_code, "body": body}


def mcp_request_sync(
    operation: str,
    payload: dict[str, Any],
    *,
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Run one Controller-owned MCP Hub operation (``core/mcp_hub/runtime.py``).

    The owner bounds every operation itself (connect, call and generation
    timeouts), so the read waits for its definitive answer. Once IPC connected,
    a transport failure is acceptance-ambiguous and raises
    ``InternalServerTimeout``.
    """

    endpoint = _resolve_endpoint(socket_path)
    response = _sync_request(endpoint, "POST", "/internal/mcp", timeout=None, connect=5.0,
                             payload={"operation": operation, "payload": payload})
    _validate_response(response, endpoint)
    body = response.json() if response.content else {}
    if not isinstance(body, dict):
        raise InternalServerUnavailable("mcp endpoint returned invalid JSON")
    return body


async def mcp_request(
    operation: str,
    payload: dict[str, Any],
    *,
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Async twin of :func:`mcp_request_sync` for the Web UI process."""

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    try:
        async with httpx.AsyncClient(
            transport=_async_transport(endpoint),
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(None, connect=5.0),
        ) as client:
            response = await client.post("/internal/mcp", json={"operation": operation, "payload": payload})
            _validate_response(response, endpoint)
    except (httpx.ConnectError, httpx.ConnectTimeout, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except httpx.TransportError as exc:
        raise InternalServerTimeout(str(exc)) from exc
    body = response.json() if response.content else {}
    if not isinstance(body, dict):
        raise InternalServerUnavailable("mcp endpoint returned invalid JSON")
    return body


def resolve_control_endpoint(
    socket_path: Optional[Path] = None,
) -> control_ipc.ControlIpcClientEndpoint:
    """Resolve and verify the Controller endpoint for a private server-side client."""
    return _resolve_endpoint(socket_path)


def resolve_computer_script_endpoint(
    socket_path: Optional[Path] = None,
) -> control_ipc.ControlIpcClientEndpoint:
    """Resolve and verify the Controller endpoint before launching Node."""
    return resolve_control_endpoint(socket_path)


def computer_script_endpoint_payload(endpoint: control_ipc.ControlIpcClientEndpoint) -> dict[str, Any]:
    return control_endpoint_payload(endpoint)


def control_endpoint_payload(
    endpoint: control_ipc.ControlIpcClientEndpoint,
) -> dict[str, Any]:
    """Serialize one already-verified endpoint for a shipped Node client."""

    if endpoint.transport == "unix":
        if endpoint.socket_path is None:
            raise InternalServerUnavailable("control IPC Unix endpoint has no socket")
        return {
            "transport": "unix",
            "socket_path": str(endpoint.socket_path),
        }
    descriptor = endpoint.descriptor
    if descriptor is None:
        raise InternalServerUnavailable("control IPC TCP endpoint has no descriptor")
    return {
        "transport": "tcp",
        "host": descriptor.host,
        "port": descriptor.port,
        "headers": endpoint.headers,
        "instance_id": descriptor.instance_id,
        "instance_header": control_ipc.CONTROL_IPC_INSTANCE_HEADER,
    }


def _computer_script_post_sync(
    endpoint: control_ipc.ControlIpcClientEndpoint,
    path: str,
    payload: dict[str, Any],
    *,
    timeout: float,
) -> dict[str, Any]:
    response = _sync_request(endpoint, "POST", path, timeout=timeout, connect=5.0, payload=payload)
    _validate_response(response, endpoint)
    try:
        body = response.json() if response.content else {}
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InternalServerUnavailable(f"{path} returned invalid JSON") from exc
    if not isinstance(body, dict):
        raise InternalServerUnavailable(f"{path} returned invalid JSON")
    return {"status_code": response.status_code, "body": body}


def computer_script_open_sync(
    *,
    endpoint: control_ipc.ControlIpcClientEndpoint,
    caller_session_id: str,
    timeout_seconds: float,
    request_timeout: float = 10.0,
) -> dict[str, Any]:
    """Open one exact-Turn-bound script connection."""

    return _computer_script_post_sync(
        endpoint,
        "/internal/computer-script/open",
        {
            "caller_session_id": caller_session_id,
            "timeout_seconds": timeout_seconds,
        },
        timeout=request_timeout,
    )


def computer_script_close_sync(
    *,
    endpoint: control_ipc.ControlIpcClientEndpoint,
    connection_token: str,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Best-effort close for a script connection known to the Python runner."""

    return _computer_script_post_sync(
        endpoint,
        "/internal/computer-script/close",
        {"connection_token": connection_token},
        timeout=timeout,
    )


def computer_js_client_timeout_seconds() -> float:
    """How long the CLI waits for one js call: never less than the Controller lease."""

    from core.computer_cli import (
        COMPUTER_JS_CLIENT_MARGIN_SECONDS,
        COMPUTER_JS_CONNECTION_LEASE_SECONDS,
    )

    return COMPUTER_JS_CONNECTION_LEASE_SECONDS + COMPUTER_JS_CLIENT_MARGIN_SECONDS


def computer_js_eval_sync(
    *,
    caller_session_id: str,
    code: str,
    timeout_ms: int,
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Run one call in the caller Session's persistent JavaScript kernel.

    The Controller settles every admitted call inside its connection lease, so
    the client waits for that lease plus a margin.
    """

    return _computer_script_post_sync(
        _resolve_endpoint(socket_path),
        "/internal/computer-js/eval",
        {
            "caller_session_id": caller_session_id,
            "code": code,
            "timeout_ms": timeout_ms,
        },
        timeout=computer_js_client_timeout_seconds(),
    )


def computer_js_reset_sync(
    *,
    caller_session_id: str,
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Discard the caller Session's JavaScript kernel and its bindings."""

    return _computer_script_post_sync(
        _resolve_endpoint(socket_path),
        "/internal/computer-js/reset",
        {"caller_session_id": caller_session_id},
        timeout=10.0,
    )


async def dispatch_async(
    payload: dict[str, Any],
    *,
    socket_path: Optional[Path] = None,
    timeout: float | None = 10.0,
) -> dict[str, Any]:
    """Start a fire-and-forget turn on the controller and return immediately.

    Hits ``POST /internal/dispatch_async``: the controller starts the turn and
    responds ``202`` right away (the reply arrives over the persistent
    ``message.new`` session stream, not this response). Returns
    ``{"status_code", "body"}`` so the caller can distinguish a started turn
    from one accepted into the shared queue. A pre-connect failure raises
    ``InternalServerUnavailable``; a post-connect timeout raises
    ``InternalServerTimeout`` because acceptance is unknown.
    """

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=5.0),
        ) as client:
            resp = await client.post("/internal/dispatch_async", json=payload)
            _validate_response(resp, endpoint)
    except (httpx.ConnectError, httpx.ConnectTimeout, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except httpx.TimeoutException as exc:
        # Once the socket connected, a timeout is acceptance-unknown: the
        # controller request may still settle the durable reservation.
        raise InternalServerTimeout(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def archive_session(session_id: str, *, socket_path: Optional[Path] = None) -> dict[str, Any]:
    """Await accepted archive completion, without a transport reporting deadline."""
    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(None, connect=5.0),
        ) as client:
            resp = await client.post("/internal/sessions/archive", json={"session_id": session_id})
            _validate_response(resp, endpoint)
    except (httpx.ConnectError, httpx.ConnectTimeout, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except httpx.TimeoutException as exc:
        raise InternalServerTimeout(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def connected_accounts() -> dict[str, Any]:
    """Read live adapters over the instance-fenced control socket; no persisted fallback."""
    import httpx

    endpoint = await _resolve_endpoint_async(None)
    async with httpx.AsyncClient(
        transport=_async_transport(endpoint), base_url=endpoint.base_url, headers=endpoint.headers, timeout=1.0,
    ) as client:
        response = await client.get("/internal/platforms/connected-accounts")
        _validate_response(response, endpoint)
        response.raise_for_status()
        return response.json()


def notify_dm_names_cleared(platform: str, user_ids: list[str]) -> None:
    """Ask the transport owner to schedule lookups, never wait for the IM service."""
    endpoint = _resolve_endpoint(None)
    path = "/internal/dm-names-cleared"
    response = _sync_request(endpoint, "POST", path, timeout=0.5, connect=0.5,
                             payload={"platform": platform, "user_ids": user_ids})
    _validate_response(response, endpoint)
    if not 200 <= response.status_code < 300:
        # This UI hint exposes HTTPStatusError directly, unlike CLI publishers.
        import httpx

        if not isinstance(response, httpx.Response):
            response = httpx.Response(response.status_code, content=response.content,
                                      request=httpx.Request("POST", endpoint.base_url + path))
        response.raise_for_status()


async def reconcile_platforms(
    *,
    socket_path: Optional[Path] = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Ask the controller to hot-apply the persisted platform configuration."""

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=5.0),
        ) as client:
            resp = await client.post("/internal/reconcile-platforms")
            _validate_response(resp, endpoint)
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def scope_session_hint(
    *,
    platform: str,
    scope: str,
    native_id: str,
    thread_id: str = "",
    socket_path: Optional[Path] = None,
    timeout: float = 5.0,
) -> bool:
    """Ask the controller whether a scope's current session runs another Agent than its route."""

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=2.0),
        ) as client:
            resp = await client.post(
                "/internal/scope-session-hint",
                json={"platform": platform, "scope": scope, "id": native_id, "thread_id": thread_id},
            )
            _validate_response(resp, endpoint)
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    if resp.status_code != 200:
        raise InternalServerUnavailable(f"scope session hint returned {resp.status_code}")
    return bool((resp.json() or {}).get("needs_new_session"))


async def invalidate_activity_streaming(
    *,
    socket_path: Optional[Path] = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Make the controller re-read the persisted Agent Activity display flag."""

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url, headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=2.0),
        ) as client:
            resp = await client.post("/internal/invalidate-activity-streaming")
            _validate_response(resp, endpoint)
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def backend_application(
    backend: str, *, socket_path: Optional[Path] = None, timeout: float = 5.0,
) -> dict[str, Any]:
    import httpx

    from modules.agents.catalog import AGENT_BACKENDS

    if backend not in AGENT_BACKENDS:
        raise ValueError("unsupported_backend")

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url=endpoint.base_url, headers=endpoint.headers, timeout=timeout,
        ) as client:
            response = await client.get(f"/internal/backend-application/{backend}")
            _validate_response(response, endpoint)
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": response.status_code, "body": response.json() if response.content else {}}


async def create_opencode_generation_lease(
    purpose: str,
    *,
    ttl_seconds: float,
    socket_path: Optional[Path] = None,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Ask the controller to pin an OpenCode generation; it may start one first."""

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=5.0),
        ) as client:
            response = await client.post(
                "/internal/opencode/generation-leases",
                json={"purpose": purpose, "ttl_seconds": ttl_seconds},
            )
            _validate_response(response, endpoint)
    except (httpx.ConnectError, httpx.ConnectTimeout, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except httpx.TimeoutException as exc:
        raise InternalServerTimeout(str(exc)) from exc
    return {"status_code": response.status_code, "body": response.json() if response.content else {}}


async def release_opencode_generation_lease(
    lease_id: str,
    *,
    socket_path: Optional[Path] = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url=endpoint.base_url, headers=endpoint.headers, timeout=timeout,
        ) as client:
            response = await client.post(f"/internal/opencode/generation-leases/{lease_id}/release")
            _validate_response(response, endpoint)
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": response.status_code, "body": response.json() if response.content else {}}


def run_opencode_major_upgrade_sync(
    upgrade: dict[str, Any],
    *,
    socket_path: Optional[Path] = None,
    timeout: float = 389.0,
) -> dict[str, Any]:
    """Run a manual OpenCode 1.x -> 2.x upgrade under the controller's idle gate."""
    endpoint = _resolve_endpoint(socket_path)
    response = _sync_request(endpoint, "POST", "/internal/opencode/major-upgrade", timeout=timeout,
                             connect=5.0, payload={"upgrade": upgrade})
    _validate_response(response, endpoint)
    return {"status_code": response.status_code, "body": response.json() if response.content else {}}


async def reconcile_agent_backends(
    backends: list[str],
    *,
    socket_path: Optional[Path] = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Hot-apply saved definitions; configured states are restarted, disabled or absent.

    A 200/absent receipt confirms retirement after deletion. An unreachable
    controller is not an absent backend. A lost reply after connecting proves
    neither success nor that it is safe to start another controller.
    """

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=5.0),
        ) as client:
            resp = await client.post(
                "/internal/reconcile-agent-backends",
                json={"backends": backends},
            )
            _validate_response(resp, endpoint)
    except (httpx.ConnectError, httpx.ConnectTimeout, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except httpx.TransportError as exc:
        from storage.configured_assistants import configured_id

        if any(configured_id(backend) for backend in backends):
            return {"status_code": 502, "body": {"ok": False, "error": "backend_reconcile_unacknowledged"}}
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def test_backend_auth(
    backend: str,
    *,
    model: str | None = None,
    socket_path: Optional[Path] = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Run a Settings connection probe on the controller-owned Agent runtime."""

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    payload: dict[str, Any] = {"backend": backend}
    if model:
        payload["model"] = model
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=5.0),
        ) as client:
            resp = await client.post("/internal/backend-auth/test", json=payload)
            _validate_response(resp, endpoint)
    except (httpx.ConnectError, httpx.ConnectTimeout, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except httpx.TimeoutException as exc:
        raise InternalServerTimeout(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def propose_bot_handle(
    display_name: str,
    role: str = "",
    *,
    socket_path: Optional[Path] = None,
    timeout: float = 6.0,
) -> Optional[str]:
    """Ask the controller for the main Bot's model's handle proposal (``core.bot_handles``); None without one."""

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=2.0),
        ) as client:
            resp = await client.post(
                "/internal/bots/handle-suggestion", json={"display_name": display_name, "role": role}
            )
            _validate_response(resp, endpoint)
    except (httpx.ConnectError, httpx.ConnectTimeout, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except httpx.TimeoutException as exc:
        raise InternalServerTimeout(str(exc)) from exc
    body = resp.json() if resp.content else {}
    handle = body.get("handle") if isinstance(body, dict) and resp.status_code == 200 else None
    return handle if isinstance(handle, str) and handle else None


async def notify_vault_request_created(
    request_payload: dict[str, Any],
    *,
    socket_path: Optional[Path] = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Ask the controller to send the IM degradation notice for a Vault request."""

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=2.0),
        ) as client:
            resp = await client.post("/internal/vault/request-created", json={"request": request_payload})
            _validate_response(resp, endpoint)
            if resp.status_code >= 400:
                detail = await resp.aread()
                raise InternalServerUnavailable(
                    f"vault request notification returned {resp.status_code}: {detail!r}"
                )
    except InternalServerUnavailable:
        raise
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


def notify_vault_request_created_sync(
    request_payload: dict[str, Any],
    *,
    socket_path: Optional[Path] = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Synchronous wrapper for CLI/UI-server Vault request notifications."""

    endpoint = _resolve_endpoint(socket_path)
    try:
        resp = _sync_request(endpoint, "POST", "/internal/vault/request-created", timeout=timeout,
                             connect=2.0, payload={"request": request_payload})
    except InternalServerTimeout as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    _validate_response(resp, endpoint)
    if resp.status_code >= 400:
        raise InternalServerUnavailable(
            f"vault request notification returned {resp.status_code}: {resp.content!r}"
        )
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def context_rewrite(data: dict[str, Any], *, socket_path: Optional[Path] = None) -> dict[str, Any]:
    return await _context_request("/internal/context-rewrite", data, socket_path)


async def restore_points(data: dict[str, Any], *, socket_path: Optional[Path] = None) -> dict[str, Any]:
    return await _context_request("/internal/restore-points", data, socket_path)


async def revise_latest_settings(data: dict[str, Any], *, socket_path: Optional[Path] = None) -> dict[str, Any]:
    return await _context_request('/internal/revise-latest/settings', data, socket_path)


async def session_digest(data: dict[str, Any], *, socket_path: Optional[Path] = None) -> dict[str, Any]:
    return await _context_request("/internal/session-digest", data, socket_path, timeout=135 if data.get('wait') else 30)


async def _context_request(path: str, data: dict[str, Any], socket_path: Optional[Path], *, timeout: float = 30) -> dict[str, Any]:
    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    async with httpx.AsyncClient(
        transport=_async_transport(endpoint), base_url=endpoint.base_url, headers=endpoint.headers,
        timeout=httpx.Timeout(timeout, connect=1.0),
    ) as client:
        response = await client.post(path, json=data)
        _validate_response(response, endpoint)
        response.raise_for_status()
        return response.json()


async def cancel_quota_continuation(session_id: str, delivery_id: str) -> dict[str, Any]:
    """Cancel only the named wait; never dispatch a Session-wide Stop."""
    import httpx

    try:
        return await _context_request(
            "/internal/quota-continuations/cancel", {"session_id": session_id, "id": delivery_id}, None,
        )
    except (httpx.HTTPError, OSError, ValueError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc


async def reset_bot_conversation(
    session_id: str, *, language: str, socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Call the live Session owner after the Workbench authorization checks."""
    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    try:
        async with httpx.AsyncClient(
            transport=_async_transport(endpoint), base_url=endpoint.base_url, headers=endpoint.headers,
            timeout=httpx.Timeout(30.0, connect=1.0),
        ) as client:
            response = await client.post(
                f"/internal/bots/reset-conversation/{session_id}", params={"language": language},
            )
            _validate_response(response, endpoint)
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": response.status_code, "body": response.json()}


async def cancel_dispatch(
    session_id: str,
    *,
    run_id: str | None = None,
    person_stop: bool = False,
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Ask the controller to cancel a running ``dispatch_turn`` for
    ``session_id``.

    Returns the controller's JSON response on success. Raises
    ``InternalServerUnavailable`` if the socket is missing / unreachable
    so the UI route can fall back gracefully.
    """

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            # The cancel now WAITS for the backend interrupt to confirm before
            # acking (so a refused stop keeps the turn cancellable), and a
            # Claude interrupt / OpenCode abort can take a few seconds — give it
            # room so a slow-but-successful stop isn't read-timed-out into a 500.
            timeout=httpx.Timeout(30.0, connect=1.0),
        ) as client:
            resp = await client.post(
                f"/internal/cancel/{session_id}",
                params={"run_id": run_id} if run_id is not None else ({"person_stop": True} if person_stop else None),
            )
            _validate_response(resp, endpoint)
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def end_running_agent(payload: dict[str, Any], *, socket_path: Optional[Path] = None) -> dict[str, Any]:
    """Ask the controller to terminate one running agent's live runtime.

    ``payload`` identifies the target (backend/state/composite_key/base_session_id
    /pid). Returns ``{status_code, body}``; raises ``InternalServerUnavailable``
    on socket failure. A Claude interrupt / OpenCode abort can take a few seconds,
    so the timeout matches ``cancel_dispatch``.
    """

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(30.0, connect=1.0),
        ) as client:
            resp = await client.post("/internal/running-agents/end", json=payload)
            _validate_response(resp, endpoint)
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def _show_access_request(
    path: str,
    payload: dict[str, Any],
    *,
    read_timeout: float | None,
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url, headers=endpoint.headers,
            timeout=httpx.Timeout(read_timeout, connect=1.0),
        ) as client:
            resp = await client.post(path, json=payload)
            _validate_response(resp, endpoint)
    except httpx.ReadTimeout as exc:
        raise InternalServerTimeout(str(exc)) from exc
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def show_access_settings_read(
    payload: dict[str, Any],
    *,
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    return await _show_access_request(
        "/internal/show-access/settings-read",
        payload,
        read_timeout=10.0,
        socket_path=socket_path,
    )


async def show_access_apply(
    payload: dict[str, Any],
    *,
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    return await _show_access_request(
        "/internal/show-access/apply",
        payload,
        # Once accepted, the controller serializes this non-cancellable SQLite
        # write. Wait for its definitive CAS result so a slow commit is never
        # reported as a timeout that invites an ambiguous retry.
        read_timeout=None,
        socket_path=socket_path,
    )


async def send_now(
    session_id: str,
    *,
    expected_delivery_id: str | None = None,
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Ask the controller to run a session's send-while-busy queue immediately
    ("立即发送"): interrupt any running turn + flush the queue. Returns
    ``{status_code, body}``; raises ``InternalServerUnavailable`` on socket
    failure so the UI route can degrade.
    """

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            # send-now interrupts the running turn before flushing, and that
            # backend stop can take a few seconds — match the cancel timeout so a
            # slow-but-successful interrupt isn't read-timed-out.
            timeout=httpx.Timeout(30.0, connect=1.0),
        ) as client:
            resp = await client.post(
                f"/internal/send-now/{session_id}",
                params=(
                    {"expected_delivery_id": expected_delivery_id}
                    if expected_delivery_id
                    else None
                ),
            )
            _validate_response(resp, endpoint)
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def turn_state(session_id: str, *, socket_path: Optional[Path] = None) -> dict[str, Any]:
    """Query whether a turn is in flight for ``session_id`` so a freshly loaded /
    reconnected Chat page can restore its Stop/working state. Returns
    ``{status_code, body}``; socket failures become ``InternalServerUnavailable``
    and non-connect timeouts become ``InternalServerTimeout`` so routes can degrade."""

    import httpx

    try:
        resp = await _unary_get(f"/internal/turn-state/{session_id}", socket_path, httpx.Timeout(1.0, connect=0.2))
    except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout) as exc:
        raise InternalServerTimeout(str(exc)) from exc
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def live_activity_request(operation: str, owner: str, activity_id: str, payload: dict, *, authorization: dict | None = None) -> dict:
    import httpx

    endpoint = await _resolve_endpoint_async(None)
    try:
        async with httpx.AsyncClient(
            transport=_async_transport(endpoint), base_url=endpoint.base_url,
            headers=endpoint.headers, timeout=httpx.Timeout(15.0, connect=0.2),
        ) as client:
            response = await client.post("/internal/live-activities", json={
                "operation": operation, "owner": owner, "activity_id": activity_id, "payload": payload, "authorization": authorization,
            })
            _validate_response(response, endpoint)
            response.raise_for_status()
            return response.json()
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc


async def request_preview(
    session_id: str,
    *,
    context_seq: int | None = None,
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Ask the controller to reconstruct locally; only a safe artifact summary crosses back."""
    import httpx

    from core.handlers.request_preview import preview_caller

    # Check and capture the invoking principal before any IPC operation. Never drop remote claims.
    caller = preview_caller()
    endpoint = await _resolve_endpoint_async(socket_path)
    try:
        async with httpx.AsyncClient(
            transport=_async_transport(endpoint), base_url=endpoint.base_url,
            headers=endpoint.headers, timeout=httpx.Timeout(60.0, connect=0.5),
        ) as client:
            response = await client.post("/internal/debug/request/preview", json={
                "session_id": session_id, "context_seq": context_seq, "caller": caller,
            })
            _validate_response(response, endpoint)
    except httpx.ReadTimeout as exc:
        raise InternalServerTimeout("Request preview timed out") from exc
    except (httpx.ConnectError, httpx.ConnectTimeout, OSError) as exc:
        raise InternalServerUnavailable("Request preview controller unavailable") from exc
    return {"status_code": response.status_code, "body": response.json() if response.content else {}}


async def desktop_update_idle(socket_path: Optional[Path] = None) -> dict[str, int]:
    """Read fresh controller inactivity; no fallback may assert idleness."""
    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    try:
        async with httpx.AsyncClient(
            transport=_async_transport(endpoint),
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(3.0, connect=0.5),
        ) as client:
            response = await client.get("/internal/desktop/update/idle")
            _validate_response(response, endpoint)
    except httpx.ReadTimeout as exc:
        raise InternalServerTimeout("Desktop update idle probe timed out") from exc
    except (httpx.ConnectError, httpx.ConnectTimeout, OSError) as exc:
        raise InternalServerUnavailable("Desktop update idle probe unavailable") from exc
    if response.status_code != 200:
        raise InternalServerUnavailable("Desktop update idle probe failed")
    try:
        payload = response.json()
    except ValueError as exc:
        raise InternalServerUnavailable("Invalid desktop update idle response") from exc
    seconds = payload.get("idle_seconds") if isinstance(payload, dict) else None
    if type(seconds) is not int or seconds < 0:
        raise InternalServerUnavailable("Invalid desktop update idle duration")
    return {"idle_seconds": seconds}


async def list_running_agents(
    *,
    run_ids: Optional[list[str]] = None,
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Fetch the controller's read-only running-agents snapshot.

    Returns ``{status_code, body}``; raises ``InternalServerUnavailable`` on
    socket failure so the web route can render an explicit "runtime unreachable"
    state instead of a misleading "0 running". The snapshot reads in-memory
    registries plus a small DB enrichment, so the read timeout is a touch longer
    than ``turn_state``.
    """

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(3.0, connect=0.5),
        ) as client:
            if run_ids is None:
                resp = await client.get("/internal/running-agents")
            else:
                resp = await client.post(
                    "/internal/running-agents/snapshot",
                    json={"run_ids": run_ids},
                )
            _validate_response(resp, endpoint)
    except httpx.ReadTimeout as exc:
        raise InternalServerTimeout(str(exc)) from exc
    except (httpx.ConnectError, httpx.ConnectTimeout, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


def _parse_health_response(response: httpx.Response | UnixResponse) -> dict[str, Any] | None:
    if response.status_code != 200:
        return None
    try:
        payload = response.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("ok") is not True
        or payload.get("service") != "vibe-remote-internal"
        or payload.get("version") != 1
    ):
        return None

    runtime_id = payload.get("desktop_runtime_id")
    if runtime_id is not None:
        from vibe.desktop_runtime import DESKTOP_RUNTIME_ID_ENV, desktop_runtime_id

        if (
            not isinstance(runtime_id, str)
            or desktop_runtime_id({DESKTOP_RUNTIME_ID_ENV: runtime_id}) != runtime_id
        ):
            return None
    return payload


async def health_identity(socket_path: Optional[Path] = None) -> dict[str, Any] | None:
    """Return the validated Controller health identity, or ``None`` on failure."""

    import httpx

    try:
        response = await _unary_get("/internal/health", socket_path, httpx.Timeout(2.0, connect=1.0))
        return _parse_health_response(response)
    except Exception:
        return None


async def desktop_capabilities(
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Read the desktop capability contract from the authoritative Controller.

    A released Controller that predates this endpoint answers 404. That is a
    definitive schema-0 result; transport failures remain transient so the
    desktop shell can retain a same-Controller cached answer.
    """

    import httpx

    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(2.0, connect=1.0),
        ) as client:
            response = await client.get("/internal/desktop/capabilities")
            _validate_response(response, endpoint)
            if response.status_code == 404:
                return {
                    "computer_use_schema": 0,
                    "controller_id": "legacy",
                }
            if response.status_code >= 400:
                raise InternalServerUnavailable(
                    f"desktop capabilities endpoint returned {response.status_code}"
                )
            try:
                payload = response.json()
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise InternalServerUnavailable(
                    "desktop capabilities response was not JSON"
                ) from exc
            schema = payload.get("computer_use_schema") if isinstance(payload, dict) else None
            controller_id = payload.get("controller_id") if isinstance(payload, dict) else None
            if (
                isinstance(schema, bool)
                or not isinstance(schema, int)
                or schema < 0
                or not isinstance(controller_id, str)
                or not controller_id
            ):
                raise InternalServerUnavailable(
                    "desktop capabilities response was malformed"
                )
            result = {
                "computer_use_schema": schema,
                "controller_id": controller_id,
            }
            # Absence (including an older Controller) or an unknown profile
            # preserves the legacy pair; never pass through filesystem selectors.
            from core.computer_use import COMPUTER_USE_DESKTOP_PROFILE, COMPUTER_USE_TOOL_PROFILE

            if payload.get("computer_use_tool_profile") == COMPUTER_USE_TOOL_PROFILE:
                result["computer_use_tool_profile"] = COMPUTER_USE_TOOL_PROFILE
                if payload.get("computer_use_desktop_profile") == COMPUTER_USE_DESKTOP_PROFILE:
                    result["computer_use_desktop_profile"] = COMPUTER_USE_DESKTOP_PROFILE
            if "computer_use_windows_schema" in payload:
                windows_schema = payload["computer_use_windows_schema"]
                if isinstance(windows_schema, bool) or not isinstance(windows_schema, int) or windows_schema < 0:
                    raise InternalServerUnavailable("desktop Windows capabilities response was malformed")
                result["computer_use_windows_schema"] = windows_schema
            return result
    except InternalServerUnavailable:
        raise
    except httpx.TimeoutException as exc:
        raise InternalServerTimeout(str(exc)) from exc
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerUnavailable(str(exc)) from exc


def prepare_schedule_proof_sync(socket_path: Optional[Path] = None) -> bool:
    """No data or proof is transported: ask the owner service to refresh once."""
    try:
        endpoint = _resolve_endpoint(socket_path)
        response = _sync_request(endpoint, "POST", "/internal/device-owner-proof/refresh", timeout=20.0, connect=1.0)
        _validate_response(response, endpoint)
        return response.status_code == 200 and response.json() == {'ready': True}
    except (InternalServerTimeout, ValueError, InternalServerUnavailable):
        return False


def health_identity_sync(socket_path: Optional[Path] = None) -> dict[str, Any] | None:
    """Synchronous Controller identity probe for CLI lifecycle decisions."""

    try:
        endpoint = _resolve_endpoint(socket_path)
        response = _sync_request(endpoint, "GET", "/internal/health", timeout=2.0, connect=1.0)
        _validate_response(response, endpoint)
        return _parse_health_response(response)
    except Exception:
        return None


def schedule_restart_sync(
    request: dict[str, Any],
    socket_path: Optional[Path] = None,
) -> dict[str, Any] | None:
    """Ask the running service to schedule its own restart; ``None`` when it did not.

    ``request`` says when and what to restart and names the install generation
    the restart is for; the service runs its own launcher, so it names no path.
    A service that predates the endpoint answers 404, and every other refusal
    or failure reads the same
    here: the caller schedules the restart itself. The read deadline is far
    outside the work, which writes one status file and spawns one process, so
    that a service which is merely slow is not also restarted by the caller.
    """

    try:
        endpoint = _resolve_endpoint(socket_path)
        response = _sync_request(endpoint, "POST", "/internal/restart", timeout=30.0, connect=2.0, payload=request)
        _validate_response(response, endpoint)
        if response.status_code != 200:
            return None
        payload = response.json()
    except Exception:
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("job_id"), str):
        return None
    return payload


async def health(socket_path: Optional[Path] = None) -> bool:
    """Probe ``GET /internal/health``. Returns False on any failure.

    Useful for UI startup checks and for the fallback decision in the
    streaming route body so we can decline cleanly before opening the
    longer-lived dispatch stream.
    """

    return await health_identity(socket_path) is not None


def health_sync(
    socket_path: Optional[Path] = None,
    *,
    timeout: float = 2.0,
) -> bool:
    """Synchronously probe the controller health endpoint.

    Dependency reconciliation runs in a worker thread and must distinguish a
    connectable controller from a stale Unix-socket pathname left by a crashed
    process.
    """

    try:
        endpoint = _resolve_endpoint(socket_path)
        resp = _sync_request(endpoint, "GET", "/internal/health", timeout=timeout, connect=min(timeout, 1.0))
        _validate_response(resp, endpoint)
        return resp.status_code == 200 and (resp.json() or {}).get("ok") is True
    except Exception:
        return False


def _browser_generation_headers(headers, generation):
    from core import device_channel_release

    decision = device_channel_release.decision_id(generation)
    if not isinstance(decision, str):
        return headers
    values = {**headers, "X-Avibe-Browser-Generation": decision}
    if (number := device_channel_release.controller_number(generation)) is not None:
        values["X-Avibe-Browser-Controller-Generation"] = str(number)
        values["X-Avibe-Browser-Controller-Id"] = device_channel_release.controller_incarnation(generation)
    return values


async def browser_channel_request(
    operation: str, data: dict[str, Any], *, generation=None,
) -> dict[str, Any]:
    """Use the same authenticated, instance-fenced IPC as other controller calls."""
    import httpx

    endpoint = await _resolve_endpoint_async(None)
    # A snapshot can wait for the original handover before its transport timer starts.
    seconds = 25.0 if operation == "agent" and data.get("verb") == "snapshot" else 20.0
    async with httpx.AsyncClient(
        transport=_async_transport(endpoint), base_url=endpoint.base_url, headers=_browser_generation_headers(endpoint.headers, generation),
        timeout=httpx.Timeout(seconds, connect=5.0),
    ) as client:
        response = await client.post(f"/internal/browser-channel/{operation}", json=data)
        return _browser_channel_response(response, endpoint)


async def browser_channel_events(
    ticket: str, *, generation=None,
) -> AsyncIterator[dict[str, Any]]:
    import httpx

    from core.browser_channel_contract import MAX_PROTECTED_FRAME_BYTES

    endpoint = await _resolve_endpoint_async(None)
    async with httpx.AsyncClient(
        transport=_async_transport(endpoint), base_url=endpoint.base_url, headers=_browser_generation_headers(endpoint.headers, generation),
        timeout=httpx.Timeout(None, connect=5.0),
    ) as client:
        async with client.stream("POST", "/internal/browser-channel/connection", json={"ticket": ticket}) as response:
            _validate_response(response, endpoint)
            if response.status_code != 200:
                await response.aread()
                _browser_channel_response(response, endpoint)
            # Bound each NDJSON frame before decoding it. Unlike aiter_lines(),
            # this cannot buffer arbitrary controller output waiting for a newline.
            line = bytearray()
            async for chunk in response.aiter_bytes():
                start = 0
                while start < len(chunk):
                    newline = chunk.find(b"\n", start)
                    end = len(chunk) if newline == -1 else newline
                    if len(line) + end - start > MAX_PROTECTED_FRAME_BYTES:
                        raise MobileError("invalid_frame")
                    line.extend(memoryview(chunk)[start:end])
                    if newline != -1:
                        try:
                            frame = json.loads(line.decode("utf-8"))
                            if not isinstance(frame, dict):
                                raise ValueError
                        except (ValueError, RecursionError):
                            raise MobileError("invalid_frame") from None
                        line.clear()
                        yield frame
                    start = end + 1
            if line:
                raise MobileError("invalid_frame")


def _browser_channel_response(response, endpoint):
    _validate_response(response, endpoint)
    if response.status_code != 200:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        # A Controller that booted without this channel has no route. Its
        # router's exact response differs from a handler refusal ({"code": ...}).
        if response.status_code == 404 and payload == {"detail": "Not Found"}:
            raise BrowserChannelRouteUnavailable()
        code = payload.get("code", "device_channel_not_ready") if isinstance(payload, dict) else "device_channel_not_ready"
        raise MobileError(code, response.status_code)
    if not response.content:
        # The owner closed between the authenticated headers and body.
        raise MobileError("authorization_unavailable", 503)
    return response.json()
