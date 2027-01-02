"""``httpx`` wrapper for the Controller's cross-platform control IPC.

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

import asyncio
import contextvars
import json
import logging
import os
import stat
import weakref
from contextlib import asynccontextmanager
from enum import IntEnum
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path
from typing import Any, AsyncIterator, Optional

import httpx

from core import control_ipc, unix_control
from vibe import ui_liveness
from core.mobile_health_contract import MobileError
from vibe.health_refusal_log import log_device_cause

logger = logging.getLogger(__name__)

_SOCKET_ERRORS = (httpx.TransportError, OSError)
_SOCKET_CONNECT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, OSError)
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
    return _resolve_generation(socket_path)[0]


async def _resolve_endpoint_async(
    socket_path: Optional[Path],
) -> control_ipc.ControlIpcClientEndpoint:
    """Keep endpoint discovery and filesystem checks off the UI event loop."""

    return await asyncio.to_thread(_resolve_endpoint, socket_path)


def _async_transport(endpoint: control_ipc.ControlIpcClientEndpoint) -> httpx.AsyncBaseTransport:
    if endpoint.transport == "unix":
        return httpx.AsyncHTTPTransport(uds=str(endpoint.socket_path))
    return httpx.AsyncHTTPTransport()


def _sync_transport(endpoint: control_ipc.ControlIpcClientEndpoint) -> httpx.BaseTransport:
    if endpoint.transport == "unix":
        return httpx.HTTPTransport(uds=str(endpoint.socket_path))
    return httpx.HTTPTransport()


def _validate_response(
    response: httpx.Response,
    endpoint: control_ipc.ControlIpcClientEndpoint,
) -> None:
    descriptor = endpoint.descriptor
    # A route may itself return a typed 401. Only the IPC challenge is a
    # transport failure; preserve handler responses on earlier listeners too.
    if response.status_code == 401 and response.headers.get("WWW-Authenticate", "").lower() == "bearer":
        raise InternalServerUnavailable("The controller is unreachable.")
    if descriptor is None:
        return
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
    platform_name = _platform_name()
    generation = None
    if socket_path is not None or platform_name != "nt":
        socket_path, info = _verified_socket(socket_path)
        generation = unix_control.generation(info)
    try:
        return control_ipc.resolve_client_endpoint(platform_name=platform_name, socket_path=socket_path), generation
    except control_ipc.ControlIpcDescriptorError as exc:
        raise InternalServerUnavailable(str(exc)) from exc


class DiscardCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request) -> bool:
        return False

    def return_ok(self, cookie, request) -> bool:
        return False


class _UnaryClient:
    def __init__(self, key: _UnaryKey) -> None:
        endpoint, _ = key
        self.key = key
        self.client = httpx.AsyncClient(
            transport=_async_transport(endpoint), base_url=endpoint.base_url, headers=endpoint.headers,
            cookies=CookieJar(policy=DiscardCookies()),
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
        try:
            while True:
                await asyncio.sleep(5)
                if not self.active and asyncio.get_running_loop().time() - self.last_use >= 5:
                    break
        finally:
            # asyncio.run also cancels this task on loop shutdown.
            await self.retire()

    async def retire(self) -> None:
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
    loop = asyncio.get_running_loop()
    for attempt in range(2):
        key = await ui_liveness.offload(_resolve_generation, socket_path)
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
            except _SOCKET_ERRORS as exc:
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
    except _SOCKET_ERRORS as exc:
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
            except _SOCKET_ERRORS as exc:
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
    except _SOCKET_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc


async def publish_event(
    event_type: str,
    data: dict[str, Any],
    *,
    socket_path: Optional[Path] = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Ask the Controller process to publish an allowlisted SSE notification."""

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
    except _SOCKET_ERRORS as exc:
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
    transport = _sync_transport(endpoint)
    try:
        with httpx.Client(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=2.0),
        ) as client:
            resp = client.post("/internal/events", json={"type": event_type, "data": data})
            _validate_response(resp, endpoint)
            if resp.status_code >= 400:
                raise InternalServerUnavailable(
                    f"events publish returned {resp.status_code}: {resp.content!r}"
                )
            return resp.json()
    except InternalServerUnavailable:
        raise
    except _SOCKET_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc


def retire_windows_sources(*, after_install: bool = False) -> None:
    """Retire helpers across a binary or home change, including from another process."""
    if _platform_name() != "nt":
        return
    from storage.vault_service import SourceError
    from vibe import runtime

    # A crashed controller can leave a descriptor pointing at a recycled port.
    # Only absence of the service lock (or holding it for offline maintenance)
    # proves there is no controller to notify. A missing listener alone cannot.
    if runtime.offline_maintenance_holds_service_lock() or runtime.service_instance_lock_available()[0]:
        return
    frame = windows_source_session_sync({"type": "source.reset"}, after_install=after_install)
    if frame.get("ok") is not True:
        raise SourceError("failed")


def windows_source_session_sync(payload: dict[str, Any], *, after_install: bool = False) -> dict[str, Any]:
    """One authenticated lifecycle request, never a retry or a delivery relay."""
    from storage.vault_service import SourceError

    try:
        endpoint = _resolve_endpoint(None)
        if _platform_name() != "nt" or not isinstance(endpoint.descriptor, control_ipc.ControlIpcDescriptor):
            raise SourceError("agent_required")
        # Don't hold up an install. Home reset needs confirmation even for
        # an old generation: the service waits up to ten seconds for exit.
        reset = payload == {"type": "source.reset"}
        timeout = httpx.Timeout(2, read=2 if after_install else 12) if reset else httpx.Timeout(195, connect=5)
        with httpx.Client(
            transport=_sync_transport(endpoint), base_url=endpoint.base_url, headers=endpoint.headers,
            timeout=timeout, trust_env=False,
        ) as client:
            response = client.post("/internal/vault/source-session", json=payload)
            _validate_response(response, endpoint)
            if response.status_code == 404 and reset:
                # A verified earlier controller cannot own a Windows helper.
                return {"ok": True, "result": {}}
            if response.status_code == 200:
                frame = response.json()
                if isinstance(frame, dict) and type(frame.get("ok")) is bool:
                    return frame
    except (InternalServerUnavailable, InternalServerTimeout, OSError, ValueError, httpx.HTTPError):
        pass
    raise SourceError("agent_required") from None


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
        client = httpx.Client(
            transport=_sync_transport(endpoint),
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=5.0),
        )
    except (httpx.TransportError, OSError) as exc:
        # Client/transport construction has not submitted any bytes.
        raise InternalServerUnavailable(str(exc)) from exc
    try:
        with client:
            response = client.post("/internal/control", content=content, headers={"Content-Type": "application/json"})
            # Both are pre-handler refusals: auth middleware, or an older service
            # without this endpoint. Never fall back to direct SQLite or auto-start.
            if response.status_code in {401, 404}:
                return failure("service_unavailable", "The service did not accept this control request")
            try:
                _validate_response(response, endpoint)
                return validate_result(response.json())
            except (InternalServerUnavailable, ValueError) as exc:
                raise InternalServerTimeout("Control response is ambiguous; do not replay the request") from exc
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except (httpx.TransportError, OSError) as exc:
        raise InternalServerTimeout("Control request may have executed; do not replay it") from exc


def record_skill_observation_sync(
    observation: dict[str, Any], *, socket_path: Optional[Path] = None,
    timeout: float = 0.25,
) -> dict[str, Any]:
    """Best-effort queue submission; the response is not a durable receipt."""
    endpoint = _resolve_endpoint(socket_path)
    try:
        with httpx.Client(
            transport=_sync_transport(endpoint),
            base_url=endpoint.base_url, headers=endpoint.headers,
            timeout=httpx.Timeout(timeout),
        ) as client:
            response = client.post("/internal/skill-observations", json=observation)
            _validate_response(response, endpoint)
            if response.status_code != 202:
                raise InternalServerUnavailable("Skill observation rejected")
            return response.json()
    except _SOCKET_ERRORS as exc:
        raise InternalServerUnavailable("Skill observation transport unavailable") from exc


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
        with httpx.Client(
            transport=_sync_transport(endpoint),
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=5.0),
        ) as client:
            response = client.post("/internal/computer-use", json=payload)
            _validate_response(response, endpoint)
            body = response.json() if response.content else {}
    except _SOCKET_CONNECT_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except httpx.TimeoutException as exc:
        raise InternalServerTimeout(
            f"Computer Use request may have completed; observe again before retrying: {exc}"
        ) from exc
    except httpx.TransportError as exc:
        raise InternalServerTimeout(
            f"Computer Use request may have completed; observe again before retrying: {exc}"
        ) from exc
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
    try:
        with httpx.Client(
            transport=_sync_transport(endpoint),
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(None, connect=5.0),
        ) as client:
            response = client.post("/internal/mcp", json={"operation": operation, "payload": payload})
            _validate_response(response, endpoint)
            body = response.json() if response.content else {}
    except _SOCKET_CONNECT_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except httpx.TransportError as exc:
        raise InternalServerTimeout(str(exc)) from exc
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
    except _SOCKET_CONNECT_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except httpx.TransportError as exc:
        raise InternalServerTimeout(str(exc)) from exc
    body = response.json() if response.content else {}
    if not isinstance(body, dict):
        raise InternalServerUnavailable("mcp endpoint returned invalid JSON")
    return body


@asynccontextmanager
async def device_voice_stream(action: str, arguments: dict[str, Any], *, admission_deadline: float | None = None):
    """Expose only the named voice operation and its response stream to the plugin."""
    import aiohttp
    from core.control_requests import new_request

    if os.name == "nt":
        raise ValueError("unix_host_required")
    request = new_request("device.voice", {"action": action, **arguments})
    if admission_deadline is not None:
        from dataclasses import replace
        request = replace(request, deadline=min(request.deadline, admission_deadline))
    writers = set()

    class OwnedRequest(aiohttp.ClientRequest):
        def write_bytes(self, *args, **kwargs):
            # aiohttp creates its own writer task (also on Python 3.10/3.11).
            # Register the actual I/O before handing its awaitable to aiohttp,
            # so cancellation of the caller joins all request publication.
            task = asyncio.create_task(super().write_bytes(*args, **kwargs))
            writers.add(task)

            async def wait():
                return await task
            return wait()

    try:
        endpoint = await _resolve_endpoint_async(None)
        async with aiohttp.ClientSession(
            connector=aiohttp.UnixConnector(path=str(endpoint.socket_path)),
            request_class=OwnedRequest,
            timeout=aiohttp.ClientTimeout(total=65),
            read_bufsize=3_000_000,
        ) as client:
            async with client.post("http://localhost/internal/control", json=request.to_payload(),
                                   headers=endpoint.headers, allow_redirects=False) as response:
                instance = response.headers.get(control_ipc.CONTROL_IPC_INSTANCE_HEADER)
                if response.status != 200 or (endpoint.descriptor is not None and not
                        control_ipc.response_instance_matches(endpoint.descriptor, instance)):
                    raise ValueError("host_voice_unavailable")
                yield response.content_type, response.content
    except (InternalServerUnavailable, aiohttp.ClientError, asyncio.TimeoutError):
        raise ValueError("host_voice_unavailable") from None
    finally:
        for writer in writers:
            if not writer.done():
                writer.cancel()
        joined = asyncio.gather(*writers, return_exceptions=True)
        cancelled = False
        while not joined.done():
            try:
                await asyncio.shield(joined)
            except asyncio.CancelledError:
                cancelled = True
        joined.result()
        if cancelled:
            raise asyncio.CancelledError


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
        address = {"transport": "unix", "socket_path": str(endpoint.socket_path)}
        if endpoint.descriptor is None:
            return address
    elif isinstance(endpoint.descriptor, control_ipc.ControlIpcDescriptor):
        address = {"transport": "tcp", "host": endpoint.descriptor.host, "port": endpoint.descriptor.port}
    else:
        raise InternalServerUnavailable("control IPC TCP endpoint has no descriptor")
    return {
        **address,
        "headers": endpoint.headers,
        "instance_id": endpoint.descriptor.instance_id,
        "instance_header": control_ipc.CONTROL_IPC_INSTANCE_HEADER,
    }


def _computer_script_post_sync(
    endpoint: control_ipc.ControlIpcClientEndpoint,
    path: str,
    payload: dict[str, Any],
    *,
    timeout: float,
) -> dict[str, Any]:
    try:
        with httpx.Client(
            transport=_sync_transport(endpoint),
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=5.0),
        ) as client:
            response = client.post(path, json=payload)
            _validate_response(response, endpoint)
            try:
                body = response.json() if response.content else {}
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise InternalServerUnavailable(
                    f"{path} returned invalid JSON"
                ) from exc
    except _SOCKET_CONNECT_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        raise InternalServerTimeout(str(exc)) from exc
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
    except _SOCKET_CONNECT_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except httpx.TimeoutException as exc:
        # Once the socket connected, a timeout is acceptance-unknown: the
        # controller request may still settle the durable reservation.
        raise InternalServerTimeout(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def archive_session(
    session_id: str,
    *,
    authorization_context: Any = None,
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Await accepted archive completion, without a transport reporting deadline."""
    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    payload: dict[str, Any] = {"session_id": session_id}
    if authorization_context is not None:
        payload["authorization_context"] = {
            "instance_role": getattr(authorization_context, "instance_role", None),
            "subject": getattr(authorization_context, "subject", None),
            "email": getattr(authorization_context, "email", None),
            "instance_id": getattr(authorization_context, "instance_id", None),
            "instance_access_source": getattr(authorization_context, "instance_access_source", None),
            "organization_id": getattr(authorization_context, "organization_id", None),
            "organization_member_id": getattr(authorization_context, "organization_member_id", None),
            "organization_role": getattr(authorization_context, "organization_role", None),
            "group_ids": sorted(getattr(authorization_context, "group_ids", ()) or ()),
            "is_remote": bool(getattr(authorization_context, "is_remote", False)),
            "instance_kind": getattr(authorization_context, "instance_kind", None),
        }
    try:
        async with httpx.AsyncClient(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(None, connect=5.0),
        ) as client:
            resp = await client.post("/internal/sessions/archive", json=payload)
            _validate_response(resp, endpoint)
    except _SOCKET_CONNECT_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except httpx.TimeoutException as exc:
        raise InternalServerTimeout(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def connected_accounts() -> dict[str, Any]:
    """Read live adapters over the instance-fenced control socket; no persisted fallback."""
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
    with httpx.Client(transport=_sync_transport(endpoint), base_url=endpoint.base_url,
                      headers=endpoint.headers, timeout=0.5) as client:
        response = client.post("/internal/dm-names-cleared", json={"platform": platform, "user_ids": user_ids})
        _validate_response(response, endpoint)
        response.raise_for_status()


async def reconcile_platforms(
    *,
    socket_path: Optional[Path] = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Ask the controller to hot-apply the persisted platform configuration."""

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
    except _SOCKET_ERRORS as exc:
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
    except _SOCKET_ERRORS as exc:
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
    except _SOCKET_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def backend_application(
    backend: str, *, socket_path: Optional[Path] = None, timeout: float = 5.0,
) -> dict[str, Any]:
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
    except _SOCKET_ERRORS as exc:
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
    except _SOCKET_CONNECT_ERRORS as exc:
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
    endpoint = await _resolve_endpoint_async(socket_path)
    transport = _async_transport(endpoint)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url=endpoint.base_url, headers=endpoint.headers, timeout=timeout,
        ) as client:
            response = await client.post(f"/internal/opencode/generation-leases/{lease_id}/release")
            _validate_response(response, endpoint)
    except _SOCKET_ERRORS as exc:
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
    transport = _sync_transport(endpoint)
    try:
        with httpx.Client(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=5.0),
        ) as client:
            response = client.post("/internal/opencode/major-upgrade", json={"upgrade": upgrade})
            _validate_response(response, endpoint)
    except _SOCKET_CONNECT_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    except httpx.TimeoutException as exc:
        raise InternalServerTimeout(str(exc)) from exc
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
    except _SOCKET_CONNECT_ERRORS as exc:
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
    except _SOCKET_CONNECT_ERRORS as exc:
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
    except _SOCKET_CONNECT_ERRORS as exc:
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
    except _SOCKET_ERRORS as exc:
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
    transport = _sync_transport(endpoint)
    try:
        with httpx.Client(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=2.0),
        ) as client:
            resp = client.post("/internal/vault/request-created", json={"request": request_payload})
            _validate_response(resp, endpoint)
            if resp.status_code >= 400:
                raise InternalServerUnavailable(
                    f"vault request notification returned {resp.status_code}: {resp.content!r}"
                )
    except InternalServerUnavailable:
        raise
    except _SOCKET_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def context_rewrite(data: dict[str, Any], *, socket_path: Optional[Path] = None) -> dict[str, Any]:
    return await _context_request("/internal/context-rewrite", data, socket_path)


async def restore_points(data: dict[str, Any], *, socket_path: Optional[Path] = None) -> dict[str, Any]:
    return await _context_request("/internal/restore-points", data, socket_path)


def wake_mail_exchange() -> None:
    """Best-effort prompt to poll. No mail or credentials from the caller."""
    try:
        endpoint = _resolve_endpoint(None)
        with httpx.Client(transport=_sync_transport(endpoint), base_url=endpoint.base_url,
                          headers=endpoint.headers, timeout=.5) as client:
            response = client.post("/internal/mail/wake")
            _validate_response(response, endpoint)
    except Exception:
        pass  # Normal polling is independent of the hint.


async def _context_request(path: str, data: dict[str, Any], socket_path: Optional[Path], *, timeout: float = 30) -> dict[str, Any]:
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
    except _SOCKET_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": response.status_code, "body": response.json()}


async def cancel_dispatch(
    session_id: str,
    *,
    run_id: str | None = None,
    person_stop: bool = False,
    archive_turn_id: str | None = None,
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Ask the controller to cancel a running ``dispatch_turn`` for
    ``session_id``.

    Returns the controller's JSON response on success. Raises
    ``InternalServerUnavailable`` if the socket is missing / unreachable
    so the UI route can fall back gracefully.
    """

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
            params = {"run_id": run_id} if run_id is not None else ({"person_stop": True} if person_stop else None)
            resp = await client.post(
                f"/internal/cancel/{session_id}",
                params={"archive_turn_id": archive_turn_id} if archive_turn_id is not None else params,
            )
            _validate_response(resp, endpoint)
    except _SOCKET_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def end_running_agent(payload: dict[str, Any], *, socket_path: Optional[Path] = None) -> dict[str, Any]:
    """Ask the controller to terminate one running agent's live runtime.

    ``payload`` identifies the target (backend/state/composite_key/base_session_id
    /pid). Returns ``{status_code, body}``; raises ``InternalServerUnavailable``
    on socket failure. A Claude interrupt / OpenCode abort can take a few seconds,
    so the timeout matches ``cancel_dispatch``.
    """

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
    except _SOCKET_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def _show_access_request(
    path: str,
    payload: dict[str, Any],
    *,
    read_timeout: float | None,
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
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
    except _SOCKET_ERRORS as exc:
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
    except _SOCKET_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def turn_state(session_id: str, *, socket_path: Optional[Path] = None) -> dict[str, Any]:
    """Query whether a turn is in flight for ``session_id`` so a freshly loaded /
    reconnected Chat page can restore its Stop/working state. Returns
    ``{status_code, body}``; socket failures become ``InternalServerUnavailable``
    and non-connect timeouts become ``InternalServerTimeout`` so routes can degrade."""

    try:
        resp = await _unary_get(f"/internal/turn-state/{session_id}", socket_path, httpx.Timeout(1.0, connect=0.2))
    except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout) as exc:
        raise InternalServerTimeout(str(exc)) from exc
    except _SOCKET_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


async def live_activity_request(operation: str, owner: str, activity_id: str, payload: dict, *, authorization: dict | None = None) -> dict:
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
    except _SOCKET_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc


async def request_preview(
    session_id: str,
    *,
    context_seq: int | None = None,
    socket_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Ask the controller to reconstruct locally; only a safe artifact summary crosses back."""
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
    except _SOCKET_CONNECT_ERRORS as exc:
        raise InternalServerUnavailable("Request preview controller unavailable") from exc
    return {"status_code": response.status_code, "body": response.json() if response.content else {}}


async def desktop_update_idle(socket_path: Optional[Path] = None) -> dict[str, int]:
    """Read fresh controller inactivity; no fallback may assert idleness."""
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
    except _SOCKET_CONNECT_ERRORS as exc:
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
    except _SOCKET_CONNECT_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc
    return {"status_code": resp.status_code, "body": resp.json() if resp.content else {}}


def _parse_health_response(response: httpx.Response) -> dict[str, Any] | None:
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
            from core.computer_use import (
                COMPUTER_USE_DESKTOP_PROFILE, COMPUTER_USE_FILE_PICKER_PROFILE,
                COMPUTER_USE_TOOL_PROFILE, COMPUTER_USE_WINDOWS_DESKTOP_PROFILE,
            )

            if payload.get("computer_use_tool_profile") == COMPUTER_USE_TOOL_PROFILE:
                result["computer_use_tool_profile"] = COMPUTER_USE_TOOL_PROFILE
                desktop = payload.get("computer_use_desktop_profile")
                if desktop in (COMPUTER_USE_DESKTOP_PROFILE, COMPUTER_USE_WINDOWS_DESKTOP_PROFILE):
                    result["computer_use_desktop_profile"] = desktop
                if (
                    desktop == COMPUTER_USE_DESKTOP_PROFILE
                    and payload.get("computer_use_file_picker_profile") == COMPUTER_USE_FILE_PICKER_PROFILE
                    and "computer_use_windows_schema" not in payload
                ):
                    result["computer_use_file_picker_profile"] = COMPUTER_USE_FILE_PICKER_PROFILE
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
    except _SOCKET_ERRORS as exc:
        raise InternalServerUnavailable(str(exc)) from exc


def prepare_schedule_proof_sync(socket_path: Optional[Path] = None) -> bool:
    """No data or proof is transported: ask the owner service to refresh once."""
    try:
        endpoint = _resolve_endpoint(socket_path)
        with httpx.Client(transport=_sync_transport(endpoint), base_url=endpoint.base_url,
                          headers=endpoint.headers, timeout=httpx.Timeout(20.0, connect=1.0)) as client:
            response = client.post('/internal/device-owner-proof/refresh')
            _validate_response(response, endpoint)
            if response.status_code != 200:
                log_device_cause('schedule_proof', 'ipc_http_error')
                return False
            data = response.json()
            if data not in ({'ready': True}, {'ready': False}):
                log_device_cause('schedule_proof', 'ipc_invalid_response')
            return data == {'ready': True}
    except (httpx.TransportError, OSError, ValueError, InternalServerUnavailable) as exc:
        log_device_cause('schedule_proof', 'ipc_invalid_response', error=exc, kinds={
            httpx.TimeoutException: 'ipc_timeout', httpx.TransportError: 'ipc_transport_error',
            OSError: 'ipc_os_error', InternalServerUnavailable: 'ipc_unavailable',
        })
        return False


def health_identity_sync(socket_path: Optional[Path] = None) -> dict[str, Any] | None:
    """Synchronous Controller identity probe for CLI lifecycle decisions."""

    try:
        endpoint = _resolve_endpoint(socket_path)
        transport = _sync_transport(endpoint)
        with httpx.Client(
            transport=transport,
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(2.0, connect=1.0),
        ) as client:
            response = client.get("/internal/health")
            _validate_response(response, endpoint)
            return _parse_health_response(response)
    except Exception:
        return None


def managed_restart_drain_sync(
    operation: str,
    token: str,
    *,
    expected_pid: int,
) -> bool | None:
    """Use the owner-private control channel. None means no compatible listener."""
    try:
        endpoint = _resolve_endpoint(None)
    except (InternalServerUnavailable, OSError):
        return None
    if endpoint.descriptor is None:
        return None  # An earlier controller cannot acknowledge an instance-bound drain.
    try:
        with httpx.Client(transport=_sync_transport(endpoint), base_url=endpoint.base_url,
                          headers=endpoint.headers, timeout=httpx.Timeout(34.0, connect=1.0)) as client:
            response = client.post('/internal/restart/drain', json={
                'operation': operation, 'token': token,
                'expected_pid': expected_pid,
            }, timeout=3.0 if operation == 'abort' else httpx.Timeout(34.0, connect=1.0))
            _validate_response(response, endpoint)
            if response.status_code == 404:
                return None
            return response.status_code == 200 and response.json().get('ok') is True
    except Exception:
        return False  # The request may have reached the old service. Do not assert it drained.


class DesktopUpdateHandoffStatus(IntEnum):
    CONFIRMED = 0
    REFUSED = 3
    UNSUPPORTED = 4
    UNCONFIRMED = 5


_DESKTOP_UPDATE_RECEIPT_TIMEOUT = 1.5
_DESKTOP_UPDATE_PREPARE_TIMEOUT = 34.0


def desktop_update_controller_instance_sync() -> str | None:
    """Read the private descriptor without asking a possibly hung Controller."""
    try:
        descriptor = _resolve_endpoint(None).descriptor
    except (InternalServerUnavailable, OSError):
        return None
    return descriptor.instance_id if descriptor is not None else None


def desktop_update_handoff_sync(
    operation: str,
    token: str,
    *,
    runtime_id: str,
    holder: str,
    instance: str | None = None,
    next_holder: str | None = None,
) -> tuple[DesktopUpdateHandoffStatus, str | None]:
    """Prepare or extend a fence on the named private Controller incarnation."""
    status = DesktopUpdateHandoffStatus
    try:
        endpoint = _resolve_endpoint(None)
    except (InternalServerUnavailable, OSError):
        return status.UNCONFIRMED, None
    descriptor = endpoint.descriptor
    if descriptor is None:
        return status.UNSUPPORTED, None
    generation = descriptor.instance_id
    if instance is not None and generation != instance:
        return status.REFUSED, generation
    if operation != "prepare" and instance is None:
        return status.REFUSED, None
    timeout = httpx.Timeout(
        _DESKTOP_UPDATE_PREPARE_TIMEOUT if operation == "prepare" else _DESKTOP_UPDATE_RECEIPT_TIMEOUT, connect=1.0,
    )
    try:
        with httpx.Client(
            transport=_sync_transport(endpoint), base_url=endpoint.base_url, headers=endpoint.headers,
            timeout=timeout,
        ) as client:
            response = client.post("/internal/restart/desktop-update", json={
                "operation": operation, "token": token, "holder": holder, "next_holder": next_holder,
                "expected_runtime_id": runtime_id, "expected_instance": generation,
            })
            _validate_response(response, endpoint)
            if response.status_code == 404:
                return status.UNSUPPORTED, None
            if response.status_code >= 500:
                return status.UNCONFIRMED, generation
            if response.status_code == 200:
                result = response.json()
                if result == {"ok": True}:
                    return status.CONFIRMED, generation
                if result != {"ok": False}:
                    return status.UNCONFIRMED, generation
            return status.REFUSED, generation
    except (httpx.TransportError, OSError, ValueError, InternalServerUnavailable):
        return status.UNCONFIRMED, generation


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
        with httpx.Client(
            transport=_sync_transport(endpoint),
            base_url=endpoint.base_url,
            headers=endpoint.headers,
            timeout=httpx.Timeout(30.0, connect=2.0),
        ) as client:
            response = client.post("/internal/restart", json=request)
            _validate_response(response, endpoint)
            if response.status_code != 200:
                return None
            payload = response.json()
    except Exception:
        return None
    if (isinstance(payload, dict) and payload.get('ok') is False and
            payload.get('code') in ('remote_access_credentials_locked', 'remote_access_outside_gui_session',
                                    'remote_access_credentials_corrupt')):
        return payload  # Explicit successor veto, never a signal to retry in this session.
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
    except InternalServerUnavailable:
        return False
    transport = _sync_transport(endpoint)
    try:
        with httpx.Client(
            transport=transport,
            base_url=endpoint.base_url, headers=endpoint.headers,
            timeout=httpx.Timeout(timeout, connect=min(timeout, 1.0)),
        ) as client:
            resp = client.get("/internal/health")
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


async def surface_request(path: str, data: dict[str, Any]) -> tuple[int, dict]:
    """Submit a Surface operation through authenticated local Controller IPC."""
    from core import surface_v1 as wire

    endpoint = await _resolve_endpoint_async(None)
    if endpoint.descriptor is None:
        raise InternalServerUnavailable("Surface control endpoint unavailable")
    try:
        async with httpx.AsyncClient(
            transport=_async_transport(endpoint), base_url=endpoint.base_url, headers=endpoint.headers,
            timeout=httpx.Timeout(15, connect=3), trust_env=False,
        ) as client:
            response = await client.post(wire.IPC_PREFIX + path, json=data)
            _validate_response(response, endpoint)
            payload = response.json()
            if (response.status_code == 404 and payload == {"detail": "Not Found"}) or not isinstance(payload, dict):
                raise InternalServerUnavailable("Surface control endpoint unavailable")
            return response.status_code, payload
    except (httpx.TransportError, ValueError) as exc:
        raise InternalServerUnavailable("Surface control endpoint unavailable") from exc


@asynccontextmanager
async def surface_socket(credential: str):
    """Use the current owner-private control endpoint and its generation proof."""
    from websockets.asyncio.client import connect, unix_connect

    from core import surface_v1 as wire

    endpoint = await _resolve_endpoint_async(None)
    if endpoint.descriptor is None:
        raise InternalServerUnavailable("Surface control endpoint unavailable")
    uri = endpoint.base_url.replace("http://", "ws://", 1) + wire.IPC_CONVERSATIONS
    options = {"additional_headers": {**endpoint.headers, wire.IPC_SURFACE_AUTH: "Bearer " + credential},
               "max_size": None, "max_queue": 1, "compression": None, "proxy": None,
               "open_timeout": 3, "close_timeout": 2, "ping_interval": None}
    if endpoint.socket_path is not None:
        connection = unix_connect(path=str(endpoint.socket_path), uri=uri, **options)
    else:
        connection = connect(uri, **options)
    async with connection as websocket:
        instance_headers = websocket.response.headers.get_all(control_ipc.CONTROL_IPC_INSTANCE_HEADER)
        if len(instance_headers) != 1 or not control_ipc.response_instance_matches(endpoint.descriptor, instance_headers[0]):
            raise InternalServerUnavailable("Surface control response came from a stale instance")
        yield websocket
