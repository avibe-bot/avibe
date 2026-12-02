"""Characterize hosted unbind on an installed pair, through the normal recovery entry."""
from contextlib import closing
import sqlite3

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from core.handlers import devices
from storage.device_cutover import open_paired_source, require_completed_main
from tests.fixtures.device_fresh_paired import started_pair
from tests.test_device_health_clear import seed
from tests.test_device_health_cleanup import pair_health_install, swept
from tests.test_instance_device_registry import install  # noqa: F401
from vibe import binding_admission, binding_reset, binding_unbind, direct_certificates, remote_access
from vibe.device_cutover_handoff import cut_state


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('populated', [False, True], ids=['witnessed-empty','original-linked-phone'])
def test_hosted_unbind_on_started_home(install, tmp_path, monkeypatch, populated):
    install.remote_access.vibe_cloud.backend_url = 'https://avibe.bot'
    pair_health_install(install, monkeypatch)
    if populated:
        original, _, _ = seed(install)
        swept(original)
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    # No live connector, direct lifecycle, certificate store, or hosted request.
    monkeypatch.setattr(remote_access, 'stop', lambda *_: {'ok':True})
    monkeypatch.setattr(remote_access, '_stop_direct_lifecycle_before_pairing_discard', lambda *_: None)
    monkeypatch.setattr(direct_certificates, 'discard_direct_certificates', lambda: None)
    sent = []
    def hosted(cfg, operation, *, accepted):
        sent.append((cfg.remote_access.vibe_cloud.instance_id, operation, accepted))
        return 'unbound'
    monkeypatch.setattr(binding_unbind, 'send_original', hosted)
    with started_pair(monkeypatch, install, test_root=tmp_path) as initial:
        if populated:
            assert initial.private == original.path
            with closing(initial.mobile_store().open_reader(5)) as db:
                assert db.execute('SELECT count(*) FROM devices WHERE revoked_at IS NULL').fetchone()[0] == 1
                assert db.execute('SELECT count(*) FROM health_days').fetchone()[0] > 0
        else:
            assert initial.existing_store() is None
        snapshot = binding_reset.unbind_snapshot()
        assert binding_reset.accept_unbind(snapshot)['state'] == 'unbinding'
        operation = binding_reset._read()['operation']
        assert remote_access._drive_pending_pairing() == (True, 1)
        assert sent == [(install.remote_access.vibe_cloud.instance_id, operation, False)]
        assert not binding_admission.reset_in_progress()
        assert not V2Config.load().remote_access.vibe_cloud.instance_id
        assert cut_state() == 'paired'
        with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri() + '?mode=ro', uri=True)) as reg:
            reg.execute('BEGIN')
            require_completed_main(reg)
            assert open_paired_source(reg) == initial
    with started_pair(monkeypatch, V2Config.load(), test_root=tmp_path) as restarted:
        assert restarted == initial
        if populated:
            with closing(restarted.mobile_store().open_reader(5)) as db:
                assert not db.execute('SELECT 1 FROM devices WHERE revoked_at IS NULL').fetchone()
                assert not db.execute('SELECT 1 FROM health_days').fetchone()
        else:
            assert restarted.existing_store() is None
        import ipaddress
        from tests.test_pairing_recovery import _response
        from tests.test_device_health_service import signed_phones, connect
        monkeypatch.setattr(remote_access, '_resolve_pairing_backend_addresses',
                            lambda *_: (ipaddress.ip_address('93.184.216.34'),))
        from tests.test_instance_device_registry import ORIGIN
        def redeem(*args, **kwargs):
            return {**_response('inst_B'), 'public_url': ORIGIN, 'redirect_uri': ORIGIN + '/auth/callback'}
        monkeypatch.setattr(remote_access, '_json_request', redeem)
        monkeypatch.setattr(remote_access, 'start', lambda *_: {'ok': True, 'running': True})
        monkeypatch.setattr(remote_access, 'status', lambda *a, **kw: {'ok': True, 'paired': True, 'running': True})
        monkeypatch.setattr(remote_access, '_report_runtime_status_async', lambda *a, **kw: None)
        result = remote_access.pair('key_B', 'https://backend.test')
        assert result['ok'], result.get('error')
        config = V2Config.load()
        assert config.remote_access.vibe_cloud.instance_id == 'inst_B'
        env = signed_phones(config)
        phone, _ = env.add('rebound-phone')
        assert devices.health_status(env.ctx) == {'read_allowed': True, 'connected': False, 'metrics': {}}
        assert connect(phone, env.ctx, ['steps'])
        assert devices.health_status(env.ctx)['device']['id'] == phone.device
