"""Fetch pinned distributions, populate the packaged engine cache, then cut off egress."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

OLD = '3.2.15rc30'
NEW = OLD + '+trial'
DIGESTS = {
    OLD: 'a49fea354897fd8cc15fb3407fe8469ac45ac6183f9436867108e8189348e40a',
    NEW: '069f6e6046497baf461112173cc229234acdf5758ac4519ad42cf8b6a7657a96',
}
TRIAL_SOURCE = '8360bc95a5adea16f1cdd83149b1eb46f21ee0ee'
ARCHIVE = '6afc8c346b33bd09bf55337d1edfc1650053994401b8b7f7226dbd562b1ae04a'


def record(event, **data):
    line = json.dumps(dict(event=event, **data), separators=(',', ':'))
    with Path(os.environ['RECORD']).open('a') as fp:
        print(line, file=fp)
    print(line, flush=True)


def wheel(root, version):
    return root / f'avibe_os-{version}-py3-none-any.whl'


def verify(path, expected):
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    record('sha256', file=path.name, digest=actual)
    if actual != expected:
        raise ValueError('unexpected digest')


def main():
    if (os.getenv('GITHUB_ACTIONS') != 'true' or os.getenv('DIAGNOSTIC_RUNNER') != 'github-hosted'
            or os.getenv('GITHUB_REF') != 'refs/heads/diag/row10-waiting-across-versions' or not __debug__):
        raise SystemExit('Only for the hosted diagnostic branch')
    repo = Path.cwd()
    tmp = Path(os.environ['RUNNER_TEMP']).resolve()
    os.environ['RECORD'] = str(tmp / 'waiting.jsonl')
    record('inputs', probe=os.environ['GITHUB_SHA'], trial_source=TRIAL_SOURCE, artifact=17958703020)
    root = Path(tempfile.mkdtemp(dir=tmp, prefix='wt'))
    for directory in ['home', 'state', 'work', 'tmp', 'home/config', 'home/cache', 'home/data', 'home/state']:
        (root / directory).mkdir()
    old, new = (wheel(root, v) for v in (OLD, NEW))
    subprocess.run(['curl', '-fsSL', '--retry', '3', '-o', old,
                    f'https://github.com/avibe-bot/avibe/releases/download/gh-v{OLD}/{old.name}'], check=True)
    assert old.stat().st_size == 27616586
    verify(old, DIGESTS[OLD])
    archive = tmp / 'trial.zip'
    verify(archive, ARCHIVE)
    with zipfile.ZipFile(archive) as z:
        member, = [m for m in z.namelist() if Path(m).name == new.name]
        new.write_bytes(z.read(member))
    verify(new, DIGESTS[NEW])
    with zipfile.ZipFile(old) as a, zipfile.ZipFile(new) as b:
        pin = 'vibe/model_hub_runtime/cliproxyapi_manifest.json'
        assert a.read(pin) == b.read(pin)
        (root / 'catalog.json').write_bytes(a.read('vibe/data/backend_models.json'))
    (root / 'models.json').write_text('{}')
    subprocess.run([sys.executable, '-m', 'venv', root / 'env'], check=True)
    bins = root / 'env/bin'
    python = bins / 'python'
    subprocess.run([python, '-m', 'pip', 'install', '--disable-pip-version-check', '--quiet', old, 'psutil'], check=True)
    env = dict(HOME=root / 'home', AVIBE_HOME=root / 'state', TMPDIR=root / 'tmp', SHELL='/bin/bash',
               PATH=f'{bins}:/usr/bin:/bin:/usr/sbin:/sbin', LANG='C.UTF-8', RECORD=os.environ['RECORD'],
               GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0', PYTHONUTF8='1', NO_PROXY='127.0.0.1,localhost',
               AVIBE_BACKEND_MODEL_CATALOG_URL=(root / 'catalog.json').as_uri(),
               AVIBE_MODELS_DEV_URL=(root / 'models.json').as_uri(), VIBE_STARTUP_DEPENDENCY_RECONCILE='0',
               VIBE_INSTALL_SKIP_ASKILL='1', VIBE_ASKILL_AUTO_UPDATE='0', VIBE_MODEL_HUB_ENABLED='1')
    for kind in ('config', 'cache', 'data', 'state'):
        env[f'XDG_{kind.upper()}_HOME'] = root / 'home' / kind
    for dep in ('SHOW_RUNTIME', 'TMUX', 'GIT', 'RIPGREP', 'VOICE_CODEC', 'CLOUDFLARED', 'MODEL_HUB_ENGINE'):
        env[f'VIBE_{dep}_OFFLINE'] = '1'
    for script in Path(__file__).parent.glob('*.py'):
        shutil.copyfile(script, root / script.name)
    # Same packaged cache path as the service acceptance suite. No browser or service yet.
    subprocess.run([python, '-B', 'drive.py', 'cache'], env=env, cwd=root, check=True)
    subprocess.run(['bash', repo / 'scripts/ci_loopback_only.sh', '/usr/bin/env', '-i',
                    *(f'{k}={v}' for k, v in env.items()), python, '-uB', 'drive.py', 'check'],
                   cwd=root, check=True, stderr=subprocess.DEVNULL)


if __name__ == '__main__':
    main()
