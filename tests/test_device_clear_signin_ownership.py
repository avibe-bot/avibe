"""Whole-device Clear owns the phone link, not the account using that phone."""
from contextlib import contextmanager
import json
import os

import pytest
from sqlalchemy import select

from config import paths
from core.handlers import devices
from storage import device_channel_registry as links, device_functions, web_push_service
from storage.db import get_cached_sqlite_engine
from storage.models import device_function_settings as prefs, remote_device_sessions as sessions
from tests.fixtures.device_serving_origin import serving_prepared_origin
from tests.test_device_channel_service import candidate
from tests.test_device_health_cleanup import pair_health_install, phone
from tests.test_instance_device_registry import ORIGIN, client, install, listing, login, mock_device_access  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import cli, cli_device_channel, device_cutover_processes, remote_access, runtime


def _send(browser, method, path, body):
    return getattr(browser, method)(path, base_url=ORIGIN, headers=csrf_headers(browser, ORIGIN), json=body)


@pytest.mark.no_sqlite_template
def test_clear_removes_phone_but_never_signs_out_unmutes_or_unsubscribes_other_clients(
        tmp_path, monkeypatch, request, capsys):
    import main

    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'instance'))
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    monkeypatch.setattr(device_cutover_processes.psutil, 'pids', lambda: [os.getpid()])
    cfg = request.getfixturevalue('install')
    pair_health_install(cfg, monkeypatch)
    mock_device_access(monkeypatch, {'owner': ('owner', 'owner'), 'clearer': ('editor', 'email'),
                                     'quiet': ('viewer', 'email'), 'loud': ('viewer', 'email')})
    assert paths.get_state_dir().resolve().is_relative_to(tmp_path.resolve())

    @contextmanager
    def serve(expected):
        try:
            with main._shipping_preparation() as prepare:
                prepare(cfg)
            assert prepare.device_storage.state == expected
            runtime.mark_service_instance_started()
            with serving_prepared_origin(monkeypatch, prepare):
                yield
        finally:
            runtime.release_service_instance_lock()

    def enroll(viewer):
        token, challenge = candidate()
        from storage.device_cutover import open_paired_source
        code = devices.issue_link(viewer, cfg.remote_access.vibe_cloud.instance_id,
                                  {'challenge': challenge}, open_source=open_paired_source)['code']
        reply = devices.redeem_link({'code': code, 'credential': token}, None, open_source=open_paired_source)
        return reply['link_epoch']

    def register(subject, browser, *, muted):
        endpoint = 'https://example.invalid/' + subject
        payload = {'device_id': 'push-' + subject,
                   'subscription': {'endpoint': endpoint, 'keys': {'auth': 'test', 'p256dh': 'test'}}}
        registered = _send(browser, 'post', '/api/web-push/subscriptions', payload)
        assert registered.status_code == 200, registered.get_json()
        current = next(r for r in listing(browser)['mine'] if r.get('current') and r['id'] != 'host')
        if muted:
            changed = _send(browser, 'put', '/api/devices/' + current['id'] + '/notifications', {'on': False})
            assert changed.status_code == 200 and not changed.get_json()['function']['on']
        return current['id'], endpoint

    sent = []
    monkeypatch.setattr('core.web_push.send_web_push', lambda *, subscription, payload: sent.append(subscription['endpoint']))

    def assert_delivery_and_sessions():
        sent.clear()
        for subject, browser, cookie, sid, device, endpoint, muted in accounts:
            # Keep the same cookie and the same registry identity; no login, subscription sync,
            # promotion, or new endpoint may disguise an erased browser or a reset mute switch.
            assert remote_access.parse_session_identity(cfg, cookie)['browser_session_id'] == sid
            assert any(r['id'] == device for r in listing(browser)['mine'])
            with engine.connect() as db:
                assert db.scalar(select(sessions.c.device_id).where(sessions.c.session_id == sid)) == device
                key = 'remote:' + subject
                assert web_push_service.count_enabled(db, user_key=key) == 1
                eligible = web_push_service.list_enabled(db, user_key=key)
                assert [r['endpoint'] for r in eligible] == ([] if muted else [endpoint])
                assert bool(web_push_service.get_deliverable_by_endpoint(db, endpoint=endpoint, user_key=key)) != muted
            dispatched = _send(browser, 'post', '/api/web-push/test', {'endpoint': endpoint})
            if muted:
                assert dispatched.status_code == 404 and dispatched.get_json()['error'] == 'no_subscription'
            else:
                assert dispatched.status_code == 200 and dispatched.get_json()['sent'] == 1
        assert sent == [endpoint for _, _, _, _, _, endpoint, muted in accounts if not muted]

    with serve('ready'):
        engine = get_cached_sqlite_engine()
        app_cookie, viewer, phone_id = phone(cfg, 'signed-app')
        accounts = []
        for subject, cookie, muted in [('quiet', login(cfg, 'quiet', 'viewer'), True),
                                       ('loud', login(cfg, 'loud', 'viewer'), False), ('owner', app_cookie, True)]:
            browser = client(cookie)
            device, endpoint = register(subject, browser, muted=muted)
            sid = remote_access.parse_session_identity(cfg, cookie)['browser_session_id']
            accounts.append((subject, browser, cookie, sid, device, endpoint, muted))
        epoch = enroll(viewer)
        with engine.begin() as db:
            assert db.scalar(select(links.links.c.device_id).where(links.links.c.epoch == epoch)) == phone_id
            device_functions.preference(db, viewer[0], viewer[1], phone_id, schedule_capable=1, schedule_on=0)
        assert_delivery_and_sessions()
        clearer = client(login(cfg, 'clearer', 'editor'))
    manifest, = paths.get_mobile_sqlite_path().parent.glob('baseline-*/manifest')
    manifest.write_bytes(b'invalid manifest')
    with serve('unusable'):
        denied = _send(accounts[0][1], 'post', '/api/devices/storage/clear', {})
        assert denied.status_code == 403
        assert manifest.exists()
        reply = _send(clearer, 'post', '/api/devices/storage/clear', {})
        assert reply.status_code == 200, reply.get_json()
        assert not manifest.exists()
        assert_delivery_and_sessions()
        with engine.connect() as db:
            assert not db.execute(select(links.links.c.epoch)).first()
            assert db.execute(select(prefs.c.notifications_on, prefs.c.schedule_capable, prefs.c.schedule_on).where(
                prefs.c.binding == viewer[0], prefs.c.subject == viewer[1], prefs.c.device_id == phone_id)).one() == (0, 0, 1)
        capsys.readouterr()
        args = cli.build_parser().parse_args(['device', 'list'])
        assert cli_device_channel.cmd_device(args) == 0
        assert [r['kind'] for r in json.loads(capsys.readouterr().out)['devices']] == ['host']
    with serve('ready'):
        # A host-only list must not merely be an artifact of the unstaged state.
        assert cli_device_channel.cmd_device(args) == 0
        assert [r['kind'] for r in json.loads(capsys.readouterr().out)['devices']] == ['host']
        assert enroll(viewer) != epoch  # Same account, same signed app session, new phone link.
        assert_delivery_and_sessions()
