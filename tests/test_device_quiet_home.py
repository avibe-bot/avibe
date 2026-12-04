"""A quiet home left unmoved at its start is the one place a person is told to restart once.

The home is the actual last released one (v3.2.10) with an existing Health file that holds no phone and no
Health day, served by the candidate while its service defers the move. The service itself is answered by a
double (`health_identity_sync`): these tests are about what the instance concludes and renders, not about
starting a real service.
"""
import shlex

import pytest

from config.v2_config import V2Config
from core import device_channel_release
from tests.test_device_legacy_cut import released_home
from tests.test_instance_address import LOCAL, address  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import api, cli, cli_device_channel, device_cutover_handoff as handoff, internal_client, ui_server
from vibe import ui_device_channel_routes as routes
from vibe.device_quiet_home import quiet_unmoved_home, restart_hint

SENTENCES = {'en': 'Restart Avibe once, then you can link a phone.', 'zh': '重启一次 Avibe，就能连接手机了。'}
STAGED = {'device_staged_generation': 'a' * 32}


def serve(monkeypatch, identity):
    monkeypatch.setattr(internal_client, 'health_identity_sync', lambda *a, **k: identity)


def quiet_home(tmp_path, monkeypatch, request):
    released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_health_phone.py', 'empty-file')
    request.getfixturevalue('address')
    cfg = V2Config.load()
    cfg.remote_access.vibe_cloud.backend_url = 'https://avibe.bot'
    cfg.save()
    assert device_channel_release.SHIPS_V1
    assert handoff.cut_state() == 'predecessor'
    return cfg


def vibe_device(line):
    outputs = []
    cli_device_channel.execute(cli.build_parser().parse_args(shlex.split(line)[1:]), outputs.append)
    (output,) = outputs
    return output


@pytest.mark.no_sqlite_template
def test_only_a_quiet_unmoved_home_with_a_service_that_answered_says_restart(tmp_path, monkeypatch, request):
    quiet_home(tmp_path, monkeypatch, request)
    serve(monkeypatch, {})  # the service answered and staged no generation
    assert quiet_unmoved_home() and restart_hint() == SENTENCES
    serve(monkeypatch, None)  # still starting: no answer yet
    assert not quiet_unmoved_home() and restart_hint() is None
    serve(monkeypatch, STAGED)  # the service moved it
    assert not quiet_unmoved_home()
    serve(monkeypatch, {})
    with monkeypatch.context() as waiting:  # a status record: something waits and has its own sentences
        waiting.setattr(handoff, 'local_status', lambda: {'reason': 'sealing'})
        assert not quiet_unmoved_home()


@pytest.mark.no_sqlite_template
def test_the_three_surfaces_say_it_on_the_quiet_home_and_nothing_new_elsewhere(tmp_path, monkeypatch, request):
    from core.handlers import devices

    quiet_home(tmp_path, monkeypatch, request)
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': '3.2.11'})  # no release lookup
    monkeypatch.setattr(cli_device_channel, '_service', lambda: devices)
    local = ui_server.app.test_client()
    headers = csrf_headers(local, LOCAL)

    def surfaces():
        listed = vibe_device('vibe device list')
        version = local.get('/api/version', base_url=LOCAL).get_json()
        catalog = local.get('/api/devices', base_url=LOCAL).get_json()
        link = local.post(routes.REDEEM_PATH, base_url=LOCAL, json={}, headers={**headers, 'Authorization': 'Bearer ' + 'x' * 43})
        return listed, version, catalog, link

    serve(monkeypatch, {})
    listed, version, catalog, link = surfaces()
    assert listed['next'] == cli_device_channel.RESTART_TO_LINK_NEXT == SENTENCES['en'] and 'restart_to_link' not in listed
    assert version['device_channel'] == 0 and version['hint'] == SENTENCES
    assert catalog['device_channel_restart'] is True
    assert link.status_code == 503 and link.get_json() == {
        'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0, 'hint': SENTENCES}

    # A home that is merely starting: the same not-ready answers as before, with no new field and no sentence.
    serve(monkeypatch, None)
    listed, version, catalog, link = surfaces()
    assert listed['next'] == cli_device_channel.NO_PHONE_NEXT
    assert version['device_channel'] == 0 and 'hint' not in version
    assert 'device_channel_restart' not in catalog
    assert link.get_json() == {'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0}


@pytest.mark.no_sqlite_template
def test_on_windows_the_status_file_itself_is_a_status_record(tmp_path, monkeypatch, request):
    """The handoff cannot read its status file on Windows (no O_NOFOLLOW), so a home with data that waits there
    would look quiet. Its presence is enough to say something waits."""
    from vibe import device_quiet_home

    quiet_home(tmp_path, monkeypatch, request)
    serve(monkeypatch, {})
    path = handoff._status_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{}')  # present, and unreadable to the handoff exactly as on Windows (no valid reason)
    assert handoff.local_status() is None
    assert quiet_unmoved_home()  # elsewhere only a readable record counts
    monkeypatch.setattr(device_quiet_home, '_on_windows', lambda: True)
    assert not quiet_unmoved_home()
    path.unlink()
    assert quiet_unmoved_home()  # on Windows too, with no file there is nothing waiting


@pytest.mark.no_sqlite_template
def test_a_home_not_bound_to_avibe_cloud_keeps_the_old_hint(tmp_path, monkeypatch):
    """Where nothing is signed in yet, a restart does not make a phone linkable: the person signs in first."""
    from core.handlers import devices

    released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_health_phone.py', 'empty-file')
    V2Config.default().save()  # the home has a config, bound to nothing
    assert not V2Config.load().remote_access.vibe_cloud.instance_id
    monkeypatch.setattr('vibe.device_quiet_home.quiet_unmoved_home', lambda: True)
    monkeypatch.setattr(cli_device_channel, '_service', lambda: devices)
    listed = vibe_device('vibe device list')
    assert listed['next'] == cli_device_channel.NO_PHONE_NEXT and 'restart_to_link' not in listed


@pytest.mark.no_sqlite_template
def test_a_home_with_device_data_that_waits_does_not_say_it(tmp_path, monkeypatch, request):
    """A paired phone's home whose service defers its move leaves a status record and an update hold."""
    import main
    from tests.fake_pid_helpers import fake_pid
    from vibe import device_update_hold, runtime

    released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_health_phone.py', 'pair')
    request.getfixturevalue('address')
    cfg = V2Config.load()
    visible = handoff.processes.Generation(fake_pid(), '1234.5', 'service')
    with monkeypatch.context() as census:
        census.setattr(handoff.processes, 'discover', lambda **_: {visible})
        census.setattr(handoff, '_role_pids', lambda: {'ui': None, 'service': None})
        census.setattr(handoff, '_DRAIN_SECONDS', 0)
        try:
            with main._shipping_preparation() as prepare:
                prepare(cfg)
        finally:
            if runtime.current_process_owns_service_instance():
                runtime.release_service_instance_lock()
    assert handoff.cut_state() == 'predecessor' and handoff._status_path().exists()
    assert device_update_hold.update_hold()
    serve(monkeypatch, {})
    assert not quiet_unmoved_home()


def test_a_moved_home_does_not_say_it(moved_device_source, monkeypatch):
    serve(monkeypatch, {})
    assert handoff.cut_state() != 'predecessor'
    assert not quiet_unmoved_home()
