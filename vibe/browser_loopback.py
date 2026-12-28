"""Own the dedicated local browser-channel listeners and their advertisement."""

import asyncio
import logging
import socket
from contextlib import contextmanager
from dataclasses import dataclass
from ipaddress import IPv4Interface, IPv4Network
from threading import Event, Thread

import uvicorn

from config import V2Config
from core import device_channel_release
from core.mobile_health_contract import MobileError
from storage.browser_publication import PAIRING_REQUIRED
from vibe.browser_channel_identity import register_browser_identity
from vibe.browser_lan_addresses import LanCandidate, lan_interfaces
from vibe.ui_browser_account_channel import configured_extension_origins, create_local_browser_app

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


async def _serve(stopped: asyncio.Event, generation, *, accepting, local: bool):
    bindings: dict[tuple[str, int], IPv4Network | None] = {}
    loopback = None
    if local and accepting():
        config = uvicorn.Config(
            create_local_browser_app(bindings, generation=generation, accepting=accepting),
            lifespan="off", proxy_headers=False, ws="none",
            access_log=False, log_config=None, http="h11", h11_max_incomplete_event_size=16_384,
            limit_concurrency=64, backlog=32, timeout_graceful_shutdown=1,
        )
        config.load()
        loopback = await _bind("127.0.0.1", None, config)
        if loopback is None:
            logger.warning("Browser channel loopback listener unavailable")
        else:
            bindings[loopback.address] = None
    lans: dict[str, _Listener] = {}
    desired: list[LanCandidate] = []
    changed = asyncio.Event()
    port = loopback.address[1] if loopback else None

    async def publish():
        sequence = 0
        while accepting():
            changed.clear()
            try:
                # A local snapshot replaces the predecessor's LAN endpoints,
                # even on the first attempt. HTTPS-only registration omits both.
                snapshot = list(desired)
                fields = {"lan_candidates": snapshot} if port is not None else {}
                sequence += 1
                if device_channel_release.controller_number(generation) is not None:
                    fields["publish_sequence"] = sequence
                    if port is not None:
                        fields["endpoints_current"] = lambda seen=snapshot: accepting() and desired == seen
                await asyncio.to_thread(register_browser_identity, generation=generation, loopback_port=port, **fields)
            except MobileError as error:
                if error.code == PAIRING_REQUIRED:
                    logger.warning("Browser endpoint publication needs a new pairing")
                    return
                logger.debug("Browser channel local registration unavailable")
            if not accepting():
                break
            try:
                await asyncio.wait_for(changed.wait(), timeout=_REFRESH_SECONDS)
            except asyncio.TimeoutError:
                pass

    publisher = asyncio.create_task(publish())
    try:
        if loopback is None:
            await stopped.wait()
        while loopback is not None and accepting():
            eligible = {str(item.ip): item.network for item in await asyncio.to_thread(_configured_interfaces)}
            if not accepting():
                break
            removed = []
            for host, listener in tuple(lans.items()):
                if eligible.get(host) != listener.network:
                    del lans[host]
                    del bindings[listener.address]
                    removed.append(listener)
            if removed:
                # A refresh can run while socket shutdown waits for streams.
                # Withdrawal must already be visible to the publisher.
                desired = [candidate for candidate in desired if candidate["host"] in lans]
                changed.set()
                await asyncio.gather(*(listener.close() for listener in removed))
            if not accepting():
                break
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
        await asyncio.gather(*(listener.close() for listener in (loopback, *lans.values()) if listener is not None))
        # Let the lease age out on process exit. A retiring process must not
        # overwrite an advertisement from its successor during handover.
        await publisher


def local_browser_channel_enabled() -> bool:
    return bool(
        device_channel_release.SHIPS_V1
        and device_channel_release.browser_account_channel_enabled()
        and configured_extension_origins().strip()
    )


@contextmanager
def serving_browser_loopback(*, controller=None):
    # The normal instance lock has already selected this Controller. Forced-on
    # fixtures may still exercise the dedicated listener without an owner choice.
    generation = controller if controller is not None else (
        True if device_channel_release.SHIPS_BROWSER_ACCOUNT_CHANNEL else None
    )
    if generation is None:
        yield None
        return

    loop = asyncio.new_event_loop()
    stopped = asyncio.Event()
    stop_requested = Event()

    def stop():
        stop_requested.set()
        if not loop.is_closed():
            try:
                loop.call_soon_threadsafe(stopped.set)
            except RuntimeError:
                pass  # The listener exited and closed its loop first.

    def run():
        try:
            loop.run_until_complete(
                _serve(stopped, generation, accepting=lambda: not stop_requested.is_set(),
                       local=local_browser_channel_enabled()),
            )
        finally:
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()

    serving = Thread(target=run, name="browser-local-channel", daemon=True)
    serving.start()
    try:
        yield stop
    finally:
        stop()
        serving.join(timeout=6)
