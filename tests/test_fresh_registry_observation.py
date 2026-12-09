"""Read the same authenticated registry before and after the service inspects it."""
import pytest

from config import paths
from config.v2_config import V2Config
from storage.importer import ensure_sqlite_state
from tests.fixtures.device_fresh_paired import started_pair
from tests.test_instance_address import LOCAL, address  # noqa: F401 -- paired identity, isolated issuer
from tests.ui_server_test_helpers import csrf_headers
from vibe import ui_server


@pytest.mark.no_sqlite_template
def test_new_registry_health_observation_changes_only_at_preparation(tmp_path, monkeypatch, request):
    assert not paths.get_sqlite_state_path().exists()
    ensure_sqlite_state()
    request.getfixturevalue('address')
    client = ui_server.app.test_client()

    def observed():
        activity = client.get('/api/devices/activity', base_url=LOCAL)
        info = client.get('/api/instance-address', base_url=LOCAL)
        preview = client.post('/api/instance-address/preview', base_url=LOCAL, json={'prefix': 'new'},
                              headers=csrf_headers(client, LOCAL))
        assert (activity.status_code, info.status_code, preview.status_code) == (200, 200, 200)
        feed, health, change = activity.get_json(), info.get_json()['health'], preview.get_json()
        assert feed['items'] == []
        return ({k: feed[k] for k in ('health_activity',) if k in feed}, health['connected'], health['held'],
                {k: change[k] for k in ('health_connected', 'health_preview') if k in change})

    assert observed() == ({'health_activity': 'unavailable'}, None, True,
                          {'health_connected': None, 'health_preview': 'unavailable'})
    with started_pair(monkeypatch, V2Config.load(), test_root=tmp_path) as source:
        assert source.existing_store() is None
        assert observed() == ({}, False, False, {'health_connected': False})
