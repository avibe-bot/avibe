"""The writer uses only master-owned desktop prefixes, never PR inputs."""
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from pathlib import Path

import pytest
import yaml

from scripts.ci_desktop_debug_room import HOSTS, MASTER, candidates, retire

NOW = datetime(2026, 12, 3, 11, tzinfo=timezone.utc)
MAC, WIN = HOSTS


def row(i, hours, host=MAC, **changes):
    return {**dict(id=i, ref=MASTER, version='v1', size_in_bytes=500,
                   key=f'desktop-pr-debug-v1-{host}-{i:064x}-100-1',
                   last_accessed_at=(NOW - timedelta(hours=hours)).isoformat()), **changes}


@pytest.mark.parametrize('host', HOSTS)
def test_keep_singleton_and_protect_last_reader_24h_boundary_and_ties(host):
    keeper = row(1, 60, host)
    assert not candidates([keeper], host, NOW)
    rows = [keeper, row(2, 61, host), row(3, 80, host), row(4, 80, host)]
    assert set(candidates(rows, host, NOW)) == {2}
    rows += [row(5, 24, host), row(6, 7, host), row(7, 7, host)]
    assert candidates(rows, host, NOW) == {i: (rows[i-1], {6, 7}) for i in (1, 2)}


@pytest.mark.parametrize('other', [row(2, 80, WIN), row(2, 80, 'macOS-X64'),
                                  row(2, 80, ref='refs/pull/5/merge'), row(2, 80, ref='refs/heads/other'),
                                  row(2, 80, key='desktop-package-release'), row(2, 80, key=row(2, 80)['key']+'-extra')])
def test_only_real_template_and_own_master_prefix(other):
    assert not candidates([row(1, 50), other], MAC, NOW)


@pytest.mark.parametrize('change', ['version', 'read', 'duplicate', 'new keeper', 'old head', 'none'])
def test_id_and_keeper_revalidated_before_delete(change):
    a, b = row(1, 90), row(2, 70)
    updated = {'version': [{**a, 'version': 'v2'}, b], 'read': [row(1, 1), b], 'duplicate': [a, b, a],
               'new keeper': [a, b, row(3, 1)]}.get(change, [a, b])
    states = iter([[a, b], updated]); removed = []

    def run():
        retire(MAC, lambda host: (NOW, next(states)), lambda: change != 'old head', removed.append)

    if change in ('duplicate', 'old head'):
        with pytest.raises(ValueError):
            run()
    else:
        run()
    assert removed == ([1] if change == 'none' else [])


@pytest.mark.parametrize('mode', ['normal', 'shift', 'duplicate', 'old tip'])
def test_paginated_api_rechecks_exact_ref_host_and_id(monkeypatch, mode):
    from scripts import ci_desktop_debug_room as room

    for name, value in {'EVENT_NAME': 'push', 'REF': MASTER, 'SHA': 'tip', 'REPOSITORY': 'fixture/repo'}.items():
        monkeypatch.setenv('GITHUB_' + name, value)
    removed = []

    def api(cmd, text):
        if '--jq' in cmd:
            return 'stale' if mode == 'old tip' else 'tip'
        assert cmd[:5] == ['gh', 'api', '--include', '-H', 'Cache-Control: no-cache']
        q = parse_qs(urlsplit(cmd[-1]).query)
        assert q['ref'] == [MASTER]
        if q['key'] == ['desktop-pr-debug-v1-macOS-ARM64-']:
            first = q['page'] == ['1']
            count = 2 if first or mode != 'shift' else 3
            entries = [row(1, 100) if first or mode == 'duplicate' else row(2, 10)]
        else:
            assert q['key'] == ['desktop-pr-debug-v1-Windows-X64-']
            count, entries = 0, []
        return 'HTTP/2.0 200 OK\nDate: Thu, 03 Dec 2026 11:00:00 GMT\n\n' + json.dumps({'total_count': count, 'actions_caches': entries})

    monkeypatch.setattr(room.subprocess, 'check_output', api)
    monkeypatch.setattr(room.subprocess, 'run', lambda cmd, check: removed.append(cmd))
    if mode == 'old tip':
        with pytest.raises(SystemExit):
            room.main()
    elif mode != 'normal':
        with pytest.raises(ValueError):
            room.main()
    else:
        room.main()
    assert removed == ([['gh', 'api', '--method', 'DELETE', 'repos/fixture/repo/actions/caches/1']] if mode == 'normal' else [])


def test_only_trusted_job_can_retire_and_native_verification_is_independent():
    workflows = Path(__file__).resolve().parents[1] / '.github/workflows'
    lint = yaml.safe_load((workflows / 'lint.yml').read_text())
    maintenance = lint['jobs']['desktop-cache-maintenance']
    assert maintenance['if'] == "github.repository == 'avibe-bot/avibe' && github.event_name == 'push' && github.ref == 'refs/heads/master'"
    assert maintenance['permissions'] == {'contents': 'read', 'actions': 'write'}
    checkout, command = maintenance['steps']
    assert checkout['with'] == {'ref': '${{ github.sha }}', 'persist-credentials': False}
    assert command['run'] == 'python3 -I scripts/ci_desktop_debug_room.py'
    assert command['env'] == {'GH_TOKEN': '${{ github.token }}'}
    assert maintenance['outputs']['ready'] == "${{ steps.retire.outcome == 'success' }}"
    caller = lint['jobs']['desktop-shell']
    assert caller['needs'] == ['changes', 'desktop-cache-maintenance']
    assert caller['with']['cache-maintained'] == "${{ needs.desktop-cache-maintenance.outputs.ready == 'true' }}"
    shell = yaml.safe_load((workflows / 'desktop-shell.yml').read_text())
    assert caller['permissions'] == shell['permissions'] == {'contents': 'read', 'actions': 'read'}
    assert all('permissions' not in j for j in shell['jobs'].values())
