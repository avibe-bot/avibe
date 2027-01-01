"""A single-value fixture alone cannot detect proof/name swaps on the wire or in local identity."""
import ast
from collections import Counter
from dataclasses import asdict
import json
from pathlib import Path

import pytest

from config.v2_config import V2Config
from core.handlers import device_prompt_cache
from tests.test_remote_system_credentials import DOCUMENT, NAME, PROOF, identities, paired, publish, seal  # noqa: F401
from tests.test_system_secrets import custody  # noqa: F401
from vibe import binding_health as health, remote_access as remote, system_secrets as system
from vibe.account_session_revoke import pairing_epoch


def test_only_resolved_snapshots_can_prove_the_binding(paired):
    before = paired.remote_access.vibe_cloud.runtime_credentials()
    sealed = seal(paired)
    for config in (sealed, V2Config.read_network()):
        cloud = config.remote_access.vibe_cloud
        with pytest.raises(system.RemoteCredentialUnavailable):
            system.instance_proof(cloud)
        assert system.request_credentials(cloud) == before
        assert system.instance_proof(system.require_remote_access(config)) == before[2]
    assert system.request_credentials(paired.remote_access.vibe_cloud) == before
    sealed.remote_access.vibe_cloud.enabled = False
    assert system.request_credentials(sealed.remote_access.vibe_cloud) is None


def test_speech_files_prompts_by_config_not_by_what_was_sent(paired):
    from core.audio_asr import AudioAsrRuntimeConfig

    base, instance, _ = paired.remote_access.vibe_cloud.runtime_credentials()
    runtime = AudioAsrRuntimeConfig(base, instance, 'transport-only')
    assert device_prompt_cache.scope(paired, runtime)[-1] == pairing_epoch(paired)
    assert runtime.device_secret not in repr(runtime)


def filing_names(config):
    from storage import web_push_cutover
    from vibe import connection_settings

    fingerprint = remote._pairing_identity_fingerprint(remote._pairing_identity_from_cloud(config.remote_access.vibe_cloud))
    return (NAME, pairing_epoch(config), fingerprint, connection_settings.relay_pairing(config),
            web_push_cutover._generation(config))


def test_pair_changes_only_what_is_sent(paired):
    before = identities(paired), filing_names(paired)
    sealed = seal(paired)
    assert (identities(sealed), filing_names(sealed)) == before
    renewed = publish()
    assert (identities(renewed), filing_names(renewed)) == before
    system.invalidate_remote_access_cache()
    for snapshot in (V2Config.read_network(), renewed):
        raw = snapshot.remote_access.vibe_cloud
        with pytest.raises(system.RemoteCredentialUnavailable):
            system.instance_proof(raw)
        resolved = system.require_remote_access(snapshot)
        assert resolved.instance_secret == NAME and raw.runtime_credentials()[2] == NAME
        for cloud in (resolved, system.require_remote_access(resolved), system.resolve_remote_access(snapshot, fresh=True)[0]):
            assert system.instance_proof(cloud) == PROOF
            assert PROOF not in repr((raw, cloud, asdict(cloud)))
            with pytest.raises(ValueError):
                cloud.persisted_fields()
        assert system.request_credentials(raw) == (*raw.runtime_credentials()[:2], PROOF)
    assert system.instance_proof(system.require_remote_access(sealed)) == NAME
    assert renewed.remote_access.vibe_cloud.instance_secret_masked == '****'
    rotated = publish('replacement')
    assert system.instance_proof(system.require_remote_access(rotated)) == 'replacement'
    assert pairing_epoch(rotated) != before[0][0]


def test_unbinding_clears_both_parts_of_the_pair(paired):
    from storage.importer import ensure_sqlite_state
    from vibe import binding_reset

    ensure_sqlite_state()
    seal(paired)
    renewed = publish()
    assert system.request_credentials(renewed.remote_access.vibe_cloud)[2] == PROOF
    record = dict(binding_reset._new_record(renewed), phase='clear', schema=1)
    assert binding_reset._advance(record)
    cleared = V2Config.load()
    assert not pairing_epoch(cleared) and not cleared.remote_access.vibe_cloud.has_any_credential()
    with pytest.raises(system.RemoteCredentialUnavailable):
        system.instance_proof(system.require_remote_access(cleared))


def test_status_logs_and_offline_bug_report_never_contain_proof(paired, tmp_path, caplog, capsys, monkeypatch):
    import sys
    from types import SimpleNamespace
    import requests
    from config import paths, v2_config
    from tests.test_feedback_intake import load_client
    from vibe import api, cli, remote_allow, remote_login_agent

    seal(paired)
    renewed = publish()
    path = paths.get_config_path()
    v2_config._backup_config_file(path, 'snapshot')
    assert v2_config.own_config_copies(path)
    monkeypatch.setattr(remote, '_resolve_binary', lambda _: None)
    monkeypatch.setattr(remote, 'live_direct_status', lambda _: None)
    monkeypatch.setattr(remote_allow, 'waiting_count', lambda _: 0)
    monkeypatch.setattr(remote_login_agent, 'waiting', lambda: None)
    monkeypatch.setattr(cli, '_avibe_behind', lambda _: None)
    monkeypatch.setattr(cli, '_tunnel_connected', lambda _: None)
    caplog.set_level('INFO')

    def offline(*args, **kwargs):
        raise requests.ConnectionError('offline')

    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', offline)
    with pytest.raises(RuntimeError) as exc:
        remote.pull_resource_acl_intents(renewed)
    cli.cmd_remote_status(SimpleNamespace(json=True))
    status = capsys.readouterr().out
    assert json.loads(status)['paired']
    report = status + caplog.text + repr(exc.value) + repr(api._vibe_cloud_payload(renewed, False))
    assert PROOF not in report

    # Feedback takes a caller-supplied body. Capture the real outbox submission offline.
    body = tmp_path / 'report.txt'
    body.write_text(report)
    client, uploads = load_client(), []
    monkeypatch.setenv('AVIBE_FEEDBACK_OUTBOX', str(tmp_path / 'outbox'))
    monkeypatch.setattr(client, 'signal', SimpleNamespace())
    monkeypatch.setattr(client, '_request', lambda path, **kw: uploads.append(kw['body']))
    monkeypatch.setattr(client, '_poll', lambda _: (503, None))
    monkeypatch.setattr(sys, 'argv', ['helper', 'submit', 'bug', 'Status', '--public-confirmed', '--body-file', str(body)])
    assert client.main() == 2 and len(uploads) == 1
    assert json.loads(uploads[0])['body'] == report and PROOF.encode() not in uploads[0]
    assert not any(PROOF.encode() in file.read_bytes() for file in tmp_path.rglob('*') if file.is_file())


def test_sealing_remaining_plaintext_keeps_the_instance_envelope(paired, monkeypatch):
    from vibe import runtime

    original = publish()
    generation = original.remote_access.vibe_cloud.instance_secret_generation
    monkeypatch.setattr(system, 'REMOTE_ACCESS_SEALING_ENABLED', True)
    monkeypatch.setattr(runtime, 'service_credential_migration_ready', lambda: True)
    assert system.maintain_config_credentials()
    current = V2Config.load()
    assert current.remote_access.vibe_cloud.session_secret_ref
    assert current.remote_access.vibe_cloud.instance_secret_generation == generation
    assert system.instance_proof(system.require_remote_access(current)) == PROOF


@pytest.mark.parametrize('value', [
    '{', ' []', DOCUMENT.replace('1', 'true'), DOCUMENT.replace('1', '2'), DOCUMENT.replace(NAME, ''),
    DOCUMENT.replace(PROOF, NAME), DOCUMENT.replace(PROOF, 'bad\\r\\nheader'), DOCUMENT.replace(PROOF, ' '),
    DOCUMENT.replace('"proof":', '"proof": "another", "proof":'), '  ' + DOCUMENT.replace('"proof"', '"other"'),
    DOCUMENT.replace(PROOF, 'a,b'), DOCUMENT.replace(PROOF, 'x' * 513), '\ufeff' + DOCUMENT,
], ids=['partial', 'array', 'boolean-version', 'version', 'name', 'same', 'newline', 'blank', 'duplicate',
        'unknown', 'joined', 'oversize', 'bom'])
def test_unreadable_pair_pauses_without_repair_or_fallback(paired, value):
    seal(paired)
    config = publish(value)
    cloud, status = system.resolve_remote_access(config)
    assert status.state == 'outside_gui_session' and status.reason == 'unsupported_credential'
    assert not pairing_epoch(config) and system.request_credentials(config.remote_access.vibe_cloud) is None
    with pytest.raises(system.RemoteCredentialUnavailable):
        system.instance_proof(cloud)
    with pytest.raises(system.RemoteCredentialUnavailable) as exc:
        system.require_remote_access(config)
    assert PROOF not in repr((status, exc.value, cloud))


def test_credential_rejection_and_partial_evidence_do_not_follow_the_name(paired):
    original = seal(paired)
    epoch = pairing_epoch(original)
    health._path().parent.mkdir(parents=True, exist_ok=True)
    health._path().write_text(json.dumps({'epoch': epoch, 'since': 1, 'withdrawn_at': 2}))
    assert health.rejected_at(paired) == health.rejected_at(original) == 1
    monitor = health.RevisionMonitor()
    assert monitor.due(original, 0) and monitor.observe(original, 'withdrawn', 0)
    renewed = publish()
    assert health.rejected_at(renewed) is None and monitor.due(renewed, 1)
    assert not monitor.observe(renewed, 'rejected', 16)
    assert health.connector_start_denial(renewed) is None
    health._set(original, rejected=True, withdrawn=True)
    assert health.rejected_at(renewed) is None
    monitor.observe(renewed, 'rejected', 31)
    assert health.connector_start_denial(renewed) == 'binding_rejected'
    assert json.loads(health._path().read_text())['generation'] == renewed.remote_access.vibe_cloud.instance_secret_generation
    health._set(original, rejected=False)
    assert health.rejected_at(renewed) is not None
    assert health.rejected_at(publish(DOCUMENT.replace(PROOF, 'different-proof'))) is None


def test_ending_outlasts_the_proof_but_not_the_next_plain_answer(paired, monkeypatch):
    from vibe import binding_cut

    monkeypatch.setattr(binding_cut, 'latest', None)
    original = seal(paired)
    health.observe_answer(original, health.before_question(), ending=True)
    try:
        renewed = publish()
        assert binding_cut.held() and health.member_push_held(renewed)
        health.observe_answer(renewed, health.before_question(), ending=False)
        assert not binding_cut.held() and not health.member_push_held(renewed)
    finally:
        if health._local_stop:
            health._local_stop.set()


def test_project_sync_retries_the_next_proof_on_the_normal_tick(paired, monkeypatch):
    from unittest.mock import Mock
    from tests.test_project_access_sync import _Response
    from vibe import project_access_sync as sync

    saved = seal(paired)
    clock, sent = Mock(), []
    clock.monotonic.return_value = 0

    def advance(seconds):
        clock.monotonic.return_value += seconds
        if clock.monotonic() > 30:
            raise StopIteration

    def request(method, url, **kwargs):
        sent.append((clock.monotonic(), kwargs['headers']['X-Vibe-Device-Secret']))
        if len(sent) == 1:
            publish()  # The old credential is refused after the new one is already current.
        return _Response({'error': 'invalid_device_secret'}, 401)

    clock.sleep.side_effect = advance
    monkeypatch.setattr(sync, 'time', clock)
    monkeypatch.setattr(sync, 'project_index_descriptors', lambda: [])
    monkeypatch.setattr(sync._SESSION, 'request', request)
    with pytest.raises(StopIteration):
        sync._worker_loop(saved)
    assert sent == [(0, NAME), (30, PROOF)]


def test_signout_rechecks_the_sent_generation_before_destroying_work(paired, monkeypatch):
    from sqlalchemy import select
    from storage.db import get_cached_sqlite_engine
    from storage.device_account_signout import revoke_late
    from storage.importer import ensure_sqlite_state
    from storage.models import remote_account_revocations as jobs, remote_account_pairings as gates
    from tests.test_device_account_signout import A, B
    from vibe import account_signout_worker as worker

    ensure_sqlite_state()
    original = seal(paired)
    epoch = pairing_epoch(original)
    engine = get_cached_sqlite_engine()
    now = int(worker.time.time())
    sent = []

    def dispatch(credentials, ref):
        sent.append((credentials[2], ref))
        if len(sent) == 1:
            publish()
            with engine.begin() as conn:
                revoke_late(conn, epoch=epoch, subject='owner', reference=B, now=now)
            return 401
        return 204

    monkeypatch.setattr(worker, 'dispatch', dispatch)
    with engine.begin() as conn:
        revoke_late(conn, epoch=epoch, subject='owner', reference=A, now=now)
    assert worker.run_once(V2Config.load)
    with engine.begin() as conn:
        assert set(conn.scalars(select(jobs.c.reference))) == {A, B}
        assert not conn.scalar(select(gates.c.refused))
        conn.execute(jobs.update().values(next_at=now))  # Let the lease expire.
        conn.execute(gates.insert().values(epoch=epoch, refused=1, blocked_until=0))  # Legacy gate.
        assert worker._account_due(conn, worker._BindingHint()) == now
    assert worker.run_once(V2Config.load) and worker.run_once(V2Config.load)
    assert sent[0] == (NAME, A) and set(sent[1:]) == {(PROOF, A), (PROOF, B)}
    assert not worker.run_once(V2Config.load)


def test_signout_gates_follow_proof_not_receipt_or_rate_limit(paired, monkeypatch):
    from sqlalchemy import select
    from storage import device_registry
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import remote_account_revocations as jobs, remote_device_sessions as sessions
    from tests.test_device_account_signout import A, B, fake_issuer
    from vibe import account_signout_worker as worker

    ensure_sqlite_state()
    original = seal(paired)
    binding, epoch = remote.device_binding(original), pairing_epoch(original)
    now = int(worker.time.time())
    engine = get_cached_sqlite_engine()

    def sign_out(config, sid, ref):
        device_registry.record_session(binding, {'browser_session_id': sid, 'auth_time': now, 'sub': 'owner',
            'email': 'u@example.invalid', 'exp': now + 600}, 'owner', {'kind': 'browser'},
            expires_at=now + 86400, now=now, fresh=True, epoch=epoch, reference=ref)
        with engine.connect() as conn:
            target = conn.scalar(select(sessions.c.device_id).where(sessions.c.session_id == sid))
        assert remote.sign_out_as_host(config, binding, target) == [sid]

    calls = fake_issuer(monkeypatch, 401)
    sign_out(original, 'first', A)
    assert worker.run_once(V2Config.load) and len(calls) == 1
    renewed = publish()
    sign_out(renewed, 'second', B)
    assert worker.run_once(V2Config.load) and len(calls) == 2
    assert calls[-1][3]['X-Vibe-Device-Secret'] == PROOF
    sign_out(renewed, 'third', 'asr1_' + 'c' * 43)
    assert not worker.run_once(V2Config.load)
    with engine.connect() as conn:
        assert list(conn.scalars(select(jobs.c.status))) == ['refused', 'refused']
        assert worker._account_due(conn, worker._BindingHint()) == float('inf')
    following = publish(DOCUMENT.replace(PROOF, 'following'))
    calls = fake_issuer(monkeypatch, 429)
    sign_out(following, 'fourth', 'asr1_' + 'd' * 43)
    assert worker.run_once(V2Config.load) and len(calls) == 1
    publish(DOCUMENT.replace(PROOF, 'last'))
    with engine.begin() as conn:
        conn.execute(jobs.update().where(jobs.c.status == 'pending').values(next_at=now))
    assert not worker.run_once(V2Config.load) and len(calls) == 1


def test_device_secret_header_sites():
    root = Path(__file__).resolve().parents[1]
    headers = Counter()
    for package in ('config', 'core', 'modules', 'storage', 'vibe'):
        for path in (root / package).rglob('*.py'):
            source = path.read_text(encoding='utf-8')
            if 'x-vibe-device-secret' not in source.lower():
                continue
            for node in ast.walk(ast.parse(source, filename=str(path))):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and 'x-vibe-device-secret' in node.value.lower():
                    headers[path.relative_to(root).as_posix()] += 1
    assert headers == Counter('''
        core/audio_asr.py core/audio_asr.py core/handlers/device_realtime.py core/handlers/device_voice.py
        core/mail_relay.py vibe/account_session_revoke.py vibe/binding_health.py vibe/binding_unbind.py
        vibe/browser_account_transport.py vibe/permissions.py vibe/project_access_sync.py
        vibe/remote_access.py vibe/remote_access.py vibe/tunnel_renewal.py
    '''.split()), 'Send only the proof from instance_proof / request_credentials and add the wire site here.'
