"""Controller-owned background native inventory discovery. Readers never join this task."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import shutil
import time

from config.v2_compat import runtime_agent_cli_path
from config.v2_config import V2Config, is_model_hub_enabled
from core.backend_restart import NativeCredentialLease, NativeMigrationBlockedError, finish_native_operation
from core.folder_health import read_folder
from core.handlers.direct_inventory_identity import SUBSCRIPTION, NativeScope, inventory_scope
from core.handlers.direct_model_menu import concrete_name, publish_inventory, stated_efforts
from modules.agents.catalog import NATIVE_CLI_BACKENDS, default_cli_for_backend
from modules.agents.direct_inventory import InventoryNotReady, discover

logger = logging.getLogger(__name__)
_POLL = 60
_INTERVAL = 3600
_ANSWER_TIMEOUT = 18


@dataclass(frozen=True)
class _Source:
    scope: NativeScope
    binary: str
    build: tuple
    directory: str

    @property
    def trigger(self):
        return self.scope.identity, self.binary, self.build, self.directory


def _binary(config, backend):
    binary = runtime_agent_cli_path(
        getattr(config.agents, backend).cli_path, default_cli_for_backend(backend), resolve_agent_paths=True
    )
    if backend == "claude" and binary == "claude":
        # Same resolution as connect(): embedded SDK binary first, then its
        # platform-aware search. Resolve only; don't open an SDK transport.
        from claude_agent_sdk import ClaudeAgentOptions
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

        binary = SubprocessCLITransport("", ClaudeAgentOptions())._find_cli()
    binary = os.path.expanduser(binary)
    if not os.path.isabs(binary):
        if os.path.dirname(binary):
            return None
        binary = shutil.which(binary)
    return binary if binary and os.path.isfile(binary) and os.access(binary, os.X_OK) else None


async def ask_source_cli(controller, backend, source_id) -> dict[str, tuple[str, ...] | None]:
    """The models the CLI behind a Hub ``native_cli`` Source offers its sign-in now, with the efforts it states for each."""

    async def answer():
        # A sign-in reports success a moment before it lets go of the credential and its backend is back.
        await controller.agent_service.wait_backend_ready(backend)
        lease = NativeCredentialLease((backend,), listing=True)
        while True:
            try:
                lease.acquire()
                break
            except NativeMigrationBlockedError as error:
                if error.reason != "native_auth_in_progress":
                    raise
                await asyncio.sleep(0.5)
        try:
            await asyncio.to_thread(lease.assert_auth_custody, backend, source_id=source_id)
            config = await asyncio.to_thread(V2Config.load, persist_migrations=False)
            binary = await asyncio.to_thread(_binary, config, backend)
            if binary is None:
                raise InventoryNotReady(backend)
            scope = NativeScope(source_id, source_id, SUBSCRIPTION)
            rows = await lease.run_listing(
                backend, discover(backend, getattr(config.agents, backend), binary, "", scope, controller))
            if rows is None:
                raise InventoryNotReady(backend)
            return rows
        finally:
            lease.release()

    rows = await asyncio.wait_for(answer(), timeout=_ANSWER_TIMEOUT)
    stated = stated_efforts(rows)
    # Claude Code's "default" is a choice of its own, not a model, when it does not say which one it stands for.
    names = [name for name in map(concrete_name, rows) if backend != "claude" or name != "default"]
    return {name: stated.get(name) for name in names}


async def _source(config, backend, directory):
    mode = config.model_hub.agents.get(backend)
    if is_model_hub_enabled() and getattr(mode, "mode", None) == "hub":
        return None
    root = Path(directory or config.runtime.default_cwd).expanduser()
    cwd = await read_folder(root, lambda: str(root.resolve()))
    scope = await asyncio.to_thread(inventory_scope, backend, config, cwd=cwd)
    if scope is None:
        return None

    def identify_build():
        binary = _binary(config, backend)
        if binary is None:
            return None
        path = Path(binary).resolve()
        stat = path.stat()
        return _Source(scope, str(path), (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size), cwd)

    # PATH and SDK searches can visit several roots, none of them necessarily the project.
    return await read_folder(None, identify_build, opaque_key=(_binary, backend))


@dataclass
class _Attempt:
    revision: tuple
    retry_at: float
    failures: int = 0


class NativeInventoryRefresh:
    def __init__(self, controller):
        self.controller = controller
        self.directories = OrderedDict()
        self.attempts = {}
        self.task = None

    def start(self):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run(), name="native-model-inventory")

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    def remember_opencode_cwd(self, cwd: str):
        self.directories[cwd] = None
        self.directories.move_to_end(cwd)
        if len(self.directories) > 8:
            self.directories.popitem(last=False)

    async def _run(self):
        while True:
            try:
                config = await asyncio.to_thread(V2Config.load, persist_migrations=False)
                # Antigravity publishes at the trusted ACP observation; there
                # is no separately attributable CLI discovery for it today.
                work = [(backend, None) for backend in NATIVE_CLI_BACKENDS if backend != "antigravity"]
                work.extend(("opencode", cwd) for cwd in tuple(self.directories) if cwd != config.runtime.default_cwd)
                self.attempts = {k: v for k, v in self.attempts.items() if k in work}
                for backend, cwd in work:
                    await self._refresh(config, backend, cwd)
            except Exception:
                logger.debug("Native inventory configuration unavailable")
            await asyncio.sleep(_POLL)

    async def _refresh(self, config, backend, cwd):
        slot = (backend, cwd)
        try:
            source = await _source(config, backend, cwd)
        except Exception:
            source = None
        if source is None:
            self.attempts.pop(slot, None)
            return
        last = self.attempts.get(slot)
        now = time.monotonic()
        if last and last.revision == source.trigger and last.retry_at > now:
            return
        failures = last.failures if last and last.revision == source.trigger else 0
        service = self.controller.agent_service

        async def answer():
            # Cross-process, nonblocking lease. Auth cutover, native takeover
            # and CLI replacement own the same lease. Never start a probe if
            # they have admission, and never release it before cleanup ends:
            # it is held in here, for whoever waits for this may stop waiting.
            with NativeCredentialLease((backend,), listing=True) as lease:
                await asyncio.to_thread(lease.assert_auth_custody, backend)
                if not service.is_backend_ready(backend):
                    raise InventoryNotReady(backend)
                rows = await lease.run_listing(
                    backend,
                    discover(
                        backend,
                        getattr(config.agents, backend),
                        source.binary,
                        source.directory,
                        source.scope,
                        self.controller,
                    ),
                )
                if rows is None:
                    raise InventoryNotReady(backend)
                # Follow withdrawals too, but never replace a working Codex menu
                # with a reply that has no visible, eligible models.
                if backend == "codex" and not rows:
                    raise ValueError("empty Codex inventory")

                # A late folder read must never carry a write past lease release.
                current = await asyncio.to_thread(V2Config.load, persist_migrations=False)
                if await _source(current, backend, cwd) != source:
                    return False
                await finish_native_operation(asyncio.to_thread(publish_inventory, backend, source.scope.identity, rows))
                return True

        try:
            if not service.is_backend_ready(backend):
                return
            if not await asyncio.wait_for(answer(), timeout=_ANSWER_TIMEOUT):
                self.attempts.pop(slot, None)
                return
        except InventoryNotReady:
            # No native read occurred. An ordinary turn may warm this cwd before the next poll.
            self.attempts.pop(slot, None)
            return
        except Exception:
            logger.debug("No complete %s native inventory", backend)
            failures = min(7, failures + 1)
            self.attempts[slot] = _Attempt(source.trigger, now + min(_INTERVAL, _POLL * 2 ** (failures - 1)), failures)
        else:
            self.attempts[slot] = _Attempt(source.trigger, now + _INTERVAL)
