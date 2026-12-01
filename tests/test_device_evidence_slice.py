"""Pin the questions (including vetoes), not merely the names of the copied columns."""
from contextlib import closing
import sqlite3

import pytest

from storage import device_evidence_domains as fmt
from tests.fixtures import device_evidence_oracle as full


@pytest.fixture
def sources():
    with closing(sqlite3.connect(':memory:')) as main, closing(sqlite3.connect(':memory:')) as private:
        main.row_factory = private.row_factory = sqlite3.Row
        main.executescript('''
            CREATE TABLE device_sealed_system_schedule_operations(operation_id, bound_device_id, session_id, kind);
            INSERT INTO device_sealed_system_schedule_operations VALUES ('op','alias','schedule-session','alarm');
            CREATE TABLE device_sealed_system_schedule_attempts(request_id,operation_id);
            INSERT INTO device_sealed_system_schedule_attempts VALUES ('attempt','op');
            CREATE TABLE device_schedule_links(operation_id,registry_binding,registry_subject,registry_device,
                registry_activity_id,schedule_probe_binding);
            INSERT INTO device_schedule_links VALUES ('op','binding','subject','phone',5,NULL);
            CREATE TABLE device_health_links(mobile_id,binding,subject,device_id,linked_at,cleanup_pending,code_hash,
                ticket_hash,ticket_binding,issued_at,expires_at,issuer_sid,code_expires_at);
            INSERT INTO device_health_links VALUES ('a','binding','subject','phone','now',0,'hash',
                CAST(x'ff' AS TEXT),NULL,NULL,NULL,NULL,NULL);
            CREATE TABLE remote_device_sessions(binding,subject,device_id,identity_source,kind,schedule_alias);
            INSERT INTO remote_device_sessions VALUES ('binding','subject','phone','installation','iphone_app','other');
            CREATE TABLE state_meta(key);
            CREATE TABLE agent_sessions(id,status);
            INSERT INTO agent_sessions VALUES ('health-session','archived'),('schedule-session','active');
            CREATE TABLE agent_runs(id,run_type,source_kind,source_actor,session_id);
            INSERT INTO agent_runs VALUES ('id-only','wrong','agent',NULL,NULL),
                ('actor-only','agent_run','callback','mobile:two','health-session'),
                ('both','agent_run','callback','mobile:one','health-session'),('unrelated',NULL,NULL,NULL,NULL);
        ''')
        private.executescript('''
            CREATE TABLE device_private_devices(id,instance_id,credential_hash,revoked_at,created_at);
            INSERT INTO device_private_devices VALUES ('b','i',x'ff',NULL,2),('a','i',1.5,NULL,2),
                ('r','i',0,1,3),('z','other',NULL,NULL,9);
            CREATE TABLE device_private_pairings(code_hash);
            CREATE TABLE device_private_requests(id,state,callback_run,callback_session,callback_state);
            INSERT INTO device_private_requests VALUES ('no-callback','claimed',NULL,NULL,NULL),
                ('two','expired','id-only','health-session','pending'),('one','expired','both','health-session','sent');
        ''')
        yield main, private


def test_domain_answers_against_released_queries(sources):
    main, private = sources
    def utf8(raw):
        try:
            return raw is None or isinstance(raw.decode(), str)
        except UnicodeDecodeError:
            return False
    main.create_function('device_utf8', 1, utf8)
    def section(spec):
        keys = private.execute(spec.keys) if spec.keys else [()]
        sql = spec.query.replace(fmt.READABLE,fmt.readability(spec,main))
        return [tuple(row) for key in keys for row in main.execute(sql, tuple(key))]
    schedule, notice, health, destinations, runs = map(section, fmt.MAIN)
    link, installed = full.schedule(main, {'operation_id': 'op', 'bound_device_id': 'alias'})
    assert schedule == [('op', 'alias', installed, *link.values(),1)] and not installed
    assert notice == [('attempt','op','schedule-session','alarm','schedule-session',*full.destination(main,'schedule-session'))]
    assert ('two','id-only','health-session','health-session',*full.destination(main,'health-session')) in destinations
    assert ('no-callback',None,None,None,None) in destinations
    assert {row[0] for row in private.execute(fmt.PRIVATE[2].query)} == {'one','two','no-callback'}
    assert tuple(full.enrollment(private,'i')) == ('a',1.5)
    with pytest.raises(sqlite3.OperationalError):
        full.association(main,'a')  # malformed unused ticket must not become a positive adoption
    assert next(row for row in health if row[0]=='a')[-3:] == (0,1,0)
    for rid, run, count in [('two','id-only',2),('one','both',1)]:
        rows = {row[1:] for row in runs if row[0]==rid}
        assert len(rows) == count and rows == set(map(tuple, full.runs(main,rid,run)))
    assert len(runs) == 3


def test_finished_sections_must_match_typed_source_stream(sources):
    from storage import device_evidence_slice as image
    main, private = sources
    main.execute('BEGIN')
    private.execute('BEGIN')
    private.execute("INSERT INTO device_private_devices VALUES ('bad','i',CAST(x'ff' AS TEXT),NULL,1)")
    with closing(sqlite3.connect(':memory:')) as out:
        sections = image.extract('private', main, private, out)
        assert out.execute("SELECT typeof(credential_hash),hex(credential_hash) FROM devices WHERE id='bad'").fetchone() == ('text','FF')
        assert out.execute("SELECT typeof(credential_hash),hex(credential_hash) FROM devices WHERE id='b'").fetchone() == ('blob','FF')
        for mutation in ("UPDATE devices SET credential_hash=x'ff' WHERE id='bad'",
                         "DELETE FROM requests WHERE id='no-callback'", 'DROP TABLE pairings'):
            out.execute('SAVEPOINT damage')
            out.execute(mutation)
            with pytest.raises(ValueError):
                image.verify(out, 'private', sections)
            out.execute('ROLLBACK TO damage')
            out.execute('RELEASE damage')
        with pytest.raises(ValueError):
            image.verify(out, 'main', sections)


def test_negative_answers_require_covered_keys(sources):
    from storage import device_evidence_slice as image, device_evidence_read as read
    main,private = sources
    main.execute('BEGIN')
    private.execute('BEGIN')
    main.execute("INSERT INTO state_meta VALUES ('device.health.disconnect.b')")
    main.execute("INSERT INTO device_health_links(mobile_id,binding,subject,device_id) VALUES ('b','binding','subject','phone')")
    private.execute("INSERT INTO device_private_pairings VALUES ('code')")
    with closing(sqlite3.connect(':memory:')) as out, closing(sqlite3.connect(':memory:')) as phones:
        out.row_factory = phones.row_factory = sqlite3.Row
        image.extract('main',main,private,out)
        image.extract('private',main,private,phones)
        for instance in ('i','other','unknown','I'):
            old,new = full.enrollment(private,instance), read.enrollment(phones,instance)
            assert (tuple(old) if old else None) == (tuple(new) if new else None)
        assert read.pairing(phones,'code') and not read.pairing(phones,'Code')
        historical,installed,disconnected = read.association(out,'b')
        assert historical['mobile_id']=='b' and installed and disconnected
        assert read.association(out,'r') == (None,False,False)
        assert read.schedule(out,{'operation_id':'op','bound_device_id':'alias'})[1] is False
        assert read.destination(out,'alarm','attempt','schedule-session') == ('active',)
        assert read.destination(out,'health','two','health-session') == ('archived',)
        assert read.prior_notice(phones,'health','missing') is None  # all private requests were covered
        for func,args in [(read.association,('not-an-enrollment',)),(read.runs,('two','both')),
                          (read.runs,('no-callback',None)),(read.destination,('health','two','other')),
                          (read.prior_notice,('alarm','unknown')),(read.prior_notice,('unknown','attempt')),
                          (read.schedule,({'operation_id':'op','bound_device_id':'wrong'},))]:
            with pytest.raises(ValueError, match='outside device evidence domain'):
                func(out,*args)


@pytest.mark.parametrize('dropped', ['veto','last'])
def test_truncated_writer_cannot_certify_its_own_output(sources,dropped):
    from storage import device_evidence_slice as image
    main, private = sources
    main.execute('BEGIN')
    private.execute('BEGIN')
    class InterruptedOutput(sqlite3.Connection):
        def execute(self,sql,params=()):
            if (sql.startswith('INSERT INTO callback_runs') and dropped=='veto' and params[1]==b'actor-only' or
                    sql.startswith('INSERT INTO requests') and dropped=='last' and params[0]==b'one'):
                return None  # source cursor continues, but this output write went missing
            return super().execute(sql,params)
    with closing(sqlite3.connect(':memory:',factory=InterruptedOutput)) as db, pytest.raises(ValueError):
        image.extract('private' if dropped=='last' else 'main',main,private,db)
