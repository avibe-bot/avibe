"""Catalog rendition for sealed cutover notices; the command kind is never translated."""
from vibe.i18n import t


REASONS = frozenset({
    'schedule_create_unissued', 'schedule_create_unconfirmed', 'schedule_remove_unissued_last_set',
    'schedule_remove_unissued', 'schedule_remove_unconfirmed', 'health_ended_at_upgrade',
    'health_previously_succeeded', 'health_previously_failed', 'health_previously_expired',
    'health_previously_canceled',
})
LANGUAGES = ('en', 'zh')


def render(reason: str, kind: str, request_id: str, language: str) -> str:
    if reason not in REASONS or language not in LANGUAGES:
        raise ValueError('unknown cutover notice rendition')
    key = 'mobile.cutoverNotice.' + reason
    fields = {'id': request_id}
    if reason.startswith('schedule_'):
        if kind not in ('alarm', 'reminder'):
            raise ValueError('unknown schedule kind')
        fields['kind'] = kind
        fields['label'] = t('mobile.cutoverNotice.labels.' + kind, language)
    text = t(key, language, **fields)
    if text == key:
        raise ValueError('missing cutover notice template')
    return text
