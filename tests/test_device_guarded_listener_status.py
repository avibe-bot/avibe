"""Guarded update diagnostics through a real released file, IPC and page listener."""
import asyncio
import json
import os
import secrets
import subprocess
import sys
from contextlib import ExitStack
from types import SimpleNamespace

import httpx
import pytest

from config.v2_config import V2Config
from core import device_channel_release
from core.scheduled_tasks import ScheduledTaskService
from tests.fixtures.device_serving_origin import serving_paired_origin
from tests.test_device_legacy_cut import released_home
from vibe import api, cli, device_cutover_handoff as handoff, device_listener_readiness as proof, runtime


@pytest.mark.no_sqlite_template
@pytest.mark.asyncio
@pytest.mark.parametrize('replacement', [None, 'other-reason', 'other-start'])
async def test_guarded_start_retires_wait_without_a_status_or_version_read(tmp_path, monkeypatch, capsys, replacement):
    released_home(tmp_path, 'v3.2.10', monkeypatch, 'released_health_phone.py', 'empty-file')
    config = V2Config.default()
    config.save()
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', True)
    monkeypatch.setattr(api, 'get_version_info', lambda: {'current': 'fixture'})  # no release-index network
    with ExitStack() as stack:
        origin, controller = stack.enter_context(serving_paired_origin(monkeypatch, config))
        path = handoff._status_path()
        record = path.read_bytes()
        assert json.loads(record)['reason'] == 'waiting_for_new_listener'
        assert handoff.cut_state() == 'paired'
        async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
            ack = await client.get('/health', headers={proof.CHALLENGE: secrets.token_hex(16)})
            assert ack.headers[proof.ACK] and path.read_bytes() == record  # sending an ack alone is not proof
            if replacement == 'other-reason':
                handoff._status('installer_busy')
            elif replacement == 'other-start':
                env = {key: os.environ[key] for key in ('AVIBE_HOME', 'HOME', 'PATH', 'TMPDIR', 'SYSTEMROOT') if key in os.environ}
                child = stack.enter_context(subprocess.Popen([sys.executable, '-Bc',
                    "import sys; from vibe.device_cutover_handoff import _status; _status('waiting_for_new_listener'); "
                    "print('published', flush=True); sys.stdin.readline()"], env=env, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, text=True))
                stack.callback(child.stdin.close)
                assert child.stdout.readline().strip() == 'published'
                assert json.loads(path.read_bytes())['writer_pid'] == child.pid
            if replacement:
                current = path.read_bytes()
                assert current != record
            service = ScheduledTaskService(SimpleNamespace(device_staged_generation=controller.device_staged_generation,
                                                           platform_settings_managers={}))
            service.start()
            try:
                await asyncio.wait_for(asyncio.shield(service._mobile_probe), timeout=15)
                if replacement:
                    assert path.read_bytes() == current
                    assert (await client.get('/api/version')).json()['device_channel'] == 1
                    return
                assert not path.exists()
                assert (await client.get('/api/version')).json()['device_channel'] == 1
                # Keep the unrelated legacy process inventory off the host.
                monkeypatch.setattr(cli, '_render_status', lambda: runtime.render_status(detect_extra_processes=False))
                capsys.readouterr()
                assert cli.cmd_status() == 0
                assert json.loads(capsys.readouterr().out).get('device_upgrade') is None
            finally:
                await service.stop()
