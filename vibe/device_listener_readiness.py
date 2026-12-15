"""Live device-channel proof. Only a fresh challenge goes to the configured loopback origin."""

from __future__ import annotations

import asyncio
import hmac
import http.cookiejar
import ipaddress
import os
import re
import secrets
import socket
import threading
from urllib.parse import urlsplit
import weakref

import httpx

from config import paths
from config.v2_config import V2Config
from vibe import internal_client, remote_access, runtime
from vibe.remote_access import origin_service_for_pairing

CHALLENGE = 'X-Avibe-Device-Challenge'
LISTENER = 'X-Avibe-Device-Listener'
ACK = 'X-Avibe-Device-Ack'
_TOKEN = re.compile('[0-9a-f]{32}')

_DEFAULT_ASYNC_CLIENT = httpx.AsyncClient
_DEFAULT_ORIGIN_SERVICE_FOR_PAIRING = origin_service_for_pairing
_DEFAULT_V2CONFIG_LOAD = V2Config.load
_DEFAULT_RESOLVE_LOCALHOST_FAMILY = runtime.resolve_localhost_family
_DEFAULT_GETADDRINFO = socket.getaddrinfo
_DEFAULT_ORIGIN_HOST_FOR_PAIRING = getattr(remote_access, '_origin_host_for_pairing', None)
_DEFAULT_EFFECTIVE_UI_PORT = getattr(remote_access, '_effective_ui_port', None)

_ALLOW_DEV_STATE_MIGRATION_ENV = 'AVIBE_ALLOW_DEV_STATE_MIGRATION'
_MAX_HEALTH_DRAIN_BYTES = 4096
_STALE_CONNECTION_ERRORS = (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)

_ORIGIN_CACHE_LOCK = threading.Lock()
_ORIGIN_CACHE: tuple[tuple[object, ...], str] | None = None


class _DiscardCookies(http.cookiejar.DefaultCookiePolicy):
    """Keep the reused loopback client stateless: never store or echo cookies."""

    def set_ok(self, cookie, request) -> bool:
        return False

    def return_ok(self, cookie, request) -> bool:
        return False


_DISCARD_COOKIES_POLICY = _DiscardCookies()


class _LoopClient:
    __slots__ = ('client', 'in_flight', 'retired', 'has_completed')

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.in_flight = 0
        self.retired = False
        self.has_completed = False


_CLIENTS_LOCK = threading.RLock()
_CLIENTS: dict[int, tuple[weakref.ReferenceType[asyncio.AbstractEventLoop], _LoopClient]] = {}


def _valid(value):
    return isinstance(value, str) and _TOKEN.fullmatch(value) is not None


async def _generation():
    health = await internal_client.health_identity()
    return (health or {}).get('device_staged_generation')


def _proof(generation, listener, origin, challenge):
    data = f'avibe-device-ready-v1\n{listener}\n{origin}\n{challenge}'.encode('ascii')
    return hmac.digest(bytes.fromhex(generation), data, 'sha256').hex()


def _readable_without_open(path) -> bool:
    if os.access in os.supports_effective_ids:
        return os.access(path, os.R_OK, effective_ids=True)
    return os.getuid() == os.geteuid() and os.getgid() == os.getegid() and os.access(path, os.R_OK)


def _origin_cache_eligible() -> bool:
    return (
        os.name == 'posix'
        and origin_service_for_pairing is _DEFAULT_ORIGIN_SERVICE_FOR_PAIRING
        and getattr(remote_access, 'V2Config', None) is V2Config
        and getattr(remote_access, 'runtime', None) is runtime
        and V2Config.load == _DEFAULT_V2CONFIG_LOAD
        and runtime.resolve_localhost_family is _DEFAULT_RESOLVE_LOCALHOST_FAMILY
        and socket.getaddrinfo is _DEFAULT_GETADDRINFO
        and getattr(remote_access, '_origin_host_for_pairing', None) is _DEFAULT_ORIGIN_HOST_FOR_PAIRING
        and getattr(remote_access, '_effective_ui_port', None) is _DEFAULT_EFFECTIVE_UI_PORT
    )


def _origin_cache_key() -> tuple[object, ...] | None:
    if not _origin_cache_eligible():
        return None
    try:
        config_path = paths.get_config_path().absolute()
        info = config_path.stat()
    except OSError:
        return None
    if not _readable_without_open(config_path):
        return None
    return (
        str(config_path),
        os.environ.get('HOME'),
        os.environ.get('VIBE_UI_PORT'),
        os.environ.get(_ALLOW_DEV_STATE_MIGRATION_ENV),
        info.st_dev,
        info.st_ino,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_size,
        info.st_mode,
    )


def _origin_service_sync() -> str:
    global _ORIGIN_CACHE

    before_key = _origin_cache_key()
    if before_key is not None:
        with _ORIGIN_CACHE_LOCK:
            cached = _ORIGIN_CACHE
        if cached is not None and cached[0] == before_key:
            return cached[1]
    origin = origin_service_for_pairing()
    if before_key is not None:
        after_key = _origin_cache_key()
        if after_key == before_key:
            with _ORIGIN_CACHE_LOCK:
                _ORIGIN_CACHE = (after_key, origin)
    return origin


async def _origin_service() -> str:
    return await asyncio.to_thread(_origin_service_sync)


def _remove_loop_entry(
    loop_id: int,
    loop_ref: weakref.ReferenceType[asyncio.AbstractEventLoop],
    *,
    lock=_CLIENTS_LOCK,
    clients=_CLIENTS,
) -> None:
    if lock is None or clients is None:
        return
    with lock:
        entry = clients.get(loop_id)
        if entry is not None and entry[0] is loop_ref:
            clients.pop(loop_id, None)


def _prune_closed_clients_locked() -> None:
    stale_keys = [
        loop_id
        for loop_id, (loop_ref, holder) in list(_CLIENTS.items())
        if (loop := loop_ref()) is None or loop.is_closed() or holder.retired or holder.client.is_closed
    ]
    for loop_id in stale_keys:
        _CLIENTS.pop(loop_id, None)


def _acquire_client(loop: asyncio.AbstractEventLoop) -> tuple[_LoopClient, bool]:
    loop_id = id(loop)
    with _CLIENTS_LOCK:
        _prune_closed_clients_locked()
        entry = _CLIENTS.get(loop_id)
        if entry is not None:
            loop_ref, holder = entry
            if loop_ref() is loop and not holder.retired and not holder.client.is_closed:
                holder.in_flight += 1
                return holder, holder.has_completed
        holder = _LoopClient(
            _DEFAULT_ASYNC_CLIENT(
                trust_env=False,
                timeout=1,
                follow_redirects=False,
                cookies=http.cookiejar.CookieJar(policy=_DISCARD_COOKIES_POLICY),
            )
        )
        holder.in_flight = 1
        loop_ref = weakref.ref(
            loop,
            lambda ref, lid=loop_id, remove=_remove_loop_entry: remove(lid, ref),
        )
        _CLIENTS[loop_id] = (loop_ref, holder)
        return holder, False


def _retire_client(loop: asyncio.AbstractEventLoop, holder: _LoopClient) -> None:
    loop_id = id(loop)
    with _CLIENTS_LOCK:
        entry = _CLIENTS.get(loop_id)
        if entry is not None and entry[1] is holder:
            _CLIENTS.pop(loop_id, None)
        holder.retired = True


async def _release_client(holder: _LoopClient) -> None:
    holder.in_flight -= 1
    if holder.retired and holder.in_flight == 0 and not holder.client.is_closed:
        try:
            await holder.client.aclose()
        except Exception:
            pass


async def aclose_client() -> None:
    """Close and remove the cached loopback client for the running event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    holder = None
    with _CLIENTS_LOCK:
        _prune_closed_clients_locked()
        if loop is not None:
            entry = _CLIENTS.pop(id(loop), None)
            if entry is not None and entry[0]() is loop:
                holder = entry[1]
                holder.retired = True
    if holder is not None and holder.in_flight == 0 and not holder.client.is_closed:
        await holder.client.aclose()


async def _drain_bounded_body(reply) -> None:
    aiter_bytes = getattr(reply, 'aiter_bytes', None)
    if aiter_bytes is None:
        return
    remaining = _MAX_HEALTH_DRAIN_BYTES
    async for chunk in aiter_bytes():
        remaining -= len(chunk)
        if remaining < 0:
            break


async def _probe_once(client, generation: str, origin: str, listener: str | None, *, drain_body: bool):
    challenge = secrets.token_hex(16)
    async with client.stream('GET', origin + '/health', headers={CHALLENGE: challenge}) as reply:
        responder = reply.headers.get(LISTENER)
        if reply.status_code != 200 or not _valid(responder) or (listener is not None and responder != listener):
            return False
        expected = _proof(generation, responder, origin, challenge)
        ack = reply.headers.get(ACK)
        if not isinstance(ack, str) or not hmac.compare_digest(expected, ack):
            return False
        if drain_body:
            await _drain_bounded_body(reply)
    return responder


async def _challenge_origin(generation: str, origin: str, listener: str | None):
    if httpx.AsyncClient is not _DEFAULT_ASYNC_CLIENT:
        async with httpx.AsyncClient(trust_env=False, timeout=1, follow_redirects=False) as client:
            return await _probe_once(client, generation, origin, listener, drain_body=False)

    loop = asyncio.get_running_loop()
    holder, reused = _acquire_client(loop)
    try:
        responder = await _probe_once(holder.client, generation, origin, listener, drain_body=True)
        if responder:
            holder.has_completed = True
        return responder
    except _STALE_CONNECTION_ERRORS:
        _retire_client(loop, holder)
        if not reused:
            raise
    finally:
        await _release_client(holder)

    # A pooled keep-alive socket can race with the peer's idle timeout;
    # retry once on a fresh client with a brand-new challenge.
    fresh_holder, _ = _acquire_client(loop)
    try:
        responder = await _probe_once(fresh_holder.client, generation, origin, listener, drain_body=True)
        if responder:
            fresh_holder.has_completed = True
        return responder
    except _STALE_CONNECTION_ERRORS:
        _retire_client(loop, fresh_holder)
        raise
    finally:
        await _release_client(fresh_holder)


async def acknowledgement(listener, challenge):
    if not _valid(listener) or not _valid(challenge):
        return {}
    generation = await _generation()
    if not _valid(generation):
        return {}
    origin = await _origin_service()
    return {LISTENER: listener, ACK: _proof(generation, listener, origin, challenge), 'Cache-Control': 'no-store'}


async def ticket(*, listener=None, service_generation=None):
    """Return the freshly proved service, responder and origin; never persist or send this tuple."""
    try:
        generation = await _generation()
        if not _valid(generation) or (service_generation is not None and generation != service_generation):
            return False
        origin = await _origin_service()
        url = urlsplit(origin)
        if url.scheme != 'http' or not ipaddress.ip_address(url.hostname).is_loopback or url.username is not None:
            return False
        responder = await _challenge_origin(generation, origin, listener)
        if not responder:
            return False
        if generation == await _generation() and origin == await _origin_service():
            return generation, responder, origin
    except (httpx.HTTPError, ValueError, OSError):
        pass
    return None


async def ready(*, listener=None, service_generation=None):
    return bool(await ticket(listener=listener, service_generation=service_generation))
