"""Serving while device storage is unstaged: non-device routes respond, private storage stays closed."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from urllib.parse import unquote

import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from storage import device_cutover as cut
from tests.fixtures.device_test_helpers import reap_child, register_owned_process
from tests.test_device_legacy_cut import released_home
from tests.test_instance_address import LOCAL, NEW, OLD, binding, predecessor_address, run  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import binding_admission, binding_reset, device_cutover_handoff as handoff, remote_access, runtime, ui_server

pytestmark = pytest.mark.reap_processes

_PRIOR_UI_SCRIPT = """from vibe.ui_server import run_ui_server
import sys
print('ready', flush=True)
sys.stdin.readline()
sys.exit(0)
run_ui_server('127.0.0.1', 0)
"""


def _spawn_earlier_ui(root: Path, home: Path, tmp_path: Path) -> subprocess.Popen[str]:
    env = {key: os.environ[key] for key in ('HOME', 'PATH', 'SYSTEMROOT', 'TMPDIR') if key in os.environ}
    env['AVIBE_HOME'] = str(home)
    env['PYTHONPATH'] = str(root)
    posix = os.name != 'nt'
    proc = subprocess.Popen(
        [sys.executable, '-B', '-c', _PRIOR_UI_SCRIPT],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=posix,
    )
    register_owned_process(proc, founded_group=posix)
    try:
        assert proc.stdout.readline().strip() == 'ready'
    except BaseException:
        _stop_child(proc)
        raise
    return proc


def _stop_child(proc: subprocess.Popen[str]) -> None:
    reap_child(proc)


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize(('phase', 'action'), [('pending-connect', 'rename'), ('pair', 'rename'),
                                             ('pair', 'unbind'), ('no-file', 'both')])
def test_deferred_routes(tmp_path, monkeypatch, request, phase, action):
    import main
    from vibe import api, binding_unbind, direct_certificates, instance_address
    from storage import device_health_address
    from tests.fixtures.device_fresh_paired import started_pair

    if phase == 'no-file':
        released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_schedule_items.py', '--empty')
    else:
        released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_health_phone.py', phase)
    request.getfixturevalue('predecessor_address')  # after the released producer selects this test's home
    cfg = V2Config.load()
    cfg.remote_access.vibe_cloud.backend_url = 'https://avibe.bot'
    cfg.save()
    monkeypatch.setattr(api, 'get_latest_version_info', lambda *a, **kw: {'latest': None, 'has_update': False})
    monkeypatch.setattr(ui_server, '_desktop_computer_use_supported', lambda: False)
    monkeypatch.setattr(remote_access, 'stop', lambda *_: {'ok': True})
    monkeypatch.setattr(remote_access, '_stop_direct_lifecycle_before_pairing_discard', lambda *_: None)
    monkeypatch.setattr(direct_certificates, 'discard_direct_certificates', lambda: None)
    monkeypatch.setattr(binding_unbind, 'send_original', lambda *a, **kw: 'unbound')
    registry = paths.get_sqlite_state_path()
    private = registry.parent / 'mobile'
    from tests.fixtures.registry_positions import ordinary_parent_open, parent_missing_application_schema, prepare_uninspected_main
    expected = {'pair': (True, True), 'pending-connect': (None, True), 'no-file': (False, False)}[phase]
    pending = parent_missing_application_schema(registry)
    for probe, value in zip((instance_address._health_connected, instance_address._health_held), expected):
        with ordinary_parent_open(registry):
            assert probe() == value
    if phase == 'no-file' and pending:
        prepare_uninspected_main(cfg, registry)
        expected = (None, True)  # no mounted private source; the service cannot report known absence
    assert device_channel_release.SHIPS_V1
    if phase != 'no-file':
        root = Path(main.__file__).resolve().parent
        contender = _spawn_earlier_ui(root, paths.get_vibe_remote_dir(), tmp_path)
        try:
            with monkeypatch.context() as census:
                census.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid(), contender.pid])
                with main._shipping_preparation() as prepare:
                    prepare(cfg)
            assert prepare.device_storage.state == 'waiting'
            assert not getattr(prepare, 'device_staged_generation', None)
        finally:
            _stop_child(contender)
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
    with monkeypatch.context() as serving:
        with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            if phase == 'no-file' and not pending:
                assert cut.verified_predecessor(db)
            else:
                row = db.execute('SELECT value_json FROM state_meta WHERE key=?', (cut.PHASE_KEY,)).fetchone()
                assert row and json.loads(row[0])['phase'] == 'uninspected'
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

        version = call('/api/version')
        assert version['device_channel'] == 0 and 'update_hold' not in version
        call('/api/session')
        call('/api/settings')
        info = call('/api/instance-address')
        assert (info['health']['connected'], info['health']['held']) == expected
        catalog = call('/api/devices')
        assert any(row['id'] == 'host' for row in catalog['mine'])
        assert catalog['device_storage']['state'] == 'waiting'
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
        # Owner/member roles, real sign-out, and stale SID rejection on the live unstaged home.
        from tests.test_instance_address import sign_in
        from storage.models import remote_device_sessions as sessions
        from sqlalchemy import select
        member_cookie, _ = sign_in('member', 'member')
        member = ui_server.app.test_client()
        member.set_cookie(remote_access.SESSION_COOKIE_NAME, member_cookie, domain=OLD)
        assert member.get('/api/instance-address', base_url=f'https://{OLD}').status_code == 403
        owner_cookie, sid = sign_in()
        with get_cached_sqlite_engine().connect() as reg:
            target = reg.scalar(select(sessions.c.device_id).where(sessions.c.session_id == sid))
        assert target and call(f'/api/devices/{target}/sign-out', body={})['revoked_sessions'] >= 1
        with get_cached_sqlite_engine().connect() as reg:
            assert reg.scalar(select(sessions.c.session_id).where(sessions.c.session_id == sid)) is None
        stale = ui_server.app.test_client()
        stale.set_cookie(remote_access.SESSION_COOKIE_NAME, owner_cookie, domain=OLD)
        assert stale.get('/api/instance-address', base_url=f'https://{OLD}').status_code == 401
        if action != 'unbind':
            preview = call('/api/instance-address/preview', body={'prefix': 'new'})
            assert preview['health_connected'] is expected[0]
            call('/api/instance-address/change', 202, {'confirmation_id': preview['confirmation_id']})
            if action == 'both':
                run()
                assert instance_address._journal(binding()) is None
            else:
                # Observe the persisted journal before its Health step clears it.
                cutoffs = []
                revoke = instance_address._revoke_health

                def observe(cutoff):
                    cutoffs.append(instance_address._journal(binding())['health_cutoff'])
                    return revoke(cutoff)

                serving.setattr(instance_address, '_revoke_health', observe)
                run()
                assert instance_address._journal(binding()) is None
                assert instance_address._load_state(binding().instance_id)['last_operation']['state'] == 'applied'
                with get_cached_sqlite_engine().connect() as reg:
                    assert cutoffs == [json.loads(device_health_address.pending(reg)[0])]
                call('/api/remote-access/unbind/preview', 200, {})
            assert binding().active_host == NEW
        if action != 'rename':
            preview = call('/api/remote-access/unbind/preview', body={})
            assert call('/api/remote-access/unbind/commit', 202, {'confirmation_id': preview['confirmation_id']})['state'] == 'unbinding'
            assert binding_reset._read()['phase'] == 'cloud'
            assert binding_reset.resume()['state'] == 'unpaired'
            assert not binding_admission.reset_in_progress()
            if phase == 'pair':
                assert not os.path.lexists(private)
        assert not attempted
    if phase != 'no-file':
        with started_pair(monkeypatch, V2Config.load(), test_root=tmp_path) as source:
            if action == 'rename':
                with get_cached_sqlite_engine().connect() as reg:
                    assert device_health_address.pending(reg) is None
                with closing(source.existing_store().open_reader(5)) as db:
                    assert not db.execute('SELECT 1 FROM devices WHERE revoked_at IS NULL').fetchone()
                    assert bool(db.execute('SELECT 1 FROM health_days').fetchone()) == (phase == 'pair')
            else:
                assert source.private is None and source.existing_store() is None
                with closing(source.mobile_store(create=True).open_reader(5)) as db:
                    assert not db.execute('SELECT 1 FROM devices WHERE revoked_at IS NULL').fetchone()
                    assert not db.execute('SELECT 1 FROM health_days').fetchone()
