"""Provision isolated native runners. No publication; the trial uses only its host's bundle."""
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

assert os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ['GITHUB_REF'] == 'refs/heads/ci/published-pages'
REPO = Path.cwd()
TMP = Path(os.environ['RUNNER_TEMP']).resolve()
HEAD = os.environ['SOURCE_REVISION']
DIGEST = os.environ['TARGET_DIGEST']
BUNDLE = 'f9589924fdc046e6011bfb7ceb5d90ae8564125d'
PIN = 'f1678cbc2692c251052215a4d57bb929b34718e29bb2dbad6154bb4efb152fae'
ASSETS = {
    'linux-x64': ('17929039210', '8c6ceaeb92bd6659e4670cb20b61f4eff44c614cf28d81ddb5725755048edaa6'),
    'darwin-arm64': ('17929356174', 'f80f7fdf472d78cf95d80e9cfe4de3ad33fb9abcae5056d4dc2dfb9745577fc6'),
    'win32-x64': ('17929057329', '46633d1b520d5655eba3d7f2eb06631b5f9005e5821dc49d6a79a6df310172dd'),
}
TARGET = sys.platform + ('-arm64' if platform.machine().lower() in ('arm64', 'aarch64') else '-x64')
ARCHIVE = TMP / f'vibe-show-runtime-node-{TARGET}.tgz'


def run(*cmd, **options):
    subprocess.run(cmd, check=True, **options)


def asset():
    id_, digest = ASSETS[TARGET]
    repo = 'repos/avibe-bot/vibe-show-runtime'
    def tree(commit):
        return subprocess.check_output(['gh', 'api', f'{repo}/git/commits/{commit}', '--jq', '.tree.sha']).strip()
    assert tree('5914f220687ec35b875f190b90d1bfb7f086a5a3') == tree(BUNDLE)
    path = TMP / 'native.zip'
    with path.open('wb') as f:
        run('gh', 'api', f'{repo}/actions/artifacts/{id_}/zip', stdout=f)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    with zipfile.ZipFile(path) as z:
        member, = [m for m in z.namelist() if Path(m).name == ARCHIVE.name]
        ARCHIVE.write_bytes(z.read(member))
    print('native bundle verified', TARGET, BUNDLE)


def published(root, number, digest):
    wheel = root / f'avibe_os-3.2.15rc{number}-py3-none-any.whl'
    run('curl', '-fsSL', '--retry', '2', '-o', wheel,
        f'https://github.com/avibe-bot/avibe/releases/download/gh-v3.2.15rc{number}/{wheel.name}')
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == digest
    print('verified published wheel', number, digest)
    return wheel


def build(root, old):
    product = REPO / 'product'
    assert subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=product, text=True).strip() == HEAD
    assert json.loads((product / 'scripts/show_runtime_source_pin.json').read_text())['commit'] == BUNDLE
    with zipfile.ZipFile(old) as z:
        data = json.loads(z.read('vibe/show_runtime_manifest.json'))
    entry = data['archives'][TARGET]
    assert ARCHIVE.name == entry['name']
    digest = hashlib.sha256(ARCHIVE.read_bytes()).hexdigest()
    entry.update(size=ARCHIVE.stat().st_size, sha256=digest,
                 url='https://github.com/avibe-bot/avibe/releases/download/fixture-'+HEAD+'/'+ARCHIVE.name)
    data['runtime_version'] = data['runtime_source']['ref'] = BUNDLE
    (product / 'vibe/show_runtime_manifest.json').write_text(json.dumps(data))
    shutil.copyfile(ARCHIVE, root / 'bundles' / (digest + '.tgz'))
    version = '3.2.15rc32+trial'
    env = dict(os.environ, PYTHONUTF8='1', SETUPTOOLS_SCM_PRETEND_VERSION=version, SETUPTOOLS_SCM_PRETEND_VERSION_FOR_AVIBE_OS=version)
    run(sys.executable, '-m', 'build', '--wheel', '--outdir', root, cwd=product, env=env)
    assert (root / f'avibe_os-{version}-py3-none-any.whl').is_file()
    print('trial source', HEAD)


def check():
    root = Path(tempfile.mkdtemp(dir=TMP, prefix='pc')).resolve()
    for directory in ['home', 'state', 'work', 'tmp', 'bundles', 'home/config', 'home/data', 'home/cache']:
        (root / directory).mkdir()
    (root / 'isolated').touch(exist_ok=False)
    old = published(root, 31, PIN)
    if DIGEST == 'trial':
        build(root, old)
    else:
        published(root, 32, DIGEST)
    run(sys.executable, '-m', 'venv', root / 'env')
    bins = root / ('env/Scripts' if os.name == 'nt' else 'env/bin')
    python = bins / ('python.exe' if os.name == 'nt' else 'python')
    run(python, '-m', 'pip', 'install', '--disable-pip-version-check', '--quiet', old, 'psutil')
    if os.name == 'nt':
        # Do not replace files loaded by a running Windows process. Swap wheel launchers, not homes.
        run(sys.executable, '-m', 'venv', root / 'next')
        target, = root.glob('avibe_os-3.2.15rc32*-py3-none-any.whl')
        run(root / 'next/Scripts/python.exe', '-m', 'pip', 'install', '--disable-pip-version-check', '--quiet', target, 'psutil')
    script = root / 'drive.py'
    shutil.copyfile(REPO / '.github/published/drive.py', script)
    run(python, '-X', 'utf8', script, 'prepare', REPO, TARGET, cwd=root)
    base = ['SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT', 'SYSTEMDRIVE', 'PROGRAMFILES', 'PROGRAMFILES(X86)',
            'PROGRAMDATA', 'PROCESSOR_ARCHITECTURE', 'NUMBER_OF_PROCESSORS', 'OS', 'USERNAME', 'USER', 'LOGNAME']
    env = {k: os.environ[k] for k in base if k in os.environ}
    paths = [str(bins), str(Path(shutil.which('node')).parent)]
    if os.name == 'nt':
        paths.extend([os.environ['SYSTEMROOT'] + '\\System32', os.environ['SYSTEMROOT'], str(Path(shutil.which('git')).parent)])
    else:
        paths.extend(['/usr/bin', '/bin', '/usr/sbin', '/sbin'])
        env['SHELL'] = '/bin/bash'
    env.update(PATH=os.pathsep.join(paths), HOME=str(root / 'home'), USERPROFILE=str(root / 'home'), AVIBE_HOME=str(root / 'state'),
               TMPDIR=str(root / 'tmp'), TMP=str(root / 'tmp'), TEMP=str(root / 'tmp'), APPDATA=str(root / 'home/config'),
               LOCALAPPDATA=str(root / 'home/data'), XDG_CONFIG_HOME=str(root / 'home/config'), XDG_CACHE_HOME=str(root / 'home/cache'),
               XDG_DATA_HOME=str(root / 'home/data'), XDG_STATE_HOME=str(root / 'home/state'), PYTHONUTF8='1',
               LANG='en_US.UTF-8' if sys.platform == 'darwin' else 'C.UTF-8', GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0',
               VIBE_STARTUP_DEPENDENCY_RECONCILE='0', VIBE_INSTALL_SKIP_ASKILL='1', VIBE_ASKILL_AUTO_UPDATE='0',
               VIBE_MODEL_HUB_ENABLED='1', PLAYWRIGHT_BROWSERS_PATH=str(TMP / 'browsers'))
    for dep in ('SHOW_RUNTIME', 'TMUX', 'GIT', 'RIPGREP', 'VOICE_CODEC', 'CLOUDFLARED', 'MODEL_HUB_ENGINE'):
        env['VIBE_' + dep + '_OFFLINE'] = '1'
    if DIGEST != 'trial':
        # Let the installed service retrieve its own native archive from the wheel's release URL.
        del env['VIBE_SHOW_RUNTIME_OFFLINE']
    args = [python, '-X', 'utf8', '-uB', script, 'check', REPO, TARGET]
    with (root / 'probe.log').open('wb') as errors:
        if sys.platform == 'linux' and DIGEST == 'trial':
            run('bash', REPO / 'scripts/ci_loopback_only.sh', '/usr/bin/env', '-i',
                *(f'{k}={v}' for k, v in env.items()), *args, cwd=root, stderr=errors)
        else:
            run(*args, cwd=root, env=env, stderr=errors)


if __name__ == '__main__':
    if sys.argv[1] == 'bundle':
        asset()
    else:
        check()
