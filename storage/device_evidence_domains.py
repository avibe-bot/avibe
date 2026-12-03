"""The closed historical questions answered by device evidence format 1.

Each cursor runs to exhaustion. LEFT JOIN/EXISTS store a proved negative for a
covered key; a missing key in a keyed section is *not* that negative. No query
selects messages, Health day data, request bodies or ticket contents.
"""
from __future__ import annotations

from dataclasses import dataclass


VERSION = 1
OPS = 'device_sealed_system_schedule_operations'
ATTEMPTS = 'device_sealed_system_schedule_attempts'
INSTALL = "s.identity_source='installation' AND s.kind='iphone_app'"


@dataclass(frozen=True)
class Section:
    name: str
    columns: str
    index: str
    query: str
    # For cross-store questions, enumerate parameters directly on the pinned
    # private snapshot. Never interpolate a private value into SQL.
    keys: str | None = None


PRIVATE = (
    Section('devices', 'id,instance_id,credential_hash,revoked_at,created_at', 'instance_id,created_at DESC,id',
            'SELECT id,instance_id,credential_hash,revoked_at,created_at FROM device_private_devices'),
    Section('pairings', 'code_hash', 'code_hash', 'SELECT code_hash FROM device_private_pairings'),
    Section('requests', 'id,state,callback_run,callback_session,callback_state', 'id',
            'SELECT id,state,callback_run,callback_session,callback_state FROM device_private_requests'),
)

# Include a row-local veto for every visible SELECT-* field not exported.
# The marker denotes that rule in the versioned domain; its SQL is specialized
# once from cursor.description on the actual source snapshot.
READABLE = '/* whole-row readability */ 1'
LINK_FIELDS = {'operation_id','registry_binding','registry_subject','registry_device','registry_activity_id','schedule_probe_binding'}
HEALTH_FIELDS = {'mobile_id','binding','subject','device_id','linked_at','cleanup_pending','code_hash'}


def readability(spec, db):
    if READABLE not in spec.query:
        return '1'
    table,alias,fields = (('device_schedule_links','l',LINK_FIELDS) if spec.name=='schedule' else
                          ('device_health_links','h',HEALTH_FIELDS))
    columns = db.execute(f'SELECT * FROM {table} LIMIT 0').description
    checks = []
    for col,*_ in columns:
        if col not in fields:
            ident = alias+'."'+col.replace('"','""')+'"'
            checks.append(f"(CASE typeof({ident}) WHEN 'text' THEN device_utf8(CAST({ident} AS BLOB)) ELSE 1 END)")
    # Balanced expression depth, including on wide compatible tables.
    while len(checks)>1:
        checks = ['('+ ' AND '.join(checks[i:i+2])+')' for i in range(0,len(checks),2)]
    return checks[0] if checks else '1'
RUN_FIELDS = 'id,run_type,source_kind,source_actor,session_id'
RUN_LOOKUP = f"SELECT {RUN_FIELDS} FROM agent_runs WHERE id=? OR (source_kind='callback' AND source_actor=?)"

MAIN = (
    Section('schedule', 'op,alias,installed,operation_id,registry_binding,registry_subject,registry_device,'
            'registry_activity_id,schedule_probe_binding,readable', 'op', f'''
        SELECT o.operation_id,o.bound_device_id,EXISTS(SELECT 1 FROM remote_device_sessions s WHERE {INSTALL}
            AND s.binding=l.registry_binding AND s.subject=l.registry_subject AND s.device_id=l.registry_device
            AND s.schedule_alias=o.bound_device_id),l.operation_id,l.registry_binding,l.registry_subject,
            l.registry_device,l.registry_activity_id,l.schedule_probe_binding,{READABLE}
        FROM {OPS} o LEFT JOIN device_schedule_links l ON l.operation_id=o.operation_id'''),
    Section('schedule_notice', 'request_id,operation_id,session_id,kind,destination,status', 'request_id', f'''
        SELECT a.request_id,o.operation_id,o.session_id,o.kind,s.id,s.status FROM {ATTEMPTS} a
        LEFT JOIN {OPS} o USING(operation_id) LEFT JOIN agent_sessions s ON s.id=o.session_id'''),
    Section('health', 'mid,mobile_id,binding,subject,device_id,linked_at,cleanup_pending,code_hash,'
            'readable,installed,disconnected', 'mid', f'''
        SELECT k.mid,h.mobile_id,h.binding,h.subject,h.device_id,h.linked_at,h.cleanup_pending,h.code_hash,
            {READABLE},EXISTS(SELECT 1 FROM remote_device_sessions s WHERE {INSTALL} AND s.binding=h.binding
            AND s.subject=h.subject AND s.device_id=h.device_id),
            EXISTS(SELECT 1 FROM state_meta WHERE key='device.health.disconnect.'||k.mid)
        FROM (SELECT ? AS mid) k LEFT JOIN device_health_links h ON h.mobile_id=k.mid''',
            'SELECT id FROM device_private_devices'),
    Section('health_notice', 'request_id,callback_run,callback_session,destination,status', 'request_id', '''
        SELECT k.rid,k.run,k.sid,s.id,s.status FROM (SELECT ? AS rid,? AS run,? AS sid) k
        LEFT JOIN agent_sessions s ON s.id=k.sid''', 'SELECT id,callback_run,callback_session FROM device_private_requests'),
    Section('callback_runs', 'request_id,' + RUN_FIELDS, 'request_id', '''
        SELECT ?,id,run_type,source_kind,source_actor,session_id FROM agent_runs WHERE id=?
        OR (source_kind='callback' AND source_actor='mobile:'||?)''',
            'SELECT id,callback_run,id FROM device_private_requests WHERE callback_session IS NOT NULL'),
)
