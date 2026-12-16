"""Child process of test_device_health_release_compat; run from a disposable home only."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import os
import sys
from types import SimpleNamespace
from zoneinfo import ZoneInfo


def health_days(now: datetime) -> tuple[str, ...]:
    """Leave room for midnight between the fixture and the released store's 30-day trim."""
    today = now.astimezone(ZoneInfo('Asia/Shanghai')).date()
    return tuple((today - timedelta(days=age)).isoformat() for age in (4, 3, 2))


def dated_upload(*, day: str, **kwargs) -> dict:
    # The selected checkout's helper sets the day and window but hardcodes the
    # sample and query timestamps. Move those too, before the real writer runs.
    from tests.test_mobile_health import upload_payload

    payload = upload_payload(day=day, **kwargs)
    previous = date.fromisoformat(day) - timedelta(days=1)
    end = f'{day}T07:00:00+08:00'
    payload['computed_at'] = f'{day}T08:31:00+08:00'
    for item in payload['items']:
        item['queried_at'] = f'{day}T08:30:00+08:00'
        if item['latest_sample_end_at'] is not None:
            item['latest_sample_end_at'] = end
        if item['metric'] == 'sleep' and item['value'] is not None:
            item['value'].update(start_at=f'{previous}T23:00:00+08:00', end_at=end)
    return payload


def seed_day(instance: Path) -> str:
    """Read the fixture input beside the cached instance, not the migrated output."""
    return json.loads((instance.parent / 'phone.json').read_text())['days'][0]


def main(tree: Path, home: Path, phase: str):
    assert home == Path.cwd() == Path.home() and Path(os.environ['AVIBE_HOME']) == home / 'instance'
    sys.path.insert(0, str(tree))

    # Never send to a service (even loopback or AF_UNIX), Cloud, or the desktop.
    def isolate(event, args):
        if event in {'socket.connect', 'socket.getaddrinfo', 'subprocess.Popen', 'os.system'}:
            raise PermissionError('external effects disabled in Health compatibility probe')

    sys.addaudithook(isolate)
    from storage import mobile_store
    from tests.test_instance_device_registry import ORIGIN, client, login
    from tests.test_mobile_health import heart_manifest, upload_payload
    from tests.test_remote_access_vibe_cloud import _config
    from tests.ui_server_test_helpers import csrf_headers
    from vibe import permissions, ui_server

    assert Path(mobile_store.__file__).resolve().is_relative_to(tree)
    assert mobile_store.mobile_store_path().resolve().is_relative_to(home)
    # Only the external permissions response and the scheduling bus are doubles.
    owner = {'id': 'inst_123', 'name': 'Fixture', 'owner_subject': 'owner', 'owner': 'owner@test.invalid'}
    if phase == 'pair-local-other-email':
        owner['owner'] = 'earlier-address@test.invalid'
        phase = 'pair-local'
    projection = {'instance': {'id': owner['id'], 'name': owner['name'], 'access_mode': 'allowlist'},
                  'access': {'owner': {'email': owner['owner'], 'user_id': owner['owner_subject']}, 'entries': []}}
    permissions.get_current_permissions = lambda *_args, **_kw: SimpleNamespace(source='live', projection=projection)
    mobile_store.publish_mobile_schedule_changed = lambda: None
    mobile = '/api/mobile/device/v1/'
    native = ui_server.app.test_client()
    identity_path = home / 'phone.json'
    if phase in ('v1-owner-email', 'v1-owner-subject'):
        from tests.fixtures.health_owner_v1 import current_identity as original_gate
        cfg = _config()
        cfg.remote_access.vibe_cloud.instance_kind = 'personal'
        cfg.remote_access.vibe_cloud.instance_secret = 'synthetic-test-only'
        cfg.save()
        if phase == 'v1-owner-email':
            del projection['access']['owner']['user_id']
        store = mobile_store.MobileStore()
        identity = original_gate(store)
        assert identity['owner'] == owner['owner'] and 'owner_subject' not in identity
        req, _ = store.create_request('health.connect', identity)
        code = store.issue_pairing(req['id'], identity)
        paired = store.pair(dict(pairing_code=code['pairing_code'], device_name='Synthetic',
                                 platform='ios', app_version='1', metrics=['steps']), identity)
        assert store.authenticate(paired['credential'], identity)['id'] == paired['device_id']
        assert store.show_request(req['id'])['state'] == 'queued'
        return
    if phase in ('clear-enrollment', 'catalog-current', 'catalog-expired', 'audited-enrollment'):
        # Use the release's own Clear setup: signed installation and its main
        # association, one uploaded day, cancelled setup and pending refresh.
        from pytest import MonkeyPatch
        from tests.test_device_health_clear import seed
        from tests.test_device_health_cleanup import pair_health_install

        config = _config()
        with MonkeyPatch.context() as patch:
            pair_health_install(config, patch)
            store, cookie, target = seed(config)
            with store.transaction(read_only=True) as db:
                assert db.execute('SELECT count(*) FROM health_days').fetchone()[0] > 0
                assert db.execute("SELECT count(*) FROM requests WHERE state='queued'").fetchone()[0] == 1
            observed = {'cookie': cookie, 'target': target}
            if phase == 'audited-enrollment':
                from core.handlers import mobile_health
                mobile_health.current_identity(store, retire=False)
                store.read(['steps'], '2026-11-18', '2026-11-18', caller='original-reader')
            if phase.startswith('catalog-'):
                import time
                from core.handlers import mobile_health
                from storage.db import get_cached_sqlite_engine
                from storage.models import remote_device_sessions as sessions
                from tests.test_instance_device_registry import listing
                from vibe import remote_access

                mobile_health.current_identity(store)
                if phase == 'catalog-expired':
                    sid = remote_access.parse_session_identity(config, cookie)['browser_session_id']
                    with get_cached_sqlite_engine().begin() as db:
                        changed = db.execute(sessions.update().where(sessions.c.session_id == sid)
                                             .values(cookie_exp=int(time.time()) - 1))
                        assert changed.rowcount == 1
                    observed['cookie'] = login(config, 'owner', 'owner')
                observed['page'] = listing(client(observed['cookie']))
        # Generated test identity only. Keep it outside the copied instance.
        identity_path.write_text(json.dumps(observed))
        identity_path.chmod(0o600)
        return
    if phase in ('index-reserved', 'index-committed'):
        from pytest import MonkeyPatch
        from sqlalchemy import select
        from storage.db import get_cached_sqlite_engine
        from storage.models import device_health_links
        from tests.test_device_health_cleanup import code_for, pair_health_install, phone as signed_phone

        config = _config()
        with MonkeyPatch.context() as patch:
            pair_health_install(config, patch)
            store = mobile_store.MobileStore()
            _, viewer, device = signed_phone(config, 'old-installation')
            identity, payload = code_for(store, viewer, legacy_initial=True)
            with get_cached_sqlite_engine().connect() as reg:
                assoc = reg.execute(select(device_health_links)).mappings().one()
            mid = assoc['mobile_id']
            if phase == 'index-committed':
                paired = store.pair(payload, identity, reserved_device_id=mid)
                store.upload(store.authenticate(paired['credential'], identity),
                             dict(upload_payload(seq=21, names=['steps']), stream='recent'))
            with store.transaction(read_only=True) as db:
                assert bool(db.execute('SELECT 1 FROM devices WHERE id=?', (mid,)).fetchone()) == (phase == 'index-committed')
        (home/'index-inputs.json').write_text(json.dumps({'viewer':viewer, 'device':device, 'mobile_id':mid}))
        return
    if phase == 'notice-debt':
        from storage.db import get_cached_sqlite_engine
        from storage.importer import ensure_sqlite_state
        from storage.models import agent_sessions, agent_runs

        ensure_sqlite_state()
        store = mobile_store.MobileStore()
        engine = get_cached_sqlite_engine()
        now = datetime.now(timezone.utc).isoformat()
        by_case = {}
        for case in ('owed', 'committed', 'mismatch', 'conflict', 'archived', 'deleted', 'sent',
                     'consumed', 'optout', 'succeeded', 'collected'):
            dest = 'dest-' + case
            with engine.begin() as reg:
                for sid in ([dest, 'other'] if case == 'mismatch' else [] if case == 'deleted' else [dest]):
                    reg.execute(agent_sessions.insert().values(id=sid, agent_backend='fixture', agent_variant='fixture',
                                session_anchor=sid, native_session_id=sid, status='archived' if case == 'archived' else 'active',
                                metadata_json='{}', created_at=now, updated_at=now))
            req, _ = store.create_request('health.connect', dict(id='inst', owner='fixture', name='Fixture'),
                                          callback_session=None if case == 'optout' else dest)
            rid = by_case[case] = req['id']
            with store.transaction() as db:
                run, = db.execute('SELECT callback_run FROM requests WHERE id=?', (rid,)).fetchone()
                db.execute('UPDATE requests SET state=?,callback_state=?,ended_at=? WHERE id=?', (
                    'succeeded' if case == 'succeeded' else 'failed', case if case in ('sent','consumed') else 'pending',
                    '2001-01-01T00:00:00+00:00' if case == 'collected' else now, rid))
            if case in ('committed', 'mismatch', 'conflict'):
                with engine.begin() as reg:
                    reg.execute(agent_runs.insert().values(id=run, run_type='agent_run', source_kind='callback',
                                source_actor='mobile:'+rid, session_id='other' if case=='mismatch' else dest,
                                callback_session_id=dest, status='failed', created_at=now, updated_at=now, metadata_json='{}'))
                    if case == 'conflict':
                        reg.execute(agent_runs.insert().values(id='other-run', run_type='agent_run', source_kind='callback',
                                    source_actor='mobile:'+rid, session_id=dest, created_at=now, updated_at=now,
                                    status='failed', metadata_json='{}'))
        store.cleanup()
        with store.transaction() as db:
            db.execute("UPDATE requests SET state='claimed',ended_at=NULL WHERE id IN (?,?)", (by_case['owed'],by_case['optout']))
            assert not db.execute('SELECT 1 FROM requests WHERE id=?', (by_case['collected'],)).fetchone()
        (home/'notice-inputs.json').write_text(json.dumps({'by_case': by_case, 'now': now}))
        return
    if phase in ('empty-file', 'callback-request', 'cancelled-callback'):
        from storage.importer import ensure_sqlite_state
        ensure_sqlite_state()
        store = mobile_store.MobileStore()
        if phase == 'callback-request':
            store.create_request('health.connect', owner, callback_session='original')
        elif phase == 'cancelled-callback':
            request, _ = store.create_request('health.connect', owner, callback_session='waiting-session')
            store.cancel_request(request['id'])
            (home / 'cancelled-request.json').write_text(json.dumps(request['id']))
        return
    auth_phases = {f'auth-{kind}-{owner_kind}' for kind in ('personal', 'organization')
                   for owner_kind in ('email', 'subject')}
    # The address fixture needs a local enrollment without also introducing a browser session.
    address_local = phase == 'address-local'
    if address_local:
        phase = 'pair-local'
    pending_adoption = phase == 'pair-signed-null-pending'
    if pending_adoption:
        phase = 'pair-signed-null'
    if phase in {'pair', 'pair-local', 'pair-ended', 'pair-signed-null', 'pair-expired-catalog', 'pending-connect'} | auth_phases:
        auth_seed = phase in auth_phases
        if phase in {'pair-local', 'pair-signed-null'} or (auth_seed and phase.endswith('-email')):
            del projection['access']['owner']['user_id']
            owner['owner_subject'] = None
        assert not mobile_store.mobile_store_path().exists()
        config = _config()
        config.remote_access.vibe_cloud.instance_secret = 'synthetic-test-only'
        config.remote_access.vibe_cloud.instance_kind = phase.split('-')[1] if auth_seed else 'personal'
        config.save()
        if address_local:
            from storage.importer import ensure_sqlite_state
            ensure_sqlite_state()
        else:
            signed = client(login(config, 'owner', 'owner', installation='test-iphone'))
        store = mobile_store.MobileStore()
        req, _ = store.create_request('health.connect', owner)
        if phase == 'pending-connect':
            store.issue_pairing(req['id'], owner)
            return
        if phase == 'pair-local':
            from storage import device_health_registry
            code = device_health_registry.issue_pairing(store, req['id'], owner, None)['pairing_code']
        else:
            response = signed.post('/api/mobile/pairings', base_url=ORIGIN, json={'request_id': req['id']},
                                   headers=csrf_headers(signed, ORIGIN))
            assert response.status_code == 200, response.status_code
            code = response.get_json()['pairing_code']
        initial_names = ['steps', 'sleep'] if auth_seed else ['steps']
        pair = native.post(mobile + 'pair', json={'pairing_code': code,
                           'device_name': 'Test iPhone', 'platform': 'ios', 'app_version': '1',
                           'metrics': initial_names, 'installation_id': 'test-iphone'})
        assert pair.status_code == 200, pair.status_code
        phone = pair.get_json()
        headers = {'Authorization': 'Bearer ' + phone['credential']}
        manifest = native.put(mobile + 'manifest', json=heart_manifest(initial_names), headers=headers)
        assert manifest.status_code == 200
        days = health_days(datetime.now(timezone.utc))
        day = days[1] if auth_seed else days[0]
        payload = dated_upload(seq=20, day=day, names=initial_names)
        history = 'health_history' in manifest.get_json()
        if history:
            payload['stream'] = 'recent'
        accepted = native.put(mobile + 'health/days', json=payload, headers=headers)
        assert accepted.status_code == 200 and accepted.get_json()['accepted_seq'] == 20
        if auth_seed:
            from core.mobile_health_contract import METRICS
            store.cancel_request(req['id'])
            expand, _ = store.create_request('health.connect', owner)
            expansion = signed.post('/api/mobile/pairings', base_url=ORIGIN, json={'request_id': expand['id']},
                                    headers=csrf_headers(signed, ORIGIN))
            assert expansion.status_code == 200 and expansion.get_json()['expansion']
            response = native.put(mobile + 'manifest', headers=headers, json=heart_manifest(list(METRICS),
                                  pairing_code=expansion.get_json()['pairing_code'], request_id=expand['id']))
            assert response.status_code == 200
            additions = [metric for metric in METRICS if metric not in initial_names]
            extra = dated_upload(seq=21, day=day, names=additions, empty=True)
            values = {'heart_rate': {'min_bpm': 50, 'average_bpm': 72.5, 'max_bpm': 140},
                      'resting_heart_rate': {'bpm': 55}, 'hrv': {'sdnn_ms': 42.5}}
            for item in extra['items']:
                if item['metric'] in values:
                    item.update(value=values[item['metric']], availability='ok',
                                latest_sample_end_at=f'{day}T07:00:00+08:00')
            if history:
                extra['stream'] = 'recent'
            response = native.put(mobile + 'health/days', headers=headers, json=extra)
            assert response.status_code == 200 and response.get_json()['accepted_seq'] == 21
        if pending_adoption:
            store.read(['steps'], day, day, caller='original-reader')
            store.cancel_request(req['id'])
            expand, _ = store.create_request('health.connect', owner)
            expansion = signed.post('/api/mobile/pairings', base_url=ORIGIN, json={'request_id': expand['id']},
                                    headers=csrf_headers(signed, ORIGIN))
            assert expansion.status_code == 200 and expansion.get_json()['expansion']
            phone['pending'] = expand['id']
        phone.update(request=req['id'], history=history, now=accepted.get_json()['received_at'],
                     days=[day] if auth_seed else days)
        if phase == 'pair-expired-catalog':
            from sqlalchemy import select
            from core.handlers.mobile_health import current_identity
            from storage.db import get_cached_sqlite_engine
            from storage.models import device_health_links as links, remote_device_sessions as sessions
            from tests.test_device_health_cleanup import phone as signed_phone
            current_identity(store)
            _, _, phone['neighbor'] = signed_phone(config, 'another-installation')
            with get_cached_sqlite_engine().begin() as reg:
                assoc = reg.execute(select(links).where(links.c.mobile_id == phone['device_id'])).mappings().one()
                phone['viewer'] = [assoc['binding'], assoc['subject'], True, assoc['issuer_sid']]
                phone['installation'] = assoc['device_id']
                assert reg.execute(sessions.update().where(sessions.c.session_id == assoc['issuer_sid'])
                                   .values(expires_at=1, cookie_exp=1)).rowcount == 1
        if phase == 'pair-ended':
            from sqlalchemy import select
            from storage.db import get_cached_sqlite_engine
            from storage.models import device_health_links
            from tests.test_instance_device_registry import sign_out
            with get_cached_sqlite_engine().connect() as reg:
                device = reg.scalar(select(device_health_links.c.device_id).where(device_health_links.c.mobile_id == phone['device_id']))
            assert sign_out(signed, device + '/sign-out').status_code == 200
        identity_path.write_text(json.dumps(phone))
        identity_path.chmod(0o600)
        return

    assert phase in {'resume-control','resume-tagged-off','legacy-read','channel-read'} and mobile_store.mobile_store_path().is_file()
    from core import device_channel_release
    from core.handlers.mobile_health import current_identity
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from sqlalchemy import select
    from storage.models import device_health_links

    if phase == 'channel-read':
        assert device_channel_release.SHIPS_V1 is True
    elif phase == 'resume-tagged-off':
        assert device_channel_release.SHIPS_V1 is False
    phone = json.loads(identity_path.read_text())
    first, second, _ = phone['days']
    mobile_store._now = lambda: phone['now']  # identical receipt clock on both copies
    headers = {'Authorization': 'Bearer ' + phone['credential']}
    ensure_sqlite_state()
    with get_cached_sqlite_engine().connect() as db:
        association = db.execute(select(device_health_links).where(
            device_health_links.c.mobile_id == phone['device_id'])).mappings().one()
        assert association['subject'] == 'owner' and association['linked_at'] and not association['cleanup_pending']
    if phase in {'legacy-read','channel-read'}:
        def audits(db):
            return [tuple(r) for r in db.execute("SELECT at,caller,session_id,metrics,from_day,to_day,device_id,grouping "
                "FROM accesses WHERE operation='health.read' ORDER BY id")]
        if phase == 'legacy-read':
            # Inspect the released bytes without invoking a private writer.
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect(mobile_store.mobile_store_path().as_uri() + '?mode=ro', uri=True)) as db:
                before = audits(db)
            store = mobile_store.MobileStore(existing_only=True)
            from vibe import cli, cli_mobile
            result = cli_mobile.execute(cli.build_parser().parse_args(['mobile','health','read','--metric','steps',
                    '--from',first,'--to',second,'--max-age','1h']))
            assert result.pop('kind') == 'mobile_health'
        else:
            from core.handlers import devices
            from storage.device_cutover import open_paired_source
            from storage.device_legacy_health import prepared_health_index

            # Startup was performed by the test-owned service on this copy;
            # this reader keeps its blanket subprocess and network refusals.
            with devices._preflight_read() as reg:
                source = open_paired_source(reg)
            store = source.mobile_store()
            with store.transaction(read_only=True) as db:
                before = audits(db)
            assert store.active_device()['id'] == phone['device_id']
            with prepared_health_index(source) as index, devices._live_transaction() as (reg, who, _, _):
                assert who.subject == owner['owner_subject']
                assert index(reg, who)
            result = devices.health_read(devices.invocation(),['steps'],start=first,end=second,max_age=3600)
        with store.transaction(read_only=True) as db:
            after = audits(db)
        assert after[:-1] == before and len(after) == len(before)+1
        assert result['metrics']['steps']['items'][0]['value']['count'] == 987654321
        (home / 'observed.json').write_text(json.dumps([result,after[-1]]))
        return
    issued = native.post(mobile + 'binding-ticket', json={}, headers=headers)
    assert issued.status_code == 200 and issued.get_json()['health_binding_ticket']
    manifest = native.put(mobile + 'manifest', headers=headers, json=heart_manifest(['steps']))
    assert manifest.status_code == 200
    data = manifest.get_json()
    assert 'grant_id' not in data and data['confirmed_metrics'] == ['steps']
    assert data['health_history']['from'] == (first if phone['history'] else None)
    claim = native.post(mobile + 'requests/claim', headers=headers, json={'wait_seconds': 0, 'max': 1})
    assert claim.status_code == 200
    request, = claim.get_json()['requests']
    assert request['id'] == phone['request']
    payload = dated_upload(seq=21, day=second, names=('steps',))
    payload['items'][0]['value'] = {'count': 42}
    ack = native.put(mobile + 'health/days', headers=headers, json=payload)
    assert ack.status_code == 200 and ack.get_json()['accepted_seq'] == 21
    receipt = native.post(mobile + f"requests/{request['id']}/result", headers=headers,
                          json={'claim_token': request['claim_token'], 'outcome': 'succeeded',
                                'result': {'metrics': {'steps': 'ok'}}})
    assert receipt.status_code == 200 and receipt.get_json()['state'] == 'succeeded'
    store = mobile_store.MobileStore(existing_only=True)
    assert current_identity(store)['owner_subject'] == 'owner'
    read = store.read(['steps'], first, second, caller='compatibility-test')
    assert [day['value']['count'] for day in read['metrics']['steps']['items']] == [987654321, 42]
    withdrawn = native.delete(mobile + 'health', headers=headers)
    assert withdrawn.status_code == 200 and not store.status()['connected']
    retry = native.put(mobile + 'health/days', headers=headers, json=payload)
    assert retry.status_code == 403 and retry.get_json()['code'] == 'device_revoked'
    with store.transaction(read_only=True) as private:
        assert not private.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'channel_*'").fetchone()
        assert private.execute('SELECT count(*) FROM health_days').fetchone()[0] == 2
    (home / 'observed.json').write_text(json.dumps([data, ack.get_json(), receipt.get_json(), read,
                                                   withdrawn.get_json(), retry.get_json()]))


if __name__ == '__main__':
    main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), sys.argv[3])
