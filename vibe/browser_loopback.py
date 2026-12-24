"""Own the dedicated local browser-channel listeners and their advertisement."""

import asyncio
import logging
import os
import socket
from contextlib import contextmanager
from dataclasses import dataclass
from ipaddress import IPv4Interface, IPv4Network
from threading import Event, Thread

import uvicorn

from config import V2Config
from core import browser_channel_runtime, device_channel_release
from core.mobile_health_contract import MobileError
from vibe.browser_channel_identity import register_browser_identity
from vibe.browser_lan_addresses import LanCandidate, lan_interfaces
from vibe.ui_browser_account_channel import EXTENSION_ORIGINS_ENV, create_local_browser_app

logger = logging.getLogger(__name__)
_REFRESH_SECONDS = 60
_SCAN_SECONDS = 10


@dataclass
class _Listener:
    address: tuple[str, int]
    network: IPv4Network | None
    server: uvicorn.Server

    async def close(self):
        for listener in self.server.servers:
            listener.close()
        # A removed interface must stop even streams already using it. The
        # browser hold remains recoverable through a different live listener.
        for connection in tuple(self.server.server_state.connections):
            connection.transport.abort()
        await self.server.shutdown()


async def _bind(host: str, network: IPv4Network | None, config: uvicorn.Config) -> _Listener | None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    accepting = False
    try:
        listener.bind((host, 0))
        address = listener.getsockname()
        if not 1024 <= address[1] <= 65535:
            return None
        server = uvicorn.Server(config)
        server.lifespan = config.lifespan_class(config)
        await server.startup(sockets=[listener])
        accepting = server.started
        if accepting:
            return _Listener(address, network, server)
    except OSError:
        logger.debug("Browser channel local listener unavailable")
    finally:
        # asyncio owns the socket once it is accepting connections.
        if not accepting:
            listener.close()
    return None


def _configured_interfaces() -> list[IPv4Interface]:
    try:
        config = V2Config.load(recover=False)
        if config.ui.browser_lan_enabled and config.remote_access.vibe_cloud.runtime_credentials():
            return lan_interfaces()
    except (OSError, ValueError, RuntimeError):
        pass
    return []


async def _serve(stopped: asyncio.Event):
    bindings: dict[tuple[str, int], IPv4Network | None] = {}
    config = uvicorn.Config(
        create_local_browser_app(bindings), lifespan="off", proxy_headers=False, ws="none",
        access_log=False, log_config=None, http="h11", h11_max_incomplete_event_size=16_384,
        limit_concurrency=64, backlog=32, timeout_graceful_shutdown=1,
    )
    config.load()
    loopback = await _bind("127.0.0.1", None, config)
    if not loopback:
        logger.warning("Browser channel loopback listener unavailable")
        return
    bindings[loopback.address] = None
    lans: dict[str, _Listener] = {}
    desired: list[LanCandidate] = []
    changed = asyncio.Event()
    port = loopback.address[1]

    async def publish():
        # A lost PUT response can still leave a lease on the server. Once we
        # attempt publication we must explicitly withdraw when LAN disappears.
        leased = False
        while not stopped.is_set():
            changed.clear()
            candidates = desired if desired or leased else None
            leased = leased or bool(candidates)
            try:
                fields = {"lan_candidates": candidates} if candidates is not None else {}
                if await browser_channel_runtime.run_sync(device_channel_release.browser_account_channel_available):
                    await browser_channel_runtime.run_sync(register_browser_identity, loopback_port=port, **fields)
                    leased = bool(candidates)
            except MobileError:
                logger.debug("Browser channel local registration unavailable")
            try:
                await asyncio.wait_for(changed.wait(), timeout=_REFRESH_SECONDS)
            except asyncio.TimeoutError:
                pass

    publisher = asyncio.create_task(publish())
    try:
        while not stopped.is_set():
            eligible = {str(item.ip): item.network for item in await browser_channel_runtime.run_sync(_configured_interfaces)}
            if stopped.is_set():
                break
            for host, listener in tuple(lans.items()):
                if eligible.get(host) != listener.network:
                    del lans[host]
                    del bindings[listener.address]
                    await listener.close()
            for host, network in eligible.items():
                if host not in lans:
                    listener = await _bind(host, network, config)
                    if listener:
                        lans[host] = listener
                        bindings[listener.address] = network
            next_candidates: list[LanCandidate] = [
                {"host": host, "port": lans[host].address[1]} for host in eligible if host in lans
            ]
            if next_candidates != desired:
                desired = next_candidates
                changed.set()
            try:
                await asyncio.wait_for(stopped.wait(), timeout=_SCAN_SECONDS)
            except asyncio.TimeoutError:
                pass
    finally:
        changed.set()
        bindings.clear()
        await asyncio.gather(*(listener.close() for listener in (loopback, *lans.values())))
        # Let the lease age out on process exit. A retiring process must not
        # overwrite an advertisement from its successor during handover.
        await publisher


def local_browser_channel_enabled() -> bool:
    return bool(
        device_channel_release.SHIPS_V1
        and device_channel_release.browser_account_channel_enabled()
        and os.environ.get(EXTENSION_ORIGINS_ENV, "").strip()
    )


@contextmanager
def serving_browser_loopback():
    if not local_browser_channel_enabled():
        yield
        return

    loop = asyncio.new_event_loop()
    stopped = asyncio.Event()

    def run():
        try:
            loop.run_until_complete(_serve(stopped))
        finally:
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()

    serving = Thread(target=run, name="browser-local-channel", daemon=True)
    serving.start()
    try:
        yield
    finally:
        if not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stopped.set)
            except RuntimeError:
                pass  # The listener exited and closed its loop first.
        serving.join()


@contextmanager
def serving_browser_ui_owner():
    """New UI may serve settings while old UI retains browser ownership."""
    from config.paths import get_sqlite_state_path
    from storage.lock import MigrationFileLock, MigrationLockTimeout

    stop = Event()
    lock_path = get_sqlite_state_path().resolve().with_name("browser-ui-owner.lock")

    def serve():
        while not stop.is_set():
            try:
                with MigrationFileLock(lock_path, timeout_seconds=0):
                    if stop.is_set():
                        return
                    # Acquire only after the predecessor joined browser work.
                    owner = browser_channel_runtime.start_owner("ui")
                    try:
                        with serving_browser_loopback():
                            stop.wait()
                            browser_channel_runtime.stop_owner(owner)
                    finally:
                        browser_channel_runtime.stop_owner(owner)
                        browser_channel_runtime.join_owner(owner)
                    return
            except MigrationLockTimeout:
                stop.wait(.1)

    worker = Thread(target=serve, name="browser-ui-owner", daemon=False)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()
