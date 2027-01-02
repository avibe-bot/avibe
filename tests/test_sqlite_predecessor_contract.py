"""Controls for the guard; no source fixture certifies a published binary."""
from __future__ import annotations

from contextlib import contextmanager
from email.message import Message
from io import BytesIO
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
from types import SimpleNamespace
from urllib.error import HTTPError
import urllib.request

import pytest

from scripts import sqlite_predecessor_contract as contract
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401

pytestmark = pytest.mark.no_sqlite_template


def test_compact_cohorts_fail_closed_on_reader_loss(fresh_paired_home, monkeypatch):
    """Source controls for the assertions; never evidence about a published wheel."""
    from scripts import sqlite_compact_roundtrip as leg
    from storage import agent_activity_service, compatibility

    home = fresh_paired_home
    for action in ('history', 'before', 'short'):
        with monkeypatch.context() as old:
            if action == 'before':
                old.setattr(compatibility, '_served_post_cut_epoch', lambda _: False)
            leg.run(action, home)
    sid, cohorts = json.loads((home / 'compact-cohorts.json').read_text())
    db = home / 'state/vibe.sqlite'
    for effect in ('duplicate', 'missing'):
        original = agent_activity_service.get_turn_group
        def bad_group(*args, **kwargs):
            group = original(*args, **kwargs)
            rows = group['rows']
            tools = [r for r in rows if r['kind'] == 'tool_call' and r['id'].startswith('tool:')]
            return {**group, 'rows': rows + tools if effect == 'duplicate' else [r for r in rows if r not in tools]}
        with monkeypatch.context() as m:
            m.setattr(agent_activity_service, 'get_turn_group', bad_group)
            with pytest.raises(AssertionError, match='duplicate or missing Activity step'):
                leg.run('read', home)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE session_cache_state SET record_json='{}' WHERE session_id=? AND model='short'", (sid,))
    with pytest.raises(AssertionError, match='unreadable short cache baseline'):
        leg.run('read', home)
    with sqlite3.connect(db) as conn:
        conn.execute('UPDATE session_cache_state SET record_json=? WHERE session_id=? AND model=?',
                     (json.dumps(cohorts['short']['spare']), sid, 'short'))
    leg.run('read', home)
    with monkeypatch.context() as old:
        old.setattr(compatibility, '_served_post_cut_epoch', lambda _: False)
        leg.run('after', home)
    leg.run('return', home)
    with sqlite3.connect(db) as conn:
        conn.execute('DELETE FROM vault_audit WHERE id=?', (cohorts['short']['audits']['denied'][0],))
    with pytest.raises(AssertionError, match='missing or rewritten denied Vault audit'):
        leg.run('return', home)


def _rc9():
    return {'tag': 'gh-v3.2.12rc9', 'digest': 'sha256:810dde810219e3fd620ee4511da5ef06702e563fc550803b02f271fe13b5aa6d',
            'name': 'avibe_os-3.2.12rc9-py3-none-any.whl', 'release_id': 17, 'asset_id': 23}


@pytest.mark.parametrize(('failure', 'expected'), [('admit history', 'did not refuse epoch 4'),
    ('mutation', 'changed compact home'), ('opener', 'refused compact fall-back'), ('service', 'service refused'),
    (None, None)])
def test_compact_round_trip_stops_at_first_failed_open(tmp_path, monkeypatch, failure, expected):
    work, home = tmp_path, tmp_path / 'new-home'
    seeds = {key: {'version': version, 'storage': str(work / name / 'storage/__init__.py'), 'revision': 'head'}
             for key, version, name in [('history', '3.2.11', 'history'), ('profile', '3.2.13', 'candidate')]}
    (work / 'bootstrap.json').write_text(json.dumps({'predecessor': _rc9(), 'compact_middle': _rc9(), 'seed': seeds,
        'history_wheel': {'tag': 'v3.2.11'}, 'history_venv': 'history'}))
    order = []
    def probe(p, action, root):
        role = p.parent.parent.name
        order.append((role, action))
        version = {'venv': '3.2.12rc9', 'history': '3.2.11', 'candidate': '3.2.13'}[role]
        identity = {'storage': str(p.parent.parent / 'storage/__init__.py'), 'version': version}
        if action == 'epoch3-prepare':
            (root / 'state/mobile').mkdir(parents=True)
            (root / 'state/vibe.sqlite').touch()
            (root / 'state/mobile/mobile.sqlite3').touch()
        if action == 'open-read-only':
            if failure == 'mutation':
                (root / 'state/backups').mkdir()
                (root / 'state/backups/new').touch()
            return {**identity, 'refused': failure != 'admit history', 'reason': 'unsupported compatibility_epoch 4; test'}
        if action == 'compact-roundtrip-return':
            (root / 'compact-cohorts.json').write_text('["session", {}]')
        if action.startswith('compact-roundtrip-'):
            return {**identity, 'stage': action, 'verdict': 'passed'}
        return {**identity, 'parent': 'parent', 'revision': 'middle-head' if role == 'venv' else 'head',
                'epoch': 4, 'pairing': {}, 'refused': failure == 'opener' and role == 'venv'}
    monkeypatch.setattr(contract, 'run_probe', probe)
    monkeypatch.setattr(contract, '_require_position', lambda *a: None)
    def ready(p, *args, **kwargs):
        role = p.parent.parent.name
        order.append((role, 'service'))
        if ('venv', 'open') in order and role == 'venv':
            assert kwargs['expected_position'] == ('head', 4)  # candidate stamp, NOT middle-head
            if failure == 'service':
                raise RuntimeError('service refused')
        return {'version': '3.2.12rc9' if role == 'venv' else '3.2.13', 'storage': str(p.parent.parent / 'storage/__init__.py')}
    monkeypatch.setattr(contract, '_start_installed_service', ready)
    if failure:
        with pytest.raises(RuntimeError, match=expected):
            contract._verify_compact_fallback(work, home)
    else:
        assert contract._verify_compact_fallback(work, home)['wheel'] == _rc9()
    chain = [('history', 'compact-roundtrip-history'), ('venv', 'service'), ('venv', 'compact-roundtrip-before'),
        ('candidate', 'service'), ('candidate', 'compact-roundtrip-short'), ('history', 'open-read-only'),
        ('venv', 'open'), ('venv', 'service'), ('venv', 'compact-roundtrip-read'), ('venv', 'compact-roundtrip-after'),
        ('candidate', 'open'), ('candidate', 'compact-roundtrip-return')]
    stop = {'admit history': 6, 'mutation': 6, 'opener': 7, 'service': 8, None: len(chain)}[failure]
    assert [(r, a) for r, a in order if a in ('service', 'open', 'open-read-only') or a.startswith('compact-roundtrip-')] == chain[:stop]


@pytest.mark.parametrize('tag', ['', 'gh-v3.2.12rc10', 'v3.2.13'])
def test_compact_report_requires_exact_head_and_published_wheel(tmp_path, capsys, tag):
    from scripts.sqlite_compact_roundtrip import report

    path, head = tmp_path / 'result.json', 'a' * 40
    with pytest.raises(RuntimeError, match='no completed real-wheel receipt'):
        report(path, head, tag)
    wheel = _rc9()
    good = {'status': 'passed', 'head': head, 'wheel': wheel, 'predecessor': 'v3.2.11', 'history_refusal': 'v3.2.11'}
    for delta in [{'status': 'not proved'}, {'head': 'c' * 40}, {'history_refusal': None},
                  {'wheel': {'tag': 'v3.2.12', 'name': 'avibe_os-3.2.12-py3-none-any.whl', 'digest': 'sha256:' + 'b' * 64}},
                  {'wheel': {**wheel, 'tag': 'gh-v3.2.12rc8'}}, {'wheel': {**wheel, 'digest': 'sha256:' + 'b' * 64}},
                  {'wheel': {**wheel, 'name': 'avibe_os-3.2.12rc8-py3-none-any.whl'}}]:
        path.write_text(json.dumps({**good, **delta}))
        with pytest.raises(RuntimeError):
            report(path, head, tag)
    path.write_text(json.dumps(good))
    report(path, head, tag)
    assert f'passed; head={head}' in capsys.readouterr().out


@pytest.mark.parametrize('case', ['reuse', 'history predecessor', 'newer predecessor', 'replaced asset', 'stable',
    'rc9 missing', 'wrong tag', 'wrong digest', 'wrong name', 'transport error'])
def test_compact_bootstrap_selects_and_installs_only_authenticated_middle(tmp_path, monkeypatch, case):
    middle = _rc9()
    predecessor = {**middle, 'tag': {'history predecessor': 'v3.2.11', 'newer predecessor': 'gh-v3.2.12rc10'}.get(case, middle['tag'])}
    if case == 'replaced asset':
        predecessor['asset_id'] += 1
    release = _release(middle['tag'], 'published', prerelease=True, id=17,
                       assets=[{'name': middle['name'], 'id': 23, 'digest': middle['digest']}])
    if case == 'wrong tag':
        release['tag_name'] = 'gh-v3.2.12rc8'
    if case == 'wrong name':
        release['assets'][0]['name'] = 'other.whl'
    if case == 'wrong digest':
        release['assets'][0]['digest'] = 'sha256:' + '1' * 64
    published = {'/tags/gh-v3.2.12rc9': release}
    if case in ('stable', 'rc9 missing'):
        stable = _release('v3.2.12', 'published later', prerelease=False, id=18, assets=[
            {'name': 'avibe_os-3.2.12-py3-none-any.whl', 'id': 24, 'digest': 'sha256:' + 'b' * 64}])
        published['/tags/v3.2.12'] = stable
        predecessor = contract._published_wheel_identity(stable, 'predecessor')
    if case == 'rc9 missing':
        del published['/tags/gh-v3.2.12rc9']
    lookups, installs = [], []
    def lookup(repo, tail):
        lookups.append(tail)
        if case == 'transport error' or tail not in published:
            raise HTTPError('url', 503 if case == 'transport error' else 404, 'lookup failed', None, None)
        return published[tail], ''
    monkeypatch.setattr(contract, '_github_releases', lookup)
    def download(repo, selected, work, *, role):
        assert selected == release and role == 'compact-middle'
        return work / middle['name'], contract._published_wheel_identity(selected, role)
    monkeypatch.setattr(contract, '_published_wheel', download)
    monkeypatch.setattr(contract, '_install_wheel', lambda path, env: installs.append((path.name, env.name)))
    if case == 'rc9 missing':
        with pytest.raises(RuntimeError, match=r'The pinned pre-release gh-v3\.2\.12rc9 and its wheel must stay published\.'):
            contract._install_compact_middle('test/repo', tmp_path, predecessor)
    elif case == 'transport error':
        with pytest.raises(HTTPError):
            contract._install_compact_middle('test/repo', tmp_path, predecessor)
    elif case.startswith('wrong') or case == 'replaced asset':
        with pytest.raises(RuntimeError):
            contract._install_compact_middle('test/repo', tmp_path, predecessor)
    else:
        assert contract._install_compact_middle('test/repo', tmp_path, predecessor) == middle
    assert lookups == ['/tags/gh-v3.2.12rc9']
    assert installs == ([(middle['name'], 'compact-middle')] if case in ('stable', 'history predecessor', 'newer predecessor') else [])


def test_bounded_candidate_build_copy_retains_wheel_inputs(tmp_path):
    source, stage = tmp_path / 'checkout', tmp_path / 'stage'
    files = ('ui/dist/index.html', 'vibe/show_runtime_manifest.json', 'dist/previous.whl', 'ui/node_modules/tool')
    for name in files:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    contract._copy_build_source(source, stage)
    assert {str(path.relative_to(stage)) for path in stage.rglob('*') if path.is_file()} == set(files[:2])
    for name in files[:2]:
        assert (stage / name).read_text() == name


def _release(tag, at, **values):
    return {'tag_name': tag, 'published_at': at, 'draft': False, **values}


@pytest.mark.parametrize('token', [None, 'planted-lookup-only'])
def test_release_api_auth_stops_at_the_initial_metadata_request(monkeypatch, token):
    response = urllib.request.HTTPRedirectHandler()
    checked = []

    def open_request(request, *, timeout):
        checked.append(request.full_url)
        assert request.get_method() == 'GET'
        assert request.full_url == 'https://api.github.com/repos/test/repo/releases/tags/v3.2.12'
        assert request.get_header('Authorization') == (f'Bearer {token}' if token else None)
        for destination in (
            'https://api.github.com/repos/test/repo/issues',
            'https://github.com/test/repo/releases/download/v3.2.12/asset.whl',
            'https://release-assets.githubusercontent.com/asset.whl',
        ):
            redirected = response.redirect_request(request, None, 302, 'Found', {}, destination)
            assert not redirected.has_header('Authorization')
        body = BytesIO(json.dumps(_release('v3.2.12', '2026-12-08T00:00:00Z', prerelease=False)).encode())
        body.headers = {}
        return body

    if token is None:
        monkeypatch.delenv('AVIBE_SQLITE_RELEASES_TOKEN', raising=False)
    else:
        monkeypatch.setenv('AVIBE_SQLITE_RELEASES_TOKEN', token)
    monkeypatch.setattr(urllib.request, 'urlopen', open_request)
    assert contract.previous_release('test/repo', release_tag='v3.2.13')['tag_name'] == 'v3.2.12'
    assert len(checked) == 1


@pytest.mark.parametrize('repo, tail', [
    ('test/..', '/tags/v3.2.12'),
    ('github.com@test/repo', '/tags/v3.2.12'),
    ('test/repo', '/assets/731'),
    ('test/repo', '/tags/%2f..%2fissues'),
    ('test/repo', '/tags/../../../issues'),
])
def test_release_api_rejects_nonmetadata_endpoints(monkeypatch, repo, tail):
    monkeypatch.setenv('AVIBE_SQLITE_RELEASES_TOKEN', 'planted-lookup-only')
    monkeypatch.setattr(urllib.request, 'urlopen', lambda *args, **kwargs: pytest.fail('unexpected outbound request'))
    with pytest.raises(RuntimeError, match='Invalid public releases'):
        contract._github_releases(repo, tail)


@pytest.mark.parametrize('status, reason, headers, body', [
    (403, 'rate limit exceeded', {}, b''),
    (403, 'Forbidden', {'X-RateLimit-Remaining': '0'}, b''),
    (403, 'Forbidden', {'Retry-After': '120'}, b''),
    (403, 'Forbidden', {}, b'{"message":"You have exceeded a secondary rate limit."}'),
    (429, 'Too Many Requests', {}, b''),
])
def test_command_reports_github_rate_limit_without_traceback(monkeypatch, capsys, status, reason, headers, body):
    def open_request(request, *, timeout):
        response_headers = Message()
        for name, value in headers.items():
            response_headers[name] = value
        raise HTTPError(request.full_url, status, reason, response_headers, BytesIO(body))

    monkeypatch.setattr(urllib.request, 'urlopen', open_request)
    with pytest.raises(SystemExit) as stopped:
        contract.main(['--repo', 'test/repo', '--require-refusal'])
    assert str(stopped.value).startswith('GitHub releases API rate limit')
    assert 'rerun' in str(stopped.value).lower()
    assert capsys.readouterr().err == ''


def test_selects_immediately_previous_publication_including_same_graph_rcs(monkeypatch):
    releases = [
        _release('v9.0.0', '2026-10-01T00:00:00Z'),
        _release('gh-v3.2.5rc19', '2026-11-08T01:00:00Z'),
        _release('gh-v3.2.5rc20', '2026-11-08T02:00:00Z'),
        {**_release('gh-v3.2.5rc21', '2026-11-08T03:00:00Z'), 'draft': True},
        _release('model-hub-engine-v8.0.63-1', '2026-11-10T04:24:07Z'),
        _release('git-runtime-v2.55.0-1', '2026-11-10T05:00:00Z'),
    ]
    monkeypatch.setattr(contract, '_release_pages', lambda *_: [releases[:2], releases[2:]])
    assert contract.previous_release('test/repo', release_tag='gh-v3.2.5rc25')['tag_name'] == 'gh-v3.2.5rc20'
    assert contract.previous_release('test/repo', release_tag='gh-v3.2.5rc20')['tag_name'] == 'gh-v3.2.5rc19'
    with pytest.raises(RuntimeError, match='No published predecessor'):
        contract.previous_release('test/repo', release_tag='v9.0.0')


@pytest.mark.parametrize('target', ['v3.2.13', 'gh-v3.2.13rc1'])
def test_exact_predecessor_never_uses_a_preview_or_draft(monkeypatch, target):
    stable = _release('v3.2.12', '2026-12-08T00:00:00Z', prerelease=False)
    releases = [_release('gh-v3.2.12rc8', '2026-12-07T00:00:00Z', prerelease=True),
                _release('gh-v3.2.13rc2', '2026-12-10T00:00:00Z', prerelease=True)]
    monkeypatch.setattr(contract, '_github_releases', lambda *_: (next((r for r in reversed(releases) if r['tag_name'] == 'v3.2.12'), {}), ''))
    for unsuitable in (None, {**stable, 'draft': True}, {**stable, 'prerelease': True}):
        if unsuitable is not None:
            releases.append(unsuitable)
        with pytest.raises(RuntimeError, match='published stable v3.2.12'):
            contract.previous_release('test/repo', release_tag=target)
    releases.append(stable)
    assert contract.previous_release('test/repo', release_tag=target) == stable


@pytest.mark.parametrize('status', [404, 403])
def test_preview_uses_last_stable_only_on_unpublished_exact_predecessor(monkeypatch, status):
    stable = _release('v3.2.11', '2026-12-07T00:00:00Z', prerelease=False)
    calls = []

    def lookup(repo, tail):
        calls.append(tail)
        if tail == '/tags/v3.2.12':
            raise HTTPError('https://api.github.com', status, 'fixture', None, None)
        assert tail == '/tags/v3.2.11'
        return stable, ''

    monkeypatch.setattr(contract, '_github_releases', lookup)
    if status == 403:
        with pytest.raises(HTTPError):
            contract.previous_release('test/repo')
        assert calls == ['/tags/v3.2.12']
    else:
        assert contract.previous_release('test/repo') == stable
        with pytest.raises(RuntimeError, match=r'3\.2\.13 fall-back: NOT PROVED'):
            contract.previous_release('test/repo', release_tag='gh-v3.2.13rc1')
        assert calls == ['/tags/v3.2.12', '/tags/v3.2.11', '/tags/v3.2.12']


@pytest.mark.parametrize('failure', [None, 'transport', 'digest'])
def test_published_wheel_is_public_and_not_exposed_before_verification(tmp_path, monkeypatch, failure):
    from scripts import release_asset_download

    name = 'avibe_os-3.2.12-py3-none-any.whl'
    body = b'fixture wheel bytes'
    digest = 'sha256:' + hashlib.sha256(body).hexdigest()
    asset = {'id': 23, 'name': name, 'digest': digest, 'download_count': 7}
    release = _release('v3.2.12', '2026-12-08T00:00:00Z', id=17, assets=[asset])
    monkeypatch.setenv('GH_TOKEN', 'planted-negative-control')
    monkeypatch.setenv('AVIBE_SQLITE_RELEASES_TOKEN', 'planted-lookup-only')

    def download(request, save):
        assert request.full_url == f'https://github.com/test/repo/releases/download/v3.2.12/{name}'
        assert request.get_header('Authorization') is None
        save(BytesIO(body if not failure else b'partial or corrupted'))
        assert not (tmp_path / name).exists()
        if failure == 'transport':
            raise TimeoutError('fixture timeout')

    monkeypatch.setattr(release_asset_download, 'retry_urlopen', download)
    if failure:
        with pytest.raises(TimeoutError if failure == 'transport' else RuntimeError):
            contract._published_wheel('test/repo', release, tmp_path)
        assert not list(tmp_path.iterdir())
    else:
        wheel, verified = contract._published_wheel('test/repo', release, tmp_path)
        assert wheel.read_bytes() == body
        assert verified == {'tag': 'v3.2.12', 'release_id': 17, 'name': name, 'asset_id': 23, 'digest': digest}
        assert list(tmp_path.iterdir()) == [wheel]


@pytest.mark.parametrize('change,diagnostic', [
    ('counters', None),
    ('tag', 'release selection changed'),
    ('release-id', 'release ID changed'),
    ('replacement', 'wheel asset ID changed'),
    ('changed-digest', 'wheel SHA-256 changed'),
    ('missing-digest', 'wheel SHA-256 is missing or invalid'),
    ('missing-wheel', 'wheel is missing'),
    ('ambiguous-wheel', 'wheel name is ambiguous'),
])
def test_published_wheel_revalidation_compares_identity_not_metadata(change, diagnostic):
    asset = {'id': 23, 'name': 'avibe_os-3.2.11-py3-none-any.whl', 'digest': 'sha256:' + '0' * 64,
             'download_count': 7, 'label': 'Original label'}
    release = _release('v3.2.11', '2026-12-04T03:05:47Z', id=17, assets=[asset])
    pinned = json.loads(json.dumps(contract._published_wheel_identity(release, 'predecessor')))
    if change == 'counters':
        asset.update(download_count=8, label='New label')
    elif change == 'tag':
        release['tag_name'] = 'v3.2.12'
    elif change == 'release-id':
        release['id'] = 18
    elif change == 'replacement':
        asset['id'] = 24  # Same name and digest, but not the asset we pinned.
    elif change == 'changed-digest':
        asset['digest'] = 'sha256:' + '1' * 64
    elif change == 'missing-digest':
        del asset['digest']
    elif change == 'missing-wheel':
        release['assets'] = []
    elif change == 'ambiguous-wheel':
        release['assets'].append({**asset, 'id': 24})
    if diagnostic is None:
        assert contract._published_wheel_identity(release, 'predecessor', expected=pinned) == pinned
    else:
        with pytest.raises(RuntimeError, match=f'^Published predecessor {diagnostic}$'):
            contract._published_wheel_identity(release, 'predecessor', expected=pinned)


@pytest.mark.parametrize('loss', [False, True])
def test_phone_enrollment_is_checked_in_the_live_private_store(tmp_path, loss):
    from contextlib import closing
    from scripts.sqlite_cut_release_probe import verify_paired_device

    phone = ('phone', 'instance', 'original-digest', None, 'now')
    path = tmp_path / 'state/mobile/mobile.sqlite3'
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE device_private_devices(id, instance_id, credential_hash, revoked_at, created_at)')
        if not loss:
            db.execute('INSERT INTO device_private_devices VALUES(?,?,?,?,?)', phone)
    source = {'paired_device': 'phone', 'sections': {'private': {'devices': [phone]}}}
    if loss:
        with pytest.raises(RuntimeError, match='live private store lost or changed'):
            verify_paired_device(tmp_path, source)
    else:
        verify_paired_device(tmp_path, source)


def test_probe_environment_has_no_caller_credentials_routing_or_real_home(tmp_path, monkeypatch):
    for key in ('GH_TOKEN', 'AVIBE_SESSION_ID', 'PYTHONPATH'):
        monkeypatch.setenv(key, 'not-inherited')
    env = contract._probe_env(tmp_path)
    assert not {'GH_TOKEN', 'AVIBE_SESSION_ID', 'PYTHONPATH'}.intersection(env)
    for key in ('HOME', 'AVIBE_HOME', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', 'XDG_CACHE_HOME', 'TMPDIR'):
        assert Path(env[key]).is_relative_to(tmp_path)
        assert Path(env[key]).is_dir()


@pytest.mark.parametrize('epoch', [4, None])
def test_activation_stamps_only_predecessor_and_leaves_writer_literal_unchanged(tmp_path, monkeypatch, epoch):
    name = 'VERIFIED_PREDECESSOR_EPOCH'
    line = f'{name}: int | None = None\n'
    unchanged = 'VERIFIED_COMPACT_WRITER_EPOCH: int | None = 3\nother = 7\n'
    path = tmp_path / 'storage' / 'compatibility.py'
    path.parent.mkdir()
    path.write_text(line + unchanged)
    monkeypatch.setattr(contract, 'ROOT', tmp_path)
    contract.activate_build(contract.BuildCapabilities(epoch, 3))
    assert path.read_text() == f'{name}: int | None = {epoch!r}\n' + unchanged
    for malformed in (unchanged, line + line + unchanged):
        path.write_text(malformed)
        with pytest.raises(RuntimeError, match=f'Missing/ambiguous.*{name}'):
            contract.activate_build(contract.BuildCapabilities(epoch, 3))
        assert path.read_text() == malformed


def test_projection_contract_ignores_presentation_copy_but_not_identity_or_outcome():
    step = {'id': 'tool:response:call', 'name': 'read', 'arguments': {'path': '/work/a'}, 'status': 'completed', 'text': 'read'}
    group = {'id': step['id'], 'steps': 1, 'status': 'done', 'rows': [{**step, 'kind': 'tool_call'}]}
    before = contract._projection_facts([step], {'groups': [group]}, [group], [], [])
    assert contract._projection_facts([{**step, 'text': 'Read'}], {'groups': [group]}, [group], [], []) == before
    assert contract._projection_facts([{**step, 'status': 'unknown'}], {'groups': [group]}, [group], [], []) != before
    assert contract._projection_facts([], {'groups': [group]}, [group], [], []) != before


def test_held_epoch3_fixture_cannot_certify_an_older_parent(tmp_path, monkeypatch):
    from alembic.script import ScriptDirectory
    from storage import importer, migrations
    from storage.device_migration_target import device_boundary

    assert importer.run_migrations is migrations.run_migrations
    db = tmp_path / 'state/vibe.sqlite'
    graph = ScriptDirectory.from_config(migrations.alembic_config(db))
    parent = device_boundary(graph).down_revision
    old = graph.get_revision(parent).down_revision
    migrations.run_migrations(db, revision=old)
    contract._require_position(db, old, 3)
    monkeypatch.setattr(migrations, 'run_migrations', lambda *args, **kwargs: None)
    with pytest.raises(RuntimeError, match=f'Expected fixture at {parent} epoch 3'):
        contract._probe('epoch3-prepare', tmp_path)


def test_refusal_control_cannot_activate_a_build():
    with pytest.raises(SystemExit, match='2'):
        contract.main(['--require-refusal', '--activate'])


@pytest.mark.parametrize('failure', ['head', 'pre-cut', 'unprovisioned'])
def test_release_cannot_stamp_with_missing_proof(tmp_path, monkeypatch, failure):
    path = tmp_path / 'storage/compatibility.py'
    path.parent.mkdir()
    original = 'VERIFIED_PREDECESSOR_EPOCH: int | None = None\n'
    path.write_text(original)
    monkeypatch.setattr(contract, 'ROOT', tmp_path)
    monkeypatch.setattr(contract, '_capacity_volume', lambda: tmp_path)

    def exercise(*args):
        if failure == 'unprovisioned':
            raise RuntimeError('Missing dedicated SQLite release-proof volume')
        return contract.BuildCapabilities(None if failure == 'head' else 4, None if failure == 'pre-cut' else 3), 'v3.2.12'

    monkeypatch.setattr(contract, '_exercise_from_seed', exercise)
    reason = {'head': 'Missing exact stable', 'pre-cut': 'Missing independent pre-cut', 'unprovisioned': 'Missing dedicated'}
    with pytest.raises(RuntimeError, match=reason[failure]):
        contract.main(['--release-tag', 'v3.2.13', '--capacity-phase', 'exercise', '--proof-result', str(tmp_path / 'verified.json')])
    assert not (tmp_path / 'verified.json').exists()
    assert path.read_text() == original


def test_disabling_compact_writes_is_not_a_passing_head_refusal(tmp_path, monkeypatch):
    python = tmp_path / 'venv/bin/python'
    identity = {'version': 'fixture', 'storage': str(python.parent.parent / 'storage'), 'supported_epochs': [3]}
    monkeypatch.setattr(contract, 'run_probe', lambda *_args: identity)
    monkeypatch.setattr(contract, '_verify_migration', lambda *_args: 3)
    with pytest.raises(RuntimeError, match='unexpectedly admitted'):
        contract.verify_predecessor(python, tmp_path, expected_version='fixture', require_refusal=True)


def test_wrong_previous_binary_is_rejected_before_any_store_write(tmp_path, monkeypatch):
    monkeypatch.setattr(contract, 'run_probe', lambda *args: {'version': 'wrong', 'storage': str(tmp_path / 'storage.py')})
    with pytest.raises(RuntimeError, match='wrong predecessor'):
        contract.verify_predecessor(tmp_path / 'venv/bin/python', tmp_path, expected_version='3.2.5rc18')
    assert not (tmp_path / 'state').exists()


@pytest.mark.parametrize('effect,error', [
    (None, None), ('empty-wal/shm', None), ('new-stamp', None), ('changed-stamp', None),
    ('header-only-wal', None), ('wal-with-frames', 'zero-frame'), ('invalid-header', 'zero-frame'),
    ('unrelated', 'did not refuse'), ('success', 'did not refuse'), ('journal', 'Rollback journal'),
    ('bytes', 'changed protected bytes'), ('pairing', 'changed protected bytes'),
    ('state-sibling', 'changed protected bytes'), ('other-lock', 'changed protected bytes'),
    ('empty-backup', 'changed protected bytes'), ('removed-stamp', 'removed, replaced'),
    ('chmod-stamp', 'changed metadata'), ('symlink-lock', 'regular, single-link PID'),
    ('arbitrary-stamp', 'regular, single-link PID'),
])
def test_requires_actual_refusal_and_only_permitted_side_effects(tmp_path, monkeypatch, effect, error):
    from contextlib import closing

    db = tmp_path / 'state/vibe.sqlite'
    db.parent.mkdir()
    db.write_bytes(b'main')
    wal = db.with_name('vibe.sqlite-wal')
    shm = db.with_name('vibe.sqlite-shm')
    lock = db.with_name('migration.lock')
    config = tmp_path / 'config/config.json'
    config.parent.mkdir()
    config.write_bytes(b'pairing')
    if effect in ('changed-stamp', 'removed-stamp', 'chmod-stamp'):
        lock.write_bytes(b'75')
    initial_stamp = lock.stat().st_blocks * 512 if lock.exists() else 0
    payload = {'schema_version': 1, 'ok': False, 'kind': 'error', 'code': 'service_update_pending', 'execution': 'not_executed',
               'error': 'The Avibe service is still running the previous version, so this command did not run. It will work once the service has restarted. If you are an Agent, do not restart Avibe yourself: wait and try again, or tell the user.'}

    def command(args, **kwargs):
        assert args[3:] == ['task', 'list', '--global']
        if effect == 'bytes':
            db.write_bytes(b'changed main')
        if effect in ('header-only-wal', 'wal-with-frames', 'invalid-header'):
            generated = tmp_path / 'wal-source.sqlite'
            with closing(sqlite3.connect(generated)) as conn:
                conn.execute('PRAGMA journal_mode=WAL')
                conn.execute('CREATE TABLE witness(n)')
                raw = generated.with_name('wal-source.sqlite-wal').read_bytes()
            assert len(raw) > 32
            wal.write_bytes(raw if effect == 'wal-with-frames' else b'x' * 32 if effect == 'invalid-header' else raw[:32])
        if effect == 'empty-wal/shm':
            wal.touch()
            shm.write_bytes(b'x' * 32768)
        if effect == 'journal':
            db.with_name('vibe.sqlite-journal').touch()
        if effect in ('new-stamp', 'changed-stamp'):
            lock.write_bytes(b'1234')
        if effect == 'removed-stamp':
            lock.unlink()
        if effect == 'chmod-stamp':
            lock.chmod(0o400)
        if effect == 'symlink-lock':
            lock.symlink_to(config)
        if effect == 'arbitrary-stamp':
            lock.write_bytes(b'not a PID')
        if effect == 'other-lock':
            db.with_name('other-migration.lock').write_bytes(b'1234')
        if effect == 'pairing':
            config.write_bytes(b'changed pairing')
        if effect == 'state-sibling':
            db.with_name('side.sqlite3').write_bytes(b'new file')
        if effect == 'empty-backup':
            (db.parent / 'backups' / 'empty').mkdir(parents=True)
        if effect == 'unrelated':
            payload['code'] = 'service_unavailable'
        return SimpleNamespace(returncode=0 if effect == 'success' else 1, stdout=b'', stderr=json.dumps(payload).encode())

    monkeypatch.setattr(contract.subprocess, 'run', command)
    args = dict(required=True, block_size=os.statvfs(tmp_path).f_frsize)
    if error:
        with pytest.raises(RuntimeError, match=error):
            contract._ordinary_command(tmp_path / 'bin/python', tmp_path, **args)
    else:
        growth = contract._ordinary_command(tmp_path / 'bin/python', tmp_path, **args)
        assert growth == sum(p.stat().st_blocks * 512 for p in (wal, shm, lock) if p.exists()) - initial_stamp


@pytest.mark.parametrize('required,write', [(True, None), (False, None), (False, 'vibe.sqlite-shm'), (False, 'vibe.sqlite-wal')])
def test_installed_ordinary_launcher_does_not_cache_imports_or_allow_protected_writes(tmp_path, required, write):
    import sys

    binary = tmp_path / 'candidate/bin'
    binary.mkdir(parents=True)
    python = binary / 'python'
    python.symlink_to(sys.executable)
    (binary / 'fixture_dependency.py').write_text('READY = True\n')
    home = tmp_path / 'home'
    (home / 'state').mkdir(parents=True)
    (home / 'state/vibe.sqlite').write_bytes(b'original')
    payload = {'schema_version': 1, 'ok': False, 'kind': 'error', 'code': 'service_update_pending', 'execution': 'not_executed',
               'error': 'The Avibe service is still running the previous version, so this command did not run. It will work once the service has restarted. If you are an Agent, do not restart Avibe yourself: wait and try again, or tell the user.'}
    entrypoint = binary / 'vibe'
    entrypoint.write_text(
        f'#!{sys.executable}\n'
        'import sys\nfrom pathlib import Path\nfrom fixture_dependency import READY\n'
        'assert READY and sys.argv[1:] == ["task", "list", "--global"]\n'
        + (f'Path("state/{write}").write_bytes(b"fixture")\n' if write else '')
        + (f'print({json.dumps(payload)!r}, file=sys.stderr)\nraise SystemExit(1)\n' if required else '')
    )
    entrypoint.chmod(0o755)
    if write == 'vibe.sqlite-wal':
        with pytest.raises(RuntimeError, match='zero-frame'):
            contract._ordinary_command(python, home, required=required, block_size=os.statvfs(home).f_frsize)
    else:
        assert contract._ordinary_command(python, home, required=required, block_size=os.statvfs(home).f_frsize) >= 0
    assert not list(binary.rglob('*.pyc'))


@pytest.mark.parametrize('role,table', [('main', 'messages'), ('private', 'health_days')])
@pytest.mark.parametrize('also_has_projection', [False, True])
def test_planted_full_store_table_is_not_a_projection(tmp_path, role, table, also_has_projection):
    from scripts.sqlite_cut_release_probe import verify_projection_image
    from storage import device_evidence_slice as fmt

    directory = tmp_path / '.pair-test'
    directory.mkdir()
    image = directory / (role + '.sqlite3')
    sections = {section.name: fmt.Stream().receipt() for section in fmt.SCHEMAS[role]}
    if also_has_projection:
        with sqlite3.connect(image) as db:
            for spec in fmt.SCHEMAS[role]:
                for ddl in fmt._ddl(spec):
                    db.execute(ddl)
        verify_projection_image(image, role, sections)
    with sqlite3.connect(image) as db:
        db.execute(f'CREATE TABLE {table}(id INTEGER PRIMARY KEY, body TEXT)')
        db.execute(f'INSERT INTO {table}(body) VALUES (?)', ('unrelated full store contents',))
    with pytest.raises(ValueError, match='invalid device evidence'):
        verify_projection_image(image, role, sections)


@pytest.mark.parametrize(('free', 'allocated', 'violation'), [
    (256, 400, None), (260, 400, None), (255, 400, 'lower bound'), (261, 400, 'upper bound'), (260, 323, 'main-gap'),
])
def test_capacity_window_checks_and_reports_one_statvfs_sample(tmp_path, monkeypatch, free, allocated, violation):
    from scripts import sqlite_proof_capacity as capacity

    mib = 1024 * 1024
    free, allocated = free * mib, allocated * mib
    monkeypatch.setattr(capacity, 'allocated_main', lambda *_: allocated)
    samples = iter([SimpleNamespace(f_bavail=free // 4096, f_bfree=free // 4096,
                                    f_blocks=1024 * mib // 4096, f_frsize=4096)])
    monkeypatch.setattr(capacity.os, 'statvfs', lambda *_: next(samples))
    args = (tmp_path, tmp_path / 'vibe.sqlite', 256 * mib)
    if violation is None:
        facts = capacity.check_window(*args, stage='fixture')
    else:
        with pytest.raises(RuntimeError, match='outside the proof window') as exc:
            capacity.check_window(*args, stage='fixture')
        facts = json.loads(str(exc.value).split(': ', 1)[1])
        assert facts['stage'] == 'fixture'
        assert facts['violations'] == [violation]
        assert facts['observed_main_gap_bytes'] == allocated - free
        assert facts['upper_bound_bytes'] == 260 * mib + 4096
    assert facts['main_allocated_bytes'] == allocated
    assert facts['available_bytes'] == free
    assert facts['used_bytes_before'] == 1024 * mib - free


def test_constrain_settles_before_sizing_reserve_and_sampling_baseline(tmp_path, monkeypatch):
    from scripts import sqlite_proof_capacity as capacity

    calls = []
    floor = capacity.MIN_PRODUCT_FLOOR
    target = floor + capacity.FLOOR_HEADROOM
    free = iter([target + 4096, target])

    def allocated(*args):
        calls.append('main')
        return target + capacity.MAIN_GAP

    def statvfs(path):
        calls.append('volume')
        blocks = next(free) // 4096
        return SimpleNamespace(f_bavail=blocks, f_bfree=blocks, f_blocks=2 * blocks, f_frsize=4096)

    def reserve(fd, offset, size):
        calls.append('reserve')
        assert (offset, size) == (0, 4096)
        os.write(fd, b'x' * size)

    monkeypatch.setattr(capacity, 'verify_volume', lambda path: path.stat().st_dev)
    monkeypatch.setattr(capacity, '_check_destinations', lambda *args: None)
    monkeypatch.setattr(os, 'sync', lambda: calls.append('sync'))
    monkeypatch.setattr(capacity, 'allocated_main', allocated)
    monkeypatch.setattr(os, 'statvfs', statvfs)
    monkeypatch.setattr(os, 'posix_fallocate', reserve, raising=False)
    with capacity.constrain(tmp_path, tmp_path, {}, floor=floor) as baseline:
        assert baseline['available_bytes'] == target
        assert calls == ['sync', 'main', 'volume', 'reserve', 'main', 'volume']


@pytest.mark.parametrize('denied', ['lost+found', 'nested/lost+found', 'other', None])
def test_inventory_only_skips_top_level_lost_found(tmp_path, monkeypatch, denied):
    from scripts import sqlite_proof_capacity as capacity

    error = PermissionError(13, 'unreadable', str(tmp_path / denied) if denied else None)

    def walk(volume, *, onerror, followlinks):
        onerror(error)
        # Entry disappeared after the directory was listed.
        return [(volume, [], ['gone'])]

    monkeypatch.setattr(os, 'walk', walk)
    if denied == 'lost+found':
        assert capacity.file_allocations(tmp_path) == {'.': tmp_path.lstat().st_blocks * 512}
    else:
        with pytest.raises(PermissionError) as exc:
            capacity.file_allocations(tmp_path)
        assert exc.value is error


def test_position_verification_opens_existing_database_read_only(tmp_path, monkeypatch):
    from contextlib import closing

    db = tmp_path / 'fixture.sqlite'
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript('CREATE TABLE alembic_version(version_num); INSERT INTO alembic_version VALUES (\'old\');'
                           'CREATE TABLE state_meta(key, value_json); INSERT INTO state_meta VALUES (\'compatibility_epoch\',\'3\');')
    original = db.read_bytes()
    real_connect = sqlite3.connect

    def connect(path, **kwargs):
        conn = real_connect(path, **kwargs)
        with pytest.raises(sqlite3.OperationalError, match='readonly database'):
            conn.execute('UPDATE alembic_version SET version_num = \'forbidden\'')
        conn.rollback()
        return conn

    monkeypatch.setattr(sqlite3, 'connect', connect)
    contract._require_position(db, 'old', 3)
    assert db.read_bytes() == original


def test_capacity_requires_a_provisioned_mount(monkeypatch):
    monkeypatch.delenv('AVIBE_SQLITE_PROOF_VOLUME', raising=False)
    with pytest.raises(RuntimeError, match='Missing dedicated'):
        contract._capacity_volume()


@pytest.mark.parametrize('role,section,row', [
    ('private', 'devices', ('phone', 'instance', 'digest', None, 'now')),
    ('main', 'health', ('phone', None, None, None, None, None, None, None, 1, 0, 0)),
])
def test_independent_oracle_rejects_self_consistent_omission(tmp_path, role, section, row):
    from scripts.sqlite_cut_release_probe import verify_projection_image
    from scripts.sqlite_device_v1_oracle import LAYOUT, verify_rows
    from storage import device_evidence_slice as fmt

    image = tmp_path / 'output.sqlite3'
    # A candidate can produce a structurally correct image and receipts by
    # omitting the same row on both sides. Its own verifier accepts that.
    with sqlite3.connect(image) as conn:
        for spec in fmt.SCHEMAS[role]:
            for ddl in fmt._ddl(spec):
                conn.execute(ddl)
    verify_projection_image(image, role, {spec.name: fmt.Stream().receipt() for spec in fmt.SCHEMAS[role]})
    expected = {key: [] for key in LAYOUT[role]}
    expected[section].append(row)
    with pytest.raises(RuntimeError, match='dropped or changed released rows'):
        verify_rows(image, role, expected)
    with sqlite3.connect(image) as conn:
        conn.execute(f"INSERT INTO {section} VALUES ({','.join('?' for _ in row)})", row)
    verify_rows(image, role, expected)


def _source_control(monkeypatch, home, loss, *, supported=True, deferred=False):
    from storage import compatibility, importer, migrations
    from storage.db import dispose_cached_sqlite_engines

    from tests.fixtures.registry_positions import parent_writer_context
    from contextlib import nullcontext

    candidate = contract.ROOT / 'bin/python'
    predecessor = home / 'fallback/bin/python'
    writer = home / 'historic-compact/bin/python'
    identity = {'version': 'source-control', 'storage': str(predecessor.parent.parent / 'storage/__init__.py'),
                'supported_epochs': sorted(compatibility.supported_reader_epochs()) if supported else [1, 2, 3]}
    used = []

    def source_probe(python, action, root, *, current=False):
        historical = python == writer
        fallback = python == predecessor
        used.append((python, action))
        if action == 'identity' and fallback:
            return identity
        if action == 'seed-phone':
            private = root / 'state/mobile/mobile.sqlite3'
            private.parent.mkdir(exist_ok=True)
            private.touch()
            return {**identity, 'version': 'historical-control', 'storage': str(writer.parent.parent / 'storage/__init__.py'),
                    'paired_device': 'phone'}
        if action in ('seed-bulk-history', 'read-bulk-history'):
            return {'version': 'historical-control' if historical else 'source-control' if fallback else contract._probe('identity', root)['version'],
                    'storage': str(python.parent.parent / 'storage/__init__.py'), 'new_messages': contract.BULK_MESSAGES}
        if not historical and action in ('epoch3-seed', 'projection-seed'):
            pytest.fail('only the historical writer can write compact data on the held parent')
        if fallback and action == 'epoch3-read' and loss == 'bad-output':
            return {**identity, 'verdict': 'unknown'}
        fixture_root = root / 'historical-graphs' / action
        graph = parent_writer_context(monkeypatch, fixture_root) if historical else nullcontext()
        with graph, monkeypatch.context() as env:
            for key, value in contract._probe_env(root).items():
                env.setenv(key, value)
            if fallback and not supported and action == 'open-read-only':
                env.setattr(compatibility, 'supported_reader_epochs', lambda: frozenset({1, 2, 3}))
            try:
                result = contract._probe(action, root)
            except Exception as exc:
                raise RuntimeError(f'{action} probe failed: {type(exc).__name__}: {exc}') from exc
            finally:
                importer.reset_ensured_sqlite_state()
                dispose_cached_sqlite_engines()
        db = root / 'state/vibe.sqlite'
        if python == candidate and action == 'write-head' and loss in ('cache', 'projection', 'vault', 'catalog', 'missing-catalog'):
            with sqlite3.connect(db) as conn:
                conn.execute({'cache': 'DELETE FROM session_cache_state',
                              'vault': 'DELETE FROM vault_audit_access_snapshots',
                              'catalog': "UPDATE agent_events SET content_json='{}' WHERE event_type='skill.catalog_result'",
                              'missing-catalog': 'DELETE FROM skill_catalogs',
                              'projection': "UPDATE messages SET metadata_json=json_set(metadata_json,'$.tool_projection.version',99)"
                                            " WHERE json_extract(metadata_json,'$.tool_projection.version')=1"}[loss])
        if fallback and action == 'exercise' and loss in ('replacement', 'json'):
            with sqlite3.connect(db) as conn:
                if conn.execute('SELECT version_num FROM alembic_version').fetchone() == (contract.FUTURE_REVISION,):
                    if loss == 'replacement':
                        conn.execute('UPDATE scope_settings SET reader_contract_optional=NULL')
                    else:
                        conn.execute("UPDATE runtime_records SET payload_json=json_remove(payload_json,'$.reader_contract_extra')"
                                     " WHERE record_type='active_poll'")
        if historical:
            return {**result, 'version': 'historical-control', 'storage': str(writer.parent.parent / 'storage/__init__.py')}
        return {**result, **{key: identity[key] for key in ('version', 'storage')}} if fallback else result

    def source_preparation(python, root, *, expected_position, pairing, source):
        assert python == candidate
        if not deferred:
            source_probe(candidate, 'prepare-head', root)
        contract._require_position(root / 'state/vibe.sqlite', *expected_position)
        private = root / 'state/mobile/mobile.sqlite3'
        private.parent.mkdir(exist_ok=True)
        private.touch()
        st = private.stat()
        source['inodes']['private'] = [st.st_dev, st.st_ino]
        assert source_probe(candidate, 'read-pairing', root)['pairing'] == pairing
        return {'source_bytes': source['bytes'], 'images': {}, 'max_image_bytes': 0,
                'total_image_bytes': 0, 'manifest_bytes': 0, 'retained': False, 'missing_device_control': 'source fixture'}

    from scripts import sqlite_proof_capacity as capacity

    real_run_path = runpy.run_path

    def run_path(path, **kwargs):
        tools = real_run_path(path, **kwargs)
        if path.endswith('sqlite_cut_release_probe.py'):
            def facts(root, paired):
                assert paired == 'phone'
                db = root / 'state/vibe.sqlite'
                private = root / 'state/mobile/mobile.sqlite3'
                private.parent.mkdir(exist_ok=True)
                private.touch()
                return {'bytes': {}, 'inodes': {role: [p.stat().st_dev, p.stat().st_ino]
                                                for role, p in [('main', db), ('private', private)]}}
            tools['source_facts'] = facts
        return tools

    monkeypatch.setattr(runpy, 'run_path', run_path)
    monkeypatch.setattr(contract, '_capacity_volume', lambda: home)
    capacity_facts = {'available_bytes': 273, 'used_bytes_before': 100, 'filesystem_block_bytes': 4096}
    monkeypatch.setattr(capacity, 'constrain', lambda *a, **k: nullcontext(capacity_facts))
    monkeypatch.setattr(capacity, 'check_window', lambda *a, **k: capacity_facts)
    monkeypatch.setattr(contract, 'run_probe', source_probe)
    monkeypatch.setattr(contract, '_run_candidate_service', source_preparation)
    monkeypatch.setattr(contract, '_ordinary_command', lambda *args, **kwargs: 0)
    assert migrations.alembic_dir().is_relative_to(contract.ROOT)
    return predecessor, writer, candidate, used


@pytest.mark.parametrize('loss', [None, 'replacement', 'json', 'projection', 'cache', 'vault', 'catalog', 'missing-catalog', 'bad-output'])
def test_source_fixture_exercises_probe_and_detects_reader_write_loss(tmp_path, monkeypatch, loss):
    predecessor, writer, candidate, used = _source_control(monkeypatch, tmp_path, loss)
    errors = {'replacement': 'lost new values', 'json': 'verify probe failed', 'projection': 'projection-read: projection',
              'cache': 'epoch3-read: cache', 'vault': 'epoch3-read: vault', 'catalog': 'epoch3-read: catalog',
              'missing-catalog': 'CatalogReferenceError', 'bad-output': 'Unexpected epoch3-read'}
    args = dict(expected_version='source-control', candidate=candidate, history_python=writer, strict=True)
    if loss:
        with pytest.raises((AssertionError, RuntimeError), match=errors[loss]):
            contract.verify_predecessor(predecessor, tmp_path, **args)
    else:
        assert contract.verify_predecessor(predecessor, tmp_path, **args) == (4, None)
        assert used.index((writer, 'epoch3-seed')) < used.index((candidate, 'prepare-head')) < used.index((candidate, 'write-head'))
        assert used.index((candidate, 'write-head')) < used.index((predecessor, 'exercise')) < used.index((candidate, 'verify'))
        assert used.index((predecessor, 'seed-show-workdir')) < used.index((candidate, 'repair-show-workdir')) < used.index((predecessor, 'read-show-workdir'))
        assert used.index((predecessor, 'seed-bot-home')) < used.index((candidate, 'repair-bot-home')) < used.index((predecessor, 'read-bot-home'))


def test_installed_post_cut_revisions_are_classified(tmp_path):
    path = contract._probe('parent-upgrade-path', tmp_path)
    contract._requires_held_refusal(path['pending_application'])


@pytest.mark.parametrize('revision', sorted(contract.OPENER_NEEDS_NOTHING))
def test_optional_opener_revision_adds_no_required_model_tables(revision):
    import ast
    from alembic.operations.ops import CreateTableOp
    from alembic.script import ScriptDirectory
    from storage import migrations, models
    from storage.migration_policy import _emitted_operations

    # A refusal from another pending revision would mask this one in the held-home proof.
    script = ScriptDirectory(str(migrations.alembic_dir())).get_revision(revision)
    operations = _emitted_operations(ast.parse(Path(script.path).read_text(encoding='utf-8')))
    created = {op.table_name for op in operations if isinstance(op, CreateTableOp)}
    required = created.intersection(models.metadata.tables)
    assert not required, f'Move {revision} to OPENER_REQUIRES_REFUSAL: {sorted(required)}'


@pytest.mark.parametrize('shape,declared,exit_code,effect,error', [
    ('index', 'admit', 0, None, None),
    ('index', 'admit', 1, None, 'listed as needing nothing but refused'),
    ('table', 'refuse', 1, None, None),
    ('table', 'refuse', 0, None, 'did not refuse with service_update_pending'),
    ('table', 'refuse', 1, 'wrong sentence', 'did not refuse with service_update_pending'),
    ('index', 'admit', 0, 'main', 'changed protected bytes'),
    ('index', 'admit', 0, 'frames', 'zero-frame'),
    ('index', 'admit', 0, 'lock', 'changed protected bytes'),
    ('index', 'admit', 0, 'journal', 'Rollback journal'),
    ('table', None, 0, None, 'not classified'),
])
def test_classified_successor_command(tmp_path, monkeypatch, successor, shape, declared, exit_code, effect, error):
    from tests.fixtures.post_cut_graph import NEXT

    successor(shape)
    path = contract._probe('parent-upgrade-path', tmp_path)
    # The synthetic index graph forks directly from the original cut. The
    # table graph extends the installed head and retains its classifications.
    admits = set() if shape == 'index' else set(contract.OPENER_NEEDS_NOTHING)
    refuses = set() if shape == 'index' else set(contract.OPENER_REQUIRES_REFUSAL)
    if declared == 'admit':
        admits.add(NEXT)
    elif declared == 'refuse':
        refuses.add(NEXT)
    monkeypatch.setattr(contract, 'OPENER_NEEDS_NOTHING', admits)
    monkeypatch.setattr(contract, 'OPENER_REQUIRES_REFUSAL', refuses)
    pending = path['pending_application']
    if declared is None:
        with pytest.raises(RuntimeError) as exc:
            contract._requires_held_refusal(pending)
        assert str(exc.value) == (f'Revision {NEXT} comes after the device cut and is not classified. '
            'Add it to OPENER_NEEDS_NOTHING in scripts/sqlite_predecessor_contract.py if an ordinary command needs '
            'nothing it adds (for example indexes only), or to OPENER_REQUIRES_REFUSAL if a command must be refused '
            'until the service has updated the home.')
        return
    home = tmp_path / 'command'
    db = home / 'state/vibe.sqlite'
    db.parent.mkdir(parents=True)
    db.write_bytes(b'held main')

    def command(*args):
        if effect == 'main':
            db.write_bytes(b'changed')
        elif effect == 'frames':
            db.with_name('vibe.sqlite-wal').write_bytes(b'x' * (32 + 24 + 4096))
        elif effect == 'lock':
            db.with_name('migration.lock').write_bytes(b'1234')
        elif effect == 'journal':
            db.with_name('vibe.sqlite-journal').touch()
        else:
            db.with_name('vibe.sqlite-shm').touch()
            db.with_name('vibe.sqlite-wal').touch()
        reason = {'schema_version': 1, 'ok': False, 'kind': 'error', 'code': 'service_update_pending',
                  'execution': 'not_executed', 'error': 'wrong' if effect == 'wrong sentence' else
                  'The Avibe service is still running the previous version, so this command did not run. It will work once the service has restarted. If you are an Agent, do not restart Avibe yourself: wait and try again, or tell the user.'}
        return SimpleNamespace(returncode=exit_code, stdout=b'' if exit_code else b'{}',
                               stderr=json.dumps(reason).encode() if exit_code else b'')

    monkeypatch.setattr(contract, '_run_ordinary_cli', command)
    required = contract._requires_held_refusal(pending)
    assert required is (declared == 'refuse')
    args = dict(required=required, has_pending=bool(pending), block_size=os.statvfs(home).f_frsize)
    if error:
        with pytest.raises(RuntimeError, match=error):
            contract._ordinary_command(Path('candidate'), home, **args)
    else:
        contract._ordinary_command(Path('candidate'), home, **args)


@pytest.mark.parametrize('conflict', [True, False])
def test_classifications_cannot_overlap_or_name_absent_revisions(monkeypatch, conflict):
    monkeypatch.setattr(contract, 'OPENER_NEEDS_NOTHING', {'example'})
    monkeypatch.setattr(contract, 'OPENER_REQUIRES_REFUSAL', {'example'} if conflict else set())
    with pytest.raises(RuntimeError, match='Conflicting' if conflict else 'outside the installed'):
        contract._requires_held_refusal([])


@pytest.mark.parametrize('strict,later,failure', [
    (False, None, None), (True, None, None), (False, 'refuse', None), (True, 'refuse', None),
    (True, 'admit', None), (False, 'unknown', 'unclassified'),
    (True, None, 'after ordinary opener'), (True, None, 'after held position verification'),
    (True, 'refuse', 'used-bytes'), (True, 'refuse', 'unreadable-inventory'),
])
def test_ordinary_gate_uses_installed_graph_from_held_home_not_release_mode(tmp_path, monkeypatch, capsys,
                                                                          strict, later, failure):
    from alembic.config import Config
    from scripts import sqlite_proof_capacity as capacity
    from storage import migrations

    predecessor, writer, candidate, _ = _source_control(monkeypatch, tmp_path, None)
    source_probe = contract.run_probe
    parent, cut, late = '20261201_0106', '20261201_0107', '20261207_0108'
    expect_refusal = later == 'refuse'
    monkeypatch.setattr(contract, 'OPENER_NEEDS_NOTHING', {late} if later == 'admit' else set())
    monkeypatch.setattr(contract, 'OPENER_REQUIRES_REFUSAL', {late} if expect_refusal else set())
    graph = tmp_path / 'candidate-graph'
    versions = graph / 'versions'
    versions.mkdir(parents=True)
    for revision, down in [(parent, None), (cut, parent), *([(late, cut)] if later else [])]:
        device = 'DEVICE_STORAGE_CUT = True\n' if revision == cut else ''
        (versions / f'{revision}.py').write_text(f'revision = {revision!r}\ndown_revision = {down!r}\n{device}')
    cfg = Config()
    cfg.set_main_option('script_location', str(graph))
    calls = []

    def probe(python, action, home):
        if python == candidate and action == 'parent-upgrade-path':
            # The actual installed graph, without opening the held database.
            with monkeypatch.context() as m:
                m.setattr(migrations, 'alembic_config', lambda *a: cfg)
                m.setattr(contract.sqlite3, 'connect', lambda *a, **k: pytest.fail('graph probe opened the held DB'))
                return contract._probe(action, home)
        result = source_probe(python, action, home)
        if python == candidate and action == 'contract-profile':
            return {**result, 'revision': late if later else cut}
        return result

    excess_growth = failure in ('used-bytes', 'unreadable-inventory')
    root_before = None

    def ordinary(python, home, *, required, block_size, has_pending):
        nonlocal root_before
        assert has_pending is bool(later)
        assert python == candidate and home == tmp_path
        assert required is expect_refusal and block_size == 4096
        calls.append('ordinary')
        if excess_growth:
            root_before = home.lstat().st_blocks * 512
            (home / 'new-dir').mkdir()
            (home / 'scratch').write_bytes(b'x' * 4096)
            (home / 'empty').touch()
            (home / '.sqlite-proof-reserve').write_bytes(b'x' * 4096)
            (home / 'alias').symlink_to(home / 'scratch')
            if failure == 'unreadable-inventory':
                real_scandir = os.scandir

                def scandir(path):
                    if path == str(home / 'new-dir'):
                        raise PermissionError(13, 'detail not for the log', path)
                    return real_scandir(path)

                monkeypatch.setattr(os, 'scandir', scandir)
        return 32768 if later else 0

    def position(*args):
        if 'ordinary' in calls:
            calls.append('position')
        original_position(*args)

    @contextmanager
    def constrained(*args, **kwargs):
        calls.append('constrain')
        try:
            yield {'used_bytes_before': 100, 'filesystem_block_bytes': 4096}
        finally:
            calls.append('release-constraint')

    def check_window(*args, stage):
        calls.append(stage)
        if failure == stage:
            raise RuntimeError(f'Actual free space is outside the proof window: {stage}')
        used = 100 + (32768 if later else 0) + (4096 if excess_growth else 0)
        return {'available_bytes': 273, 'used_bytes_before': used}

    def cross(*args, **kwargs):
        assert kwargs['refused'] is expect_refusal
        assert kwargs['head'] == (late if later else cut, 4)
        calls.append('service-start')
        return 4

    monkeypatch.setattr(capacity, 'constrain', constrained)
    monkeypatch.setattr(capacity, 'check_window', check_window)
    monkeypatch.setattr(contract, 'run_probe', probe)
    monkeypatch.setattr(contract, '_ordinary_command', ordinary)
    original_position = contract._require_position
    monkeypatch.setattr(contract, '_require_position', position)
    monkeypatch.setattr(contract, '_cross_and_reopen', cross)
    args = dict(expected_version='source-control', candidate=candidate, history_python=writer,
                strict=strict, release_mode=True)
    stages = ['after ordinary opener', 'position', 'after held position verification']
    if failure == 'unclassified':
        with pytest.raises(RuntimeError, match=f'Revision {late} comes after the device cut and is not classified'):
            contract.verify_predecessor(predecessor, tmp_path, **args)
        assert not calls
        return
    if excess_growth:
        (tmp_path / 'scratch').touch()
        with pytest.raises(RuntimeError, match='grew the bounded volume beyond SQLite side-file'):
            contract.verify_predecessor(predecessor, tmp_path, **args)
        assert calls == ['constrain', 'ordinary', stages[0], 'release-constraint']
    elif failure:
        with pytest.raises(RuntimeError, match=f'outside the proof window: {failure}'):
            contract.verify_predecessor(predecessor, tmp_path, **args)
        assert calls == ['constrain', 'ordinary', *stages[:stages.index(failure) + 1], 'release-constraint']
    else:
        assert contract.verify_predecessor(predecessor, tmp_path, **args)[0] == 4
        assert calls == ['constrain', 'ordinary', *stages, 'service-start', 'release-constraint']
    captured = capsys.readouterr()
    log = captured.out
    if failure == 'used-bytes':
        allocated = (tmp_path / 'scratch').lstat().st_blocks * 512
        assert allocated > 0
        expected = [dict(path='scratch', before_bytes=0, after_bytes=allocated, delta_bytes=allocated)]
        for name in ('empty', 'new-dir', 'alias'):
            size = (tmp_path / name).lstat().st_blocks * 512
            expected.append(dict(path=name, before_bytes=None, after_bytes=size, delta_bytes=size))
        root_after = tmp_path.lstat().st_blocks * 512
        if root_after != root_before:
            expected.append(dict(path='.', before_bytes=root_before, after_bytes=root_after, delta_bytes=root_after-root_before))
        assert json.loads(log.splitlines()[-1]) == {'ordinary_allocation_changes': sorted(
            expected, key=lambda change: (-abs(change['delta_bytes']), change['path']))}
    elif failure == 'unreadable-inventory':
        assert json.loads(captured.err.splitlines()[-1]) == {
            'ordinary_allocation_changes': 'could not be taken', 'error': 'PermissionError', 'path': 'new-dir'}
    assert ('candidate adds no pending schema: refusal not applicable' in log) is (not later)
    assert ('admitted: later revisions add nothing an opener needs' in log) is (later == 'admit')
    assert ('"free_bytes_after_ordinary_admission": 273' in log) is (not expect_refusal and not failure)


@pytest.mark.parametrize('strict', [False, True])
def test_source_fixture_proves_unsupported_reader_refusal_is_not_a_capability_pass(tmp_path, monkeypatch, strict):
    predecessor, writer, candidate, _ = _source_control(monkeypatch, tmp_path, None, supported=False)
    args = dict(expected_version='source-control', candidate=candidate, history_python=writer, strict=strict)
    if strict:
        with pytest.raises(RuntimeError, match='cannot admit crossed candidate epoch'):
            contract.verify_predecessor(predecessor, tmp_path, **args)
    else:
        assert contract.verify_predecessor(predecessor, tmp_path, **args) == (None, None)


def test_source_preparation_must_reach_head_before_any_candidate_write(tmp_path, monkeypatch):
    predecessor, writer, candidate, used = _source_control(monkeypatch, tmp_path, None, deferred=True)
    with pytest.raises(RuntimeError, match='Expected fixture at'):
        contract.verify_predecessor(predecessor, tmp_path, expected_version='source-control',
                                    candidate=candidate, history_python=writer, strict=True)
    assert (candidate, 'write-head') not in used


def test_logical_db_detects_value_type_schema_user_version_and_handles_wal_and_fts5(tmp_path):
    from contextlib import closing

    def make_db(name: str, setup_sql: str, rows: list[tuple] | None = None) -> Path:
        path = tmp_path / f'{name}.sqlite'
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.executescript(setup_sql)
            if rows is not None:
                conn.executemany('INSERT INTO items VALUES (?, ?)', rows)
        return path

    base_sql = 'CREATE TABLE items (k TEXT PRIMARY KEY, v BLOB) WITHOUT ROWID;'
    # Distinct SQLite storage classes and row boundaries must produce distinct digests.
    variants = [
        make_db('none', base_sql, [('a', None)]),
        make_db('int0', base_sql, [('a', 0)]),
        make_db('float0', base_sql, [('a', 0.0)]),
        make_db('empty_str', base_sql, [('a', '')]),
        make_db('empty_bytes', base_sql, [('a', b'')]),
        make_db('str_abc', base_sql, [('a', 'abc')]),
        make_db('bytes_abc', base_sql, [('a', b'abc')]),
        make_db('boundary1', base_sql, [('ab', 'c')]),
        make_db('boundary2', base_sql, [('a', 'bc')]),
    ]
    digests = [contract._logical_db(path) for path in variants]
    assert len(set(digests)) == len(variants)

    # PRAGMA user_version and schema changes must change the digest.
    versioned = tmp_path / 'versioned.sqlite'
    with closing(sqlite3.connect(versioned)) as conn, conn:
        conn.execute('CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)')
        conn.execute("INSERT INTO t VALUES (1, 'hello')")
    d0 = contract._logical_db(versioned)
    with closing(sqlite3.connect(versioned)) as conn, conn:
        conn.execute('PRAGMA user_version = 7')
    d1 = contract._logical_db(versioned)
    assert d1 != d0
    with closing(sqlite3.connect(versioned)) as conn, conn:
        conn.execute('CREATE INDEX ix_t_body ON t(body)')
    d2 = contract._logical_db(versioned)
    assert d2 != d1

    # Logical hash must be invariant across WAL checkpoints when content is unchanged.
    wal_db = tmp_path / 'wal.sqlite'
    with closing(sqlite3.connect(wal_db)) as conn, conn:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA wal_autocheckpoint=0')
        conn.execute('CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)')
        conn.execute("INSERT INTO t VALUES (1, 'in-wal')")
    before_checkpoint = contract._logical_db(wal_db)
    with closing(sqlite3.connect(wal_db)) as conn:
        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    assert contract._logical_db(wal_db) == before_checkpoint

    # Contentless FTS5 virtual tables must hash cleanly via shadow tables and detect mutations.
    fts_db = tmp_path / 'fts.sqlite'
    with closing(sqlite3.connect(fts_db)) as conn, conn:
        try:
            conn.execute("CREATE VIRTUAL TABLE docs_fts USING fts5(body, content='', contentless_delete=1)")
        except sqlite3.OperationalError:
            pytest.skip('SQLite build lacks fts5 contentless_delete')
        conn.execute("INSERT INTO docs_fts(rowid, body) VALUES (1, 'hello world')")
    fts_before = contract._logical_db(fts_db)
    with closing(sqlite3.connect(fts_db)) as conn, conn:
        conn.execute("INSERT INTO docs_fts(rowid, body) VALUES (2, 'second document')")
    assert contract._logical_db(fts_db) != fts_before


@pytest.mark.parametrize('failing_index', [None, 2])
def test_historical_clone_controls_runs_all_four_isolated_and_fails_closed(monkeypatch, failing_index):
    seen: list[tuple[str, str]] = []

    def fake_run(args, **kwargs):
        basetemp = args[args.index('--basetemp') + 1]
        node = args[-1]
        seen.append((node, basetemp))
        idx = contract.HISTORICAL_CLONE_CONTROLS.index(node)
        rc = 1 if idx == failing_index else 0
        return SimpleNamespace(returncode=rc, stdout=f'out:{idx}\n', stderr=f'err:{idx}\n' if rc else '')

    monkeypatch.setattr(contract.subprocess, 'run', fake_run)
    if failing_index is None:
        contract._run_historical_clone_controls()
    else:
        failing_node = contract.HISTORICAL_CLONE_CONTROLS[failing_index]
        with pytest.raises(RuntimeError, match=failing_node):
            contract._run_historical_clone_controls()
    assert {node for node, _ in seen} == set(contract.HISTORICAL_CLONE_CONTROLS)
    assert len({basetemp for _, basetemp in seen}) == len(contract.HISTORICAL_CLONE_CONTROLS)


@pytest.mark.parametrize('predecessor_tag', ['v3.2.11', 'gh-v3.2.12rc9', 'gh-v3.2.12rc10'])
def test_seed_on_bootstrap_parallel_preserves_wheel_reuse_and_cleans_pre_cut_writer(tmp_path, monkeypatch, predecessor_tag):
    from scripts import sqlite_proof_capacity as capacity

    work = tmp_path / 'work'
    work.mkdir()
    releases = {
        'v3.2.11': _release('v3.2.11', '2026-12-04T00:00:00Z', prerelease=False, id=11, assets=[
            {'name': 'avibe_os-3.2.11-py3-none-any.whl', 'id': 111, 'digest': 'sha256:' + '1' * 64}]),
        'gh-v3.2.12rc9': _release('gh-v3.2.12rc9', '2026-12-08T00:00:00Z', prerelease=True, id=17, assets=[
            {'name': 'avibe_os-3.2.12rc9-py3-none-any.whl', 'id': 23, 'digest': contract.COMPACT_RC_DIGEST}]),
        'gh-v3.2.12rc10': _release('gh-v3.2.12rc10', '2026-12-09T00:00:00Z', prerelease=True, id=18, assets=[
            {'name': 'avibe_os-3.2.12rc10-py3-none-any.whl', 'id': 24, 'digest': 'sha256:' + '2' * 64}]),
        'v3.2.9': _release('v3.2.9', '2026-11-29T00:00:00Z', prerelease=False, id=9, assets=[
            {'name': 'avibe_os-3.2.9-py3-none-any.whl', 'id': 109, 'digest': 'sha256:' + '9' * 64}]),
    }
    installed_venvs: list[str] = []

    monkeypatch.setattr(contract, 'previous_release', lambda repo, release_tag=None: releases[predecessor_tag])
    monkeypatch.setattr(contract, '_stable_release', lambda repo, tag: releases[tag])
    monkeypatch.setattr(contract, '_compact_middle_release', lambda repo: releases['gh-v3.2.12rc9'])

    def fake_wheel(repo, release, directory, *, role='predecessor'):
        identity = contract._published_wheel_identity(release, role)
        path = directory / identity['name']
        path.write_bytes(b'wheel')
        return path, identity

    def fake_install(wheel, venv):
        venv.mkdir(parents=True, exist_ok=True)
        py = venv / 'bin/python'
        py.parent.mkdir(parents=True, exist_ok=True)
        py.touch()
        installed_venvs.append(str(venv.relative_to(tmp_path)))
        return py

    def fake_candidate(w):
        py = w / 'candidate/bin/python'
        py.parent.mkdir(parents=True, exist_ok=True)
        py.touch()
        return py

    def fake_seed_cut(candidate, history_python, home):
        db = home / 'state/vibe.sqlite'
        db.parent.mkdir(parents=True, exist_ok=True)
        db.write_bytes(b'seeded-main-db')
        return {'profile': {'version': '3.2.12rc11'}, 'history': {'version': '3.2.11'}, 'run_id': 'run1',
                'pairing': {}, 'paired_device': 'phone', 'floor': 256 * 1024 * 1024}

    def fake_probe(python, action, home, *, current=False):
        home.mkdir(parents=True, exist_ok=True)
        venv_root = python.parent.parent
        identity = {'version': '3.2.9', 'storage': str(venv_root / 'storage/__init__.py')}
        if action == 'seed-pairing':
            return {**identity, 'pairing': {'instance': 'inst'}}
        if action == 'seed-bulk-history':
            return {**identity, 'new_messages': contract.BULK_MESSAGES}
        return identity

    monkeypatch.setattr(contract, '_published_wheel', fake_wheel)
    monkeypatch.setattr(contract, '_install_wheel', fake_install)
    monkeypatch.setattr(contract, '_build_candidate', fake_candidate)
    monkeypatch.setattr(contract, '_seed_cut', fake_seed_cut)
    monkeypatch.setattr(contract, 'run_probe', fake_probe)
    monkeypatch.setattr(contract, '_capacity_volume', lambda: tmp_path)
    monkeypatch.setattr(capacity, 'allocated_main', lambda db, dev: db.stat().st_size)
    monkeypatch.setattr(capacity, 'volume_numbers', lambda vol, floor, alloc: {'floor_bytes': floor, 'main_allocated_bytes': alloc})

    tag = None if predecessor_tag == 'v3.2.11' else 'gh-v3.2.12rc11'
    snapshot = contract._release_metadata('test/repo', tag)
    assert set(snapshot) == {'predecessor', 'compact-history', 'compact-middle', 'below-parent'}
    def no_http(*args, **kwargs):
        pytest.fail('proof tried to read release metadata over the network')
    for lookup in ('previous_release', '_stable_release', '_compact_middle_release'):
        monkeypatch.setattr(contract, lookup, no_http)
    contract._seed_on_bootstrap('test/repo', tag, work, snapshot)
    record = json.loads((work / 'bootstrap.json').read_text())

    assert record['predecessor']['tag'] == predecessor_tag
    assert record['history_wheel']['tag'] == 'v3.2.11'
    assert record['compact_middle']['tag'] == 'gh-v3.2.12rc9'
    assert record['history_venv'] == ('venv' if predecessor_tag == 'v3.2.11' else 'compact-writer')
    # pre-cut-writer must be built outside work/ and deleted before transplant.
    assert 'pre-cut-writer' in installed_venvs
    assert not (tmp_path / 'pre-cut-writer').exists()
    assert not (work / 'pre-cut-writer').exists()
    expected_work_venvs = {'work/venv'}
    if predecessor_tag != 'v3.2.11':
        expected_work_venvs.add('work/compact-writer')
    if predecessor_tag != 'gh-v3.2.12rc9':
        expected_work_venvs.add('work/compact-middle')
    assert {v for v in installed_venvs if v.startswith('work/')} == expected_work_venvs
