"""Bind one portable wheel and its Linux runtime sidecar to the actual build checkout."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from email.parser import BytesParser
from pathlib import Path

import stage

PRODUCT = stage.REPO / 'product'
RECORD = stage.TMP / 'inputs.json'
BASE_DELTA = stage.TMP / 'base-delta.txt'
PACKAGE = stage.TMP / 'package'

EXPECTED_TREE = os.environ['SOURCE_TREE']
EXPECTED_PARENTS = os.environ['SOURCE_PARENT'].split()
BASE_REVISION = os.environ['BASE_REVISION']

LOCK_FILES = (
    'pyproject.toml',
    'uv.lock',
    'vibe/dependency_constraints.txt',
    'ui/package-lock.json',
    'vibe/show_router.tsx',
    'scripts/show_runtime_source_pin.json',
    'vibe/model_hub_runtime/cliproxyapi_manifest.json',
    'hatch_build.py',
)
PRODUCER_INPUTS = (
    '.github/workflows/published-pages.yml',
    '.github/published/package_wheel.py',
    '.github/published/stage.py',
)


def git(*args):
    return subprocess.check_output(['git', *args], text=True, cwd=PRODUCT).strip()


def digest_entry(path: Path) -> dict:
    h = hashlib.sha256()
    size = 0
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
            size += len(chunk)
    return dict(bytes=size, sha256=h.hexdigest())


def source(*, require_untracked_clean: bool = False):
    commit = git('rev-parse', 'HEAD')
    tree = git('rev-parse', 'HEAD^{tree}')
    parents = git('show', '-s', '--format=%P', 'HEAD').split()
    assert commit == stage.HEAD and tree == EXPECTED_TREE
    assert parents == EXPECTED_PARENTS
    if require_untracked_clean:
        assert git('status', '--porcelain') == ''
    else:
        assert git('status', '--porcelain', '--untracked-files=no') == ''
    return dict(commit=commit, tree=tree, parents=parents, tracked_clean_before_build=True)


def capture_base_delta(commit: str) -> dict:
    assert git('rev-parse', '--verify', f'{BASE_REVISION}^{{commit}}') == BASE_REVISION
    subprocess.run(['git', 'merge-base', '--is-ancestor', BASE_REVISION, 'HEAD'], cwd=PRODUCT, check=True)
    count = int(git('rev-list', '--count', f'{BASE_REVISION}..HEAD'))
    commits = git('log', '--reverse', '--format=%H %T | %P | %s', f'{BASE_REVISION}..HEAD')
    name_status = git('diff', '--name-status', f'{BASE_REVISION}..HEAD')
    diff_stat = git('diff', '--stat', f'{BASE_REVISION}..HEAD')
    text = (
        f'base_revision={BASE_REVISION}\n'
        f'source_revision={commit}\n'
        f'commits_since_base={count}\n\n'
        f'=== commits ===\n{commits}\n\n'
        f'=== diff --name-status ===\n{name_status}\n\n'
        f'=== diff --stat ===\n{diff_stat}\n'
    )
    BASE_DELTA.write_text(text, encoding='utf-8')
    return dict(
        base_revision=BASE_REVISION,
        commits_since_base=count,
        file=BASE_DELTA.name,
        **digest_entry(BASE_DELTA),
        diff_name_status_sha256=hashlib.sha256((name_status + '\n').encode('utf-8')).hexdigest(),
    )


def inputs():
    env = os.environ
    repo = env['GITHUB_REPOSITORY']
    assert repo == 'avibe-bot/avibe' and stage.TARGET == 'linux-x64'
    info = source(require_untracked_clean=True)
    run = int(env['GITHUB_RUN_ID'])
    attempt = int(env['GITHUB_RUN_ATTEMPT'])
    jobs = json.loads(subprocess.check_output(['gh', 'api', f'repos/{repo}/actions/runs/{run}/attempts/{attempt}/jobs']))
    job, = jobs['jobs']
    assert job['run_id'] == run and job['run_attempt'] == attempt and job['head_sha'] == env['GITHUB_SHA']
    native = stage.asset()
    info.update(
        repository=repo,
        workflow_ref=env['GITHUB_WORKFLOW_REF'],
        workflow_sha=env['GITHUB_WORKFLOW_SHA'],
        ref=env['GITHUB_REF'],
        run_id=run,
        attempt=attempt,
        job_id=job['id'],
        job_name=job['name'],
        base_delta=capture_base_delta(info['commit']),
        locks={rel: digest_entry(PRODUCT / rel) for rel in LOCK_FILES},
        inputs={
            'producer_files': {rel: digest_entry(stage.REPO / rel) for rel in PRODUCER_INPUTS},
            'native_bundle': native,
        },
    )
    RECORD.write_text(json.dumps(info, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    print('checkout', json.dumps(info, sort_keys=True))


def package():
    info = json.loads(RECORD.read_text(encoding='utf-8'))
    checkout = source(require_untracked_clean=False)
    assert all(info[key] == value for key, value in checkout.items())
    PACKAGE.mkdir()
    (PACKAGE / 'bundles').mkdir()
    shutil.copy2(BASE_DELTA, PACKAGE / BASE_DELTA.name)
    shutil.copy2(RECORD, PACKAGE / RECORD.name)
    old = stage.published(stage.TMP, stage.PUBLISHED_RC, stage.PIN)
    stage.build(PACKAGE, old)
    wheel, = PACKAGE.glob('*.whl')
    archive, = (PACKAGE / 'bundles').glob('*.tgz')
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    with zipfile.ZipFile(wheel) as z:
        metadata, = [name for name in z.namelist() if name.endswith('.dist-info/METADATA')]
        version = BytesParser().parsebytes(z.read(metadata))['Version']
        manifest = json.loads(z.read('vibe/show_runtime_manifest.json'))
        entry = manifest['archives'][stage.TARGET]
        assert entry['sha256'] == digest and entry['size'] == archive.stat().st_size
        assert manifest['runtime_version'] == stage.BUNDLE
        assert z.read('vibe/ui/dist/index.html') == (PRODUCT / 'ui/dist/index.html').read_bytes()
        assert z.read('vibe/dependency_constraints.txt') == (PRODUCT / 'vibe/dependency_constraints.txt').read_bytes()
    info['locks']['vibe/show_runtime_manifest.json'] = digest_entry(PRODUCT / 'vibe/show_runtime_manifest.json')
    info['inputs']['inputs_record'] = dict(file=RECORD.name, **digest_entry(PACKAGE / RECORD.name))
    info['inputs']['manifest_template_wheel'] = dict(
        name=old.name,
        rc=stage.PUBLISHED_RC,
        **digest_entry(old),
    )
    info.update(
        wheel_name=wheel.name,
        version=version,
        bytes=wheel.stat().st_size,
        sha256=hashlib.sha256(wheel.read_bytes()).hexdigest(),
        build_command='python -m build --wheel --outdir <package>',
        build_env={
            'SETUPTOOLS_SCM_PRETEND_VERSION': version,
            'SETUPTOOLS_SCM_PRETEND_VERSION_FOR_AVIBE_OS': version,
            'PYTHONUTF8': '1',
        },
        ui_command='cd ui && npm ci --silent && npm run build',
        ui_index='vibe/ui/dist/index.html',
        ui_index_digest=digest_entry(PRODUCT / 'ui/dist/index.html'),
        manifest_template_wheel_sha256=stage.PIN,
        runtime=dict(
            platform=stage.TARGET,
            ref=stage.BUNDLE,
            archive=archive.relative_to(PACKAGE).as_posix(),
            bytes=archive.stat().st_size,
            sha256=digest,
            source_artifact_id=int(stage.ASSETS[stage.TARGET][0]),
            cache_path='runtime/show-runtime/downloads/' + archive.name,
        ),
    )
    provenance_path = PACKAGE / 'provenance.json'
    provenance_path.write_text(json.dumps(info, indent=2, sort_keys=True) + '\n', encoding='utf-8')

    sums = []
    for item in sorted(p for p in PACKAGE.rglob('*') if p.is_file() and p.name != 'SHA256SUMS'):
        rec = digest_entry(item)
        sums.append(f"{rec['sha256']}  {rec['bytes']}  {item.relative_to(PACKAGE).as_posix()}")
    (PACKAGE / 'SHA256SUMS').write_text('\n'.join(sums) + '\n', encoding='utf-8')
    print('packaged', json.dumps({
        'wheel_name': info['wheel_name'],
        'sha256': info['sha256'],
        'bytes': info['bytes'],
        'provenance_record': digest_entry(provenance_path),
        'sha256sums': digest_entry(PACKAGE / 'SHA256SUMS'),
    }, sort_keys=True))


if __name__ == '__main__':
    if sys.argv[1] == 'inputs':
        inputs()
    else:
        package()
