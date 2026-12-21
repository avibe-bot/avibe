"""Value-free diagnostics for device channel failures."""

import re
import secrets
import time
from pathlib import Path

import pytest

from core.handlers import devices
from core.mobile_health_contract import MobileError
from vibe import health_refusal_log, ui_server
from vibe import ui_device_channel_routes as routes
from vibe.ui_compat import CompatApp


@pytest.mark.parametrize('reason', ['unlisted_token', 'private@example.test device=123', ['cloud_unavailable']])
def test_device_503_allows_only_known_values(caplog, reason):
    error = MobileError('unknown_code', 503, details={'reason': reason, 'subject': 'private'}, field='device_id')
    health_refusal_log.log_device_503('/private/phone', error, time.monotonic(), None)
    message, = caplog.messages
    assert re.fullmatch(r'device_503 route=other code=other reason=none site=none elapsed_ms=\d+ retry_after=none',
                        message)


@pytest.mark.parametrize('stage', ['private@example.test device=123', ['precheck_no_witness']])
def test_device_503_rejects_unknown_stage(caplog, stage):
    error = MobileError('instance_eligibility_unavailable', 503, details={'stage': stage})
    health_refusal_log.log_device_503(routes.CLAIM_PATH, error, time.monotonic(), None)
    message, = caplog.messages
    assert re.fullmatch(r'device_503 route=claim code=instance_eligibility_unavailable reason=none stage=none '
                        r'site=none elapsed_ms=\d+ retry_after=none', message)


def test_registry_site_skips_external_frames(caplog, tmp_path):
    with pytest.raises(FileNotFoundError) as caught:
        Path(tmp_path, 'private').read_bytes()
    health_refusal_log.log_device_503(routes.CLAIM_PATH, caught.value, time.monotonic(), '30')
    message, = caplog.messages
    assert re.fullmatch(r'device_503 route=claim code=registry_unavailable reason=none exception=FileNotFoundError '
                        r'site=test_device_503_log\.py:\d+ elapsed_ms=\d+ retry_after=30', message)


def test_manifest_503_diagnostic_preserves_reply(monkeypatch, caplog):
    async def ticket():
        return 'proved'

    def unavailable(*args, **kwargs):
        raise MobileError('instance_eligibility_unavailable', 503, details={'reason': 'cloud_unavailable'})

    monkeypatch.setattr(ui_server, 'device_listener_ticket', ticket)
    monkeypatch.setattr(devices, 'report_manifest', unavailable)
    app = CompatApp()
    routes.register_device_channel_routes(app)
    client = app.test_client()

    def manifest():
        response = client.put(routes.MANIFEST_PATH, headers={'Authorization': 'Bearer ' + secrets.token_urlsafe(32)},
                              json={'private': 'not for logging'})
        assert response.status_code == 503
        assert response.json() == {'ok': False, 'code': 'instance_eligibility_unavailable', 'device_channel': 1}
        assert response.headers['cache-control'] == 'no-store'
        assert 'retry-after' not in response.headers
        return response

    caplog.clear()
    original = manifest()
    assert len(caplog.records) == 1
    record, = caplog.records
    assert (record.name, record.levelname) == ('vibe.health_refusal_log', 'WARNING')
    assert re.fullmatch(r'device_503 route=manifest code=instance_eligibility_unavailable reason=cloud_unavailable stage=none '
                        rf'site=test_device_503_log\.py:{unavailable.__code__.co_firstlineno + 1} elapsed_ms=\d+ retry_after=none', record.getMessage())

    def broken(*args, **kwargs):
        raise RuntimeError('diagnostics failed')

    monkeypatch.setattr(health_refusal_log.logger, 'warning', broken)
    retry = manifest()
    assert retry.content == original.content and dict(retry.headers.items()) == dict(original.headers.items())
