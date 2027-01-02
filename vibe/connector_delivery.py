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

from vibe import connector_policy as policy, connector_recovery

if TYPE_CHECKING:
    import requests

TRIAL_SECONDS = 120
CHALLENGE = 'X-Avibe-Delivery-Challenge'
ANSWER = 'X-Avibe-Delivery-Answer'


@dataclass(eq=False)
class Trial:
    active: dict
    url: str
    since: float
    cancelled: bool = False
    returned: bool = False
    committed: bool = False
    gateway_failure: tuple[float, float, bool] | None = None
    ever_registered: bool = False
    unregistered_since: float | None = None

    def cancel(self) -> None:
        global _pending
        with _lock:
            self.cancelled = True
            if _pending and _pending.trial is self:
                _pending = None

    def retry_reason(self, origin, *, retire: str | None = None) -> str | None:
        """Check before doing any work, then atomically retire against the same evidence."""
        from vibe import tunnel_quality

        global _pending
        with _lock:
            now = time.monotonic()
            pending = _pending if _pending and _pending.trial is self else None
            if (self.returned or self.cancelled or (pending and now < pending.deadline)
                    or _inspecting or _received == self.active or now - self.since < TRIAL_SECONDS
                    or not tunnel_quality.fast_origin(origin, now)):
                return None
            if self.ever_registered:
                # A pre-registration 530 cannot retire a line that has since
                # come up, even on a pinned protocol.
                if not self.gateway_failure:
                    return None
                tick, failed_at, was_registered = self.gateway_failure
                if (not was_registered or origin.window_start != tick or origin.window_end is None
                        or origin.window_end < failed_at or origin.blind_ms >= 350):
                    return None
                reason = 'delivery'
            elif self.unregistered_since is not None and now - self.unregistered_since >= TRIAL_SECONDS:
                reason = 'registration'
            else:
                return None
            if retire is not None:
                if reason != retire:
                    return None
                self.cancelled = True
                if pending:
                    _pending = None
            return reason

    def confirm(self) -> None:
        from vibe import binding_cut, binding_health, remote_access as remote

        global _ordinary_return
        if self.committed:
            return
        recovering = connector_recovery.rescued(self.active)
        if self.active['network_policy'].get('state') == 'unprotected' and not recovering:
            with _lock:
                if self.returned and not self.cancelled:
                    _ordinary_return = self.active, self.url
            return  # A comparison must never create a protected success.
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
                        and policy.owns_active(self.active, recovering=recovering) and not self.cancelled):
                    if recovering:
                        self.committed = connector_recovery.confirm(self.active, config)
                    else:
                        policy.remember_delivery(self.active)
                        self.committed = not policy.needs_delivery(self.active)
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
_ordinary_return: tuple[dict, str] | None = None
_inspecting = 0


def comparison_returned(active: dict, url: str) -> bool:
    with _lock:
        return _ordinary_return == (active, url)


def carrying(active: dict) -> bool:
    receipt = active.get('network_policy')
    if not isinstance(receipt, dict) or receipt.get('state') != 'applied':
        return False
    with _lock:
        return _received == active or bool(_inspecting)


async def observe(scope) -> None:
    """One-way traffic preserves service. It can never grant a permanent receipt."""
    global _inspecting
    if not policy.ENABLED or policy.platform != 'darwin' or policy.delivery_known():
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
        recovering = connector_recovery.rescued(q.trial.active)
        comparing = not recovering and q.trial.active['network_policy'].get('state') == 'unprotected'
        check = asyncio.to_thread(policy.owns_active, q.trial.active, scope=scope, comparing=comparing, recovering=recovering)
        if not await asyncio.wait_for(check, .75):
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

    def __init__(self, attempts: int):
        self.trial: Trial | None = None
        self.attempts = attempts
        self.registered: bool | None = None
        self._seen_registered: dict | None = None

    def arm(self, active: dict, url: str | None, *, registered: bool | None = None) -> Trial | None:
        self.registered = registered
        current = self.trial
        receipt = active.get('network_policy')
        eligible = (policy.ENABLED and url and isinstance(receipt, dict) and (
            (receipt.get('state') == 'applied' and (receipt.get('recheck') or policy.needs_delivery(active)))
            or connector_recovery.rescued(active)
            or (receipt.get('state') == 'unprotected' and receipt.get('comparing') and receipt.get('reason') == 'delivery')))
        if current and eligible and not current.cancelled and current.active == active and current.url == url:
            if current.returned:
                current.confirm()
        else:
            if current:
                current.cancel()
            now = time.monotonic()
            since = receipt.get('launched_at') if eligible else None
            if type(since) not in (int, float) or not 0 < since <= now:
                since = now
            self.trial = Trial(active, url, since) if eligible else None
        if current and current.ever_registered:
            self._seen_registered = current.active
        if self.trial:
            if registered is True or self._seen_registered == active:
                self.trial.ever_registered = True
            if registered is not False:
                self.trial.unregistered_since = None
            elif self.trial.unregistered_since is None:
                self.trial.unregistered_since = time.monotonic()
        return self.trial

    def window(self, session, window_start=None):
        trial = self.trial
        if not trial:
            return session
        with _lock:
            trial.gateway_failure = None
        return _Window(session, trial, window_start, self.registered, self.attempts)


@dataclass
class _Window:
    session: requests.Session
    trial: Trial
    tick: float | None
    registered: bool | None
    remaining: int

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
        verified = failed = False
        try:
            response = self.session.get(url, headers={**headers, CHALLENGE: q.nonce}, timeout=timeout, **kwargs)
            verified = bool(q.reply and response.status_code == 200 and response.headers.get(ANSWER) == q.reply)
            # A busy UI can return 503 or miss the entire public deadline.
            # Neither is evidence that the gateway couldn't reach this UI.
            status = response.status_code
            # A proxy can produce these statuses locally without reaching
            # the edge. Require its response marker too, never log the value.
            failed = (not q.reply and (status in (502, 504) or 520 <= status <= 530)
                      and bool(response.headers.get('CF-Ray', '').strip()))
        finally:
            # A retry cannot pass between accepting an answer and publishing
            # that fact. Discard a previous failure on inconclusive setup.
            with _lock:
                if _pending is q:
                    _pending = None
                    now = time.monotonic()
                    if failed and now < q.deadline:
                        self.remaining -= 1
                        if self.remaining == 0 and self.tick is not None and self.registered is not None:
                            trial.gateway_failure = self.tick, now, self.registered
                    if verified and now < q.deadline:
                        trial.returned = True
        if trial.returned:
            trial.confirm()
        return response
