"""Own the dedicated local browser-channel listeners and their advertisement."""

import asyncio
import logging
import socket
from contextlib import contextmanager
from dataclasses import dataclass
from ipaddress import IPv4Interface, IPv4Network
from threading import Lock, Thread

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


@dataclass(frozen=True)
class _EndpointSnapshot:
    epoch: int
    accepting: bool
    loopback: tuple[str, int] | None
    lans: tuple[tuple[tuple[str, int], IPv4Network], ...]

    def bindings(self):
        return dict(self.lans) | ({self.loopback: None} if self.loopback is not None else {})


class _EndpointState:
    """Publish one snapshot to ingress and to the account publisher."""

    def __init__(self, loop):
        self._loop = loop
        self._lock = Lock()
        self._snapshot = _EndpointSnapshot(0, True, None, ())
        self.changed = asyncio.Event()
        self.stopped = asyncio.Event()

    def read(self):
        with self._lock:
            return self._snapshot

    def current(self, snapshot):
        with self._lock:
            return self._snapshot.accepting and self._snapshot.epoch == snapshot.epoch

    def replace(self, loopback, lans):
        with self._lock:
            previous = self._snapshot
            if not previous.accepting or (previous.loopback, previous.lans) == (loopback, lans):
                return
            self._snapshot = _EndpointSnapshot(previous.epoch + 1, True, loopback, lans)
        self.changed.set()

    def stop(self):
        with self._lock:
            previous = self._snapshot
            if not previous.accepting:
                return
            self._snapshot = _EndpointSnapshot(previous.epoch + 1, False, None, ())
        try:
            self._loop.call_soon_threadsafe(self.changed.set)
            self._loop.call_soon_threadsafe(self.stopped.set)
        except RuntimeError:
            if not self._loop.is_closed():
                raise


async def _serve(state: _EndpointState, generation, *, local: bool):
    loopback = publisher = None
    lans: dict[str, _Listener] = {}
    owned: dict[int, _Listener] = {}
    closing: set[asyncio.Task] = set()

    async def bind(host, network, config):
        listener = await _bind(host, network, config)
        if listener is not None:
            owned[id(listener)] = listener
        return listener

    def update(hosts=()):
        state.replace(loopback.address if loopback is not None else None,
                      tuple((lans[host].address, lans[host].network) for host in hosts if host in lans))

    async def close_listeners(listeners):
        for listener in listeners:
            closing.add(asyncio.create_task(listener.close()))
            del owned[id(listener)]
        if closing:
            tasks = tuple(closing)
            for result in await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True)):
                if isinstance(result, Exception):
                    logger.warning("Browser channel listener close failed", exc_info=result)
            closing.difference_update(tasks)

    async def publish():
        sequence = 0
        while True:
            state.changed.clear()
            snapshot = state.read()
            if not snapshot.accepting:
                return
            port = snapshot.loopback[1] if snapshot.loopback is not None else None
            fields = {}
            if port is not None:
                fields["lan_candidates"] = [
                    LanCandidate(host=host, port=lan_port) for (host, lan_port), _ in snapshot.lans
                ]
            sequence += 1
            if device_channel_release.controller_number(generation) is not None:
                fields["publish_sequence"] = sequence
            try:
                await asyncio.to_thread(
                    register_browser_identity, generation=generation, loopback_port=port,
                    endpoints_current=lambda seen=snapshot: state.current(seen), **fields,
                )
            except MobileError as error:
                if error.code == PAIRING_REQUIRED and state.current(snapshot):
                    logger.warning("Browser endpoint publication needs a new pairing")
                    return
                logger.debug("Browser channel local registration unavailable")
            if not state.read().accepting:
                return
            try:
                await asyncio.wait_for(state.changed.wait(), timeout=_REFRESH_SECONDS)
            except asyncio.TimeoutError:
                pass

    try:
        if local and state.read().accepting:
            config = uvicorn.Config(
                create_local_browser_app(lambda: state.read().bindings(), generation=generation,
                                         accepting=lambda: state.read().accepting),
                lifespan="off", proxy_headers=False, ws="none",
                access_log=False, log_config=None, http="h11", h11_max_incomplete_event_size=16_384,
                limit_concurrency=64, backlog=32, timeout_graceful_shutdown=1,
            )
            config.load()
            loopback = await bind("127.0.0.1", None, config)
            if loopback is None:
                logger.warning("Browser channel loopback listener unavailable")
            update()
        publisher = asyncio.create_task(publish())
        if loopback is None:
            await state.stopped.wait()
        while loopback is not None and state.read().accepting:
            eligible = {str(item.ip): item.network for item in await asyncio.to_thread(_configured_interfaces)}
            if not state.read().accepting:
                break
            removed = []
            for host, listener in tuple(lans.items()):
                if eligible.get(host) != listener.network:
                    # Resolve the binding before publishing the replacement. A
                    # concurrent stop owns the snapshot, not socket cleanup.
                    removed.append(lans.pop(listener.address[0]))
            if removed:
                update(eligible)
                await close_listeners(removed)
            for host, network in eligible.items():
                if not state.read().accepting:
                    break
                if host not in lans:
                    listener = await bind(host, network, config)
                    if listener is not None:
                        lans[host] = listener
            update(eligible)
            try:
                await asyncio.wait_for(state.stopped.wait(), timeout=_SCAN_SECONDS)
            except asyncio.TimeoutError:
                pass
    finally:
        # Withdrawal wins before any shutdown I/O, even if a bind just returned.
        state.stop()
        # A withdrawal can fail after removing a listener from the active map.
        # A socket stays owned until a close task takes it, regardless of state.
        await close_listeners(tuple(owned.values()))
        # Let the lease age out; a retiring process must not overwrite its successor.
        if publisher is not None:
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
    state = _EndpointState(loop)

    def run():
        try:
            loop.run_until_complete(_serve(state, generation, local=local_browser_channel_enabled()))
        except Exception:
            logger.exception("Browser channel listener exited unexpectedly")
        finally:
            state.stop()
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()

    serving = Thread(target=run, name="browser-local-channel", daemon=True)
    serving.start()
    try:
        yield state.stop
    finally:
        state.stop()
        serving.join(timeout=6)
