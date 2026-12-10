"""Tests for trusted master-produced Cargo debug artifact lookup, verification, and staging."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import lzma
import os
from pathlib import Path
import re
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
    assert by_id['cargo-key']['env']['MATRIX_OS'] == '${{ matrix.os }}'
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
    pr_or_master = "github.event_name == 'pull_request'"
    for step_id in ('trusted-artifact', 'artifact-read', 'artifact-unpack'):
        step = by_id[step_id]
        assert pr_or_master in step['if'], step_id
        assert master_only in step['if'] or "github.event_name == 'push' && github.ref == 'refs/heads/master'" in step['if'], step_id
        assert "matrix.os != 'xcode-27'" not in step['if'], step_id
        assert step['continue-on-error'] is True, step_id
        assert 'timeout-minutes' in step, step_id
    assert by_id['trusted-artifact']['env']['MATRIX_OS'] == '${{ matrix.os }}'
    assert "steps.trusted-artifact.outputs.found == 'true'" in by_id['artifact-read']['if']
    assert "steps.trusted-artifact.outputs.fresh == 'true'" in by_id['artifact-read']['if']

    upload = by_id['cargo-artifact-save']
    assert master_only in upload['if']
    assert pr_or_master not in upload['if']
    assert upload['continue-on-error'] is True
    assert 'timeout-minutes' in upload

    limit_match = re.search(r'\bartifact_limit=(\d+)\b', by_id['cargo-size']['run'])
    assert limit_match is not None
    assert int(limit_match.group(1)) == mod.ARCHIVE_MAX_BYTES
    assert 0 < mod.ARCHIVE_MAX_BYTES < mod.ARTIFACT_MAX_BYTES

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

    assert upload['name'] == mod.UPLOAD_STEP_NAME
    assert upload['uses'] == 'actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9'
    assert upload['with'] == {
        'name': '${{ steps.cargo-key.outputs.key }}',
        'path': '${{ runner.temp }}/desktop-debug-deps.tar.xz',
        'retention-days': mod.ARTIFACT_RETENTION_DAYS,
        'compression-level': 0,
        'if-no-files-found': 'error',
        'overwrite': False,
    }


@pytest.mark.parametrize('matrix_os,runner_os,runner_arch,expected_prefix', [
    ('macos-26', 'macOS', 'ARM64', 'desktop-pr-debug-v1-macOS-ARM64-'),
    ('xcode-27', 'macOS', 'ARM64', 'desktop-pr-debug-v1-macOS-ARM64-xcode-27-'),
    ('windows-latest', 'Windows', 'X64', 'desktop-pr-debug-v1-Windows-X64-'),
    ('unknown-os', 'macOS', 'ARM64', None),
])
def test_cargo_key_step_isolates_xcode27_from_macos26_and_rejects_unknown_matrix(
    tmp_path, matrix_os, runner_os, runner_arch, expected_prefix,
):
    shell = yaml.safe_load((ROOT / '.github/workflows/desktop-shell.yml').read_text(encoding='utf-8'))
    step = next(s for s in shell['jobs']['shell']['steps'] if s.get('id') == 'cargo-key')
    fake_bin = tmp_path / 'bin'
    fake_bin.mkdir()
    for tool in ('rustc', 'cargo', 'clippy-driver', 'xcodebuild', 'xcrun'):
        stub = fake_bin / tool
        stub.write_text(f'#!/bin/sh\necho "{tool}-1.0"\n', encoding='utf-8')
        stub.chmod(0o755)
    out_file = tmp_path / 'github-output'
    env = {
        **os.environ,
        'PATH': f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        'FIXTURE_PYTHON': sys.executable,
        'MATRIX_OS': matrix_os,
        'RUNNER_OS': runner_os,
        'RUNNER_ARCH': runner_arch,
        'ImageOS': matrix_os,
        'ImageVersion': '20261208.1',
        'BUILD_INPUTS': 'abc123',
        'SDKROOT': '/Applications/Xcode.app/SDK',
        'GITHUB_OUTPUT': str(out_file),
    }
    script = 'python() { "$FIXTURE_PYTHON" "$@"; }\n' + step['run']
    res = subprocess.run(['bash', '-c', script], env=env, capture_output=True, text=True)
    if expected_prefix is None:
        assert res.returncode != 0
        assert 'Unsupported matrix.os' in res.stderr
        assert not out_file.exists()
        return
    assert res.returncode == 0, res.stderr
    lines = out_file.read_text(encoding='utf-8').splitlines()
    assert len(lines) == 1 and lines[0].startswith('key=' + expected_prefix)
    key = lines[0].split('=', 1)[1]
    resolved_host = mod.resolve_artifact_host(runner_os, runner_arch, matrix_os)
    assert mod.key_pattern_for_host(resolved_host).fullmatch(key)
    for other_host in mod.PRODUCER_JOBS:
        if other_host != resolved_host:
            assert not mod.key_pattern_for_host(other_host).fullmatch(key)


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
    ('workflow_dispatch', 'refs/heads/master'),
    ('schedule', 'refs/heads/master'),
    ('pull_request_target', 'refs/heads/master'),
    ('merge_group', 'refs/heads/gh-readonly-queue/master/pr-1'),
    ('push', 'refs/heads/other'),
    ('push', 'refs/tags/master'),
])
def test_cli_refuses_disallowed_events(monkeypatch, event, ref):
    monkeypatch.setenv('GITHUB_EVENT_NAME', event)
    monkeypatch.setenv('GITHUB_REF', ref)
    with pytest.raises(SystemExit):
        mod.main(['lookup'])
    with pytest.raises(SystemExit):
        mod.main(['unpack'])
    with pytest.raises(SystemExit):
        mod.main(['cache-budget', '--prepack'])
    with pytest.raises(SystemExit):
        mod.main(['cache-budget', '--bytes', '100'])


@pytest.mark.parametrize('age_hours,expect_master_hit,expect_pr_fresh', [
    (2.0, True, 'true'),
    (30.0, False, 'false'),
])
def test_pull_request_cli_reads_verified_master_xcode27_artifact_and_refuses_cache_budget(
    tmp_path, monkeypatch, age_hours, expect_master_hit, expect_pr_fresh,
):
    host = 'macOS-ARM64-xcode-27'
    art = _make_artifact(host=host, art_id=5270, run_id=9270, age_hours=age_hours, expires_in_hours=18.0)
    run = _make_run(run_id=9270)
    job = _make_job(host=host, run_id=9270, age_hours=age_hours)

    def api_get(endpoint: str):
        parsed = urlsplit(endpoint)
        if parsed.path.endswith('/actions/artifacts'):
            return {'total_count': 1, 'artifacts': [art]}, NOW
        if parsed.path.endswith('/actions/runs/9270'):
            return run, NOW
        if parsed.path.endswith('/actions/runs/9270/jobs'):
            return {'total_count': 1, 'jobs': [job]}, NOW
        raise AssertionError(f'Unexpected endpoint: {endpoint}')

    # Master push requires <24h freshness so it refreshes before 48h expiry.
    master_res = mod.lookup_trusted_artifact(
        repo=REPO, host=host, exact_key=_key(host), current_run_id=9999,
        require_fresh=True, api_get=api_get, clock=lambda: NOW,
    )
    assert (master_res.status == 'hit') is expect_master_hit

    # Cross-host isolation: xcode-27 lookup must reject a macos-26 producer job.
    wrong_job = _make_job(host='macOS-ARM64', run_id=9270, age_hours=age_hours)
    wrong_host_res = mod.lookup_trusted_artifact(
        repo=REPO, host=host, exact_key=_key(host), current_run_id=9999,
        require_fresh=False,
        api_get=lambda ep: ({'total_count': 1, 'jobs': [wrong_job]}, NOW) if urlsplit(ep).path.endswith('/jobs') else api_get(ep),
        clock=lambda: NOW,
    )
    assert wrong_host_res.status == 'miss' and wrong_host_res.selected is None

    # CLI pull_request lookup accepts any non-expired verified master push artifact.
    out_file = tmp_path / 'pr-output'
    summary_file = tmp_path / 'pr-summary'

    def fake_gh(cmd, **kwargs):
        assert cmd[:2] == ['gh', 'api']
        payload, _ = api_get(cmd[-1])
        return 'HTTP/2.0 200 OK\r\nDate: Fri, 04 Dec 2026 12:00:00 GMT\r\n\r\n' + json.dumps(payload)

    monkeypatch.setattr(mod.subprocess, 'check_output', fake_gh)
    for k, v in {
        'GITHUB_EVENT_NAME': 'pull_request',
        'GITHUB_REF': 'refs/pull/42/merge',
        'GITHUB_REPOSITORY': REPO,
        'GITHUB_RUN_ID': '9999',
        'RUNNER_OS': 'macOS',
        'RUNNER_ARCH': 'ARM64',
        'MATRIX_OS': 'xcode-27',
        'EXACT_KEY': _key(host),
        'GITHUB_OUTPUT': str(out_file),
        'GITHUB_STEP_SUMMARY': str(summary_file),
    }.items():
        monkeypatch.setenv(k, v)
    assert mod.main(['lookup']) == 0
    outputs = dict(line.split('=', 1) for line in out_file.read_text(encoding='utf-8').splitlines())
    assert outputs == {
        'status': 'hit',
        'found': 'true',
        'fresh': expect_pr_fresh,
        'artifact_id': '5270',
        'run_id': '9270',
        'digest': ART_DIGEST,
        'size_in_bytes': '21000000',
    }
    assert 'macOS-ARM64-xcode-27' in summary_file.read_text(encoding='utf-8')

    # CLI pull_request unpack succeeds for verified download.
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:xz') as tar:
        info = tarfile.TarInfo('debug/deps/liba.rlib')
        info.size = 8
        tar.addfile(info, io.BytesIO(b'!<arch>\n'))
    dl_dir, digest, size = _build_real_zip(tmp_path, buf.getvalue())
    unpack_out = tmp_path / 'unpack-output'
    staged = tmp_path / 'staged.tar.xz'
    monkeypatch.setenv('DOWNLOAD_DIR', str(dl_dir))
    monkeypatch.setenv('OUTPUT_ARCHIVE', str(staged))
    monkeypatch.setenv('EXPECTED_DIGEST', digest)
    monkeypatch.setenv('EXPECTED_SIZE', str(size))
    monkeypatch.setenv('GITHUB_OUTPUT', str(unpack_out))
    assert mod.main(['unpack']) == 0
    assert staged.is_file()
    assert 'ready=true' in unpack_out.read_text(encoding='utf-8').splitlines()

    # PRs must STILL be refused from cache-budget (master push only).
    with pytest.raises(SystemExit):
        mod.main(['cache-budget', '--prepack'])
    with pytest.raises(SystemExit):
        mod.main(['cache-budget', '--bytes', '100'])


def test_resolve_artifact_host_rejects_mismatched_or_unknown_hosts():
    assert mod.resolve_artifact_host('macOS', 'ARM64', 'macos-26') == 'macOS-ARM64'
    assert mod.resolve_artifact_host('macOS', 'ARM64', 'xcode-27') == 'macOS-ARM64-xcode-27'
    assert mod.resolve_artifact_host('Windows', 'X64', 'windows-latest') == 'Windows-X64'
    assert mod.resolve_artifact_host('macOS', 'ARM64', None) == 'macOS-ARM64'
    with pytest.raises(ValueError):
        mod.resolve_artifact_host('macOS', 'X64', 'xcode-27')
    with pytest.raises(ValueError):
        mod.resolve_artifact_host('Windows', 'X64', 'xcode-27')
    with pytest.raises(ValueError):
        mod.resolve_artifact_host('Linux', 'X64', 'ubuntu-latest')
    with pytest.raises(ValueError):
        mod.evaluate_cache_budget([], host='macOS-ARM64-xcode-27', archive_bytes=0)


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


@pytest.mark.parametrize('stage_mode', ['single_pass_stage', 'archive'])
@pytest.mark.parametrize('layout', ['unit', 'legacy_hardlink'])
def test_real_producer_archive_through_artifact_zip_verify_and_stage(tmp_path, monkeypatch, layout, stage_mode):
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
    shutil.copyfile(ROOT / 'scripts/ci_desktop_debug_artifact.py', producer / 'scripts/ci_desktop_debug_artifact.py')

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
    inventory = tmp_path / 'inventory.json'
    inventory.write_text(
        json.dumps({'total_count': 1, 'actions_caches': [
            {'id': 1, 'ref': 'refs/pull/1/merge', 'key': 'other', 'size_in_bytes': 9_500_000_000},
        ]}),
        encoding='utf-8',
    )
    fake_bin = tmp_path / 'fake-bin'
    fake_bin.mkdir()
    gh_shim = fake_bin / 'gh'
    gh_shim.write_text(
        f'#!{sys.executable}\n'
        'import os, pathlib, sys\n'
        'assert sys.argv[1] == "api"\n'
        'body = pathlib.Path(os.environ["RUNNER_TEMP"], "inventory.json").read_text(encoding="utf-8")\n'
        'sys.stdout.write("HTTP/2.0 200 OK\\nDate: Fri, 04 Dec 2026 12:00:00 GMT\\n\\n" + body)\n',
        encoding='utf-8',
    )
    gh_shim.chmod(0o755)
    out_file = tmp_path / 'producer-output'
    summary = tmp_path / 'summary'
    env = {
        **os.environ,
        'COPYFILE_DISABLE': '1',
        'FIXTURE_PYTHON': sys.executable,
        'PATH': f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        'RUNNER_TEMP': str(tmp_path),
        'RUNNER_OS': 'macOS',
        'RUNNER_ARCH': 'ARM64',
        'GITHUB_REPOSITORY': REPO,
        'GITHUB_EVENT_NAME': 'push',
        'GITHUB_REF': 'refs/heads/master',
        'GITHUB_OUTPUT': str(out_file),
        'GITHUB_STEP_SUMMARY': str(summary),
        'ARTIFACT_NEEDED': 'true',
        'CHECK_ACTIONS_CACHE': 'true',
    }
    script = '''cargo() { [[ "$1" == metadata ]] && echo '{"packages":[]}'; }
    python() { "$FIXTURE_PYTHON" "$@"; }
    ''' + steps['cargo-size']['run']
    res = subprocess.run(['bash', '-c', script], cwd=producer / cwd, env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert out_file.read_text(encoding='utf-8').splitlines() == ['artifact_fits=true']

    produced_path = tmp_path / 'desktop-debug-deps.tar.xz'
    if layout == 'legacy_hardlink':
        with tarfile.open(produced_path, 'r:xz') as tar:
            assert any(member.islnk() for member in tar.getmembers()), 'Expected tar to encode Cargo hardlink as LNKTYPE'
    produced_tar = produced_path.read_bytes()

    # When a fresh verified artifact was already restored and staged, pre-pack inventory
    # proves zero headroom -> skips packing and does not re-upload on every push.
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
    assert not produced_path.exists()
    assert 'prepack_skip=true' in res_reuse.stdout

    dl_dir, expected_digest, expected_size = _build_real_zip(tmp_path, produced_tar)

    staged_archive = tmp_path / 'verified/desktop-debug-deps.tar.xz'
    stage_dir = (tmp_path / 'verified/desktop-debug-staged') if stage_mode == 'single_pass_stage' else None
    archive_bytes, file_count = mod.unpack_verified_artifact(
        download_dir=dl_dir,
        output_archive=staged_archive,
        expected_digest=expected_digest,
        expected_size=expected_size,
        stage_dir=stage_dir,
    )
    assert archive_bytes == len(produced_tar)
    assert file_count == len(expected)
    assert not dl_dir.exists()
    if stage_mode == 'single_pass_stage':
        assert stage_dir is not None and (stage_dir / 'debug').is_dir()
        assert not staged_archive.exists()
    else:
        assert staged_archive.is_file()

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
    'tar_sparse',
    'tar_setuid',
    'tar_setgid',
    'tar_duplicate_file',
    'tar_duplicate_dir',
    'tar_dir_then_file_collision',
    'tar_file_then_child_collision',
    'tar_child_then_parent_file_collision',
    'tar_empty',
    'tar_corrupt',
])
def test_unpack_rejects_tampered_or_unsafe_downloads_and_clears_stale_archive(tmp_path, mode):
    buf = io.BytesIO()
    if mode == 'tar_corrupt':
        buf.write(b'not-a-valid-xz-tar')
    else:
        with tarfile.open(fileobj=buf, mode='w:xz') as tar:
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
            elif mode == 'tar_sparse':
                info = tarfile.TarInfo('debug/deps/sparse.rlib')
                info.type = tarfile.GNUTYPE_SPARSE
                info.size = 0
                tar.addfile(info)
            elif mode in {'tar_setuid', 'tar_setgid'}:
                info = tarfile.TarInfo('debug/deps/liba.rlib')
                info.size = 8
                info.mode = 0o4755 if mode == 'tar_setuid' else 0o2755
                tar.addfile(info, io.BytesIO(b'!<arch>\n'))
            elif mode == 'tar_duplicate_file':
                for payload in (b'!<arch>\n', b'overwrite'):
                    info = tarfile.TarInfo('debug/deps/liba.rlib')
                    info.size = len(payload)
                    tar.addfile(info, io.BytesIO(payload))
            elif mode == 'tar_duplicate_dir':
                for _ in range(2):
                    info = tarfile.TarInfo('debug/deps')
                    info.type = tarfile.DIRTYPE
                    tar.addfile(info)
                reg = tarfile.TarInfo('debug/deps/liba.rlib')
                reg.size = 8
                tar.addfile(reg, io.BytesIO(b'!<arch>\n'))
            elif mode == 'tar_dir_then_file_collision':
                d = tarfile.TarInfo('debug/deps')
                d.type = tarfile.DIRTYPE
                tar.addfile(d)
                f = tarfile.TarInfo('debug/deps')
                f.size = 8
                tar.addfile(f, io.BytesIO(b'!<arch>\n'))
            elif mode == 'tar_file_then_child_collision':
                f = tarfile.TarInfo('debug/deps')
                f.size = 8
                tar.addfile(f, io.BytesIO(b'!<arch>\n'))
                child = tarfile.TarInfo('debug/deps/liba.rlib')
                child.size = 8
                tar.addfile(child, io.BytesIO(b'!<arch>\n'))
            elif mode == 'tar_child_then_parent_file_collision':
                child = tarfile.TarInfo('debug/deps/liba.rlib')
                child.size = 8
                tar.addfile(child, io.BytesIO(b'!<arch>\n'))
                parent = tarfile.TarInfo('debug/deps')
                parent.size = 8
                tar.addfile(parent, io.BytesIO(b'!<arch>\n'))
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
        zip_members = {'other.tar.xz': tar_bytes}
    elif mode == 'zip_symlink':
        symlink_member = True

    dl_dir, digest, size = _build_real_zip(tmp_path, tar_bytes, zip_members=zip_members, symlink_member=symlink_member)
    if mode == 'digest_mismatch':
        digest = 'sha256:' + '0' * 64
    elif mode == 'size_mismatch':
        size += 1

    output_archive = tmp_path / 'desktop-debug-deps.tar.xz'
    output_archive.write_bytes(b'stale-previous-archive')
    stale_stage = tmp_path / 'desktop-debug-staged'
    (stale_stage / 'debug').mkdir(parents=True)
    (stale_stage / 'debug/stale.rlib').write_bytes(b'stale')

    with pytest.raises((ValueError, tarfile.TarError, zipfile.BadZipFile, EOFError, lzma.LZMAError)):
        mod.unpack_verified_artifact(
            download_dir=dl_dir,
            output_archive=output_archive,
            expected_digest=digest,
            expected_size=size,
            stage_dir=stale_stage,
        )
    assert not output_archive.exists()
    assert not stale_stage.exists()


def test_unpack_bounded_stream_rejects_zero_byte_header_flood(tmp_path, monkeypatch):
    # Hundreds of 0-byte members have total_uncompressed == 0, but their raw
    # tar header blocks exceed the bounded decompressed stream ceiling.
    monkeypatch.setattr(mod, 'ARCHIVE_MAX_UNCOMPRESSED_BYTES', 4096)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:xz') as tar:
        for i in range(200):
            info = tarfile.TarInfo(f'debug/deps/f{i:04d}')
            info.size = 0
            tar.addfile(info, io.BytesIO(b''))
    dl_dir, digest, size = _build_real_zip(tmp_path, buf.getvalue())
    output_archive = tmp_path / 'desktop-debug-deps.tar.xz'
    stage_dir = tmp_path / 'desktop-debug-staged'
    with pytest.raises(ValueError, match='Decompressed tar stream exceeds safety limit'):
        mod.unpack_verified_artifact(
            download_dir=dl_dir,
            output_archive=output_archive,
            expected_digest=digest,
            expected_size=size,
            stage_dir=stage_dir,
        )
    assert not output_archive.exists()
    assert not stage_dir.exists()


@pytest.mark.parametrize('fail_copy', [False, True])
def test_reuse_step_handles_cross_device_exdev_atomically(tmp_path, monkeypatch, fail_copy):
    import errno

    workflow = yaml.safe_load((ROOT / '.github/workflows/desktop-shell.yml').read_text(encoding='utf-8'))
    step = next(s for s in workflow['jobs']['shell']['steps'] if s.get('id') == 'reuse')

    consumer = tmp_path / 'desktop'
    consumer.mkdir()
    runner_temp = tmp_path / 'temp'
    staged_debug = runner_temp / 'desktop-debug-staged' / 'debug'
    (staged_debug / 'deps').mkdir(parents=True)
    (staged_debug / 'deps' / 'liba.rlib').write_bytes(b'!<arch>\nfixture')
    summary = tmp_path / 'summary'

    real_rename = Path.rename

    def exdev_on_staged_rename(self: Path, target):
        if self == staged_debug:
            raise OSError(errno.EXDEV, 'Invalid cross-device link')
        return real_rename(self, target)

    monkeypatch.setattr(Path, 'rename', exdev_on_staged_rename)
    if fail_copy:
        def boom_copytree(_src, dst, **_kwargs):
            Path(dst).mkdir(parents=True, exist_ok=True)
            (Path(dst) / 'partial').write_bytes(b'half')
            raise OSError('simulated disk full')

        monkeypatch.setattr(shutil, 'copytree', boom_copytree)

    monkeypatch.chdir(consumer)
    monkeypatch.setenv('RUNNER_TEMP', str(runner_temp))
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary))
    monkeypatch.setenv('RESTORE_SOURCE', 'artifact')

    if fail_copy:
        with pytest.raises(OSError, match='simulated disk full'):
            exec(step['run'], {})
        assert not (consumer / 'target/debug').exists()
        assert list((consumer / 'target').iterdir()) == []
    else:
        exec(step['run'], {})
        assert (consumer / 'target/debug/deps/liba.rlib').read_bytes() == b'!<arch>\nfixture'
        assert not (runner_temp / 'desktop-debug-staged').exists()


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


def _cache_row(cid: int, size: int, *, ref: str = 'refs/pull/1/merge', key: str = 'other') -> dict:
    return {'id': cid, 'ref': ref, 'key': key, 'size_in_bytes': size}


def test_fetch_cache_inventory_paginates_and_rejects_duplicates_shifts_and_missing_data():
    # Multi-page complete inventory succeeds and preserves deterministic sort query.
    def two_pages(endpoint: str):
        parsed = urlsplit(endpoint)
        q = parse_qs(parsed.query)
        assert q['per_page'] == [str(mod.CACHE_LIST_PER_PAGE)]
        assert q['sort'] == ['created_at'] and q['direction'] == ['asc']
        page = int(q['page'][0])
        if page == 1:
            return {'total_count': 2, 'actions_caches': [_cache_row(10, 100)]}, NOW
        return {'total_count': 2, 'actions_caches': [_cache_row(11, 200)]}, NOW

    rows = mod.fetch_cache_inventory(repo=REPO, api_get=two_pages)
    assert [r['id'] for r in rows] == [10, 11]

    # Empty repository inventory is valid.
    assert mod.fetch_cache_inventory(repo=REPO, api_get=lambda _e: ({'total_count': 0, 'actions_caches': []}, NOW)) == []

    bad_payloads = [
        # Duplicate cache ID across pages.
        lambda e: ({'total_count': 2, 'actions_caches': [_cache_row(10, 100)]}, NOW),
        # Total count shifts between page 1 and page 2.
        lambda e: ({'total_count': 2 if 'page=1' in e else 3, 'actions_caches': [_cache_row(1 if 'page=1' in e else 2, 100)]}, NOW),
        # Truncated inventory (empty page before total_count reached).
        lambda e: ({'total_count': 2, 'actions_caches': [_cache_row(1, 100)] if 'page=1' in e else []}, NOW),
        # Missing total_count.
        lambda e: ({'actions_caches': [_cache_row(1, 100)]}, NOW),
        # Missing actions_caches.
        lambda e: ({'total_count': 1}, NOW),
        # Missing size_in_bytes.
        lambda e: ({'total_count': 1, 'actions_caches': [{'id': 1, 'ref': 'refs/heads/master', 'key': 'k'}]}, NOW),
        # Negative size_in_bytes.
        lambda e: ({'total_count': 1, 'actions_caches': [_cache_row(1, -5)]}, NOW),
        # Boolean size_in_bytes.
        lambda e: ({'total_count': 1, 'actions_caches': [{'id': 1, 'ref': 'refs/heads/master', 'key': 'k', 'size_in_bytes': True}]}, NOW),
        # Missing id.
        lambda e: ({'total_count': 1, 'actions_caches': [{'ref': 'refs/heads/master', 'key': 'k', 'size_in_bytes': 1}]}, NOW),
    ]
    for api_fn in bad_payloads:
        with pytest.raises(ValueError):
            mod.fetch_cache_inventory(repo=REPO, api_get=api_fn)


@pytest.mark.parametrize('host', sorted(mod.PEER_HOSTS))
def test_evaluate_cache_budget_exact_boundaries_and_dd2c4f08_values(host):
    peer = mod.PEER_HOSTS[host]
    own_key = f'desktop-pr-debug-v1-{host}-{DIGEST_HEX}-1-1'
    peer_key = f'desktop-pr-debug-v1-{peer}-{DIGEST_HEX}-1-1'

    # Observed dd2c4f08 job 144892121914 numbers:
    # 8,813,327,948 used + 399,950,662 peer reserve + 800,000,000 headroom = 10,013,278,610 > 10GB.
    peer_bytes = 150_049_338
    other_bytes = 8_813_327_948 - peer_bytes
    dd2c_rows = [
        _cache_row(1, peer_bytes, ref='refs/heads/master', key=peer_key),
        _cache_row(2, other_bytes),
    ]
    dd2c = mod.evaluate_cache_budget(dd2c_rows, host=host, archive_bytes=0)
    assert dd2c.used_bytes == 8_813_327_948
    assert dd2c.sibling_reserve == 399_950_662
    assert dd2c.reason == 'repository-headroom'
    assert not dd2c.fits

    # Exact repo boundary: used + reserve + headroom == 10,000,000,000.
    # Zero added bytes still fits (pre-pack proceeds to final actual-size check); +1 byte does not.
    exact_repo_rows = [_cache_row(1, mod.CACHE_REPO_LIMIT - mod.CACHE_HOST_LIMIT - mod.CACHE_HEADROOM)]
    assert mod.evaluate_cache_budget(exact_repo_rows, host=host, archive_bytes=0).fits is True
    assert mod.evaluate_cache_budget(exact_repo_rows, host=host, archive_bytes=1).reason == 'repository-headroom'

    # One byte over repo boundary: even zero added bytes cannot fit.
    over_repo_rows = [_cache_row(1, mod.CACHE_REPO_LIMIT - mod.CACHE_HOST_LIMIT - mod.CACHE_HEADROOM + 1)]
    assert mod.evaluate_cache_budget(over_repo_rows, host=host, archive_bytes=0).reason == 'repository-headroom'

    # Exact host boundary: own == 550,000,000 -> 0 bytes fits, +1 byte fails existing-host-entries.
    exact_host_rows = [_cache_row(1, mod.CACHE_HOST_LIMIT, ref='refs/heads/master', key=own_key)]
    assert mod.evaluate_cache_budget(exact_host_rows, host=host, archive_bytes=0).fits is True
    assert mod.evaluate_cache_budget(exact_host_rows, host=host, archive_bytes=1).reason == 'existing-host-entries'

    # One byte over host boundary: even 0 added bytes fails existing-host-entries.
    over_host_rows = [_cache_row(1, mod.CACHE_HOST_LIMIT + 1, ref='refs/heads/master', key=own_key)]
    assert mod.evaluate_cache_budget(over_host_rows, host=host, archive_bytes=0).reason == 'existing-host-entries'


def _run_cargo_size_branch(
    tmp_path: Path,
    *,
    runner_os: str,
    runner_arch: str,
    artifact_needed: bool,
    check_actions_cache: bool,
    inventory_responses: list[dict | str],
) -> tuple[subprocess.CompletedProcess[str], dict]:
    workflow = yaml.safe_load((ROOT / '.github/workflows/desktop-shell.yml').read_text(encoding='utf-8'))
    job = workflow['jobs']['shell']
    steps = {s['id']: s for s in job['steps'] if 'id' in s}
    cwd = job['defaults']['run']['working-directory']

    producer = tmp_path / 'master'
    (producer / 'desktop').mkdir(parents=True)
    (producer / 'scripts').mkdir()
    shutil.copyfile(ROOT / 'desktop/Cargo.lock', producer / 'desktop/Cargo.lock')
    shutil.copyfile(ROOT / 'scripts/desktop_debug_cache.py', producer / 'scripts/desktop_debug_cache.py')
    shutil.copyfile(ROOT / 'scripts/ci_desktop_debug_artifact.py', producer / 'scripts/ci_desktop_debug_artifact.py')

    unit = '0123456789abcdef'
    profile = producer / 'desktop/target/debug'
    for rel, content in {
        f'build/syn/{unit}/fingerprint/lib-syn': b'c78d9beeaa991ab0',
        f'build/syn/{unit}/out/libsyn-{unit}.rlib': b'!<arch>\nfixture',
    }.items():
        p = profile / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)

    state_file = tmp_path / 'gh-state.json'
    state_file.write_text(json.dumps({'responses': inventory_responses, 'calls': []}), encoding='utf-8')
    cargo_log = tmp_path / 'cargo.log'
    fake_bin = tmp_path / 'fake-bin'
    fake_bin.mkdir()
    gh_shim = fake_bin / 'gh'
    gh_shim.write_text(
        f'#!{sys.executable}\n'
        'import json, os, pathlib, sys\n'
        'state_path = pathlib.Path(os.environ["GH_STATE_FILE"])\n'
        'state = json.loads(state_path.read_text(encoding="utf-8"))\n'
        'idx = len(state["calls"])\n'
        'state["calls"].append(sys.argv[1:])\n'
        'state_path.write_text(json.dumps(state), encoding="utf-8")\n'
        'resp = state["responses"][idx] if idx < len(state["responses"]) else state["responses"][-1]\n'
        'if resp == "ERROR_502":\n'
        '    sys.stderr.write("gh: Server Error (HTTP 502)\\n")\n'
        '    sys.exit(1)\n'
        'sys.stdout.write("HTTP/2.0 200 OK\\nDate: Fri, 04 Dec 2026 12:00:00 GMT\\n\\n" + json.dumps(resp))\n',
        encoding='utf-8',
    )
    gh_shim.chmod(0o755)

    out_file = tmp_path / 'output'
    summary = tmp_path / 'summary'
    env = {
        **os.environ,
        'COPYFILE_DISABLE': '1',
        'FIXTURE_PYTHON': sys.executable,
        'GH_STATE_FILE': str(state_file),
        'CARGO_LOG': str(cargo_log),
        'PATH': f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        'RUNNER_TEMP': str(tmp_path),
        'RUNNER_OS': runner_os,
        'RUNNER_ARCH': runner_arch,
        'GITHUB_REPOSITORY': REPO,
        'GITHUB_EVENT_NAME': 'push',
        'GITHUB_REF': 'refs/heads/master',
        'GITHUB_OUTPUT': str(out_file),
        'GITHUB_STEP_SUMMARY': str(summary),
        'ARTIFACT_NEEDED': 'true' if artifact_needed else 'false',
        'CHECK_ACTIONS_CACHE': 'true' if check_actions_cache else 'false',
    }
    script = '''cargo() { echo "$*" >> "$CARGO_LOG"; [[ "$1" == metadata ]] && echo '{"packages":[]}'; }
    python() { "$FIXTURE_PYTHON" "$@"; }
    ''' + steps['cargo-size']['run']
    result = subprocess.run(['bash', '-c', script], cwd=producer / cwd, env=env, capture_output=True, text=True)
    state = json.loads(state_file.read_text(encoding='utf-8'))
    return result, {
        'gh_calls': state['calls'],
        'cargo_calls': cargo_log.read_text(encoding='utf-8').splitlines() if cargo_log.exists() else [],
        'outputs': out_file.read_text(encoding='utf-8').splitlines() if out_file.exists() else [],
        'summary': summary.read_text(encoding='utf-8') if summary.exists() else '',
        'archive_exists': (tmp_path / 'desktop-debug-deps.tar.xz').exists(),
    }


@pytest.mark.parametrize('runner_os,runner_arch', [('Windows', 'X64'), ('macOS', 'ARM64')])
def test_cargo_size_prepack_skips_archive_work_when_zero_headroom_on_both_hosts(tmp_path, runner_os, runner_arch):
    host = f'{runner_os}-{runner_arch}'
    peer = mod.PEER_HOSTS[host]
    peer_key = f'desktop-pr-debug-v1-{peer}-{DIGEST_HEX}-1-1'
    # Matches dd2c4f08 job 144892121914: 8,813,327,948 + 399,950,662 + 800,000,000 > 10GB.
    inv = {
        'total_count': 2,
        'actions_caches': [
            _cache_row(1, 150_049_338, ref='refs/heads/master', key=peer_key),
            _cache_row(2, 8_813_327_948 - 150_049_338),
        ],
    }
    res, obs = _run_cargo_size_branch(
        tmp_path,
        runner_os=runner_os,
        runner_arch=runner_arch,
        artifact_needed=False,
        check_actions_cache=True,
        inventory_responses=[inv],
    )
    assert res.returncode == 0, res.stderr
    assert obs['cargo_calls'] == []
    assert not obs['archive_exists']
    assert len(obs['gh_calls']) == 1
    assert obs['outputs'] == []
    assert 'prepack_skip=true compressed_bytes=0' in obs['summary']
    assert 'budget=repository-headroom' in obs['summary']


@pytest.mark.parametrize('case', [
    'exact_repo_boundary',
    'exact_host_boundary',
    'zero_host_headroom',
    'room_possible_then_fits',
    'room_possible_then_filled',
    'missing_size',
    'duplicate_id',
    'api_502',
    'cold_artifact_cache_full',
    'cold_artifact_cache_error',
    'cold_artifact_cache_skipped',
])
def test_cargo_size_prepack_and_fallback_branches(tmp_path, case):
    own_key = f'desktop-pr-debug-v1-Windows-X64-{DIGEST_HEX}-1-1'
    exact_repo_used = mod.CACHE_REPO_LIMIT - mod.CACHE_HOST_LIMIT - mod.CACHE_HEADROOM
    room_inv = {'total_count': 1, 'actions_caches': [_cache_row(1, 1_000_000_000)]}
    full_inv = {'total_count': 1, 'actions_caches': [_cache_row(1, exact_repo_used + 1)]}

    artifact_needed = case.startswith('cold_artifact_')
    check_actions_cache = case != 'cold_artifact_cache_skipped'
    responses_map: dict[str, list[dict | str]] = {
        'exact_repo_boundary': [{'total_count': 1, 'actions_caches': [_cache_row(1, exact_repo_used)]}] * 2,
        'exact_host_boundary': [{'total_count': 1, 'actions_caches': [_cache_row(1, mod.CACHE_HOST_LIMIT, ref='refs/heads/master', key=own_key)]}] * 2,
        'zero_host_headroom': [{'total_count': 1, 'actions_caches': [_cache_row(1, mod.CACHE_HOST_LIMIT + 1, ref='refs/heads/master', key=own_key)]}],
        'room_possible_then_fits': [room_inv, room_inv],
        'room_possible_then_filled': [room_inv, full_inv],
        'missing_size': [{'total_count': 1, 'actions_caches': [{'id': 1, 'ref': 'refs/heads/master', 'key': 'k'}]}],
        'duplicate_id': [{'total_count': 2, 'actions_caches': [_cache_row(1, 100), _cache_row(1, 100)]}],
        'api_502': ['ERROR_502'],
        'cold_artifact_cache_full': [full_inv],
        'cold_artifact_cache_error': ['ERROR_502'],
        'cold_artifact_cache_skipped': [full_inv],
    }

    res, obs = _run_cargo_size_branch(
        tmp_path,
        runner_os='Windows',
        runner_arch='X64',
        artifact_needed=artifact_needed,
        check_actions_cache=check_actions_cache,
        inventory_responses=responses_map[case],
    )

    if case == 'zero_host_headroom':
        assert res.returncode == 0, res.stderr
        assert obs['cargo_calls'] == []
        assert not obs['archive_exists']
        assert len(obs['gh_calls']) == 1
        assert obs['outputs'] == []
        assert 'budget=existing-host-entries' in obs['summary']
    elif case in {'exact_repo_boundary', 'exact_host_boundary'}:
        assert res.returncode == 0, res.stderr
        assert len(obs['cargo_calls']) == 1
        assert obs['archive_exists']
        assert len(obs['gh_calls']) == 2  # Pre-pack check + final fresh actual-size check.
        assert obs['outputs'] == []
    elif case == 'room_possible_then_fits':
        assert res.returncode == 0, res.stderr
        assert len(obs['cargo_calls']) == 1
        assert obs['archive_exists']
        assert len(obs['gh_calls']) == 2
        assert obs['outputs'] == ['fits=true']
    elif case == 'room_possible_then_filled':
        assert res.returncode == 0, res.stderr
        assert len(obs['cargo_calls']) == 1
        assert obs['archive_exists']
        assert len(obs['gh_calls']) == 2
        assert obs['outputs'] == []
        assert 'budget=repository-headroom' in obs['summary']
    elif case in {'missing_size', 'duplicate_id', 'api_502'}:
        assert res.returncode != 0
        assert obs['cargo_calls'] == []
        assert not obs['archive_exists']
        assert len(obs['gh_calls']) == 1  # No retries.
        assert obs['outputs'] == []
    elif case == 'cold_artifact_cache_full':
        assert res.returncode == 0, res.stderr
        assert len(obs['cargo_calls']) == 1
        assert obs['archive_exists']
        assert len(obs['gh_calls']) == 1  # No unnecessary pre-pack double lookup.
        assert obs['outputs'] == ['artifact_fits=true']
    elif case == 'cold_artifact_cache_error':
        assert res.returncode != 0
        assert len(obs['cargo_calls']) == 1
        assert obs['archive_exists']
        assert len(obs['gh_calls']) == 1
        # Artifact admission was already emitted before the cache inventory failed.
        assert obs['outputs'] == ['artifact_fits=true']
    elif case == 'cold_artifact_cache_skipped':
        assert res.returncode == 0, res.stderr
        assert len(obs['cargo_calls']) == 1
        assert obs['archive_exists']
        assert obs['gh_calls'] == []
        assert obs['outputs'] == ['artifact_fits=true']


def test_xcode27_cargo_size_produces_artifact_without_touching_actions_cache(tmp_path):
    res, obs = _run_cargo_size_branch(
        tmp_path,
        runner_os='macOS',
        runner_arch='ARM64',
        artifact_needed=True,
        check_actions_cache=False,
        inventory_responses=['ERROR_502'],
    )
    assert res.returncode == 0, res.stderr
    assert len(obs['cargo_calls']) == 1
    assert obs['archive_exists']
    assert obs['gh_calls'] == []
    assert obs['outputs'] == ['artifact_fits=true']
    assert f'artifact_limit={mod.ARCHIVE_MAX_BYTES}' in obs['summary']
