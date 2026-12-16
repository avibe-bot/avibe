"""Device-storage restart sentence and hint contract across every cause and reader surface."""
from __future__ import annotations

from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys

import httpx
import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from core.mobile_health_contract import MobileError
from storage.device_health_address import KEY as ADDRESS_CUTOFF
from storage.device_pool_erase import CLEANUP_ONLY, INTENT
from tests.fixtures.device_handoff_entry import earlier_page, owned_page
from tests.fixtures.device_serving_origin import serving_paired_origin, serving_prepared_origin
from tests.fixtures.device_test_helpers import measure_device_boundary
from tests.test_instance_address import LOCAL, predecessor_address  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import api, binding_admission, cli, cli_device_channel, device_cutover_handoff as handoff
from vibe import internal_client, runtime, ui_server
from vibe import ui_device_channel_routes as routes
from vibe.device_quiet_home import restart_hint
from vibe.device_storage_state import RESTAGE_KEY, UNUSABLE_KEY

RESTART_SENTENCES = {
    'en': 'Restart Avibe once to use phone features.',
    'zh': '重启一次 Avibe，手机功能就能用了。',
}
LOW_SPACE_SENTENCES = {
    'en': 'Not enough disk space for phone features. Free up space, then restart Avibe once.',
    'zh': '磁盘空间不足，手机功能暂时不可用。腾出空间后重启一次 Avibe。',
}
UNUSABLE_SENTENCES = {
    'en': "The device data on this Avibe can't be used. Clear it, then link your phone again.",
    'zh': '这个 Avibe 上的设备数据用不了了。清空后重新连接手机即可。',
}

QUIET_HEALTH = {'device_storage': 'waiting', 'device_quiet_home': True}
QUIET_LOW_SPACE_HEALTH = {'device_storage': 'waiting', 'device_quiet_home': True, 'device_storage_reason': 'low_space'}
WAITING_HEALTH = {'device_storage': 'waiting'}
LOW_SPACE_HEALTH = {'device_storage': 'waiting', 'device_storage_reason': 'low_space'}
UNUSABLE_HEALTH = {'device_storage': 'unusable'}
READY_HEALTH = {'device_storage': 'ready', 'device_staged_generation': 'a' * 32}


def serve(monkeypatch, identity):
    monkeypatch.setattr(internal_client, 'health_identity_sync', lambda *a, **k: identity)

    async def _async_identity(*a, **k):
        return identity

    monkeypatch.setattr(internal_client, 'health_identity', _async_identity)


def quiet_home(tmp_path, monkeypatch, tagged_device_seed, request, phase: str = 'empty-file'):
    home = tmp_path / 'instance'
    shutil.copytree(tagged_device_seed(phase), home)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    monkeypatch.delenv('AVIBE_SESSION_ID', raising=False)
    if phase == 'empty-file':
        V2Config.default().save()
    request.getfixturevalue('predecessor_address')
    cfg = V2Config.load()
    cfg.remote_access.vibe_cloud.backend_url = 'https://avibe.bot'
    cfg.save()
    assert device_channel_release.SHIPS_V1
    reg = paths.get_sqlite_state_path()
    assert reg.resolve().is_relative_to(home.resolve())
    with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [('20261201_0106',)]
    return home, cfg


def vibe_device(line):
    outputs = []
    cli_device_channel.execute(cli.build_parser().parse_args(shlex.split(line)[1:]), outputs.append)
    (output,) = outputs
    return output


def status_json(monkeypatch, capsys) -> dict:
    monkeypatch.setattr(
        cli,
        '_render_status',
        lambda: json.dumps({
            **json.loads(runtime.render_status(detect_extra_processes=False)),
            **(
                {'device_storage': __import__('vibe.device_storage_state', fromlist=['current_state']).current_state().localized('en')}
                if device_channel_release.SHIPS_V1
                else {}
            ),
        }),
    )
    monkeypatch.setattr('vibe.upgrade.blocked_upgrade_for_cli', lambda _v: None)
    capsys.readouterr()
    assert cli.cmd_status() == 0
    return json.loads(capsys.readouterr().out)


def _spawn_earlier_page(stack: ExitStack, tmp_path: Path, home: Path):
    tree = tmp_path / 'prior-ui'
    earlier_page(tree)
    scratch_home = tmp_path / 'home'
    scratch_home.mkdir(exist_ok=True)
    env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'TMPDIR') if key in os.environ}
    env.update(HOME=str(scratch_home), AVIBE_HOME=str(home), PYTHONPATH=str(tree), PYTHONUNBUFFERED='1')
    page = stack.enter_context(
        owned_page(
            runtime.ui_server_argv(sys.executable, '127.0.0.1', 0),
            cwd=tree,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
    )
    assert page.stdout.readline().strip() == 'ready'
    return page


# Constructible cause-table rows: each row is verified across /api/version (+503 hint),
# Settings > Devices (/api/devices en & zh), vibe status, and vibe device list.
CAUSE_TABLE_ROWS = [
    # (case_id, health_payload, meta_keys, reset_active, sqlite_fail, expected_state,
    #  expected_hint, expected_devices_next, expected_list_next, expected_precheck_code)
    ('1_quiet_census', QUIET_HEALTH, (), False, False, 'waiting',
     RESTART_SENTENCES, RESTART_SENTENCES, cli_device_channel.DEVICE_STORAGE_WAITING_NEXT, 'device_storage_waiting'),
    ('2_quiet_low_space', QUIET_LOW_SPACE_HEALTH, (), False, False, 'waiting',
     LOW_SPACE_SENTENCES, LOW_SPACE_SENTENCES, cli_device_channel.DEVICE_STORAGE_LOW_SPACE_NEXT, 'device_storage_waiting:low_space'),
    ('3_5_6_7b_populated_waiting', WAITING_HEALTH, (), False, False, 'waiting',
     RESTART_SENTENCES, RESTART_SENTENCES, cli_device_channel.DEVICE_STORAGE_WAITING_NEXT, 'device_storage_waiting'),
    ('4_populated_low_space', LOW_SPACE_HEALTH, (), False, False, 'waiting',
     LOW_SPACE_SENTENCES, LOW_SPACE_SENTENCES, cli_device_channel.DEVICE_STORAGE_LOW_SPACE_NEXT, 'device_storage_waiting:low_space'),
    ('7a_waiting_during_reset', WAITING_HEALTH, (), True, False, 'waiting',
     None, None, None, None),
    ('7a_quiet_during_reset', QUIET_HEALTH, (), True, False, 'waiting',
     None, None, None, None),
    ('7a_low_space_during_reset', LOW_SPACE_HEALTH, (), True, False, 'waiting',
     None, None, None, None),
    ('8_unusable', UNUSABLE_HEALTH, (), False, False, 'unusable',
     None, UNUSABLE_SENTENCES, cli_device_channel.DEVICE_STORAGE_UNUSABLE_NEXT, 'device_storage_unusable'),
    ('8_unusable_during_reset', UNUSABLE_HEALTH, (), True, False, 'unusable',
     None, None, None, None),
    ('9a_restage_after_clear', UNUSABLE_HEALTH, (RESTAGE_KEY,), False, False, 'waiting',
     RESTART_SENTENCES, RESTART_SENTENCES, cli_device_channel.DEVICE_STORAGE_WAITING_NEXT, 'device_storage_waiting'),
    ('9b_restage_on_ready', READY_HEALTH, (RESTAGE_KEY,), False, False, 'waiting',
     RESTART_SENTENCES, RESTART_SENTENCES, cli_device_channel.DEVICE_STORAGE_WAITING_NEXT, 'device_storage_waiting'),
    ('10_address_cutoff_on_ready', READY_HEALTH, (ADDRESS_CUTOFF,), False, False, 'waiting',
     RESTART_SENTENCES, RESTART_SENTENCES, cli_device_channel.DEVICE_STORAGE_WAITING_NEXT, 'device_storage_waiting'),
    ('11_intent_on_ready', READY_HEALTH, (INTENT,), False, False, 'waiting',
     None, None, None, 'private_storage_unavailable'),
    ('12_cleanup_only_on_ready', READY_HEALTH, (CLEANUP_ONLY,), False, False, 'waiting',
     None, None, None, 'private_storage_unavailable'),
    ('13_unusable_key_on_ready', READY_HEALTH, (UNUSABLE_KEY,), False, False, 'waiting',
     None, None, None, 'private_storage_unavailable'),
    ('14_health_none', None, (), False, False, 'waiting',
     None, None, None, None),
    ('15_health_missing_field', {}, (), False, False, 'waiting',
     None, None, None, None),
    ('15_ready_without_generation', {'device_storage': 'ready'}, (), False, False, 'waiting',
     None, None, None, None),
    ('16_sqlite_busy_in_observed', READY_HEALTH, (), False, True, 'waiting',
     None, None, None, None),
]


@pytest.mark.no_sqlite_template
def test_restart_hint_predicate_ignores_runtime_files_and_respects_release_switch(
    tmp_path, monkeypatch, tagged_device_seed, request
):
    quiet_home(tmp_path, monkeypatch, tagged_device_seed, request)

    serve(monkeypatch, QUIET_HEALTH)
    assert restart_hint() == RESTART_SENTENCES

    # Disk files in runtime/ do not control the hint; only the live storage classification does.
    stale = paths.get_runtime_dir() / 'device-cutover-status.json'
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text('{}', encoding='utf-8')
    assert restart_hint() == RESTART_SENTENCES
    stale.unlink()

    for other in (WAITING_HEALTH, QUIET_HEALTH):
        serve(monkeypatch, other)
        assert restart_hint() == RESTART_SENTENCES
    for other in (LOW_SPACE_HEALTH, QUIET_LOW_SPACE_HEALTH):
        serve(monkeypatch, other)
        assert restart_hint() == LOW_SPACE_SENTENCES
    for other in ({}, UNUSABLE_HEALTH, None, {'device_storage': 'ready'}):
        serve(monkeypatch, other)
        assert restart_hint() is None

    # Switch-off suppresses the compatibility hint even when waiting.
    serve(monkeypatch, WAITING_HEALTH)
    with monkeypatch.context() as off:
        off.setattr(device_channel_release, 'SHIPS_V1', False)
        assert restart_hint() is None


@pytest.mark.no_sqlite_template
def test_cause_table_contract_across_banner_settings_and_cli(
    tmp_path, monkeypatch, capsys, tagged_device_seed, request
):
    from core.handlers import devices
    from tests.fixtures.registry_positions import prepare_uninspected_main

    _, cfg = quiet_home(tmp_path, monkeypatch, tagged_device_seed, request)
    reg = paths.get_sqlite_state_path()
    prepare_uninspected_main(cfg, reg)
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': '3.2.11'})
    monkeypatch.setattr(cli_device_channel, '_service', lambda: devices)
    local = ui_server.app.test_client()
    headers = csrf_headers(local, LOCAL)
    all_meta = (RESTAGE_KEY, UNUSABLE_KEY, INTENT, CLEANUP_ONLY, ADDRESS_CUTOFF)

    def set_meta(keys):
        with closing(sqlite3.connect(reg)) as db:
            db.execute('DELETE FROM state_meta WHERE key IN (?,?,?,?,?)', all_meta)
            for key in keys:
                val = '"2026-12-17T00:00:00+00:00"' if key == ADDRESS_CUTOFF else 'true'
                db.execute(
                    'INSERT INTO state_meta(key,value_json,updated_at) VALUES(?,?,CURRENT_TIMESTAMP)',
                    (key, val),
                )
            db.commit()

    for (
        case_id, health_payload, meta_keys, reset_active, sqlite_fail, expected_state,
        expected_hint, expected_devices_next, expected_list_next, expected_precheck_code,
    ) in CAUSE_TABLE_ROWS:
        set_meta(meta_keys)
        with monkeypatch.context() as case_mp:
            serve(case_mp, health_payload)
            case_mp.setattr(binding_admission, 'reset_in_progress', lambda flag=reset_active: flag)
            if sqlite_fail:
                def _busy(*_a, **_kw):
                    raise sqlite3.OperationalError('database is locked')

                case_mp.setattr('vibe.device_storage_state.recheck_state', _busy)

            assert restart_hint() == expected_hint, case_id

            version = local.get('/api/version', base_url=LOCAL).get_json()
            assert version['device_channel'] == 0, case_id
            if expected_hint is not None:
                assert version.get('hint') == expected_hint, case_id
            else:
                assert 'hint' not in version, case_id

            link = local.post(
                routes.REDEEM_PATH,
                base_url=LOCAL,
                json={},
                headers={**headers, 'Authorization': 'Bearer ' + 'x' * 43},
            )
            expected_link = {'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0}
            if expected_hint is not None:
                expected_link['hint'] = expected_hint
            assert link.status_code == 503 and link.get_json() == expected_link, case_id

            for lang in ('en', 'zh'):
                catalog = local.get('/api/devices', base_url=LOCAL, headers={'Accept-Language': lang}).get_json()
                expected_storage = {'state': expected_state}
                if expected_devices_next is not None:
                    expected_storage['next'] = expected_devices_next[lang]
                assert catalog['device_storage'] == expected_storage, (case_id, lang)
                assert 'device_channel_restart' not in catalog, case_id

            status = status_json(case_mp, capsys)
            if expected_devices_next is not None:
                assert status['device_storage'] == {
                    'state': expected_state, 'message': expected_devices_next['en'],
                }, case_id
            else:
                assert 'device_storage' not in status, case_id

            listed = vibe_device('vibe device list')
            assert 'restart_to_link' not in listed and 'device_storage' not in listed, case_id
            if expected_list_next is not None:
                assert listed.get('next') == expected_list_next, case_id
            else:
                assert 'next' not in listed, case_id

            # Verify precheck code & CLI error sentence for rows where storage state is diagnosed.
            if not sqlite_fail:
                from vibe.device_storage_state import DeviceStorageState, recheck_state

                with closing(sqlite3.connect(reg)) as db:
                    sampled = DeviceStorageState.from_health(health_payload)
                    rechecked = recheck_state(sampled, db) if sampled.state != 'waiting' else sampled
                if expected_precheck_code is None:
                    assert (
                        reset_active
                        or not isinstance(health_payload, dict)
                        or health_payload.get('device_storage') not in ('ready', 'waiting', 'unusable')
                        or (health_payload.get('device_storage') == 'ready' and not health_payload.get('device_staged_generation'))
                    ), case_id
                else:
                    code, _, reason = expected_precheck_code.partition(':')
                    if rechecked.state == 'unusable':
                        got = ('device_storage_unusable', None)
                    elif rechecked.state == 'waiting' and rechecked.restart_helps:
                        got = ('device_storage_waiting', 'low_space' if rechecked.wait_reason == 'low_space' else None)
                    else:
                        got = ('private_storage_unavailable', None)
                    assert got == (code, reason or None), case_id
                    cli_next = cli_device_channel.next_for_error(
                        None, got[0], {'reason': got[1]} if got[1] else {},
                    )
                    if got[0] == 'private_storage_unavailable':
                        assert 'Restart' not in cli_next and 'restart' not in cli_next, case_id
                    elif got == ('device_storage_waiting', 'low_space'):
                        assert cli_next == cli_device_channel.DEVICE_STORAGE_LOW_SPACE_NEXT, case_id
                    elif got[0] == 'device_storage_waiting':
                        assert cli_next == cli_device_channel.DEVICE_STORAGE_WAITING_NEXT, case_id
                    elif got[0] == 'device_storage_unusable':
                        assert cli_next == cli_device_channel.DEVICE_STORAGE_UNUSABLE_NEXT, case_id

    set_meta(())
    # Switch-off keeps the pre-switch response shape with no device_channel, hint, or device_storage fields.
    from vibe import permissions

    def _offline_permissions(*_args, **_kwargs):
        raise permissions.PermissionsUnavailableError('offline')

    serve(monkeypatch, QUIET_HEALTH)
    with monkeypatch.context() as off:
        off.setattr(device_channel_release, 'SHIPS_V1', False)
        off.setattr(permissions, 'get_current_permissions', _offline_permissions)
        status = status_json(monkeypatch, capsys)
        version = local.get('/api/version', base_url=LOCAL).get_json()
        catalog = local.get('/api/devices', base_url=LOCAL, headers={'Accept-Language': 'en'}).get_json()
        link = local.post(
            routes.REDEEM_PATH,
            base_url=LOCAL,
            json={},
            headers={**headers, 'Authorization': 'Bearer ' + 'x' * 43},
        )
        assert 'device_storage' not in status
        assert version == {'current': '3.2.11'}
        assert 'device_storage' not in catalog and 'device_clear_action' not in catalog
        assert 'device_channel_restart' not in catalog
        assert link.status_code == 503 and link.get_json() == {
            'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0,
        }


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('phase', ['empty-file', 'pair'])
def test_real_waiting_home_carries_restart_sentence_for_both_quiet_and_populated(
    tmp_path, monkeypatch, capsys, tagged_device_seed, request, phase
):
    import main
    from core.handlers import devices

    home, cfg = quiet_home(tmp_path, monkeypatch, tagged_device_seed, request, phase=phase)
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': '3.2.11'})
    monkeypatch.setattr(cli_device_channel, '_service', lambda: devices)
    private = paths.get_mobile_sqlite_path()
    assert private.is_file()
    before_bytes = private.read_bytes()

    with ExitStack() as stack:
        page = _spawn_earlier_page(stack, tmp_path, home)
        monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid(), page.pid])
        stack.callback(
            lambda: runtime.release_service_instance_lock() if runtime.current_process_owns_service_instance() else None
        )
        with measure_device_boundary(label=f'quiet_home[{phase}]') as timing:
            with main._shipping_preparation() as prepare:
                prepare(cfg)
        runtime.mark_service_instance_started()
        timing.assert_within_budget(context=f'quiet_home[{phase}]')
        assert runtime.service_instance_started(os.getpid())
        assert private.read_bytes() == before_bytes

        is_quiet = phase == 'empty-file'
        assert prepare.device_storage.state == 'waiting'
        assert prepare.device_storage.quiet is is_quiet
        assert prepare.device_storage.restart_helps is True
        assert prepare.device_storage.wait_reason is None

        origin, _ = stack.enter_context(serving_prepared_origin(monkeypatch, prepare))
        health = internal_client.health_identity_sync()
        assert health['device_storage'] == 'waiting'
        assert 'device_storage_reason' not in health
        assert restart_hint() == RESTART_SENTENCES

        with httpx.Client(base_url=origin, trust_env=False) as browser:
            version = browser.get('/api/version').json()
            assert version['device_channel'] == 0
            assert version['hint'] == RESTART_SENTENCES

            for lang in ('en', 'zh'):
                catalog = browser.get('/api/devices', headers={'Accept-Language': lang}).json()
                assert catalog['device_storage'] == {'state': 'waiting', 'next': RESTART_SENTENCES[lang]}
                assert 'device_channel_restart' not in catalog

            link = browser.post(routes.REDEEM_PATH, json={}, headers={'Authorization': 'Bearer ' + 'x' * 43})
            assert link.status_code == 503 and link.json() == {
                'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0, 'hint': RESTART_SENTENCES,
            }

        listed = vibe_device('vibe device list')
        assert listed['next'] == cli_device_channel.DEVICE_STORAGE_WAITING_NEXT
        status = status_json(monkeypatch, capsys)
        assert status['device_storage'] == {'state': 'waiting', 'message': RESTART_SENTENCES['en']}


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('phase', ['empty-file', 'pair'])
def test_real_low_space_home_carries_low_space_reason_and_sentence(
    tmp_path, monkeypatch, capsys, tagged_device_seed, request, phase
):
    import main
    from core.handlers import devices
    from storage import device_move_space

    _, cfg = quiet_home(tmp_path, monkeypatch, tagged_device_seed, request, phase=phase)
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': '3.2.11'})
    monkeypatch.setattr(cli_device_channel, '_service', lambda: devices)
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])

    # The worker runs in a subprocess, so exercise _attempt directly and feed its exact
    # DeviceStorageState through the live internal health + HTTP + CLI surfaces.
    monkeypatch.setattr(device_move_space, 'move_has_space', lambda *_a, **_kw: False)
    with ExitStack() as stack:
        stack.callback(
            lambda: runtime.release_service_instance_lock() if runtime.current_process_owns_service_instance() else None
        )
        # Take the real lock + starting phase so _attempt runs the real low_space branch.
        from storage.migrations import alembic_dir
        import time

        def _low_space_prepare(*_a, **_kw):
            reg = paths.get_sqlite_state_path().absolute()
            monkeypatch.setattr(handoff, '_parent', lambda _d: (os.getpid(), 'tok'))
            return handoff._attempt(reg, time.monotonic() + 5.0, False, str(alembic_dir()))

        monkeypatch.setattr(handoff, 'prepare_device_storage', _low_space_prepare)
        with main._shipping_preparation() as prepare:
            prepare(cfg)
        runtime.mark_service_instance_started()

        is_quiet = phase == 'empty-file'
        assert prepare.device_storage.state == 'waiting'
        assert prepare.device_storage.quiet is is_quiet
        assert prepare.device_storage.restart_helps is True
        assert prepare.device_storage.wait_reason == 'low_space'

        origin, _ = stack.enter_context(serving_prepared_origin(monkeypatch, prepare))
        health = internal_client.health_identity_sync()
        assert health['device_storage'] == 'waiting'
        assert health['device_storage_reason'] == 'low_space'
        assert restart_hint() == LOW_SPACE_SENTENCES

        with httpx.Client(base_url=origin, trust_env=False) as browser:
            version = browser.get('/api/version').json()
            assert version['device_channel'] == 0
            assert version['hint'] == LOW_SPACE_SENTENCES

            for lang in ('en', 'zh'):
                catalog = browser.get('/api/devices', headers={'Accept-Language': lang}).json()
                assert catalog['device_storage'] == {'state': 'waiting', 'next': LOW_SPACE_SENTENCES[lang]}

            link = browser.post(routes.REDEEM_PATH, json={}, headers={'Authorization': 'Bearer ' + 'x' * 43})
            assert link.status_code == 503 and link.json() == {
                'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0, 'hint': LOW_SPACE_SENTENCES,
            }

        listed = vibe_device('vibe device list')
        assert listed['next'] == cli_device_channel.DEVICE_STORAGE_LOW_SPACE_NEXT
        status = status_json(monkeypatch, capsys)
        assert status['device_storage'] == {'state': 'waiting', 'message': LOW_SPACE_SENTENCES['en']}


@pytest.mark.no_sqlite_template
def test_a_moved_home_does_not_say_it_and_ready_started_runtime_markers_keep_channel_1(
    tmp_path, monkeypatch, capsys, tagged_device_seed, request
):
    from core.handlers import devices

    _, cfg = quiet_home(tmp_path, monkeypatch, tagged_device_seed, request, phase='empty-file')
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': '3.2.11'})
    monkeypatch.setattr(cli_device_channel, '_service', lambda: devices)

    with serving_paired_origin(monkeypatch, cfg) as (origin, controller):
        assert controller.device_storage.state == 'ready' and not controller.device_storage.quiet
        assert controller.device_storage.wait_reason is None
        assert controller.device_staged_generation
        health = internal_client.health_identity_sync()
        assert 'device_storage_reason' not in health
        assert restart_hint() is None

        with httpx.Client(base_url=origin, trust_env=False) as browser:
            version = browser.get('/api/version').json()
            assert version['device_channel'] == 1 and 'hint' not in version
            for lang in ('en', 'zh'):
                catalog = browser.get('/api/devices', headers={'Accept-Language': lang}).json()
                assert catalog['device_storage'] == {'state': 'ready'}
                assert 'device_channel_restart' not in catalog

        listed = vibe_device('vibe device list')
        assert listed['next'] == cli_device_channel.NO_PHONE_NEXT
        assert 'restart_to_link' not in listed and 'device_storage' not in listed

        status = status_json(monkeypatch, capsys)
        assert 'device_storage' not in status

        # Stated limit (#9b post-reset RESTAGE_KEY and #10 ADDRESS_CUTOFF on a READY-started service):
        # device_listener_ready() and /api/version's device_channel: 1 are unchanged, while
        # Settings > Devices and CLI carry the restart sentence.
        reg = paths.get_sqlite_state_path()
        for key, value in ((RESTAGE_KEY, 'true'), (ADDRESS_CUTOFF, '"2026-12-17T00:00:00+00:00"')):
            with closing(sqlite3.connect(reg)) as db:
                db.execute('DELETE FROM state_meta WHERE key IN (?,?)', (RESTAGE_KEY, ADDRESS_CUTOFF))
                db.execute(
                    'INSERT INTO state_meta(key,value_json,updated_at) VALUES(?,?,CURRENT_TIMESTAMP)',
                    (key, value),
                )
                db.commit()
            with httpx.Client(base_url=origin, trust_env=False) as browser:
                version = browser.get('/api/version').json()
                assert version['device_channel'] == 1 and 'hint' not in version
                for lang in ('en', 'zh'):
                    catalog = browser.get('/api/devices', headers={'Accept-Language': lang}).json()
                    assert catalog['device_storage'] == {'state': 'waiting', 'next': RESTART_SENTENCES[lang]}
            listed = vibe_device('vibe device list')
            assert listed['next'] == cli_device_channel.DEVICE_STORAGE_WAITING_NEXT
            status = status_json(monkeypatch, capsys)
            assert status['device_storage'] == {'state': 'waiting', 'message': RESTART_SENTENCES['en']}


def test_bounded_prepare_preserves_only_low_space_reason_from_worker_reply(monkeypatch):
    from io import StringIO
    import time
    from vibe.device_storage_state import LOW_SPACE, QUIET, QUIET_LOW_SPACE, WAITING

    class _FakeProc:
        def __init__(self, line: str):
            self.stdout = StringIO(line)
            self.stdin = StringIO()
            self._rc = 0

        def wait(self, timeout=None):
            return self._rc

        def poll(self):
            return self._rc

        def kill(self):
            self._rc = -9

    monkeypatch.setattr(runtime, 'current_process_owns_service_instance', lambda: True)
    for line, expected in (
        ('quiet low_space\n', QUIET_LOW_SPACE),
        ('waiting low_space\n', LOW_SPACE),
        ('quiet census\n', QUIET),
        ('waiting lock_held sqlite\n', WAITING),
    ):
        monkeypatch.setattr(handoff.subprocess, 'Popen', lambda *_a, _line=line, **_kw: _FakeProc(_line))
        state, _reason = handoff._bounded_prepare((), False, time.monotonic() + 5.0)
        assert state == expected, line
