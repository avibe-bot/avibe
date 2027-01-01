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
    failure_at: float | None = None

    def cancel(self, *, unless_answered: bool = False, require_failure_within: float | None = None) -> bool:
        global _pending
        with _lock:
            pending = _pending if _pending and _pending.trial is self else None
            if unless_answered:
                now = time.monotonic()
                if (self.returned or self.cancelled or (pending and now < pending.deadline)
                        or _inspecting or _received == self.active):
                    return False
                if require_failure_within is not None and (
                    self.failure_at is None or not 0 <= now - self.failure_at <= require_failure_within
                ):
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
    global _inspecting, _received
    if policy.platform != 'darwin':
        return
    from vibe import local_origin

    connection = scope.get('state', {}).get(local_origin._KEY)
    if connection is None or getattr(connection, 'delivered', False):
        return
    with _lock:
        if _inspecting >= 4:
            return
        _inspecting += 1

    def inspect():
        if not policy.first_use():
            return {}  # No first-use decision for this transport to protect.
        from vibe import remote_access as remote

        active = remote._state_connector('active') or {}
        if policy.owns_active(active, scope=scope):
            return active
        return None

    try:
        record = await asyncio.wait_for(asyncio.to_thread(inspect), .75)
        if record:
            with _lock:
                _received = record
        # This TCP connection cannot move to another process across launches.
        # A failed inspection must still be retryable on the next request.
        if record is not None:
            connection.delivered = True
    except Exception:
        pass  # Never change admission or the response on an optional read failure.
    finally:
        with _lock:
            _inspecting -= 1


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

    def window(self, session):
        return _Window(session, self.trial) if self.trial else session


@dataclass
class _Window:
    session: requests.Session
    trial: Trial

    def get(self, url, *, headers, timeout, **kwargs):
        global _pending
        trial = self.trial
        with _lock:
            if not trial.cancelled and not trial.returned and trial.url == url:
                q = _Question(trial, secrets.token_hex(16), time.monotonic() + timeout)
                trial.failure_at = None  # A stalled setup cannot reuse a prior gateway error.
                _pending = q
            else:
                q = None
        if q is None:
            return self.session.get(url, headers=headers, timeout=timeout, **kwargs)
        from vibe import tunnel_quality

        verified = failed = False
        try:
            response = self.session.get(url, headers={**headers, CHALLENGE: q.nonce}, timeout=timeout, **kwargs)
            verified = bool(q.reply and response.status_code == 200 and response.headers.get(ANSWER) == q.reply)
            # A gateway failure can identify an inaccessible origin. A proxy
            # refusing CONNECT, TLS setup, a redirect or an unrelated 2xx cannot.
            failed = 500 <= response.status_code < 600 and time.monotonic() < q.deadline
        except tunnel_quality._HealthResponseTimeout as exc:
            # Only the instrumented connection proves the request was written.
            failed = exc.args[0] >= tunnel_quality.RECOVERY_RESPONSE_TIMEOUT_MS
            raise
        finally:
            # A retry cannot pass between accepting an answer and publishing
            # that fact. Discard a previous failure on inconclusive setup.
            with _lock:
                if _pending is q:
                    _pending = None
                    now = time.monotonic()
                    trial.failure_at = now if failed else None
                    if verified and now < q.deadline:
                        trial.returned = True
        if trial.returned:
            trial.confirm()
        return response
