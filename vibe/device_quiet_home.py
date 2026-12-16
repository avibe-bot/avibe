"""Compatibility hint for clients which read the restart sentence from /api/version or 503."""
from __future__ import annotations


def restart_hint() -> dict[str, str] | None:
    from core import device_channel_release
    from vibe.device_storage_state import current_state

    if not device_channel_release.SHIPS_V1:
        return None
    key = current_state().waiting_message_key()
    if key is None:
        return None
    from vibe.i18n import t

    return {lang: t(key, lang) for lang in ('en', 'zh')}
