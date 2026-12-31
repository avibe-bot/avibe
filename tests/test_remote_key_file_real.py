"""Opt-in: the Remote Access key file with a real avault.

Run with AVIBE_TEST_AVAULT_BINARY=/absolute/released/avault. Everything lies in
the test's own folder; the host's default avault store is never opened.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from config import paths
from config.v2_config import V2Config
from vibe import api, restart_supervisor, system_secrets as system


@pytest.fixture
def sealed(tmp_path, monkeypatch):
    released = os.environ.get('AVIBE_TEST_AVAULT_BINARY')
    if not released:
        pytest.skip('requires an explicit released avault; no installed-runtime fallback')
    assert Path(released).is_absolute() and Path(released).is_file()
    # Tests may only run a helper that lies in their own folder.
    binary = shutil.copy2(released, tmp_path)
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path / 'home'))
    # Whatever asks the ordinary store finds a folder that refuses.
    refusing = tmp_path / 'ordinary'
    refusing.write_text('not a folder')
    monkeypatch.setenv('AVAULT_HOME', str(refusing))
    monkeypatch.setenv('AVAULT_STORE', 'no such store')
    monkeypatch.setattr(api, '_configured_avault_cli_path', lambda: str(binary))
    monkeypatch.setattr(api, '_resolve_avault_cli_path', lambda: str(binary))
    monkeypatch.setattr(api, '_avault_agent_manager', lambda: pytest.fail('asked the resident agent'))
    paths.ensure_data_dirs()
    config = V2Config.default()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled, cloud.instance_id, cloud.backend_url = True, 'inst_fixture', 'https://avibe.bot'
    for item in system.REMOTE_FIELDS:
        setattr(cloud, item.field, 'fixture-' + item.field)
    config.save()
    system.SystemSecretStore(allow_remote_access_sealing=True).put_and_commit(
        {item.key: 'fixture-' + item.field for item in system.REMOTE_FIELDS})
    system.invalidate_remote_access_cache()
    return V2Config.load()


def reopen(config):
    system.invalidate_remote_access_cache()
    return system.resolve_remote_access(config)


def test_seals_and_opens_with_its_own_key_file(sealed):
    text = paths.get_config_path().read_text(encoding='utf-8')
    cloud, status = reopen(sealed)
    key = system.remote_key_home() / 'machine.key'
    assert not status.error and key.stat().st_size == 32
    for item in system.REMOTE_FIELDS:
        assert getattr(cloud, item.field) == 'fixture-' + item.field and 'fixture-' + item.field not in text
    if os.name != 'nt':
        assert stat.S_IMODE(key.stat().st_mode) == 0o600 and stat.S_IMODE(key.parent.stat().st_mode) == 0o700
    else:
        granted = subprocess.run(['icacls', str(key)], capture_output=True, text=True, check=True).stdout
        assert granted.count(':(') == 1, 'only this user may read the key'
    assert restart_supervisor.remote_restart_refusal() is None


def test_a_key_file_cut_short_is_replaced_once_everything_is_sealed_anew(sealed):
    key = system.remote_key_home() / 'machine.key'
    key.write_bytes(key.read_bytes()[:7])
    assert reopen(sealed)[1].state == 'needs_reentry'
    system.SystemSecretStore(allow_remote_access_sealing=True).put_and_commit(
        {item.key: 'again-' + item.field for item in system.REMOTE_FIELDS})
    cloud, status = reopen(V2Config.load())
    assert not status.error and cloud.tunnel_token == 'again-tunnel_token' and key.stat().st_size == 32


def test_a_copied_home_opens_again(sealed):
    """A plain copy: open modes on POSIX, the entries of the new place on Windows."""
    home = system.remote_key_home()
    copy = home.with_name('copied')
    copy.mkdir()
    for path in home.iterdir():
        (copy / path.name).write_bytes(path.read_bytes())
        if os.name != 'nt':
            (copy / path.name).chmod(0o644)
    if os.name != 'nt':
        copy.chmod(0o755)
    shutil.rmtree(home)
    copy.rename(home)
    cloud, status = reopen(sealed)
    assert not status.error and cloud.tunnel_token == 'fixture-tunnel_token'
    system._verify(system._SESSION_KEY, b'fixture')


def test_a_missing_or_foreign_key_is_damage_and_is_never_replaced(sealed):
    key = system.remote_key_home() / 'machine.key'
    original = key.read_bytes()
    key.unlink()
    assert reopen(sealed)[1].state == 'needs_reentry' and not key.exists()
    system._verify(system._SESSION_KEY, b'fixture')  # A new store has another key.
    assert key.read_bytes() != original
    assert reopen(sealed)[1].state == 'needs_reentry'
