"""One tunnel credential handoff per pairing, owned by the UI connector monitor."""
from __future__ import annotations

import asyncio
import base64
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from functools import lru_cache
import hashlib
import hmac
import http.client
import json
import logging
import math
import os
import re
import secrets
import sys
import threading
import time
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4

from config import paths
from config.atomic_io import write_atomic
from config.credential_fields import valid_generation
from config.v2_config import V2Config, try_config_file_lock
from vibe import binding_admission, binding_health, runtime, system_secrets as system
from vibe.account_session_revoke import pairing_epoch

ENABLED = True
_BEFORE = 'open_before_token'
_AFTER = 'open_after_token'
_OPERATION = 'sys.remote.vibe_cloud.default.renewal'
_TOKEN = 'sys.remote.vibe_cloud.default.tunnel_token'
_HASH = 'tunnel_token_sha256'
_CALL_SECONDS = 30
_SEND_MARGIN = 10
_LEASE_SECONDS = 20
_RESTORE_SECONDS = 5
_PROOF_SECONDS = 30
_HOUR = 3600
_DAY = 86400
# Only the monitor adjusts this grace on wake. Other processes have the
# conservative, persisted start time, never a fresh hour at each status read.
_grace = None


class _Retry(Exception):
    """No diagnostic payload: neither peer's input belongs in an error."""


class _Deadline(_Retry):
    pass


def _path():
    return system.remote_key_home() / 'renewal.json'


def _attempt_path():
    # Like the connector lifecycle lock, never unlink this inode, even on reset.
    return paths.get_runtime_dir() / 'remote-access-renewal.lock'


def _lane_path():
    # Separate from attempt ownership: a token request names no survivor.
    return paths.get_runtime_dir() / 'remote-access-renewal-lane.lock'


def lane_busy(*, unknown_is_busy: bool = False) -> bool:
    """Under L, another UI may own a trial or a completion in flight."""
    from storage.lock import probe_lock_holder
    state = probe_lock_holder(_lane_path())
    return state == 'held' or (unknown_is_busy and state == 'unknown')


def retire() -> None:
    """Under the binding writer's existing publication lock, including replay."""
    _path().unlink(missing_ok=True)


@lru_cache(maxsize=4)
def _warn_invalid(path):
    logging.getLogger(__name__).warning('Ignoring invalid tunnel renewal record')


def _timestamp(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _read(epoch):
    if not epoch:
        raise _Retry
    path = _path()
    try:
        doc = json.loads(path.read_bytes())
        if doc['epoch'] != epoch:
            return None
        step = doc['step']
        if not _timestamp(doc['started_at']):
            raise ValueError
        if step['name'] in (_BEFORE, _AFTER):
            operation = doc['operation']
            if operation['domain'] != 'system' or operation['key'] != _OPERATION or len(operation) < 3:
                raise ValueError
            if step['name'] == _AFTER and not (valid_generation(step['generation']) and _timestamp(step['at'])
                    and type(step['misses']) is int and 0 <= step['misses'] <= 3):
                raise ValueError
        elif step['name'] == 'refused':
            if step['reason'] not in ('closed', 'renewed_elsewhere'):
                raise ValueError
        elif step['name'] != 'renewed':
            raise ValueError
        return doc
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        _warn_invalid(path)
        return None


def _step(doc, config):
    if not doc:
        return 'none'
    step = doc['step']
    # The config rename is the commit point. An interrupted publication can
    # leave the intended generation in the journal but not yet in config.
    if step['name'] == _AFTER and step['generation'] != config.remote_access.vibe_cloud.tunnel_token_generation:
        return _BEFORE
    return step['name']


def _write(doc, step, *, terminal=False):
    record = {**doc, 'step': step}
    if terminal:
        record.pop('operation', None)
    write_atomic(_path(), json.dumps(record))
    return record


def status(config) -> dict:
    try:
        doc = _read(pairing_epoch(config)) if _path().is_file() else None
        step = _step(doc, config)
        if step in (_BEFORE, _AFTER) and doc['step'].get('asleep') is True:
            return {'renewal': 'asleep'}
        if step == 'refused' and doc['step'].get('reason') in ('closed', 'renewed_elsewhere'):
            return {'renewal': step, 'renewal_reason': doc['step']['reason']}
        return {'renewal': step}
    except Exception:
        return {'renewal': 'none'}


def reporting(config, current, error=None):
    """Only presentation changes; the monitor always evaluates the original samples."""
    if not config or not _path().is_file():
        return error
    try:
        doc = _read(pairing_epoch(config))
        if not doc or doc['step'].get('asleep') is True:
            return error
        step = _step(doc, config)
        if step not in (_BEFORE, _AFTER) or (step == _AFTER and _matches_stored_token(config)):
            return error
        if _grace and _grace[:2] == (doc['epoch'], doc['started_at']):
            age = time.monotonic() - _grace[2]
        else:
            age = time.time() - doc['started_at']
        if not 0 <= age < _HOUR:
            return error
        quality = current.get('tunnel_quality')
        if quality and quality.get('ha_connections') == 0 and quality.get('state') == 'degraded':
            current['tunnel_quality'] = {**quality, 'state': 'recovering', 'grade': 'unknown'}
        return None if error == 'cloudflared_exited' else error
    except Exception:
        return error


def _courtesy(doc, config):
    if _step(doc, config) != _BEFORE or doc['step'].get('asleep') is True:
        return False
    # Same monotonic clock across local processes. Unlike reporting grace,
    # the courtesy window never restarts on wake or on a new monitor.
    started = doc.get('started_monotonic')
    if _timestamp(started) and (age := time.monotonic() - started) >= 0:
        return age < _HOUR
    return 0 <= time.time() - doc['started_at'] < _HOUR  # legacy record or reboot


def _before_token():
    try:
        if not _path().is_file():
            return False
        config = V2Config.read_network()
        return _courtesy(_read(pairing_epoch(config)), config)
    except Exception:
        return False


def wait_before_restore() -> None:
    """Only the monitor sends. Give its startup replay a head start."""
    if not _path().is_file():
        return

    def wait(end):
        while time.monotonic() < end and _before_token():
            time.sleep(min(0.1, max(0, end - time.monotonic())))
    try:
        _bounded(_RESTORE_SECONDS, wait)
    except _Retry:
        pass  # Even a slow cold-key read cannot hold up the ordinary start.


async def wait_before_update() -> None:
    end = time.monotonic() + 600
    while time.monotonic() < end and await asyncio.to_thread(_before_token):
        await asyncio.sleep(min(5, max(0, end - time.monotonic())))


def _awake_time():
    if sys.platform != 'win32':
        return time.monotonic()
    # Unlike the Windows performance counter, this excludes sleep and hibernation.
    import ctypes
    ticks = ctypes.c_ulonglong()
    if not ctypes.windll.kernel32.QueryUnbiasedInterruptTime(ctypes.byref(ticks)):
        raise _Retry
    return ticks.value / 10_000_000


def _confirmed():
    from vibe import upgrade

    pid = runtime.service_lock_holder_pid()
    if not pid or not runtime.service_instance_started(pid):
        return False
    record = runtime.read_service_instance_lock_record() or {}
    return (record.get('pid') == pid and record.get('start_token')
            and record['start_token'] == runtime.process_start_token(pid)
            and runtime.service_restart_confirmed(pid) and not upgrade._active_install())


def _sealed(config):
    cloud = config.remote_access.vibe_cloud
    return (system.REMOTE_ACCESS_SEALING_ENABLED and config.remote_access.provider == 'vibe_cloud' and cloud.enabled
            and all(not getattr(cloud, item.field) and getattr(cloud, item.field + '_ref') == item.key
                    and valid_generation(getattr(cloud, item.field + '_generation')) for item in system.REMOTE_FIELDS))


def _opened(envelope):
    from vibe import api
    return api.avault_system_unseal(_OPERATION, envelope, home=system.remote_key_home())


def _checked(value):
    from vibe import api
    envelope = api.avault_system_seal(_OPERATION, value, home=system.remote_key_home())
    if not hmac.compare_digest(value, _opened(envelope)):
        raise _Retry
    return envelope


def _id(doc):
    epoch, _, operation = _opened(doc['operation']).partition(b':')
    if epoch != doc['epoch'].encode() or not re.fullmatch(rb'[\w-]{43}', operation):
        raise _Retry
    return operation.decode('ascii')


def _token_hash(config):
    return hashlib.sha256(system.require_remote_access(config).tunnel_token.encode()).hexdigest()


def _request():
    from vibe import remote_access as remote
    stat = remote._connector_requested_path().stat()
    return stat.st_ino, stat.st_mtime_ns


def _eligible(config):
    from vibe import remote_access as remote
    return (_sealed(config) and remote.connector_requested() and not binding_health.connector_start_denial(config)
            and not os.path.lexists(remote._pending_pairing_path()) and not runtime.database_migration_in_progress())


@contextmanager
def _admit(config, epoch, doc, request, *, window=None):
    """Admission precedes L. Neither is retained across a wait for the peer."""
    from vibe import remote_access as remote
    end, stop = window or (0, None)
    with ExitStack() as locks:
        while True:
            if window and (stop.is_set() or time.monotonic() >= end):
                raise _Retry
            locks.enter_context(binding_admission.admitted('credential_migration'))
            try:
                locks.enter_context(remote._connector_lifecycle(timeout=0, required=True))
                break
            except remote._ConnectorLifecycleBusy:
                locks.close()  # Let pairing in while restore reads intent under L.
                if not window or stop.wait(min(.1, end - time.monotonic())):
                    raise
        live = V2Config.load()
        if (live.remote_access.vibe_cloud != config.remote_access.vibe_cloud or not _eligible(live)
                or pairing_epoch(live) != epoch or _request() != request or _read(epoch) != doc):
            raise _Retry
        yield


@contextmanager
def _lane(config, doc, request):
    from storage.lock import MigrationFileLock
    from vibe import remote_access as remote
    thread = threading.current_thread()
    with MigrationFileLock(_lane_path(), timeout_seconds=0):
        with _admit(config, doc['epoch'], doc, request):
            if not remote._retire_damaged_speed_owner(config):
                raise _Retry
            remote._preempt_speed()
            if remote._reserve_recovery(thread, manual=False, emergency=True, now=time.time(), renewal=True):
                raise _Retry
        try:
            yield
        finally:
            with remote._RECOVERY_LOCK:
                if remote._RECOVERY_THREAD is thread:
                    remote._RECOVERY_THREAD = None


def _begin(config, epoch, request):
    from vibe import remote_access as remote
    with _admit(config, epoch, None, request):
        if not _confirmed():
            raise _Retry
    resolved, custody = system.resolve_remote_access(config, bypass_agent=True)
    if custody.error or not all(getattr(resolved, item.field) for item in system.REMOTE_FIELDS):
        raise _Retry
    _checked(secrets.token_bytes(32))
    sealed = _checked(f'{epoch}:{secrets.token_urlsafe(32)}'.encode())
    # Until a validated connection is ready, even a very long outage leaves
    # no journal. The dispatch admission publishes the ID before sending.
    return {'epoch': epoch, 'operation': sealed, 'step': {'name': _BEFORE}}


def _commit(config, doc, request, token, *, window=None):
    from vibe import remote_access as remote
    store = system.SystemSecretStore(allow_remote_access_sealing=True)
    prepared = store.prepare({_TOKEN: token})
    value = prepared[_TOKEN]
    if not value:
        raise _Retry
    prepared[_TOKEN] = value = replace(value, masked='****')
    if (remote._state_connector('draining') or {}).get('speed_drain') or (remote._pending_tail_rollback() or {}).get('speed_trial'):
        with _admit(config, doc['epoch'], doc, request, window=window):
            remote._preempt_speed()
    with _admit(config, doc['epoch'], doc, request, window=window), remote._RECOVERY_LOCK:
        from vibe.connection_settings import journal
        if not remote._retire_damaged_speed_owner(config) or remote._connector_lane_reserved_locked() or journal.owns_connector_lane():
            raise _Retry
        with try_config_file_lock():
            live = V2Config.load(recover=False)
            if (live.remote_access.vibe_cloud != config.remote_access.vibe_cloud
                    or pairing_epoch(live) != doc['epoch'] or _read(doc['epoch']) != doc):
                raise _Retry
            with store.publishing(live, live, prepared):
                # prepare opened this exact envelope. No avault IPC under the config lock.
                saved = json.loads(store.path(_TOKEN, value.generation).read_bytes())
                if saved['envelope'] != value.envelope or saved['generation'] != value.generation or saved['key'] != _TOKEN:
                    raise _Retry
                _write(doc, {'name': _AFTER, 'generation': value.generation, 'at': time.time(), 'misses': 0})
                live.save()


def _validated_token(raw, previous):
    from vibe import remote_access as remote

    def decode(value):
        if not isinstance(value, str) or len(value) > 8192:
            raise ValueError
        data = json.loads(base64.b64decode(value, validate=True), object_pairs_hook=remote._unique_pairing_object)
        if (not isinstance(data, dict) or data.keys() != {'a', 't', 's'}
                or not all(isinstance(v, str) and v for v in data.values())):
            raise ValueError
        secret = base64.b64decode(data['s'], validate=True)
        if len(secret) != 32:
            raise ValueError
        return (data['a'], data['t']), secret

    try:
        old, before = decode(previous)
        new, after = decode(raw)
        return old == new and not hmac.compare_digest(before, after)
    except (ValueError, TypeError, RecursionError):
        return False


def _exchange(config, operation, survivor, end, check, *, replay=False):
    """One POST on the validated issuer connection. No redirects or reflected errors."""
    from vibe import remote_access as remote
    cloud = system.require_remote_access(config)
    base, instance, secret = system.request_credentials(cloud)
    target, _ = remote._normalize_pairing_backend_url(base)
    if not target or instance in ('.', '..'):
        raise _Retry
    proxy = remote._validated_backend_proxy_url(target.base_url)
    if target.requires_proxy and not proxy:
        raise _Retry
    path = urlsplit(target.base_url).path.rstrip('/') + '/api/v1/instances/' + quote(instance, safe='') + '/tunnel-token/renew'
    body = {'step': 'renew', 'operation_id': operation}
    if survivor:
        body.update(step='done', connector_id=survivor)
    body = json.dumps(body).encode()
    headers = {'Host': target.host_header, 'Content-Type': 'application/json', 'Cache-Control': 'no-store',
               'X-Vibe-Device-Secret': secret}
    for conn in remote._validated_backend_connections(target, min(8, max(.1, end - time.monotonic())), proxy):
        try:
            if time.monotonic() >= end:
                raise _Retry
            try:
                conn.connect()
            except (OSError, http.client.HTTPException):
                continue
            # A slow DNS lookup or handshake can span Stop, a pairing, or
            # replacement of the named survivor. Recheck before sending bytes.
            check(end)
            remaining = end - time.monotonic()
            if remaining <= 0 or ((survivor or not replay) and remaining < _SEND_MARGIN):
                if survivor:
                    raise _Retry
                return 'unsent', None
            conn.request('POST', path, body=body, headers=headers)
            response = conn.getresponse()
            if response.status == 404:
                return 'disabled', None
            try:
                return _answer(response, cloud, survivor)
            except Exception:
                # A non-404 answer wakes a dormant operation, even when its
                # body is unusable. No answer at all must not wake it.
                return 'retry', None
        finally:
            conn.close()
    raise _Retry


def _answer(response, cloud, survivor):
    from vibe import remote_access as remote
    if ((response.getheader('Content-Type') or '').split(';')[0].strip().lower() != 'application/json'
            or (response.getheader('Age') or '0').strip() != '0'):
        raise _Retry
    raw = response.read(9217)
    if len(raw) > 9216 or response.length:
        raise _Retry
    data = json.loads(raw, object_pairs_hook=remote._unique_pairing_object)
    if not isinstance(data, dict) or len(data) != 1:
        raise _Retry
    if response.status == 409 and data.get('error') in ('renewal_closed', 'renewed_elsewhere'):
        return data['error'], None
    if response.status == 401 and data.get('error') == 'invalid_device_secret':
        return 'slow', None
    if response.status == 200:
        if survivor and type(data.get('finished')) is bool:
            return ('finished' if data['finished'] else 'waiting'), None
        if not survivor and _validated_token(data.get('tunnel_token'), cloud.tunnel_token):
            return 'token', data['tunnel_token']
    raise _Retry


def _bounded(seconds, work, *, lease=0):
    # DNS and response streaming need a wall limit in addition to socket
    # timeouts. Only the caller can publish; a late result has no effect.
    end = time.monotonic() + seconds
    result = []

    def run():
        try:
            result.append(work(end))
        except Exception:
            pass  # No transport exceptions (including response bytes) escape.
    worker = threading.Thread(target=run, daemon=True, name='tunnel-renewal-io')
    worker.start()
    worker.join(max(0, end - time.monotonic()))
    if worker.is_alive() or time.monotonic() > end:
        # A sent completion can still affect the named survivor. Keep the
        # lane until the worker exits, at most one issuer lease beyond end.
        if lease:
            worker.join(max(0, end + lease - time.monotonic()))
        raise _Deadline
    if not result:
        raise _Retry
    return result[0]


def _metrics(record, path, *, process=None):
    """Read the recorded process's own loopback listener, never a proxy or redirect."""
    import psutil
    from vibe import remote_access as remote
    pid, url = record['pid'], record['metrics_url']
    port = urlsplit(url).port
    if not port or url != f'http://127.0.0.1:{port}' or not remote._is_cloudflared_pid(pid):
        raise _Retry
    if not any(c.status == psutil.CONN_LISTEN and c.laddr == ('127.0.0.1', port)
               for c in (process or psutil.Process(pid)).net_connections(kind='tcp')):
        raise _Retry
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=.5)
    try:
        conn.request('GET', path)
        response = conn.getresponse()
        if response.status not in ((200, 503) if path == '/ready' else (200,)):
            raise _Retry
        body = response.read(1024 * 1024 + 1)
        if len(body) > 1024 * 1024 or response.length:
            raise _Retry
        return body
    finally:
        conn.close()


def idle_connector(record, process):
    """Only cloudflared's single unlabelled gauge can attest to an idle replica.

    ProxyHTTP defers its decrement until the proxy returns, including for
    upgraded connections. Byte counters cannot distinguish quiet from closed.
    """
    name = b'cloudflared_tunnel_concurrent_requests_per_tunnel'
    started = time.monotonic()
    body = _metrics(record, '/metrics', process=process)
    readings = [line for line in body.splitlines() if line.lstrip().startswith(name)]
    # The socket timeout limits each read, not the age of the whole sample.
    return readings == [name + b' 0'] and time.monotonic() - started < 0.5


def _ready(record, minimum=1):
    body = json.loads(_metrics(record, '/ready'))
    if body.get('status') != 200 or type(body.get('readyConnections')) is not int or body['readyConnections'] < minimum:
        raise _Retry
    return str(UUID(body['connectorId']))


def _serving(record):
    if not record:
        return False
    body = json.loads(_metrics(record, '/ready'))
    lines = body.get('readyConnections')
    if type(lines) is not int or lines < 0 or body.get('status') not in (200, 503):
        raise _Retry
    return lines > 0


def _down(active):
    from vibe import remote_access as remote
    try:
        return not _serving(active)
    except Exception:
        # No metrics is not proof of an outage. An exited process is.
        return remote._cloudflared_pid_state(active['pid']) in ('dead', 'other')


def _count(record):
    match = re.search(rb'^cloudflared_tunnel_total_requests ([^\s]+)\s*$', _metrics(record, '/metrics'), re.M)
    if not match or not math.isfinite(value := float(match[1])) or value < 0:
        raise _Retry
    return value


def _prove(config, active, record, end):
    from vibe import remote_access as remote
    url = remote._public_health_url(config)
    if not url:
        raise _Retry
    baseline = _count(record)
    with remote._public_probe_session() as client:
        for _ in range(30):
            if time.monotonic() >= end or not remote.connector_requested() or remote._state_connector('candidate') != record:
                raise _Retry
            try:
                with client.get(url, allow_redirects=False, timeout=.5, stream=True):
                    pass
            except Exception:
                pass  # A visitor's request also counts, even if our own probe failed.
            if _count(record) > baseline:
                return True
            if _down(active):
                break  # Recheck under L before relaxing the promotion gate.
    return False


def candidate_hash(config, *, renewal: bool) -> str:
    """Under L, fence a queued start that captured the previous generation."""
    from vibe import remote_access as remote
    live = V2Config.load()
    if live.remote_access.vibe_cloud.tunnel_token_generation != config.remote_access.vibe_cloud.tunnel_token_generation:
        raise RuntimeError('remote_access_settings_changed')
    if not renewal and lane_busy():
        raise RuntimeError('remote_access_busy')
    digest = _token_hash(config)
    if not renewal and (remote._read_state() or {}).get(_HASH) != digest:
        try:
            doc = _read(pairing_epoch(live)) if _path().is_file() else None
        except OSError:
            return digest  # The optional journal cannot block use of the stored generation.
        if _step(doc, live) == _AFTER and 0 <= time.time() - doc['step']['at'] < _HOUR:
            raise RuntimeError('remote_access_busy')
    return digest


def promoted(state, signature=None) -> None:
    """Carry the actual candidate hash through ordinary, rollback and orphan promotion."""
    active, draining = state.get('active'), state.get('draining')
    previous = state.get(_HASH)
    if signature is not None:
        state.update(signature)
    if isinstance(active, dict) and active.get(_HASH):
        if isinstance(draining, dict) and previous:
            draining[_HASH] = previous
        state[_HASH] = active[_HASH]


def keep_running(config, signature, desired, *, explicit: bool) -> bool:
    from vibe import remote_access as remote
    if (not signature or signature.get(_HASH) == desired.get(_HASH)
            or {**signature, _HASH: desired.get(_HASH)} != desired):
        return False
    try:
        epoch = pairing_epoch(config)
        if not epoch or _step(_read(epoch), config) != _AFTER:
            return False
    except OSError:
        pass  # A journal read failure says nothing about the running line.
    try:
        return _serving(remote._state_connector('active'))
    except Exception:
        return not explicit  # A person can retry; automatic restore preserves an uncertain line.


def _reachable(config):
    from vibe import remote_access as remote
    return remote._tcp_tunnel_reachable(remote._bounded_tunnel_addresses(), bind_address=remote._configured_edge_bind_address(config))


def _trial(config, active, record):
    """Protect a serving line. If it breaks mid-trial, the first registration wins."""
    from vibe import remote_access as remote
    end = time.monotonic() + remote.RECOVERY_READY_TIMEOUT_SECONDS
    while time.monotonic() < end:
        # One unreadable look is not evidence of a lost child; _ready() keeps asking.
        state, slot = remote._cloudflared_pid_state(record['pid']), remote._state_connector('candidate')
        if state in ('dead', 'other') or slot != record:
            logging.getLogger(__name__).info('Tunnel renewal trial ended early: process=%s slot=%s',
                                             state, 'same' if slot == record else 'changed' if slot else 'missing')
            raise _Retry
        lost = _down(active)
        try:
            survivor = _ready(record, 1 if lost else 4)
        except Exception:
            time.sleep(min(.25, max(0, end - time.monotonic())))
            continue
        if lost:
            return survivor, False
        try:
            return survivor, _bounded(_PROOF_SECONDS, lambda limit: _prove(config, active, record, limit))
        except _Deadline:
            return survivor, False
    return None, False


def _candidate(config, doc, request, active):
    from vibe import remote_access as remote
    try:
        up = _serving(active)
    except Exception:
        up = False
    if not up and not _reachable(config):
        raise _Retry
    binary = remote._resolve_binary(config)
    if not binary:
        raise _Retry
    signature = remote._runtime_signature(config, binary)
    with _lane(config, doc, request):
        pid = None
        try:
            with _admit(config, doc['epoch'], doc, request):
                from vibe.connection_settings import journal
                # Another process can publish a slot between reservation and L.
                with remote._RECOVERY_LOCK:
                    if (remote._connector_lane_reserved_locked(owner=threading.current_thread())
                            or journal.owns_connector_lane()):
                        raise _Retry
                with remote._CONNECTOR_LOCK:
                    if remote._state_connector('active') != active:
                        raise _Retry
                    try:
                        pid, url = remote._start_candidate_connector(config, binary, remote._initial_connector_protocol(config), renewal=True)
                    except Exception:
                        # Only our spawn could have published a PID in the empty lane under L.
                        orphan = remote._read_pid_file(remote._candidate_pid_path())
                        if orphan and orphan != remote._read_pid():
                            remote._discard_candidate_connector(orphan)
                        raise
                    record = remote._state_connector('candidate')
            survivor, proved = _trial(config, active, record)
            with _admit(config, doc['epoch'], doc, request), remote._CONNECTOR_LOCK:
                if remote._state_connector('active') != active or remote._state_connector('candidate') != record:
                    raise _Retry
                lost = _down(active)
                if not lost and not proved:
                    _write(doc, {**doc['step'], 'misses': doc['step']['misses'] + 1})
                    raise _Retry
                current = _ready(record, 1 if lost else 4)
                if survivor is not None and current != survivor:
                    raise _Retry
                try:
                    old = remote._promote_candidate_connector(pid, runtime_signature=signature, registered_only=lost)
                except OSError:
                    # State is published before the two PID files. Finish just
                    # that bookkeeping if the state swap already succeeded.
                    if remote._state_connector('active') == record and remote._read_pid_file(remote._candidate_pid_path()) == pid:
                        write_atomic(remote._pid_path(), str(pid))
                        remote._candidate_pid_path().unlink(missing_ok=True)
                    raise
                pid = None
            remote._drain_tracked_connector(old)
        finally:
            if pid is not None:
                remote._discard_candidate_connector(pid, expected_url=url)


def _sole_start(config, doc, request, active):
    from vibe import remote_access as remote
    if not _reachable(config):
        raise _Retry
    with _lane(config, doc, request), _admit(config, doc['epoch'], doc, request):
        if remote._state_connector('active') == active and json.loads(_metrics(active, '/ready')).get('readyConnections') == 0:
            remote._start(config, record_request=False)


def _matches_stored_token(config):
    from vibe import remote_access as remote
    return (remote._read_state() or {}).get(_HASH) == _token_hash(config)


class Monitor:
    """One worker per monitor, not per tick. The usual sampling loop never waits on DNS."""

    def __init__(self):
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.worker = None
        self.epoch = self.down = self.binding = None
        self.outage = None
        self.question_due = 0
        self.attempt = self.due = self.last_tick = 0
        self.awake_from = None
        self.first = True
        self.waking = False

    def close(self) -> None:
        self.stop.set()
        self.wake.set()

    def tick(self, config, active, sample) -> None:
        try:
            self._observe(config, active, sample)
        except Exception:
            # Optional custody or scheduling trouble cannot end the quality monitor.
            return

    def _observe(self, config, active, sample):
        from vibe.connection_settings import suspend_elapsed
        if not system.REMOTE_ACCESS_SEALING_ENABLED or os.getenv('AVIBE_REMOTE_RENEWAL', '').lower() == 'off':
            self.outage = None
            return
        now = suspend_elapsed()
        binding = config.remote_access.vibe_cloud.instance_secret_generation if config else None
        if self.last_tick and now - self.last_tick > 45 and self.due - time.monotonic() <= 600 and _path().is_file():
            self.attempt = self.due = 0
            self.waking = True
            self.wake.set()
        self.last_tick = now
        if binding != self.binding:
            self.binding = binding
            self.due = 0
            self.outage = None
            self.wake.set()
        self.down = active if sample and sample.registered_connections == 0 else None
        if not config or not _sealed(config):
            self.outage = None
            return
        target, args = self._run, ()
        if not (sample and sample.ready) and not _path().is_file():
            # Only observed zero registrations count. Never infer an outage from missing metrics.
            if not self.down:
                self.outage = None
                return
            try:
                request = _request()
            except OSError:
                self.outage = None
                return
            awake = _awake_time()
            if not self.outage or self.outage[0] != request:
                self.outage = request, awake
            if awake - self.outage[1] < 180 or awake < self.question_due:
                return
            target, args = self._question, (config, self.outage)
        else:
            self.outage = None
            if time.monotonic() < self.due:
                return
        if self.worker and self.worker.is_alive():
            return
        self.worker = threading.Thread(target=target, args=args, name='tunnel-renewal', daemon=True)
        self.worker.start()

    def _question(self, config, outage):
        """A fresh done cannot start or complete an operation. Only a different operation is evidence."""
        from vibe import remote_access as remote

        def check(_end=None, *, record=False):
            with _admit(config, epoch, None, outage[0]):
                active = remote._state_connector('active')
                if (self.stop.is_set() or self.outage != outage or os.path.lexists(_path()) or not _confirmed()
                        or os.getenv('AVIBE_REMOTE_RENEWAL', '').lower() == 'off' or not active or _serving(active)):
                    raise _Retry
                if record:
                    _write({'epoch': epoch, 'started_at': time.time()},
                           {'name': 'refused', 'reason': 'renewed_elsewhere'}, terminal=True)

        try:
            epoch = pairing_epoch(config)
            check()
            self.question_due = _awake_time() + _HOUR
            answer, _ = _bounded(_CALL_SECONDS, lambda end: _exchange(
                config, secrets.token_urlsafe(32), str(uuid4()), end, check))
            if answer == 'renewed_elsewhere':
                check(record=True)
        except Exception:
            pass  # No retry worker, operation or local verdict on uncertainty.

    def _run(self):
        global _grace
        while not self.stop.is_set():
            self.wake.clear()
            try:
                config = V2Config.load()
                if not _eligible(config) or os.getenv('AVIBE_REMOTE_RENEWAL', '').lower() == 'off':
                    return
                epoch = pairing_epoch(config)
                if self.epoch != epoch:
                    self.epoch, self.due, self.attempt, self.first = epoch, 0, 0, True
                    self.awake_from = None
                doc = _read(epoch)
                if not doc and self.down:
                    return  # A serving line went down between attempts. Let the monitor time the outage.
                if _step(doc, config) in ('renewed', 'refused'):
                    self.due = time.monotonic() + _DAY
                    return
                if self.waking and doc:
                    self.awake_from = time.monotonic()
                    _grace = epoch, doc['started_at'], self.awake_from
                    from vibe import remote_access as remote
                    try:
                        online = _serving(remote._state_connector('active'))
                    except Exception:
                        online = False
                    if not online and not _reachable(config):
                        raise _Retry
                    self.attempt = 0
                self.waking = False
                if self.awake_from is None or (not doc and not self.attempt):
                    elapsed = max(0, time.time() - doc['started_at']) if doc else 0
                    self.awake_from = time.monotonic() - elapsed
                if doc:
                    _grace = epoch, doc['started_at'], self.awake_from
                delay = self._advance(config, epoch, doc)
                self.attempt = 0
            except Exception:
                delay = self._backoff()
            self.due = time.monotonic() + delay
            if delay >= _DAY or self.stop.is_set():
                return
            self.wake.wait(delay)

    def _backoff(self):
        self.attempt += 1
        if self.awake_from is not None and time.monotonic() - self.awake_from >= _HOUR:
            return 600
        return min(60, 5 * 2 ** min(4, self.attempt - 1))

    def _advance(self, config, epoch, doc):
        # UI processes overlap at restart. Own one attempt, never the backoff.
        from storage.lock import MigrationFileLock
        with MigrationFileLock(_attempt_path(), timeout_seconds=0):
            return self._attempt(config, epoch, doc)

    def _attempt(self, config, epoch, doc):
        from vibe import remote_access as remote
        request = _request()
        new = doc is None
        if new:
            doc = _begin(config, epoch, request)
        after = _step(doc, config) == _AFTER
        active = remote._state_connector('active')
        if after and not _matches_stored_token(config):
            if not active or not remote._is_cloudflared_pid(active['pid']):
                return 15  # The ordinary monitor owns exited connectors.
            if doc['step']['misses'] >= 3:
                if active == self.down:
                    _sole_start(config, doc, request, active)
                return 15
            _candidate(config, doc, request, active)
            return 0
        if not active and after:
            raise _Retry
        survivor = _ready(active) if after else None
        operation = _id(doc)
        replay = self.first and not new and _courtesy(doc, config)
        self.first = False
        window = None

        def check(end):
            nonlocal doc, window
            window = (end, self.stop) if replay else None
            with _admit(config, epoch, None if new else doc, request, window=window):
                if self.stop.is_set() or (after and (remote._state_connector('active') != active or _ready(active) != survivor)):
                    raise _Retry
                if new:
                    if not _confirmed() or not _matches_stored_token(config) or not _serving(remote._state_connector('active')):
                        raise _Retry
                    if end - time.monotonic() < _SEND_MARGIN:
                        raise _Retry
                    doc = _write({**doc, 'started_at': time.time(), 'started_monotonic': time.monotonic()}, doc['step'])
                    if end - time.monotonic() < _SEND_MARGIN:
                        retire()
                        raise _Retry

        # Recovery may replace the old connector while renew waits. Publication
        # rechecks the lane. Only done needs its named survivor to stay put.
        with _lane(config, doc, request) if after else nullcontext():
            # Startup replay is only a five-second head start for renew, never done.
            answer, token = _bounded(
                _RESTORE_SECONDS if replay else _CALL_SECONDS,
                lambda end: _exchange(config, operation, survivor, end, check, replay=replay),
                lease=0 if replay else _LEASE_SECONDS,
            )
        if answer == 'unsent':
            if new:
                with _admit(config, epoch, doc, request):
                    retire()
            raise _Retry
        if self.stop.is_set():
            raise _Retry
        if answer == 'disabled' or doc['step'].get('asleep') is True:
            with _admit(config, epoch, doc, request):
                if answer == 'disabled':
                    if new:
                        retire()
                        return _DAY
                    if not doc['step'].get('asleep'):
                        _write(doc, {**doc['step'], 'asleep': True})
                    return 600
                doc = _write(doc, {k: v for k, v in doc['step'].items() if k != 'asleep'})
        if answer == 'retry':
            raise _Retry
        if answer == 'token':
            _commit(config, doc, request, token, window=window)
            return 0
        if answer == 'slow':
            return 600
        if answer == 'waiting':
            return 60
        with _admit(config, epoch, doc, request):
            if after and remote._state_connector('active') != active:
                raise _Retry
            if answer == 'finished' or (after and answer == 'renewal_closed'):
                step = {'name': 'renewed'}
            else:
                step = {'name': 'refused', 'reason': 'renewed_elsewhere' if answer == 'renewed_elsewhere' else 'closed'}
            _write(doc, step, terminal=True)
        return 15
