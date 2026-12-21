"""Exercise Windows publication admission without executing the installer or using the network."""
import hashlib
import io
import json
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from scripts import windows_uia_gate as gate


TAG = 'gh-v3.2.15rc10'
TARGET = 'x86_64-pc-windows-msvc'
EXE = f'Avibe_3.2.15-rc.10_{TARGET}.exe'
DIGEST = hashlib.sha256(b'signed').hexdigest()
ROWS = dict.fromkeys(('ask_once', 'yes_cmd_and_powershell', 'not_now_ends', 'failed_completion_keeps_script_running',
                      'stop_system_tray', 'uninstall_keeps_desktop_running'), True)


@pytest.mark.parametrize('fault', ['none', 'missing', 'duplicate', 'extra', 'wrong-tag', 'wrong-hash', 'integer',
                                   'missing-row', 'extra-row', *ROWS])
def test_only_complete_exact_evidence_can_export_the_tested_hash(tmp_path, fault):
    (tmp_path / EXE).write_bytes(b'signed')
    result = tmp_path / 'result.json'
    data = {'tag': TAG, 'sha256': DIGEST, 'rows': ROWS.copy()}
    if fault in ROWS:
        data['rows'][fault] = False
    elif fault == 'missing-row':
        data['rows'].pop('ask_once')
    elif fault == 'extra-row':
        data['rows']['unknown'] = True
    elif fault == 'integer':
        data['rows']['ask_once'] = 1
    elif fault == 'extra':
        data['other'] = True
    elif fault == 'wrong-tag':
        data['tag'] = 'v3.2.15'
    elif fault == 'wrong-hash':
        data['sha256'] = '0' * 64
    text = json.dumps(data)
    if fault == 'duplicate':
        text = text.replace('"ask_once":', '"ask_once":false,"ask_once":')
    if fault != 'missing':
        result.write_text(text)
    output = tmp_path / 'outputs'
    proc = subprocess.run([sys.executable, '-I', gate.__file__, 'validate'], cwd=tmp_path, capture_output=True,
                          env={'RELEASE_TAG': TAG, 'INSTALLER_SHA256': DIGEST, 'PACKAGE_DIR': str(tmp_path),
                               'RESULT_PATH': str(result), 'GITHUB_OUTPUT': str(output),
                               'GITHUB_STEP_SUMMARY': str(tmp_path / 'summary')})
    if fault == 'none':
        assert proc.returncode == 0, proc.stderr
        assert output.read_text() == f'tested_sha256={DIGEST}\n'
    else:
        assert proc.returncode and not output.exists()


@pytest.mark.parametrize('fault', ['none', 'missing', 'modified', 'empty-proof', 'wrong-proof', 'empty-pin'])
def test_attach_rechecks_exe_against_signing_and_uia(tmp_path, fault):
    if fault != 'missing':
        (tmp_path / EXE).write_bytes(b'changed' if fault == 'modified' else b'signed')
    proc = subprocess.run([sys.executable, '-I', gate.__file__, 'admit'], cwd=tmp_path, capture_output=True,
                          env={'RELEASE_TAG': TAG, 'PACKAGE_DIR': str(tmp_path), 'GITHUB_STEP_SUMMARY': str(tmp_path / 's'),
                               'INSTALLER_SHA256': '' if fault == 'empty-pin' else DIGEST,
                               'TESTED_SHA256': {'empty-proof': '', 'wrong-proof': 'a' * 64}.get(fault, DIGEST)})
    assert (proc.returncode == 0) == (fault == 'none'), proc.stderr


@pytest.mark.parametrize('status', [200, 403, 404])
def test_mirror_readback_identifies_both_requests_and_only_accepts_404_for_absence(monkeypatch, status):
    # The public mirror rejects Python-urllib's default User-Agent, including on HEAD.
    requests = []

    def open_request(request, timeout):
        assert isinstance(request, urllib.request.Request)
        assert request.get_header('User-agent') == 'avibe-windows-uia-gate/1'
        requests.append((request.get_method(), request.full_url))
        if request.get_method() == 'HEAD' and status != 200:
            raise urllib.error.HTTPError(request.full_url, status, 'fixture', {}, None)
        return io.BytesIO(b'index')

    monkeypatch.setattr(urllib.request, 'urlopen', open_request)
    assert gate._mirror('index/releases.json') == b'index'
    if status == 404:
        gate._require_no_mirror_object(TAG)
    else:
        with pytest.raises(ValueError if status == 200 else urllib.error.HTTPError):
            gate._require_no_mirror_object(TAG)
    assert requests == [('GET', 'https://dl.avibe.bot/index/releases.json'),
                        ('HEAD', f'https://dl.avibe.bot/releases/{TAG}/{EXE}')]


@pytest.mark.parametrize('fault', ['none', 'github-exe', 'github-manifest', 'mirror-exe', 'mirror-manifest',
                                   'no-previous', 'bad-url', 'wrong-digest'])
def test_withheld_reads_actual_previous_windows_manifest_and_both_asset_surfaces(fault):
    manifest = f'desktop-update-{TARGET}.json'
    prior = EXE.replace('rc.10', 'rc.9')
    tag = TAG.replace('rc10', 'rc9')
    assets = [{'name': n, 'sha256': DIGEST} for n in (manifest, manifest + '.sig', prior)]
    previous = {'tag': tag, 'prerelease': True, 'assets': assets}
    github = [{'name': 'other'}]
    current = {'tag': TAG, 'prerelease': True, 'assets': []}
    if fault.startswith(('github-', 'mirror-')):
        (github if fault.startswith('github') else current['assets']).append(
            {'name': EXE if fault.endswith('exe') else manifest})
    index = {'repository': 'avibe-bot/avibe', 'schema_version': 1, 'releases': [current, previous]}
    if fault == 'no-previous':
        index['releases'].remove(previous)

    def fetch(path):
        assert path == f'releases/{tag}/{manifest}'
        return {'tag': tag, 'target': TARGET, 'platforms': {'windows-x86_64': {
            'url': f'https://github.com/avibe-bot/avibe/releases/download/{tag}/{EXE if fault == "bad-url" else prior}',
            'sha256': 'a' * 64 if fault == 'wrong-digest' else DIGEST}}}

    if fault == 'none':
        assert prior in gate.verify_withheld(TAG, github, index, fetch)
    else:
        with pytest.raises(ValueError):
            gate.verify_withheld(TAG, github, index, fetch)
