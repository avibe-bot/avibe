"""Observation of optional device storage for this service invocation; never an access grant."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

State = Literal['ready', 'waiting', 'unusable']
UNUSABLE_KEY = 'device.storage.unusable.v1'
BASELINE_KEY = 'device.storage.verified.v1'
RESTAGE_KEY = 'device.storage.restage.v1'


@dataclass(frozen=True)
class DeviceStorageState:
    state: State
    quiet: bool = False

    def localized(self, language: str) -> dict[str, str]:
        from vibe.i18n import t

        result = {'state': self.state}
        from vibe.binding_admission import reset_in_progress
        if self.state != 'ready' and not reset_in_progress():
            key = ('device.storageUnusable' if self.state == 'unusable' else
                   'device.restartToLink' if self.quiet else 'device.storageWaiting')
            result['next'] = t(key, language)
        return result

    @classmethod
    def from_health(cls, health) -> DeviceStorageState:
        if isinstance(health, dict):
            if health.get('device_storage') == 'unusable':
                return UNUSABLE
            if health.get('device_storage') == 'ready' and health.get('device_staged_generation'):
                return READY
            if health.get('device_storage') == 'waiting' and health.get('device_quiet_home') is True:
                return QUIET
        return WAITING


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
                # Erasure clears the unusable diagnosis and sets restage in
                # the same transaction. A *later* start may prove new damage;
                # honor that diagnosis only with the matching live answer.
                keys = {key for key, in db.execute('SELECT key FROM state_meta WHERE key IN (?,?)',
                                                   (RESTAGE_KEY, UNUSABLE_KEY))}
                if RESTAGE_KEY in keys and not (state == UNUSABLE and UNUSABLE_KEY in keys):
                    return WAITING
        except (OSError, sqlite3.Error):
            return WAITING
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
WAITING = DeviceStorageState('waiting')
QUIET = DeviceStorageState('waiting', quiet=True)
UNUSABLE = DeviceStorageState('unusable')
