"""Signed fixture origin, independently of the hosted qualification evidence."""
import hashlib
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import model_hub_engine_manifest_publish as publish
from tests.engine_channel_support import LocalVerifier, Signer, envelope_bytes, manifest_bytes, payload_document, release_entry, tombstone

channel = publish.channel
A, B = ('model-hub-engine-v8.0.63-1', 'model-hub-engine-v8.0.63-2')
READ_BY_THE_OLDEST = publish.read_by_the_oldest


@pytest.mark.parametrize('role', ['prepare', 'sign', 'upload'])
def test_root_without_committed_manifest_never_authorizes_publication(tmp_path, monkeypatch, role):
    path = tmp_path / 'vibe/model_hub_runtime/engine_channel_roots.json'
    path.parent.mkdir(parents=True)
    path.write_bytes(publish.producer.TRUST_ROOTS_PATH.read_bytes())
    assert channel.parse_trust_roots(path.read_bytes()).commissioned
    publish.git(tmp_path, 'init', '-q')
    publish.git(tmp_path, 'add', '.')
    publish.git(tmp_path, '-c', 'user.name=test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'root only')
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/master')
    monkeypatch.setenv('GITHUB_REPOSITORY', publish.producer.REPOSITORY)
    output = tmp_path / 'job-output'
    monkeypatch.setenv('GITHUB_OUTPUT', str(output))
    monkeypatch.setattr(publish.rehearsal, 'api', lambda *_: pytest.fail('no remote request expected'))
    monkeypatch.setattr(sys, 'argv', ['publish', role, '--repo', str(tmp_path)])
    if role == 'prepare':
        publish.main()
    else:
        with pytest.raises(publish.Error, match='no commissioned manifest'):
            publish.main()
    assert not output.exists()


@pytest.fixture(autouse=True)
def oldest(monkeypatch):
    """No network: which lists the oldest Avibe has read. Its own reader is tried in a test of its own."""
    seen = []
    monkeypatch.setattr(publish, 'read_by_the_oldest', seen.append)
    return seen


@pytest.fixture
def revision(tmp_path):
    path = tmp_path / publish.MANIFEST
    path.parent.mkdir()
    publish.git(tmp_path, 'init', '-q')
    def commit(sequence, entries, revoked, rehearsals=None, **more):
        payload = payload_document(sequence, releases=entries, revoked=revoked)
        path.write_text(json.dumps({'payload': payload, 'rehearsals': rehearsals or {}, **more}))
        publish.git(tmp_path, 'add', '.')
        publish.git(tmp_path, '-c', 'user.name=test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'fixture')
        return publish.git(tmp_path, 'rev-parse', 'HEAD').decode().strip()
    return commit


@pytest.mark.parametrize('change', ['omit', 'withdraw', 'drop tombstone'])
def test_preflight_requires_explicit_permanent_retirement(tmp_path, monkeypatch, revision, change):
    a, b = [release_entry(manifest_bytes(build=i)) for i in (1, 2)]
    withdrawal = [tombstone(B, A)]
    retired = change == 'drop tombstone'
    base = revision(1, [a] if retired else [a, b], withdrawal if retired else [])
    head = revision(2, [a], withdrawal if change == 'withdraw' else [])
    checked = []
    monkeypatch.setattr(publish.q, 'require_published', lambda record, _: checked.append(record.name))
    if change == 'withdraw':
        publish.preflight(tmp_path, base, head, harness=tmp_path)
        assert checked == [A]
    else:
        with pytest.raises((publish.Error, channel.ChannelError), match='withdrawal'):
            publish.preflight(tmp_path, base, head, harness=tmp_path)
        assert not checked


def test_an_engine_can_be_offered_no_longer_and_still_be_withdrawn_later(tmp_path, monkeypatch, revision):
    """Who has it keeps it, nobody else fetches it. Raising its minimum instead is refused by every client that knows it."""
    a, b = [release_entry(manifest_bytes(build=i), minimum='3.2.13') for i in (1, 2)]
    monkeypatch.setattr(publish.q, 'require_published', lambda *_: None)
    record = {B: {'min_avibe_version': '3.2.13', 'manifest_sha256': hashlib.sha256(manifest_bytes(build=2)).hexdigest()}}
    both, fewer = revision(1, [a, b], []), revision(2, [a], [], unlisted=record)
    publish.preflight(tmp_path, both, fewer, harness=tmp_path)
    signer, client = Signer(), channel.ChannelStateStore(tmp_path / 'client')

    def reads(rev):
        payload, _, unlisted = publish.manifest(tmp_path, rev)
        publish.write_index(payload, envelope_bytes(signer, payload.raw), bucket=bucket, roots=signer.roots(), verifier=LocalVerifier(),
                            public=lambda: bucket.stored, assert_current=lambda: None, unlisted=unlisted)
        env, payload = channel.authenticate(bucket.stored, roots=signer.roots(), verifier=LocalVerifier())
        client.accept(env, payload, floor=0)
        return [channel.resolve(payload, bundled=A, current=runs, hold=None, avibe_version='3.2.14', host_platform='linux-amd64').action.value
                for runs in (A, B)]

    bucket = Origin()
    assert reads(both) == ['adopt', 'keep']
    assert reads(fewer) == ['keep', 'keep']
    withdrawn = revision(3, [a], [tombstone(B, A)])
    publish.preflight(tmp_path, fewer, withdrawn, harness=tmp_path)
    assert reads(withdrawn) == ['keep', 'withdraw']

    higher = revision(4, [a, release_entry(manifest_bytes(build=2), minimum='3.3.1')], [])
    for before in (both, fewer):  # Nor when it returns: its clients still remember it.
        with pytest.raises(channel.ChannelError, match='minimum'):
            publish.preflight(tmp_path, before, higher, harness=tmp_path)
    for forgotten in ({}, {B: {**record[B], 'min_avibe_version': '3.3.1'}}):
        without = revision(5, [a], [], unlisted=forgotten)
        for before in (both, fewer):
            with pytest.raises(publish.Error, match='unlisted'):
                publish.preflight(tmp_path, before, without, harness=tmp_path)
    for other in ({}, {B: {**record[B], 'min_avibe_version': '3.3.1'}}):  # Nor in two steps, the list itself untouched.
        with pytest.raises(publish.Error, match='only together'):
            publish.preflight(tmp_path, fewer, revision(2, [a], [], unlisted=other), harness=tmp_path)
    with pytest.raises(publish.Error, match='only to Avibe 3.3.1'):  # Nor as it was: its minimum lets in those who cannot fetch it aside.
        publish.preflight(tmp_path, fewer, revision(6, [a, b], []), harness=tmp_path)


@pytest.mark.parametrize(('minimum', 'asked'), [('3.3.0', False), ('3.3.1', True)])
def test_a_new_engine_is_offered_only_to_avibes_that_fetch_it_beside_their_chats(tmp_path, monkeypatch, revision, minimum, asked):
    old, new = release_entry(manifest_bytes(build=1)), manifest_bytes(build=2)
    base, head = revision(1, [old], []), revision(2, [old, release_entry(new, minimum=minimum)], [], {B: {'run': 1, 'attempt': 1}})
    verified = []

    def verify(*_, tag, **__):
        verified.append(tag)
        return SimpleNamespace(manifest_bytes=new, min_avibe_version=minimum)

    monkeypatch.setattr(publish.rehearsal, 'verify', verify)
    monkeypatch.setattr(publish.q, 'require_published', lambda *_: None)
    if asked:
        publish.preflight(tmp_path, base, head, harness=tmp_path)
    else:
        with pytest.raises(publish.Error, match='only to Avibe 3.3.1'):
            publish.preflight(tmp_path, base, head, harness=tmp_path)
    assert verified == ([B] if asked else [])


@pytest.mark.parametrize(('case', 'refused'), [
    ('beside a newer one', None), ('as the target of a withdrawal', None),
    ('alone', 'only be the way back'), ('beside a newer one for later Avibes only', 'only be the way back'),
    ('other bytes than its record', 'reviewed record'), ('for older Avibes than its record', 'reviewed record'),
    ('not what that Avibe ships', 'does not ship'), ('without a record', 'git'),
])
def test_an_older_engine_stands_in_the_list_only_as_the_way_back(tmp_path, monkeypatch, revision, oldest, case, refused):
    old, new = manifest_bytes(build=1), manifest_bytes(build=2)
    record, reviewed = tmp_path / 'patches/model-hub-engine-candidates' / A, old + (b'\n' if case.startswith('other bytes') else b'')
    if case != 'without a record':
        record.mkdir(parents=True)
        (record / publish.q.MANIFEST_FILE).write_bytes(reviewed)
        (record / publish.q.CANDIDATE_FILE).write_text(json.dumps({
            'schema_version': 1, 'asset_release_tag': A, 'min_avibe_version': '3.2.8',
            'manifest_sha256': hashlib.sha256(reviewed).hexdigest(),
        }))
    lowest = '3.2.6' if case.startswith('for older') else '3.2.10'
    listed, back = release_entry(new, minimum='3.2.14' if 'later Avibes' in case else lowest), release_entry(old, minimum=lowest)
    if case == 'as the target of a withdrawal':
        base = revision(1, [listed], [])
        head = revision(2, [back], [tombstone(B, A)], {A: {'shipped_in': '3.2.14'}})
    else:
        base = revision(1, [listed], [])
        monkeypatch.setattr(publish, 'successor', lambda *_, **__: None)  # Only the way back is asked about here.
        head = revision(2, [back] if case == 'alone' else [listed, back], [], {A: {'shipped_in': '3.2.14'}})
    monkeypatch.setattr(publish, 'shipped_engine', lambda version: new if case.startswith('not what') else old)
    monkeypatch.setattr(publish.rehearsal, 'verify', lambda *_, **__: pytest.fail('no rehearsal is named'))
    monkeypatch.setattr(publish.q, 'require_published', lambda *_: None)
    if refused is None:
        publish.preflight(tmp_path, base, head, harness=tmp_path)
        assert [payload.sequence for payload in oldest] == [2]
    else:
        with pytest.raises(Exception, match=refused):
            publish.preflight(tmp_path, base, head, harness=tmp_path)


def test_the_shipped_engine_is_read_from_the_published_wheel_and_from_no_other(tmp_path, monkeypatch):
    wheel = tmp_path / 'made.whl'
    with zipfile.ZipFile(wheel, 'w') as archive:
        archive.writestr(publish.q.PACKAGED_MANIFEST, manifest_bytes(build=1))
    body = wheel.read_bytes()
    asset = {'name': 'avibe_os-3.2.14-py3-none-any.whl', 'digest': 'sha256:' + hashlib.sha256(body).hexdigest(), 'size': len(body),
             'browser_download_url': f'{publish.q.OWNED_RELEASE_ROOT}/v3.2.14/avibe_os-3.2.14-py3-none-any.whl'}
    monkeypatch.setattr(publish.rehearsal, 'api', lambda path: {'tag_name': 'v3.2.14', 'draft': False, 'prerelease': False, 'assets': [asset]})
    served = [body]
    monkeypatch.setattr(publish, 'download_to_path', lambda url, path, *, max_bytes: path.write_bytes(served[0]))
    assert publish.shipped_engine('3.2.14') == manifest_bytes(build=1)
    served[0] = body[:-1] + b'x'
    with pytest.raises(publish.Error, match='not the published wheel'):
        publish.shipped_engine('3.2.14')


@pytest.mark.parametrize('reads', [True, False])
def test_a_list_that_the_oldest_avibe_cannot_read_is_never_signed(tmp_path, monkeypatch, reads):
    """The reader comes from that Avibe's wheel, in a process that knows nothing of this checkout and gets no token."""
    def wheel(version, work):
        assert version == '3.2.12'
        path = Path(work) / 'made.whl'
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('core/__init__.py', '')
            archive.writestr('core/model_hub_engine_channel.py', (
                'import json, os, types\n'
                'def parse_payload(raw):\n'
                '    assert "GH_TOKEN" not in os.environ\n'
                + ('    return types.SimpleNamespace(sequence=json.loads(raw)["sequence"])\n' if reads else '    raise ValueError("source is invalid")\n')
            ))
        return path
    monkeypatch.setenv('GH_TOKEN', 'not for the wheel')
    monkeypatch.setattr(publish, 'published_wheel', wheel)
    payload = channel.parse_payload(json.dumps(payload_document(7, releases=[release_entry(manifest_bytes(build=1))])).encode())
    if reads:
        READ_BY_THE_OLDEST(payload)
    else:
        with pytest.raises(publish.Error, match='3.2.12 cannot read this list: ValueError: source is invalid'):
            READ_BY_THE_OLDEST(payload)


class Origin:
    def __init__(self):
        self.stored = None
        self.puts = 0

    def read(self):
        return (self.stored, str(self.puts)) if self.stored is not None else None

    def replace(self, body, *, etag):
        if etag != (str(self.puts) if self.stored is not None else None):
            raise publish.Error('conditional write lost')
        self.stored = body
        self.puts += 1


def test_withdraw_historical_fallback_without_offering_it(tmp_path, monkeypatch, revision):
    a, b, c = [release_entry(manifest_bytes(build=i)) for i in (1, 2, 3)]
    C = 'model-hub-engine-v8.0.63-3'
    first = revision(1, [a, b, c], [])
    retired_b = revision(2, [a, c], [tombstone(B, A)])
    retired_a = revision(3, [a, c], [tombstone(B, A), tombstone(A, C)])
    checked = []
    monkeypatch.setattr(publish.q, 'require_published', lambda record, _: checked.append(record.name))
    publish.preflight(tmp_path, first, retired_b, harness=tmp_path)
    assert checked == [A, C]
    checked.clear()
    publish.preflight(tmp_path, retired_b, retired_a, harness=tmp_path)
    assert checked == [C]

    signer, verifier, bucket = Signer(), LocalVerifier(), Origin()
    # Origin missed B's withdrawal; do not mistake its historical record for a new decision.
    bucket.stored = envelope_bytes(signer, publish.manifest(tmp_path, first)[0].raw)
    desired, *_ = publish.manifest(tmp_path, retired_a)
    checked.clear()
    publish.write_index(desired, envelope_bytes(signer, desired.raw), bucket=bucket, roots=signer.roots(),
                        verifier=verifier, public=lambda: bucket.stored, assert_current=lambda: None)
    assert checked == [C]
    _, received = channel.authenticate(bucket.stored, roots=signer.roots(), verifier=verifier)
    def resolve(installed):
        return channel.resolve(received, bundled=A, current=installed, hold=None, avibe_version='3.2.8', host_platform='linux-amd64')
    assert (resolve(A).action.value, resolve(A).target.asset_release_tag) == ('withdraw', C)
    blocked = resolve(B)
    assert blocked.action.value == 'blocked' and blocked.target is None and not blocked.download_authorized

    bad = revision(4, [a, c], [tombstone(B, A), tombstone(A, C), tombstone('model-hub-engine-v8.0.63-4', A)])
    checked.clear()
    with pytest.raises(publish.Error, match='withdrawn fallback'):
        publish.preflight(tmp_path, retired_a, bad, harness=tmp_path)
    assert not checked


def test_withdrawal_survives_a_missed_promotion_upload(monkeypatch):
    signer, bucket = Signer(), Origin()
    a, b = [release_entry(manifest_bytes(build=i), minimum='3.2.8') for i in (1, 2)]
    def make(seq, entries, revoked=()):
        return channel.parse_payload(json.dumps(payload_document(seq, releases=entries, revoked=list(revoked))).encode())
    origin, merged = make(1, [a]), make(2, [a, b])
    desired = make(3, [a], [tombstone(B, A)])
    publish.successor(merged, desired)
    with pytest.raises(publish.Error, match='newer Avibe'):
        publish.successor(origin, desired)  # packaged-only B still needs a 3.2.6 fallback at merge
    bucket.stored = envelope_bytes(signer, origin.raw)
    monkeypatch.setattr(publish.q, 'require_published', lambda *_: None)
    publish.write_index(desired, envelope_bytes(signer, desired.raw), bucket=bucket, roots=signer.roots(),
                        verifier=LocalVerifier(), public=lambda: bucket.stored, assert_current=lambda: None)
    assert bucket.puts == 1 and channel.authenticate(bucket.stored, roots=signer.roots(), verifier=LocalVerifier())[1].raw == desired.raw


@pytest.mark.parametrize('merged', ['nothing', 'something else', *publish.RESTS_ON])
def test_other_merges_do_not_stop_a_publication_that_waits_for_its_signature(tmp_path, monkeypatch, merged):
    def commit(text, *paths):
        for path in paths:
            (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / path).write_text(text)
        publish.git(tmp_path, 'add', '.')
        publish.git(tmp_path, '-c', 'user.name=test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', text)
        return publish.git(tmp_path, 'rev-parse', 'HEAD').decode().strip()

    def github(path):
        if path.endswith('/git/ref/heads/master'):
            return {'object': {'sha': master}}
        name, rev = path.split('/contents/')[1].split('?ref=')
        return {'sha': publish.git(tmp_path, 'rev-parse', f'{rev}:{name}').decode().strip()}

    publish.git(tmp_path, 'init', '-q')
    head = commit('prepared', *publish.RESTS_ON)
    master = head if merged == 'nothing' else commit('merged meanwhile', 'README.md' if merged == 'something else' else merged)
    monkeypatch.setattr(publish.rehearsal, 'api', github)
    if merged in publish.RESTS_ON:
        with pytest.raises(publish.Error, match=f'master has another {merged}'):
            publish.assert_current(tmp_path, head)
    else:
        publish.assert_current(tmp_path, head)


def test_promotion_then_withdrawal_reaches_client_via_authenticated_origin(tmp_path, monkeypatch):
    signer, verifier, bucket = Signer(), LocalVerifier(), Origin()
    roots = signer.roots()
    state = channel.ChannelStateStore(tmp_path / 'client')
    a, b = [release_entry(manifest_bytes(build=i)) for i in (1, 2)]
    def make(n, entries, revoked=()):
        return channel.parse_payload(json.dumps(payload_document(n, releases=entries, revoked=list(revoked)),
                                                sort_keys=True, separators=(',', ':')).encode())
    live = make(2, [a, b]); withdrawal = make(3, [a], [tombstone(B, A)])
    checked, waited = [], []
    monkeypatch.setattr(publish.time, 'sleep', waited.append)
    def available(path, _):
        checked.append(publish.q.load_candidate(path).asset_release_tag)
    monkeypatch.setattr(publish.q, 'require_published', available)
    def upload(payload, public=lambda: bucket.stored, race=lambda: None):
        publish.write_index(payload, envelope_bytes(signer, payload.raw), bucket=bucket, roots=roots,
                            verifier=verifier, public=public, assert_current=race)
    def client(installed):
        env, payload = channel.authenticate(bucket.stored, roots=roots, verifier=verifier)
        state.accept(env, payload, floor=0)
        resolved = channel.resolve(payload, bundled=A, current=installed, hold=None, avibe_version='3.2.6', host_platform='linux-amd64')
        return resolved.action.value, resolved.target.asset_release_tag
    upload(live)
    assert client(A) == ('adopt', B) and checked == [A, B]
    with pytest.raises(publish.Error, match='explicit withdrawal'):
        upload(make(3, [a]))
    with pytest.raises(publish.Error, match='higher sequence'):
        upload(make(2, [a], [tombstone(B, A)]))
    checked.clear(); stale = bucket.stored
    with pytest.raises(publish.Error, match='pending'):
        upload(withdrawal, public=lambda: stale)
    assert checked == [A] and bucket.puts == 2  # withdrawn B was never fetched
    assert waited == [5, 10, 20, 30, 30]
    answers = [stale, None]

    def slow():
        if not answers:
            return bucket.stored
        if (answer := answers.pop()) is None:
            raise publish.Error('the published index cannot be read: URLError')
        return answer

    upload(withdrawal, public=slow)
    assert waited[5:] == [5, 10]  # Seen at the first list: written, and the address still said 404 for some seconds.
    upload(withdrawal)
    assert client(B) == ('withdraw', A) and bucket.puts == 2
    with pytest.raises(channel.ChannelError, match='withdrawal'):
        upload(make(4, [a, b]))
    with pytest.raises(publish.Error, match='conditional'):
        upload(make(4, [a], [tombstone(B, A)]), race=lambda: setattr(bucket, 'puts', 5))
    assert channel.authenticate(bucket.stored, roots=roots, verifier=verifier)[1].raw == withdrawal.raw
