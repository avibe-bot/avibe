"""Provision Linux x64 wheel packaging inputs. No publication or execution paths."""
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

assert os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ['GITHUB_REF'] == 'refs/heads/scratch/memory-ii-wheel'
REPO = Path.cwd()
TMP = Path(os.environ['RUNNER_TEMP']).resolve()
HEAD = os.environ['SOURCE_REVISION']
PACKAGE_VERSION = os.environ.get('PACKAGE_VERSION', '3.2.15rc31')
BUNDLE = 'f9589924fdc046e6011bfb7ceb5d90ae8564125d'
PUBLISHED_RC = 30
PIN = 'a49fea354897fd8cc15fb3407fe8469ac45ac6183f9436867108e8189348e40a'
ASSETS = {
    'linux-x64': ('17929039210', '8c6ceaeb92bd6659e4670cb20b61f4eff44c614cf28d81ddb5725755048edaa6'),
}
TARGET = sys.platform + ('-arm64' if platform.machine().lower() in ('arm64', 'aarch64') else '-x64')
ARCHIVE = TMP / f'vibe-show-runtime-node-{TARGET}.tgz'


def run(*cmd, **options):
    subprocess.run(cmd, check=True, **options)


def asset():
    assert TARGET == 'linux-x64', TARGET
    id_, digest = ASSETS[TARGET]
    repo = 'repos/avibe-bot/vibe-show-runtime'

    def tree(commit):
        return subprocess.check_output(['gh', 'api', f'{repo}/git/commits/{commit}', '--jq', '.tree.sha']).strip()

    assert tree('5914f220687ec35b875f190b90d1bfb7f086a5a3') == tree(BUNDLE)
    path = TMP / 'native.zip'
    with path.open('wb') as f:
        run('gh', 'api', f'{repo}/actions/artifacts/{id_}/zip', stdout=f)
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    assert actual == digest
    with zipfile.ZipFile(path) as z:
        member, = [m for m in z.namelist() if Path(m).name == ARCHIVE.name]
        ARCHIVE.write_bytes(z.read(member))
    print('native bundle verified', TARGET, BUNDLE)
    return dict(
        artifact_id=int(id_),
        zip_bytes=path.stat().st_size,
        zip_sha256=actual,
        archive_name=ARCHIVE.name,
        archive_bytes=ARCHIVE.stat().st_size,
        archive_sha256=hashlib.sha256(ARCHIVE.read_bytes()).hexdigest(),
    )


def published(root, number=PUBLISHED_RC, digest=PIN):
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
                 url='https://github.com/avibe-bot/avibe/releases/download/fixture-' + HEAD + '/' + ARCHIVE.name)
    data['runtime_version'] = data['runtime_source']['ref'] = BUNDLE
    (product / 'vibe/show_runtime_manifest.json').write_text(json.dumps(data))
    shutil.copyfile(ARCHIVE, root / 'bundles' / (digest + '.tgz'))
    version = PACKAGE_VERSION
    env = dict(os.environ, PYTHONUTF8='1', SETUPTOOLS_SCM_PRETEND_VERSION=version,
               SETUPTOOLS_SCM_PRETEND_VERSION_FOR_AVIBE_OS=version)
    run(sys.executable, '-m', 'build', '--wheel', '--outdir', root, cwd=product, env=env)
    assert (root / f'avibe_os-{version}-py3-none-any.whl').is_file()
    print('trial source', HEAD)
