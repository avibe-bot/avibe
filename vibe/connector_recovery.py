"""One local Off/On after a failed managed launch, not a policy setting.

Mutations share the connector lifecycle lock. A successful public return can
survive this UI, but the two halves of a switch cannot. No request parameter
or status field is an authority. Losing this optional record costs a retry,
never a normal start or stop.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import threading
from typing import Callable

from config import paths
from config.v2_config import V2Config
from vibe import connector_comparison, connector_policy as policy, runtime

Personal = Callable[[], str | None]
logger = logging.getLogger(__name__)


def _path():
    return paths.get_runtime_dir() / 'connector-local-reconnect.json'


def _digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _read() -> dict:
    if policy.ENABLED and policy.platform == 'darwin':
        try:
            saved = runtime.read_json(_path())
            if isinstance(saved, dict) and type(saved.get('version')) is int and saved['version'] == 1:
                keys = {'failed': {'session', 'intent'}, 'off': {'session', 'hand', 'nonce'},
                        'delivered': {'intent', 'launch'}}.get(saved.get('phase'))
                if keys and set(saved) == keys | {'version', 'phase'} and all(
                        isinstance(saved[k], str) and re.fullmatch('[0-9a-f]{32}' if k == 'nonce' else '[0-9a-f]{64}',
                                                                saved[k]) for k in keys):
                    return saved
        except Exception:
            pass
    return {}


def _write(**fields) -> None:
    runtime.write_json(_path(), {'version': 1, **fields})


def _take() -> dict:
    """Consume before acting. Never spend a snapshot that could still be read."""
    if policy.platform != 'darwin':
        return {}
    saved = _read()
    try:
        _path().unlink(missing_ok=True)
    except OSError:
        # A failed consume never authorizes this operation. Also try to
        # invalidate in place before a later process can see the old phase.
        runtime.write_json(_path(), {})
        return {}
    return saved if _absent(_path()) else {}


def _absent(path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def clear() -> bool:
    from vibe import remote_access as remote
    if not _absent(remote._pid_path()) or not _absent(remote._candidate_pid_path()):
        return False
    previous = remote._launch_state()
    if previous is None:
        return _absent(remote._state_path())
    # A stopped primary can leave a verified dead slot. Do not interpret a
    # damaged record or an unclaimed spare as affirmative evidence of exit.
    return previous.get('pid') is not None and remote._ordinary_start_clear(previous)


def _request() -> list[int]:
    from vibe import remote_access as remote
    info = remote._connector_requested_path().lstat()
    if not stat.S_ISREG(info.st_mode) or not info.st_ino:
        raise ValueError
    return [info.st_dev, info.st_ino, info.st_mtime_ns]


@dataclass(frozen=True)
class Scope:
    # Only the pairing and continuous On request survive an update.
    binding: str
    session: str

    def intent(self) -> str:
        return _digest(self.binding, _request())


def _scope(config, binary: str) -> Scope:
    from vibe import binding_cut, binding_health, connection_settings, remote_access as remote

    history = policy._history()
    if not history or not stat.S_ISREG(history.lstat().st_mode):
        raise ValueError
    previous = runtime.read_json(history)
    if (not isinstance(previous, dict) or set(previous) != {'binary_version', 'policy_version'}
            or not isinstance(previous['binary_version'], str)
            or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', previous['binary_version'])
            or type(previous['policy_version']) is not int or not 0 < previous['policy_version'] <= policy.VERSION):
        raise ValueError
    cloud = config.remote_access.vibe_cloud
    if (config.remote_access.provider != 'vibe_cloud' or not cloud.is_runtime_paired()
            or not cloud.has_credential('tunnel_token') or not remote._public_health_url(config)
            or not policy.managed_macos(config, binary) or remote._resolve_binary(config) != binary
            or binding_cut.held() or binding_health.connector_start_denial(config)
            or remote._RECOVERY_THREAD is not None or not _absent(remote._pending_pairing_path())
            or connection_settings.journal.owns_connector_lane()
            or remote.tunnel_renewal.lane_busy(unknown_is_busy=True)
            or not remote.network_interfaces(require_up=True)['interfaces']):
        raise ValueError
    epoch, generation = binding_health.credential_scope(config)
    boot = connector_comparison._boot()
    ui = runtime._read_pid_file(paths.get_runtime_ui_pid_path())
    birth = runtime.process_start_token(ui) if ui else None
    if not epoch or not boot or not birth or not runtime.recorded_ui_matches(ui, timeout_seconds=0):
        raise ValueError
    binding = _digest(epoch, generation, remote.device_binding(config))
    signature = remote._runtime_signature(config, binary)
    image = os.stat(binary)
    return Scope(binding, _digest(binding, boot, ui, birth, policy.comparison_group(binary),
                                  signature, image.st_dev, image.st_ino, previous))


def _current() -> Scope:
    from vibe import remote_access as remote
    config = V2Config.load()
    return _scope(config, remote._resolve_binary(config))


def _failed(saved: dict) -> Scope | None:
    if saved.get('phase') == 'failed' and clear():
        scope = _current()
        if saved.get('session') == scope.session and saved.get('intent') == scope.intent():
            return scope
    return None


def available() -> bool:
    from vibe import remote_access as remote
    try:
        if _read().get('phase') == 'failed':
            with remote._connector_lifecycle(timeout=0, required=True):
                return _failed(_read()) is not None
    except Exception:
        pass
    return False


def personal_args(check: Personal) -> dict:
    # Do not classify callers or inspect process ancestry for a normal switch.
    return {'personal': check} if _read().get('phase') in ('failed', 'off') else {}


@dataclass(frozen=True)
class Switch:
    scope: Scope
    hand: str
    check: Personal

    def matches(self) -> bool:
        return self.hand == self.check() and self.scope == _current()


def stopping(check: Personal | None) -> Switch | None:
    try:
        saved = _take()  # A second Stop or an indirect Stop cancels, never arms.
        if check and (scope := _failed(saved)) and (hand := check()):
            return Switch(scope, hand, check)
    except Exception:
        pass
    return None


def stopped(switch: Switch) -> None:
    from vibe import remote_access as remote
    try:
        if switch.matches() and _absent(remote._connector_requested_path()) and clear():
            _write(phase='off', session=switch.scope.session, hand=_digest(switch.hand), nonce=secrets.token_hex(16))
    except Exception:
        pass


def _launch(active: dict) -> str:
    return _digest(active['pid'], active['network_policy'])


def restore_target() -> str | None:
    """Exit can remove the slot, but cannot transfer a retry to a new launch."""
    from vibe import remote_access as remote
    try:
        if policy.ENABLED and policy.platform == 'darwin':
            state = remote._launch_state() or {}
            active = state.get('active') or {}
            if rescued(active):
                return _digest(_request(), _launch(active))
            if any(remote._cloudflared_pid_state(pid) not in ('dead', 'other')
                   for pid in (active.get('pid'), state.get('pid'), remote._read_pid()) if pid is not None):
                return None
            saved = _read()
            if saved.get('phase') == 'delivered':
                return _digest(_request(), saved['launch'])
    except Exception:
        pass
    return None


# Startup and credential wake can both be installing the pin. Each reserves
# its own place until it returns. The shared file under L, not this process-
# local scheduling guard, decides whether a delivered receipt can be spent.
_restores: dict[str, int] = {}
_lock = threading.Lock()


def reserve_restore() -> str | None:
    target = restore_target()
    if target:
        with _lock:
            _restores[target] = _restores.get(target, 0) + 1
    return target


def release_restore(target: str) -> None:
    with _lock:
        _restores[target] -= 1
        if not _restores[target]:
            del _restores[target]


def restoring_elsewhere(own: str | None = None) -> bool:
    with _lock:
        if not _restores:
            return False
    current = restore_target()
    with _lock:
        return current is not None and current != own and current in _restores


def pending_on() -> str | None:
    saved = _read()
    return saved.get('nonce') if saved.get('phase') == 'off' else None


def starting(nonce: str | None, check: Personal | None) -> Switch | None:
    from vibe import remote_access as remote
    try:
        if _read().get('phase') == 'off':
            saved = _take()
            if (check and nonce and saved.get('nonce') == nonce and _absent(remote._connector_requested_path())
                    and clear() and (hand := check()) and saved.get('hand') == _digest(hand)):
                scope = _current()
                if saved.get('session') == scope.session:
                    return Switch(scope, hand, check)
    except Exception:
        pass
    return None


@dataclass(frozen=True)
class Attempt:
    scope: Scope
    intent: str
    switch: Switch | None
    delivered: bool

    def valid(self) -> bool:
        current = self.switch.matches() if self.switch else self.delivered and self.scope == _current()
        return current and self.intent == self.scope.intent() and _absent(_path())

    def failed(self) -> bool:
        """Called only for a positively unavailable and reaped primary."""
        if self.scope != _current() or self.intent != self.scope.intent() or not clear() or not _absent(_path()):
            return False
        if self.delivered:
            return True
        _write(phase='failed', session=self.scope.session, intent=self.intent)
        return False


def begin(config, binary: str, switch: Switch | None, *, automatic: str | None) -> Attempt | None:
    """A new protected attempt retires the previous exception before handover."""
    try:
        saved = _take()
        scope = _scope(config, binary)
        intent = scope.intent()
        if not clear():
            return None
        if switch and (switch.scope != scope or not switch.matches()):
            switch = None
        delivered = (automatic is not None and saved.get('phase') == 'delivered' and saved['intent'] == intent
                     and automatic == _digest(_request(), saved['launch']))
        return Attempt(scope, intent, switch, delivered)
    except Exception:
        return None


def rescued(record: dict) -> bool:
    receipt = record.get('network_policy')
    return (isinstance(receipt, dict) and receipt.get('state') == 'unprotected'
            and receipt.get('reason') == 'local_reconnect' and 'comparing' not in receipt
            and isinstance(receipt.get('recovery'), str) and len(receipt['recovery']) == 64)


def supersede(record: dict) -> None:
    """A promotion can restore confinement without going through primary start."""
    receipt = record.get('network_policy') if isinstance(record, dict) else None
    if isinstance(receipt, dict) and receipt.get('state') == 'applied':
        try:
            _take()
        except OSError:
            logger.warning('Could not clear local reconnect state on promotion')


def confirm(record: dict, config) -> bool:
    """Only the monitor's attributed public answer can authorize later reuse."""
    from vibe import remote_access as remote
    receipt = record['network_policy']
    scope = _scope(config, receipt['binary'])
    if (rescued(record) and receipt['recovery'] == scope.intent() and remote._sole_connector(record)
            and policy.owns_active(record, recovering=True)):
        _write(phase='delivered', intent=receipt['recovery'], launch=_launch(record))
        logger.info('Local reconnect verified on the ordinary managed connector')
        return True
    return False
