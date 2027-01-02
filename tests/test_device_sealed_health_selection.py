"""The same account may leave days for two instances in one private file."""
from datetime import datetime, timezone
import json

import pytest

from tests.test_pairing_recovery import pairing_host  # noqa: F401

from storage.device_health_selection import Selection
from tests.test_device_cutover import released_empty_file, sealed_source, service  # noqa: F401 (fixture dependencies)


def test_scope_before_ranking_keeps_local_runner_up_and_excludes_foreign_only_days(sealed_source):
    # Deliberately separate from the genuine tagged adoption fixture: here we
    # control the candidates and their ordering, not the provenance of a grant.
    from core.handlers import devices

    with devices._preflight_read() as reg:
        select = Selection(sealed_source, 'this-instance', 'live', subject='same-account').for_history(
            reg, 'same-account', 'same@example.invalid')
    stamp = datetime.now(timezone.utc).isoformat()
    with sealed_source.mobile_store().transaction() as db:
        for mid, instance, ended in [('live','this-instance',None), ('ended','this-instance',stamp),
                                     ('other','other-instance',None)]:
            db.execute('INSERT INTO devices(id,credential_hash,instance_id,owner,owner_subject,name,app_version,metrics,'
                       'created_at,last_seen,revoked_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                       (mid,mid,instance,'same@example.invalid','same-account',mid,'1','["steps"]',stamp,stamp,ended))
        def day(mid, number, count, receipt):
            item = {'availability':'empty' if count is None else 'ok','value':count}
            db.execute('INSERT INTO health_days VALUES(?,?,?,?,?)',
                       (mid,'steps',f'2026-11-{number:02}',json.dumps(item),receipt))
        day('live', 17, None, '2026-11-18T12:00:00Z')
        day('ended',17, 23, '2026-11-18T10:00:00Z')
        day('other',17, 99, '2026-11-18T13:00:00Z')  # would win a global ranking
        day('other',18, 77, '2026-11-18T13:00:00Z')  # no row for this instance
        rows, _ = select.snapshot(db,select.device(db),'steps','2026-11-17','2026-11-18',None)
        assert {k: json.loads(raw)['value'] for k,(raw,_) in rows.items()} == {'2026-11-17':23}


@pytest.mark.parametrize('previous', ['same', 'other', None])
def test_legacy_fallback_requires_the_same_account_after_rebinding(pairing_host, prepare_moved_device, monkeypatch, previous):
    """An unchanged instance and recycled email do not prove who owned the ended phone."""
    from types import SimpleNamespace
    from config.v2_config import V2Config
    from core.handlers import devices
    from vibe import permissions, remote_access

    config = V2Config.load()
    source = prepare_moved_device('empty-file', configure=lambda: config)
    assert remote_access.pair('key_A', 'https://backend.test')['ok']
    before = remote_access.device_binding(V2Config.load())
    instance = 'inst_A'
    current = previous

    def issuer(cfg):
        assert cfg.remote_access.vibe_cloud.instance_id == instance
        return SimpleNamespace(source='live', projection={'instance': {'id': instance}, 'access': {
            'owner': {'user_id': current, 'email': 'shared@example.invalid'}}})

    monkeypatch.setattr(permissions, '_get_current_permissions', issuer)
    if previous:
        devices._live_observation()
    stamp = datetime.now(timezone.utc).isoformat()
    store = source.mobile_store()
    with store.transaction() as db:
        for number, email, subject in [(1, 'shared@example.invalid', None), (2, '', None), (3, '', 'same')]:
            mid = f'old-{number}'
            db.execute('INSERT INTO devices(id,credential_hash,instance_id,owner,owner_subject,name,app_version,metrics,'
                       'created_at,last_seen,revoked_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                       (mid, mid, instance, email, subject, mid, '1', '["steps"]', stamp, stamp, stamp))
            db.execute('INSERT INTO health_days VALUES(?,?,?,?,?)',
                       (mid,'steps',f'2026-11-0{number}',json.dumps({'availability':'ok','value':number}),stamp))
    current = 'same'  # Transfer followed by a fresh key for the existing instance.
    assert remote_access.pair('replacement', 'https://backend.test')['ok']
    assert remote_access.device_binding(V2Config.load()) != before
    with devices._live_transaction() as (reg, owner, *_):
        selection = Selection(source, owner.instance, 'live', subject=owner.subject).for_history(
            reg, owner.subject, owner.email)
    with store.transaction(read_only=True) as db:
        rows, _ = selection.snapshot(db, None, 'steps', '2026-11-01', '2026-11-03', None)
        expected = {1, 2, 3} if previous == 'same' else {3}
        assert {json.loads(raw)['value'] for raw, _ in rows.values()} == expected
        assert db.execute('SELECT count(*) FROM health_days').fetchone()[0] == 3
