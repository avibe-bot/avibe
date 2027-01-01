"""OpenCode runtime generations: process lifecycle and HTTP API."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime  # noqa: F401 - kept for tests accessing server.datetime
from enum import Enum
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import sys
import time
import urllib.error  # noqa: F401 - kept for tests patching server.urllib
import urllib.request  # noqa: F401 - kept for tests patching server.urllib
from asyncio.subprocess import Process
from typing import Any, Callable, Dict, Iterable, Literal, Mapping, Optional

import aiohttp  # noqa: F401 - kept for tests patching server.aiohttp
import psutil

from core.backend_restart import finish_native_operation
from core.folder_health import read_folder
from config import paths
from config.atomic_io import write_atomic
from core.mcp_hub.native import opencode_disabled_mcp
from core.process_isolation import isolated_subprocess_kwargs, pid_belongs_to_another_home, stamp_process_home
from modules.agents.opencode import v2_client as _v2_client
from modules.agents.opencode.caller_context import ensure_plugin_installed, server_environment
from modules.agents.opencode.client import (
    DIRECTORY_BOOTSTRAP_TIMEOUT,
    OPENCODE_LOG_TAIL_BYTES,
    PROTOCOL_V1,
    PROTOCOL_V2,
    SUPPORTED_PROTOCOLS,
    OpenCodeDirectoryBootstrapTimeoutError,
    OpenCodePromptRejectedError,
    OpenCodeServerClient,
    _percent_encode_path,
    _public_opencode_catalog,
    list_session_messages,
    native_message_id_for_attempt,
    native_part_id_for_attempt,
    project_opencode_model_hub_models,
    writes_stable_v1_message_id,
)
from vibe import runtime
from vibe.desktop_runtime import DESKTOP_OPENCODE_ROLE, DESKTOP_ROLE_ENV, desktop_caller_provenance
from vibe.opencode_config import (
    OpenCodeRuntimeConfigInvalidError,
    managed_opencode_runtime_config_content as _managed_runtime_config_content,
)

__all__ = [
    "DEFAULT_OPENCODE_HOST",
    "DIRECTORY_BOOTSTRAP_TIMEOUT",
    "GENERATION_RECORD_SCHEMA",
    "LEGACY_SPEC_DIGEST",
    "OPENCODE_LOG_TAIL_BYTES",
    "PROTOCOL_V1",
    "PROTOCOL_V2",
    "SERVER_START_TIMEOUT",
    "SUPPORTED_PROTOCOLS",
    "OpenCodeDirectoryBootstrapTimeoutError",
    "OpenCodeGeneration",
    "OpenCodeGenerationStartError",
    "OpenCodeLaunchSpec",
    "OpenCodePromptRejectedError",
    "OpenCodeRuntimeConfigInvalidError",
    "OpenCodeServerClient",
    "StopOutcome",
    "_managed_runtime_config_content",
    "_percent_encode_path",
    "_public_opencode_catalog",
    "adopt_recorded_generations",
    "apply_resource_governance",
    "forget_dead_records",
    "forget_record",
    "generation_records_dir",
    "legacy_pid_file",
    "list_session_messages",
    "native_message_id_for_attempt",
    "native_part_id_for_attempt",
    "other_runtimes_live_records",
    "own_generation",
    "project_opencode_model_hub_models",
    "recorded_server_status",
    "recorded_servers",
    "start_generation",
    "stop_generation",
    "stop_owned_generations_sync",
    "stop_recorded_server_sync",
    "stop_recorded_servers_sync",
    "terminate_pid_tree_sync",
    "writes_stable_v1_message_id",
]

logger = logging.getLogger(__name__)

DEFAULT_OPENCODE_HOST = "127.0.0.1"
# A cold OpenCode process can take close to a minute to load on a busy or
# freshly provisioned host. This is only a ceiling: a healthy start returns as
# soon as ``/global/health`` answers, and it is not a request timeout.
SERVER_START_TIMEOUT = 120
# Ports Avibe chooses can be taken by another process before OpenCode binds.
_PORT_ATTEMPTS = 3
GENERATION_RECORD_SCHEMA = 1
# The spec of a server adopted from the single-server record of a release
# before generations. No new turn's spec ever equals it.
LEGACY_SPEC_DIGEST = "legacy"
# A record written before the desktop Runtime id was recorded.
_UNRECORDED_RUNTIME_ID = object()
# Generations a runtime of this process is starting or has attached, with the
# process each one runs. Adoption leaves them to that runtime, for example the
# one of an OpenCode backend disabled and enabled again while its turn still
# runs; it stops them once their work drains. A started process is owned from
# its spawn, before its record is written, until a stop proves it gone or its
# start proves it exited, so this controller's shutdown stops it, recorded or not.
_OWNED_HERE: dict[str, "_ProcessIdentity"] = {}
# The process handle of each owned generation this process spawned. Until the
# handle reaps it, its pid cannot name another process, so the handle, never
# the start time the platform reports (which moves with every clock step),
# says whether it is still running.
_CHILDREN_HERE: dict[str, Any] = {}
# A busy server after a controller crash can miss one health probe; adoption
# gives it this many before stopping it.
_ADOPTION_PROBES = 3
_ADOPTION_PROBE_INTERVAL_SECONDS = 2.0
# Bump whenever the process-level Avibe policy applied at launch changes. It is
# a launch spec input, so the next turn starts a generation under the new policy.
_MANAGED_RUNTIME_POLICY_REVISION = "disable-native-skill-v4-http-v2"


class StopOutcome(str, Enum):
    """What a confirmed stop found once nothing about it was still pending."""

    # The process is gone and its record removed.
    STOPPED = "stopped"
    # Work or a lease still binds it; it stops once that drains.
    DRAINING = "draining"
    # The process survived or could not be verified; keep its record for a retry.
    FAILED = "failed"


class OpenCodeGenerationStartError(RuntimeError):
    """A generation's ``opencode serve`` process did not become ready."""

    def __init__(self, message: str, *, exited_pid: int | None = None) -> None:
        super().__init__(message)
        # Set only when the process exited on its own: the evidence a resource
        # pressure diagnosis may consume. A process Avibe stopped for timeout is
        # not that evidence.
        self.exited_pid = exited_pid


def generation_records_dir() -> Path:
    """Where each generation's process record lives."""

    return paths.get_runtime_dir() / "opencode" / "generations"


def legacy_pid_file() -> Path:
    """The single-server record every release before generations wrote."""

    return paths.get_logs_dir() / "opencode_server.json"


def _pid_exists(pid: int) -> bool:
    return runtime.pid_alive(pid)


def _get_pid_command(pid: int) -> Optional[str]:
    return runtime.get_process_command(pid)


def _is_opencode_serve_cmd(command: str, port: int) -> bool:
    if not command:
        return False
    return "opencode" in command and " serve" in command and f"--port={port}" in command


def _pid_listens_on(pid: int, port: int, *, include_children: bool = True) -> bool:
    """Whether ``pid``, or a process it started, holds the listening socket on ``port``.

    A launcher such as an npm shim or a Windows ``.cmd`` wrapper starts the
    server as its child, so the listener can belong to a descendant.
    """

    try:
        root = psutil.Process(pid)
        processes = [root, *root.children(recursive=True)] if include_children else [root]
    except psutil.Error:
        return False
    for process in processes:
        try:
            connections = process.net_connections(kind="tcp")
        except psutil.Error:
            continue
        if any(
            connection.status == psutil.CONN_LISTEN
            and connection.laddr
            and connection.laddr.port == port
            for connection in connections
        ):
            return True
    return False


def _choose_port(host: str) -> int:
    # ``opencode serve --port=0`` listens on its default 4096 rather than an
    # ephemeral port, so the port is chosen here. Another process can take it
    # before OpenCode binds; the start then sees its own process exit and
    # retries with another port.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def terminate_pid_tree_sync(pid: int, timeout: float = 5.0) -> bool:
    """Stop the OpenCode server and every process it started.

    OpenCode starts each tool command detached, as the leader of a new
    session and process group, so the server's own group never reaches it.
    Only a live parent ties a process to the server, so the tree is walked
    before anything is signalled and again before escalating. Every process
    is held as a ``psutil.Process``, which refuses a pid reused since.
    """
    if os.name == "nt":
        return runtime.stop_pid(pid, timeout=timeout)
    try:
        server = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return True
    except psutil.Error:
        return not runtime.pid_alive(pid)

    def running(processes: list[psutil.Process]) -> list[psutil.Process]:
        alive = []
        for process in processes:
            try:
                # A zombie has exited; reaping it belongs to its parent.
                if process.is_running() and process.status() != psutil.STATUS_ZOMBIE:
                    alive.append(process)
            except psutil.NoSuchProcess:
                continue
            except psutil.Error:
                alive.append(process)
        return alive

    own_group = os.getpgrp()
    founded_groups: set[int] = set()
    tree = [server]
    for sig in (signal.SIGTERM, signal.SIGKILL):
        found = dict.fromkeys(tree)
        for process in tree:
            try:
                found.update(dict.fromkeys(process.children(recursive=True)))
            except psutil.Error:
                continue
        tree = running(list(found))
        if not tree:
            return True
        groups = {}
        for process in tree:
            try:
                groups[process] = os.getpgid(process.pid)
            except OSError:
                continue
        # The caller's own group is the one carrying out this stop: ``vibe
        # stop`` run from an OpenCode tool sits inside the tree. It is never
        # signalled, nor waited for, so the stop can finish its own work.
        tree = [process for process in tree if groups.get(process) != own_group]
        if not tree:
            return True
        # A group is the tree's when a process of the tree founded it. It is
        # signalled only while a live process of the tree is still in it,
        # proof that its id was not recycled, and the group signal also
        # reaches whatever those processes started since the walk.
        founded_groups.update(process.pid for process, pgid in groups.items() if process.pid == pgid)
        owned_groups = (set(groups.values()) & founded_groups) - {own_group}
        if sig == signal.SIGKILL:
            logger.warning("Escalating to SIGKILL for %d process(es) of OpenCode server pid=%s", len(tree), pid)
        elif len(tree) > 1:
            logger.info("OpenCode server pid=%s has %d descendant process(es) to stop", pid, len(tree) - 1)
        signalled_groups = set()
        for pgid in owned_groups:
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                pass
            except OSError:
                # Fall back to signalling its known members one by one.
                continue
            signalled_groups.add(pgid)
        for process in tree:
            if groups.get(process) in signalled_groups:
                continue
            try:
                process.send_signal(sig)
            except psutil.NoSuchProcess:
                continue
            except psutil.Error:
                logger.debug("Failed to signal OpenCode process pid=%s", process.pid, exc_info=True)
        deadline = time.monotonic() + timeout
        tree = running(tree)
        while tree and time.monotonic() < deadline:
            time.sleep(0.1)
            tree = running(tree)
        if not tree:
            return True
    return False


@dataclass(frozen=True)
class OpenCodeLaunchSpec:
    """Process-level inputs of one generation; equal specs have equal digests."""

    digest: str
    binary: str
    binary_version: Optional[str] = None
    protocol: str = PROTOCOL_V1
    overlay_hash: Optional[str] = None
    overlay_provider_ids: tuple[str, ...] = ()
    # The Hub overlay as Model Hub wrote it, and as OpenCode receives it inline.
    overlay_file_content: Optional[bytes] = field(default=None, repr=False)
    overlay_inline_content: Optional[str] = field(default=None, repr=False)


class OpenCodeGeneration:
    def __init__(
        self,
        *,
        generation_id: str,
        pid: int,
        port: int,
        spec_digest: str,
        process_created_at: float | None,
        process_start_token: str | None = None,
        released_identity: bool = False,
        host: str = DEFAULT_OPENCODE_HOST,
        binary: str = "",
        binary_version: Optional[str] = None,
        protocol: str = PROTOCOL_V1,
        auth_secret: Optional[str] = None,
        plugin_ready_dir: Optional[Path] = None,
        caller_context_path: Optional[str] = None,
        model_hub_overlay_hash: Optional[str] = None,
        model_hub_provider_ids: tuple[str, ...] = (),
        active_run_sessions: Iterable[str] = (),
        leases: Optional[Mapping[str, float]] = None,
        started_at: float | None = None,
        desktop_runtime_id: Any = None,
        process: Optional[Process] = None,
        request_timeout_seconds: int = 60,
    ) -> None:
        base_url = f"http://{host}:{port}"
        if protocol == PROTOCOL_V2:
            self.client: OpenCodeServerClient = _v2_client.OpenCodeV2ServerClient(
                base_url,
                request_timeout_seconds=request_timeout_seconds,
                model_hub_provider_ids=model_hub_provider_ids,
                binary_version=binary_version,
                auth_secret=auth_secret,
                generation_id=generation_id,
                plugin_ready_dir=plugin_ready_dir,
            )
        else:
            self.client = OpenCodeServerClient(
                base_url,
                request_timeout_seconds=request_timeout_seconds,
                model_hub_provider_ids=model_hub_provider_ids,
                binary_version=binary_version,
            )
        self.protocol = protocol
        self.generation_id = generation_id
        self.pid = pid
        self.port = port
        self.host = host
        self.spec_digest = spec_digest
        self.process_start_token = process_start_token
        self.process_created_at = process_created_at
        self.released_identity = released_identity
        self.binary = binary
        self.binary_version = binary_version
        self.caller_context_path = caller_context_path
        self.model_hub_overlay_hash = model_hub_overlay_hash
        self.active_run_sessions: set[str] = set(active_run_sessions)
        self._running_shell: dict[str, Any] | None = None
        self.leases: dict[str, float] = dict(leases or {})
        self.started_at = time.time() if started_at is None else started_at
        self.desktop_runtime_id = desktop_runtime_id
        self.record_stale = False
        self._record_removed = False
        self._supersedes: Optional[Path] = None
        self.identity: Any = None
        self.interrupted_sessions: set[str] = set()
        self._process = process
        self.picker_launch_proof: str | None = None
        self._picker_ready_directories: dict[str, None] = {}
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[asyncio.AbstractEventLoop] = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)

    @property
    def base_url(self) -> str:
        return self.client.base_url

    @property
    def model_hub_provider_ids(self) -> tuple[str, ...]:
        return self.client.model_hub_provider_ids

    @model_hub_provider_ids.setter
    def model_hub_provider_ids(self, value: Iterable[str]) -> None:
        self.client.model_hub_provider_ids = tuple(value)

    @property
    def _active_requests(self) -> int:
        return self.client._active_requests

    @_active_requests.setter
    def _active_requests(self, value: int) -> None:
        self.client._active_requests = value

    @property
    def _protocol_conflict_version(self) -> Optional[str]:
        return getattr(self.client, "_protocol_conflict_version", None)

    @property
    def has_auth(self) -> bool:
        return bool(getattr(self.client, "has_auth", False))

    def _get_lock(self) -> asyncio.Lock:
        current_loop = asyncio.get_event_loop()
        if self._lock is None or self._lock_loop is not current_loop:
            self._lock = asyncio.Lock()
            self._lock_loop = current_loop
        return self._lock

    async def is_healthy(self) -> bool:
        return await self.client.is_healthy(pid=self.pid, binary_version=self.binary_version)

    async def close_http_session(self, *, loop: asyncio.AbstractEventLoop | None = None) -> None:
        await self.client.close_http_session(loop=loop)

    async def ensure_directory_ready(self, directory: str) -> None:
        await self.client.ensure_directory_ready(directory)
        canonical = await read_folder(directory, lambda: os.path.realpath(directory))
        self._picker_ready_directories.pop(canonical, None)
        self._picker_ready_directories[canonical] = None
        if len(self._picker_ready_directories) > 8:
            self._picker_ready_directories.pop(next(iter(self._picker_ready_directories)))

    def has_served_directory(self, directory: str) -> bool:
        return os.path.realpath(directory) in self._picker_ready_directories

    @property
    def record_path(self) -> Path:
        return generation_records_dir() / f"{self.generation_id}.json"

    @property
    def overlay_path(self) -> Path:
        return generation_records_dir() / f"{self.generation_id}.overlay.json"

    def caller_context_binding_path(self) -> Path:
        if self.caller_context_path and os.path.isabs(self.caller_context_path):
            return Path(self.caller_context_path)
        return Path(server_environment()["AVIBE_OPENCODE_CALLER_CONTEXT_PATH"])

    def record(self) -> Dict[str, Any]:
        return {
            "schema": GENERATION_RECORD_SCHEMA,
            "generation_id": self.generation_id,
            "pid": self.pid,
            **self.process_identity().record_fields(),
            "host": self.host,
            "port": self.port,
            "started_at": self.started_at,
            "spec_digest": self.spec_digest,
            "protocol": self.protocol,
            "binary": {"path": self.binary, "version": self.binary_version},
            "caller_context_path": self.caller_context_path,
            "model_hub_overlay_hash": self.model_hub_overlay_hash,
            "model_hub_overlay_provider_ids": list(self.model_hub_provider_ids),
            "active_run_sessions": sorted(self.active_run_sessions),
            **({"running_shell": self._running_shell} if self._running_shell else {}),
            "leases": dict(self.leases),
            **(
                {}
                if self.desktop_runtime_id is _UNRECORDED_RUNTIME_ID
                else {"desktop_runtime_id": self.desktop_runtime_id}
            ),
        }

    def _defer_record_error(self, change: str) -> None:
        log = logger.debug if self.record_stale else logger.warning
        self.record_stale = True
        log(
            "Could not persist %s for OpenCode generation %s; a sweep retries",
            change,
            self.generation_id,
            exc_info=True,
        )

    def write_record(self) -> None:
        if self._record_removed:
            return
        self.record_path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(self.record_path, json.dumps(self.record()))
        self.record_stale = False
        if self._supersedes is not None:
            _remove_quietly(self._supersedes)
            if not self._supersedes.exists():
                self._supersedes = None

    async def _write_record_locked(self) -> None:
        try:
            await finish_native_operation(asyncio.to_thread(self.write_record))
        except asyncio.CancelledError:
            self.record_stale = True
            raise

    async def _write_record_or_defer_locked(self, change: str) -> None:
        try:
            await self._write_record_locked()
        except Exception:
            self._defer_record_error(change)

    async def write_record_async(self) -> None:
        async with self._get_lock():
            await self._write_record_locked()

    async def write_record_or_defer_async(self, change: str) -> None:
        async with self._get_lock():
            await self._write_record_or_defer_locked(change)

    def flush_record(self) -> None:
        if self.record_stale or self._supersedes is not None:
            try:
                self.write_record()
            except Exception:
                self._defer_record_error("an earlier change")

    async def flush_record_async(self) -> None:
        if self.record_stale or self._supersedes is not None:
            await self.write_record_or_defer_async("an earlier change")

    async def _change_run_marker_async(self, session_id: str, *, active: bool) -> None:
        previous = set(self.active_run_sessions)
        if active:
            self.active_run_sessions.add(session_id)
        else:
            self.active_run_sessions.discard(session_id)
        if self.active_run_sessions == previous:
            return
        self._running_shell = None
        try:
            await self._write_record_locked()
        except BaseException:
            self.active_run_sessions = previous
            raise

    async def observe_running_shell(self, session: str, attempt: str, message: dict) -> None:
        """Bind the native Bash call while its shell is still observable."""
        if (sys.platform != "darwin" or not writes_stable_v1_message_id(self)
                or self.active_run_sessions != {session}):
            return
        info = message.get("info") or {}
        tools = [part for part in message.get("parts", ()) if part.get("type") == "tool"]
        if (len(tools) != 1 or tools[0].get("tool") != "bash" or info.get("role") != "assistant"
                or info.get("sessionID") != session or info.get("parentID") != native_message_id_for_attempt(attempt)):
            return
        call = tools[0].get("callID")
        state = tools[0].get("state") or {}
        command = (state.get("input") or {}).get("command")
        start = (state.get("time") or {}).get("start")
        if (state.get("status") != "running" or not isinstance(call, str) or not call
                or not isinstance(command, str) or not command or type(start) is not int or start <= 0):
            return
        if not info.get("id") or len(command) > 131072:
            return
        key = _shell_call_key(info, tools[0])
        previous = self._running_shell
        if previous and previous["attempt"] == attempt and previous["key"] == key:
            return
        witness = await asyncio.to_thread(_apple_shell, self.pid, command, start)
        if not witness:
            return
        async with self._get_lock():
            if self.active_run_sessions == {session} and not self._record_removed and self._running_shell is previous:
                self._running_shell = dict(witness, session=session, attempt=attempt, key=key)
                await self._write_record_or_defer_locked("the observed shell")

    async def mark_run_active(self, session_id: str) -> None:
        async with self._get_lock():
            await self._change_run_marker_async(session_id, active=True)

    async def mark_run_inactive(self, session_id: str) -> None:
        async with self._get_lock():
            await self._change_run_marker_async(session_id, active=False)

    async def set_lease(self, lease_id: str, expires_at: float) -> None:
        async with self._get_lock():
            previous = dict(self.leases)
            self.leases[lease_id] = expires_at
            try:
                await self._write_record_locked()
            except BaseException:
                self.leases = previous
                raise

    async def drop_lease(self, lease_id: str) -> None:
        async with self._get_lock():
            if self.leases.pop(lease_id, None) is not None:
                await self._write_record_or_defer_locked(f"the release of lease {lease_id}")

    def is_drained(self) -> bool:
        return not self.has_requests_in_flight() and not self.active_run_sessions

    def has_requests_in_flight(self) -> bool:
        return self.client._active_requests > 0

    def process_identity(self) -> "_ProcessIdentity":
        return _ProcessIdentity(
            pid=self.pid,
            port=self.port,
            start_token=self.process_start_token,
            created_at=self.process_created_at,
            released=self.released_identity,
        )

    def process_alive(self) -> bool:
        process = self._process
        if process is not None:
            return process.returncode is None
        return self.process_identity().names_live_process() is True

    def serves_picker(self) -> bool:
        if self._process is None or not self.process_alive():
            return False
        try:
            return (
                os.path.realpath(psutil.Process(self.pid).exe()) == os.path.realpath(self.binary)
                and _pid_listens_on(self.pid, self.port, include_children=False)
            )
        except (psutil.Error, OSError):
            return False

    def observed_exit_pid(self) -> int | None:
        return None if self.process_alive() else self.pid


def _cleanup_generation_artifacts(generation_id: str) -> None:
    records_dir = generation_records_dir()
    _remove_quietly(records_dir / f"{generation_id}.overlay.json")
    _v2_client.remove_generation_auth_secret(records_dir, generation_id)
    _v2_client.remove_v2_generation_plugin(records_dir, generation_id)


def _remove_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.debug("Could not remove %s", path, exc_info=True)


def apply_resource_governance(resource_governor: Any | None, pid: int | None) -> None:
    apply_to_pid = getattr(resource_governor, "apply_to_pid", None)
    if callable(apply_to_pid):
        apply_to_pid(pid, label="opencode serve")


async def _launch_environment(
    spec: OpenCodeLaunchSpec,
    overlay_path: Optional[Path],
    inherited: dict[str, str],
    *,
    generation_id: Optional[str] = None,
    auth_secret: Optional[str] = None,
    v2_plugin_dir: Optional[Path] = None,
    v2_ready_dir: Optional[Path] = None,
) -> dict[str, str]:
    env = inherited.copy()
    env[DESKTOP_ROLE_ENV] = DESKTOP_OPENCODE_ROLE
    env["OPENCODE_ENABLE_EXA"] = "1"
    env["OPENCODE_DISABLE_EXTERNAL_SKILLS"] = "1"
    # OpenCode installs its plugin package before the first answer on a machine and waits for npm's security check of
    # it: 59 to 89 seconds on hosted Linux, 5 without (2026-12-31). What the person has set himself stays; npm reads
    # these names in any case.
    if not any(name.lower() == "npm_config_audit" for name in env):
        env["npm_config_audit"] = "false"
    env.update(server_environment())
    stamp_process_home(env)
    hub = spec.overlay_inline_content is not None
    env["AVIBE_OPENCODE_MODEL_HUB"] = "1" if hub else "0"
    if generation_id:
        env["AVIBE_OPENCODE_GENERATION_ID"] = generation_id
    if spec.protocol == PROTOCOL_V2:
        if auth_secret:
            env["OPENCODE_PASSWORD"] = auth_secret
            env["OPENCODE_SERVER_PASSWORD"] = auth_secret
        if v2_ready_dir is not None:
            env["AVIBE_OPENCODE_PLUGIN_READY_DIR"] = str(v2_ready_dir)
    if hub:
        env["OPENCODE_CONFIG"] = str(overlay_path)
        env["OPENCODE_CONFIG_CONTENT"] = spec.overlay_inline_content
    env["OPENCODE_CONFIG_CONTENT"] = _managed_runtime_config_content(
        env.get("OPENCODE_CONFIG_CONTENT"),
        await asyncio.to_thread(opencode_disabled_mcp),
        spec.binary_version,
        v2_plugin_dir=str(v2_plugin_dir) if (spec.protocol == PROTOCOL_V2 and v2_plugin_dir is not None) else None,
    )
    return env


async def _wait_until_ready(generation: OpenCodeGeneration, process: Process) -> str:
    deadline = time.monotonic() + SERVER_START_TIMEOUT
    while time.monotonic() < deadline:
        if process.returncode is not None:
            return "exited"
        # Verify listener ownership before sending any authenticated probe so a
        # foreign process that won the port never receives generation credentials.
        if await asyncio.to_thread(_pid_listens_on, process.pid, generation.port):
            if await generation.is_healthy() and await asyncio.to_thread(_pid_listens_on, process.pid, generation.port):
                return "ready"
            if getattr(generation, "_protocol_conflict_version", None) is not None:
                return "protocol_conflict"
        await asyncio.sleep(0.25)
    return "exited" if process.returncode is not None else "timeout"


async def _terminate_started_process(process: Process, reason: str) -> bool:
    """Stop a process this start spawned; return whether it has exited."""

    logger.info("Stopping OpenCode server pid=%s (%s)", process.pid, reason)
    await asyncio.to_thread(terminate_pid_tree_sync, process.pid)
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except asyncio.TimeoutError:
        logger.warning("OpenCode server pid=%s did not exit after it was stopped", process.pid)
        return False
    return True


async def start_generation(
    spec: OpenCodeLaunchSpec,
    *,
    request_timeout_seconds: int = 60,
    resource_governor: Any | None = None,
    on_survivor: Optional[Callable[[OpenCodeGeneration], None]] = None,
) -> OpenCodeGeneration:
    """Start one generation on a port of its own and wait until it serves.

    A start that fails after spawning stops its process. When the process
    survives that stop, ``on_survivor`` receives it, still owned here, so its
    runtime keeps retrying the stop; its record and overlay stay meanwhile.
    The process is owned here from its spawn, so even one whose record was
    never written is stopped by this controller's shutdown.
    """

    generation_id = f"ocg_{secrets.token_hex(8)}"
    records_dir = generation_records_dir()
    auth_secret: Optional[str] = None
    v2_plugin_dir: Optional[Path] = None
    v2_ready_dir: Optional[Path] = None
    if spec.protocol == PROTOCOL_V2:
        auth_secret = secrets.token_urlsafe(24)
        await asyncio.to_thread(_v2_client.write_generation_auth_secret, records_dir, generation_id, auth_secret)
        v2_plugin_dir, v2_ready_dir = await asyncio.to_thread(
            _v2_client.write_v2_generation_plugin, records_dir, generation_id
        )
    else:
        await asyncio.to_thread(ensure_plugin_installed)
    caller_context_path = server_environment()["AVIBE_OPENCODE_CALLER_CONTEXT_PATH"]
    overlay_path: Optional[Path] = None
    if spec.overlay_inline_content is not None:
        overlay_path = records_dir / f"{generation_id}.overlay.json"
        overlay_bytes = spec.overlay_file_content or spec.overlay_inline_content.encode()

        def _write_overlay() -> None:
            overlay_path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(overlay_path, overlay_bytes)

        await asyncio.to_thread(_write_overlay)
    from .picker_inventory import launch_proof

    inherited = os.environ.copy()
    env = await _launch_environment(
        spec,
        overlay_path,
        inherited,
        generation_id=generation_id,
        auth_secret=auth_secret,
        v2_plugin_dir=v2_plugin_dir,
        v2_ready_dir=v2_ready_dir,
    )
    exited_pid: int | None = None
    exit_code: int | None = None
    # A process that survives its stop keeps its record and overlay; its
    # runtime retries the stop, and ``vibe stop`` can still find it.
    survivor: Optional[OpenCodeGeneration] = None
    try:
        for _attempt in range(_PORT_ATTEMPTS):
            port = _choose_port(DEFAULT_OPENCODE_HOST)
            cmd = [spec.binary, "serve", f"--hostname={DEFAULT_OPENCODE_HOST}", f"--port={port}"]
            logger.info("Starting OpenCode generation %s: %s", generation_id, " ".join(cmd))
            picker_proof = None
            if spec.overlay_hash is None and spec.overlay_inline_content is None and os.path.isabs(spec.binary):
                try:
                    picker_proof = await read_folder(".", lambda: launch_proof(spec.binary, inherited))
                except OSError:
                    # Missing cwd or folder timeout: no proof, but still launch the turn.
                    pass
            try:
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=env,
                    **isolated_subprocess_kwargs(),
                )
            except FileNotFoundError as exc:
                raise OpenCodeGenerationStartError(
                    f"OpenCode CLI not found at '{spec.binary}'. Please install OpenCode or set OPENCODE_CLI_PATH."
                ) from exc
            # Owned before anything else can fail, the record write included.
            start_token = runtime.process_start_token(process.pid)
            created_at = runtime.process_create_time(process.pid)
            _OWNED_HERE[generation_id] = _ProcessIdentity(
                pid=process.pid,
                port=port,
                start_token=start_token,
                created_at=created_at,
                released=False,
            )
            _CHILDREN_HERE[generation_id] = process
            generation = OpenCodeGeneration(
                generation_id=generation_id,
                pid=process.pid,
                port=port,
                spec_digest=spec.digest,
                process_created_at=created_at,
                process_start_token=start_token,
                binary=spec.binary,
                binary_version=spec.binary_version,
                protocol=spec.protocol,
                auth_secret=auth_secret,
                plugin_ready_dir=v2_ready_dir,
                caller_context_path=caller_context_path,
                model_hub_overlay_hash=spec.overlay_hash,
                model_hub_provider_ids=spec.overlay_provider_ids,
                desktop_runtime_id=_this_desktop_runtime_id(),
                process=process,
                request_timeout_seconds=request_timeout_seconds,
            )
            try:
                # Written before readiness, so a controller that dies during
                # the start leaves a record its successor cleans up.
                await generation.write_record_async()
                apply_resource_governance(resource_governor, process.pid)
                outcome = await _wait_until_ready(generation, process)
            except BaseException:
                await generation.close_http_session()
                if await _terminate_started_process(process, "start interrupted"):
                    _disown_ended_start(generation)
                else:
                    survivor = generation
                raise
            if outcome == "ready":
                generation.picker_launch_proof = picker_proof
                logger.info("OpenCode generation %s serves at %s", generation_id, generation.base_url)
                return generation
            await generation.close_http_session()
            if outcome == "exited":
                # Most often another process took the port first.
                _disown_ended_start(generation)
                exited_pid, exit_code = process.pid, process.returncode
                continue
            if outcome == "protocol_conflict":
                conflict_ver = generation._protocol_conflict_version
                if await _terminate_started_process(process, "protocol conflict"):
                    _disown_ended_start(generation)
                else:
                    survivor = generation
                raise _v2_client.OpenCodeUnsupportedProtocolError(
                    conflict_ver or spec.binary_version or "unknown",
                    f"OpenCode server reported incompatible version {conflict_ver!r} for protocol {spec.protocol}",
                )
            # A late-starting process must not become a healthy server that
            # nothing records.
            if await _terminate_started_process(process, "startup timeout"):
                _disown_ended_start(generation)
            else:
                survivor = generation
            raise OpenCodeGenerationStartError(
                f"OpenCode server failed to start within {SERVER_START_TIMEOUT}s."
            )
        raise OpenCodeGenerationStartError(
            f"OpenCode server exited during startup. Process exit code: {exit_code}",
            exited_pid=exited_pid,
        )
    except BaseException:
        if survivor is not None and on_survivor is not None:
            # Still owned here: the runtime that started it retries its stop.
            on_survivor(survivor)
        if survivor is None:
            def _cleanup_failed_start() -> None:
                if overlay_path is not None:
                    _remove_quietly(overlay_path)
                if spec.protocol == PROTOCOL_V2:
                    _v2_client.remove_generation_auth_secret(records_dir, generation_id)
                    _v2_client.remove_v2_generation_plugin(records_dir, generation_id)

            await asyncio.to_thread(_cleanup_failed_start)
        raise


def _disown(generation_id: str) -> None:
    _OWNED_HERE.pop(generation_id, None)
    _CHILDREN_HERE.pop(generation_id, None)


def _child_running(generation_id: object) -> Optional[bool]:
    """Whether a process this controller spawned still runs; None for any other process."""
    child = _CHILDREN_HERE.get(generation_id) if isinstance(generation_id, str) else None
    if child is None:
        return None
    return child.returncode is None


def _disown_ended_start(generation: OpenCodeGeneration) -> None:
    """A start's process exited: it is no longer owned here, and its record goes."""

    _disown(generation.generation_id)
    _remove_quietly(generation.record_path)


def _shell_call_key(info: dict, tool: dict) -> str:
    # A call ID can recur on a later step. Check the exact native message and
    # invocation again on recovery without copying its arguments to the record.
    state = tool["state"]
    identity = [info["sessionID"], info["id"], info["parentID"], tool["callID"],
                state["time"]["start"], state["input"]["command"]]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _apple_shell(pid: int, command: str, start_ms: int) -> dict[str, Any] | None:
    # A language server or an older job can be a child of the same server.
    # Match the actual shell invocation, not a substring or just a process name.
    matches = []
    for child in psutil.Process(pid).children():
        if (child.ppid() != pid or child.pid != os.getpgid(child.pid)
                or child.exe() not in ("/bin/zsh", "/bin/bash", "/bin/sh")):
            continue
        birth = runtime.process_start_token(child.pid)
        if not birth or not start_ms <= float(birth) * 1000 <= start_ms + 10000:
            continue
        argv = child.cmdline()
        if (len(argv) == 3 and argv[1:] == ["-c", command]
                and child.is_running() and child.ppid() == pid):
            matches.append(dict(pid=child.pid, birth=birth))
    return matches[0] if len(matches) == 1 else None


def _stop_run_tree(pid: int, generation_id: str, active_runs: Iterable[str],
                   shell: Any = None) -> tuple[bool, dict[str, str | None]]:
    """An exited server alone says nothing about detached shell commands.

    Observe only the server's descendants, before reparenting. The existing
    stop owns all signals. Retain only attempt and call identities, never shell input
    or environment. Unknowns forfeit continuation, not ordinary cleanup.
    """
    attempts: dict[str, str | None] = {}
    tree = []
    if active_runs:
        try:
            tree = psutil.Process(pid).children(recursive=True)
            for child in tree:
                env = child.environ()
                attempt = env.get("AVIBE_OPENCODE_ATTEMPT", "")
                if (env.get("AVIBE_OPENCODE_GENERATION_ID") == generation_id
                        and re.fullmatch(r"atm_[0-9a-f]{32}", attempt) and child.is_running()):
                    attempts[attempt] = None
                elif (sys.platform == "darwin" and not env and isinstance(shell, dict)
                      and list(active_runs) == [shell.get("session")] and child.pid == shell.get("pid")
                      and child.ppid() == pid and child.pid == os.getpgid(child.pid) and child.is_running()
                      and shell.get("birth") and runtime.process_start_token(child.pid) == shell["birth"]
                      and re.fullmatch(r"[0-9a-f]{64}", str(shell.get("key")))
                      and re.fullmatch(r"atm_[0-9a-f]{32}", str(shell.get("attempt")))):
                    attempts.setdefault(shell["attempt"], shell["key"])
        except (OSError, psutil.Error, TypeError, ValueError, NotImplementedError):
            attempts.clear()
    stopped = terminate_pid_tree_sync(pid)
    if stopped and attempts:
        try:
            if all(not child.is_running() or child.status() == psutil.STATUS_ZOMBIE for child in tree):
                return True, attempts
        except (OSError, psutil.Error, ValueError, NotImplementedError):
            pass
    return stopped, {}


def _record_stopped(path: Path, active_runs: Iterable[str], stopped_attempts: Mapping[str, str | None] | None = None) -> None:
    # Only a generation with outstanding work needs a receipt. Keep it outside
    # the .json process inventory so a later startup cannot adopt it as a live server.
    if path.parent != generation_records_dir() or not active_runs:
        return
    try:
        attempts = stopped_attempts or {}
        # Older readers cannot check the native call. Keep only marked attempts
        # in their list so that a rollback cannot skip that check.
        receipt = {"generation_id": path.stem, "stopped": True,
                   "stopped_attempts": sorted(attempt for attempt, key in attempts.items() if key is None),
                   "shell_calls": {attempt: key for attempt, key in attempts.items() if key}}
        write_atomic(path.with_suffix(".stopped"), json.dumps(receipt))
    except OSError:
        logger.warning("Could not persist OpenCode stop evidence for %s", path.stem, exc_info=True)


def _remove_stopped_generation_files(generation: OpenCodeGeneration, attempts: dict[str, str | None]) -> None:
    _record_stopped(generation.record_path, generation.active_run_sessions, attempts)
    _remove_quietly(generation.record_path)
    _cleanup_generation_artifacts(generation.generation_id)
    if generation._supersedes is not None:
        _remove_quietly(generation._supersedes)


async def stop_generation(generation: OpenCodeGeneration) -> None:
    """Stop one generation's process tree, then remove its record.

    The record stays when the process survives, so adoption or ``vibe stop``
    can try again.
    """

    await generation.close_http_session()
    process = generation._process
    confirmed = False
    attempts: dict[str, str | None] = {}
    if generation.process_alive():
        logger.info("Stopping OpenCode generation %s pid=%s", generation.generation_id, generation.pid)
        stopped, attempts = await asyncio.to_thread(
            _stop_run_tree, generation.pid, generation.generation_id, tuple(generation.active_run_sessions),
            getattr(generation, "_running_shell", None),
        )
        if process is not None:
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
        confirmed = stopped
    # A child handle is authoritative. For an adopted generation, a failed
    # identity read is not an exit, even after an unsuccessful stop attempt.
    if not confirmed:
        if process is not None:
            confirmed = process.returncode is not None
        else:
            confirmed = await asyncio.to_thread(generation.process_identity().names_live_process) is False
    if not confirmed:
        raise RuntimeError(f"OpenCode generation {generation.generation_id} pid={generation.pid} did not exit")
    get_lock = getattr(generation, "_get_lock", None)
    if callable(get_lock):
        async with get_lock():
            generation._record_removed = True
            _disown(generation.generation_id)
            await finish_native_operation(asyncio.to_thread(_remove_stopped_generation_files, generation, attempts))
    else:
        generation._record_removed = True
        _disown(generation.generation_id)
        await finish_native_operation(asyncio.to_thread(_remove_stopped_generation_files, generation, attempts))


def _read_json_object(path: Path) -> Optional[Dict[str, Any]]:
    """A record's content; ``None`` when it is missing or cannot be parsed."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception:
        data = None
    if not isinstance(data, dict):
        # Its process may still run on a port nothing else records, so the
        # record stays for a person to inspect rather than counting as dead.
        logger.warning("Keeping an unreadable OpenCode process record at %s", path)
        return None
    return data


# A record is read back from disk, where any field can be malformed. Readers
# take each field only through these, so a corrupt record degrades to one that
# lacks the field and never breaks the readers of every other record.


def _record_pid(info: Mapping[str, Any]) -> Optional[int]:
    pid = info.get("pid")
    return pid if isinstance(pid, int) and not isinstance(pid, bool) and 0 < pid < 2**32 else None


def _record_port(info: Mapping[str, Any]) -> Optional[int]:
    port = info.get("port")
    return port if isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536 else None


def _record_number(value: object) -> Optional[float]:
    """A finite number a record holds, or None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _record_runtime_id(info: Mapping[str, Any]) -> Any:
    """The desktop Runtime a record names: an id, None, or unrecorded.

    A record from before the field existed, or one whose value is no id at
    all, counts as unrecorded and is judged by its live process.
    """
    value = info.get("desktop_runtime_id", _UNRECORDED_RUNTIME_ID)
    return value if value is None or isinstance(value, str) else _UNRECORDED_RUNTIME_ID


@dataclass(frozen=True)
class _ProcessIdentity:
    """How a record names the process it started, and the proof that applies to it.

    A record this build writes names its process by start token
    (``vibe.runtime.process_start_token``), which no clock adjustment moves; it
    keeps the wall-clock ``process_created_at`` beside it, which a record whose
    token could not be read is judged by instead. A record a released build
    wrote has no token field and keeps the proof that build applied: its exact
    create time, or, when it recorded none, the command line and port of the
    process at its pid. A record of this build with neither proves nothing.
    """

    pid: int
    port: Optional[int]
    start_token: Optional[str]
    created_at: Optional[float]
    released: bool

    @classmethod
    def from_record(cls, info: Mapping[str, Any], pid: int) -> "_ProcessIdentity":
        token = info.get("process_start_token")
        return cls(
            pid=pid,
            port=_record_port(info),
            start_token=token if isinstance(token, str) and token else None,
            created_at=_record_number(info.get("process_created_at")),
            released="process_start_token" not in info,
        )

    def record_fields(self) -> Dict[str, Any]:
        """The fields that carry this identity in a record; a released one is kept as it was."""

        fields: Dict[str, Any] = {"process_created_at": self.created_at}
        if not self.released:
            fields["process_start_token"] = self.start_token
        return fields

    def names_live_process(self) -> Optional[bool]:
        """True while the pid still runs the recorded process; False once it does not; None when unprovable.

        Unprovable means the record carries no identity this build may act on,
        or the one it carries cannot be read now. Every caller treats it as
        not proven: such a process is never signalled, and never waited for.
        """

        if not _pid_exists(self.pid):
            return False
        if self.start_token is not None:
            current = runtime.process_start_token(self.pid)
            if current is None:
                return None if _pid_exists(self.pid) else False
            return current == self.start_token
        if self.created_at is not None:
            current_created = runtime.process_create_time(self.pid)
            if current_created is None:
                return None if _pid_exists(self.pid) else False
            return current_created == self.created_at
        if not self.released:
            return None
        # A released record that recorded no identity: the proof its build applied.
        command = _get_pid_command(self.pid)
        if command:
            if self.port is not None:
                return _is_opencode_serve_cmd(command, self.port)
            return "opencode" in command and "serve" in command
        if self.port is not None and _pid_listens_on(self.pid, self.port):
            return True
        return None


_RecordState = Literal["live", "gone", "foreign", "unknown"]


def _record_process_state(info: Mapping[str, Any], *, require_port: bool = True) -> _RecordState:
    """Only positive evidence can license a signal or discarding the record.

    We write before readiness. A process whose command isn't readable yet
    may not have bound its port either. Neither observation proves an exit.
    """
    pid = _record_pid(info)
    if pid is None:
        return "unknown"
    identity = _ProcessIdentity.from_record(info, pid)
    alive = identity.names_live_process()
    if alive is False:
        return "gone"
    if alive is None:
        return "unknown"
    other_home = pid_belongs_to_another_home(pid)
    if other_home is None:
        return "unknown"
    if other_home:
        return "foreign"
    port = identity.port
    if require_port and port is None:
        return "unknown"
    command = _get_pid_command(pid)
    if command:
        if port is not None:
            matches = _is_opencode_serve_cmd(command, port)
        else:
            matches = "opencode" in command and "serve" in command
        # A matching birth but unexpected argv isn't proof of a different pid.
        return "live" if matches else "unknown"
    if port is not None and _pid_listens_on(pid, port):
        return "live"
    return "unknown"


def _record_proves_process(info: Mapping[str, Any], *, require_port: bool = True) -> bool:
    return _record_process_state(info, require_port=require_port) == "live"


def recorded_generation_process_state(generation_id: str) -> str:
    """Return the durable process proof for one exact generation record."""

    path = generation_records_dir() / f"{generation_id}.json"
    if path.name != f"{generation_id}.json":
        return "unknown"
    try:
        path.stat()
    except FileNotFoundError:
        receipt = _read_json_object(path.with_suffix(".stopped"))
        if receipt and receipt.get("generation_id") == generation_id and receipt.get("stopped") is True:
            return "gone"
        return "absent"
    info = _read_json_object(path)
    if info is None:
        return "unknown"
    if str(info.get("generation_id") or "") != generation_id:
        return "unknown"
    pid = _record_pid(info)
    if pid is None:
        return "unknown"
    alive = _ProcessIdentity.from_record(info, pid).names_live_process()
    if alive is True:
        return "live"
    if alive is False:
        return "gone"
    return "unknown"


def recorded_attempt_stopped(generation_id: str, attempt: str, *, response: dict | None = None) -> bool:
    if not re.fullmatch(r"ocg_[0-9a-f]{16}", generation_id) or not re.fullmatch(r"atm_[0-9a-f]{32}", attempt):
        return False
    if recorded_generation_process_state(generation_id) != "gone":
        return False
    receipt = _read_json_object(generation_records_dir() / f"{generation_id}.stopped") or {}
    attempts = receipt.get("stopped_attempts")
    if receipt.get("generation_id") != generation_id or receipt.get("stopped") is not True or not isinstance(attempts, list):
        return False
    if attempt in attempts:
        return True
    calls = receipt.get("shell_calls")
    if not isinstance(calls, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(calls.get(attempt))):
        return False
    if response is None:
        return True  # Preliminary check before opening the directory, not permission to write.
    try:
        tool, = [part for part in response["parts"] if part.get("type") == "tool"]
        return calls[attempt] == _shell_call_key(response["info"], tool)
    except (KeyError, TypeError, ValueError):
        return False


def _string_tuple(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(dict.fromkeys(item for item in value if isinstance(item, str) and item))


def _generation_from_record(
    info: Mapping[str, Any],
    *,
    generation_id: str,
    spec_digest: str,
    request_timeout_seconds: int,
) -> OpenCodeGeneration:
    binary = info.get("binary") if isinstance(info.get("binary"), dict) else {}
    pid = int(info["pid"])
    # The identity stays as recorded: a released record keeps its build's proof.
    identity = _ProcessIdentity.from_record(info, pid)
    started_at = _record_number(info.get("started_at"))
    leases = info.get("leases") if isinstance(info.get("leases"), dict) else {}
    caller_context_path = info.get("caller_context_path")
    overlay_hash = info.get("model_hub_overlay_hash")
    host = info.get("host")
    binary_path = binary.get("path")
    binary_version = binary.get("version") if isinstance(binary.get("version"), str) else None
    raw_protocol = info.get("protocol")
    if isinstance(raw_protocol, str) and raw_protocol in SUPPORTED_PROTOCOLS:
        protocol = raw_protocol
    else:
        try:
            protocol = _v2_client.protocol_for_version(binary_version, allow_unknown_as_v1=True)
        except _v2_client.OpenCodeUnsupportedProtocolError:
            protocol = PROTOCOL_V1
    records_dir = generation_records_dir()
    return OpenCodeGeneration(
        generation_id=generation_id,
        pid=pid,
        port=int(info["port"]),
        host=host if isinstance(host, str) and host else DEFAULT_OPENCODE_HOST,
        spec_digest=spec_digest,
        process_created_at=identity.created_at,
        process_start_token=identity.start_token,
        released_identity=identity.released,
        binary=binary_path if isinstance(binary_path, str) else "",
        binary_version=binary_version,
        protocol=protocol,
        auth_secret=_v2_client.read_generation_auth_secret(records_dir, generation_id) if protocol == PROTOCOL_V2 else None,
        plugin_ready_dir=_v2_client.v2_generation_ready_dir(records_dir, generation_id) if protocol == PROTOCOL_V2 else None,
        caller_context_path=caller_context_path if isinstance(caller_context_path, str) else None,
        model_hub_overlay_hash=overlay_hash if isinstance(overlay_hash, str) else None,
        model_hub_provider_ids=_string_tuple(info.get("model_hub_overlay_provider_ids")),
        active_run_sessions=_string_tuple(info.get("active_run_sessions")),
        leases={
            str(key): expires_at
            for key, value in leases.items()
            if (expires_at := _record_number(value)) is not None
        },
        started_at=(
            started_at
            if started_at is not None
            else identity.created_at
            if identity.created_at is not None
            else runtime.process_create_time(pid)
        ),
        desktop_runtime_id=_record_runtime_id(info),
        request_timeout_seconds=request_timeout_seconds,
    )


def _this_desktop_runtime_id() -> Optional[str]:
    """The one desktop Runtime this process acts for, or None."""

    runtime_ids = desktop_caller_provenance()
    return next(iter(runtime_ids)) if len(runtime_ids) == 1 else None


def _record_is_ours(info: Mapping[str, Any], runtime_ids: frozenset[str]) -> bool:
    """Whether a caller acting for ``runtime_ids`` may act on a record at all.

    It is the one ownership gate for every path that reads or acts on records.
    A caller with no desktop provenance acts on any record, as ``vibe stop``
    always has. A record names the desktop Runtime whose controller wrote it;
    a record from before Runtime ids were recorded, or whose id is malformed,
    is judged by its live process, exactly as ``refuse_foreign_desktop_process``
    judges one, and a record whose process is gone belongs to nobody.
    """

    if not runtime_ids:
        return True
    recorded = _record_runtime_id(info)
    if recorded is not _UNRECORDED_RUNTIME_ID:
        return runtime_ids == {recorded}
    pid = _record_pid(info)
    if pid is None:
        return True
    try:
        runtime.refuse_foreign_desktop_process(pid, "opencode", runtime_ids)
    except runtime.DesktopRuntimeClaimRefused:
        return False
    return True


def _recorded_processes(runtime_ids: Optional[frozenset[str]] = None) -> list[tuple[Path, Dict[str, Any]]]:
    """This caller's generation records, then the legacy single-server record.

    Records of another desktop Runtime sharing this state directory are left
    out, so nothing here adopts, stops, forgets, or cleans them.
    ``runtime_ids`` defaults to this process's desktop provenance.
    """

    ids = desktop_caller_provenance() if runtime_ids is None else runtime_ids
    found = _every_recorded_process()
    ours = [(path, info) for path, info in found if _record_is_ours(info, ids)]
    if len(ours) < len(found):
        logger.debug("Leaving %s OpenCode record(s) of another desktop Runtime alone", len(found) - len(ours))
    return ours


def other_runtimes_live_records() -> list[Dict[str, Any]]:
    """Records of another desktop Runtime whose process is proven running.

    Durable state naming such a process, such as the poll of a run it
    executes, is that Runtime's: nothing here resumes, rewrites, or settles it,
    and its controller resumes it when it runs here again. Once the process
    is gone, the state names nothing to protect and any controller here
    settles it, as after a restart.
    """

    runtime_ids = desktop_caller_provenance()
    return [
        info
        for _path, info in _every_recorded_process()
        if not _record_is_ours(info, runtime_ids) and _record_proves_process(info, require_port=False)
    ]


def offline_v2_inbox_clear(session_id: str, directory: str) -> bool:
    """Only a proven exit with no possible replacement can use offline evidence."""
    from modules.agents.native_sessions.opencode import OpenCodeNativeSessionProvider

    def offline():
        if legacy_pid_file().exists():
            return False
        return all(
            recorded_generation_process_state(path.stem) == "gone"
            for path in generation_records_dir().glob("*.json")
            if not path.name.endswith(".overlay.json")
        )

    return (offline() and OpenCodeNativeSessionProvider().offline_v2_inbox_clear(session_id, directory)
            and offline())


def recorded_observation_target(generation_id: str | None) -> OpenCodeGeneration | None:
    """Open a temporary client without adopting, stopping or rewriting any process.

    For a proven dead V2 owner the shared inbox can be read from an existing
    compatible server. If there is no unique candidate, wait for normal adoption.
    """
    candidates = []
    for path, info in _recorded_processes():
        if path.parent != generation_records_dir() or path.suffix != ".json":
            continue
        if generation_id is not None and path.stem != generation_id:
            continue
        if generation_id is None and info.get("protocol") != PROTOCOL_V2:
            continue
        if _record_proves_process(info):
            candidates.append((path, info))
    if len(candidates) != 1:
        return None
    path, info = candidates[0]
    # A matching command proves the process, not who serves the port now.
    # Check the listener before constructing a client with generation credentials.
    pid, port = _record_pid(info), _record_port(info)
    if pid is None or port is None or not _pid_listens_on(pid, port):
        return None
    return _generation_from_record(
        info, generation_id=path.stem, spec_digest=str(info.get("spec_digest") or ""),
        request_timeout_seconds=15,
    )


def _every_recorded_process() -> list[tuple[Path, Dict[str, Any]]]:
    found: list[tuple[Path, Dict[str, Any]]] = []
    records_dir = generation_records_dir()
    if records_dir.is_dir():
        for path in sorted(records_dir.glob("*.json")):
            if path.name.endswith(".overlay.json"):
                continue
            info = _read_json_object(path)
            if info is not None:
                # A generation's record is named for it, so its file name is
                # the id every reader uses, whatever the content claims.
                info["generation_id"] = path.stem
                found.append((path, info))
    legacy = _read_json_object(legacy_pid_file())
    if legacy is not None:
        found.append((legacy_pid_file(), legacy))
    return found


async def _serves_after_restart(generation: OpenCodeGeneration) -> bool:
    for attempt in range(_ADOPTION_PROBES):
        # Verify listener ownership before sending any authenticated probe so a
        # foreign process that took the port never receives generation credentials.
        if await asyncio.to_thread(_pid_listens_on, generation.pid, generation.port) and await generation.is_healthy():
            return True
        if attempt + 1 < _ADOPTION_PROBES:
            await asyncio.sleep(_ADOPTION_PROBE_INTERVAL_SECONDS)
    return False


async def adopt_recorded_generations(*, request_timeout_seconds: int = 60) -> list[OpenCodeGeneration]:
    """Adopt every recorded generation still serving after a controller restart.

    A proven exit or a foreign process clears the record. An inconclusive
    read leaves it available for a later attempt without signalling.
    A proven process that no longer serves is stopped. A legacy single-server
    record becomes a generation whose spec never matches a new turn's.
    """

    adopted: list[OpenCodeGeneration] = []
    adopted_processes: list[_ProcessIdentity] = []
    legacy_path = legacy_pid_file()
    for path, info in await asyncio.to_thread(_recorded_processes):
        is_legacy = path == legacy_path
        if _owned_here(info, by_id=not is_legacy):
            # A legacy file a runtime here already converted goes once the
            # converted record is written.
            continue
        state = await asyncio.to_thread(_record_process_state, info)
        if state != "live":
            await asyncio.to_thread(_forget_if_obsolete, path, info, state)
            continue
        if is_legacy and await asyncio.to_thread(_names_one_of, int(info["pid"]), adopted_processes):
            # This pass adopted it from its converted record; a crash or a
            # failed removal after the conversion left this file behind.
            await asyncio.to_thread(_remove_quietly, path)
            continue
        recorded_id = info.get("generation_id")
        generation = await asyncio.to_thread(
            _generation_from_record,
            info,
            generation_id=(
                recorded_id
                if isinstance(recorded_id, str) and recorded_id and not is_legacy
                else f"ocg_{secrets.token_hex(8)}"
            ),
            spec_digest=(
                LEGACY_SPEC_DIGEST
                if is_legacy or not isinstance(info.get("spec_digest"), str)
                else str(info["spec_digest"])
            ),
            request_timeout_seconds=request_timeout_seconds,
        )
        if generation.protocol == PROTOCOL_V2 and not generation.has_auth:
            logger.warning(
                "Refusing to adopt OpenCode V2 generation %s pid=%s without its auth secret",
                generation.generation_id,
                generation.pid,
            )
            await generation.close_http_session()
            await asyncio.to_thread(stop_recorded_server_sync, path, info)
            continue
        if not await _serves_after_restart(generation):
            logger.info("Stopping recorded OpenCode server pid=%s that no longer serves", generation.pid)
            await generation.close_http_session()
            await asyncio.to_thread(stop_recorded_server_sync, path, info)
            continue
        if is_legacy:
            # The legacy record goes once the generation record replacing it exists.
            generation._supersedes = path
            await generation.write_record_or_defer_async(
                "the record of an adopted pre-generations server",
            )
        logger.info("Adopted OpenCode generation %s pid=%s", generation.generation_id, generation.pid)
        adopted.append(generation)
        adopted_processes.append(generation.process_identity())
    # No sweep of overlays without a record: another desktop Runtime writes
    # its overlay before it spawns and records the process.
    return adopted


def _owned_here(info: Mapping[str, Any], *, by_id: bool = True) -> bool:
    """Whether a runtime of this process started or attached the recorded process."""

    if not _OWNED_HERE:
        # A CLI process, or a controller whose OpenCode never ran, owns nothing.
        return False
    generation_id = info.get("generation_id")
    if by_id and isinstance(generation_id, str) and generation_id in _OWNED_HERE:
        return True
    pid = _record_pid(info)
    if pid is None:
        return False
    return _names_one_of(pid, _OWNED_HERE.values())


def _names_one_of(pid: int, identities: Iterable[_ProcessIdentity]) -> bool:
    """Whether ``pid`` still runs the process one of ``identities`` names, by that identity's proof."""

    return any(identity.pid == pid and identity.names_live_process() is True for identity in identities)


def own_generation(generation: OpenCodeGeneration) -> None:
    """Mark an adopted generation as attached to a runtime of this process."""
    _OWNED_HERE[generation.generation_id] = generation.process_identity()


def forget_record(path: Path) -> None:
    """Remove a generation record and any per-generation artifacts beside it."""

    _remove_quietly(path)
    if path.name.endswith(".json") and path.parent == generation_records_dir():
        _cleanup_generation_artifacts(path.name.removesuffix(".json"))


def _forget_if_obsolete(path: Path, info: Mapping[str, Any], state: _RecordState) -> None:
    if state == "gone":
        _record_stopped(path, info.get("active_run_sessions") or ())
    elif state != "foreign":
        return
    forget_record(path)


def forget_dead_records(runtime_ids: Optional[frozenset[str]] = None) -> None:
    """Forget only records this caller can prove obsolete."""

    for path, info in _recorded_processes(runtime_ids):
        _forget_if_obsolete(path, info, _record_process_state(info, require_port=False))


def recorded_server_status() -> str:
    """One proven server is enough; reporting stopped requires ruling out all of them."""
    status = "stopped"
    for _, info in _recorded_processes():
        state = _record_process_state(info, require_port=False)
        if state == "live":
            return "running"
        if state == "unknown":
            status = "unknown"
    return status


def recorded_servers(runtime_ids: Optional[frozenset[str]] = None) -> list[tuple[int, Path, Dict[str, Any]]]:
    """This caller's live, proven OpenCode servers, excluding uncertain identities."""

    return [
        (int(info["pid"]), path, info)
        for path, info in _recorded_processes(runtime_ids)
        if _record_proves_process(info, require_port=False)
    ]


def stop_recorded_server_sync(path: Path, info: Mapping[str, Any]) -> StopOutcome:
    """Stop one recorded server outside any runtime, confirming the outcome.

    A record no live process of ours backs is simply forgotten. A process
    that survives its stop keeps its record, so ``vibe stop`` or the next
    adoption retries it.
    """

    return _try_stop_recorded_server(path, info) or StopOutcome.STOPPED


def _try_stop_recorded_server(path: Path, info: Mapping[str, Any]) -> StopOutcome | None:
    """None means there was no server of ours to stop, not a successful signal."""
    state = _record_process_state(info, require_port=False)
    if state == "unknown":
        logger.warning("Keeping OpenCode record %s: could not verify its process", path.name)
        return StopOutcome.FAILED
    if state != "live":
        _forget_if_obsolete(path, info, state)
        return None
    runs = info.get("active_run_sessions") or ()
    stopped, attempts = _stop_run_tree(int(info["pid"]), path.stem, runs, info.get("running_shell"))
    if not stopped:
        logger.warning("Recorded OpenCode server pid=%s survived its stop", info["pid"])
        return StopOutcome.FAILED
    _record_stopped(path, runs, attempts)
    forget_record(path)
    return StopOutcome.STOPPED


def stop_recorded_servers_sync(runtime_ids: frozenset[str] = frozenset()) -> list[StopOutcome]:
    """Stop every recorded server of ``runtime_ids`` no runtime of this process owns.

    ``vibe stop`` runs it, as does a controller that starts with OpenCode
    disabled: no agent there would adopt what a crashed controller left. A
    record whose process already ended is forgotten with its overlay. A record
    of another desktop Runtime is left alone. OpenCode starts each tool
    command in its own session, so each stop takes the whole process tree.

    ``StopOutcome.FAILED`` means the process survived or could not be proven;
    in either case its record stays for a retry.
    """

    outcomes: list[StopOutcome] = []
    for path, info in _recorded_processes(runtime_ids):
        if _owned_here(info):
            continue
        outcome = _try_stop_recorded_server(path, info)
        if outcome is not None:
            outcomes.append(outcome)
    return outcomes


def stop_owned_generations_sync() -> None:
    """Stop every process a runtime of this controller started or adopted.

    An explicit Avibe shutdown runs it. A recorded process stops through its
    record. One owned here whose record is missing, such as a start whose
    record write failed, stops by its process identity. A record no runtime
    here owns, such as one of another desktop Runtime sharing this state
    directory, is left alone.
    """

    recorded: set[str] = set()
    for path, info in _recorded_processes():
        if not _owned_here(info):
            continue
        generation_id = info.get("generation_id")
        running = _child_running(generation_id)
        if running is None:
            stop_recorded_server_sync(path, info)
        else:
            runs = info.get("active_run_sessions") or ()
            stopped, attempts = (_stop_run_tree(_CHILDREN_HERE[generation_id].pid, generation_id, runs, info.get("running_shell"))
                                 if running else (True, {}))
            if stopped:
                _record_stopped(path, runs, attempts)
                forget_record(path)
                _disown(generation_id)
            else:
                logger.warning("OpenCode generation %s survived its stop", generation_id)
        if isinstance(generation_id, str):
            recorded.add(generation_id)
    for generation_id, identity in list(_OWNED_HERE.items()):
        if generation_id not in recorded:
            _stop_unrecorded_process_sync(generation_id, identity)


def _stop_unrecorded_process_sync(generation_id: str, identity: _ProcessIdentity) -> None:
    """Stop an owned process no record names.

    This controller's own child is judged by its handle. Any other is proven by
    its identity: one that cannot be proven now is never signalled, since its
    pid may have been reused, and one whose pid is gone, or now names another
    process, has ended and is no longer owned here.
    """

    pid = identity.pid
    running = _child_running(generation_id)
    if running is not None:
        if running and not terminate_pid_tree_sync(pid):
            logger.warning("OpenCode generation %s pid=%s survived its stop", generation_id, pid)
            return
    elif _pid_exists(pid):
        names_it = identity.names_live_process()
        if names_it is None:
            logger.warning("Leaving OpenCode generation %s pid=%s: its process cannot be proven", generation_id, pid)
            return
        if names_it and not terminate_pid_tree_sync(pid):
            logger.warning("OpenCode generation %s pid=%s survived its stop", generation_id, pid)
            return
    _disown(generation_id)
    _cleanup_generation_artifacts(generation_id)

