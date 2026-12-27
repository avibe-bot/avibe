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
NEW = '3.2.15rc31'
DIGESTS = {
    OLD: 'a49fea354897fd8cc15fb3407fe8469ac45ac6183f9436867108e8189348e40a',
    NEW: 'f1678cbc2692c251052215a4d57bb929b34718e29bb2dbad6154bb4efb152fae',
}
SIZES = {OLD: 27616586, NEW: 27651469}
NEW_SOURCE = 'd890c3fad96ad90d478e42beb3bdf886eca32bdf'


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
    record('inputs', probe=os.environ['GITHUB_SHA'], new_source=NEW_SOURCE, releases=['gh-v' + OLD, 'gh-v' + NEW])
    root = Path(tempfile.mkdtemp(dir=tmp, prefix='wt'))
    for directory in ['home', 'state', 'work', 'tmp', 'home/config', 'home/cache', 'home/data', 'home/state']:
        (root / directory).mkdir()
    old, new = (wheel(root, v) for v in (OLD, NEW))
    # Both sides are the published wheels, fetched by tag and bound by size and digest.
    for version, path in ((OLD, old), (NEW, new)):
        subprocess.run(['curl', '-fsSL', '--retry', '3', '-o', path,
                        f'https://github.com/avibe-bot/avibe/releases/download/gh-v{version}/{path.name}'], check=True)
        assert path.stat().st_size == SIZES[version]
        verify(path, DIGESTS[version])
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
