"""Health calendar inputs shared by isolated released writers and their readers."""
from datetime import date, datetime, timedelta
import json
from pathlib import Path
from zoneinfo import ZoneInfo


def health_days(now: datetime) -> tuple[str, ...]:
    """Leave room for midnight between the fixture and the released store's 30-day trim."""
    today = now.astimezone(ZoneInfo('Asia/Shanghai')).date()
    return tuple((today - timedelta(days=age)).isoformat() for age in (4, 3, 2))


def dated_upload(*, day: str, **kwargs) -> dict:
    # The selected checkout's helper sets the day and window but hardcodes the
    # sample and query timestamps. Move those too, before the real writer runs.
    from tests.test_mobile_health import upload_payload

    payload = upload_payload(day=day, **kwargs)
    previous = date.fromisoformat(day) - timedelta(days=1)
    end = f'{day}T07:00:00+08:00'
    payload['computed_at'] = f'{day}T08:31:00+08:00'
    for item in payload['items']:
        item['queried_at'] = f'{day}T08:30:00+08:00'
        if item['latest_sample_end_at'] is not None:
            item['latest_sample_end_at'] = end
        if item['metric'] == 'sleep' and item['value'] is not None:
            item['value'].update(start_at=f'{previous}T23:00:00+08:00', end_at=end)
    return payload


def seed_day(instance: Path) -> str:
    """Read the fixture input beside the cached instance, not the migrated output."""
    return json.loads((instance.parent / 'phone.json').read_text())['days'][0]
