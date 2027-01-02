"""Stable Avibe-owned MCP server for the desktop computer-use daemon.

Backend processes keep this stdio server for their lifetime. The desktop shell
may stop or replace its Cua daemon independently; this server reads the shared
desktop state on every call and replaces only its short-lived upstream proxy.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import ctypes
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import sys
import threading
from typing import Any, Awaitable, Callable, Mapping, Protocol, TypeVar

# Managed MCP launches this file as an absolute script with Python isolated
# mode. Put the installed/source package root ahead of the caller's cwd before
# importing Avibe modules so a project named ``core`` in an agent workspace
# cannot shadow the server.
if __package__ in {None, ""}:
    _PACKAGE_ROOT = Path(__file__).resolve().parent.parent
    if str(_PACKAGE_ROOT) not in sys.path:
        sys.path.insert(0, str(_PACKAGE_ROOT))

from core.agent_core.ai.errors import redact_provider_text
from core.computer_cli import (
    _COMPUTER_REASON_I18N_KEYS,
    FILE_SELECTION_SETTLEMENT_QUERY,
    dialog_identity,
    session_cli_arguments_allowed,
    translate_computer_error,
)
from vibe.i18n import t as i18n_t
from core.computer_desktop import (
    DESKTOP_INPUT,
    DESKTOP_TOOLS,
    desktop_control_disabled_reason,
    desktop_control_enabled,
    macos_console_state,
    publish_desktop_policy,
    republish_desktop_policy_revision,
    windows_console_state,
)
from core.computer_file_selection import (
    SELECT_FILE,
    FileSelection,
    FileSelectionAudit,
    FileSelectionRefused,
    file_selection_supported,
    open_selection,
    picker_fields,
    picker_proof,
    safe_result_label,
    selection_path_parts,
)
from core.computer_use import (
    COMPUTER_USE_AGENT_FORBIDDEN_TOOLS,
    COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS,
    COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256,
    COMPUTER_USE_WINDOWS_DESKTOP_SNAPSHOT_SHA256,
    ComputerUseState,
    ComputerUseStateError,
    ComputerUseStatus,
    ToolSnapshot,
    computer_use_state_path,
    effective_computer_use_status,
    read_computer_use_state,
)
from core.computer_script_handles import (
    ComputerScriptHandleError,
    PathAppHandleDescriptor,
    bind_handle_to_request,
    handle_validated_by_driver,
    parse_handle_descriptor,
    validate_handle_is_current,
)
from core.daemon_pool import DaemonPool

_TARGET_LOCK_WAIT_SECONDS = 5.0
_LEGACY_LEASE_FILE = "computer-lease.json"
_LEGACY_LEASE_LOCK_FILE = "computer-lease.lock"
_UPSTREAM_RESPONSE_LIMIT = 128 * 1024 * 1024
# Cua permits individual accessibility calls to run for 120 seconds. Keep the
# transport deadline above that documented bound while still preventing a dead
# reader from holding a target lock forever.
_UPSTREAM_REQUEST_TIMEOUT_SECONDS = 180.0
_FILE_ADMISSION_IO_SECONDS = 5.0
_FILE_SETTLEMENT_PROBE_SECONDS = 2.0
_UPSTREAM_DETAIL_LIMIT = 2048
_UPSTREAM_DIAGNOSTIC_SCAN_LIMIT = 8192
_UPSTREAM_DIAGNOSTIC_LOG_LIMIT = 20
_ADMISSION_RETRY_LIMIT = 1
_NAME_RELEASE_SECONDS = 1.0
# Cua retires a named session after five idle minutes and then refuses every
# ordinary call for that label before dispatching it; only ``start_session``
# revives the name. The daemon gate reports it as ``tool_invocation_failed``
# and in-tool admission as a nested ``session_ended`` refusal, both with this text.
_DRIVER_SESSION_ENDED_CODES = frozenset({
    "tool_invocation_failed", "upstream_tool_error", "session_ended",
})
_DRIVER_SESSION_ENDED_DETAIL = "session has ended"
_SESSION_LIFECYCLE_TOOLS = frozenset(
    {"start_session", "end_session", "get_session", "list_sessions"}
)
_NO_SCRIPT_HANDLE = object()
_PROXY_PROCESS_ENV_KEYS = (
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "PATH",
    "TEMP",
    "TMP",
    "TMPDIR",
)

_INPUT_TOOLS = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "drag",
        "scroll",
        "type_text",
        "press_key",
        "hotkey",
        "set_value",
        "invoke_menu",
    }
)
# Window activation is an exact-window mutation, not input: it takes the same
# target lock but needs no prior observation of the window's contents.
_WINDOW_MUTATION_TOOLS = _INPUT_TOOLS | {"set_window_frame", "bring_to_front"}
_OBSERVE_TOOLS = frozenset({"get_window_state", "zoom"})
_ALLOWED_TARGET_KEYS = frozenset({"kind", "pid", "window_id"})
_DIALOG_PROBE_PREFIX = "avibe:dialog-probe:v1:"

logger = logging.getLogger(__name__)


class ComputerServerError(RuntimeError):
    """A request cannot be forwarded safely."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class ComputerUseRuntimeUnavailable(RuntimeError):
    """The optional Avibe Desktop / Computer Use runtime is not installed or live."""


def _windows_host() -> bool:
    return os.name == "nt"


def _literal_windows_executable(value: Any) -> str:
    """Accept an absolute DOS executable path; let Windows resolve its spelling."""
    if not isinstance(value, str):
        raise ComputerServerError("invalid_arguments", "path must be a literal Windows .exe path.")
    path = value.replace("/", "\\")
    if (
        not re.match(r"^[A-Za-z]:\\", path)
        or "\x00" in path
        or ":" in path[2:]
        or not path.lower().endswith(".exe")
    ):
        raise ComputerServerError("invalid_arguments", "path must be an absolute drive-letter .exe path without ADS.")
    return path


def _validate_windows_launch_arguments(arguments: Mapping[str, Any]) -> None:
    if set(arguments) - {"path", "additional_arguments", "start_minimized", "session"}:
        raise ComputerServerError("invalid_arguments", "Windows launch accepts only path, additional_arguments and start_minimized.")
    _literal_windows_executable(arguments.get("path"))
    if "additional_arguments" in arguments:
        argv = arguments["additional_arguments"]
        if not isinstance(argv, list) or any(not isinstance(arg, str) or "\x00" in arg for arg in argv):
            raise ComputerServerError("invalid_arguments", "additional_arguments must be literal strings without NUL.")
    if "start_minimized" in arguments and not isinstance(arguments["start_minimized"], bool):
        raise ComputerServerError("invalid_arguments", "start_minimized must be boolean.")


class _WindowsPathAPI:
    """Only native reads/opens; no mutation, launch, environment or ACL repair."""

    def __init__(self) -> None:
        from ctypes import wintypes as w

        self.k = ctypes.WinDLL("kernel32", use_last_error=True)

        class AttributeTag(ctypes.Structure):
            _fields_ = [("attributes", w.DWORD), ("tag", w.DWORD)]

        self.AttributeTag = AttributeTag
        signatures = {
            "CreateFileW": ([w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE], w.HANDLE),
            "CloseHandle": ([w.HANDLE], w.BOOL),
            "GetDriveTypeW": ([w.LPCWSTR], w.UINT),
            "GetFileType": ([w.HANDLE], w.DWORD),
            "GetFileInformationByHandleEx": ([w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD], w.BOOL),
            "GetFinalPathNameByHandleW": ([w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD], w.DWORD),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.k, name)
            function.argtypes, function.restype = args, result

    def fail(self) -> None:
        raise ComputerServerError("invalid_arguments", "Windows executable identity could not be verified.")

    def info(self, handle: Any, kind: int, record: Any) -> Any:
        if not self.k.GetFileInformationByHandleEx(handle, kind, ctypes.byref(record), ctypes.sizeof(record)):
            self.fail()
        return record

    def final_path(self, handle: Any) -> str:
        buffer = ctypes.create_unicode_buffer(32768)
        length = self.k.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        if not 0 < length < len(buffer):
            self.fail()
        value = buffer.value
        # Only the OS result may use the internal DOS verbatim prefix; external
        # input never may. Dropping it re-enables Win32 normalization, so refuse
        # final components whose trailing dot/space would change their meaning.
        # This checks one returned string, not the input spelling or ancestors.
        if value.startswith("\\\\?\\"):
            value = value[4:]
        if any(part.endswith((".", " ")) for part in value.split("\\")):
            raise ComputerServerError(
                "invalid_arguments",
                "Resolved executable cannot be represented as a conventional Windows path.",
            )
        return _literal_windows_executable(value)

    def canonical_executable(self, path: str) -> str:
        # Ordinary sharing and path resolution: admission, not a file freeze.
        handle = self.k.CreateFileW(path, 0x80, 7, None, 3, 0x02000000, None)
        if handle in (None, 0, ctypes.c_void_p(-1).value):
            self.fail()
        try:
            attributes = self.info(handle, 9, self.AttributeTag()).attributes
            if attributes & 0x10 or self.k.GetFileType(handle) != 1:
                self.fail()
            canonical = self.final_path(handle)
            if self.k.GetDriveTypeW(canonical[:3]) != 3:  # DRIVE_FIXED only
                self.fail()
            return canonical
        finally:
            self.k.CloseHandle(handle)


def _windows_executable_path(path: Any) -> str:
    if not _windows_host():
        raise ComputerServerError("invalid_arguments", "Executable path targets are Windows-only.")
    try:
        return _WindowsPathAPI().canonical_executable(_literal_windows_executable(path))
    except (OSError, AttributeError, TypeError, ValueError, ctypes.ArgumentError) as exc:
        raise ComputerServerError("invalid_arguments", "Windows executable identity is unavailable.") from exc


class UpstreamUnavailable(RuntimeError):
    """The Cua proxy exited or rejected its transport."""


class _DaemonGenerationChanged(RuntimeError):
    """The desktop state changed before this call could be admitted."""


class _DriverSessionEnded(RuntimeError):
    """The driver refused a call because it had already retired the session."""


def _driver_session_ended(result: Mapping[str, Any]) -> bool:
    """Whether the driver refused this call, undispatched, as an ended session."""

    if result.get("isError") is not True:
        return False
    structured = result.get("structuredContent")
    if not isinstance(structured, Mapping):
        return False
    detail = structured.get("detail")
    return (
        structured.get("code") in _DRIVER_SESSION_ENDED_CODES
        and isinstance(detail, str)
        and detail.startswith(_DRIVER_SESSION_ENDED_DETAIL)
    )


class Upstream(Protocol):
    serial: int

    @property
    def alive(self) -> bool: ...

    async def request(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]: ...

    async def notify(self, method: str, params: Mapping[str, Any]) -> None: ...

    async def close(self) -> None: ...


class _DesktopModeDisabled(Exception):
    """The desktop setting was off at the driver pipe's write boundary."""


class JsonRpcUpstream:
    """One owned ``cua-driver mcp`` child with a multiplexed JSON-RPC pipe."""

    _serial_counter = 0

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        type(self)._serial_counter += 1
        self.serial = type(self)._serial_counter
        self._process = process
        self._request_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._write_lock = asyncio.Lock()
        self._private_diagnostics = False
        self._reader_task = asyncio.create_task(
            self._reader_loop(),
            name=f"computer-use-upstream-reader-{self.serial}",
        )
        self._stderr_task = asyncio.create_task(
            self._stderr_loop(),
            name=f"computer-use-upstream-stderr-{self.serial}",
        )

    @property
    def alive(self) -> bool:
        return self._process.returncode is None and not self._reader_task.done()

    @classmethod
    async def start(cls, state: ComputerUseState) -> "JsonRpcUpstream":
        if (
            state.proxy_executable is None
            or state.socket_path is None
            or state.host_bundle_id is None
        ):
            raise UpstreamUnavailable("ready desktop state lacks proxy fields")
        env_keys = _PROXY_PROCESS_ENV_KEYS
        if os.name == "nt":
            env_keys = ("SystemRoot", "WINDIR", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")
        env = {
            key: value
            for key in env_keys
            if (value := os.environ.get(key))
        }
        env.update(
            {
                "CUA_DRIVER_EMBEDDED": "1",
                "CUA_DRIVER_RS_TELEMETRY_ENABLED": "0",
                "CUA_DRIVER_RS_UPDATE_CHECK": "0",
            }
        )
        process = await asyncio.create_subprocess_exec(
            state.proxy_executable,
            "mcp",
            "--embedded",
            "--socket",
            state.socket_path,
            "--host-bundle-id",
            state.host_bundle_id,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            limit=_UPSTREAM_RESPONSE_LIMIT,
            **({"creationflags": 0x08000000} if os.name == "nt" else {}),  # CREATE_NO_WINDOW
        )
        upstream = cls(process)
        try:
            await upstream.request(
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {
                        "name": "avibe-computer",
                        "version": "1",
                    },
                },
            )
            await upstream.notify("notifications/initialized", {})
        except BaseException:
            await upstream.close()
            raise
        return upstream

    async def _write(
        self, payload: Mapping[str, Any], *,
        desktop_request: bool = False,
    ) -> None:
        if self._process.stdin is None or not self.alive:
            raise UpstreamUnavailable("computer-use upstream is not running")
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n"
        async with self._write_lock:
            # The setting can change while queued for this lock. The driver
            # independently checks the published revision before acting.
            if desktop_request and not desktop_control_enabled():
                raise _DesktopModeDisabled
            try:
                self._process.stdin.write(encoded)
                await self._process.stdin.drain()
            except (BrokenPipeError, ConnectionError) as exc:
                raise UpstreamUnavailable("computer-use upstream pipe closed") from exc

    async def request(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if not self.alive:
            raise UpstreamUnavailable("computer-use upstream reader is not running")
        if method == "tools/call" and params.get("name") == SELECT_FILE:
            # Unstructured proxy output cannot be attributed to a request, and
            # a native worker can emit it after the caller has stopped waiting.
            self._private_diagnostics = True
        self._request_id += 1
        request_id = self._request_id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future

        async def round_trip() -> dict[str, Any]:
            # The reader can reach EOF between the first liveness check and
            # registration. Recheck after the future is visible so either the
            # reader completes it or this request fails promptly.
            if self._reader_task.done():
                raise UpstreamUnavailable(
                    "computer-use upstream reader exited before request registration"
                )
            await self._write(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": dict(params),
                },
                desktop_request=method == "tools/call" and params.get("name") in DESKTOP_TOOLS,
            )
            if self._reader_task.done() and not future.done():
                raise UpstreamUnavailable(
                    "computer-use upstream reader exited before request delivery"
                )
            return await future

        try:
            try:
                return await asyncio.wait_for(
                    round_trip(),
                    timeout=_UPSTREAM_REQUEST_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError as exc:
                raise UpstreamUnavailable(
                    "computer-use upstream request exceeded the 180 second limit"
                ) from exc
        finally:
            self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()

    async def notify(self, method: str, params: Mapping[str, Any]) -> None:
        await self._write(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": dict(params),
            }
        )

    async def _reader_loop(self) -> None:
        stdout = self._process.stdout
        assert stdout is not None
        error: BaseException = UpstreamUnavailable("computer-use upstream exited")
        malformed_lines = 0
        try:
            while True:
                line = await stdout.readline()
                if not line:
                    break
                try:
                    message = json.loads(line)
                except json.JSONDecodeError as exc:
                    detail = None if self._private_diagnostics else _bounded_diagnostic(line)
                    malformed_lines += 1
                    if malformed_lines <= _UPSTREAM_DIAGNOSTIC_LOG_LIMIT:
                        logger.warning(
                            "computer-use upstream returned malformed JSON: %s",
                            detail or _bounded_diagnostic(str(exc)),
                        )
                    elif malformed_lines == _UPSTREAM_DIAGNOSTIC_LOG_LIMIT + 1:
                        logger.warning(
                            "computer-use upstream malformed JSON log limit reached; "
                            "further lines suppressed"
                        )
                    continue
                request_id = message.get("id")
                if isinstance(request_id, int):
                    future = self._pending.get(request_id)
                    if future is not None and not future.done():
                        future.set_result(message)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            detail = None if self._private_diagnostics else _bounded_diagnostic(str(exc))
            logger.warning(
                "computer-use upstream reader failed (%s): %s",
                type(exc).__name__,
                detail or type(exc).__name__,
            )
            error = UpstreamUnavailable(
                "computer-use upstream reader failed"
                + (f": {detail}" if detail else "")
            )
        finally:
            for future in tuple(self._pending.values()):
                if not future.done():
                    future.set_exception(error)

    async def _stderr_loop(self) -> None:
        stderr = self._process.stderr
        assert stderr is not None
        logged_lines = 0
        try:
            while True:
                line = await stderr.readline()
                if not line:
                    return
                if self._private_diagnostics:
                    continue
                detail = _bounded_diagnostic(line)
                if detail and logged_lines < _UPSTREAM_DIAGNOSTIC_LOG_LIMIT:
                    logger.warning("computer-use upstream stderr: %s", detail)
                    logged_lines += 1
                elif detail and logged_lines == _UPSTREAM_DIAGNOSTIC_LOG_LIMIT:
                    logger.warning(
                        "computer-use upstream stderr log limit reached; "
                        "further lines suppressed"
                    )
                    logged_lines += 1
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            detail = None if self._private_diagnostics else _bounded_diagnostic(str(exc))
            logger.warning(
                "computer-use upstream stderr reader failed: %s",
                detail or type(exc).__name__,
            )

    async def close(self) -> None:
        stdin = self._process.stdin
        if stdin is not None:
            stdin.close()
            with suppress(BrokenPipeError, ConnectionError):
                await stdin.wait_closed()
        try:
            await asyncio.wait_for(self._process.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            self._process.kill()
            await self._process.wait()
        for task in (self._reader_task, self._stderr_task):
            if not task.done():
                task.cancel()
            with suppress(asyncio.CancelledError):
                await task


@dataclass
class _SessionState:
    active_proxy_serial: int | None = None
    active_daemon_key: tuple[str, int] | None = None
    # What the driver calls this Session: its id, unless an earlier proxy took
    # that name with it. Locks, Stop and results stay on the Avibe id.
    driver_name: str | None = None
    observed_windows: set[tuple[int | None, int]] = field(default_factory=set)
    element_token_windows: dict[str, tuple[int, int]] = field(default_factory=dict)


_SurfaceKey = tuple[tuple[str, int], ToolSnapshot]


@dataclass(frozen=True)
class _ToolSurface:
    key: _SurfaceKey
    tools: list[dict[str, Any]]
    accepts_session: frozenset[str]
    names: frozenset[str]


def _require_state(state_path: Path) -> ComputerUseState:
    state = read_computer_use_state(state_path)
    if state is None:
        raise ComputerUseRuntimeUnavailable("computer-use runtime state is missing")
    return state


def _load_snapshot(state: ComputerUseState) -> _ToolSurface:
    try:
        snapshot_bytes = state.tool_snapshot.path.read_bytes()
    except OSError as exc:
        raise RuntimeError("computer-use tool snapshot is unreadable") from exc
    actual_sha256 = hashlib.sha256(snapshot_bytes).hexdigest()
    approved_names = COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS.get(actual_sha256)
    if actual_sha256 != state.tool_snapshot.sha256 or approved_names is None:
        raise RuntimeError("computer-use tool snapshot digest is not approved")
    payload = json.loads(snapshot_bytes.decode("utf-8"))
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise RuntimeError("computer-use tool snapshot has an unsupported schema")
    tools = payload.get("tools")
    if not isinstance(tools, list):
        raise RuntimeError("computer-use tool snapshot has no tools array")
    names = [tool.get("name") for tool in tools if isinstance(tool, dict)]
    if len(names) != len(approved_names) or set(names) != approved_names:
        raise RuntimeError("computer-use tool snapshot does not match the approved surface")

    accepted_session: set[str] = set()
    advertised: list[dict[str, Any]] = []
    for source in tools:
        if not isinstance(source, dict):
            raise RuntimeError("computer-use tool snapshot contains a non-object tool")
        tool = deepcopy(source)
        name = str(tool["name"])
        if name == SELECT_FILE:
            # Keep the private native capability without retaining a public
            # schema that contains Controller-generated proof fields.
            schema = tool.get("inputSchema")
            properties = schema.get("properties") if isinstance(schema, dict) else None
            if not isinstance(properties, dict) or "session" not in properties:
                raise RuntimeError("file selection tool has no session binding")
            accepted_session.add(name)
            continue
        if name in COMPUTER_USE_AGENT_FORBIDDEN_TOOLS:
            # The driver may still ship a user-owned control, such as cursor
            # visibility. An Agent reaches this server only, so it is never
            # advertised or callable from any entry.
            continue
        if name == "invoke_menu" and _windows_host():
            continue
        schema = tool.get("inputSchema")
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise RuntimeError(f"computer-use tool {name!r} has no object input schema")
        properties = schema.get("properties")
        if not isinstance(properties, dict):
            properties = {}
            schema["properties"] = properties
        if "session" in properties:
            accepted_session.add(name)
        properties["session"] = {
            "type": "string",
            "minLength": 1,
            "description": (
                "Required Avibe session id from the current conversation. "
                "Use the same value for every call in one task."
            ),
        }
        required = schema.get("required")
        if not isinstance(required, list):
            required = []
        schema["required"] = [*dict.fromkeys([*required, "session"])]
        tool.pop("outputSchema", None)
        advertised.append(tool)
    return _ToolSurface(
        (state.daemon_key, state.tool_snapshot),
        advertised,
        frozenset(accepted_session),
        frozenset(tool["name"] for tool in advertised) | ({SELECT_FILE} & accepted_session),
    )


def _bounded_diagnostic(value: Any) -> str | None:
    """Return a single-line diagnostic without carrying arbitrary payloads."""

    if isinstance(value, bytes):
        text = value[:_UPSTREAM_DIAGNOSTIC_SCAN_LIMIT].decode(
            "utf-8",
            errors="replace",
        )
    elif isinstance(value, str):
        text = value[:_UPSTREAM_DIAGNOSTIC_SCAN_LIMIT]
    else:
        return None
    text = "".join(
        character
        if character in "\r\n" or character >= " " and character != "\x7f"
        else " "
        for character in text
    )
    text = redact_provider_text(text)
    text = " ".join(text.split())
    if not text:
        return None
    if len(text) > _UPSTREAM_DETAIL_LIMIT:
        return text[: _UPSTREAM_DETAIL_LIMIT - 3].rstrip() + "..."
    return text


def _diagnostic_candidate(value: Any) -> str | bytes | None:
    if isinstance(value, (str, bytes)) and value.strip():
        return value
    return None


def _diagnostic_from_mapping(value: Any) -> str | bytes | None:
    if not isinstance(value, Mapping):
        return None
    for key in ("message", "reason", "detail", "error"):
        detail = _diagnostic_candidate(value.get(key))
        if detail:
            return detail
    return None


def _diagnostic_from_content(value: Any) -> str | bytes | None:
    if not isinstance(value, list):
        return None
    for item in value:
        if not isinstance(item, Mapping) or item.get("type") != "text":
            continue
        detail = _diagnostic_candidate(item.get("text"))
        if detail:
            return detail
    return None


def _driver_diagnostic_value(value: Any) -> Any:
    """Keep diagnostic structure while applying the existing prose redaction."""

    if isinstance(value, str):
        return _bounded_diagnostic(value) or ""
    if isinstance(value, dict):
        return {key: _driver_diagnostic_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_driver_diagnostic_value(item) for item in value]
    return value


def _passive_dialog_evidence(
    value: Any, *, picker_mode: str | None = None,
) -> dict[str, Any] | None:
    """Keep only the driver's safe notice evidence and read-only correlation."""
    if not isinstance(value, Mapping) or value.get("next_action") != "human_action_required":
        return None
    kind = value.get("kind")
    owners = {
        "system_privacy": "macOS privacy dialog",
        "credential": "macOS credential dialog",
        "unknown": "Unclassified dialog",
    }
    if kind == "app_dialog":
        owner = _bounded_diagnostic(value.get("owner"))
        if not owner:
            return None
    elif isinstance(kind, str) and kind in owners:
        owner = owners[kind]
    else:
        return None
    evidence = {
        "owner": owner,
        "kind": kind,
        "title": None,
        "buttons": None,
        "screenshot": None,
        "next_action": "human_action_required",
    }
    if (identity := dialog_identity(value)) is not None:
        pid, window_id, space_id = identity
        evidence["identity"] = {"pid": pid, "window_id": window_id, "space_id": space_id}
        if picker_mode and (proof := picker_proof({**value, "identity": evidence["identity"]})):
            if picker_mode == "private":
                evidence["file_picker"] = proof
            else:
                evidence["selectable_file_picker"] = True
    return evidence


def _blocked_observation_payload(value: Mapping[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    # A known blocker is an observation-only response, never an input surface.
    # Allow only structural fields even if the native result adds more data.
    preserved = ("pid", "window_id", "degraded_reason", "reason", "ax_diagnostics")
    return {
        **{key: _driver_diagnostic_value(value[key]) for key in preserved if key in value},
        "degraded": True,
        "observation_only": True,
        "elements": [],
        "blocked_by_dialog": evidence,
    }


def _readable_picker_evidence(proof: dict[str, int], pid: int) -> dict[str, Any]:
    return {
        "kind": "app_dialog", "owner": "Application", "next_action": "human_action_required",
        "identity": {"pid": pid, "window_id": proof["sheet_id"], "space_id": proof["space_id"]},
    }


def _selection_picker_observation(
    observation: Mapping[str, Any], target: Mapping[str, Any],
) -> tuple[dict[str, int] | None, dict[str, Any] | None]:
    payload = observation.get("structuredContent") or {}
    if observation.get("isError"):
        return None, (payload.get("params") or {}).get("blocked_by_dialog")
    evidence = payload.get("blocked_by_dialog")
    if payload.get("pid") != target.get("pid") or payload.get("window_id") != target.get("window_id"):
        return None, None
    proof = None
    if isinstance(evidence, dict):
        identity = dialog_identity(evidence)
        if identity and identity[0] == target["pid"]:
            proof = picker_proof(evidence)
    elif payload.get("observation_only") is not True and not payload.get("degraded"):
        proof = picker_fields(payload.get("file_picker"))
        if proof is not None:
            evidence = _readable_picker_evidence(proof, target["pid"])
    if proof is not None and proof["sheet_id"] == target["window_id"]:
        return None, None
    return proof, evidence


def _driver_error_params(
    value: Mapping[str, Any], *, tool_name: str | None = None, picker_mode: str | None = None,
) -> dict[str, Any]:
    structured_params = value.get("params")
    params = dict(structured_params) if isinstance(structured_params, dict) else {}
    params.pop("blocked_by_dialog", None)
    for key in ("message", "reason", "detail", "error"):
        if key not in params:
            continue
        diagnostic = _bounded_diagnostic(params[key])
        if diagnostic is None:
            params.pop(key)
        else:
            params[key] = diagnostic
    for key in ("refusal", "reason", "diagnostics", "pid", "window_id", "effect", "status"):
        if key in value:
            params[key] = _driver_diagnostic_value(value[key])
    if tool_name == "avibe_desktop_input":
        # Without a refresh frame, typing progress arrives on the driver error itself.
        sent = value.get("characters_sent")
        if isinstance(sent, int) and not isinstance(sent, bool) and sent >= 0:
            params["characters_sent"] = sent
    if tool_name == "invoke_menu":
        # Menu navigation/preparation can have effects before a later hop
        # refuses. Preserve the native attempts and restoration facts without
        # inferring non-dispatch or applying a new projection to old tools.
        params = _driver_diagnostic_value(params)
        for key in ("execution", "restoration"):
            if key in value:
                params[key] = _driver_diagnostic_value(value[key])
    refusal = value.get("refusal")
    evidence = _passive_dialog_evidence(value.get("blocked_by_dialog"), picker_mode=picker_mode)
    if isinstance(refusal, Mapping):
        if isinstance(params.get("refusal"), dict):
            params["refusal"].pop("blocked_by_dialog", None)
        if evidence is None:
            evidence = _passive_dialog_evidence(refusal.get("blocked_by_dialog"), picker_mode=picker_mode)
    if evidence is not None:
        params["blocked_by_dialog"] = evidence
    exit_code = value.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        params.setdefault("exit_code", exit_code)
    return params


def _error_result(
    code: str,
    message: str | None = None,
    *,
    detail: str | bytes | None = None,
    dispatched: bool | None = None,
    result_params: Mapping[str, Any] | None = None,
    **params: Any,
) -> dict[str, Any]:
    if dispatched is not None and dispatched is not False:
        raise ValueError("computer-use errors may only declare dispatched=false")
    payload_params = dict(result_params) if result_params is not None else {}
    payload_params.update(params)
    payload = {"code": code, "params": payload_params}
    if dispatched is False:
        payload["dispatched"] = False
    bounded_detail = _bounded_diagnostic(detail)
    if bounded_detail:
        # Keep detail for existing SDKs while exposing the same bounded
        # diagnostic under the conventional error.message field.
        payload["detail"] = bounded_detail
        payload["message"] = bounded_detail
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, sort_keys=True),
            }
        ],
        "structuredContent": payload,
        "isError": True,
    }


def _not_dispatched_error_result(result: Mapping[str, Any]) -> dict[str, Any]:
    structured = result.get("structuredContent")
    if not isinstance(structured, Mapping):
        return _error_result("computer_use_error", dispatched=False)
    code = structured.get("code")
    return _error_result(
        code if isinstance(code, str) else "computer_use_error",
        detail=structured.get("detail"),
        dispatched=False,
        result_params=(
            structured.get("params")
            if isinstance(structured.get("params"), Mapping)
            else None
        ),
    )


def _fold_file_selection_result(
    message: Mapping[str, Any], *, manual_blocker: Any = None,
) -> dict[str, Any]:
    # Never forward arbitrary native text. Only the documented transaction facts
    # can cross into CLI, SDK or logs, including after malformed driver output.
    result = message.get("result") if "error" not in message else None
    if not isinstance(result, Mapping) or not isinstance(payload := result.get("structuredContent"), Mapping):
        return _file_selection_error("file_selection_outcome_unknown", stage="transport")
    if (
        (result.get("isError") is None or result.get("isError") is False)
        and payload.get("status") == "handoff_unverified"
        and payload.get("effect") == "unverifiable"
        and payload.get("committed") is True
        and payload.get("panel_closed") is True
    ):
        return {"structuredContent": {
            "status": "handoff_unverified", "effect": "unverifiable", "committed": True, "panel_closed": True,
        }}
    nested = payload.get("refusal")
    facts = {**payload, **nested} if isinstance(nested, Mapping) else payload
    stage, code = (safe_result_label(facts.get(key), "") for key in ("stage", "code"))
    if (
        result.get("isError") is not True or not stage or not code
        or any(key not in facts or (type(facts[key]) is not bool and facts[key] is not None)
               for key in ("committed", "panel_closed"))
        or (facts.get("dispatched") is False and facts["committed"] is not False)
    ):
        return _file_selection_error("file_selection_outcome_unknown", stage="transport")
    committed, panel_closed = facts["committed"], facts["panel_closed"]
    blocker = None
    if facts.get("dispatched") is False and committed is False and panel_closed is not True:
        blocker = facts.get("blocked_by_dialog")
        if stage == "admission" and code in {
            "select_file_keyboard_layout_unsupported", "select_file_path_refused", "select_file_permissions_required",
        }:
            blocker = blocker or manual_blocker
    return _file_selection_error(
        code, stage=stage, committed=committed, panel_closed=panel_closed,
        dispatched=False if facts.get("dispatched") is False else None,
        blocker=blocker,
    )


def _file_selection_error(
    code: str, *, stage: str = "admission", dispatched: bool | None = None,
    committed: bool | None = None, panel_closed: bool | None = None, blocker: Any = None,
) -> dict[str, Any]:
    if dispatched is False and committed is None:
        committed = False
    params = {"stage": stage, "committed": committed, "panel_closed": panel_closed}
    if evidence := _passive_dialog_evidence(blocker):
        # Use the original handle's app name or the localized generic label.
        # Native file selection should never surface file names as diagnostics.
        for key in ("owner", "title", "buttons", "screenshot", "selectable_file_picker"):
            evidence.pop(key, None)
        params["blocked_by_dialog"] = evidence
    detail = translate_computer_error({"code": code}, translate=i18n_t, fallback="")
    return _error_result(code, dispatched=dispatched, result_params=params, detail=detail)


def _fold_tool_result(
    message: dict[str, Any],
    *,
    tool_name: str | None = None,
    picker_mode: str | None = None,
) -> dict[str, Any]:
    if tool_name == SELECT_FILE:
        return _fold_file_selection_result(message)
    if "error" in message:
        upstream_error = message.get("error")
        detail = _diagnostic_from_mapping(upstream_error)
        params: dict[str, Any] = {}
        if isinstance(upstream_error, Mapping):
            rpc_code = upstream_error.get("code")
            if isinstance(rpc_code, (int, str)) and not isinstance(rpc_code, bool):
                params["rpc_code"] = rpc_code
            if detail is None:
                detail = _diagnostic_from_mapping(upstream_error.get("data"))
        return _error_result(
            "upstream_error",
            detail=detail,
            result_params=params,
        )
    result = deepcopy(message.get("result"))
    if not isinstance(result, dict):
        return _error_result("upstream_protocol_error")
    structured = result.pop("structuredContent", None)
    if result.get("isError") is True:
        refusal = structured.get("refusal") if isinstance(structured, dict) else None
        error = refusal if isinstance(refusal, dict) else structured
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            code = error["code"]
            detail = (
                _diagnostic_from_mapping(error)
                or _diagnostic_from_mapping(structured)
                or _diagnostic_from_mapping(structured.get("params"))
                or _diagnostic_from_content(result.get("content"))
            )
            params = _driver_error_params(structured, tool_name=tool_name, picker_mode=picker_mode)
            if code == "app_dialog_unresolved" or (
                tool_name == "invoke_menu"
                and code in {"system_menu_unsupported", "menu_source_unproven", "menu_context_changed"}
            ):
                raw_detail = _bounded_diagnostic(detail)
                if raw_detail:
                    params["driver_detail"] = raw_detail
                detail = translate_computer_error({"code": code}, translate=i18n_t)
            return _error_result(
                code,
                detail=detail,
                dispatched=False if structured.get("dispatched") is False else None,
                result_params=params,
            )
        return _error_result(
            "upstream_tool_error",
            detail=_diagnostic_from_content(result.get("content")),
            tool=tool_name or "",
        )
    if structured is not None:
        if isinstance(structured, dict):
            evidence = _passive_dialog_evidence(structured.pop("blocked_by_dialog", None), picker_mode=picker_mode)
            untrusted_picker = structured.pop("file_picker", None)
            structured.pop("selectable_file_picker", None)
            if evidence is not None:
                if tool_name == "get_window_state":
                    structured = _blocked_observation_payload(structured, evidence)
                    result["content"] = []
                else:
                    structured["blocked_by_dialog"] = evidence
            elif (
                tool_name == "get_window_state" and structured.get("observation_only") is not True
                and not structured.get("degraded")
            ):
                if picker_mode and (proof := picker_fields(untrusted_picker)) is not None:
                    if picker_mode == "private":
                        structured["file_picker"] = proof
                    else:
                        structured["selectable_file_picker"] = True
            if untrusted_picker is not None and isinstance(result.get("content"), list):
                # Do not return an upstream textual copy of the private field.
                result["content"] = [
                    item for item in result["content"]
                    if isinstance(item, dict) and item.get("type") == "image"
                ]
            result["structuredContent"] = structured
        content = result.get("content")
        if not isinstance(content, list):
            content = []
        content.append(
            {
                "type": "text",
                "text": "Structured content:\n"
                + json.dumps(
                    structured,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            }
        )
        result["content"] = content
    result.pop("outputSchema", None)
    return result


def _window_key(arguments: Mapping[str, Any]) -> tuple[int | None, int] | None:
    target = arguments.get("target")
    if isinstance(target, dict) and target.get("kind") == "window":
        pid = target.get("pid")
        window_id = target.get("window_id")
    else:
        pid = arguments.get("pid")
        window_id = arguments.get("window_id")
    if isinstance(pid, bool) or not isinstance(pid, int):
        pid = None
    if isinstance(window_id, bool) or not isinstance(window_id, int):
        return None
    return (pid, window_id)


def _target_lock_keys(
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    element_token_windows: Mapping[str, tuple[int, int]] | None = None,
    launch_path: str | None = None,
) -> tuple[tuple[str, str], ...]:
    if tool_name in DESKTOP_TOOLS:
        return (("desktop", "global"),)
    if tool_name in _WINDOW_MUTATION_TOOLS or tool_name == SELECT_FILE:
        key = _window_key(arguments)
        if key is None or key[0] is None:
            element_token = arguments.get("element_token")
            if (
                isinstance(element_token, str)
                and element_token.strip()
                and element_token_windows is not None
            ):
                key = element_token_windows.get(element_token.strip())
        if key is None or key[0] is None:
            raise ComputerServerError(
                "window_target_required",
                "The operation must target an exact window with pid and window_id.",
            )
        pid, window_id = key
        window = ("window", f"{pid}:{window_id}")
        return (window, ("file_selection", "global")) if tool_name == SELECT_FILE else (window,)
    if tool_name == "launch_app":
        if _windows_host():
            if launch_path is None:
                raise ComputerServerError("invalid_arguments", "Windows launch requires a checked executable path.")
            return (("launch_path", launch_path),)
        identity = arguments.get("bundle_id") or arguments.get("name")
        if not isinstance(identity, str) or not identity.strip():
            raise ComputerServerError(
                "invalid_arguments",
                "launch_app must provide a bundle_id or name.",
            )
        return (("launch", identity.strip()),)
    if tool_name == "kill_app":
        pid = arguments.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise ComputerServerError(
                "invalid_arguments",
                "kill_app must provide a positive pid.",
            )
        return (("pid", str(pid)),)
    if tool_name == "clipboard_write":
        return (("clipboard", "clipboard"),)
    return ()


class _TargetLockLease:
    def __init__(
        self,
        manager: "_TargetLockManager",
        keys: tuple[tuple[str, str], ...],
    ) -> None:
        self._manager = manager
        self._keys = keys
        self._released = False
        self.retained = False

    async def __aenter__(self) -> "_TargetLockLease":
        return self

    async def __aexit__(self, *_exc_info: Any) -> None:
        if not self.retained:
            await self.release()

    async def release(self) -> None:
        if not self._released:
            self._released = True
            await self._manager.release(self._keys)


@dataclass
class _UnsettledFileSelection:
    daemon: tuple[str, int] | None
    lease: _TargetLockLease
    operation: FileSelection
    target: dict[str, Any]


_WorkerResult = TypeVar("_WorkerResult")


async def _file_admission_io(
    operation: FileSelection, run: Callable[[], _WorkerResult], *, discard: Callable[[], Any] | None = None,
) -> _WorkerResult:
    """Bound pre-dispatch I/O without losing ownership of a late-opened file."""
    if not operation.live():
        raise FileSelectionRefused("file_selection_interrupted")

    def checked() -> _WorkerResult:
        operation.require_not_revoked()
        return run()

    worker = operation.run_io(checked)
    stop = asyncio.create_task(operation.wait_stopped())
    accepted = False
    try:
        await asyncio.wait((worker, stop), timeout=_FILE_ADMISSION_IO_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        if not operation.live():
            raise FileSelectionRefused("file_selection_interrupted")
        if not worker.done():
            raise FileSelectionRefused("file_selection_admission_timeout")
        accepted = True
        return worker.result()
    finally:
        stop.cancel()
        if not accepted:
            async def dispose_late_result() -> None:
                try:
                    await worker
                    if discard is not None:
                        await operation.run_io(discard)
                except Exception:
                    # The worker's result is no longer usable even if it succeeded.
                    pass

            operation.track_io(asyncio.create_task(dispose_late_result()))


class _TargetLockManager:
    """In-process locks for one Controller's independently usable targets."""

    def __init__(self, *, wait_seconds: float = _TARGET_LOCK_WAIT_SECONDS) -> None:
        self._wait_seconds = wait_seconds
        self._condition = asyncio.Condition()
        self._held: dict[tuple[str, str], int] = {}

    @staticmethod
    def _conflicts(
        held_key: tuple[str, str],
        requested_key: tuple[str, str],
    ) -> bool:
        if held_key == requested_key:
            return True
        held_kind, held_value = held_key
        requested_kind, requested_value = requested_key
        if "desktop" in {held_kind, requested_kind}:
            return True
        if held_kind == "pid" and requested_kind == "window":
            return requested_value.startswith(f"{held_value}:")
        if held_kind == "window" and requested_kind == "pid":
            return held_value.startswith(f"{requested_value}:")
        return False

    def _available(self, keys: tuple[tuple[str, str], ...]) -> bool:
        return not any(
            self._conflicts(held_key, requested_key)
            for held_key in self._held
            for requested_key in keys
        )

    async def acquire(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        element_token_windows: Mapping[str, tuple[int, int]] | None = None,
        launch_path: str | None = None,
    ) -> _TargetLockLease:
        keys = _target_lock_keys(
            tool_name,
            arguments,
            element_token_windows=element_token_windows,
            launch_path=launch_path,
        )
        if not keys:
            return _TargetLockLease(self, ())
        deadline = asyncio.get_running_loop().time() + self._wait_seconds
        async with self._condition:
            while not self._available(keys):
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise ComputerServerError(
                        "target_busy",
                        "The requested Computer Use target is busy.",
                    )
                try:
                    await asyncio.wait_for(self._condition.wait(), remaining)
                except asyncio.TimeoutError as exc:
                    raise ComputerServerError(
                        "target_busy",
                        "The requested Computer Use target is busy.",
                    ) from exc
            for key in keys:
                self._held[key] = self._held.get(key, 0) + 1
        return _TargetLockLease(self, keys)

    async def release(self, keys: tuple[tuple[str, str], ...]) -> None:
        if not keys:
            return
        async with self._condition:
            for key in keys:
                count = self._held.get(key, 0)
                if count <= 1:
                    self._held.pop(key, None)
                else:
                    self._held[key] = count - 1
            self._condition.notify_all()


def _remove_legacy_lease_files(directory: Path) -> None:
    for filename in (_LEGACY_LEASE_FILE, _LEGACY_LEASE_LOCK_FILE):
        try:
            (directory / filename).unlink()
        except FileNotFoundError:
            continue
        except OSError:
            logger.debug(
                "could not remove legacy Computer Use file %s",
                directory / filename,
                exc_info=True,
            )


def _has_non_finite_number(value: Any) -> bool:
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, bool):
            continue
        if isinstance(current, float):
            if not math.isfinite(current):
                return True
        elif isinstance(current, Mapping):
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)
    return False


def _validate_input(tool_name: str, arguments: Mapping[str, Any]) -> None:
    if tool_name in DESKTOP_TOOLS:
        required = {"session", "frame_id", "action"} if tool_name == DESKTOP_INPUT else {"session"}
        if set(arguments) != required or (
            tool_name == DESKTOP_INPUT
            and (
                not isinstance(arguments.get("frame_id"), str)
                or not isinstance(arguments.get("action"), dict)
                or _has_non_finite_number(arguments["action"])
            )
        ):
            raise ComputerServerError("invalid_arguments", "Desktop input requires an observation frame and a typed action.")
        return
    if tool_name == "invoke_menu":
        # The native menu contract addresses one exact window, not an element
        # token or a nested input target. Neither may bypass its observation.
        pid, window_id = arguments.get("pid"), arguments.get("window_id")
        if (
            isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0
            or isinstance(window_id, bool) or not isinstance(window_id, int) or window_id <= 0
            or "element_token" in arguments or "target" in arguments
        ):
            raise ComputerServerError(
                "window_target_required",
                "invoke_menu must provide pid and window_id without another target.",
            )
    if tool_name == "launch_app":
        if _windows_host():
            _validate_windows_launch_arguments(arguments)
        elif "path" in arguments:
            raise ComputerServerError("invalid_arguments", "Literal executable launches are Windows-only.")
    if "click_mode" in arguments and tool_name != "click":
        raise ComputerServerError(
            "invalid_arguments",
            "click_mode is valid only for the click tool.",
        )
    if tool_name not in _INPUT_TOOLS:
        return
    if "click_mode" in arguments:
        click_mode = arguments.get("click_mode")
        if not isinstance(click_mode, str) or click_mode not in {"auto", "raw"}:
            raise ComputerServerError(
                "invalid_arguments",
                'click_mode must be "auto" or "raw".',
            )
        if click_mode == "raw":
            pid = arguments.get("pid")
            window_id = arguments.get("window_id")
            x = arguments.get("x")
            y = arguments.get("y")
            count = arguments.get("count", 1)
            modifiers = arguments.get("modifier", [])
            if (
                isinstance(pid, bool)
                or not isinstance(pid, int)
                or isinstance(window_id, bool)
                or not isinstance(window_id, int)
                or isinstance(x, bool)
                or not isinstance(x, (int, float))
                or isinstance(y, bool)
                or not isinstance(y, (int, float))
                or arguments.get("element_token") is not None
                or arguments.get("target") is not None
                or arguments.get("action", "press") not in {"press", "click"}
                or arguments.get("button", "left") != "left"
                or arguments.get("delivery_mode", "background") != "background"
                or isinstance(count, bool)
                or not isinstance(count, int)
                or count != 1
                or not isinstance(modifiers, list)
                or modifiers
            ):
                raise ComputerServerError(
                    "invalid_arguments",
                    'click_mode="raw" requires an exact pid + window_id '
                    "background left-click with x/y, count=1, and no modifiers.",
                )
    # ``delivery_mode`` passes through: the driver owns the background default
    # and the bounded foreground rung, and a change of focus is not a refusal.
    if "scope" in arguments and arguments.get("scope") != "window":
        raise ComputerServerError(
            "window_target_required",
            "Input must use the approved window location.",
        )
    element_token = arguments.get("element_token")
    has_element_token = isinstance(element_token, str) and bool(element_token.strip())
    target = arguments.get("target")
    if target is not None:
        if (
            not isinstance(target, dict)
            or set(target) - _ALLOWED_TARGET_KEYS
            or target.get("kind") != "window"
            or isinstance(target.get("pid"), bool)
            or not isinstance(target.get("pid"), int)
            or isinstance(target.get("window_id"), bool)
            or not isinstance(target.get("window_id"), int)
        ):
            raise ComputerServerError(
                "window_target_required",
                "The input target shape is not an approved exact window target.",
            )
    elif not has_element_token:
        pid = arguments.get("pid")
        window_id = arguments.get("window_id")
        if (
            isinstance(pid, bool)
            or not isinstance(pid, int)
            or isinstance(window_id, bool)
            or not isinstance(window_id, int)
        ):
            raise ComputerServerError(
                "window_target_required",
                "Input must provide pid and window_id, or an element token.",
            )


_OBSERVE_SESSION_MISSING_LABELS: Mapping[str, str] = {
    "computer_use_switch": "Computer Use is turned off in Avibe Settings -> Computer Use",
    "full_desktop_switch": "Allow full desktop control is off in Avibe Settings -> Computer Use",
    "config_recovery": "Avibe config is in recovery mode",
    "config_unreadable": "Avibe config cannot be read",
    "accessibility": "macOS Accessibility permission",
    "screen_recording": "macOS Screen & System Audio Recording permission",
    "screen_locked": "the screen is locked",
    "desktop_unavailable": "the interactive desktop is unavailable",
    "administrator_runtime_refused": "Avibe is running as administrator (relaunch as a standard user)",
    "desktop_app_not_running": "Avibe Desktop is not running",
    "desktop_app_update_required": "Avibe Desktop needs an update for whole-desktop control",
    "daemon_unreachable": "the Computer Use driver is not reachable",
    "driver_health_unavailable": "the Computer Use driver did not return permission status",
    "needs_runtime": "the Avibe service needs a restart or update for Computer Use",
    "runtime_unavailable": "the Avibe service is restarting or unavailable (not a missing permission)",
    "desktop_runtime_unavailable": "Avibe Desktop is not running on this host",
    "runtime_too_old": "the Avibe service does not support this Computer Use contract",
    "starting": "Computer Use is still starting",
    "error": "Computer Use reported a startup or runtime error (not a missing permission)",
    "platform_unsupported": "Computer Use is not supported on this platform",
    "ax_capability": "Computer Use driver Accessibility check failed (ax_capability); this is not a missing permission",
    "capture_failed": "Computer Use driver screen capture check failed (capture_failed); this is not a missing permission",
    "state_unverified": "the Computer Use state file could not be verified",
    "lock_unverified": "the Avibe Desktop lock file could not be verified",
    "pipe_unverified": "the Windows Computer Use pipe could not be verified",
}
_WHOLE_DESKTOP_ONLY_BLOCKERS = frozenset({
    "full_desktop_switch",
    "config_recovery",
    "config_unreadable",
    "desktop_app_update_required",
})


def _observe_session_missing_label(code: str) -> str:
    """Return a plain-English label for every blocker code, never a bare internal code."""
    label = _OBSERVE_SESSION_MISSING_LABELS.get(code)
    if label:
        return label
    reason_key = _COMPUTER_REASON_I18N_KEYS.get(code)
    if reason_key:
        translated = i18n_t(reason_key, "en")
        if translated and translated != reason_key:
            return translated
    return f"Computer Use driver fault ({code}); this is not a permission finding"


def _parse_health_report_tcc(result: Mapping[str, Any]) -> tuple[bool | None, bool | None]:
    """Extract live macOS TCC booleans from cua-driver's read-only health_report."""
    if result.get("isError") is True:
        return None, None
    raw_payload = result.get("structuredContent")
    payload: Mapping[str, Any] | None = raw_payload if isinstance(raw_payload, Mapping) else None
    if payload is None:
        content = result.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                    try:
                        parsed = json.loads(item["text"])
                    except ValueError:
                        continue
                    if isinstance(parsed, dict):
                        payload = parsed
                        break
    checks = payload.get("checks") if isinstance(payload, dict) else None
    if not isinstance(checks, list):
        return None, None
    accessibility: bool | None = None
    screen_recording: bool | None = None
    for entry in checks:
        if not isinstance(entry, dict):
            continue
        check_name = entry.get("name")
        check_status = entry.get("status")
        if check_name == "tcc_accessibility":
            if check_status == "pass":
                accessibility = True
            elif check_status == "fail":
                accessibility = False
        elif check_name == "tcc_screen_recording":
            if check_status == "pass":
                screen_recording = True
            elif check_status == "fail":
                screen_recording = False
    return accessibility, screen_recording


def _format_observe_session_summary(
    *,
    window_control_available: bool,
    whole_desktop_available: bool,
    whole_desktop_observe_available: bool,
    missing: list[str],
) -> str:
    if whole_desktop_available:
        return "Whole desktop observation and input are available now."
    phrases = [_observe_session_missing_label(item) for item in missing]
    missing_text = "; ".join(phrases) if phrases else "unknown condition"
    if whole_desktop_observe_available:
        return (
            "Whole desktop observation is available, but desktop input is not available. "
            f"Blocked by: {missing_text}."
        )
    if window_control_available:
        return (
            "Window control is available; whole desktop observation and input are not available. "
            f"Blocked by: {missing_text}."
        )
    return f"Whole desktop and window control are not available. Blocked by: {missing_text}."


class ComputerUseServer:
    def __init__(
        self,
        *,
        state_path: Path | None = None,
        status_reader: Callable[[], ComputerUseStatus] | None = None,
        upstream_factory: Callable[[ComputerUseState], Awaitable[Upstream]] = JsonRpcUpstream.start,
        target_lock_manager: _TargetLockManager | None = None,
    ) -> None:
        self._state_path = state_path or computer_use_state_path()
        _remove_legacy_lease_files(self._state_path.parent)
        # Construction is synchronous, so this first read is the only one that
        # may block its caller. Every later read happens off the event loop.
        self._surface = _load_snapshot(_require_state(self._state_path))
        self._status_reader = status_reader or (
            lambda: effective_computer_use_status(state_path=self._state_path)
        )
        self._upstream_factory = upstream_factory
        self._target_lock_manager = target_lock_manager or _TargetLockManager()
        self._upstream: Upstream | None = None
        self._upstream_key: _SurfaceKey | None = None
        self._upstream_lock = asyncio.Lock()
        self._closing_upstreams = 0
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._sessions: dict[str, _SessionState] = {}
        self._in_flight_desktop_inputs: dict[str, int] = {}
        self._desktop_interrupts: set[asyncio.Task[None]] = set()
        self._selection_tasks: set[asyncio.Task[Any]] = set()
        self._active_selection: FileSelection | None = None
        self._unsettled_selection: _UnsettledFileSelection | None = None
        self._file_settlement_lock = asyncio.Lock()
        self._file_settlement_task: asyncio.Task[bool] | None = None
        # A stalled file open must not hold up interpreter shutdown on restart.
        self._file_io_executor = DaemonPool(1, thread_name_prefix="computer-use-file")
        self._file_io_owner: FileSelection | None = None
        self._file_io_closing = False
        self._file_audit_failed = threading.Event()

    def interrupt_desktop_input(self, session_id: str) -> bool:
        """Request native interruption without waiting for policy I/O on Stop."""
        session_id = session_id.strip()
        active = self._active_selection
        interrupted_selection = active is not None and active.session == session_id
        if interrupted_selection:
            active.revoke()
        if self._in_flight_desktop_inputs.get(session_id, 0) <= 0:
            return interrupted_selection
        # The global desktop lease permits one dispatch. Stop and its Turn's
        # finally block can request the same interrupt before the write finishes.
        if self._desktop_interrupts:
            return True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            threading.Thread(target=self._write_desktop_interrupt, daemon=True).start()
        else:
            task = loop.create_task(self._republish_desktop_policy_for_interrupt())
            self._desktop_interrupts.add(task)
            task.add_done_callback(self._desktop_interrupts.discard)
        return True

    def interrupt_file_selection_for_script(self, token: str) -> None:
        active = self._active_selection
        if active is not None and active.script_token == token:
            active.revoke()

    async def select_file(
        self, arguments: dict[str, Any], operation: FileSelection, *, handle_descriptor: Any = _NO_SCRIPT_HANDLE,
    ) -> dict[str, Any]:
        """Keep the leases and file descriptor in a task that can settle after cancellation."""
        if self._file_io_closing:
            return _file_selection_error("file_selection_unavailable", dispatched=False)
        if self._file_io_owner is not None:
            # Refuse before submitting any worker or audit append. Filesystem
            # calls cannot be cancelled in Python, even after the request ends.
            return _file_selection_error("file_selection_admission_busy", dispatched=False)
        self._file_io_owner = operation
        operation.bind_loop(self._file_io_executor)
        task = asyncio.create_task(self._select_file_attempt(arguments, operation, handle_descriptor))
        self._selection_tasks.add(task)

        def release_owner() -> None:
            if self._file_io_owner is operation:
                self._file_io_owner = None
            if self._file_io_closing:
                self._file_io_executor.shutdown(wait=False)

        async def drain_then_release() -> None:
            await operation.drain_io()
            release_owner()

        def attempt_finished(completed: asyncio.Task[Any]) -> None:
            self._selection_tasks.discard(completed)
            if operation.io_pending():
                drain = asyncio.create_task(drain_then_release())
                self._selection_tasks.add(drain)
                drain.add_done_callback(self._selection_tasks.discard)
            else:
                release_owner()

        task.add_done_callback(attempt_finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            operation.revoke()
            raise

    async def _select_file_attempt(
        self, arguments: dict[str, Any], operation: FileSelection, handle_descriptor: Any,
    ) -> dict[str, Any]:
        if not file_selection_supported():
            return _file_selection_error("file_selection_unavailable", dispatched=False)
        audit = FileSelectionAudit(self._state_path)
        result = await self.call_tool(
            SELECT_FILE, arguments, selection=operation, handle_descriptor=handle_descriptor,
        )

        def record() -> None:
            try:
                audit.record(operation, arguments, result)
            except OSError:
                self._file_audit_failed.set()
                logger.warning("Computer Use could not write a file selection audit record")
            else:
                self._file_audit_failed.clear()

        already_busy = operation.io_pending()
        writing = operation.run_io(record)
        if not already_busy:
            try:
                await asyncio.wait_for(asyncio.shield(writing), _FILE_ADMISSION_IO_SECONDS)
            except asyncio.TimeoutError:
                logger.warning("Computer Use file selection audit write is delayed")
        return result

    async def _dispatch_file_selection(
        self, upstream: Upstream, arguments: dict[str, Any], operation: FileSelection,
        surface: _ToolSurface, state: ComputerUseState, session_state: _SessionState, lease: _TargetLockLease,
        *, may_revive: bool,
    ) -> dict[str, Any]:
        self._active_selection = operation
        evidence = None
        stage = "picker_observation"
        publishing = False
        published = False
        retained = False
        target = {key: arguments[key] for key in ("session", "pid", "window_id")}

        def retain() -> None:
            nonlocal retained
            retained = lease.retained = True
            self._unsettled_selection = _UnsettledFileSelection(state.daemon_key, lease, operation, target)

        try:
            if not operation.live():
                return _file_selection_error("file_selection_interrupted", dispatched=False)
            observation = await self._upstream_call(
                upstream, "get_window_state", {**target, "include_screenshot": False}, picker_mode="private",
            )
            # Stop can land during the read. Do not touch the filesystem or
            # present this stale blocker as a manual fallback after revocation.
            if not operation.live():
                raise FileSelectionRefused("file_selection_interrupted")
            if may_revive and _driver_session_ended(observation):
                raise _DriverSessionEnded("get_window_state")
            self._retire_blocked_observation(target, observation, session_state)
            proof, evidence = _selection_picker_observation(observation, target)
            if proof is None:
                return _file_selection_error("file_picker_unavailable", dispatched=False, stage=stage, blocker=evidence)
            for current in self._sessions.values():
                self._retire_window_observation(target, current)
            stage = "path_admission"
            parts = selection_path_parts(arguments["path"])
            if self._file_audit_failed.is_set():
                raise FileSelectionRefused("file_selection_audit_unavailable")
            try:
                await _file_admission_io(operation, FileSelectionAudit(self._state_path).check_available)
            except OSError as exc:
                raise FileSelectionRefused("file_selection_audit_unavailable") from exc
            opened = open_selection(parts)
            identity = await _file_admission_io(
                operation, opened.__enter__, discard=lambda: opened.__exit__(None, None, None),
            )
            try:
                stage = "policy_publication"
                await _file_admission_io(operation, lambda: self._revalidate_daemon_key(surface.key))
                if self._upstream is not upstream or self.dialog_generation(operation.session) != upstream.serial:
                    raise _DaemonGenerationChanged()
                publishing = True
                operation.begin_publication()
                revision = await _file_admission_io(
                    operation, lambda: operation.publish(self._state_path, target, proof, identity),
                )
                published = True
                # Recheck the live daemon and Turn after the worker has written
                # and flushed the short-lived policy. Never send a revoked nonce.
                await _file_admission_io(operation, lambda: self._revalidate_daemon_key(surface.key))
                if self._upstream is not upstream or self.dialog_generation(operation.session) != upstream.serial:
                    raise _DaemonGenerationChanged()
                if not operation.live():
                    raise FileSelectionRefused("file_selection_interrupted")
                operation.generation = upstream.serial
                try:
                    response = await upstream.request("tools/call", {"name": SELECT_FILE, "arguments": {
                        **arguments, "picker": proof, "file_identity": identity, "policy_revision": revision,
                    }})
                    result = _fold_file_selection_result(response, manual_blocker=evidence if operation.live() else None)
                    if result.get("isError") and result["structuredContent"]["params"]["committed"] is None:
                        retain()
                    return result
                except (Exception, asyncio.CancelledError):
                    retain()
                    raise
                finally:
                    for current in self._sessions.values():
                        self._retire_window_observation(target, current)
            finally:
                already_busy = operation.io_pending() and not published
                if publishing:
                    operation.retire_policy()
                closing = operation.run_io(lambda: opened.__exit__(None, None, None))
                if not already_busy:
                    try:
                        await asyncio.wait_for(asyncio.shield(closing), _FILE_ADMISSION_IO_SECONDS)
                    except asyncio.TimeoutError:
                        logger.warning("Computer Use file descriptor cleanup is delayed")
        except FileSelectionRefused as exc:
            return _file_selection_error(
                str(exc), dispatched=False, stage=stage,
                blocker=evidence if stage in {"path_admission", "policy_publication"} and operation.live() else None,
            )
        finally:
            try:
                if published:
                    try:
                        revoked = await asyncio.wait_for(operation.settle_policy(), _FILE_SETTLEMENT_PROBE_SECONDS)
                    except asyncio.TimeoutError:
                        revoked = False
                    if not revoked and operation.generation is not None and not retained:
                        retain()
            finally:
                if self._active_selection is operation:
                    self._active_selection = None

    async def _retire_unsettled_file_selection(
        self, upstream: Upstream, surface: _ToolSurface,
    ) -> bool:
        """Release only after generation retirement or same-daemon native proof."""
        if self._unsettled_selection is None:
            return True
        if self._file_io_closing or (self._file_settlement_task is not None and not self._file_settlement_task.done()):
            return False

        async def prove_idle(pending: _UnsettledFileSelection) -> bool:
            if not await pending.operation.settle_policy():
                return False
            response = await upstream.request("tools/call", {"name": "get_window_state", "arguments": {
                **pending.target, "include_accessibility_tree": False, "include_screenshot": False,
                "query": FILE_SELECTION_SETTLEMENT_QUERY,
            }})
            result = response.get("result") if isinstance(response, Mapping) and "error" not in response else None
            return (
                isinstance(result, Mapping)
                and (result.get("isError") is None or result.get("isError") is False)
                and result.get("structuredContent") == {"file_selection_check": "idle"}
            )

        async def is_current(pending: _UnsettledFileSelection) -> bool:
            await asyncio.to_thread(self._revalidate_daemon_key, surface.key)
            return (
                not self._file_io_closing
                and self._unsettled_selection is pending
                and self._active_selection is not pending.operation
                and self._upstream is upstream
                and self._upstream_key == surface.key
                and upstream.alive
            )

        async def settle() -> bool:
            async with self._file_settlement_lock:
                pending = self._unsettled_selection
                if pending is None:
                    return True
                if self._active_selection is pending.operation:
                    return False
                try:
                    # A call admitted by a formerly live daemon cannot retire a
                    # newer call's reservation, even if their keys differ.
                    if not await is_current(pending):
                        return False
                    if pending.daemon == surface.key[0]:
                        if SELECT_FILE not in surface.names:
                            return False
                        if not await asyncio.wait_for(prove_idle(pending), _FILE_SETTLEMENT_PROBE_SECONDS):
                            return False
                        if not await is_current(pending):
                            return False
                except (asyncio.TimeoutError, _DaemonGenerationChanged, UpstreamUnavailable, OSError):
                    return False
                await asyncio.shield(pending.lease.release())
                if self._unsettled_selection is pending:
                    self._unsettled_selection = None
                return True

        # Keep the lock owner alive until the state read is actually finished.
        # A caller leaving cannot build a queue of abandoned rechecks.
        self._file_settlement_task = task = asyncio.create_task(settle())
        try:
            return await asyncio.wait_for(asyncio.shield(task), _FILE_SETTLEMENT_PROBE_SECONDS)
        except asyncio.TimeoutError:
            return False

    def _write_desktop_interrupt(self) -> None:
        try:
            if not republish_desktop_policy_revision(self._state_path):
                logger.warning("Desktop input interruption could not publish policy")
        except Exception:
            logger.warning("Desktop input interruption failed", exc_info=True)

    async def _republish_desktop_policy_for_interrupt(self) -> None:
        try:
            await asyncio.to_thread(self._write_desktop_interrupt)
        except Exception:
            logger.warning("Desktop input interruption worker unavailable", exc_info=True)

    async def _drain_desktop_interrupts(self) -> None:
        if self._desktop_interrupts:
            await asyncio.gather(*(asyncio.shield(task) for task in self._desktop_interrupts))

    async def _dispatch_desktop_input(
        self, upstream: Upstream, session: str, arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        active = self._in_flight_desktop_inputs
        active[session] = active.get(session, 0) + 1
        try:
            return await self._upstream_call(upstream, DESKTOP_INPUT, arguments)
        except asyncio.CancelledError:
            # Cancelling the proxy waiter does not cancel native input already sent.
            self.interrupt_desktop_input(session)
            raise
        finally:
            active[session] -= 1
            if not active[session]:
                del active[session]

    def _surface_for(self, state: ComputerUseState) -> _ToolSurface:
        """Reload the checked snapshot when the published daemon changes.

        Blocking: reads and hashes the snapshot file, so call it from a worker
        thread, never directly on the event loop.
        """
        surface = self._surface
        if surface.key != (state.daemon_key, state.tool_snapshot):
            surface = self._surface = _load_snapshot(state)
        return surface

    def _published_tools(self) -> list[dict[str, Any]]:
        """Blocking. Standalone MCP keeps its window-scoped inventory."""
        try:
            state = read_computer_use_state(self._state_path)
            if state is None:
                return []
            surface = self._surface_for(state)
            if DESKTOP_TOOLS.isdisjoint(surface.names):
                return deepcopy(surface.tools)
            return [deepcopy(tool) for tool in surface.tools if tool["name"] not in DESKTOP_TOOLS]
        except (OSError, RuntimeError, ComputerUseStateError):
            return []

    async def tools(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._published_tools)

    def _revalidate_daemon_key(self, expected: _SurfaceKey) -> None:
        status = self._status_reader()
        state = status.state
        current = None if state is None else (state.daemon_key, state.tool_snapshot)
        if status.status != "ready" or current != expected:
            raise _DaemonGenerationChanged(
                "computer-use daemon generation changed before forwarding"
            )

    async def _ensure_upstream(self, state: ComputerUseState) -> Upstream:
        async with self._upstream_lock:
            key = (state.daemon_key, state.tool_snapshot)
            if (
                self._upstream is not None
                and self._upstream.alive
                and self._upstream_key == key
            ):
                return self._upstream
            previous = self._upstream
            self._upstream = None
            self._upstream_key = None
            if previous is not None:
                await self._close_upstream(previous)
            upstream = await self._upstream_factory(state)
            self._upstream = upstream
            self._upstream_key = key
            for session_state in self._sessions.values():
                session_state.active_proxy_serial = None
                session_state.active_daemon_key = None
                session_state.observed_windows.clear()
                session_state.element_token_windows.clear()
            return upstream

    async def _discard_upstream(self, upstream: Upstream) -> None:
        """Drop and close the exact transport that reported a failure."""

        async with self._upstream_lock:
            current = self._upstream is upstream
            if current:
                self._upstream = None
                self._upstream_key = None
                for session_state in self._sessions.values():
                    session_state.active_proxy_serial = None
                    session_state.active_daemon_key = None
                    session_state.observed_windows.clear()
                    session_state.element_token_windows.clear()
        # Close even when another transport has already replaced the shared
        # slot. The failed process still belongs to this request and must not
        # remain alive merely because it lost the race to replacement.
        await self._close_upstream(upstream)

    async def _close_upstream(self, upstream: Upstream) -> None:
        self._closing_upstreams += 1
        try:
            await upstream.close()
        finally:
            self._closing_upstreams -= 1

    async def _upstream_call(
        self,
        upstream: Upstream,
        name: str,
        arguments: Mapping[str, Any],
        *,
        picker_mode: str | None = None,
    ) -> dict[str, Any]:
        response = await upstream.request(
            "tools/call",
            {"name": name, "arguments": dict(arguments)},
        )
        return _fold_tool_result(response, tool_name=name, picker_mode=picker_mode)

    @staticmethod
    def _commit_session_ended(session_state: _SessionState) -> None:
        session_state.active_proxy_serial = None
        session_state.active_daemon_key = None
        session_state.observed_windows.clear()
        session_state.element_token_windows.clear()

    @staticmethod
    def _commit_session_started(
        session_state: _SessionState,
        upstream: Upstream,
        state: ComputerUseState,
    ) -> None:
        session_state.active_proxy_serial = upstream.serial
        session_state.active_daemon_key = state.daemon_key

    async def _prepare_session(
        self,
        upstream: Upstream,
        session: str,
        state: ComputerUseState,
        session_state: _SessionState,
        *,
        explicit_start: bool,
        may_rename: bool,
    ) -> bool:
        """Begin this Session at the driver; True if that took a fresh name."""

        active = (
            session_state.active_proxy_serial == upstream.serial
            and session_state.active_daemon_key == state.daemon_key
        )
        if active or explicit_start:
            return False
        name = session_state.driver_name or session
        result = await self._upstream_call(upstream, "start_session", {"session": name})
        renamed = bool(result.get("isError")) and may_rename and await self._name_has_ended(upstream, name)
        if renamed:
            # The id stays in front, for the driver's audit log names it.
            name = f"{session}-{secrets.token_hex(4)}"
            result = await self._upstream_call(upstream, "start_session", {"session": name})
        if result.get("isError"):
            logger.warning(
                "computer-use driver refused to begin session %s: %s",
                session,
                _bounded_diagnostic(json.dumps(result.get("structuredContent"), default=str)),
            )
            raise ComputerServerError(
                "session_unavailable",
                "The driver could not create the named computer-use session.",
            )
        session_state.driver_name = name
        self._commit_session_started(
            session_state,
            upstream,
            state,
        )
        return renamed

    async def _name_has_ended(self, upstream: Upstream, name: str) -> bool:
        """Whether the driver itself says that this name is over.

        A name belongs to the proxy that began it and ends with it; no later
        proxy may begin it again. ``start_session`` refuses alike whether its
        owner still lives or is gone, so ask with a read that touches nothing:
        only an ended name is refused there as ended. The driver learns of a
        proxy's end a moment after it, hence the short wait.
        """

        loop = asyncio.get_running_loop()
        deadline = loop.time() + _NAME_RELEASE_SECONDS
        while True:
            answer = await self._upstream_call(upstream, "get_screen_size", {"session": name})
            if _driver_session_ended(answer) and not self._closing_upstreams:
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.05)

    def _require_observation(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        session_state: _SessionState,
    ) -> None:
        if tool_name not in _INPUT_TOOLS:
            return
        element_token = arguments.get("element_token")
        if isinstance(element_token, str) and element_token.strip():
            if element_token.strip() not in session_state.element_token_windows:
                raise ComputerServerError(
                    "observe_first",
                    "Observe this exact window with get_window_state or zoom before sending input.",
                )
            return
        key = _window_key(arguments)
        if key is None:
            return
        wildcard = (None, key[1])
        if key not in session_state.observed_windows and wildcard not in session_state.observed_windows:
            raise ComputerServerError(
                "observe_first",
                "Observe this exact window with get_window_state or zoom before sending input.",
            )

    @staticmethod
    def _element_tokens(value: Any) -> set[str]:
        tokens: set[str] = set()

        def visit(current: Any) -> None:
            if isinstance(current, Mapping):
                token = current.get("element_token")
                if isinstance(token, str) and token.strip():
                    tokens.add(token.strip())
                for nested in current.values():
                    visit(nested)
            elif isinstance(current, list):
                for nested in current:
                    visit(nested)

        visit(value)
        return tokens

    @staticmethod
    def _retire_blocked_observation(
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
        session_state: _SessionState,
    ) -> bool:
        payload = result.get("structuredContent")
        if not isinstance(payload, Mapping):
            return False
        if result.get("isError") is True:
            payload = payload.get("params")
            if not isinstance(payload, Mapping):
                return False
        if _passive_dialog_evidence(payload.get("blocked_by_dialog")) is None:
            return False
        ComputerUseServer._retire_window_observation(arguments, session_state)
        return True

    @staticmethod
    def _retire_window_observation(arguments: Mapping[str, Any], session_state: _SessionState) -> None:
        key = _window_key(arguments)
        if key is None or key[0] is None:
            token = arguments.get("element_token")
            if isinstance(token, str):
                key = session_state.element_token_windows.get(token, key)
        if key is not None:
            session_state.observed_windows.discard(key)
            session_state.observed_windows.discard((None, key[1]))
            for token, target in list(session_state.element_token_windows.items()):
                if target == key or (key[0] is None and target[1] == key[1]):
                    del session_state.element_token_windows[token]

    def _record_observation(
        self,
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
        session_state: _SessionState,
    ) -> None:
        key = _window_key(arguments)
        if key is not None:
            session_state.observed_windows.add(key)
        structured = result.get("structuredContent")
        if not isinstance(structured, Mapping):
            return

        observed_pid = structured.get("pid")
        observed_window_id = structured.get("window_id")
        if (
            isinstance(observed_pid, int)
            and not isinstance(observed_pid, bool)
            and isinstance(observed_window_id, int)
            and not isinstance(observed_window_id, bool)
        ):
            exact_key = (observed_pid, observed_window_id)
        elif key is not None and key[0] is not None:
            exact_key = key
        else:
            exact_key = None
        if exact_key is not None:
            for token in self._element_tokens(structured):
                session_state.element_token_windows[token] = exact_key

    async def _probe_macos_driver_permissions(
        self,
        state: ComputerUseState,
    ) -> tuple[bool, bool | None, bool | None]:
        """Ask the live macOS cua-driver for its own TCC grants via health_report.

        Returns `(reachable, accessibility, screen_recording)`. Never triggers a
        macOS permission prompt and never mutates driver session state.
        """
        for attempt in range(2):
            upstream: Upstream | None = None
            try:
                upstream = await self._ensure_upstream(state)
                result = await self._upstream_call(
                    upstream,
                    "health_report",
                    {"include": ["tcc_accessibility", "tcc_screen_recording"]},
                )
            except (UpstreamUnavailable, RuntimeError, OSError):
                if upstream is not None:
                    await self._discard_upstream(upstream)
                if attempt == 0:
                    continue
                return False, None, None
            accessibility, screen_recording = _parse_health_report_tcc(result)
            return True, accessibility, screen_recording
        return False, None, None

    async def _observe_session(self, session: str) -> dict[str, Any]:
        """Answer whether whole-desktop and window control are available now and what is missing.

        Uses the same admission gates as real observation and input calls (never
        the driver's deprecated legacy session-escalation fields).
        """
        is_windows = _windows_host()
        platform_name = "windows" if is_windows else "macos"
        status = await asyncio.to_thread(self._status_reader)
        computer_use = status.status
        switch_on = await asyncio.to_thread(desktop_control_enabled)
        if switch_on:
            whole_desktop_switch = "on"
            switch_blocker: str | None = None
        else:
            switch_blocker = await asyncio.to_thread(desktop_control_disabled_reason)
            if switch_blocker == "platform_unsupported":
                # Portable unit tests on Linux stub _windows_host() without changing sys.platform.
                switch_blocker = "full_desktop_switch"
            whole_desktop_switch = "config_recovery" if switch_blocker == "config_recovery" else "off"

        missing: list[str] = []

        def add_missing(code: str) -> None:
            if code and code not in missing:
                missing.append(code)

        screen_unlocked: bool | None = None
        accessibility: bool | None = None
        screen_recording: bool | None = None
        desktop_tools_present = False

        if is_windows:
            if status.status == "ready":
                # effective_computer_use_status() already verified WindowsAdmission.interactive_session().
                screen_unlocked = True
            elif status.reason == "session_locked":
                screen_unlocked = False
                add_missing("screen_locked")
            elif status.reason == "session_unavailable":
                screen_unlocked = False
                add_missing("desktop_unavailable")
            elif status.reason == "elevated_runtime":
                add_missing("administrator_runtime_refused")
            else:
                win_console = await asyncio.to_thread(windows_console_state)
                if win_console == "unlocked":
                    screen_unlocked = True
                elif win_console == "locked":
                    screen_unlocked = False
                    add_missing("screen_locked")
                elif win_console == "unavailable":
                    screen_unlocked = False
                    add_missing("desktop_unavailable")
        else:
            mac_console = await asyncio.to_thread(macos_console_state)
            if mac_console == "unlocked":
                screen_unlocked = True
            elif mac_console == "locked":
                screen_unlocked = False
                add_missing("screen_locked")
            elif mac_console == "unavailable":
                screen_unlocked = False
                add_missing("desktop_unavailable")

        if status.status == "ready" and status.state is not None:
            try:
                surface = await asyncio.to_thread(self._surface_for, status.state)
            except RuntimeError:
                computer_use = "unavailable"
                add_missing("snapshot_invalid")
            else:
                desktop_tools_present = DESKTOP_TOOLS <= surface.names
                if not desktop_tools_present:
                    add_missing("desktop_app_update_required")
                if not is_windows:
                    reachable, accessibility, screen_recording = await self._probe_macos_driver_permissions(
                        status.state
                    )
                    if not reachable:
                        computer_use = "unavailable"
                        add_missing("daemon_unreachable")
                    else:
                        if accessibility is False:
                            add_missing("accessibility")
                        if screen_recording is False:
                            add_missing("screen_recording")
                        if accessibility is None or screen_recording is None:
                            add_missing("driver_health_unavailable")
        elif status.status == "off":
            add_missing("computer_use_switch")
        elif status.status == "needs_permission":
            if status.reason == "accessibility":
                accessibility = False
                add_missing("accessibility")
            elif status.reason == "screen_recording":
                accessibility = True
                screen_recording = False
                add_missing("screen_recording")
            else:
                add_missing(status.reason or "permissions")
        elif status.status == "unavailable":
            reason = status.reason
            if reason == "shell_not_running":
                add_missing("desktop_app_not_running")
            elif reason in {"session_locked", "session_unavailable", "elevated_runtime"}:
                pass
            elif reason in {"platform_unsupported", "unsupported_architecture"}:
                add_missing("platform_unsupported")
            else:
                add_missing(reason or "computer_use_unavailable")
        elif status.status == "starting":
            add_missing("starting")
            if status.reason and status.reason not in {"session_locked", "session_unavailable", "elevated_runtime"}:
                add_missing(status.reason)
        else:
            if status.reason in {"session_locked", "session_unavailable", "elevated_runtime"}:
                if not is_windows:
                    add_missing(status.reason)
            else:
                add_missing(status.reason or status.status)

        if not switch_on:
            add_missing(switch_blocker or "full_desktop_switch")

        window_blockers = [item for item in missing if item not in _WHOLE_DESKTOP_ONLY_BLOCKERS]
        window_control_available = computer_use == "ready" and not window_blockers
        # On macOS, if the driver is running, switch is on, console is unlocked,
        # and Screen Recording is granted while only Accessibility is missing,
        # viewing the desktop still works even though desktop input does not.
        observe_only_blockers = [item for item in missing if item != "accessibility"]
        whole_desktop_observe_available = (
            computer_use == "ready"
            and switch_on
            and desktop_tools_present
            and not observe_only_blockers
            and (is_windows or screen_recording is True)
        )
        whole_desktop_input_available = (
            window_control_available
            and switch_on
            and desktop_tools_present
            and not missing
        )
        whole_desktop_available = whole_desktop_observe_available and whole_desktop_input_available

        payload: dict[str, Any] = {
            "session": session,
            "platform": platform_name,
            "computer_use": computer_use,
            "window_control_available": window_control_available,
            "whole_desktop_available": whole_desktop_available,
            "whole_desktop_observe_available": whole_desktop_observe_available,
            "whole_desktop_input_available": whole_desktop_input_available,
            "whole_desktop_switch": whole_desktop_switch,
            "screen_unlocked": screen_unlocked,
            "missing": missing,
        }
        if not is_windows:
            payload["permissions"] = {
                "accessibility": accessibility,
                "screen_recording": screen_recording,
            }
        summary = _format_observe_session_summary(
            window_control_available=window_control_available,
            whole_desktop_available=whole_desktop_available,
            whole_desktop_observe_available=whole_desktop_observe_available,
            missing=missing,
        )
        return {
            "content": [{"type": "text", "text": summary}],
            "structuredContent": payload,
        }

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any],
        *,
        handle_descriptor: Any = _NO_SCRIPT_HANDLE,
        dialog_generation: int | None = None,
        selection: FileSelection | None = None,
        picker_dialog_only: bool = False,
    ) -> dict[str, Any]:
        session = arguments.get("session")
        if not isinstance(session, str) or not session.strip():
            return _error_result(
                "session_required",
                "Every computer-use call requires the current Avibe session id.",
                dispatched=False,
            )
        session = session.strip()
        if name == SELECT_FILE and (selection is None or selection.session != session):
            return _error_result("unknown_tool", dispatched=False, tool=name)
        # Snapshot membership is checked per admission attempt below.
        if name == "invoke_menu" and _windows_host():
            return _error_result("unknown_tool", dispatched=False, tool=name)
        is_desktop = name in DESKTOP_TOOLS
        if is_desktop and not await asyncio.to_thread(desktop_control_enabled):
            return _error_result("desktop_mode_disabled", dispatched=False)
        if is_desktop and not _windows_host():
            mac_console = await asyncio.to_thread(macos_console_state)
            if mac_console in {"locked", "unavailable"}:
                return _error_result("desktop_unavailable", dispatched=False)
        if not isinstance(arguments, dict):
            return _error_result(
                "invalid_arguments",
                "Tool arguments must be an object.",
                dispatched=False,
            )
        # The same allowlist the HTTP route rejects with, so an MCP or direct
        # caller cannot pass fields the CLI route already denies. It never
        # applies to legacy tools, and the trusted session proved above is not
        # one of its fields.
        if not session_cli_arguments_allowed(name, arguments):
            failure = _file_selection_error if name == SELECT_FILE else _error_result
            return failure("invalid_arguments", dispatched=False)
        parsed_handle = None
        if handle_descriptor is not _NO_SCRIPT_HANDLE:
            try:
                parsed_handle = parse_handle_descriptor(handle_descriptor)
                bind_handle_to_request(parsed_handle, name, arguments)
            except ComputerScriptHandleError as exc:
                return _error_result(
                    exc.code,
                    dispatched=False,
                    result_params=exc.params,
                )

        if isinstance(parsed_handle, PathAppHandleDescriptor) and not _windows_host():
            return _error_result("invalid_arguments", "Executable path targets are Windows-only.", dispatched=False)
        launch_path: str | None = None

        dialog_probe = name == "get_window_state" and "dialog_probe" in arguments
        if dialog_probe and dialog_generation is None:
            return _error_result("invalid_arguments", dispatched=False)
        query = arguments.get("query")
        if (
            name == "get_window_state"
            and isinstance(query, str)
            and (
                query == "avibe:file-picker-settlement:v1"
                or (
                    query.startswith(_DIALOG_PROBE_PREFIX)
                    and arguments.get("include_accessibility_tree") is False
                    and arguments.get("include_screenshot") is False
                )
            )
        ):
            return _error_result("invalid_arguments", dispatched=False)
        lock = self._session_locks.setdefault(session, asyncio.Lock())
        async with lock:
            try:
                _validate_input(name, arguments)
            except ComputerServerError as exc:
                return _error_result(exc.code, str(exc), dispatched=False)

            if name == "get_session_state":
                return await self._observe_session(session)

            admission_attempt = 0
            # Revive a driver-retired session at most once per call. A second
            # refusal right after a successful start is returned as-is.
            revival_available = dialog_generation is None and name not in _SESSION_LIFECYCLE_TOOLS
            renamed = False
            while True:
                upstream: Upstream | None = None
                session_state: _SessionState | None = None
                pre_forward = True
                driver_validates_handle = False
                try:
                    status = await asyncio.to_thread(self._status_reader)
                    if status.status != "ready" or status.state is None:
                        return _error_result(
                            "computer_use_unavailable",
                            "Computer use is not ready.",
                            dispatched=False,
                            status=status.status,
                            reason=status.reason,
                        )
                    state = status.state
                    # Pin membership and wire schema together on every attempt,
                    # including a reconnect or a driver-session revival.
                    try:
                        surface = await asyncio.to_thread(self._surface_for, state)
                    except RuntimeError:
                        return _error_result(
                            "computer_use_unavailable",
                            dispatched=False,
                            status="unavailable",
                            reason="snapshot_invalid",
                        )
                    if name not in surface.names:
                        if selection is not None:
                            return _file_selection_error("file_selection_unavailable", dispatched=False)
                        service_snapshot_sha256 = (
                            COMPUTER_USE_WINDOWS_DESKTOP_SNAPSHOT_SHA256
                            if _windows_host()
                            else COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256
                        )
                        service_tools = COMPUTER_USE_APPROVED_TOOL_SNAPSHOTS.get(
                            service_snapshot_sha256,
                            frozenset(),
                        )
                        if (
                            state.tool_snapshot.sha256 != service_snapshot_sha256
                            and name in service_tools
                        ):
                            return _error_result(
                                "desktop_older_than_service",
                                dispatched=False,
                            )
                        return _error_result("unknown_tool", dispatched=False, tool=name)
                    if dialog_generation is not None and (
                        self.dialog_generation(session) != dialog_generation
                        or self._upstream_key != surface.key
                    ):
                        return _error_result("dialog_runtime_changed", dispatched=False)
                    if launch_path is None and name == "launch_app" and _windows_host():
                        launch_path = await asyncio.to_thread(
                            _windows_executable_path, arguments.get("path")
                        )
                    upstream = await self._ensure_upstream(state)
                    if dialog_generation is not None and upstream.serial != dialog_generation:
                        return _error_result("dialog_runtime_changed", dispatched=False)
                    await asyncio.to_thread(
                        self._revalidate_daemon_key,
                        surface.key,
                    )
                    earlier_selection_settled = await self._retire_unsettled_file_selection(upstream, surface)
                    if selection is not None and not earlier_selection_settled:
                        return _file_selection_error(
                            "file_selection_settlement_pending", dispatched=False, stage="previous_dispatch",
                        )
                    if picker_dialog_only and (not earlier_selection_settled or self._active_selection is not None):
                        return _file_selection_error("file_selection_settlement_pending", dispatched=False)
                    session_state = self._sessions.setdefault(
                        session,
                        _SessionState(),
                    )
                    renamed |= await self._prepare_session(
                        upstream,
                        session,
                        state,
                        session_state,
                        explicit_start=name == "start_session",
                        may_rename=not renamed,
                    )
                    driver_name = session_state.driver_name or session
                    if handle_descriptor is not _NO_SCRIPT_HANDLE:
                        async def discover(
                            discovery_tool: str,
                            discovery_arguments: Mapping[str, Any],
                        ) -> dict[str, Any]:
                            forwarded_discovery = {
                                **discovery_arguments,
                                "session": driver_name,
                            }
                            if discovery_tool not in surface.accepts_session:
                                forwarded_discovery.pop("session", None)
                            discovered = await self._upstream_call(
                                upstream,
                                discovery_tool,
                                forwarded_discovery,
                            )
                            if revival_available and _driver_session_ended(discovered):
                                raise _DriverSessionEnded(discovery_tool)
                            return discovered

                        async def check_handle() -> dict[str, Any] | None:
                            try:
                                validation_error = await validate_handle_is_current(
                                    parsed_handle,
                                    name,
                                    discover,
                                )
                            except ComputerScriptHandleError as exc:
                                return _error_result(
                                    exc.code,
                                    dispatched=False,
                                    result_params=exc.params,
                                )
                            if validation_error is not None:
                                return _not_dispatched_error_result(validation_error)
                            return None

                        driver_validates_handle = handle_validated_by_driver(
                            parsed_handle,
                            name,
                        )
                        if not driver_validates_handle:
                            refusal = await check_handle()
                            if refusal is not None:
                                return refusal
                    self._require_observation(name, arguments, session_state)
                    forwarded = dict(arguments)
                    if dialog_probe:
                        # With both outputs disabled, older drivers refuse the
                        # read before walking AX or assigning screenshot context.
                        identity = forwarded.pop("dialog_probe")
                        forwarded.update(
                            include_accessibility_tree=False,
                            include_screenshot=False,
                            query=_DIALOG_PROBE_PREFIX + json.dumps(identity, separators=(",", ":")),
                        )
                    if launch_path is not None:
                        forwarded["path"] = launch_path
                    forwarded["session"] = driver_name
                    if name not in surface.accepts_session:
                        forwarded.pop("session", None)

                    target_lock = await self._target_lock_manager.acquire(
                        name,
                        arguments,
                        element_token_windows=session_state.element_token_windows,
                        launch_path=launch_path,
                    )
                    async with target_lock:
                        await asyncio.to_thread(
                            self._revalidate_daemon_key,
                            surface.key,
                        )
                        if is_desktop:
                            # A delayed Stop must not revoke a subsequent caller's new frame.
                            await self._drain_desktop_interrupts()
                            if not await asyncio.to_thread(publish_desktop_policy, self._state_path):
                                return _error_result("desktop_mode_disabled", dispatched=False)
                        if selection is not None:
                            await self._drain_desktop_interrupts()
                            return await self._dispatch_file_selection(
                                upstream, forwarded, selection, surface, state, session_state, target_lock,
                                may_revive=revival_available,
                            )
                        pre_forward = False
                        if name == DESKTOP_INPUT:
                            result = await self._dispatch_desktop_input(upstream, session, forwarded)
                        else:
                            result = await self._upstream_call(
                                upstream, name, forwarded,
                                picker_mode=("private" if picker_dialog_only else "public") if SELECT_FILE in surface.names else None,
                            )
                        if _driver_session_ended(result):
                            if revival_available:
                                raise _DriverSessionEnded(name)
                            # Still refused after a fresh start: the driver
                            # ran nothing, so say so instead of leaving the
                            # outcome ambiguous.
                            return _not_dispatched_error_result(result)

                    if picker_dialog_only:
                        proof, evidence = _selection_picker_observation(result, arguments)
                        if proof is not None and self._active_selection is None and self._unsettled_selection is None:
                            if safe := _passive_dialog_evidence(evidence):
                                safe.pop("owner", None)
                                return {"structuredContent": {"blocked_by_dialog": safe}}
                        return _file_selection_error("file_picker_unavailable", dispatched=False)
                    if dialog_probe:
                        # Read-only clearance has no observation or input authority.
                        if result.get("isError"):
                            return result
                        payload = result.get("structuredContent") or {}
                        return {"structuredContent": {"dialog_check": payload.get("dialog_check")}}
                    if driver_validates_handle and result.get("isError") is True:
                        # A failed read-only observation changed nothing. When
                        # the handle no longer names a live window, report it
                        # exactly as the pre-forward check would; any other
                        # failure stays as the driver returned it.
                        refusal = await check_handle()
                        if (
                            refusal is not None
                            and refusal["structuredContent"]["code"]
                            == "stale_window_handle"
                        ):
                            return refusal
                    blocked = self._retire_blocked_observation(arguments, result, session_state)
                    if (
                        name in _OBSERVE_TOOLS
                        and dialog_generation is None
                        and not result.get("isError")
                        and not blocked
                    ):
                        self._record_observation(arguments, result, session_state)
                    if name == "start_session":
                        if not result.get("isError"):
                            self._commit_session_started(
                                session_state,
                                upstream,
                                state,
                            )
                    elif name == "end_session" and not result.get("isError"):
                        self._commit_session_ended(session_state)
                        self._sessions.pop(session, None)
                    return result
                except _DesktopModeDisabled:
                    return _error_result("desktop_mode_disabled", dispatched=False)
                except _DriverSessionEnded:
                    # The driver ran nothing. Its element tokens and snapshots
                    # for the ended episode are retired, so drop the matching
                    # Controller observations and start the name again.
                    if session_state is not None:
                        self._commit_session_ended(session_state)
                    revival_available = False
                    logger.info(
                        "computer-use driver retired session %s; starting it again",
                        session,
                    )
                    continue
                except _DaemonGenerationChanged:
                    if upstream is not None:
                        await self._discard_upstream(upstream)
                    if dialog_generation is None and selection is None and admission_attempt < _ADMISSION_RETRY_LIMIT:
                        admission_attempt += 1
                        continue
                    return _error_result(
                        "computer_use_unavailable",
                        "Computer use changed while the request was being admitted.",
                        dispatched=False,
                        status="unavailable",
                        reason="daemon_generation_changed",
                    )
                except ComputerServerError as exc:
                    return _error_result(
                        exc.code,
                        str(exc),
                        dispatched=False if pre_forward else None,
                    )
                except asyncio.CancelledError:
                    raise
                except UpstreamUnavailable as exc:
                    if upstream is not None:
                        await self._discard_upstream(upstream)
                    if selection is not None:
                        return _file_selection_error(
                            "file_selection_outcome_unknown" if selection.generation is not None else "upstream_unavailable",
                            dispatched=False if selection.generation is None else None, stage="transport",
                        )
                    detail = _bounded_diagnostic(str(exc))
                    logger.warning(
                        "computer-use upstream unavailable during %s: %s",
                        name,
                        detail or type(exc).__name__,
                    )
                    return _error_result(
                        "upstream_unavailable",
                        "The computer-use proxy exited. Observe again before retrying.",
                        detail=detail,
                        dispatched=False if pre_forward else None,
                    )
                except Exception as exc:
                    if selection is not None:
                        return _file_selection_error(
                            "file_selection_outcome_unknown" if selection.generation is not None else "computer_use_error",
                            dispatched=False if selection.generation is None else None, stage="transport",
                        )
                    detail = _bounded_diagnostic(str(exc))
                    logger.warning(
                        "computer-use call failed during %s (%s): %s",
                        name,
                        type(exc).__name__,
                        detail or type(exc).__name__,
                    )
                    return _error_result(
                        "computer_use_error",
                        detail=detail,
                        dispatched=False if pre_forward else None,
                        error_type=type(exc).__name__,
                    )

    def dialog_generation(self, session: str) -> int | None:
        """Pin one wait to the proxy that supplied the original evidence."""

        state = self._sessions.get(session)
        upstream = self._upstream
        if state is not None and upstream is not None and upstream.alive:
            if state.active_proxy_serial == upstream.serial:
                return upstream.serial
        return None

    async def dialog_generation_is_current(self, session: str, generation: int) -> bool:
        surface = self._upstream_key
        if surface is None or self.dialog_generation(session) != generation:
            return False
        try:
            await asyncio.to_thread(self._revalidate_daemon_key, surface)
        except _DaemonGenerationChanged:
            return False
        return self._upstream_key == surface and self.dialog_generation(session) == generation

    async def admit_dialog_observation(
        self,
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
        generation: int,
        ensure_live: Callable[[], Any],
    ) -> bool:
        """Publish an observation held by the Controller until SDK readback."""

        session = arguments["session"]
        lock = self._session_locks.get(session)
        if lock is None:
            return False
        async with lock:
            surface = self._upstream_key
            if surface is None or self.dialog_generation(session) != generation:
                return False
            try:
                await asyncio.to_thread(self._revalidate_daemon_key, surface)
            except _DaemonGenerationChanged:
                return False
            ensure_live()
            if self._upstream_key != surface or self.dialog_generation(session) != generation:
                return False
            self._record_observation(arguments, result, self._sessions[session])
            return True

    async def end_session_if_active(self, session: str) -> dict[str, Any]:
        """Retire a session created by an earlier call without creating one."""

        normalized = str(session or "").strip()
        if not normalized:
            return _error_result(
                "session_required",
                "Every computer-use call requires the current Avibe session id.",
            )
        session_state = self._sessions.get(normalized)
        if session_state is None or session_state.active_proxy_serial is None:
            return {"isError": False, "content": []}
        return await self.call_tool("end_session", {"session": normalized})

    async def retire_session(self, session: str) -> dict[str, Any]:
        """Release all Controller-owned Computer Use state for an archived Session."""

        normalized = str(session or "").strip()
        if not normalized:
            return _error_result(
                "session_required",
                "Every computer-use call requires the current Avibe session id.",
            )

        expected_lock = self._session_locks.get(normalized)
        expected_state = self._sessions.get(normalized)
        result = await self.end_session_if_active(normalized)
        if expected_lock is None:
            return result

        async with expected_lock:
            # Archive closes Computer Use admission before this boundary, but
            # compare exact identities so a late cleanup cannot remove a newer
            # session generation or its lock.
            if self._session_locks.get(normalized) is not expected_lock:
                return result
            current_state = self._sessions.get(normalized)
            if (
                expected_state is not None
                and current_state is not None
                and current_state is not expected_state
            ):
                return result
            if current_state is not None:
                # When no state existed at the archive boundary, this is the
                # state created by a call that was admitted before the fence.
                self._sessions.pop(normalized, None)
            # ``end_session`` may already have removed the expected state.
            self._session_locks.pop(normalized, None)
        return result

    async def handle(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        request_id = message.get("id")
        method = message.get("method")
        if not isinstance(method, str):
            if request_id is None:
                return None
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
        if method.startswith("notifications/"):
            return None
        if request_id is None:
            return None
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "avibe-computer", "version": "1"},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": request_id, "result": {}}
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"tools": await self.tools()},
            }
        if method == "tools/call":
            params = message.get("params")
            if not isinstance(params, dict):
                params = {}
            name = params.get("name")
            arguments = params.get("arguments")
            if not isinstance(name, str) or not isinstance(arguments, dict):
                result = _error_result(
                    "invalid_arguments",
                    "tools/call requires a tool name and argument object.",
                )
            elif name in DESKTOP_TOOLS:
                # Desktop calls use the controller's existing active-Turn
                # admission through the CLI or script connection.
                result = _error_result("unknown_tool", dispatched=False, tool=name)
            else:
                result = await self.call_tool(name, arguments)
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": result,
            }
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": "Method not found"},
        }

    async def close(self) -> None:
        self._file_io_closing = True
        if self._active_selection is not None:
            self._active_selection.revoke()
        if self._file_settlement_task is not None:
            self._file_settlement_task.cancel()
        await self._drain_desktop_interrupts()
        async with self._upstream_lock:
            upstream = self._upstream
            self._upstream = None
            self._upstream_key = None
        if upstream is not None:
            await upstream.close()
        if self._unsettled_selection is not None:
            await self._unsettled_selection.lease.release()
            self._unsettled_selection = None
        if self._file_io_owner is None:
            self._file_io_executor.shutdown(wait=False)


async def _serve_stdio() -> None:
    server = ComputerUseServer()
    write_lock = asyncio.Lock()
    tasks: set[asyncio.Task[None]] = set()

    async def respond(message: Mapping[str, Any]) -> None:
        response = await server.handle(message)
        if response is None:
            return
        encoded = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
        async with write_lock:
            sys.stdout.write(encoded + "\n")
            sys.stdout.flush()

    try:
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                break
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                message = {"jsonrpc": "2.0", "id": None}
            if not isinstance(message, dict):
                message = {"jsonrpc": "2.0", "id": None}
            task = asyncio.create_task(respond(message))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await server.close()


def main() -> None:
    asyncio.run(_serve_stdio())


if __name__ == "__main__":
    main()
