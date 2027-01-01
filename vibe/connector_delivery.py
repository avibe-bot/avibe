"""Witness one public round trip on the UI monitor's existing single-flight probe.

The monitor and /health live in the same process. Only a locally outstanding
question can trigger inspection. Neither the question nor its independent
answer is a credential; no endpoint or process information leaves this UI.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import secrets
import threading
import time

import requests

from vibe import connector_policy as policy

CHALLENGE = 'X-Avibe-Delivery-Challenge'
ANSWER = 'X-Avibe-Delivery-Answer'


@dataclass(eq=False)
class Trial:
    active: dict
    url: str
    since: float
    cancelled: bool = False
    returned: bool = False

    def cancel(self, *, unless_answered: bool = False) -> bool:
        global _pending
        with _lock:
            pending = _pending if _pending and _pending.trial is self else None
            if unless_answered and (self.returned or self.cancelled or (pending and time.monotonic() < pending.deadline)):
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


async def answer(scope, challenge: str) -> dict[str, str]:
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
                _pending = q
            else:
                q = None
        if q is None:
            return self.session.get(url, headers=headers, timeout=timeout, **kwargs)
        verified = False
        try:
            response = self.session.get(url, headers={**headers, CHALLENGE: q.nonce}, timeout=timeout, **kwargs)
            verified = bool(q.reply and response.status_code == 200 and response.headers.get(ANSWER) == q.reply)
        finally:
            # A retry cannot pass between accepting an answer and publishing
            # that fact. An expired or invalidated question has no effect.
            with _lock:
                if _pending is q:
                    _pending = None
                    if verified and time.monotonic() < q.deadline:
                        trial.returned = True
        if trial.returned:
            trial.confirm()
        return response
