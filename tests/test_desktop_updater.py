"""Signed update publication fails closed independently from manual installers."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import yaml

from scripts import desktop_release, desktop_updater
from scripts.desktop_sums_verify import verify_minisign

ROOT = Path(__file__).resolve().parents[1]


def b64(data):
    return base64.b64encode(data).decode('ascii')


@pytest.fixture
def signer(tmp_path, monkeypatch):
    # Test-only key, independent implementation of both Ed25519 signatures.
    key = Ed25519PrivateKey.generate()
    kid = os.urandom(8)
    pub = b64(f'untrusted comment: test key\n{b64(b"Ed" + kid + key.public_key().public_bytes_raw())}\n'.encode())
    pin = tmp_path / 'public-key.txt'
    pin.write_text(pub + '\n')
    monkeypatch.setattr(desktop_release, 'PINNED_KEY', pin)
    monkeypatch.setitem(desktop_updater.release, 'PINNED_KEY', pin)
    monkeypatch.setenv('AVIBE_DESKTOP_UPDATER_PUBLIC_KEY', pub)
    monkeypatch.setenv('TAURI_SIGNING_PRIVATE_KEY', 'test-sign-command-only')

    def sign(data, name, alg=b'ED'):
        sig = key.sign(hashlib.blake2b(data).digest() if alg == b'ED' else data)
        comment = 'timestamp:123\tfile:' + name
        packet = b64(alg + kid + sig)
        auth = b64(key.sign(sig + comment.encode()))
        return b64(f'untrusted comment: test\n{packet}\ntrusted comment: {comment}\n{auth}\n'.encode())

    return pub, sign


@pytest.mark.parametrize('fault', ['none', 'bytes', 'trusted-comment', 'key-id', 'other-key-same-id',
                                   'truncated', 'legacy', 'global', 'noncanonical-S', 'weak-key'])
def test_verify_minisign(signer, fault):
    pub, sign = signer
    data = b'checksum bytes\r\n'
    signature = sign(data, 'Avibe_1.2.3_target.SHA256SUMS', b'Ed' if fault == 'legacy' else b'ED')
    fields = base64.b64decode(signature).splitlines()
    keyfields = base64.b64decode(pub).splitlines()
    if fault == 'none':
        assert verify_minisign(data, signature, pub) == 'timestamp:123\tfile:Avibe_1.2.3_target.SHA256SUMS'
        return
    if fault == 'bytes':
        data = data.replace(b'\r', b'')
    elif fault == 'trusted-comment':
        fields[2] += b'.other'
    elif fault == 'truncated':
        fields[1] = b64(base64.b64decode(fields[1])[:-1]).encode()
    elif fault == 'global':
        fields[3] = b64(bytes(64)).encode()
    elif fault == 'noncanonical-S':
        fields[3] = b64(base64.b64decode(fields[3])[:32] + bytes([255])*32).encode()
    elif fault in {'key-id', 'other-key-same-id', 'weak-key'}:
        packet = base64.b64decode(keyfields[1])
        if fault == 'key-id':
            packet = packet[:2] + bytes([packet[2] ^ 1]) + packet[3:]
        else:
            point = Ed25519PrivateKey.generate().public_key().public_bytes_raw() if fault == 'other-key-same-id' else b'\x01' + bytes(31)
            packet = packet[:10] + point
        keyfields[1] = b64(packet).encode()
        pub = b64(b'\n'.join(keyfields))
    with pytest.raises(ValueError):
        verify_minisign(data, b64(b'\n'.join(fields)), pub)


def test_verify_minisign_with_checked_in_tauri_signature():
    root = ROOT / 'desktop/runtime-host/tests/fixtures/updater'
    name = 'test-aarch64-apple-darwin.json'
    assert verify_minisign((root / name).read_bytes(), (root / (name + '.sig')).read_text(),
                           (root / 'public-key.txt').read_text()) == f'timestamp:1790298339\tfile:{name}'


def workflow(name):
    return yaml.safe_load((ROOT / '.github/workflows' / name).read_text())['jobs']


@pytest.mark.parametrize('enabled,public,private,accepted', [
    (False, '', '', True), (True, '', '', False), (True, 'public', '', False),
    (True, '', 'private', False), (True, 'public', 'private', True), (True, 'other', 'private', False),
])
def test_enabled_channel_requires_both_signing_key_and_pinned_public_key(enabled, public, private, accepted, tmp_path, monkeypatch):
    pin = tmp_path / 'public-key.txt'
    pin.write_text('public\n')
    monkeypatch.setitem(desktop_updater.release, 'PINNED_KEY', pin)
    if accepted:
        desktop_updater.configuration(enabled, public, private)
    else:
        with pytest.raises(ValueError):
            desktop_updater.configuration(enabled, public, private)


@pytest.mark.parametrize('event', ['pull_request', 'push', 'merge_group', 'workflow_dispatch'])
@pytest.mark.parametrize('public', ['', 'different-test-public-key'])
def test_ci_public_key_guard_skips_only_prs_without_a_variable(event, public):
    steps = workflow('lint.yml')['manifest-consistency']['steps']
    step = next(s for s in steps if 'check-key' in s.get('run', ''))
    assert step['env']['AVIBE_DESKTOP_UPDATER_PUBLIC_KEY'] == '${{ vars.DESKTOP_UPDATER_PUBLIC_KEY }}'
    result = subprocess.run(['bash', '-ec', step['run']], cwd=ROOT, capture_output=True, text=True,
                            env={'PATH': str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH'],
                                 'GITHUB_EVENT_NAME': event, 'AVIBE_DESKTOP_UPDATER_PUBLIC_KEY': public})
    skipped = event == 'pull_request' and not public
    assert (result.returncode == 0) == skipped
    assert ('::notice::' in result.stdout) == skipped
    if not skipped:
        assert 'does not match desktop/updater/public-key.txt' in result.stderr


def test_disabled_build_explicitly_erases_the_embedded_public_key(tmp_path, monkeypatch):
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({'version': '3.1.2-rc.15'}))
    env = tmp_path / 'env'
    monkeypatch.setenv('AVIBE_DESKTOP_UPDATER_PUBLIC_KEY', 'a configured key')
    desktop_updater.configure(config, env, False)
    actual = json.loads(config.read_text())
    assert not actual['bundle']['createUpdaterArtifacts']
    assert env.read_text() == 'AVIBE_DESKTOP_UPDATER_PUBLIC_KEY=\n'


@pytest.mark.parametrize('tag,expected', [('v3.1.2', '3.1.2'), ('gh-v3.1.2rc15', '3.1.2-rc.15')])
def test_source_version_binding_for_both_channels(tag, expected, monkeypatch):
    source = 'a' * 40
    monkeypatch.setattr(desktop_release, 'git_output', lambda *_: source)
    assert desktop_release.resolve(tag, source)['version'] == expected
    with pytest.raises(ValueError, match='source SHA'):
        desktop_release.resolve(tag, 'b' * 40)


@pytest.mark.parametrize('tag,test,stable,enabled,signed', [
    ('gh-v3.1.2rc15', '', '', True, False),
    ('gh-v3.1.2rc15', 'true', '', True, True),
    ('v3.1.2', '', '', False, False),
    ('v3.1.2', '', 'true', True, True),
    ('v3.1.2rc1', '', 'true', False, False),
])
def test_real_workflow_channel_resolution(tmp_path, tag, test, stable, enabled, signed):
    steps = workflow('desktop-release.yml')['resolve-desktop-release']['steps']
    resolver = next(s for s in steps if s.get('id') == 'resolve')
    script = resolver['run']
    assert resolver['env']['BACKSTOP_SOURCE_SHA'] == '${{ needs.release-backstop.outputs.source_sha }}'
    # A test-owned resolver witnesses that disabled paths never invoke release tooling.
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    (scripts / 'desktop_release.py').write_text("from pathlib import Path\nPath('resolved').touch()\n")
    output = tmp_path / 'output'
    result = subprocess.run(['bash', '-e', '-c', script], cwd=tmp_path, capture_output=True, text=True,
                            env={**os.environ, 'RELEASE_TAG': tag, 'TEST_ENABLED': test,
                                 'STABLE_ENABLED': stable, 'BACKSTOP_SOURCE_SHA': 'a' * 40,
                                 'GITHUB_OUTPUT': str(output)})
    assert result.returncode == 0, result.stderr
    assert (tmp_path / 'resolved').exists() == enabled
    assert dict(line.split('=') for line in output.read_text().splitlines()) == {
        'enabled': str(enabled).lower(), 'updater_enabled': str(signed).lower(),
    }


def test_resolver_appends_to_the_step_output_it_shares(tmp_path, monkeypatch):
    # rc21 shipped without desktop packages: the resolver replaced the step's
    # enabled/updater_enabled outputs, so the package job read enabled=''.
    source = 'a' * 40
    monkeypatch.setattr(desktop_release, 'git_output', lambda *_: source)
    output = tmp_path / 'output'
    output.write_text('enabled=true\nupdater_enabled=false\n', encoding='utf-8')
    monkeypatch.setattr('sys.argv', ['desktop_release.py', 'resolve', '--tag', 'gh-v3.1.2rc15',
                                     '--output', str(output)])
    desktop_release.main()
    assert dict(line.split('=', 1) for line in output.read_text().splitlines()) == {
        'enabled': 'true', 'updater_enabled': 'false', 'tag': 'gh-v3.1.2rc15',
        'source_sha': source, 'version': '3.1.2-rc.15', 'package_version': '3.1.2rc15',
        'inner_signing': 'false',
        'targets': '["aarch64-apple-darwin","x86_64-pc-windows-msvc"]',
    }


def test_release_cannot_publish_before_all_targets_and_signed_verification():
    jobs = workflow('desktop-release.yml')
    assert {'desktop-packages-macos', 'desktop-packages-windows'} <= set(jobs['stage-desktop']['needs'])
    assert "needs.desktop-packages-macos.result == 'success'" in jobs['stage-desktop']['if']
    assert "needs.desktop-packages-windows.result == 'success'" in jobs['stage-desktop']['if']
    assert "needs.resolve-desktop-release.outputs.enabled == 'true'" in jobs['stage-desktop']['if']
    assert 'desktop-packages-windows' in jobs['certum-windows-sign']['needs']
    assert 'desktop-packages-macos' not in jobs['certum-windows-sign']['needs']
    assert "needs.desktop-packages-windows.result == 'success'" in jobs['certum-windows-sign']['if']
    steps = workflow('desktop-package.yml')['package']['steps']
    configure = next(i for i,s in enumerate(steps) if s.get('name') == 'Configure signed updater')
    disabled = steps[configure - 1]
    assert disabled['name'] == 'Disable updater'
    command = 'python scripts/desktop_updater.py configure --config desktop/tauri.release.conf.json --env-file "$GITHUB_ENV"'
    assert disabled['run'] == command
    assert steps[configure]['run'] == command.replace('configure ', 'configure --enabled ')
    shared_env = {'UPDATER_ENABLED': '${{ inputs.updater_enabled }}',
                  'AVIBE_DESKTOP_UPDATER_PUBLIC_KEY': '${{ vars.DESKTOP_UPDATER_PUBLIC_KEY }}'}
    assert disabled['env'] == shared_env
    assert steps[configure]['env'] == {**shared_env, 'TAURI_SIGNING_PRIVATE_KEY': '${{ secrets.TAURI_SIGNING_PRIVATE_KEY }}'}
    runtime = next(i for i,s in enumerate(steps) if s.get('name') == 'Build verified private Runtime')
    sign = next(i for i,s in enumerate(steps) if s.get('name') == 'Sign and verify final updater artifacts')
    assert configure < runtime < sign < len(steps) - 1
    stage_steps = jobs['stage-desktop']['steps']
    attach = next(s for s in stage_steps if s.get('name') == 'Attach verified desktop assets to the same release')
    assert 'desktop_release.py stage' in attach['run']
    finalizer = workflow('publish.yml')['finalize-github-release']['steps']
    assert next(i for i,s in enumerate(finalizer) if s.get('name') == 'Wait for exact-source release notes') < next(
        i for i,s in enumerate(finalizer) if s.get('name') == 'Publish GitHub Release')


def test_windows_package_handoff_uses_precompile_hashes_and_upload_ids(tmp_path):
    # Upload IDs must come from these upload steps, not a name lookup. The
    # driver and generated inputs must be admitted before the shell build can
    # change them. Ordinary fixture bytes suffice; no desktop tools are run.
    data = yaml.load((ROOT / '.github/workflows/desktop-package.yml').read_text(), Loader=yaml.BaseLoader)
    package = data['jobs']['package']
    steps = package['steps']
    by_id = {s['id']: s for s in steps if 'id' in s}
    outputs = {
        'shell_sha256': 'inner.outputs.shell_sha256',
        'driver_sha256': 'prepared_driver.outputs.driver_sha256',
        'bundle_receipt_sha256': 'seal_bundle.outputs.bundle_receipt_sha256',
        'inner_input_id': 'upload_inner.outputs.artifact-id',
        'inner_input_archive_sha256': 'upload_inner.outputs.artifact-digest',
        'bundle_input_id': 'upload_bundle.outputs.artifact-id',
    }
    for name, origin in outputs.items():
        assert package['outputs'][name] == '${{ steps.' + origin + ' }}'
        assert data['on']['workflow_call']['outputs'][name]['value'] == '${{ jobs.package.outputs.' + name + ' }}'
    prepared = by_id['prepared_driver']
    seal, stage = by_id['seal_bundle'], by_id['inner']
    build = next(s for s in steps if s.get('name') == 'Compile Windows shell without NSIS')
    recheck = next(s for s in steps if s.get('name') == 'Recheck generated Windows bundle inputs after compilation')
    inner, bundle = by_id['upload_inner'], by_id['upload_bundle']
    sequence = [prepared, seal, build, stage, inner, recheck, bundle]
    assert sorted(sequence, key=steps.index) == sequence
    assert all(s['if'] == "env.INNER_SIGNING == 'true'" for s in sequence[1:])
    for s in (seal, stage, recheck):
        assert s['env']['DRIVER_SHA256'] == '${{ steps.prepared_driver.outputs.driver_sha256 }}'
    for s in (seal, recheck):
        assert s['env']['SOURCE_SHA'] == '${{ inputs.source_sha }}'
    assert recheck['env']['RECEIPT_SHA256'] == '${{ steps.seal_bundle.outputs.bundle_receipt_sha256 }}'
    assert inner['with']['path'].splitlines() == ['inner-input/avibe-desktop.exe', 'inner-input/cua-driver.exe']
    assert inner['with'].get('archive', 'true') == 'true'
    assert set(bundle['with']['path'].splitlines()) == {
        'desktop/bundle-receipt.json', 'desktop/tauri.release.conf.json',
        'desktop/src-tauri/resources/runtime/runtime.zip', 'desktop/src-tauri/resources/runtime/runtime-manifest.json',
        'desktop/src-tauri/binaries/cua-driver-x86_64-pc-windows-msvc.exe.provenance.json',
    }

    driver = tmp_path / 'desktop/src-tauri/binaries/cua-driver-x86_64-pc-windows-msvc.exe'
    shell = tmp_path / 'desktop/target/release/avibe-desktop.exe'
    for path in (driver, shell):
        path.parent.mkdir(parents=True)
        path.write_bytes(path.name.encode())
    output = tmp_path / 'output'
    env = {'PATH': str(Path(sys.executable).parent) + os.pathsep + os.environ['PATH'], 'HOME': str(tmp_path),
           'DRIVER_SHA256': desktop_release.digest(driver), 'SOURCE_SHA': 'a' * 40, 'GITHUB_OUTPUT': str(output)}
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    shutil.copyfile(ROOT / 'scripts/windows_bundle_receipt.py', scripts / 'windows_bundle_receipt.py')
    config = tmp_path / 'desktop/tauri.release.conf.json'
    config.write_text('{}')
    runtime = tmp_path / 'desktop/src-tauri/resources/runtime'
    runtime.mkdir(parents=True)
    archive = runtime / 'runtime.zip'
    archive.write_bytes(b'opaque runtime bytes')
    (runtime / 'runtime-manifest.json').write_text(json.dumps({'archive': archive.name, 'archive_sha256': desktop_release.digest(archive)}))
    driver.with_suffix('.exe.provenance.json').write_text(json.dumps({
        'target': 'x86_64-pc-windows-msvc', 'prepared_binary_sha256': env['DRIVER_SHA256'],
    }))
    subprocess.run(['bash', '-ec', seal['run']], cwd=tmp_path, env=env, check=True)
    receipt = tmp_path / 'desktop/bundle-receipt.json'
    env['RECEIPT_SHA256'] = desktop_release.digest(receipt)
    assert output.read_text().splitlines() == ['bundle_receipt_sha256=' + env['RECEIPT_SHA256']]
    output.unlink()
    subprocess.run(['bash', '-ec', recheck['run']], cwd=tmp_path, env=env, check=True)
    config.write_text('{"version":"substituted"}')
    rejected = subprocess.run(['bash', '-ec', recheck['run']], cwd=tmp_path, env=env, capture_output=True)
    assert rejected.returncode and b'bundle inputs do not match' in rejected.stderr

    subprocess.run(['bash', '-c', stage['run']], cwd=tmp_path, env=env, check=True)
    assert output.read_text().splitlines() == ['shell_sha256=' + desktop_release.digest(shell)]
    shutil.rmtree(tmp_path / 'inner-input')
    output.unlink()
    driver.write_bytes(b'changed during shell compilation')
    failed = subprocess.run(['bash', '-c', stage['run']], cwd=tmp_path, env=env, capture_output=True)
    assert failed.returncode != 0 and not output.exists()


@pytest.mark.parametrize('valid', [True, False])
def test_windows_prepare_exports_driver_hash_only_after_verification(tmp_path, valid):
    pwsh = shutil.which('pwsh')
    if not pwsh:
        pytest.skip('PowerShell required for the driver preparation step')
    target = 'x86_64-pc-windows-msvc'
    driver = tmp_path / f'desktop/src-tauri/binaries/cua-driver-{target}.exe'
    driver.parent.mkdir(parents=True)
    driver.write_bytes(b'inert prepared driver')
    driver.with_suffix('.exe.provenance.json').write_text('{}')
    (tmp_path / 'avibe-windows-driver-package-evidence').mkdir()
    snapshot = tmp_path / 'desktop/cua-driver/tools-windows-v0.31.0.json'
    snapshot.parent.mkdir(parents=True)
    snapshot.write_text('{}')
    shutil.copyfile(snapshot, tmp_path / 'tools-windows-v0.31.0.captured.json')
    output = tmp_path / 'outputs'
    output.touch()
    # Neither compile nor run the driver. The workflow must not publish its
    # digest until the existing ordinary-user evidence verifier succeeds.
    stubs = '''
    function pwsh { $global:LASTEXITCODE = 0 }
    function python {
        $global:LASTEXITCODE = 0
        if ($args -contains 'verify-driver-prepared') {
            if ((Get-Item -LiteralPath $env:GITHUB_OUTPUT).Length -ne 0) { throw 'Hash published before verification' }
            Set-Content -LiteralPath verified -Value 'called'
            $global:LASTEXITCODE = [int]$env:VERIFY_EXIT
        }
    }
    '''
    step = next(s for s in workflow('desktop-package.yml')['package']['steps'] if s.get('id') == 'prepared_driver')
    result = subprocess.run([pwsh, '-NoProfile', '-NonInteractive', '-Command', stubs + step['run'].replace('${{ matrix.target }}', target)],
                            cwd=tmp_path, env={'PATH': os.environ['PATH'], 'HOME': str(tmp_path), 'RUNNER_TEMP': str(tmp_path),
                                               'GITHUB_OUTPUT': str(output), 'VERIFY_EXIT': '0' if valid else '1',
                                               'POWERSHELL_TELEMETRY_OPTOUT': '1', 'INNER_SIGNING': 'true'},
                            capture_output=True, text=True, timeout=30)
    assert (tmp_path / 'verified').is_file()
    assert (result.returncode == 0) is valid, result.stderr
    assert output.read_text().splitlines() == (['driver_sha256=' + desktop_release.digest(driver)] if valid else [])


def test_signed_gate_refuses_missing_public_key_and_never_accepts_manual_signature(tmp_path, monkeypatch):
    monkeypatch.delenv('AVIBE_DESKTOP_UPDATER_PUBLIC_KEY', raising=False)
    with pytest.raises(ValueError, match='public key'):
        desktop_release.verify(tmp_path, 'gh-v3.1.2rc15', 'a' * 40, updater_enabled=True)
    (tmp_path / 'desktop-update-aarch64-apple-darwin.json').write_text('{}')
    (tmp_path / 'desktop-update-aarch64-apple-darwin.json.sig').write_text('app-adhoc')
    with pytest.raises(ValueError):
        desktop_release.verify(tmp_path, 'gh-v3.1.2rc15', 'a' * 40)


@pytest.fixture
def rust_verifier(monkeypatch):
    # Never fetch crates or invoke a toolchain from pytest's isolated HOME.
    target_dir = Path(os.environ.get('CARGO_TARGET_DIR', ROOT / 'desktop/target'))
    executable = target_dir / 'debug/examples' / ('verify_update.exe' if os.name == 'nt' else 'verify_update')
    if not executable.is_file():
        if os.environ.get('AVIBE_TEST_PUBLIC_WINDOWS_UPDATES'):
            pytest.fail(f'Public-update acceptance requested but Rust verifier is missing: {executable}')
        pytest.skip('Prebuilt avibe-runtime-host verify_update example required')
    run = subprocess.run

    def launch(command, **kwargs):
        assert command[:4] == ['cargo', 'run', '--locked', '--quiet']
        assert command[command.index('--example') + 1] == 'verify_update'
        return run([str(executable), *command[command.index('--') + 1:]], **kwargs)

    monkeypatch.setattr(desktop_updater.subprocess, 'run', launch)


@pytest.mark.parametrize('channel,tag,version', [
    ('test', 'gh-v3.1.2rc15', '3.1.2-rc.15'), ('stable', 'v3.1.2', '3.1.2'),
])
@pytest.mark.parametrize('target', ['aarch64-apple-darwin', 'x86_64-pc-windows-msvc'])
def test_real_release_verifier_accepts_signed_fixtures_and_rejects_missing_or_tampered_assets(
    tmp_path, rust_verifier, capfd, channel, tag, version, target,
):
    fixtures = ROOT / 'desktop/runtime-host/tests/fixtures/updater'
    manifest = tmp_path / f'desktop-update-{target}.json'
    signature = Path(str(manifest) + '.sig')
    artifact = tmp_path / f'Avibe_{version}_{target}{desktop_updater.TARGETS[target][1]}'
    shutil.copyfile(fixtures / f'{channel}-{target}.json', manifest)
    shutil.copyfile(fixtures / f'{channel}-{target}.json.sig', signature)
    shutil.copyfile(fixtures / 'artifact.bin', artifact)
    key = fixtures / 'public-key.txt'
    if target == 'x86_64-pc-windows-msvc':
        from tests.test_desktop_release import assemble_assets

        # Supply real schema-5 *format* next to the already signed fixture. Do
        # not relabel/re-sign the old manifest: these descriptive sidecars are
        # inputs to the release verifier, not to the client's trust decision.
        new_tag = 'gh-v3.2.11rc1' if channel == 'test' else 'v3.2.11'
        records = assemble_assets(tmp_path, tag=new_tag, inner_signed=True)
        new_version = desktop_release.desktop_version_from_tag(new_tag)
        for suffix in ('.SOURCE.json', '.SIGNATURE'):
            shutil.copyfile(records / f'Avibe_{new_version}_{target}{suffix}', artifact.with_suffix(suffix))
    desktop_updater.verify(tmp_path, tag, 'a' * 40, key, [target])
    with pytest.raises(subprocess.CalledProcessError):
        desktop_updater.verify(tmp_path, tag, 'b' * 40, key, [target])
    assert 'update provenance mismatch' in capfd.readouterr().err
    with artifact.open('r+b') as f:
        first = f.read(1)[0]
        f.seek(0)
        f.write(bytes([first ^ 1]))  # Same length: a size-only check would pass.
    with pytest.raises(subprocess.CalledProcessError):
        desktop_updater.verify(tmp_path, tag, 'a' * 40, key, [target])
    assert 'update artifact integrity mismatch' in capfd.readouterr().err
    shutil.copyfile(fixtures / 'artifact.bin', artifact)
    stale_channel = 'stable' if channel == 'test' else 'test'
    shutil.copyfile(fixtures / f'{stale_channel}-{target}.json.sig', signature)
    with pytest.raises(subprocess.CalledProcessError):
        desktop_updater.verify(tmp_path, tag, 'a' * 40, key, [target])
    assert 'updater signature verification failed' in capfd.readouterr().err
    shutil.copyfile(fixtures / f'{stale_channel}-{target}.json', manifest)
    with pytest.raises(subprocess.CalledProcessError):
        desktop_updater.verify(tmp_path, tag, 'a' * 40, key, [target])
    assert 'update provenance mismatch' in capfd.readouterr().err
    signature.unlink()
    with pytest.raises(subprocess.CalledProcessError):
        desktop_updater.verify(tmp_path, tag, 'a' * 40, key, [target])


@pytest.mark.parametrize('tag', ['gh-v3.1.2rc15', 'v3.1.2'])
def test_default_signed_verifier_checks_each_required_channel_target(tmp_path, monkeypatch, tag):
    commands = []
    monkeypatch.setattr(desktop_updater.subprocess, 'run', lambda command, **_: commands.append(command))
    desktop_updater.verify(tmp_path, tag, 'a' * 40, tmp_path / 'public-key')
    assert [command[-2] for command in commands] == list(desktop_release.release_targets(tag))
    assert all(command[:4] == ['cargo', 'run', '--locked', '--quiet'] for command in commands)


@pytest.mark.parametrize('channel,tag,version', [
    ('test', 'gh-v3.1.2rc15', '3.1.2-rc.15'), ('stable', 'v3.1.2', '3.1.2'),
])
def test_real_release_verifier_checks_complete_channel_set(tmp_path, rust_verifier, channel, tag, version, signer):
    from tests.test_desktop_release import assemble_assets

    directory = assemble_assets(tmp_path, tag=tag)
    fixtures = ROOT / 'desktop/runtime-host/tests/fixtures/updater'
    targets = desktop_release.release_targets(tag)
    for target in targets:
        for suffix in ('.json', '.json.sig'):
            shutil.copyfile(fixtures / f'{channel}-{target}{suffix}', directory / f'desktop-update-{target}{suffix}')
        extension = desktop_updater.TARGETS[target][1]
        shutil.copyfile(fixtures / 'artifact.bin', directory / f'Avibe_{version}_{target}{extension}')
        # The Windows installer is also the signed updater payload.
        names = desktop_release.asset_names(version, target)
        # Re-sign the synthetic release under a fresh test key; the original
        # fixture signer is unavailable, and sums bind the generated provenance.
        _, sign = signer
        artifact = directory / f'Avibe_{version}_{target}{extension}'
        manifest = directory / f'desktop-update-{target}.json'
        parsed = json.loads(manifest.read_bytes())
        parsed['platforms'][desktop_updater.TARGETS[target][0]]['signature'] = sign(artifact.read_bytes(), artifact.name)
        manifest.write_text(json.dumps(parsed))
        Path(str(manifest) + '.sig').write_text(sign(manifest.read_bytes(), manifest.name))
        sums = directory / names[4]
        entries = set(names[:4]) | {artifact.name, manifest.name, manifest.name + '.sig'}
        sums.write_bytes(''.join(f'{desktop_release.digest(directory / name)}  {name}\n' for name in sorted(entries)).encode())
        Path(str(sums) + '.sig').write_text(sign(sums.read_bytes(), sums.name))
    desktop_release.verify(directory, tag, 'a' * 40, updater_enabled=True)
    for target in targets:
        for name in desktop_updater.names(version, target):
            path = directory / name
            original = path.read_bytes()
            for replacement in (None, b'tampered'):
                if replacement is None:
                    path.unlink()
                else:
                    path.write_bytes(replacement)
                with pytest.raises((ValueError, subprocess.CalledProcessError)):
                    desktop_release.verify(directory, tag, 'a' * 40, updater_enabled=True)
                path.write_bytes(original)


def test_public_windows_updater_bytes(tmp_path, rust_verifier, capfd):
    """Optional, offline: AVIBE_TEST_PUBLIC_WINDOWS_UPDATES contains public-key.txt
    (trusted production public key) and one subdirectory per tag, each holding
    the public Windows EXE, desktop-update Windows JSON and its .json.sig.
    Never run an installer or change the operator's original downloads.
    """
    cache = os.environ.get('AVIBE_TEST_PUBLIC_WINDOWS_UPDATES')
    if not cache:
        pytest.skip('Provide downloaded public releases to run the historical byte check')
    root = Path(cache)
    target = 'x86_64-pc-windows-msvc'
    key = root / 'public-key.txt'
    # At these exact commits, the production runtime-host src/update.rs and
    # examples/verify_update.rs are identical (Git blobs 28968736386b and
    # f8de3a230336). This runs that verification path, NOT three installed apps.
    # Pin the raw public manifests as well as the peeled commits: a fixture
    # key and freshly generated manifest with the right tag must not pass.
    manifest = f'desktop-update-{target}.json'
    releases = {
        'v3.2.7': ('af7d0fb9ceebf7c961bdd21afa36e2bf6898f84b',
                   '072c9ac1de8a29626018aa62b2030f7231e851d52e1d6f45d2f6cb31964fafa3'),
        'v3.2.8': ('643075b3fa441939e4aa476e53cff747703e22a3',
                   'e56b9824e4f81264b565e64ba2f4a78fa5505821aeb07c6421844f55344ddfd4'),
        'gh-v3.2.10rc1': ('56e006ebd89c50d55ce5bbbbd57e8568ce3b98e4',
                          '91e871ad02153c44148b3089cb6bae1ead40c586023e56168de6190c6e36506f'),
    }
    for tag, (source, manifest_sha) in releases.items():
        assert desktop_release.digest(root / tag / manifest) == manifest_sha
        desktop_updater.verify(root / tag, tag, source, key, [target])

    # Authentic RC manifest + different, independently valid stable installer.
    rc = 'gh-v3.2.10rc1'
    source = releases[rc][0]
    name = f'Avibe_3.2.10-rc.1_{target}.exe'
    for metadata in (manifest, manifest + '.sig'):
        shutil.copyfile(root / rc / metadata, tmp_path / metadata)
    installer = tmp_path / name
    shutil.copyfile(root / 'v3.2.8' / f'Avibe_3.2.8_{target}.exe', installer)
    with pytest.raises(subprocess.CalledProcessError):
        desktop_updater.verify(tmp_path, rc, source, key, [target])
    assert 'update artifact integrity mismatch' in capfd.readouterr().err
    shutil.copyfile(root / rc / name, installer)
    with installer.open('r+b') as stream:
        stream.seek(-1, os.SEEK_END)
        last = stream.read(1)[0]
        stream.seek(-1, os.SEEK_END)
        stream.write(bytes([last ^ 1]))
    with pytest.raises(subprocess.CalledProcessError):
        desktop_updater.verify(tmp_path, rc, source, key, [target])
    assert 'update artifact integrity mismatch' in capfd.readouterr().err


def test_produced_checksum_signatures_are_required_in_stage_upload_and_readback(tmp_path, signer, monkeypatch):
    from types import SimpleNamespace
    from tests.test_desktop_release import assemble_assets

    tag, version, source = 'v3.1.2', '3.1.2', 'a' * 40
    repo = desktop_updater.REPOSITORY
    directory = assemble_assets(tmp_path, tag=tag)
    targets = desktop_release.release_targets(tag)
    # No signing secret/service: only the Tauri CLI and Rust subprocesses are
    # substituted. Record, produce, signature check, staging and readback run.
    monkeypatch.setitem(desktop_updater.release, 'resolve', lambda *_: {'version': version})
    monkeypatch.setitem(desktop_updater.release, 'git_output', lambda *_: source)
    remote, uploads = {}, []
    monkeypatch.setitem(desktop_release._github, 'get_release', lambda *_: SimpleNamespace(draft=False))

    def run(command, **kwargs):
        if command[1:3] == ['signer', 'sign']:
            path = Path(command[3])
            Path(str(path) + '.sig').write_text(signer[1](path.read_bytes(), path.name))
        elif command[:3] == ['gh', 'release', 'upload']:
            files = [Path(p) for p in command[6:]]
            uploads.append([p.name for p in files])
            remote.update((p.name, p.read_bytes()) for p in files)
        elif command[:3] == ['gh', 'release', 'download']:
            name = command[command.index('--pattern') + 1]
            (Path(command[-1]) / name).write_bytes(remote[name])
        else:
            assert command[:3] == ['cargo', 'run', '--locked']

    def read(command, **kwargs):
        if command[:2] == ['gh', 'api']:
            return source
        assert command[:3] == ['gh', 'release', 'view']
        return json.dumps({'assets': [{'name': name} for name in remote]})

    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(subprocess, 'check_output', read)
    app = tmp_path / 'Avibe.app'
    app.mkdir()
    for target in targets:
        desktop_updater.produce(directory, tag, source, target, app)
        prefix = f'Avibe_{version}_{target}'
        expected = [prefix + suffix for suffix in ('.SOURCE.json', '.SIGNATURE', '.runtime-manifest.json')]
        expected += [f'desktop-update-{target}.json', f'desktop-update-{target}.json.sig']
        expected += [prefix + '.exe'] if 'windows' in target else [prefix + '.dmg', prefix + '.app.tar.gz']
        sums = directory / (prefix + '.SHA256SUMS')
        assert sums.read_bytes() == b''.join(
            f'{hashlib.sha256((directory / name).read_bytes()).hexdigest()}  {name}\n'.encode()
            for name in sorted(expected)
        )
    mac = tmp_path / 'mac-only'
    mac.mkdir()
    for path in directory.iterdir():
        if 'apple-darwin' in path.name:
            shutil.copyfile(path, mac / path.name)
    desktop_release.stage(mac, tag, source, repo, updater_enabled=True, macos_only=True)
    assert remote == {p.name: p.read_bytes() for p in mac.iterdir()}
    desktop_release.stage(directory, tag, source, repo, updater_enabled=True)
    desktop_release.stage(directory, tag, source, repo, updater_enabled=True)
    sigs = {f'Avibe_{version}_{target}.SHA256SUMS.sig' for target in targets}
    assert len(uploads) == 2 and sigs <= set(uploads[0] + uploads[1])
    assert all('windows' in name for name in uploads[1])
    name = sorted(sigs)[0]
    with pytest.raises(ValueError, match='Immutable desktop release asset differs'):
        remote[name] = b'changed'
        desktop_release.stage(directory, tag, source, repo, updater_enabled=True)
    del remote[name]
    with pytest.raises(ValueError, match='Missing desktop assets'):
        desktop_release.check_remote(directory, tag, source, repo, complete=True, updater_enabled=True)
    sig = directory / name
    sums = sig.with_suffix('')
    original = sums.read_bytes()
    entries = original.splitlines(keepends=True)
    # Even a valid signature must not bless a missing final entry or a stale digest.
    for changed in (b''.join(entries[:-1]), original.replace(entries[-1][:64], b'0' * 64)):
        sums.write_bytes(changed)
        sig.write_text(signer[1](changed, sums.name))
        with pytest.raises(ValueError, match='checksums differ from the final target files'):
            desktop_release.stage(directory, tag, source, repo, updater_enabled=True)
    sums.write_bytes(original)
    sig.write_text(signer[1](sums.read_bytes(), 'other.SHA256SUMS'))
    with pytest.raises(ValueError, match='trusted filename'):
        desktop_release.verify(directory, tag, source, updater_enabled=True)
    sig.unlink()
    with pytest.raises(ValueError, match='asset set'):
        desktop_release.stage(directory, tag, source, repo, updater_enabled=True)


def test_remote_tag_rebinding_prevents_signed_publication(tmp_path, monkeypatch):
    monkeypatch.setattr(desktop_release, 'verify', lambda *a, **kw: [])
    monkeypatch.setattr(desktop_release.subprocess, 'check_output', lambda *a, **kw: 'b' * 40)
    monkeypatch.setitem(desktop_release._github, 'get_release', lambda *a: pytest.fail('source mismatch reached publication'))
    with pytest.raises(ValueError, match='Live release tag'):
        desktop_release.check_remote(tmp_path, 'v3.1.2', 'a' * 40, 'avibe-bot/avibe', complete=True, updater_enabled=True)
