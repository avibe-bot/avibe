"""Generation-scoped evidence from the scheduled, authenticated revision read.

A rejection prevents new starts. Only repeated explicit withdrawal can stop a
running connector. Neither changes the pairing or the user's access preference.
"""
from __future__ import annotations

from dataclasses import dataclass
import http.client
import json
import math
import time
from urllib.parse import quote, urlsplit

from config import paths
from config.atomic_io import write_atomic
from config.v2_config import V2Config
from vibe.system_secrets import remote_config_lock as config_file_lock
from vibe.account_session_revoke import pairing_epoch


def _path():
    return paths.get_state_dir() / "remote-binding-rejection.json"


def rejected_at(config: V2Config | None) -> float | None:
    return rejected_at_epoch(pairing_epoch(config))


def rejected_at_epoch(epoch: str | None) -> float | None:
    return _rejection(epoch).get('since')


def withdrawn_at_epoch(epoch: str | None) -> float | None:
    return _rejection(epoch).get('withdrawn_at')


def _rejection(epoch: str | None) -> dict:
    if not epoch:
        return {}
    try:
        record = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(record, dict) or record.get("epoch") != epoch or type(record.get("since")) not in (int, float):
        return {}
    stamp = record.get('withdrawn_at')
    if type(stamp) is not int and not (type(stamp) is float and math.isfinite(stamp)):
        record.pop('withdrawn_at', None)
    return record


def _set(config: V2Config, *, rejected: bool, withdrawn: bool = False) -> None:
    """Pairing writers share this lock. A delayed read cannot affect another generation."""
    expected_epoch = pairing_epoch(config)
    if not expected_epoch:
        return
    with config_file_lock():
        current = V2Config.load()
        epoch = pairing_epoch(current)
        if not current.remote_access.vibe_cloud.enabled or not epoch or epoch != expected_epoch:
            return
        from vibe import remote_access
        journal, error = remote_access._read_pending_pairing_record()
        if error or (journal and not remote_access._issuer_replay_refused(journal)):
            return  # An exact redeem may already have committed; recovery owns this verdict.
        if rejected:
            record = _rejection(epoch)
            if not record or (withdrawn and 'withdrawn_at' not in record):
                record = record or {"epoch": epoch, "since": time.time()}
                if withdrawn:
                    record['withdrawn_at'] = time.time()
                write_atomic(_path(), json.dumps(record))
        else:
            _path().unlink(missing_ok=True)


def connector_start_denial(config: V2Config | None) -> str | None:
    from vibe.binding_admission import reset_in_progress
    if reset_in_progress():
        return 'reset_in_progress'
    return 'binding_rejected' if rejected_at(config) is not None else None


def clear_after_publication() -> None:
    """Called under the same config lock that has just installed a new pairing."""
    _path().unlink(missing_ok=True)


def read_revision(config: V2Config) -> dict:
    """The issuer gets its secret only over the validated pairing transport.

    Never treat a response from the proxy handshake, a redirect, a malformed
    reply or an arbitrary error page as evidence about this installation.
    """
    from vibe import remote_access

    creds = config.remote_access.vibe_cloud.runtime_credentials()
    if not creds:
        raise ValueError("missing_binding")
    base, instance, secret = creds
    target, _ = remote_access._normalize_pairing_backend_url(base)
    if target is None or instance in {".", ".."}:
        raise ValueError("revision_unavailable")
    proxy = remote_access._validated_backend_proxy_url(target.base_url)
    if target.requires_proxy and not proxy:
        raise ValueError("revision_unavailable")
    path = urlsplit(target.base_url).path.rstrip("/") + "/api/v1/instances/" + quote(instance, safe="") + "/authorization-revision"
    for conn in remote_access._validated_backend_connections(target, 8, proxy):
        try:
            try:
                conn.connect()
            except (OSError, http.client.HTTPException):
                continue
            conn.request("GET", path, headers={"Host": target.host_header, "Accept": "application/json",
                         "Cache-Control": "no-cache, no-store", "X-Vibe-Device-Secret": secret})
            response = conn.getresponse()
            if response.status not in (200, 401) or (response.getheader("Content-Type") or "").split(";", 1)[0].strip().lower() != "application/json":
                break
            if (response.getheader("Age") or "0").strip() != "0":
                break
            raw = response.read(4097)
            if len(raw) > 4096:
                break
            data = json.loads(raw)
            if response.status == 401 and data == {"error": "invalid_device_secret"}:
                if (raw == b'{"error":"invalid_device_secret"}'
                        and response.getheader('X-Avibe-Device') == 'withdrawn'
                        and not getattr(response, 'length', None)):
                    raise remote_access._DeviceWithdrawn(401, data)
                raise remote_access.BackendRequestError(401, data)
            if response.status == 200 and isinstance(data, dict):
                remote_access._normalize_authorization_revision(data.get("authorization_revision"))
                return data
            break
        finally:
            conn.close()
    raise ValueError("revision_unavailable")


@dataclass
class RevisionMonitor:
    """One instance per scheduled worker. Restart drops partial evidence, not the verdict."""
    epoch: str | None = None
    first: float | None = None
    next_probe: float = 0.0
    withdrawals: int = 0
    withdrawal_seconds: float = 0.0
    last_withdrawal: float | None = None
    interval_seconds: float = 15

    def reset(self) -> None:
        self.epoch, self.first, self.next_probe = None, None, 0.0
        self.withdrawals, self.withdrawal_seconds, self.last_withdrawal = 0, 0.0, None

    def due(self, config: V2Config, now: float) -> bool:
        epoch = pairing_epoch(config)
        if epoch != self.epoch or not config.remote_access.vibe_cloud.enabled:
            self.reset()
            self.epoch = epoch
        return now >= self.next_probe

    def _observe_withdrawal(self, result: str, now: float) -> bool:
        if result != 'withdrawn':
            self.last_withdrawal = None
            if result != 'unknown':
                self.withdrawals, self.withdrawal_seconds = 0, 0.0
            return False
        # Allow a skipped tick and request latency, but cap the credit for a long sleep.
        if self.last_withdrawal is not None and now > self.last_withdrawal:
            self.withdrawal_seconds += min(now - self.last_withdrawal, 2.5 * self.interval_seconds)
        self.last_withdrawal = now
        self.withdrawals += 1
        return self.withdrawals >= 6 and self.withdrawal_seconds >= 120

    def observe(self, config: V2Config, result: str, now: float) -> bool:
        """Return whether this observation confirms withdrawal of the current pairing."""
        if not self.epoch or pairing_epoch(config) != self.epoch:
            return False
        confirmed = self._observe_withdrawal(result, now)
        record = _rejection(self.epoch)
        if result in ('rejected', 'withdrawn'):
            if self.first is None:
                self.first = now
            if confirmed and 'withdrawn_at' not in record:
                _set(config, rejected=True, withdrawn=True)
            elif now - self.first >= 15 and not record:
                _set(config, rejected=True)
        else:
            self.first = None
            if result == 'accepted' and record:
                _set(config, rejected=False)
        record = _rejection(self.epoch)
        withdrawn_at = record.get('withdrawn_at')
        if withdrawn_at is not None:
            slow = time.time() >= withdrawn_at + 3600
        else:
            slow = bool(record) and not self.withdrawals and time.time() - record['since'] >= 120
        self.next_probe = now + (300 if slow else 15)
        # A deferred stop needs a fresh word, not a second confirmation window.
        return result == 'withdrawn' and withdrawn_at is not None
