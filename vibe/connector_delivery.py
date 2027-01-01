"""Witness one public round trip on the UI monitor's existing single-flight probe.

The monitor and /health live in the same process. Only a locally outstanding
question can earn a receipt. Neither the question nor its independent answer
is a credential; no endpoint or process information leaves this UI.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import secrets
import threading
import time
from typing import TYPE_CHECKING

from vibe import connector_policy as policy

if TYPE_CHECKING:
    import requests

CHALLENGE = 'X-Avibe-Delivery-Challenge'
ANSWER = 'X-Avibe-Delivery-Answer'


@dataclass(eq=False)
class Trial:
    active: dict
    url: str
    since: float
    cancelled: bool = False
    returned: bool = False
    gateway_failure: tuple[float, float] | None = None

    def cancel(self, *, unless_answered: bool = False, registered: bool = False, origin=None) -> bool:
        from vibe import tunnel_quality

        global _pending
        with _lock:
            pending = _pending if _pending and _pending.trial is self else None
            if unless_answered:
                now = time.monotonic()
                if (self.returned or self.cancelled or (pending and now < pending.deadline)
                        or _inspecting or _received == self.active):
                    return False
                if registered:
                    # A slow or missing local control cannot distinguish a
                    # busy UI from an unreachable UI. Require the same window,
                    # with fast local responses covering the gateway failure.
                    if not self.gateway_failure or not tunnel_quality.fast_origin(origin, now):
                        return False
                    tick, failed_at = self.gateway_failure
                    if (origin.window_start != tick or origin.window_end is None
                            or origin.window_end < failed_at or origin.blind_ms >= 350):
                        return False
            self.cancelled = True
            if pending:
                _pending = None
            return True

    def confirm(self) -> None:
        from vibe import binding_cut, binding_health, remote_access as remote

        # Never hold lifecycle exclusion over a public request. On contention
        # retain the observation for the monitor's next tick, not another PID.
        try:
            with remote._connector_lifecycle(timeout=0, required=True):
                config = remote.V2Config.load()
                binary = self.active['network_policy']['binary']
                if (self.returned and not self.cancelled and remote.connector_requested()
                        and not binding_cut.held() and not binding_health.connector_start_denial(config)
                        and config.remote_access.vibe_cloud.enabled and remote._public_health_url(config) == self.url
                        and remote._running_signature(self.active['pid']) == remote._runtime_signature(config, binary)
                        and policy.owns_active(self.active) and not self.cancelled):
                    policy.remember_delivery(self.active)
        except Exception:
            # A verification failure is not a transport error.
            return


@dataclass(eq=False)
class _Question:
    trial: Trial
    nonce: str
    deadline: float
    claimed: bool = False
    reply: str | None = None


_lock = threading.Lock()
_pending: _Question | None = None
# Visitors can precede the monitor's first tick or arrive while it is paused.
# Keep their evidence across pauses, never across launch generations.
_received: dict | None = None
_inspecting = 0


def carrying(active: dict) -> bool:
    receipt = active.get('network_policy')
    if not isinstance(receipt, dict) or receipt.get('state') != 'applied':
        return False
    with _lock:
        return _received == active or bool(_inspecting)


async def observe(scope) -> None:
    """One-way traffic preserves service. It can never grant a permanent receipt."""
    global _inspecting
    if policy.platform != 'darwin':
        return
    from vibe import local_origin

    connection = scope.get('state', {}).get(local_origin._KEY)
    if connection is None:
        return
    with _lock:
        attempts = getattr(connection, 'delivery_reads', 0)
        if attempts >= 3 or _inspecting >= 4:
            return
        connection.delivery_reads = attempts + 1
        _inspecting += 1

    def inspect():
        global _inspecting, _received
        try:
            if not policy.first_use():
                connection.delivery_reads = 3
                return
            from vibe import remote_access as remote

            active = remote._state_connector('active') or {}
            if policy.owns_active(active, scope=scope):
                with _lock:
                    _received = active
                    connection.delivery_reads = 3
        except Exception:
            pass  # Observation must never change admission or the response.
        finally:
            with _lock:
                _inspecting -= 1

    try:
        job = asyncio.get_running_loop().run_in_executor(None, inspect)
    except Exception:
        with _lock:
            _inspecting -= 1
        return
    # Bound the caller's wait, not the lifetime of the executor slot. Even
    # a queued read owns its slot until it actually finishes.
    try:
        await asyncio.wait_for(asyncio.shield(job), .75)
    except asyncio.TimeoutError:
        pass


async def answer(scope, challenge: str) -> dict[str, str]:
    if (scope.get('type') != 'http' or scope.get('method') != 'GET' or scope.get('path') != '/health'
            or scope.get('raw_path', b'/health') != b'/health'):
        return {}
    with _lock:
        q = _pending
        if q is None or q.claimed or challenge != q.nonce or time.monotonic() >= q.deadline:
            return {}
        q.claimed = True
    # The accepted TCP connection must belong to this exact launch, not
    # just to some connector or a client presenting forwarding headers.
    try:
        if not await asyncio.wait_for(asyncio.to_thread(policy.owns_active, q.trial.active, scope=scope), .75):
            return {}
    except Exception:
        return {}
    with _lock:
        if q is not _pending or time.monotonic() >= q.deadline:
            return {}
        q.reply = secrets.token_hex(16)
        return {ANSWER: q.reply}


class PublicProbe:
    """Monitor-owned. A pause revokes all outstanding windows immediately."""

    def __init__(self):
        self.trial: Trial | None = None

    def arm(self, active: dict, url: str | None) -> Trial | None:
        current = self.trial
        receipt = active.get('network_policy')
        eligible = (url and isinstance(receipt, dict) and receipt.get('state') == 'applied'
                    and policy.needs_delivery(active))
        if current:
            if eligible and not current.cancelled and current.active == active and current.url == url:
                if current.returned:
                    current.confirm()
                return current
            current.cancel()
        self.trial = Trial(active, url, time.monotonic()) if eligible else None
        return self.trial

    def window(self, session, window_start=None):
        return _Window(session, self.trial, window_start) if self.trial else session


@dataclass
class _Window:
    session: requests.Session
    trial: Trial
    tick: float | None
    only_gateway_errors: bool = True

    def get(self, url, *, headers, timeout, **kwargs):
        global _pending
        trial = self.trial
        with _lock:
            if not trial.cancelled and not trial.returned and trial.url == url:
                q = _Question(trial, secrets.token_hex(16), time.monotonic() + timeout)
                trial.gateway_failure = None  # No reuse if this attempt hangs in setup.
                _pending = q
            else:
                q = None
        if q is None:
            return self.session.get(url, headers=headers, timeout=timeout, **kwargs)
        verified = failed = False
        try:
            response = self.session.get(url, headers={**headers, CHALLENGE: q.nonce}, timeout=timeout, **kwargs)
            verified = bool(q.reply and response.status_code == 200 and response.headers.get(ANSWER) == q.reply)
            # A busy UI can return 503 or miss the entire public deadline.
            # Neither is evidence that the gateway couldn't reach this UI.
            status = response.status_code
            failed = status in (502, 504) or 520 <= status <= 530
        finally:
            # A retry cannot pass between accepting an answer and publishing
            # that fact. Discard a previous failure on inconclusive setup.
            with _lock:
                if _pending is q:
                    _pending = None
                    now = time.monotonic()
                    self.only_gateway_errors &= failed and now < q.deadline
                    if self.only_gateway_errors and self.tick is not None:
                        trial.gateway_failure = self.tick, now
                    if verified and now < q.deadline:
                        trial.returned = True
        if trial.returned:
            trial.confirm()
        return response
