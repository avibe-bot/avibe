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
from vibe.device_quiet_home import link_refusal_hint, restart_hint
from vibe.device_storage_state import RESTAGE_KEY, UNUSABLE_KEY

RESTART_SENTENCES = {
    'key': 'device.storageWaiting',
    'en': 'Restart Avibe once to use phone features.',
    'zh': '重启一次 Avibe，手机功能就能用了。',
}
LOW_SPACE_SENTENCES = {
    'key': 'device.storageLowSpace',
    'en': 'Not enough disk space for phone features. Free up space, then restart Avibe once.',
    'zh': '磁盘空间不足，手机功能暂时不可用。腾出空间后重启一次 Avibe。',
}
WINDOWS_UNAVAILABLE_SENTENCES = {
    'key': 'device.storageWindowsUnavailable',
    'en': (
        "Alarms, reminders and Health on your iPhone don't work with Avibe on Windows yet. "
        "We're fixing it. Opening Avibe and chatting work as usual."
    ),
    'zh': 'iPhone 上的闹钟、提醒和健康，在 Windows 上暂时还用不了，正在修。打开 Avibe、聊天都不受影响。',
}
UNUSABLE_SENTENCES = {
    'en': "The device data on this Avibe can't be used. Clear it, then link your phone again.",
    'zh': '这个 Avibe 上的设备数据用不了了。清空后重新连接手机即可。',
}
AGENT_RESTART_TAIL = ' Tell the user this; do not restart Avibe yourself.'
RESTART_CLI_NEXT = RESTART_SENTENCES['en'] + AGENT_RESTART_TAIL
LOW_SPACE_CLI_NEXT = LOW_SPACE_SENTENCES['en'] + AGENT_RESTART_TAIL
UNUSABLE_CLI_NEXT = (
    "The device data on this Avibe can't be used. The user clears it in Settings > Devices, then links the "
    "phone again."
)
PHONES_UNAVAILABLE_CLI_NEXT = (
    'Avibe could not check iPhones just now. Try again in a minute; this does not mean no iPhone is linked.'
)
UNAVAILABLE_CLI_NEXT = (
    'Avibe could not do this just now, so this command did nothing: nothing new was sent and nothing changed. '
    'Try once more; if it fails again, tell the user.'
)

# All 96 (start_state x 32 marker sets) state words generated once from origin/master
# (commit 6434e4791a, vibe/device_storage_state.py:recheck_state).
# Bitmask bits: RESTAGE=1, UNUSABLE_KEY=2, INTENT=4, CLEANUP_ONLY=8, ADDRESS_CUTOFF=16.
MASTER_RECHECK_STATE_WORDS = {
    ('ready', 0): 'ready',
    ('ready', 1): 'waiting',
    ('ready', 2): 'waiting',
    ('ready', 3): 'waiting',
    ('ready', 4): 'waiting',
    ('ready', 5): 'waiting',
    ('ready', 6): 'waiting',
    ('ready', 7): 'waiting',
    ('ready', 8): 'waiting',
    ('ready', 9): 'waiting',
    ('ready', 10): 'waiting',
    ('ready', 11): 'waiting',
    ('ready', 12): 'waiting',
    ('ready', 13): 'waiting',
    ('ready', 14): 'waiting',
    ('ready', 15): 'waiting',
    ('ready', 16): 'waiting',
    ('ready', 17): 'waiting',
    ('ready', 18): 'waiting',
    ('ready', 19): 'waiting',
    ('ready', 20): 'waiting',
    ('ready', 21): 'waiting',
    ('ready', 22): 'waiting',
    ('ready', 23): 'waiting',
    ('ready', 24): 'waiting',
    ('ready', 25): 'waiting',
    ('ready', 26): 'waiting',
    ('ready', 27): 'waiting',
    ('ready', 28): 'waiting',
    ('ready', 29): 'waiting',
    ('ready', 30): 'waiting',
    ('ready', 31): 'waiting',
    ('waiting', 0): 'waiting',
    ('waiting', 1): 'waiting',
    ('waiting', 2): 'waiting',
    ('waiting', 3): 'waiting',
    ('waiting', 4): 'waiting',
    ('waiting', 5): 'waiting',
    ('waiting', 6): 'waiting',
    ('waiting', 7): 'waiting',
    ('waiting', 8): 'waiting',
    ('waiting', 9): 'waiting',
    ('waiting', 10): 'waiting',
    ('waiting', 11): 'waiting',
    ('waiting', 12): 'waiting',
    ('waiting', 13): 'waiting',
    ('waiting', 14): 'waiting',
    ('waiting', 15): 'waiting',
    ('waiting', 16): 'waiting',
    ('waiting', 17): 'waiting',
    ('waiting', 18): 'waiting',
    ('waiting', 19): 'waiting',
    ('waiting', 20): 'waiting',
    ('waiting', 21): 'waiting',
    ('waiting', 22): 'waiting',
    ('waiting', 23): 'waiting',
    ('waiting', 24): 'waiting',
    ('waiting', 25): 'waiting',
    ('waiting', 26): 'waiting',
    ('waiting', 27): 'waiting',
    ('waiting', 28): 'waiting',
    ('waiting', 29): 'waiting',
    ('waiting', 30): 'waiting',
    ('waiting', 31): 'waiting',
    ('unusable', 0): 'unusable',
    ('unusable', 1): 'waiting',
    ('unusable', 2): 'unusable',
    ('unusable', 3): 'unusable',
    ('unusable', 4): 'unusable',
    ('unusable', 5): 'waiting',
    ('unusable', 6): 'unusable',
    ('unusable', 7): 'unusable',
    ('unusable', 8): 'unusable',
    ('unusable', 9): 'waiting',
    ('unusable', 10): 'unusable',
    ('unusable', 11): 'unusable',
    ('unusable', 12): 'unusable',
    ('unusable', 13): 'waiting',
    ('unusable', 14): 'unusable',
    ('unusable', 15): 'unusable',
    ('unusable', 16): 'unusable',
    ('unusable', 17): 'waiting',
    ('unusable', 18): 'unusable',
    ('unusable', 19): 'unusable',
    ('unusable', 20): 'unusable',
    ('unusable', 21): 'waiting',
    ('unusable', 22): 'unusable',
    ('unusable', 23): 'unusable',
    ('unusable', 24): 'unusable',
    ('unusable', 25): 'waiting',
    ('unusable', 26): 'unusable',
    ('unusable', 27): 'unusable',
    ('unusable', 28): 'unusable',
    ('unusable', 29): 'waiting',
    ('unusable', 30): 'unusable',
    ('unusable', 31): 'unusable',
}

# All 96 (start_state x 32 marker sets) expected restart_helps bits, written directly from the
# Product Lead / devices lead decisions (not generated from recheck_state):
# - ready start (no marker, mask 0): False — healthy ready state never instructs a restart.
# - ready start (RESTAGE=1 and/or ADDRESS_CUTOFF=16, none of UNUSABLE_KEY=2 / INTENT=4 /
#   CLEANUP_ONLY=8 — masks 1, 16, 17): True — causes #9b and #10 need a restart.
# - ready start (any of UNUSABLE_KEY / INTENT / CLEANUP_ONLY present — remaining 28 masks):
#   False — clear/erase in progress or unusable marker on a ready start says nothing.
# - waiting start (all 32 masks): True when starting from WAITING (passes through unchanged;
#   UNCLASSIFIED_WAITING is checked separately below to stay False across all 32 masks).
# - unusable start (RESTAGE=1 with or without ADDRESS_CUTOFF=16, none of UNUSABLE_KEY / INTENT /
#   CLEANUP_ONLY — masks 1, 17): True — cause #9a (Clear finished and wrote RESTAGE_KEY).
# - unusable start (all other 30 masks): False — either still unusable (remedy is Clear, masks 0/16)
#   or a blocking erase/unusable marker is present (says nothing or Clear).
DECISION_RECHECK_RESTART_HELPS = {
    ('ready', 0): False,
    ('ready', 1): True,
    ('ready', 2): False,
    ('ready', 3): False,
    ('ready', 4): False,
    ('ready', 5): False,
    ('ready', 6): False,
    ('ready', 7): False,
    ('ready', 8): False,
    ('ready', 9): False,
    ('ready', 10): False,
    ('ready', 11): False,
    ('ready', 12): False,
    ('ready', 13): False,
    ('ready', 14): False,
    ('ready', 15): False,
    ('ready', 16): True,
    ('ready', 17): True,
    ('ready', 18): False,
    ('ready', 19): False,
    ('ready', 20): False,
    ('ready', 21): False,
    ('ready', 22): False,
    ('ready', 23): False,
    ('ready', 24): False,
    ('ready', 25): False,
    ('ready', 26): False,
    ('ready', 27): False,
    ('ready', 28): False,
    ('ready', 29): False,
    ('ready', 30): False,
    ('ready', 31): False,
    ('waiting', 0): True,
    ('waiting', 1): True,
    ('waiting', 2): True,
    ('waiting', 3): True,
    ('waiting', 4): True,
    ('waiting', 5): True,
    ('waiting', 6): True,
    ('waiting', 7): True,
    ('waiting', 8): True,
    ('waiting', 9): True,
    ('waiting', 10): True,
    ('waiting', 11): True,
    ('waiting', 12): True,
    ('waiting', 13): True,
    ('waiting', 14): True,
    ('waiting', 15): True,
    ('waiting', 16): True,
    ('waiting', 17): True,
    ('waiting', 18): True,
    ('waiting', 19): True,
    ('waiting', 20): True,
    ('waiting', 21): True,
    ('waiting', 22): True,
    ('waiting', 23): True,
    ('waiting', 24): True,
    ('waiting', 25): True,
    ('waiting', 26): True,
    ('waiting', 27): True,
    ('waiting', 28): True,
    ('waiting', 29): True,
    ('waiting', 30): True,
    ('waiting', 31): True,
    ('unusable', 0): False,
    ('unusable', 1): True,
    ('unusable', 2): False,
    ('unusable', 3): False,
    ('unusable', 4): False,
    ('unusable', 5): False,
    ('unusable', 6): False,
    ('unusable', 7): False,
    ('unusable', 8): False,
    ('unusable', 9): False,
    ('unusable', 10): False,
    ('unusable', 11): False,
    ('unusable', 12): False,
    ('unusable', 13): False,
    ('unusable', 14): False,
    ('unusable', 15): False,
    ('unusable', 16): False,
    ('unusable', 17): True,
    ('unusable', 18): False,
    ('unusable', 19): False,
    ('unusable', 20): False,
    ('unusable', 21): False,
    ('unusable', 22): False,
    ('unusable', 23): False,
    ('unusable', 24): False,
    ('unusable', 25): False,
    ('unusable', 26): False,
    ('unusable', 27): False,
    ('unusable', 28): False,
    ('unusable', 29): False,
    ('unusable', 30): False,
    ('unusable', 31): False,
}

_PRECHECK_NOT_COVERED = object()

QUIET_HEALTH = {'device_storage': 'waiting', 'device_quiet_home': True}
QUIET_LOW_SPACE_HEALTH = {'device_storage': 'waiting', 'device_quiet_home': True, 'device_storage_reason': 'low_space'}
WAITING_HEALTH = {'device_storage': 'waiting'}
LOW_SPACE_HEALTH = {'device_storage': 'waiting', 'device_storage_reason': 'low_space'}
WAITING_NO_RESTART_HEALTH = {'device_storage': 'waiting', 'device_storage_reason': 'no_restart'}
QUIET_NO_RESTART_HEALTH = {'device_storage': 'waiting', 'device_quiet_home': True, 'device_storage_reason': 'no_restart'}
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
    orig_render_status = runtime.render_status
    with monkeypatch.context() as mp:
        mp.setattr(runtime, 'render_status', lambda: orig_render_status(detect_extra_processes=False))
        mp.setattr('vibe.upgrade.blocked_upgrade_for_cli', lambda _v: None)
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
# Settings > Devices (/api/devices en & zh), vibe status, vibe device list, and real
# devices.require_ready_storage(ctx, 'health').
# expected_precheck is either None (returns without raising) or (code, details, exact_cli_next).
CAUSE_TABLE_ROWS = [
    # (case_id, health_payload, meta_keys, reset_active, sqlite_fail, expected_state,
    #  expected_hint, expected_devices_next, expected_list_next, expected_precheck)
    ('1_quiet_census', QUIET_HEALTH, (), False, False, 'waiting',
     RESTART_SENTENCES, RESTART_SENTENCES, RESTART_CLI_NEXT,
     ('device_storage_waiting', None, RESTART_CLI_NEXT)),
    ('2_quiet_low_space', QUIET_LOW_SPACE_HEALTH, (), False, False, 'waiting',
     LOW_SPACE_SENTENCES, LOW_SPACE_SENTENCES, LOW_SPACE_CLI_NEXT,
     ('device_storage_waiting', {'reason': 'low_space'}, LOW_SPACE_CLI_NEXT)),
    ('3_5_6_7b_populated_waiting', WAITING_HEALTH, (), False, False, 'waiting',
     RESTART_SENTENCES, RESTART_SENTENCES, RESTART_CLI_NEXT,
     ('device_storage_waiting', None, RESTART_CLI_NEXT)),
    ('4_populated_low_space', LOW_SPACE_HEALTH, (), False, False, 'waiting',
     LOW_SPACE_SENTENCES, LOW_SPACE_SENTENCES, LOW_SPACE_CLI_NEXT,
     ('device_storage_waiting', {'reason': 'low_space'}, LOW_SPACE_CLI_NEXT)),
    ('7a_waiting_during_reset', WAITING_HEALTH, (), True, False, 'waiting',
     None, None, PHONES_UNAVAILABLE_CLI_NEXT, None),
    ('7a_quiet_during_reset', QUIET_HEALTH, (), True, False, 'waiting',
     None, None, PHONES_UNAVAILABLE_CLI_NEXT, None),
    ('7a_low_space_during_reset', LOW_SPACE_HEALTH, (), True, False, 'waiting',
     None, None, PHONES_UNAVAILABLE_CLI_NEXT, None),
    ('8_unusable', UNUSABLE_HEALTH, (), False, False, 'unusable',
     None, UNUSABLE_SENTENCES, UNUSABLE_CLI_NEXT,
     ('device_storage_unusable', None, UNUSABLE_CLI_NEXT)),
    ('8_unusable_during_reset', UNUSABLE_HEALTH, (), True, False, 'unusable',
     None, None, PHONES_UNAVAILABLE_CLI_NEXT, None),
    ('9a_restage_after_clear', UNUSABLE_HEALTH, (RESTAGE_KEY,), False, False, 'waiting',
     RESTART_SENTENCES, RESTART_SENTENCES, RESTART_CLI_NEXT,
     ('device_storage_waiting', None, RESTART_CLI_NEXT)),
    ('9a_unusable_restage_with_intent', UNUSABLE_HEALTH, (RESTAGE_KEY, INTENT), False, False, 'waiting',
     None, None, PHONES_UNAVAILABLE_CLI_NEXT,
     ('private_storage_unavailable', None, UNAVAILABLE_CLI_NEXT)),
    ('9a_unusable_restage_with_cleanup_only', UNUSABLE_HEALTH, (RESTAGE_KEY, CLEANUP_ONLY), False, False, 'waiting',
     None, None, PHONES_UNAVAILABLE_CLI_NEXT,
     ('private_storage_unavailable', None, UNAVAILABLE_CLI_NEXT)),
    ('9b_restage_on_ready', READY_HEALTH, (RESTAGE_KEY,), False, False, 'waiting',
     RESTART_SENTENCES, RESTART_SENTENCES, RESTART_CLI_NEXT,
     ('device_storage_waiting', None, RESTART_CLI_NEXT)),
    ('10_address_cutoff_on_ready', READY_HEALTH, (ADDRESS_CUTOFF,), False, False, 'waiting',
     RESTART_SENTENCES, RESTART_SENTENCES, RESTART_CLI_NEXT,
     ('device_storage_waiting', None, RESTART_CLI_NEXT)),
    ('11_intent_on_ready', READY_HEALTH, (INTENT,), False, False, 'waiting',
     None, None, PHONES_UNAVAILABLE_CLI_NEXT,
     ('private_storage_unavailable', None, UNAVAILABLE_CLI_NEXT)),
    ('12_cleanup_only_on_ready', READY_HEALTH, (CLEANUP_ONLY,), False, False, 'waiting',
     None, None, PHONES_UNAVAILABLE_CLI_NEXT,
     ('private_storage_unavailable', None, UNAVAILABLE_CLI_NEXT)),
    ('13_unusable_key_on_ready', READY_HEALTH, (UNUSABLE_KEY,), False, False, 'waiting',
     None, None, PHONES_UNAVAILABLE_CLI_NEXT,
     ('private_storage_unavailable', None, UNAVAILABLE_CLI_NEXT)),
    ('14_health_none', None, (), False, False, 'waiting',
     None, None, PHONES_UNAVAILABLE_CLI_NEXT, None),
    ('15a_health_missing_field', {}, (), False, False, 'waiting',
     None, None, PHONES_UNAVAILABLE_CLI_NEXT, None),
    ('15b_ready_without_generation', {'device_storage': 'ready'}, (), False, False, 'waiting',
     None, None, PHONES_UNAVAILABLE_CLI_NEXT,
     ('private_storage_unavailable', None, UNAVAILABLE_CLI_NEXT)),
    ('16_sqlite_busy_in_observed_precheck_not_covered', READY_HEALTH, (), False, True, 'waiting',
     None, None, PHONES_UNAVAILABLE_CLI_NEXT, _PRECHECK_NOT_COVERED),
]


def test_recheck_state_word_and_restart_bit_for_all_96_combinations():
    from vibe.device_storage_state import READY, UNCLASSIFIED_WAITING, UNUSABLE, WAITING, recheck_state

    marker_order = (RESTAGE_KEY, UNUSABLE_KEY, INTENT, CLEANUP_ONLY, ADDRESS_CUTOFF)
    starts = {'ready': READY, 'waiting': WAITING, 'unusable': UNUSABLE}

    class _FakeReg:
        def __init__(self, keys: set[str]):
            self._keys = keys

        def execute(self, _sql, params):
            allowed = set(params)
            return [(k,) for k in self._keys if k in allowed]

    assert len(MASTER_RECHECK_STATE_WORDS) == 96
    assert len(DECISION_RECHECK_RESTART_HELPS) == 96
    assert set(MASTER_RECHECK_STATE_WORDS) == set(DECISION_RECHECK_RESTART_HELPS)
    for (start_name, mask), expected_word in MASTER_RECHECK_STATE_WORDS.items():
        present = {key for bit, key in enumerate(marker_order) if (mask >> bit) & 1}
        got = recheck_state(starts[start_name], _FakeReg(present))
        assert got.state == expected_word, (start_name, mask, present, got)
        assert got.restart_helps is DECISION_RECHECK_RESTART_HELPS[(start_name, mask)], (
            start_name, mask, present, got,
        )
    for mask in range(32):
        present = {key for bit, key in enumerate(marker_order) if (mask >> bit) & 1}
        got = recheck_state(UNCLASSIFIED_WAITING, _FakeReg(present))
        assert got.state == 'waiting' and got.restart_helps is False, (mask, present, got)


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
    from contextlib import nullcontext
    from types import SimpleNamespace
    from core.handlers import device_health_service as health_service, devices
    from storage import device_channel_registry as reg_mod
    from tests.fixtures.registry_positions import prepare_uninspected_main

    _, cfg = quiet_home(tmp_path, monkeypatch, tagged_device_seed, request)
    reg = paths.get_sqlite_state_path()
    prepare_uninspected_main(cfg, reg)
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': '3.2.11'})
    monkeypatch.setattr(cli_device_channel, '_service', lambda: devices)
    # Allow require_ready_storage to reach its real storage check against this test's live SQLite DB.
    monkeypatch.setattr(health_service, 'admitted', lambda _ctx: nullcontext())
    monkeypatch.setattr(health_service, '_session', lambda _reg, _ctx: None)
    monkeypatch.setattr(devices, '_scope', lambda _cfg: ('inst-test', 'bind-test', 'epoch-test'))
    monkeypatch.setattr(reg_mod.device_registry, 'binding_retired', lambda _reg, _binding: False)
    eligible_ctx = SimpleNamespace(
        session_id='ses-test',
        authority=SimpleNamespace(is_remote=False, instance_id='inst-test'),
    )
    local = ui_server.app.test_client()
    headers = csrf_headers(local, LOCAL)
    all_meta = (RESTAGE_KEY, UNUSABLE_KEY, INTENT, CLEANUP_ONLY, ADDRESS_CUTOFF)
    orig_sqlite_connect = sqlite3.connect

    def set_meta(keys):
        with closing(orig_sqlite_connect(reg)) as db:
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
        expected_hint, expected_devices_next, expected_list_next, expected_precheck,
    ) in CAUSE_TABLE_ROWS:
        set_meta(meta_keys)
        with monkeypatch.context() as case_mp:
            serve(case_mp, health_payload)
            case_mp.setattr(binding_admission, 'reset_in_progress', lambda flag=reset_active: flag)
            if sqlite_fail:
                def _busy_ro(target, *a, **kw):
                    if sys._getframe(1).f_code.co_name == '_observed':
                        raise sqlite3.OperationalError('database is locked')
                    return orig_sqlite_connect(target, *a, **kw)

                case_mp.setattr(sqlite3, 'connect', _busy_ro)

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
                    if 'key' in expected_devices_next:
                        expected_storage['key'] = expected_devices_next['key']
                assert catalog['device_storage'] == expected_storage, (case_id, lang)
                assert 'device_channel_restart' not in catalog, case_id
                if expected_state != 'unusable' or expected_devices_next is None:
                    assert catalog.get('device_clear_action') is None, (case_id, lang)

            status = status_json(case_mp, capsys)
            if expected_devices_next is not None:
                assert status['device_storage'] == {
                    'state': expected_state, 'message': expected_devices_next['en'],
                }, case_id
            else:
                assert 'device_storage' not in status, case_id

            listed = vibe_device('vibe device list')
            assert 'restart_to_link' not in listed and 'device_storage' not in listed, case_id
            assert listed.get('next') == expected_list_next, case_id

            # Exercise the real require_ready_storage precheck and assert ONE expected outcome per row.
            # Rows whose failure happens only inside _observed() use _PRECHECK_NOT_COVERED so they
            # never assert a vacuous None from an unaffected registry read.
            if expected_precheck is _PRECHECK_NOT_COVERED:
                continue
            if expected_precheck is None:
                assert devices.require_ready_storage(eligible_ctx, 'health') is None, case_id
            else:
                expected_code, expected_details, expected_cli_next = expected_precheck
                with pytest.raises(MobileError) as raised:
                    devices.require_ready_storage(eligible_ctx, 'health')
                assert (raised.value.code, raised.value.status, raised.value.details) == (
                    expected_code, 503, expected_details,
                ), case_id
                cli_next = cli_device_channel.next_for_error(
                    None, raised.value.code, raised.value.details or {},
                )
                assert cli_next == expected_cli_next, case_id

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
                assert catalog['device_storage'] == {
                    'state': 'waiting', 'next': RESTART_SENTENCES[lang], 'key': RESTART_SENTENCES['key'],
                }
                assert 'device_channel_restart' not in catalog

            link = browser.post(routes.REDEEM_PATH, json={}, headers={'Authorization': 'Bearer ' + 'x' * 43})
            assert link.status_code == 503 and link.json() == {
                'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0, 'hint': RESTART_SENTENCES,
            }

        listed = vibe_device('vibe device list')
        assert listed['next'] == RESTART_CLI_NEXT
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
                assert catalog['device_storage'] == {
                    'state': 'waiting', 'next': LOW_SPACE_SENTENCES[lang], 'key': LOW_SPACE_SENTENCES['key'],
                }

            link = browser.post(routes.REDEEM_PATH, json={}, headers={'Authorization': 'Bearer ' + 'x' * 43})
            assert link.status_code == 503 and link.json() == {
                'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0, 'hint': LOW_SPACE_SENTENCES,
            }

        listed = vibe_device('vibe device list')
        assert listed['next'] == LOW_SPACE_CLI_NEXT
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
                    assert catalog['device_storage'] == {
                        'state': 'waiting', 'next': RESTART_SENTENCES[lang], 'key': RESTART_SENTENCES['key'],
                    }
            listed = vibe_device('vibe device list')
            assert listed['next'] == RESTART_CLI_NEXT
            status = status_json(monkeypatch, capsys)
            assert status['device_storage'] == {'state': 'waiting', 'message': RESTART_SENTENCES['en']}


@pytest.mark.parametrize('on_windows', [True, False], ids=['windows', 'non-windows'])
def test_bounded_prepare_preserves_wait_reasons_from_worker_reply(monkeypatch, on_windows):
    from io import StringIO
    import time
    from tests.fake_pid_helpers import fake_pid
    from vibe import device_storage_state
    from vibe.device_storage_state import (
        LOW_SPACE, QUIET, QUIET_LOW_SPACE, QUIET_NO_RESTART, WAITING, WAITING_NO_RESTART,
    )

    class _FakeProc:
        def __init__(self, lines: str):
            self.stdout = StringIO(lines)
            self.stdin = StringIO()
            self._rc = 0

        def wait(self, timeout=None):
            return self._rc

        def poll(self):
            return self._rc

        def kill(self):
            self._rc = -9

    monkeypatch.setattr(runtime, 'current_process_owns_service_instance', lambda: True)
    monkeypatch.setattr(device_storage_state, '_is_windows', lambda: on_windows)
    for line, expected in (
        ('quiet low_space\n', QUIET_LOW_SPACE),
        ('waiting low_space\n', LOW_SPACE),
        ('quiet handoff_unavailable\n', QUIET_NO_RESTART if on_windows else QUIET),
        ('waiting handoff_unavailable\n', WAITING_NO_RESTART if on_windows else WAITING),
        ('quiet census\n', QUIET),
        ('waiting lock_held sqlite\n', WAITING),
    ):
        monkeypatch.setattr(handoff.subprocess, 'Popen', lambda *_a, _line=line, **_kw: _FakeProc(_line))
        state, _reason = handoff._bounded_prepare((), False, time.monotonic() + 5.0)
        assert state == expected, (on_windows, line)

    # Census refusal with argv_unavailable vs previous_page across both Windows and non-Windows arms.
    pid = fake_pid()
    for word, census_reason, expected in (
        ('quiet', 'argv_unavailable', QUIET_NO_RESTART if on_windows else QUIET),
        ('waiting', 'argv_unavailable', WAITING_NO_RESTART if on_windows else WAITING),
        ('quiet', 'previous_page', QUIET),
        ('waiting', 'previous_page', WAITING),
    ):
        def _fake_drained(_prev, _dl, *, note=handoff._ignore_reason, _r=census_reason):
            gen = handoff.processes.Generation(pid, '1234.5', 'ui', 'python page server')
            note(handoff._WaitReason(_r, gen))
            return False

        monkeypatch.setattr(handoff, '_drained', _fake_drained)
        monkeypatch.setattr(
            handoff.subprocess, 'Popen',
            lambda *_a, _w=word, **_kw: _FakeProc(f'census\n{_w} census\n'),
        )
        state, reason = handoff._bounded_prepare((), False, time.monotonic() + 5.0)
        assert state == expected and reason.code == census_reason, (on_windows, word, census_reason)


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('on_windows', [True, False], ids=['windows', 'non-windows'])
@pytest.mark.parametrize('cause', ['argv_unavailable', 'handoff_unavailable'])
@pytest.mark.parametrize('phase', ['empty-file', 'pair'])
def test_argv_and_handoff_unavailable_split_windows_vs_non_windows_across_all_surfaces(
    tmp_path, monkeypatch, capsys, tagged_device_seed, request, on_windows, cause, phase
):
    """Both non-restartable causes drop restart_helps on Windows only; Mac/Linux keep today's restart path."""
    from contextlib import nullcontext
    from io import StringIO
    from types import SimpleNamespace
    import main
    from core.handlers import device_health_service as health_service, devices
    from storage import device_channel_registry as reg_mod
    from tests.fake_pid_helpers import fake_pid
    from vibe import device_storage_state

    _, cfg = quiet_home(tmp_path, monkeypatch, tagged_device_seed, request, phase=phase)
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': '3.3.0'})
    monkeypatch.setattr(cli_device_channel, '_service', lambda: devices)
    monkeypatch.setattr(device_storage_state, '_is_windows', lambda: on_windows)
    monkeypatch.setattr(health_service, 'admitted', lambda _ctx: nullcontext())
    monkeypatch.setattr(health_service, '_session', lambda _reg, _ctx: None)
    monkeypatch.setattr(devices, '_scope', lambda _cfg: ('inst-test', 'bind-test', 'epoch-test'))
    monkeypatch.setattr(reg_mod.device_registry, 'binding_retired', lambda _reg, _binding: False)
    eligible_ctx = SimpleNamespace(
        session_id='ses-test',
        authority=SimpleNamespace(is_remote=False, instance_id='inst-test'),
    )
    is_quiet = phase == 'empty-file'
    word = 'quiet' if is_quiet else 'waiting'

    class _FakeProc:
        def __init__(self, lines: str):
            self.stdout = StringIO(lines)
            self.stdin = StringIO()
            self._rc = 0

        def wait(self, timeout=None):
            return self._rc

        def poll(self):
            return self._rc

        def kill(self):
            self._rc = -9

    if cause == 'argv_unavailable':
        pid = fake_pid()
        gen = handoff.processes.Generation(pid, '1234.5', 'ui', 'process command unreadable')
        monkeypatch.setattr(
            handoff, '_drained',
            lambda _prev, _dl, *, note=handoff._ignore_reason: (note(handoff._WaitReason('argv_unavailable', gen)), False)[1],
        )
        worker_reply = f'census\n{word} census\n'
    else:
        worker_reply = f'{word} handoff_unavailable\n'
    monkeypatch.setattr(handoff.subprocess, 'Popen', lambda *_a, **_kw: _FakeProc(worker_reply))

    with ExitStack() as stack:
        stack.callback(
            lambda: runtime.release_service_instance_lock() if runtime.current_process_owns_service_instance() else None
        )
        with main._shipping_preparation() as prepare:
            prepare(cfg)
        runtime.mark_service_instance_started()

        if on_windows:
            expected_state = (
                device_storage_state.QUIET_NO_RESTART if is_quiet else device_storage_state.WAITING_NO_RESTART
            )
            assert prepare.device_storage == expected_state
            assert prepare.device_storage.restart_helps is False
            assert prepare.device_storage.wait_reason == 'no_restart'
        else:
            expected_state = device_storage_state.QUIET if is_quiet else device_storage_state.WAITING
            assert prepare.device_storage == expected_state
            assert prepare.device_storage.restart_helps is True
            assert prepare.device_storage.wait_reason is None

        origin, _ = stack.enter_context(serving_prepared_origin(monkeypatch, prepare))
        health = internal_client.health_identity_sync()
        assert health['device_storage'] == 'waiting'
        assert bool(health.get('device_quiet_home')) is is_quiet
        if on_windows:
            assert health['device_storage_reason'] == 'no_restart'
        else:
            assert 'device_storage_reason' not in health

        with httpx.Client(base_url=origin, trust_env=False) as browser:
            version = browser.get('/api/version').json()
            assert version['device_channel'] == 0
            if on_windows:
                assert 'hint' not in version
                assert restart_hint() is None
            else:
                assert version['hint'] == RESTART_SENTENCES
                assert restart_hint() == RESTART_SENTENCES

            expected_sentences = WINDOWS_UNAVAILABLE_SENTENCES if on_windows else RESTART_SENTENCES
            assert link_refusal_hint() == expected_sentences
            for lang in ('en', 'zh'):
                catalog = browser.get('/api/devices', headers={'Accept-Language': lang}).json()
                assert catalog['device_storage'] == {
                    'state': 'waiting', 'next': expected_sentences[lang], 'key': expected_sentences['key'],
                }
                assert 'device_channel_restart' not in catalog

            link = browser.post(routes.REDEEM_PATH, json={}, headers={'Authorization': 'Bearer ' + 'x' * 43})
            assert link.status_code == 503 and link.json() == {
                'ok': False,
                'code': 'device_channel_not_ready',
                'device_channel': 0,
                'hint': expected_sentences,
            }

        expected_cli_next = WINDOWS_UNAVAILABLE_SENTENCES['en'] if on_windows else RESTART_CLI_NEXT
        assert vibe_device('vibe device list')['next'] == expected_cli_next
        assert status_json(monkeypatch, capsys)['device_storage'] == {
            'state': 'waiting', 'message': expected_sentences['en'],
        }

        with pytest.raises(MobileError) as raised:
            devices.require_ready_storage(eligible_ctx, 'health')
        expected_details = {'reason': 'windows_unavailable'} if on_windows else None
        assert (raised.value.code, raised.value.status, raised.value.details) == (
            'device_storage_waiting', 503, expected_details,
        )
        assert cli_device_channel.next_for_error(None, raised.value.code, raised.value.details or {}) == expected_cli_next

        class _NotReadyService:
            def invocation(self):
                return eligible_ctx

            def health_status(self, _ctx):
                raise MobileError('device_channel_not_ready', 503)

        with monkeypatch.context() as mp:
            mp.setattr(cli_device_channel, '_service', lambda: _NotReadyService())
            not_ready_out = vibe_device('vibe device health status')
            assert not_ready_out['ok'] is False and not_ready_out['code'] == 'device_channel_not_ready'
            assert 'reason' not in not_ready_out
            if on_windows:
                assert not_ready_out['next'] == WINDOWS_UNAVAILABLE_SENTENCES['en']
            else:
                assert not_ready_out['next'] == cli_device_channel.ERROR_NEXT['device_channel_not_ready']


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize('on_windows', [True, False], ids=['windows', 'non-windows'])
@pytest.mark.parametrize(
    ('health_payload', 'is_quiet'),
    [(QUIET_NO_RESTART_HEALTH, True), (WAITING_NO_RESTART_HEALTH, False)],
    ids=['quiet-no-restart', 'waiting-no-restart'],
)
def test_no_restart_health_payload_suppresses_bar_and_never_leaks_windows_copy_off_windows(
    tmp_path, monkeypatch, capsys, tagged_device_seed, request, on_windows, health_payload, is_quiet
):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from core.handlers import device_health_service as health_service, devices
    from storage import device_channel_registry as reg_mod
    from tests.fixtures.registry_positions import prepare_uninspected_main
    from vibe import device_storage_state

    _, cfg = quiet_home(tmp_path, monkeypatch, tagged_device_seed, request)
    reg = paths.get_sqlite_state_path()
    prepare_uninspected_main(cfg, reg)
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': '3.3.0'})
    monkeypatch.setattr(cli_device_channel, '_service', lambda: devices)
    monkeypatch.setattr(device_storage_state, '_is_windows', lambda: on_windows)
    monkeypatch.setattr(health_service, 'admitted', lambda _ctx: nullcontext())
    monkeypatch.setattr(health_service, '_session', lambda _reg, _ctx: None)
    monkeypatch.setattr(devices, '_scope', lambda _cfg: ('inst-test', 'bind-test', 'epoch-test'))
    monkeypatch.setattr(reg_mod.device_registry, 'binding_retired', lambda _reg, _binding: False)
    eligible_ctx = SimpleNamespace(
        session_id='ses-test',
        authority=SimpleNamespace(is_remote=False, instance_id='inst-test'),
    )
    local = ui_server.app.test_client()
    headers = csrf_headers(local, LOCAL)

    serve(monkeypatch, health_payload)
    observed = device_storage_state.current_state()
    assert observed.state == 'waiting' and observed.quiet is is_quiet
    assert observed.restart_helps is False and observed.wait_reason == 'no_restart'
    # Recheck preserves no_restart state across all 32 state_meta marker combinations.
    marker_order = (RESTAGE_KEY, UNUSABLE_KEY, INTENT, CLEANUP_ONLY, ADDRESS_CUTOFF)
    for mask in range(32):
        present = {key for bit, key in enumerate(marker_order) if (mask >> bit) & 1}
        got = device_storage_state.recheck_state(
            observed,
            SimpleNamespace(execute=lambda _sql, params, p=present: [(k,) for k in p if k in set(params)]),
        )
        assert got == observed

    # Top-of-page bar (/api/version hint) is OFF when restart_helps is False.
    assert restart_hint() is None
    version = local.get('/api/version', base_url=LOCAL).get_json()
    assert version['device_channel'] == 0 and 'hint' not in version

    # 503 phone-link refusal: Windows sentence on Windows only; no hint on non-Windows.
    expected_refusal_hint = WINDOWS_UNAVAILABLE_SENTENCES if on_windows else None
    assert link_refusal_hint() == expected_refusal_hint
    link = local.post(
        routes.REDEEM_PATH,
        base_url=LOCAL,
        json={},
        headers={**headers, 'Authorization': 'Bearer ' + 'x' * 43},
    )
    expected_link = {'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0}
    if expected_refusal_hint is not None:
        expected_link['hint'] = expected_refusal_hint
    assert link.status_code == 503 and link.get_json() == expected_link

    # Settings > Devices: Windows sentence on Windows; no Windows sentence off Windows.
    for lang in ('en', 'zh'):
        catalog = local.get('/api/devices', base_url=LOCAL, headers={'Accept-Language': lang}).get_json()
        expected_storage = {'state': 'waiting'}
        if on_windows:
            expected_storage['next'] = WINDOWS_UNAVAILABLE_SENTENCES[lang]
            expected_storage['key'] = WINDOWS_UNAVAILABLE_SENTENCES['key']
        assert catalog['device_storage'] == expected_storage
        assert 'device_channel_restart' not in catalog
        assert catalog.get('device_clear_action') is None

    # CLI vibe status and vibe device list: exact Windows sentence (no restart tail) on Windows only.
    status = status_json(monkeypatch, capsys)
    if on_windows:
        assert status['device_storage'] == {'state': 'waiting', 'message': WINDOWS_UNAVAILABLE_SENTENCES['en']}
    else:
        assert 'device_storage' not in status

    listed = vibe_device('vibe device list')
    assert 'device_storage' not in listed
    assert listed['next'] == (WINDOWS_UNAVAILABLE_SENTENCES['en'] if on_windows else PHONES_UNAVAILABLE_CLI_NEXT)

    # CLI precheck (require_ready_storage): Windows sentence on Windows; generic unavailable off Windows.
    with pytest.raises(MobileError) as raised:
        devices.require_ready_storage(eligible_ctx, 'health')
    if on_windows:
        assert (raised.value.code, raised.value.status, raised.value.details) == (
            'device_storage_waiting', 503, {'reason': 'windows_unavailable'},
        )
        assert cli_device_channel.next_for_error(None, raised.value.code, raised.value.details) == (
            WINDOWS_UNAVAILABLE_SENTENCES['en']
        )
    else:
        assert (raised.value.code, raised.value.status, raised.value.details) == (
            'private_storage_unavailable', 503, None,
        )
        assert cli_device_channel.next_for_error(None, raised.value.code, {}) == UNAVAILABLE_CLI_NEXT

    # CLI direct device_channel_not_ready refusal (cli_device_channel.py:704): never gives false restart advice.
    class _NotReadyService:
        def invocation(self):
            return eligible_ctx

        def health_status(self, _ctx):
            raise MobileError('device_channel_not_ready', 503)

    with monkeypatch.context() as mp:
        mp.setattr(cli_device_channel, '_service', lambda: _NotReadyService())
        not_ready_out = vibe_device('vibe device health status')
        assert not_ready_out['ok'] is False and not_ready_out['code'] == 'device_channel_not_ready'
        assert 'reason' not in not_ready_out
        assert not_ready_out['next'] == (
            WINDOWS_UNAVAILABLE_SENTENCES['en'] if on_windows else UNAVAILABLE_CLI_NEXT
        )

    # During reset_in_progress(), Windows sentence is suppressed on every surface too.
    with monkeypatch.context() as reset_mp:
        reset_mp.setattr(binding_admission, 'reset_in_progress', lambda: True)
        assert restart_hint() is None and link_refusal_hint() is None
        assert local.get('/api/version', base_url=LOCAL).get_json().get('hint') is None
        reset_link = local.post(
            routes.REDEEM_PATH,
            base_url=LOCAL,
            json={},
            headers={**headers, 'Authorization': 'Bearer ' + 'x' * 43},
        )
        assert reset_link.status_code == 503 and reset_link.get_json() == {
            'ok': False, 'code': 'device_channel_not_ready', 'device_channel': 0,
        }
        assert local.get('/api/devices', base_url=LOCAL, headers={'Accept-Language': 'en'}).get_json()[
            'device_storage'
        ] == {'state': 'waiting'}
        assert 'device_storage' not in status_json(reset_mp, capsys)
        assert vibe_device('vibe device list')['next'] == PHONES_UNAVAILABLE_CLI_NEXT
        assert devices.require_ready_storage(eligible_ctx, 'health') is None
        reset_mp.setattr(cli_device_channel, '_service', lambda: _NotReadyService())
        reset_not_ready = vibe_device('vibe device health status')
        assert reset_not_ready['next'] == UNAVAILABLE_CLI_NEXT
