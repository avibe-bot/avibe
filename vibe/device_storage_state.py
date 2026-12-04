"""Observation of optional device storage for this service invocation; never an access grant."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

State = Literal['ready', 'waiting', 'unusable']
UNUSABLE_KEY = 'device.storage.unusable.v1'
BASELINE_KEY = 'device.storage.verified.v1'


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


def current_state() -> DeviceStorageState:
    """Ask the live controller; never inspect Health or trust an old status file."""
    from vibe.internal_client import health_identity_sync
    return DeviceStorageState.from_health(health_identity_sync())


async def current_state_async() -> DeviceStorageState:
    from vibe.internal_client import health_identity
    return DeviceStorageState.from_health(await health_identity())


READY = DeviceStorageState('ready')
WAITING = DeviceStorageState('waiting')
QUIET = DeviceStorageState('waiting', quiet=True)
UNUSABLE = DeviceStorageState('unusable')
