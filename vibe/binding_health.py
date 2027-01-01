"""Generation-scoped evidence from the scheduled, authenticated revision read.

A rejection prevents new starts. Only repeated explicit withdrawal can stop a
running connector. Neither changes the pairing or the user's access preference.
"""
from __future__ import annotations

from dataclasses import dataclass
import http.client
import json
import math
import secrets
import threading
import time
from urllib.parse import quote, urlsplit

from config import paths
from config.atomic_io import write_atomic
from config.v2_config import V2Config
from vibe.system_secrets import remote_config_lock as config_file_lock, request_credentials
from vibe.account_session_revoke import credential_scope, pairing_epoch, pairing_epoch_for_identity


def _path():
    return paths.get_state_dir() / "remote-binding-rejection.json"


def rejected_at(config: V2Config | None) -> float | None:
    return rejected_at_epoch(*credential_scope(config))


def rejected_at_epoch(epoch: str | None, generation: str | None = None) -> float | None:
    return _rejection(epoch, generation).get('since')


def withdrawn_at_epoch(epoch: str | None, generation: str | None = None) -> float | None:
    return _rejection(epoch, generation).get('withdrawn_at')


def _rejection(epoch: str | None, generation: str | None) -> dict:
    if not epoch:
        return {}
    try:
        record = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if (not isinstance(record, dict) or record.get('epoch') != epoch or record.get('generation') != generation
            or type(record.get('since')) not in (int, float)):
        return {}
    stamp = record.get('withdrawn_at')
    if type(stamp) is not int and not (type(stamp) is float and math.isfinite(stamp)):
        record.pop('withdrawn_at', None)
    return record


def _set(config: V2Config, *, rejected: bool, withdrawn: bool = False) -> None:
    """Pairing writers share this lock. A delayed read cannot affect another generation."""
    epoch, generation = credential_scope(config)
    if not epoch:
        return
    with config_file_lock():
        current = V2Config.load()
        if not current.remote_access.vibe_cloud.enabled or credential_scope(current) != (epoch, generation):
            return
        from vibe import remote_access
        journal, error = remote_access._read_pending_pairing_record()
        if error or (journal and not remote_access._issuer_replay_refused(journal)):
            return  # An exact redeem may already have committed; recovery owns this verdict.
        if rejected:
            record = _rejection(epoch, generation)
            if not record or (withdrawn and 'withdrawn_at' not in record):
                record = record or {"epoch": epoch, "since": time.time()}
                if generation:
                    record['generation'] = generation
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


def _unique_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError('ambiguous_revision')
    return data


def read_revision(config: V2Config) -> dict:
    """The issuer gets its secret only over the validated pairing transport.

    Never treat a response from the proxy handshake, a redirect, a malformed
    reply or an arbitrary error page as evidence about this installation.
    """
    from vibe import remote_access

    creds = request_credentials(config.remote_access.vibe_cloud)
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
            age = response.getheader('Age')
            if age is not None and age.strip() != '0':
                break
            raw = response.read(4097)
            if len(raw) > 4096:
                break
            data = json.loads(raw, object_pairs_hook=_unique_object if response.status == 200 else None)
            if response.status == 401 and data == {"error": "invalid_device_secret"}:
                if (raw == b'{"error":"invalid_device_secret"}'
                        and response.getheader('X-Avibe-Device') == 'withdrawn'
                        and not getattr(response, 'length', None)):
                    raise remote_access._DeviceWithdrawn(401, data)
                raise remote_access.BackendRequestError(401, data)
            if response.status == 200 and isinstance(data, dict) and not getattr(response, 'length', None):
                length = response.getheader('Content-Length')
                if length is not None and (not length.isdecimal() or int(length) != len(raw)):
                    break
                remote_access._normalize_authorization_revision(data.get('authorization_revision'))
                if 'binding_ending' in data:
                    if data['binding_ending'] is not True:
                        break
                    remote_access._normalize_authorization_revision(data.get('hostname_generation'))
                return data
            break
        finally:
            conn.close()
    raise ValueError("revision_unavailable")


def _push_hold(record):
    return record.get('member_push_hold') if isinstance(record, dict) else None


def _stored_hold():
    from vibe import remote_access as remote
    return _push_hold(remote._read_authorization_revision_payload(remote._authorization_revision_state_path()))


def member_push_held(config=None, *, epoch=None) -> bool:
    """The controller cannot see UI memory. Do not trust a cached fresh revision here."""
    hold = _stored_hold()
    if not isinstance(hold, dict) or not hold.get('epoch'):
        return False
    if not epoch:
        epoch = pairing_epoch(config or V2Config.load())
    return not epoch or hold['epoch'] == epoch


def before_question():
    from vibe import binding_cut
    return binding_cut.latest, _stored_hold()


def _written_pairing(config):
    """Cheap change detector only, never evidence that the pairing changed."""
    cloud = config.remote_access.vibe_cloud
    return (cloud.backend_url, cloud.instance_id, cloud.instance_secret_ref, cloud.instance_secret_generation,
            pairing_epoch_for_identity(cloud.backend_url, cloud.instance_id, cloud.instance_secret))


def _current_epoch(current):
    """Under the pairing lock: only a complete, settled binding can give a verdict."""
    from vibe import remote_access as remote, runtime
    from vibe.binding_admission import reset_in_progress

    if (not current.remote_access.vibe_cloud.enabled or current.remote_binding_unreadable
            or runtime.database_migration_in_progress() or reset_in_progress()):
        return None
    journal, error = remote._read_pending_pairing_record()
    if error or (journal and not remote._issuer_replay_refused(journal)):
        return None
    return pairing_epoch(current)


_local_stop: threading.Event | None = None


def _watch_pairing(stop, word, epoch, written, path):
    """The scheduled reader's local half must not wait behind a stalled issuer."""
    from vibe import binding_cut

    while not stop.wait(1) and binding_cut.latest is word:
        try:
            if _written_pairing(V2Config.read_network(path, recover=False)) == written:
                continue  # No custody read, even if its cache has been evicted.
            with config_file_lock(path):
                if binding_cut.latest is not word:
                    return
                current = V2Config.load(path, recover=False)
                observed = _current_epoch(current)
                if not observed:
                    continue
                if observed != epoch:
                    binding_cut.publish(False)  # The old member hold is already inert by epoch.
                    return
                written = _written_pairing(current)  # Same key, now sealed.
        except Exception:
            continue  # An unreadable binding cannot lift a word.


def _publish(current, epoch, ending):
    from vibe import binding_cut

    global _local_stop
    if _local_stop is not None:
        _local_stop.set()
        _local_stop = None
    word = binding_cut.publish(ending)
    if ending:
        _local_stop = threading.Event()
        try:
            threading.Thread(target=_watch_pairing, daemon=True, name='vibe-held-pairing',
                             args=(_local_stop, word, epoch, _written_pairing(current), paths.get_config_path())).start()
        except RuntimeError:
            pass  # Still closed; the ordinary answer can still release it.


def observe_answer(config, before, *, ending: bool) -> None:
    """Apply a validated answer only while this credential still owns the binding.

    The member-only invalidation rides on the watermark, not its revision or
    timestamp: all other users retain their ordinary signed-claim outage policy.
    """
    from vibe import binding_cut, remote_access as remote, runtime

    memory, stored = before
    if not ending and not (stored or (memory and memory.active)):
        return
    # An old word cannot close a new pairing: it is published only under the
    # config lock while the same pairing is still current. Pin both snapshots
    # before locking in case unrelated sealed credentials rotated during a poll.
    with config_file_lock(expected=config):
        current = V2Config.load()
        epoch = _current_epoch(current)
        if not epoch or pairing_epoch(config) != epoch:
            return
        if ending:
            token = secrets.token_hex(16)
            _publish(current, epoch, True)
        elif memory is not binding_cut.latest:
            return  # Another word was heard after this question left.
        path = remote._authorization_revision_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with remote._AUTHORIZATION_REVISION_LOCK, remote._authorization_revision_file_lock(path):
            record = remote._read_authorization_revision_payload(path)
            if ending:
                if not isinstance(record, dict):
                    record = {}
                record['member_push_hold'] = {'epoch': epoch, 'token': token}
                runtime.write_json(path, record)
            elif stored == _push_hold(record):
                if memory and memory.active:
                    _publish(current, epoch, False)
                if isinstance(stored, dict):
                    # A hold for a previous epoch is already inert. Only a
                    # validated answer that saw it before dispatch may remove it.
                    del record['member_push_hold']
                    runtime.write_json(path, record)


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
    generation: str | None = None

    def reset(self) -> None:
        self.epoch, self.generation, self.first, self.next_probe = None, None, None, 0.0
        self.withdrawals, self.withdrawal_seconds, self.last_withdrawal = 0, 0.0, None

    def due(self, config: V2Config, now: float) -> bool:
        scope = credential_scope(config)
        if scope != (self.epoch, self.generation) or not config.remote_access.vibe_cloud.enabled:
            self.reset()
            self.epoch, self.generation = scope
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
        if not self.epoch or credential_scope(config) != (self.epoch, self.generation):
            return False
        confirmed = self._observe_withdrawal(result, now)
        record = _rejection(self.epoch, self.generation)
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
        record = _rejection(self.epoch, self.generation)
        withdrawn_at = record.get('withdrawn_at')
        if withdrawn_at is not None:
            slow = time.time() >= withdrawn_at + 3600
        else:
            slow = bool(record) and not self.withdrawals and time.time() - record['since'] >= 120
        self.next_probe = now + (300 if slow else 15)
        # A deferred stop needs a fresh word, not a second confirmation window.
        return result == 'withdrawn' and withdrawn_at is not None
