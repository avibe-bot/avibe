"""One ordinary startup for comparison, never a second concurrent route."""
from __future__ import annotations

import json
import os
import re
import threading
import time
from urllib.parse import urlsplit

import psutil

from config import paths
from vibe import connector_policy as policy, runtime


_REASONS = ('launcher', 'early_exit', 'registration', 'delivery')
_CONFIG_GRACE = 5
_POLL = .2


def _boot() -> str | None:
    # A wall-clock boot timestamp can change while this computer is running.
    import ctypes
    try:
        value = ctypes.create_string_buffer(64)
        length = ctypes.c_size_t(len(value))
        if not ctypes.CDLL(None).sysctlbyname(b'kern.bootsessionuuid', value, ctypes.byref(length), None, 0):
            from uuid import UUID
            return str(UUID(value.value.decode('ascii')))
    except (AttributeError, OSError, ValueError):
        pass
    return None


def _claim_path():
    return paths.get_runtime_dir() / 'connector-comparison.json'


def available(binary: str, *, reserve: bool = False) -> bool:
    """Under lifecycle exclusion. Claim before retiring or publishing a launch."""
    if not policy.first_use() or policy.tried_unreachable(binary):
        return False
    boot = _boot()
    if not boot:
        return False
    path = _claim_path()
    try:
        try:
            previous = json.loads(path.read_bytes())
        except FileNotFoundError:
            pass
        else:
            if (not isinstance(previous, dict) or not isinstance(previous.get('boot'), str)
                    or not previous['boot'] or previous['boot'] == boot):
                return False
        if reserve:
            claim = {'boot': boot}
            runtime.write_json(path, claim)
            return runtime.read_json(path) == claim
        return True
    except (OSError, ValueError, RecursionError):
        return False


def pending(active: dict) -> bool:
    receipt = active.get('network_policy') if isinstance(active, dict) else None
    return (isinstance(receipt, dict) and receipt.get('state') == 'unprotected'
            and receipt.get('reason') in _REASONS and 'comparing' in receipt)


def owner() -> list:
    pid = os.getpid()
    start = runtime.process_start_token(pid)
    if not start:
        raise policy.HandoverFailed()
    return [pid, start]


def origin_matches(active: dict, expected: str, public_url: str) -> bool | None:
    """None means the documented pre-configuration state, never a match."""
    from vibe import tunnel_renewal

    data = json.loads(tunnel_renewal._metrics(active, '/config'))
    if not isinstance(data, dict) or type(data.get('version')) is not int:
        return False
    if data['version'] == -1:
        return None
    config = data.get('config')
    if data['version'] < 0 or not isinstance(config, dict) or not isinstance(config.get('ingress'), list):
        return False
    hostname = urlsplit(public_url).hostname
    found = False
    for rule in config['ingress']:
        if not isinstance(rule, dict) or not isinstance(service := rule.get('service'), str):
            return False
        if service != expected and not re.fullmatch(r'http_status:[1-5][0-9]{2}', service):
            return False
        if hostname and rule.get('hostname') == hostname:
            if service != expected:
                return False
            found = True
    return found


def matching_process(active: dict) -> psutil.Process | None:
    """Works before a listener exists. Never infer identity from a marker alone."""
    from vibe import remote_access as remote

    pid = active['pid']
    receipt = active['network_policy']
    start = receipt['start']
    if (type(pid) is not int or pid <= 0 or not isinstance(start, str) or not start
            or not policy.managed_binary(receipt['binary']) or remote._read_pid() != pid
            or remote._state_connector('active') != active or runtime.process_start_token(pid) != start):
        return None
    process = psutil.Process(pid)
    if (policy._matches(process, remote._connector_command(receipt['binary'], active['metrics_url']))
            and runtime.process_start_token(pid) == start):
        return process
    return None


def _commit(active: dict, expected: str, url: str, deadline: float) -> bool:
    from vibe import binding_cut, binding_health, remote_access as remote, tunnel_renewal

    receipt = active['network_policy']
    binary = receipt['binary']
    # Do not carry a successful read across a wait for lifecycle exclusion.
    # Only the connector's own loopback listener is queried here.
    if (time.monotonic() >= deadline or not policy.owns_active(active, comparing=True)
            or not origin_matches(active, expected, url) or not tunnel_renewal._serving(active)):
        return False
    config = remote.V2Config.load()
    if (not remote.connector_requested() or binding_cut.held() or binding_health.connector_start_denial(config)
            or not config.remote_access.vibe_cloud.enabled or not policy.first_use()
            or remote._resolve_binary(config) != binary or remote._public_health_url(config) != url
            or remote.origin_service_for_pairing(config) != expected
            or remote._running_signature(active['pid']) != remote._runtime_signature(config, binary)
            or not policy.owns_active(active, comparing=True) or time.monotonic() >= deadline):
        return False
    confirmed = dict(receipt, reason='tried_unreachable')
    del confirmed['comparing']
    winner = {**active, 'network_policy': confirmed}
    remote._replace_state_connector('active', winner)
    # The launch stands on its own evidence. If saving the optional exception
    # fails, the next start is protected. Never cache an interrupted decision.
    if remote._state_connector('active') == winner:
        policy.remember_unreachable(binary, time.time())
        if policy.tried_unreachable(binary):
            _claim_path().unlink(missing_ok=True)
    return True


def _withdraw(active: dict, *, restart: bool) -> None:
    from vibe import remote_access as remote

    pid = active['pid']
    if type(pid) is not int or pid <= 0 or remote._state_connector('active') != active:
        return
    if remote._cloudflared_pid_state(pid) not in ('dead', 'other'):
        process = matching_process(active)
        if process is None or not runtime.stop_pid(pid, timeout=8, process=process):
            return
    if remote._cloudflared_pid_state(pid) not in ('dead', 'other'):
        return
    # A crash between the two unlinks can leave only the dead slot. A
    # malformed marker is not evidence that the marker has gone away.
    try:
        if int(remote._pid_path().read_text(encoding='utf-8')) != pid:
            return
    except FileNotFoundError:
        pass
    # Keep any unrelated retirement records for the normal reconciler.
    state = remote._read_state_file()
    if state.get('pid') != pid or state.get('active') != active:
        return
    if any(state.get(k) is not None for k in ('candidate', 'draining', 'pending_tail_rollback')):
        remote._replace_state_connector('active', None)
        remote._pid_path().unlink(missing_ok=True)
        return
    remote._pid_path().unlink(missing_ok=True)
    remote._state_path().unlink()
    if restart:
        from vibe import binding_cut
        if not binding_cut.held() and remote._exited_connector_requested(remote.V2Config.load()):
            remote._start(None, record_request=False)


def _check(active: dict, expected: str, url: str) -> float | None:
    """Return the still-live deadline, not a transferable success."""
    from vibe import connector_delivery as delivery, tunnel_renewal

    receipt = active['network_policy']
    end = receipt['launched_at'] + delivery.TRIAL_SECONDS
    config_due = None
    configured = False
    while (tick := time.monotonic()) < end:
        if matching_process(active) is None or not policy.first_use():
            return None
        try:
            matches = origin_matches(active, expected, url)
        except Exception:
            matches = None  # The metrics socket may not yet be listening.
        if matches is False or (configured and not matches):
            return None
        try:
            registered = tunnel_renewal._serving(active)
        except Exception:
            registered = False
        now = time.monotonic()
        if registered and config_due is None:
            config_due = now + _CONFIG_GRACE
        if config_due is not None and not configured:
            if now >= config_due:
                return None
            configured = bool(matches)
        if registered and matches and (receipt['reason'] != 'delivery' or delivery.comparison_returned(active, url)):
            return end if now < end else None
        wake = min(tick + _POLL, end)
        if config_due is not None and not configured:
            wake = min(wake, config_due)
        time.sleep(max(0., wake - now))
        if config_due is not None and not configured and time.monotonic() >= config_due:
            return None
    return None


def _run(active: dict, expected: str, url: str) -> None:
    from vibe import remote_access as remote

    try:
        deadline = _check(active, expected, url)
    except Exception:
        deadline = None
    try:
        with remote._connector_lifecycle(required=True), remote._CONNECTOR_LOCK:
            if deadline is not None:
                try:
                    if _commit(active, expected, url, deadline):
                        return
                except Exception:
                    pass  # Withdraw only if the pending publication still matches.
            _withdraw(active, restart=True)
    except Exception:
        pass  # Leave ownership published for reconciliation.


def start(active: dict, expected: str, url: str) -> None:
    from vibe import remote_access as remote

    try:
        # The UI has its monitor and restart reconciliation. A short-lived
        # CLI launcher must not exit immediately after publishing a trial.
        threading.Thread(target=_run, args=(active, expected, url), name='connector-comparison',
                         daemon=remote._QUALITY_MONITOR_STARTED).start()
    except Exception:
        # Still under the original launcher's lifecycle lock.
        _withdraw(active, restart=False)
        raise policy.HandoverFailed() from None


def reconcile(active: dict, *, restart: bool = True) -> bool:
    """Reclaim only a still-matching, unfinished comparison after interruption."""
    from vibe import connector_delivery as delivery, remote_access as remote

    if not pending(active):
        return False
    try:
        receipt = active['network_policy']
        pid, start = receipt['comparing']
        elapsed = time.monotonic() - receipt['launched_at']
        if (0 <= elapsed < delivery.TRIAL_SECONDS and start and runtime.process_start_token(pid) == start
                and remote._is_cloudflared_pid(active['pid']) and remote.connector_requested() and policy.first_use()):
            return True
        with remote._connector_lifecycle(timeout=0, required=True), remote._CONNECTOR_LOCK:
            _withdraw(active, restart=restart)
    except Exception:
        pass
    return pending(remote._state_connector('active') or {})
