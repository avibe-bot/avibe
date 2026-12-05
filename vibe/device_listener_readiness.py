"""Live device-channel proof. Only a fresh challenge goes to the configured loopback origin."""

import asyncio
import hmac
import ipaddress
import re
import secrets
from urllib.parse import urlsplit

import httpx

from vibe import internal_client
from vibe.remote_access import origin_service_for_pairing

CHALLENGE = 'X-Avibe-Device-Challenge'
LISTENER = 'X-Avibe-Device-Listener'
ACK = 'X-Avibe-Device-Ack'
_TOKEN = re.compile('[0-9a-f]{32}')


def _valid(value):
    return isinstance(value, str) and _TOKEN.fullmatch(value) is not None


async def _generation():
    health = await internal_client.health_identity()
    return (health or {}).get('device_staged_generation')


def _proof(generation, listener, origin, challenge):
    data = f'avibe-device-ready-v1\n{listener}\n{origin}\n{challenge}'.encode('ascii')
    return hmac.digest(bytes.fromhex(generation), data, 'sha256').hex()


async def acknowledgement(listener, challenge):
    if not _valid(listener) or not _valid(challenge):
        return {}
    generation = await _generation()
    if not _valid(generation):
        return {}
    origin = await asyncio.to_thread(origin_service_for_pairing)
    return {LISTENER: listener, ACK: _proof(generation, listener, origin, challenge), 'Cache-Control': 'no-store'}


async def ticket(*, listener=None, service_generation=None):
    """Return the freshly proved service, responder and origin; never persist or send this tuple."""
    try:
        generation = await _generation()
        if not _valid(generation) or (service_generation is not None and generation != service_generation):
            return False
        origin = await asyncio.to_thread(origin_service_for_pairing)
        url = urlsplit(origin)
        if url.scheme != 'http' or not ipaddress.ip_address(url.hostname).is_loopback or url.username is not None:
            return False
        challenge = secrets.token_hex(16)
        async with httpx.AsyncClient(trust_env=False, timeout=1, follow_redirects=False) as client:
            async with client.stream('GET', origin + '/health', headers={CHALLENGE: challenge}) as reply:
                responder = reply.headers.get(LISTENER)
                if reply.status_code != 200 or not _valid(responder) or (listener is not None and responder != listener):
                    return False
                expected = _proof(generation, responder, origin, challenge)
                if expected != reply.headers.get(ACK):
                    return False
        if generation == await _generation() and origin == await asyncio.to_thread(origin_service_for_pairing):
            return generation, responder, origin
    except (httpx.HTTPError, ValueError, OSError):
        pass
    return None


async def ready(*, listener=None, service_generation=None):
    return bool(await ticket(listener=listener, service_generation=service_generation))
