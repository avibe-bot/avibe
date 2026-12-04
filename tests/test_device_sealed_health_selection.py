"""The same account may leave days for two instances in one private file."""
from datetime import datetime, timezone
import json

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
