"""One ordinary startup for comparison, never a second concurrent route."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import re
import secrets
import stat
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


def _eligible_boot(binary: str) -> str | None:
    if not policy.first_use() or policy.tried_unreachable(binary):
        return None
    boot = _boot()
    if not boot:
        return None
    try:
        raw = _claim_path().read_bytes()
    except FileNotFoundError:
        return boot
    except OSError:
        return None  # Unreadable is not the same as positively malformed.
    try:
        previous = json.loads(raw)
    except (ValueError, RecursionError):
        return boot
    return None if isinstance(previous, dict) and previous.get('boot') == boot else boot


def available(binary: str) -> bool:
    return _eligible_boot(binary) is not None


@contextmanager
def reservation(binary: str):
    """Under lifecycle exclusion, until the old line is signalled or the new child permitted."""
    boot = _eligible_boot(binary)
    if not boot:
        raise policy.HandoverFailed()
    path = _claim_path()
    claim = {'boot': boot, 'reservation': secrets.token_hex(16)}
    spent = False

    def spend():
        nonlocal spent
        spent = True

    try:
        runtime.write_json(path, claim)
        if runtime.read_json(path) != claim:
            raise policy.HandoverFailed()
        yield spend
    finally:
        if not spent and runtime.read_json(path) == claim:
            path.unlink(missing_ok=True)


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


class _Changed(Exception):
    """Positive evidence that this comparison is no longer current."""


def matching_process(active: dict) -> psutil.Process | None:
    """Return None for an incomplete read, raise on a proven mismatch. Both forbid a signal."""
    from vibe import remote_access as remote

    pid = active['pid']
    receipt = active['network_policy']
    start = receipt['start']
    if (type(pid) is not int or pid <= 0 or not isinstance(start, str) or not start
            or not policy.managed_binary(receipt['binary'])):
        raise _Changed
    marker, current = remote._read_pid(), remote._state_connector('active')
    if (marker is not None and marker != pid) or (current is not None and current != active):
        raise _Changed
    if marker is None or current is None:
        return None
    birth = runtime.process_start_token(pid)
    if birth is None:
        if remote._cloudflared_pid_state(pid) in ('dead', 'other'):
            raise _Changed
        return None
    if birth != start:
        raise _Changed
    process = psutil.Process(pid)
    matches = policy._matches(process, remote._connector_command(receipt['binary'], active['metrics_url']))
    birth = runtime.process_start_token(pid)
    if matches is False or (birth is not None and birth != start):
        raise _Changed
    return process if matches and birth else None


def _wanted() -> bool | None:
    from vibe import binding_cut, remote_access as remote

    if binding_cut.held():
        return False
    # is_file() can return False on a failed read as well as an actual Stop.
    try:
        if not stat.S_ISREG(remote._connector_requested_path().stat().st_mode):
            return False
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return policy.first_use_status()


def _commit(active: dict, expected: str, url: str, deadline: float) -> bool | None:
    """Under lifecycle exclusion. None means retry the reads, never replay a write."""
    from vibe import binding_health, remote_access as remote, tunnel_renewal

    receipt = active['network_policy']
    binary = receipt['binary']
    try:
        # Do not carry an observation across a wait for lifecycle exclusion.
        if time.monotonic() >= deadline:
            return False
        verified = policy.active_evidence(active, comparing=True)
        if verified is not True:
            return verified
        matches = origin_matches(active, expected, url)
        if matches is not True:
            return matches
        if not tunnel_renewal._serving(active):
            return None
        config = remote.V2Config.load()
        if (binding_health.connector_start_denial(config) or not config.remote_access.vibe_cloud.enabled
                or remote._public_health_url(config) != url or remote.origin_service_for_pairing(config) != expected):
            return False
        selected, running = remote._resolve_binary(config), remote._running_signature(active['pid'])
        if not selected or running is None:
            return None
        if selected != binary or running != remote._runtime_signature(config, binary):
            return False
        verified = policy.active_evidence(active, comparing=True)
        if verified is not True:
            return verified
        state = remote._launch_state()
        if state is None:
            return None
        if state.get('active') != active or state.get('pid') != active['pid']:
            return False
        wanted = _wanted()
        if wanted is not True:
            return wanted
    except psutil.NoSuchProcess:
        return False
    except Exception:
        return None
    if time.monotonic() >= deadline:
        return False
    confirmed = dict(receipt, reason='tried_unreachable')
    del confirmed['comparing']
    winner = {**active, 'network_policy': confirmed}
    runtime.write_json(remote._state_path(), {**state, 'active': winner})
    # The launch stands on its own evidence. If saving the optional exception
    # fails, the next start is protected. Never cache an interrupted decision.
    if remote._state_connector('active') == winner:
        policy.remember_unreachable(binary, time.time())
        if policy.tried_unreachable(binary):
            _claim_path().unlink(missing_ok=True)
    return True


def withdraw(active: dict, *, restart: bool) -> bool:
    """Under both locks. True only after removing this exact trial with no other slots."""
    from vibe import remote_access as remote

    pid = active['pid']
    if not pending(active) or type(pid) is not int or pid <= 0 or remote._state_connector('active') != active:
        return False
    if remote._cloudflared_pid_state(pid) not in ('dead', 'other'):
        process = matching_process(active)
        if process is None or not runtime.stop_pid(pid, timeout=8, process=process):
            return False
    if remote._cloudflared_pid_state(pid) not in ('dead', 'other'):
        return False
    # A crash between the two unlinks can leave only the dead slot. A
    # malformed marker is not evidence that the marker has gone away.
    try:
        if int(remote._pid_path().read_text(encoding='utf-8')) != pid:
            return False
    except FileNotFoundError:
        pass
    # Keep any unrelated retirement records for the normal reconciler.
    state = remote._read_state_file()
    if state.get('pid') != pid or state.get('active') != active:
        return False
    if any(state.get(k) is not None for k in ('candidate', 'draining', 'pending_tail_rollback')):
        remote._replace_state_connector('active', None)
        remote._pid_path().unlink(missing_ok=True)
        return False
    remote._pid_path().unlink(missing_ok=True)
    remote._state_path().unlink()
    if restart:
        from vibe import binding_cut
        if not binding_cut.held() and remote._exited_connector_requested(remote.V2Config.load()):
            remote._start(None, record_request=False)
    return True


def _check(active: dict, expected: str, url: str) -> bool:
    """Run one comparison through commit. All retries share the original deadlines."""
    from vibe import connector_delivery as delivery, remote_access as remote, tunnel_renewal

    receipt = active['network_policy']
    end = receipt['launched_at'] + delivery.TRIAL_SECONDS
    config_due = None
    configured = False
    while (tick := time.monotonic()) < end:
        wanted = _wanted()
        if wanted is False:
            return False
        if config_due is not None and not configured and tick >= config_due:
            return False
        try:
            identified = matching_process(active) is not None
        except (_Changed, psutil.NoSuchProcess):
            return False
        except (psutil.Error, OSError):
            identified = False
        matches = registered = None
        if identified:
            try:
                matches = origin_matches(active, expected, url)
            except Exception:
                pass  # Unreadable, not evidence of a different destination.
            if matches is False:
                return False
            try:
                registered = tunnel_renewal._serving(active)
            except Exception:
                pass
        now = time.monotonic()
        if registered and config_due is None:
            config_due = now + _CONFIG_GRACE
        if config_due is not None and not configured:
            if now >= config_due:
                return False
            configured = bool(matches)
        if wanted and registered and matches and (receipt['reason'] != 'delivery' or delivery.comparison_returned(active, url)):
            entered = False
            try:
                with remote._connector_lifecycle(timeout=0, required=True), remote._CONNECTOR_LOCK:
                    entered = True
                    result = _commit(active, expected, url, end)
                    if result is not None:
                        return result
            except (remote._ConnectorLifecycleBusy, OSError):
                if entered:
                    raise  # Never retry a possible publication.
        wake = min(tick + _POLL, end)
        if config_due is not None and not configured:
            wake = min(wake, config_due)
        time.sleep(max(0., wake - time.monotonic()))
    return False


def _run(active: dict, expected: str, url: str) -> None:
    from vibe import remote_access as remote

    try:
        if _check(active, expected, url):
            return
    except Exception:
        pass  # A publication may have failed. Do not replay it.
    try:
        with remote._connector_lifecycle(required=True), remote._CONNECTOR_LOCK:
            withdraw(active, restart=True)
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
        withdraw(active, restart=False)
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
        if 0 <= elapsed < delivery.TRIAL_SECONDS and start and _wanted() is not False:
            birth = runtime.process_start_token(pid)
            # The monitor must not race the worker's retry on the same missing
            # read. This only defers cleanup; it cannot confirm the comparison.
            if ((birth == start or (birth is None and runtime.pid_alive(pid)))
                    and remote._cloudflared_pid_state(active['pid']) not in ('dead', 'other')):
                return True
        with remote._connector_lifecycle(timeout=0, required=True), remote._CONNECTOR_LOCK:
            withdraw(active, restart=restart)
    except Exception:
        pass
    return pending(remote._state_connector('active') or {})
