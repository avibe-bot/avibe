"""Tests for trusted master-only Cargo debug artifact lookup, verification, and staging."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from urllib.parse import parse_qs, urlsplit
import zipfile

import pytest
import yaml

from scripts import ci_desktop_debug_artifact as mod

ROOT = Path(__file__).resolve().parents[1]
REPO = 'avibe-bot/avibe'
REPO_ID = 1035030370
NOW = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
DIGEST_HEX = 'a' * 64
HEAD_SHA = '6' * 40
ART_DIGEST = 'sha256:' + 'b' * 64


def _key(host: str = 'macOS-ARM64') -> str:
    return f'desktop-pr-debug-v1-{host}-{DIGEST_HEX}'


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _make_artifact(
    *,
    host: str = 'macOS-ARM64',
    art_id: int = 5001,
    run_id: int = 9001,
    age_hours: float = 2.0,
    expires_in_hours: float = 46.0,
    expired: bool = False,
    head_branch: str = 'master',
    repo_id: int = REPO_ID,
    head_repo_id: int = REPO_ID,
    head_sha: str = HEAD_SHA,
    digest: str = ART_DIGEST,
    size_in_bytes: int = 21_000_000,
    name: str | None = None,
) -> dict:
    created = NOW - timedelta(hours=age_hours)
    expires = NOW + timedelta(hours=expires_in_hours)
    return {
        'id': art_id,
        'name': _key(host) if name is None else name,
        'size_in_bytes': size_in_bytes,
        'expired': expired,
        'digest': digest,
        'created_at': _iso(created),
        'expires_at': _iso(expires),
        'workflow_run': {
            'id': run_id,
            'repository_id': repo_id,
            'head_repository_id': head_repo_id,
            'head_branch': head_branch,
            'head_sha': head_sha,
        },
    }


def _make_run(
    *,
    run_id: int = 9001,
    event: str = 'push',
    head_branch: str = 'master',
    path: str = '.github/workflows/lint.yml',
    head_sha: str = HEAD_SHA,
    repo_name: str = REPO,
    head_repo_name: str = REPO,
    repo_id: int = REPO_ID,
    head_repo_id: int = REPO_ID,
    ref_workflow_ref: str = 'refs/heads/master',
    ref_workflow_path: str | None = None,
    ref_workflow_sha: str | None = None,
) -> dict:
    wf_sha = head_sha if ref_workflow_sha is None else ref_workflow_sha
    wf_path = f'{REPO}/.github/workflows/desktop-shell.yml@{wf_sha}' if ref_workflow_path is None else ref_workflow_path
    return {
        'id': run_id,
        'event': event,
        'head_branch': head_branch,
        'path': path,
        'head_sha': head_sha,
        'repository': {'id': repo_id, 'full_name': repo_name},
        'head_repository': {'id': head_repo_id, 'full_name': head_repo_name},
        'referenced_workflows': [{'path': wf_path, 'ref': ref_workflow_ref, 'sha': wf_sha}],
    }


def _make_job(
    *,
    host: str = 'macOS-ARM64',
    run_id: int = 9001,
    age_hours: float = 2.0,
    status: str = 'completed',
    conclusion: str = 'success',
    head_branch: str = 'master',
    head_sha: str = HEAD_SHA,
    labels: list[str] | None = None,
    name: str | None = None,
    upload_status: str = 'completed',
    upload_conclusion: str = 'success',
    upload_step_name: str = mod.UPLOAD_STEP_NAME,
    upload_offset_seconds: int = 0,
) -> dict:
    expected_name, expected_label = mod.PRODUCER_JOBS[host]
    created = NOW - timedelta(hours=age_hours)
    step_start = created - timedelta(seconds=3) + timedelta(seconds=upload_offset_seconds)
    step_end = created + timedelta(seconds=3) + timedelta(seconds=upload_offset_seconds)
    return {
        'id': 70001,
        'run_id': run_id,
        'name': expected_name if name is None else name,
        'status': status,
        'conclusion': conclusion,
        'head_branch': head_branch,
        'head_sha': head_sha,
        'labels': [expected_label] if labels is None else labels,
        'started_at': _iso(created - timedelta(minutes=10)),
        'completed_at': _iso(created + timedelta(seconds=20)),
        'steps': [
            {
                'name': 'Measure trusted debug dependency cache',
                'status': 'completed',
                'conclusion': 'success',
                'started_at': _iso(created - timedelta(seconds=20)),
                'completed_at': _iso(created - timedelta(seconds=4)),
            },
            {
                'name': upload_step_name,
                'status': upload_status,
                'conclusion': upload_conclusion,
                'started_at': _iso(step_start),
                'completed_at': _iso(step_end),
            },
        ],
    }


def test_desktop_shell_artifact_wiring_and_permissions_contract():
    shell = yaml.safe_load((ROOT / '.github/workflows/desktop-shell.yml').read_text(encoding='utf-8'))
    assert shell['permissions'] == {'contents': 'read', 'actions': 'read'}
    steps = shell['jobs']['shell']['steps']
    by_id = {s['id']: s for s in steps if 'id' in s}

    key_inputs = by_id['cargo-key']['env']['BUILD_INPUTS']
    for required in (
        'desktop/Cargo.lock',
        'desktop/**/Cargo.toml',
        '**/.cargo/config*',
        '**/rust-toolchain*',
        '.github/workflows/desktop-shell.yml',
        'scripts/desktop_debug_cache.py',
        'scripts/ci_desktop_debug_artifact.py',
    ):
        assert required in key_inputs

    master_only = "github.event_name == 'push' && github.ref == 'refs/heads/master'"
    for step_id in ('trusted-artifact', 'artifact-read', 'artifact-unpack', 'cargo-artifact-save'):
        step = by_id[step_id]
        assert master_only in step['if'], step_id
        assert step['continue-on-error'] is True, step_id
        assert 'timeout-minutes' in step, step_id

    download = by_id['artifact-read']
    assert download['uses'] == 'actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333'
    assert download['with'] == {
        'artifact-ids': '${{ steps.trusted-artifact.outputs.artifact_id }}',
        'run-id': '${{ steps.trusted-artifact.outputs.run_id }}',
        'repository': '${{ github.repository }}',
        'github-token': '${{ github.token }}',
        'path': '${{ runner.temp }}/desktop-debug-artifact',
        'skip-decompress': True,
        'digest-mismatch': 'error',
    }
    assert 'name' not in download['with']

    upload = by_id['cargo-artifact-save']
    assert upload['name'] == mod.UPLOAD_STEP_NAME
    assert upload['uses'] == 'actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9'
    assert upload['with'] == {
        'name': '${{ steps.cargo-key.outputs.key }}',
        'path': '${{ runner.temp }}/desktop-debug-deps.tar.gz',
        'retention-days': mod.ARTIFACT_RETENTION_DAYS,
        'compression-level': 0,
        'if-no-files-found': 'error',
        'overwrite': False,
    }


@pytest.mark.parametrize('host', sorted(mod.PRODUCER_JOBS))
def test_lookup_accepts_verified_master_push_producer_including_paginated_jobs(host):
    art = _make_artifact(host=host, art_id=5123, run_id=9123)
    run = _make_run(run_id=9123)
    job = _make_job(host=host, run_id=9123)

    def api_get(endpoint: str):
        parsed = urlsplit(endpoint)
        q = parse_qs(parsed.query)
        if parsed.path.endswith('/actions/artifacts'):
            assert q['name'] == [_key(host)]
            assert q['per_page'] == [str(mod.ARTIFACT_LIST_PER_PAGE)]
            return {'total_count': 1, 'artifacts': [art]}, NOW
        if parsed.path.endswith('/actions/runs/9123'):
            return run, NOW
        if parsed.path.endswith('/actions/runs/9123/jobs'):
            assert q['filter'] == ['latest']
            assert q['per_page'] == [str(mod.JOB_PAGE_SIZE)]
            page = int(q['page'][0])
            filler = [{'id': i, 'name': f'other-{i}'} for i in range(mod.JOB_PAGE_SIZE)]
            if page == 1:
                return {'total_count': 61, 'jobs': filler}, NOW
            if page == 2:
                return {'total_count': 61, 'jobs': filler}, NOW
            return {'total_count': 61, 'jobs': [job]}, NOW
        raise AssertionError(f'Unexpected endpoint: {endpoint}')

    result = mod.lookup_trusted_artifact(
        repo=REPO, host=host, exact_key=_key(host), current_run_id=9999, api_get=api_get, clock=lambda: NOW,
    )
    assert result.status == 'hit'
    assert result.reason == 'verified-master-push'
    assert result.selected == mod.SelectedArtifact(
        artifact_id=5123,
        run_id=9123,
        digest=ART_DIGEST,
        size_in_bytes=21_000_000,
        age_seconds=7200,
        head_sha=HEAD_SHA,
    )
    assert result.checked_runs == 1
    assert result.api_calls == 5


def test_lookup_cold_miss_is_single_bounded_api_call():
    calls = []

    def api_get(endpoint: str):
        calls.append(endpoint)
        return {'total_count': 0, 'artifacts': []}, NOW

    result = mod.lookup_trusted_artifact(
        repo=REPO, host='macOS-ARM64', exact_key=_key('macOS-ARM64'), current_run_id=9999, api_get=api_get, clock=lambda: NOW,
    )
    assert result.status == 'miss'
    assert result.reason == 'no-exact-artifact'
    assert result.selected is None
    assert result.api_calls == 1
    assert result.checked_runs == 0
    assert len(calls) == 1


@pytest.mark.parametrize('case', [
    'pull_request',
    'pull_request_target',
    'workflow_dispatch',
    'schedule',
    'merge_group',
    'fork_repo',
    'non_master_branch',
    'wrong_workflow_path',
    'tag_named_master',
    'wrong_reusable_workflow',
    'head_sha_mismatch',
    'prefix_name_spoof',
    'wrong_host_key',
    'self_run',
    'expired',
    'stale_24h',
    'near_expiry',
    'future_created_at',
    'oversize',
    'bad_digest',
    'job_in_progress',
    'job_failed',
    'job_wrong_label',
    'job_duplicate',
    'upload_step_skipped',
    'upload_step_failed',
    'artifact_outside_upload_window',
    'incomplete_job_pages',
])
def test_lookup_rejects_untrusted_spoofed_expired_or_incomplete_producers(case):
    art_kw: dict = {}
    run_kw: dict = {}
    job_kw: dict = {}
    extra_jobs: list[dict] = []
    job_total_override: int | None = None

    if case in {'pull_request', 'pull_request_target', 'workflow_dispatch', 'schedule', 'merge_group'}:
        run_kw['event'] = case
    elif case == 'fork_repo':
        art_kw['head_repo_id'] = 999999
    elif case == 'non_master_branch':
        art_kw['head_branch'] = 'feat/spoof'
    elif case == 'wrong_workflow_path':
        run_kw['path'] = '.github/workflows/evil.yml'
    elif case == 'tag_named_master':
        run_kw['ref_workflow_ref'] = 'refs/tags/master'
    elif case == 'wrong_reusable_workflow':
        run_kw['ref_workflow_path'] = f'{REPO}/.github/workflows/other.yml@{HEAD_SHA}'
    elif case == 'head_sha_mismatch':
        run_kw['head_sha'] = '7' * 40
    elif case == 'prefix_name_spoof':
        art_kw['name'] = _key('macOS-ARM64') + '-9001-1'
    elif case == 'wrong_host_key':
        art_kw['name'] = _key('Windows-X64')
    elif case == 'self_run':
        art_kw['run_id'] = 9999
    elif case == 'expired':
        art_kw['expired'] = True
    elif case == 'stale_24h':
        art_kw['age_hours'] = 24.0
    elif case == 'near_expiry':
        art_kw['expires_in_hours'] = 0.5
    elif case == 'future_created_at':
        art_kw['age_hours'] = -0.1
    elif case == 'oversize':
        art_kw['size_in_bytes'] = mod.ARTIFACT_MAX_BYTES + 1
    elif case == 'bad_digest':
        art_kw['digest'] = 'md5:deadbeef'
    elif case == 'job_in_progress':
        job_kw['status'] = 'in_progress'
        job_kw['conclusion'] = None
    elif case == 'job_failed':
        job_kw['conclusion'] = 'failure'
    elif case == 'job_wrong_label':
        job_kw['labels'] = ['ubuntu-latest']
    elif case == 'job_duplicate':
        extra_jobs.append(_make_job())
    elif case == 'upload_step_skipped':
        job_kw['upload_conclusion'] = 'skipped'
    elif case == 'upload_step_failed':
        job_kw['upload_conclusion'] = 'failure'
    elif case == 'artifact_outside_upload_window':
        job_kw['upload_offset_seconds'] = -120
    elif case == 'incomplete_job_pages':
        job_total_override = 999

    art = _make_artifact(**art_kw)
    run = _make_run(**run_kw)
    job = _make_job(**job_kw)
    run_api_calls = 0

    def api_get(endpoint: str):
        nonlocal run_api_calls
        parsed = urlsplit(endpoint)
        if parsed.path.endswith('/actions/artifacts'):
            return {'total_count': 1, 'artifacts': [art]}, NOW
        if parsed.path.endswith(f"/actions/runs/{art['workflow_run']['id']}"):
            run_api_calls += 1
            return run, NOW
        if parsed.path.endswith(f"/actions/runs/{art['workflow_run']['id']}/jobs"):
            jobs = [job, *extra_jobs]
            total = len(jobs) if job_total_override is None else job_total_override
            if job_total_override is not None:
                jobs = [{'id': i, 'name': f'filler-{i}'} for i in range(mod.JOB_PAGE_SIZE)]
            return {'total_count': total, 'jobs': jobs}, NOW
        raise AssertionError(f'Unexpected endpoint: {endpoint}')

    result = mod.lookup_trusted_artifact(
        repo=REPO, host='macOS-ARM64', exact_key=_key('macOS-ARM64'), current_run_id=9999, api_get=api_get, clock=lambda: NOW,
    )
    assert result.selected is None
    assert result.status == 'miss'
    if case in {'fork_repo', 'non_master_branch', 'prefix_name_spoof', 'wrong_host_key', 'self_run',
                'expired', 'stale_24h', 'near_expiry', 'future_created_at', 'oversize', 'bad_digest'}:
        assert run_api_calls == 0


def test_lookup_caps_run_checks_and_survives_pr_name_flooding_and_api_errors():
    # 1) Bounded run checks across 8 untrusted workflow_dispatch runs.
    dispatches = [_make_artifact(art_id=6000 + i, run_id=8000 + i, age_hours=0.1 * i) for i in range(1, 9)]

    def dispatch_api(endpoint: str):
        parsed = urlsplit(endpoint)
        if parsed.path.endswith('/actions/artifacts'):
            return {'total_count': len(dispatches), 'artifacts': dispatches}, NOW
        rid = int(parsed.path.split('/actions/runs/')[1].split('/')[0])
        return _make_run(run_id=rid, event='workflow_dispatch'), NOW

    bounded = mod.lookup_trusted_artifact(
        repo=REPO, host='macOS-ARM64', exact_key=_key('macOS-ARM64'), current_run_id=9999, api_get=dispatch_api, clock=lambda: NOW,
    )
    assert bounded.selected is None
    assert bounded.reason == 'run-check-budget-exhausted'
    assert bounded.checked_runs == mod.MAX_RUN_CHECKS

    # 2) >100 fake PR artifacts overflow page 1 -> bounded fallback finds real master push run.
    pr_flood = [_make_artifact(art_id=100 + i, run_id=1000 + i, head_branch=f'pr-{i}') for i in range(100)]
    real_art = _make_artifact(art_id=7777, run_id=8888)
    real_run = _make_run(run_id=8888)
    real_job = _make_job(run_id=8888)

    def flood_api(endpoint: str):
        parsed = urlsplit(endpoint)
        if parsed.path.endswith('/actions/artifacts'):
            return {'total_count': 101, 'artifacts': pr_flood}, NOW
        if parsed.path.endswith('/actions/workflows/lint.yml/runs'):
            return {'workflow_runs': [real_run]}, NOW
        if parsed.path.endswith('/actions/runs/8888/artifacts'):
            return {'total_count': 1, 'artifacts': [real_art]}, NOW
        if parsed.path.endswith('/actions/runs/8888'):
            return real_run, NOW
        if parsed.path.endswith('/actions/runs/8888/jobs'):
            return {'total_count': 1, 'jobs': [real_job]}, NOW
        raise AssertionError(f'Unexpected endpoint: {endpoint}')

    recovered = mod.lookup_trusted_artifact(
        repo=REPO, host='macOS-ARM64', exact_key=_key('macOS-ARM64'), current_run_id=9999, api_get=flood_api, clock=lambda: NOW,
    )
    assert recovered.status == 'hit'
    assert recovered.selected is not None and recovered.selected.artifact_id == 7777

    # 3) Transient API failure on initial listing degrades cleanly to status='error'.
    def broken_api(_endpoint: str):
        raise mod.ApiError('HTTP 502')

    errored = mod.lookup_trusted_artifact(
        repo=REPO, host='macOS-ARM64', exact_key=_key('macOS-ARM64'), current_run_id=9999, api_get=broken_api, clock=lambda: NOW,
    )
    assert errored.status == 'error'
    assert errored.selected is None


@pytest.mark.parametrize('event,ref', [
    ('pull_request', 'refs/pull/12/merge'),
    ('workflow_dispatch', 'refs/heads/master'),
    ('push', 'refs/heads/other'),
    ('push', 'refs/tags/master'),
])
def test_cli_refuses_non_master_push_events(monkeypatch, event, ref):
    monkeypatch.setenv('GITHUB_EVENT_NAME', event)
    monkeypatch.setenv('GITHUB_REF', ref)
    with pytest.raises(SystemExit):
        mod.main(['lookup'])
    with pytest.raises(SystemExit):
        mod.main(['unpack'])


def _build_real_zip(tmp_path: Path, tar_bytes: bytes, *, zip_members: dict[str, bytes] | None = None, symlink_member: bool = False) -> tuple[Path, str, int]:
    dl_dir = tmp_path / 'download'
    dl_dir.mkdir(exist_ok=True)
    zpath = dl_dir / f'{_key()}.zip'
    with zipfile.ZipFile(zpath, 'w', compression=zipfile.ZIP_STORED) as zf:
        if symlink_member:
            info = zipfile.ZipInfo(mod.ARCHIVE_MEMBER_NAME)
            info.external_attr = 0o120777 << 16
            zf.writestr(info, b'/etc/passwd')
        elif zip_members is not None:
            for member_name, payload in zip_members.items():
                zf.writestr(member_name, payload)
        else:
            zf.writestr(mod.ARCHIVE_MEMBER_NAME, tar_bytes)
    raw = zpath.read_bytes()
    return dl_dir, 'sha256:' + hashlib.sha256(raw).hexdigest(), len(raw)


@pytest.mark.parametrize('layout', ['unit', 'legacy_hardlink'])
def test_real_producer_archive_through_artifact_zip_verify_and_stage(tmp_path, monkeypatch, layout):
    workflow = yaml.safe_load((ROOT / '.github/workflows/desktop-shell.yml').read_text(encoding='utf-8'))
    job = workflow['jobs']['shell']
    steps = {s['id']: s for s in job['steps'] if 'id' in s}
    cwd = job['defaults']['run']['working-directory']

    producer = tmp_path / 'master'
    consumer = tmp_path / 'consumer'
    (producer / 'desktop').mkdir(parents=True)
    (producer / 'scripts').mkdir()
    (consumer / 'desktop').mkdir(parents=True)
    shutil.copyfile(ROOT / 'desktop/Cargo.lock', producer / 'desktop/Cargo.lock')
    shutil.copyfile(ROOT / 'scripts/desktop_debug_cache.py', producer / 'scripts/desktop_debug_cache.py')

    unit = '0123456789abcdef'
    build_unit = 'fedcba9876543210'
    profile = producer / 'desktop/target/debug'
    if layout == 'unit':
        expected = {
            f'build/syn/{unit}/fingerprint/lib-syn': b'c78d9beeaa991ab0',
            f'build/syn/{unit}/out/libsyn-{unit}.rlib': b'!<arch>\nfixture',
            f'build/syn/{unit}/out/generated.h': b'header',
        }
        for rel, content in expected.items():
            target = profile / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
    else:
        for directory in ('build', '.fingerprint', 'deps'):
            (profile / directory).mkdir(parents=True)
        expected = {
            f'.fingerprint/syn-{unit}/lib-syn': b'c78d9beeaa991ab0',
            f'deps/libsyn-{unit}.rlib': b'!<arch>\nfixture',
            f'.fingerprint/proc-macro2-{build_unit}/build-script-build': b'abcdef0123456789',
            f'build/proc-macro2-{build_unit}/build_script_build-{build_unit}': b'compiled-build-script',
        }
        for rel, content in expected.items():
            target = profile / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        # Model Cargo's hard-linked build-script executable pair in the legacy layout.
        hardlink_src = profile / f'build/proc-macro2-{build_unit}/build_script_build-{build_unit}'
        hardlink_dst = profile / f'build/proc-macro2-{build_unit}/build-script-build'
        os.link(hardlink_src, hardlink_dst)
        expected[f'build/proc-macro2-{build_unit}/build-script-build'] = b'compiled-build-script'

    # Simulate repository-headroom exhaustion on Actions cache: cache save is blocked,
    # artifact admission still succeeds and packs the real 9-crate bundle.
    inventory = tmp_path / 'inventory.tsv'
    inventory.write_text('refs/pull/1/merge\tother\t9500000000\n', encoding='utf-8')
    out_file = tmp_path / 'producer-output'
    summary = tmp_path / 'summary'
    env = {
        **os.environ,
        'COPYFILE_DISABLE': '1',
        'FIXTURE_PYTHON': sys.executable,
        'RUNNER_TEMP': str(tmp_path),
        'RUNNER_OS': 'macOS',
        'RUNNER_ARCH': 'ARM64',
        'GITHUB_REPOSITORY': REPO,
        'GITHUB_OUTPUT': str(out_file),
        'GITHUB_STEP_SUMMARY': str(summary),
        'ARTIFACT_NEEDED': 'true',
        'CHECK_ACTIONS_CACHE': 'true',
    }
    script = '''cargo() { [[ "$1" == metadata ]] && echo '{"packages":[]}'; }
    gh() { test "$1" = api && cat "$RUNNER_TEMP/inventory.tsv"; }
    python() { "$FIXTURE_PYTHON" "$@"; }
    ''' + steps['cargo-size']['run']
    res = subprocess.run(['bash', '-c', script], cwd=producer / cwd, env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert out_file.read_text(encoding='utf-8').splitlines() == ['artifact_fits=true']

    # When a fresh verified artifact was already restored and staged, do not re-upload on every push.
    out_reuse = tmp_path / 'producer-output-reuse'
    res_reuse = subprocess.run(
        ['bash', '-c', script],
        cwd=producer / cwd,
        env={**env, 'GITHUB_OUTPUT': str(out_reuse), 'ARTIFACT_NEEDED': 'false', 'CHECK_ACTIONS_CACHE': 'true'},
        capture_output=True,
        text=True,
    )
    assert res_reuse.returncode == 0, res_reuse.stderr
    assert not out_reuse.exists()

    produced_path = tmp_path / 'desktop-debug-deps.tar.gz'
    if layout == 'legacy_hardlink':
        with tarfile.open(produced_path, 'r:gz') as tar:
            assert any(member.islnk() for member in tar.getmembers()), 'Expected tar to encode Cargo hardlink as LNKTYPE'

    produced_tar = produced_path.read_bytes()
    dl_dir, expected_digest, expected_size = _build_real_zip(tmp_path, produced_tar)

    staged_archive = tmp_path / 'verified/desktop-debug-deps.tar.gz'
    archive_bytes, file_count = mod.unpack_verified_artifact(
        download_dir=dl_dir,
        output_archive=staged_archive,
        expected_digest=expected_digest,
        expected_size=expected_size,
    )
    assert archive_bytes == len(produced_tar)
    assert file_count == len(expected)
    assert not dl_dir.exists()

    monkeypatch.chdir(consumer / cwd)
    monkeypatch.setenv('RUNNER_TEMP', str(staged_archive.parent))
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    monkeypatch.setenv('RESTORE_SOURCE', 'artifact')
    exec(steps['reuse']['run'], {})
    restored = consumer / 'desktop/target/debug'
    assert {p.relative_to(restored).as_posix(): p.read_bytes() for p in restored.rglob('*') if p.is_file()} == expected
    assert 'Desktop Cargo: installed exact debug-profile dependency cache (source=artifact).' in summary.read_text(encoding='utf-8')


@pytest.mark.parametrize('mode', [
    'digest_mismatch',
    'size_mismatch',
    'extra_zip_entry',
    'wrong_zip_member_name',
    'zip_symlink',
    'tar_escape_parent',
    'tar_outside_debug',
    'tar_symlink',
    'tar_hardlink_outside_debug',
    'tar_hardlink_escape_parent',
    'tar_hardlink_unseen_target',
    'tar_hardlink_to_dir',
    'tar_hardlink_self',
    'tar_empty',
    'tar_corrupt',
])
def test_unpack_rejects_tampered_or_unsafe_downloads_and_clears_stale_archive(tmp_path, mode):
    buf = io.BytesIO()
    if mode == 'tar_corrupt':
        buf.write(b'not-a-valid-gzip-tar')
    else:
        with tarfile.open(fileobj=buf, mode='w:gz') as tar:
            if mode == 'tar_escape_parent':
                info = tarfile.TarInfo('debug/../../evil.txt')
                info.size = 1
                tar.addfile(info, io.BytesIO(b'x'))
            elif mode == 'tar_outside_debug':
                info = tarfile.TarInfo('other/file.txt')
                info.size = 1
                tar.addfile(info, io.BytesIO(b'x'))
            elif mode == 'tar_symlink':
                info = tarfile.TarInfo('debug/link')
                info.type = tarfile.SYMTYPE
                info.linkname = '/etc/passwd'
                tar.addfile(info)
            elif mode in {
                'tar_hardlink_outside_debug',
                'tar_hardlink_escape_parent',
                'tar_hardlink_unseen_target',
                'tar_hardlink_to_dir',
                'tar_hardlink_self',
            }:
                dir_info = tarfile.TarInfo('debug/build')
                dir_info.type = tarfile.DIRTYPE
                tar.addfile(dir_info)
                reg = tarfile.TarInfo('debug/build/seen')
                reg.size = 4
                tar.addfile(reg, io.BytesIO(b'data'))
                lnk = tarfile.TarInfo('debug/build/alias')
                lnk.type = tarfile.LNKTYPE
                lnk.linkname = {
                    'tar_hardlink_outside_debug': 'other/file',
                    'tar_hardlink_escape_parent': 'debug/../../evil',
                    'tar_hardlink_unseen_target': 'debug/build/later',
                    'tar_hardlink_to_dir': 'debug/build',
                    'tar_hardlink_self': 'debug/build/alias',
                }[mode]
                tar.addfile(lnk)
                if mode == 'tar_hardlink_unseen_target':
                    later = tarfile.TarInfo('debug/build/later')
                    later.size = 4
                    tar.addfile(later, io.BytesIO(b'data'))
            elif mode == 'tar_empty':
                info = tarfile.TarInfo('debug')
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info = tarfile.TarInfo('debug/deps/liba.rlib')
                info.size = 8
                tar.addfile(info, io.BytesIO(b'!<arch>\n'))
    tar_bytes = buf.getvalue()

    zip_members = None
    symlink_member = False
    if mode == 'extra_zip_entry':
        zip_members = {mod.ARCHIVE_MEMBER_NAME: tar_bytes, 'extra.txt': b'nope'}
    elif mode == 'wrong_zip_member_name':
        zip_members = {'other.tar.gz': tar_bytes}
    elif mode == 'zip_symlink':
        symlink_member = True

    dl_dir, digest, size = _build_real_zip(tmp_path, tar_bytes, zip_members=zip_members, symlink_member=symlink_member)
    if mode == 'digest_mismatch':
        digest = 'sha256:' + '0' * 64
    elif mode == 'size_mismatch':
        size += 1

    output_archive = tmp_path / 'desktop-debug-deps.tar.gz'
    output_archive.write_bytes(b'stale-previous-archive')

    with pytest.raises((ValueError, tarfile.TarError, zipfile.BadZipFile, EOFError)):
        mod.unpack_verified_artifact(
            download_dir=dl_dir,
            output_archive=output_archive,
            expected_digest=digest,
            expected_size=size,
        )
    assert not output_archive.exists()


def test_gh_api_json_forces_utf8_and_wraps_decode_errors(monkeypatch):
    seen_kwargs = {}

    def ok_call(cmd, **kwargs):
        seen_kwargs.update(kwargs)
        return 'HTTP/2.0 200 OK\r\nDate: Fri, 04 Dec 2026 12:00:00 GMT\r\n\r\n{"title": "\u524d\u7aef\u4fee\u590d"}'

    monkeypatch.setattr(mod.subprocess, 'check_output', ok_call)
    payload, server_now = mod.gh_api_json('repos/avibe-bot/avibe/actions/runs/1')
    assert seen_kwargs['encoding'] == 'utf-8'
    assert seen_kwargs['text'] is True
    assert payload == {'title': '前端修复'}
    assert server_now == NOW

    def bad_utf8(cmd, **kwargs):
        raise UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid start byte')

    monkeypatch.setattr(mod.subprocess, 'check_output', bad_utf8)
    with pytest.raises(mod.ApiError):
        mod.gh_api_json('repos/avibe-bot/avibe/actions/runs/1')
