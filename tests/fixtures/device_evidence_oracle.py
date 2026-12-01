"""Full-source historical queries, independent of the projection/extraction SQL."""
from storage import device_legacy_schedule_evidence as values


def schedule(db, op):
    raw = next(values.raw_rows(db, 'SELECT * FROM device_schedule_links WHERE operation_id=?', (op['operation_id'],)), None)
    if raw is None:
        return None, False
    link = values.decoded(raw)
    params = (link['registry_binding'], link['registry_subject'], link['registry_device'], op['bound_device_id'])
    found = db.execute("SELECT 1 FROM remote_device_sessions WHERE binding=? AND subject=? AND device_id=? "
                       "AND identity_source='installation' AND kind='iphone_app' AND schedule_alias=?", params).fetchone()
    return link, bool(found)


def enrollment(db, instance):
    return db.execute('SELECT id,credential_hash FROM device_private_devices WHERE instance_id=? AND revoked_at IS NULL '
                      'ORDER BY created_at DESC,id LIMIT 1', (instance,)).fetchone()


def association(db, mid):
    row = db.execute('SELECT * FROM device_health_links WHERE mobile_id=?', (mid,)).fetchone()
    if row is None:
        return None, False, False
    scope = (row['binding'], row['subject'], row['device_id'])
    found = db.execute("SELECT 1 FROM remote_device_sessions WHERE binding=? AND subject=? AND device_id=? "
                       "AND identity_source='installation' AND kind='iphone_app'", scope).fetchone()
    left = db.execute('SELECT 1 FROM state_meta WHERE key=?', ('device.health.disconnect.'+mid,)).fetchone()
    return row, bool(found), bool(left)


def runs(db, request, run):
    return db.execute("SELECT id,run_type,source_kind,source_actor,session_id FROM agent_runs "
                      "WHERE id=? OR (source_kind='callback' AND source_actor=?) LIMIT 2", (run, 'mobile:'+request)).fetchall()


def destination(db, session):
    return db.execute('SELECT status FROM agent_sessions WHERE id=?', (session,)).fetchone()
