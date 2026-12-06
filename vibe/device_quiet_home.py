"""Compatibility hint for clients which predate the device storage state field."""
from __future__ import annotations


def quiet_unmoved_home() -> bool:
    from core import device_channel_release
    from vibe.device_storage_state import current_state

    return device_channel_release.SHIPS_V1 and current_state().quiet


def restart_hint() -> dict[str, str] | None:
    if not quiet_unmoved_home():
        return None
    from vibe.i18n import t

    return {lang: t('device.restartToLink', lang) for lang in ('en', 'zh')}
