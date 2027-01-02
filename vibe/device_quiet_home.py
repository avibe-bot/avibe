"""Compatibility hints for clients which read waiting sentences from /api/version or 503."""
from __future__ import annotations


def _localized_hint(key: str | None) -> dict[str, str] | None:
    if key is None:
        return None
    from vibe.i18n import t

    return {'key': key, **{lang: t(key, lang) for lang in ('en', 'zh')}}


def restart_hint() -> dict[str, str] | None:
    """Hint for /api/version (top-of-page bar): carried only when restarting helps."""
    from core import device_channel_release
    from vibe.device_storage_state import current_state

    if not device_channel_release.SHIPS_V1:
        return None
    return _localized_hint(current_state().waiting_message_key())


def link_refusal_hint() -> dict[str, str] | None:
    """Hint for 503 device_channel_not_ready refusals: adds Windows-unavailable truth."""
    from core import device_channel_release
    from vibe.device_storage_state import current_state

    if not device_channel_release.SHIPS_V1:
        return None
    return _localized_hint(current_state().waiting_notice_key())
