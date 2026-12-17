"""Observation of optional device storage for this service invocation; never an access grant."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

State = Literal['ready', 'waiting', 'unusable']
WaitReason = Literal['low_space']
UNUSABLE_KEY = 'device.storage.unusable.v1'
BASELINE_KEY = 'device.storage.verified.v1'
RESTAGE_KEY = 'device.storage.restage.v1'


@dataclass(frozen=True)
class DeviceStorageState:
    state: State
    quiet: bool = False
    restart_helps: bool = False
    wait_reason: WaitReason | None = None

    def waiting_message_key(self) -> str | None:
        """Single predicate for every waiting surface (banner, Settings, CLI): None means say nothing."""
        if self.state != 'waiting' or not self.restart_helps:
            return None
        from vibe.binding_admission import reset_in_progress
        if reset_in_progress():
            return None
        return 'device.storageLowSpace' if self.wait_reason == 'low_space' else 'device.storageWaiting'

    def localized(self, language: str) -> dict[str, str]:
        from vibe.i18n import t

        result = {'state': self.state}
        if self.state == 'waiting':
            if key := self.waiting_message_key():
                result['next'] = t(key, language)
        elif self.state == 'unusable':
            from vibe.binding_admission import reset_in_progress
            if not reset_in_progress():
                result['next'] = t('device.storageUnusable', language)
        return result

    @classmethod
    def from_health(cls, health) -> DeviceStorageState:
        if isinstance(health, dict):
            if health.get('device_storage') == 'unusable':
                return UNUSABLE
            if health.get('device_storage') == 'ready' and health.get('device_staged_generation'):
                return READY
            if health.get('device_storage') == 'waiting':
                quiet = health.get('device_quiet_home') is True
                if health.get('device_storage_reason') == 'low_space':
                    return QUIET_LOW_SPACE if quiet else LOW_SPACE
                return QUIET if quiet else WAITING
        return UNCLASSIFIED_WAITING


def recheck_state(state, reg):
    """Narrow the sampled service answer using only the caller's registry snapshot."""
    from storage.device_health_address import KEY as ADDRESS_CUTOFF
    from storage.device_pool_erase import INTENT, CLEANUP_ONLY

    if state.state == 'waiting':
        return state
    execute = getattr(reg, 'exec_driver_sql', None) or reg.execute
    keys = {key for key, in execute('SELECT key FROM state_meta WHERE key IN (?,?,?,?,?)',
                                    (RESTAGE_KEY, UNUSABLE_KEY, INTENT, CLEANUP_ONLY, ADDRESS_CUTOFF))}
    blocking = keys & {UNUSABLE_KEY, INTENT, CLEANUP_ONLY}
    if RESTAGE_KEY in keys and not (state == UNUSABLE and UNUSABLE_KEY in keys):
        return UNCLASSIFIED_WAITING if blocking else WAITING
    if state == READY and keys:
        return UNCLASSIFIED_WAITING if blocking else WAITING
    return state


def _observed(health):
    """The controller's start-time answer cannot outlive an explicit pool erase."""
    from contextlib import closing
    import sqlite3
    from config import paths

    state = DeviceStorageState.from_health(health)
    if state.state != 'waiting':
        try:
            with closing(sqlite3.connect(paths.get_sqlite_state_path().absolute().as_uri() + '?mode=ro',
                                         uri=True, timeout=0)) as db:
                return recheck_state(state, db)
        except (OSError, sqlite3.Error):
            return UNCLASSIFIED_WAITING
    return state


def current_state() -> DeviceStorageState:
    """Ask the live controller; never inspect Health or trust an old status file."""
    from vibe.internal_client import health_identity_sync
    return _observed(health_identity_sync())


async def current_state_async() -> DeviceStorageState:
    import asyncio
    from vibe.internal_client import health_identity
    return await asyncio.to_thread(_observed, await health_identity())


READY = DeviceStorageState('ready')
WAITING = DeviceStorageState('waiting', restart_helps=True)
QUIET = DeviceStorageState('waiting', quiet=True, restart_helps=True)
LOW_SPACE = DeviceStorageState('waiting', restart_helps=True, wait_reason='low_space')
QUIET_LOW_SPACE = DeviceStorageState('waiting', quiet=True, restart_helps=True, wait_reason='low_space')
UNCLASSIFIED_WAITING = DeviceStorageState('waiting')
UNUSABLE = DeviceStorageState('unusable')
