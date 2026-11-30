"""A phone already syncing must remain usable with the device channel disabled.

Use real old writers, including their signed pairing association in the main
registry. Reopen *copies* of the same two databases using pre-slice master and
this checkout. A current-version fixture or a schema-only test cannot detect
loss of an old bearer, claim, history frontier or first post-upgrade write.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import ZipFile

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / 'tests/fixtures/released_health_phone.py'
CONTROL = 'e235353b85c7c543a088732d1300c5475a6b8ffe'
RELEASES = ('v3.2.9', 'gh-v3.2.10rc1', 'gh-v3.2.10rc2', 'gh-v3.2.10rc3', 'gh-v3.2.10rc4')


def source(revision, dest):
    if not shutil.which('git') or subprocess.run(
        ['git', 'cat-file', '-e', f'{revision}^{{commit}}'], cwd=ROOT, capture_output=True,
    ).returncode:
        pytest.skip('requires local release history; required in the full-history release guard')
    archive = dest / 'source.zip'
    subprocess.run(['git', 'archive', '--format=zip', '-o', str(archive), revision,
                    'config', 'core', 'vibe', 'storage', 'modules', 'main.py', 'pyproject.toml',
                    'tests/__init__.py', 'tests/ui_server_test_helpers.py', 'tests/test_mobile_health.py',
                    'tests/test_instance_device_registry.py', 'tests/test_remote_access_vibe_cloud.py'],
                   cwd=ROOT, check=True)
    with ZipFile(archive) as bundle:
        bundle.extractall(dest)
    archive.unlink()
    return dest


@pytest.fixture(scope='module')
def control(tmp_path_factory):
    return source(CONTROL, tmp_path_factory.mktemp('pre-slice-master'))


def phone_env(home):
    return {**{k: os.environ[k] for k in ('PATH', 'SYSTEMROOT') if k in os.environ},
           'HOME': str(home), 'USERPROFILE': str(home), 'AVIBE_HOME': str(home / 'instance'),
           **{f'XDG_{k}_HOME': str(home / k.lower()) for k in ('CACHE', 'CONFIG', 'STATE', 'DATA')},
           'CLAUDE_CONFIG_DIR': str(home / '.claude'), 'CODEX_HOME': str(home / '.codex')}


def run_phone(tree, home, phase):
    # No real caller, credentials, IPC routes, CLI profiles or service. An
    # isolated interpreter imports product code only from the selected tree.
    subprocess.run([sys.executable, '-IB', str(PROBE), str(tree), str(home), phase],
                   cwd=home, env=phone_env(home), timeout=90, check=True)


@pytest.mark.parametrize('release', RELEASES)
def test_released_phone_continues_on_the_same_pairing(tmp_path, control, release):
    producer = tmp_path / 'src'
    producer.mkdir()
    original = tmp_path / 'original'
    original.mkdir(mode=0o700)
    run_phone(source(release, producer), original, 'pair')
    outputs = []
    for tree, name in ((control, 'control'), (ROOT, 'candidate')):
        home = tmp_path / name
        shutil.copytree(original, home)
        run_phone(tree, home, 'resume')
        outputs.append(json.loads((home / 'observed.json').read_text()))
    assert outputs[0] == outputs[1]


def test_original_v328_phone_off_matches_master_on_two_copies(tmp_path):
    """Private schema v1 predates binding tickets; exercise the calls it supported."""
    from tests.test_device_cutover_released import args
    old, master, original = (tmp_path/name for name in ('v328','master','original'))
    for path in (old,master,original):
        path.mkdir(mode=0o700)
    source('v3.2.8',old)
    source('d0192ae0236bb5599174ebccb1a24f11c057de15',master)
    subprocess.run(args(old,original,'v1-producer'),cwd=original,env=phone_env(original),check=True,timeout=90)
    outputs = []
    for tree,name in ((master,'control'),(ROOT,'candidate')):
        home = tmp_path/name
        shutil.copytree(original,home)
        subprocess.run(args(tree,home,'v1-off-read'),cwd=home,env=phone_env(home),check=True,timeout=90)
        outputs.append(json.loads((home/'observed.json').read_text()))
    assert outputs[0] == outputs[1]


def test_pre_adoption_live_read_matches_released_command(tmp_path, control):
    producer = tmp_path / 'producer'
    original = tmp_path / 'produced'
    producer.mkdir()
    original.mkdir(mode=0o700)
    run_phone(source(RELEASES[-1],producer),original,'pair')
    outputs = []
    for tree, phase in ((control,'legacy-read'),(ROOT,'channel-read')):
        home = tmp_path / phase
        shutil.copytree(original,home)
        run_phone(tree,home,phase)
        outputs.append(json.loads((home / 'observed.json').read_text()))
    assert outputs[0] == outputs[1]
