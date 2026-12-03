"""Serving on the actual last released registry while the service defers its move."""
import sqlite3
from pathlib import Path
from urllib.parse import unquote

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from tests.test_device_legacy_cut import released_home
from tests.test_instance_address import LOCAL, NEW, address, binding, run  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import binding_reset, device_cutover_handoff as handoff, device_update_hold, remote_access, runtime, ui_server


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(('phase', 'action'), [('pending-connect', 'rename'), ('pair', 'rename'),
                                             ('pair', 'unbind'), ('no-file', 'both')])
def test_deferred_routes(tmp_path, monkeypatch, request, phase, action):
    import main
    from tests.fake_pid_helpers import fake_pid
    from vibe import binding_unbind, direct_certificates, instance_address
    from core.mobile_health_contract import MobileError
    from tests.fixtures.device_fresh_paired import started_pair

    if phase == 'no-file':
        released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_schedule_items.py', '--empty')
    else:
        released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_health_phone.py', phase)
    request.getfixturevalue('address')  # after the released producer selects this test's home
    cfg = V2Config.load()
    cfg.remote_access.vibe_cloud.backend_url = 'https://avibe.bot'
    cfg.save()
    monkeypatch.setattr(ui_server, '_desktop_computer_use_supported', lambda: False)
    monkeypatch.setattr(remote_access, 'stop', lambda *_: {'ok': True})
    monkeypatch.setattr(remote_access, '_stop_direct_lifecycle_before_pairing_discard', lambda *_: None)
    monkeypatch.setattr(direct_certificates, 'discard_direct_certificates', lambda: None)
    monkeypatch.setattr(binding_unbind, 'send_original', lambda *a, **kw: 'unbound')
    registry = paths.get_sqlite_state_path()
    private = registry.parent / 'mobile'
    off = instance_address._health_connected(), instance_address._health_held()
    assert off == ((True, True) if phase == 'pair' else (False, False))
    from tests.device_channel_fixture import enable_channel
    enable_channel(monkeypatch)  # install the same routes the switched process registers at import
    assert device_channel_release.SHIPS_V1
    visible = handoff.processes.Generation(fake_pid(), '1234.5', 'service')
    with monkeypatch.context() as census:
        census.setattr(handoff.processes, 'discover', lambda **_: {visible})
        census.setattr(handoff, '_role_pids', lambda: {'ui': None, 'service': None})
        census.setattr(handoff, '_DRAIN_SECONDS', 0)
        try:
            if phase != 'no-file':
                with main._shipping_preparation() as prepare:
                    prepare(cfg)
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
    with monkeypatch.context() as serving:
        assert handoff.cut_state() == 'predecessor'
        assert bool(device_update_hold.update_hold()) == (phase == 'pair')
        assert handoff._status_path().exists() == (phase == 'pair')
        attempted = []
        connect = sqlite3.connect

        def main_only(database, *args, **kwargs):
            path = Path(unquote(str(database).removeprefix('file:').partition('?')[0])).resolve()
            if private.resolve() in path.parents:
                attempted.append(path.name)
                pytest.fail('serving opened a private database')
            return connect(database, *args, **kwargs)

        serving.setattr(sqlite3, 'connect', main_only)
        serving.setattr(sqlite3.dbapi2, 'connect', main_only)
        local = ui_server.app.test_client()
        headers = csrf_headers(local, LOCAL)

        def call(path, status=200, body=None):
            res = (local.get(path, base_url=LOCAL) if body is None else
                   local.post(path, base_url=LOCAL, json=body, headers=headers))
            assert res.status_code == status, (path, res.status_code, res.text[:300])
            return res.get_json()

        info = call('/api/instance-address')
        expected = (None, True) if phase == 'pending-connect' else off
        assert (info['health']['connected'], info['health']['held']) == expected
        catalog = call('/api/devices')
        assert any(row['id'] == 'host' for row in catalog['mine'])
        call('/api/devices/activity')
        from vibe import ui_device_channel_routes as routes
        for path in (routes.REDEEM_PATH, routes.CLAIM_PATH, routes.DAYS_PATH):
            method = 'PUT' if path == routes.DAYS_PATH else 'POST'
            reply = local.request(method, path, base_url=LOCAL, json={},
                                  headers={'Authorization': 'Bearer ' + 'x' * 43})
            assert reply.status_code == 503 and reply.get_json() == {
                'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0}
            assert reply.headers['Cache-Control'] == 'no-store'
        from storage import device_health_registry
        from storage.db import get_cached_sqlite_engine
        import time
        device_health_registry.maintain(get_cached_sqlite_engine(), int(time.time()))
        # Commit a real sign-out instead of treating a successful empty response as evidence.
        from tests.test_instance_address import sign_in
        from storage.models import remote_device_sessions as sessions
        from sqlalchemy import select
        _, sid = sign_in()
        with get_cached_sqlite_engine().connect() as reg:
            target = reg.scalar(select(sessions.c.device_id).where(sessions.c.session_id == sid))
        assert target and call(f'/api/devices/{target}/sign-out', body={})['revoked_sessions'] >= 1
        with get_cached_sqlite_engine().connect() as reg:
            assert reg.scalar(select(sessions.c.session_id).where(sessions.c.session_id == sid)) is None
        if action != 'unbind':
            preview = call('/api/instance-address/preview', body={'prefix': 'new'})
            assert preview['health_connected'] is expected[0]
            call('/api/instance-address/change', 202, {'confirmation_id': preview['confirmation_id']})
            if action == 'both':
                run()
                assert instance_address._journal(binding()) is None
            else:
                with pytest.raises(MobileError, match='device_channel_not_ready'):
                    run()
                debt = instance_address._journal(binding())
                assert debt['health_cutoff'] and 'health' not in debt['steps']
                assert call('/api/remote-access/unbind/preview', 409, {})['error'] == 'operation_in_progress'
            assert binding().active_host == NEW
        if action != 'rename':
            preview = call('/api/remote-access/unbind/preview', body={})
            assert call('/api/remote-access/unbind/commit', 202, {'confirmation_id': preview['confirmation_id']})['state'] == 'unbinding'
            assert binding_reset._read()['phase'] == 'cloud'
            if action == 'both':
                assert binding_reset.resume()['state'] == 'unpaired'
            else:
                with pytest.raises(MobileError, match='device_channel_not_ready'):
                    binding_reset.resume()
                assert binding_reset._read()['phase'] == 'health'
        assert not attempted
    if phase != 'no-file':
        from contextlib import closing
        with started_pair(monkeypatch, V2Config.load(), test_root=tmp_path) as source:
            if action == 'rename':
                assert instance_address._journal(binding())['health_cutoff'] == debt['health_cutoff']
                run()
                assert instance_address._journal(binding()) is None
            else:
                assert binding_reset.resume()['state'] == 'unpaired'
            with closing(source.existing_store().open_reader(5)) as db:
                assert not db.execute('SELECT 1 FROM devices WHERE revoked_at IS NULL').fetchone()
                assert bool(db.execute('SELECT 1 FROM health_days').fetchone()) == (phase == 'pair' and action == 'rename')
