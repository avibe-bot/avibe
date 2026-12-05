"""Characterize hosted unbind on an installed pair, through the normal recovery entry."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from core.handlers import devices
from storage import device_cutover as cut, device_detach, device_pool_erase
from tests.fixtures.device_fresh_paired import started_pair
from tests.test_device_health_cleanup import pair_health_install
from tests.test_instance_device_registry import install  # noqa: F401
from vibe import binding_admission, binding_reset, binding_unbind, direct_certificates, remote_access, runtime
from vibe.device_storage_state import RESTAGE_KEY
from vibe.personal_claim_client import ClaimError


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('populated', [False, True, 'damaged'], ids=['witnessed-empty','original-linked-phone','missing-sealed-schedule'])
def test_hosted_unbind_on_started_home(install, tmp_path, monkeypatch, populated, tagged_device_seed):
    if populated:
        home = tmp_path / 'unbind-instance'
        shutil.copytree(tagged_device_seed('pair'), home)
        monkeypatch.setenv('AVIBE_HOME', str(home))
        install = V2Config.load()
        original = paths.get_mobile_sqlite_path()
        assert original.is_file()
    install.remote_access.vibe_cloud.backend_url = 'https://avibe.bot'
    if populated:
        install.save()
    else:
        pair_health_install(install, monkeypatch)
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
            assert initial.private == original
            with closing(initial.mobile_store().open_reader(5)) as db:
                assert db.execute('SELECT count(*) FROM devices WHERE revoked_at IS NULL').fetchone()[0] == 1
                assert db.execute('SELECT count(*) FROM health_days').fetchone()[0] > 0
        else:
            assert initial.existing_store() is None
        if populated == 'damaged':
            with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db, db:
                db.execute(f'DROP TABLE {cut.PREFIX}{cut.MAIN_TABLES[0]}')
        snapshot = binding_reset.unbind_snapshot()
        assert binding_reset.accept_unbind(snapshot)['state'] == 'unbinding'
        operation = binding_reset._read()['operation']
        assert remote_access._drive_pending_pairing() == (True, 1)
        assert sent == [(install.remote_access.vibe_cloud.instance_id, operation, False)]
        assert not binding_admission.reset_in_progress()
        assert not V2Config.load().remote_access.vibe_cloud.instance_id
        assert not os.path.lexists(paths.get_state_dir() / 'mobile')
        with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri() + '?mode=ro', uri=True)) as reg:
            reg.execute('BEGIN')
            phase_record = cut._phase(reg)
            assert phase_record['phase'] == 'uninspected' and phase_record['cut'] != initial.cut
            assert reg.execute('SELECT 1 FROM state_meta WHERE key=?', (RESTAGE_KEY,)).fetchone() is not None
    with started_pair(monkeypatch, V2Config.load(), test_root=tmp_path) as restarted:
        assert restarted.cut != initial.cut
        assert restarted.private is None and restarted.existing_store() is None
        with closing(restarted.mobile_store(create=True).open_reader(5)) as db:
            assert not db.execute('SELECT 1 FROM devices WHERE revoked_at IS NULL').fetchone()
            assert not db.execute('SELECT 1 FROM health_days').fetchone()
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
        # The redeem response established a new installation. Answer for that
        # instance, not the retired phone's issuer, without changing its credentials.
        from types import SimpleNamespace
        from vibe import permissions
        from tests.test_instance_device_registry import mock_device_access
        def rebound_permissions(cfg):
            assert cfg.remote_access.vibe_cloud.instance_id == 'inst_B'
            return SimpleNamespace(source='live', projection={
                'instance': {'id': 'inst_B'}, 'access': {'owner': {'user_id': 'owner', 'email': 'owner@test.invalid'}}})
        monkeypatch.setattr(permissions, '_get_current_permissions', rebound_permissions)
        mock_device_access(monkeypatch, {'owner': ('owner', 'owner')})
        env = signed_phones(config)
        phone, _ = env.add('rebound-phone')
        assert devices.health_status(env.ctx) == {'read_allowed': True, 'connected': False, 'metrics': {}}
        assert connect(phone, env.ctx, ['steps'])
        assert devices.health_status(env.ctx)['device']['id'] == phone.device


def _interrupted_unbind_worker(root):
    """Fresh fixture process. Die inside the real pool-erase fence, after intent commit."""
    assert paths.get_sqlite_state_path().resolve().is_relative_to(root.resolve())
    def hosted(cfg, operation, *, accepted):
        with (root / 'hosted.jsonl').open('a') as log:
            print(json.dumps([cfg.remote_access.vibe_cloud.instance_id, operation, accepted]), file=log)
        return 'unbound'

    def interrupt(frame, event, arg):
        if event == 'call' and frame.f_code is device_pool_erase.fence.__code__:
            assert frame.f_back.f_code is device_pool_erase.reset_pool.__code__
            assert binding_reset._read()['phase'] == 'health'
            os.kill(os.getpid(), signal.SIGKILL)

    with pytest.MonkeyPatch.context() as m:
        m.setattr(device_channel_release, 'SHIPS_V1', True)
        m.setattr(binding_unbind, 'send_original', hosted)
        m.setattr(remote_access, '_report_runtime_status_async', lambda *a, **kw: None)
        m.setattr(remote_access, 'stop', lambda *_: {'ok': True})
        m.setattr(remote_access, '_stop_direct_lifecycle_before_pairing_discard', lambda *_: None)
        m.setattr(direct_certificates, 'discard_direct_certificates', lambda: None)
        with started_pair(m, V2Config.load(), test_root=root):
            sys.setprofile(interrupt)
            try:
                remote_access._drive_pending_pairing()
            finally:
                sys.setprofile(None)
    raise AssertionError('worker did not reach the pool-erase fence')


@pytest.mark.no_sqlite_template
def test_hosted_unbind_resumes_interrupted_health_phase(tmp_path, monkeypatch, tagged_device_seed):
    # The fresh worker must pass the normal source-checkout migration guard.
    # Select the nondefault instance home before pairing, not after the cut.
    import main as service
    from vibe import device_cutover_handoff as handoff

    home = tmp_path / 'unbind-instance'
    shutil.copytree(tagged_device_seed('pair'), home)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    install = V2Config.load()
    assert home.resolve() != (Path.home() / '.avibe').resolve()
    assert paths.get_sqlite_state_path().resolve().is_relative_to(home.resolve())
    monkeypatch.setattr(remote_access, '_report_runtime_status_async', lambda *a, **kw: None)
    install.remote_access.vibe_cloud.backend_url = 'https://avibe.bot'
    install.save()
    original = paths.get_mobile_sqlite_path()
    assert original.is_file()
    with started_pair(monkeypatch, install, test_root=tmp_path) as initial:
        assert initial.private == original
        assert binding_reset.accept_unbind(binding_reset.unbind_snapshot())['state'] == 'unbinding'
        operation = binding_reset._read()['operation']

    # Carry the test home and interpreter temp root, not host credentials or proxies.
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'AVIBE_HOME', 'TMPDIR',
           'XDG_CONFIG_HOME', 'XDG_STATE_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME') if k in os.environ}
    child = subprocess.run([sys.executable, '-c',
        'from tests.test_device_unbind_walk import _interrupted_unbind_worker as run; '
        'from pathlib import Path; import sys; run(Path(sys.argv[1]))', str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, timeout=45)
    assert child.returncode == -signal.SIGKILL, child.stderr.decode(errors='replace')
    record = binding_reset._read()
    assert (record['operation'], record['phase']) == (operation, 'health')
    assert [json.loads(line) for line in (tmp_path / 'hosted.jsonl').read_text().splitlines()] == [
        [install.remote_access.vibe_cloud.instance_id, operation, False]]
    with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri() + '?mode=ro', uri=True)) as reg:
        assert reg.execute('SELECT 1 FROM state_meta WHERE key=?', (device_pool_erase.INTENT,)).fetchone() is not None
    monkeypatch.setattr(binding_unbind, 'send_original', lambda *a, **kw: pytest.fail('duplicate hosted unbind'))
    try:
        with monkeypatch.context() as census:
            census.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
            with service._shipping_preparation() as prepare:
                prepare(V2Config.load())
        # Service starts even with an interrupted detach intent; devices stay off until resume finishes.
        assert prepare.device_storage.state == 'unusable'
        with closing(initial.mobile_store().open_reader(5)) as db:
            assert db.execute('SELECT 1 FROM health_days').fetchone()
        assert binding_reset._read()['operation'] == operation
        assert remote_access._drive_pending_pairing() == (True, 1)
        assert not binding_admission.reset_in_progress()
        assert not V2Config.load().remote_access.vibe_cloud.instance_id
        assert not os.path.lexists(original.parent)
        with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri() + '?mode=ro', uri=True)) as reg:
            assert reg.execute('SELECT 1 FROM state_meta WHERE key=?', (device_pool_erase.INTENT,)).fetchone() is None
            assert reg.execute('SELECT 1 FROM state_meta WHERE key=?', (RESTAGE_KEY,)).fetchone() is not None
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()
    with started_pair(monkeypatch, V2Config.load(), test_root=tmp_path) as restarted:
        assert restarted.cut != initial.cut
        assert restarted.private is None and restarted.existing_store() is None
        with closing(restarted.mobile_store(create=True).open_reader(5)) as db:
            assert not db.execute('SELECT 1 FROM health_days').fetchone()
            assert not db.execute('SELECT 1 FROM devices WHERE revoked_at IS NULL').fetchone()


@pytest.mark.no_sqlite_template
def test_hosted_unbind_os_detach_refusal_keeps_pairing_fenced(tmp_path, monkeypatch, tagged_device_seed):
    """S31 / paragraph i: OS refusal to detach the old path keeps pairing fenced until a retry detaches it."""
    home = tmp_path / 'unbind-detach-refused'
    shutil.copytree(tagged_device_seed('pair'), home)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    install = V2Config.load()
    install.remote_access.vibe_cloud.backend_url = 'https://avibe.bot'
    install.save()
    mobile_dir = paths.get_state_dir() / 'mobile'
    assert (mobile_dir / 'mobile.sqlite3').is_file()
    monkeypatch.setattr(remote_access, 'stop', lambda *_: {'ok': True})
    monkeypatch.setattr(remote_access, '_stop_direct_lifecycle_before_pairing_discard', lambda *_: None)
    monkeypatch.setattr(direct_certificates, 'discard_direct_certificates', lambda: None)
    monkeypatch.setattr(remote_access, '_report_runtime_status_async', lambda *a, **kw: None)
    sent = []
    monkeypatch.setattr(
        binding_unbind,
        'send_original',
        lambda cfg, operation, *, accepted: (sent.append(operation), 'unbound')[1],
    )
    with started_pair(monkeypatch, install, test_root=tmp_path) as initial:
        assert binding_reset.accept_unbind(binding_reset.unbind_snapshot())['state'] == 'unbinding'
        operation = binding_reset._read()['operation']
        with monkeypatch.context() as blocked:
            blocked.setattr(device_detach, 'rename_exclusive', lambda *_: (_ for _ in ()).throw(PermissionError('busy')))
            with pytest.raises(ClaimError, match='reset_repair_required'):
                binding_reset.resume()
        assert binding_reset._read()['phase'] == 'health'
        assert binding_admission.reset_in_progress()
        assert mobile_dir.is_dir()
        assert remote_access.pair('key_B', 'https://backend.test')['error'] == 'operation_in_progress'
        # Once the OS permits detach, resume completes without resending the hosted unbind.
        assert binding_reset.resume()['state'] == 'unpaired'
        assert sent == [operation]
        assert not binding_admission.reset_in_progress()
        assert not os.path.lexists(mobile_dir)
    with started_pair(monkeypatch, V2Config.load(), test_root=tmp_path) as restarted:
        assert restarted.cut != initial.cut
        assert restarted.private is None and restarted.existing_store() is None
