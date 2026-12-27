"""Bind one portable wheel and its Linux runtime sidecar to the actual build checkout."""
import hashlib
import json
import os
import subprocess
import sys
import zipfile
from email.parser import BytesParser

import stage

PRODUCT = stage.REPO / 'product'
RECORD = stage.TMP / 'inputs.json'
PACKAGE = stage.TMP / 'package'


def git(*args):
    return subprocess.check_output(['git', *args], text=True, cwd=PRODUCT).strip()


def source():
    commit = git('rev-parse', 'HEAD')
    tree = git('rev-parse', 'HEAD^{tree}')
    parents = git('show', '-s', '--format=%P', 'HEAD').split()
    assert commit == stage.HEAD and tree == 'ddc9e84fc713102993604e6c9c423baf58de9d22'
    assert parents == ['5e4140936330f859686b5ef812b91016a0990ec7', '2a3118be8472a4700b9be5f7c36880708092c160']
    assert git('status', '--porcelain', '--untracked-files=no') == ''
    return dict(commit=commit, tree=tree, parents=parents, tracked_clean_before_build=True)


def inputs():
    env = os.environ
    repo = env['GITHUB_REPOSITORY']
    assert repo == 'avibe-bot/avibe' and stage.TARGET == 'linux-x64'
    info = source()
    run = int(env['GITHUB_RUN_ID'])
    attempt = int(env['GITHUB_RUN_ATTEMPT'])
    jobs = json.loads(subprocess.check_output(['gh', 'api', f'repos/{repo}/actions/runs/{run}/attempts/{attempt}/jobs']))
    job, = jobs['jobs']
    assert job['run_id'] == run and job['run_attempt'] == attempt and job['head_sha'] == env['GITHUB_SHA']
    info.update(repository=repo, workflow_ref=env['GITHUB_WORKFLOW_REF'], workflow_sha=env['GITHUB_WORKFLOW_SHA'],
                ref=env['GITHUB_REF'], run_id=run, attempt=attempt, job_id=job['id'], job_name=job['name'])
    RECORD.write_text(json.dumps(info))
    print('checkout', json.dumps(info, sort_keys=True))
    stage.asset()


def package():
    info = json.loads(RECORD.read_text())
    checkout = source()
    assert all(info[key] == value for key, value in checkout.items())
    PACKAGE.mkdir()
    (PACKAGE / 'bundles').mkdir()
    old = stage.published(stage.TMP, 29, stage.PIN)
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
    info.update(wheel_name=wheel.name, version=version, bytes=wheel.stat().st_size,
                sha256=hashlib.sha256(wheel.read_bytes()).hexdigest(),
                build_command='python -m build --wheel --outdir <package>',
                build_env={'SETUPTOOLS_SCM_PRETEND_VERSION': version, 'SETUPTOOLS_SCM_PRETEND_VERSION_FOR_AVIBE_OS': version,
                           'PYTHONUTF8': '1'}, ui_command='cd ui && npm ci --silent && npm run build',
                ui_index='vibe/ui/dist/index.html', manifest_template_wheel_sha256=stage.PIN,
                runtime=dict(platform=stage.TARGET, ref=stage.BUNDLE, archive=archive.relative_to(PACKAGE).as_posix(),
                             bytes=archive.stat().st_size, sha256=digest, source_artifact_id=int(stage.ASSETS[stage.TARGET][0]),
                             cache_path='runtime/show-runtime/downloads/' + archive.name))
    (PACKAGE / 'provenance.json').write_text(json.dumps(info, indent=2, sort_keys=True) + '\n')
    print('packaged', json.dumps(info, sort_keys=True))


if __name__ == '__main__':
    if sys.argv[1] == 'inputs':
        inputs()
    else:
        package()
