"""Live listener readiness proof, /health ACK, version channel, and clean status on staged vs waiting homes."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack, closing
import json
import os
import secrets
import shutil
import socket
import sqlite3
from types import SimpleNamespace

import httpx
import pytest

from config import paths
from config.v2_config import V2Config
from core import device_channel_release
from core.handlers import device_schedule_recovery
from core.scheduled_tasks import ScheduledTaskService
from storage.lock import MigrationFileLock
from tests.fixtures.device_serving_origin import serving_paired_origin, serving_prepared_origin
from vibe import api, cli, device_cutover_handoff as handoff, device_listener_readiness as proof, runtime


def _copy_tagged_home(tmp_path, monkeypatch, tagged_device_seed, phase: str, name: str = 'instance'):
    home = tmp_path / name
    shutil.copytree(tagged_device_seed(phase), home)
    monkeypatch.setenv('AVIBE_HOME', str(home))
    if phase == 'empty-file':
        V2Config.default().save()
    config = V2Config.load()
    assert paths.get_sqlite_state_path().resolve().is_relative_to(home.resolve())
    return home, config


def _assert_no_cutover_status_or_hold_files():
    runtime_dir = paths.get_runtime_dir()
    if runtime_dir.exists():
        names = {entry.name for entry in runtime_dir.iterdir()}
        assert not any('cutover' in name or 'hold' in name for name in names), names


def _status_payload(monkeypatch, capsys) -> dict:
    # Keep unrelated host process discovery out of the test.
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


@pytest.mark.no_sqlite_template
@pytest.mark.asyncio
async def test_staged_listener_proves_health_ack_before_device_dispatch(
    tmp_path, monkeypatch, capsys, tagged_device_seed
):
    _, config = _copy_tagged_home(tmp_path, monkeypatch, tagged_device_seed, 'pair')
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': 'fixture'})  # no release-index network

    with serving_paired_origin(monkeypatch, config) as (origin, controller):
        generation = controller.device_staged_generation
        assert isinstance(generation, str) and len(generation) == 32
        assert controller.device_storage.state == 'ready'
        _assert_no_cutover_status_or_hold_files()

        async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
            plain = await client.get('/health')
            assert plain.status_code == 200
            assert proof.ACK not in plain.headers and proof.LISTENER not in plain.headers

            challenge = secrets.token_hex(16)
            ack = await client.get('/health', headers={proof.CHALLENGE: challenge})
            assert ack.status_code == 200
            listener = ack.headers.get(proof.LISTENER)
            assert listener and len(listener) == 32
            assert ack.headers.get(proof.ACK) == proof._proof(generation, listener, origin, challenge)
            assert ack.headers.get('cache-control') == 'no-store'

            version = (await client.get('/api/version')).json()
            assert version['device_channel'] == 1
            assert 'hint' not in version and 'update_hold' not in version and 'device_upgrade' not in version

        status = _status_payload(monkeypatch, capsys)
        assert 'device_upgrade' not in status and 'device_storage' not in status

        recovery_calls: list[object] = []
        monkeypatch.setattr(
            device_schedule_recovery,
            'recover_paired',
            lambda store: recovery_calls.append(store) or (None, False),
        )

        # Unstaged controller must not pass dispatch readiness or run device recovery.
        unstaged = ScheduledTaskService(SimpleNamespace(device_staged_generation=None, platform_settings_managers={}))
        assert await unstaged._device_dispatch_ready() is False
        await unstaged._reconcile_device_channel()
        assert recovery_calls == []

        # Staged controller without a proving listener must not pass dispatch readiness or run device recovery.
        staged = ScheduledTaskService(SimpleNamespace(device_staged_generation=generation, platform_settings_managers={}))
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as closed_sock, monkeypatch.context() as unproved:
            closed_sock.bind(('127.0.0.1', 0))
            unproved.setenv('VIBE_UI_PORT', str(closed_sock.getsockname()[1]))
            assert await staged._device_dispatch_ready() is False
            await staged._reconcile_device_channel()
            assert recovery_calls == []

        # With the live staged listener answering /health ACK, dispatch readiness proves the generation and dispatches.
        assert await staged._device_dispatch_ready() is True
        staged.start()
        try:
            await asyncio.wait_for(asyncio.shield(staged._mobile_probe), timeout=15)
            assert len(recovery_calls) == 1
        finally:
            await staged.stop()


@pytest.mark.no_sqlite_template
@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['empty-file', 'pair'])
async def test_real_move_stages_listener_without_status_file_or_startup_notice(
    tmp_path, monkeypatch, capsys, tagged_device_seed, phase
):
    home, config = _copy_tagged_home(tmp_path, monkeypatch, tagged_device_seed, phase, name='sealing-instance')
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': 'fixture'})

    with serving_paired_origin(monkeypatch, config) as (origin, controller):
        reg = paths.get_sqlite_state_path()
        assert reg.is_relative_to(home)
        assert controller.device_storage.state == 'ready'
        assert isinstance(controller.device_staged_generation, str) and len(controller.device_staged_generation) == 32
        with closing(sqlite3.connect(reg.as_uri() + '?mode=ro', uri=True)) as db:
            receipt = json.loads(db.execute("SELECT value_json FROM state_meta WHERE key='device.storage.cut.v1'").fetchone()[0])
            assert receipt['phase'] == 'paired'
        _assert_no_cutover_status_or_hold_files()

        async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
            challenge = secrets.token_hex(16)
            ack = await client.get('/health', headers={proof.CHALLENGE: challenge})
            assert ack.status_code == 200
            listener = ack.headers.get(proof.LISTENER)
            assert listener and ack.headers.get(proof.ACK) == proof._proof(
                controller.device_staged_generation, listener, origin, challenge
            )
            version = (await client.get('/api/version')).json()
            assert version['device_channel'] == 1
            assert 'hint' not in version and 'update_hold' not in version and 'device_upgrade' not in version

        status = _status_payload(monkeypatch, capsys)
        assert 'device_upgrade' not in status and 'device_storage' not in status


@pytest.mark.no_sqlite_template
@pytest.mark.asyncio
async def test_unstaged_waiting_home_reports_channel_zero_and_no_health_ack(
    tmp_path, monkeypatch, capsys, tagged_device_seed
):
    import main

    _, config = _copy_tagged_home(tmp_path, monkeypatch, tagged_device_seed, 'pair', name='waiting-instance')
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': 'fixture'})
    monkeypatch.setattr(handoff.processes.psutil, 'pids', lambda: [os.getpid()])
    private = paths.get_mobile_sqlite_path()
    assert private.is_file()
    before_bytes = private.read_bytes()

    with ExitStack() as stack:
        stack.enter_context(MigrationFileLock(private.with_suffix('.migration.lock'), timeout_seconds=0))
        stack.callback(
            lambda: runtime.release_service_instance_lock() if runtime.current_process_owns_service_instance() else None
        )
        with main._shipping_preparation() as prepare:
            prepare(config)
        runtime.mark_service_instance_started()
        assert runtime.service_instance_started(os.getpid())
        assert prepare.device_storage.state == 'waiting' and not prepare.device_storage.quiet
        assert not getattr(prepare, 'device_staged_generation', None)
        assert private.read_bytes() == before_bytes
        _assert_no_cutover_status_or_hold_files()

        origin, controller = stack.enter_context(serving_prepared_origin(monkeypatch, prepare))
        async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
            ack = await client.get('/health', headers={proof.CHALLENGE: secrets.token_hex(16)})
            assert ack.status_code == 200
            assert proof.ACK not in ack.headers and proof.LISTENER not in ack.headers

            version_resp = await client.get('/api/version')
            assert version_resp.status_code == 200
            assert version_resp.headers.get('retry-after') == '2'
            assert version_resp.headers.get('cache-control') == 'no-store'
            version = version_resp.json()
            assert version['device_channel'] == 0
            assert version['hint'] == {
                'key': 'device.storageWaiting',
                'en': 'Restart Avibe once to use phone features.',
                'zh': '重启一次 Avibe，手机功能就能用了。',
            }
            assert 'update_hold' not in version and 'device_upgrade' not in version

        service = ScheduledTaskService(
            SimpleNamespace(device_staged_generation=controller.device_staged_generation, platform_settings_managers={})
        )
        assert await service._device_dispatch_ready() is False

        status = _status_payload(monkeypatch, capsys)
        assert 'device_upgrade' not in status
        assert status['device_storage'] == {
            'state': 'waiting',
            'message': 'Restart Avibe once to use phone features.',
        }
