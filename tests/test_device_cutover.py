"""Two independent storage commits, not a feature switch or a downgrade test hook."""
from contextlib import closing, ExitStack
import json
import shutil
import sqlite3

import pytest

from config import paths
from storage import device_cutover as cut
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.mobile_store import MobileStore, mobile_store_path
from storage.device_cutover_admission import CutoverUILease, _completed_handoff
from tests.fixtures.cutover_admission import admitted, seal_main
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401 -- real installed preparation
from vibe import runtime


@pytest.fixture
def service(precut_registry, tmp_path, monkeypatch):
    # These unit cases drive the original two seals; they do not run a newer
    # application on the held parent. Keep the original cut and its model.
    from tests.fixtures.registry_positions import install_parent_writer
    install_parent_writer(monkeypatch, tmp_path, through_cut=True)
    ensure_sqlite_state()
    with ExitStack() as lifetime:
        lifetime.callback(runtime.release_service_instance_lock)
        gate = lifetime.enter_context(CutoverUILease())
        lifetime.enter_context(admitted(gate))
        yield lifetime


def main_seal():
    guard = _completed_handoff.get()
    if guard is None:
        cut.seal_schedule(None, guard=guard)
    else:
        seal_main(guard)


def verified():
    return cut.verify_sealed_source(guard=_completed_handoff.get())


@pytest.fixture
def released_empty_file(tagged_device_seed, tmp_path):
    """Introduce a real released private file at the point this case specifies."""
    def introduce(*, fill_zero=False, phase='empty-file'):
        assert phase in ('empty-file', 'callback-request')
        source = tagged_device_seed(phase) / 'state/mobile/mobile.sqlite3'
        dest = mobile_store_path()
        assert dest.resolve().is_relative_to(tmp_path.resolve())
        assert not any(source.with_name(source.name + suffix).exists() for suffix in ('-wal', '-shm', '-journal'))
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if fill_zero:
            assert dest.is_file() and dest.stat().st_size == 0
        with source.open('rb') as src, dest.open('r+b' if fill_zero else 'xb') as dst:
            shutil.copyfileobj(src, dst)
        dest.chmod(0o600)
        assert not dest.samefile(source)
        return dest
    return introduce


@pytest.fixture
def sealed_source(service, released_empty_file):
    """Real seals over an isolated home for the subsequent classification contract."""
    released_empty_file()
    main_seal()
    return verified()


def test_pair_requests_maintenance_only_after_durable_transition(service, monkeypatch):
    observed = []

    def request():
        with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri() + '?mode=ro', uri=True)) as db:
            observed.append(cut._phase(db)['phase'])

    monkeypatch.setattr(cut, 'request_backup_pass', request)
    main_seal()
    assert observed == []
    first = verified()
    assert observed == ['paired']
    assert verified() == first and observed == ['paired']


def test_postseal_baseline_and_channel_writer(sealed_source):
    from storage import device_request_store as queue
    from tests.test_mobile_health import pair_device, upload_payload, device_for
    s = sealed_source
    dest = s.mobile_store()
    paired, _ = pair_device(dest, names=['steps'])
    device = device_for(dest, paired)
    assert dest.upload(device, upload_payload(seq=11, names=('steps',)))['accepted_seq'] == 11
    assert queue.install(dest)
    with closing(sqlite3.connect(s.baseline / 'private.sqlite3')) as db:
        assert db.execute('SELECT count(*) FROM devices').fetchone() == (0,)
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='device_private_health_days'").fetchone()
    with dest.transaction() as db:
        assert db.execute('SELECT device_seq FROM devices').fetchone()[0] == 11
    assert verified() == s
    manifest = s.baseline/'manifest'
    manifest.write_bytes(manifest.read_bytes()+b' ')  # valid format, different anchored bytes
    with pytest.raises(cut.CutoverNotReady):
        verified()


@pytest.mark.parametrize('private_state', ['missing', 'foreign'])
def test_completed_main_does_not_read_or_recreate_unavailable_private(sealed_source, private_state):
    from storage import migrations

    source = sealed_source
    old = source.private
    old.rename(old.with_suffix('.original'))  # Keep the original inode allocated.
    if private_state == 'foreign':
        with closing(sqlite3.connect(old)) as foreign:
            foreign.execute('CREATE TABLE unrelated(value)')
        old.chmod(0o600)
    sidecar = old.with_name(old.name + '-wal')
    sidecar.write_bytes(b'foreign sidecar, not for recovery')
    before = old.read_bytes() if old.exists() else None
    with closing(sqlite3.connect(source.main)) as db:
        db.execute('BEGIN')
        assert cut.require_completed_main(db) is None
        with pytest.raises(cut.CutoverNotReady):
            cut.open_paired_source(db)
    with closing(sqlite3.connect(source.main.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        assert cut._phase(db)['phase'] == 'paired'
    from core import device_channel_release
    if device_channel_release.SHIPS_V1:
        decision = migrations.preflight_database(source.main, read_only=True)
        assert decision.compatibility_epoch == 4 and decision.backup_revisions is None
    else:
        # Format recognition is useful for offline diagnostics. It cannot let
        # an OFF application run against sealed schedule tables.
        with pytest.raises(migrations.IncompatibleDatabaseRevisionError, match='unsupported compatibility_epoch'):
            migrations.preflight_database(source.main, read_only=True)
        assert not migrations.background_tables_ready(source.main)
    assert (old.read_bytes() if old.exists() else None) == before
    assert sidecar.read_bytes() == b'foreign sidecar, not for recovery'


def test_later_epoch_keeps_sealed_table_names_without_granting_a_reader(fresh_paired_home):
    from storage import compatibility, migrations
    from storage.device_migration_target import cut_epoch, device_boundary

    path = paths.get_sqlite_state_path()
    assert path.is_relative_to(fresh_paired_home)
    graph = migrations._script_directory(migrations.alembic_config(path))
    first = cut_epoch(device_boundary(graph))
    with closing(sqlite3.connect(path)) as db:
        db.execute('BEGIN')
        assert compatibility.read_compatibility_epoch(db) == first
        assert db.execute('SELECT version_num FROM alembic_version').fetchall() == [(graph.get_current_head(),)]
        tables = migrations._table_names(db)
        assert all(cut.PREFIX + name in tables and name not in tables for name in cut.MAIN_TABLES)
        # The archive bridge already reads the epoch after the device cut.
        later = max(compatibility.supported_reader_epochs()) + 1
        assert later > first
        db.execute('UPDATE state_meta SET value_json=? WHERE key=?', (str(later), compatibility.COMPATIBILITY_EPOCH_KEY))
        assert migrations._compatible_schema_problem(db, script=graph) is None
        assert migrations._head_schema_ready(db, migrations._table_names(db))
        with pytest.raises(compatibility.CompatibilityEpochError, match='unsupported compatibility_epoch'):
            compatibility.require_supported_compatibility_epoch(later)
        db.rollback()


def test_empty_pair_main_read_failure_is_not_private_loss(service):
    main_seal()
    source = verified()
    assert source.private is None
    with closing(sqlite3.connect(source.main)) as db:
        db.execute('BEGIN')
        assert cut.completed_start_private_available(db) is True
        def authorize(action, table, *_):
            return (sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table == 'device_health_links'
                    else sqlite3.SQLITE_OK)
        db.set_authorizer(authorize)
        with pytest.raises(cut.CutoverNotReady):
            cut.completed_start_private_available(db)
        db.set_authorizer(None)
    lazy = source.mobile_store(create=True).path
    lazy.rename(lazy.with_suffix('.original'))
    with closing(sqlite3.connect(source.main)) as db:
        db.execute('BEGIN')
        assert cut.completed_start_private_available(db) is False
        assert not lazy.exists()


@pytest.mark.parametrize('damage', ['wrong-stamp', 'view-not-table', 'bad-receipt-digest'])
def test_no_completed_main_on_damaged_registry(sealed_source, damage):
    with closing(sqlite3.connect(sealed_source.main)) as db:
        db.execute('BEGIN')
        if damage == 'wrong-stamp':
            db.execute("UPDATE alembic_version SET version_num='not-installed'")
        elif damage == 'view-not-table':
            name = cut.PREFIX + cut.MAIN_TABLES[0]
            db.execute(f'ALTER TABLE {name} RENAME TO retained')
            db.execute(f'CREATE VIEW {name} AS SELECT * FROM retained')
        else:
            record = cut._phase(db)
            cut._record(db, {**record, 'manifest': 'not a digest'})
        with pytest.raises(cut.CutoverNotReady):
            cut.require_completed_main(db)


@pytest.mark.parametrize('remaining', ['directory-gone', 'neither', 'original', 'orphan', 'link', 'baseline-damaged'])
def test_original_generation_absence_requires_positive_evidence(sealed_source, remaining):
    s = sealed_source
    old = s.private
    if remaining == 'directory-gone':
        old.parent.rename(old.parent.with_name('retained-mobile'))
    elif remaining == 'baseline-damaged':
        (s.baseline / 'main.sqlite3').write_bytes(b'not the sealed image')
    else:
        s.baseline.rename(s.baseline.with_suffix('.retained'))
        if remaining != 'original':
            old.rename(old.with_suffix('.retained'))
        if remaining == 'orphan':
            old.with_name(old.name + '-journal').write_bytes(b'retain')
        elif remaining == 'link':
            old.symlink_to(old.with_suffix('.missing'))
    with closing(sqlite3.connect(s.main)) as db:
        db.execute('BEGIN')
        assert cut.require_completed_main(db) is None
        if remaining in ('directory-gone', 'neither'):
            assert cut.completed_start_private_available(db) is False
            assert not old.exists() and not s.baseline.exists()
        else:
            with pytest.raises(cut.CutoverNotReady):
                cut.completed_start_private_available(db)
        if remaining != 'baseline-damaged':  # paired lookup uses the bounded manifest, not a full hash scan
            with pytest.raises(cut.CutoverNotReady):
                cut.open_paired_source(db)


def test_unanchored_or_obsolete_publication_is_not_adopted(sealed_source):
    s = sealed_source
    with closing(sqlite3.connect(s.main)) as db:
        record = cut._phase(db)
        record['phase'] = 'sealed'
        del record['manifest']  # internally consistent image, no trusted extraction receipt
        cut._record(db, record)
        db.commit()
        with pytest.raises(cut.CutoverNotReady):
            verified()
        assert cut._phase(db) == record
        record['phase'] = 'paired'
        import hashlib
        old = json.dumps({'cut':s.cut,'files':{name:cut._digest(s.baseline/name) for name in ('main.sqlite3','private.sqlite3')}}).encode()
        (s.baseline/'manifest').write_bytes(old)
        record['manifest'] = hashlib.sha256(old).hexdigest()
        cut._record(db, record)
        db.commit()
        with pytest.raises(cut.CutoverNotReady):
            verified()


def test_separate_snapshots_keep_the_same_callback_keys_during_capture(service,monkeypatch,released_empty_file):
    from storage import device_evidence_slice as fmt, device_evidence_read as read, device_legacy_cut as legacy
    from tests.fixtures import device_evidence_oracle as full
    private_path = released_empty_file(phase='callback-request')
    path = paths.get_sqlite_state_path()
    with closing(sqlite3.connect(private_path)) as db:
        (rid,), = db.execute("SELECT id FROM requests WHERE callback_session='original'").fetchall()
        assert db.execute('PRAGMA journal_mode=WAL').fetchone()[0]=='wal'
    with closing(sqlite3.connect(path)) as main, main:
        assert main.execute('PRAGMA journal_mode=WAL').fetchone()[0]=='wal'
        main.execute("INSERT INTO agent_sessions(id,agent_backend,agent_variant,session_anchor,native_session_id,status,"
                     "created_at,updated_at,metadata_json) VALUES ('original','fixture','fixture','a','n','active','0','0','{}')")
    main_seal()
    original = fmt.extract
    expected = []
    def mutate(role, main, private, dest):
        if role=='private':
            assert main.in_transaction and private.in_transaction
            expected.append(tuple(full.prior_notice(private,'health',rid)))
            expected.append(tuple(full.destination(main,'original')))
            with closing(sqlite3.connect(private_path)) as db,db:
                db.execute("UPDATE device_private_requests SET callback_session='replacement' WHERE id=?",(rid,))
            with closing(sqlite3.connect(path)) as db,db:
                db.execute("UPDATE agent_sessions SET status='archived' WHERE id='original'")
        return original(role,main,private,dest)
    monkeypatch.setattr(fmt,'extract',mutate)
    s = verified()
    with legacy.witness(s,'private') as p, legacy.witness(s,'main') as m:
        assert read.prior_notice(p,'health',rid)==expected[0]
        assert read.destination(m,'health',rid,'original')==expected[1]==('active',)
        with pytest.raises(ValueError):
            read.destination(m,'health',rid,'replacement')
    assert verified()==s


@pytest.mark.parametrize('stop', ['before-rename','after-rename'])
def test_anchored_replay_validates_stage_or_publication_without_recapture(service,monkeypatch,stop,released_empty_file):
    from storage import mobile_store_file
    released_empty_file()
    main_seal()
    rename = mobile_store_file.rename_exclusive
    def interrupt(stage,path):
        with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
            r = cut._phase(db)
            assert r['phase']=='sealed' and r['manifest']==cut._digest(stage/'manifest')
        if stop=='after-rename':
            rename(stage,path)
        raise InterruptedError
    with monkeypatch.context() as m:
        m.setattr(mobile_store_file,'rename_exclusive',interrupt)
        with pytest.raises(InterruptedError):
            verified()
    monkeypatch.setattr(cut,'_capture',lambda *_:pytest.fail('re-extracted anchored evidence'))
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
        record = cut._phase(db)
        root = mobile_store_path().parent
        publication = root/(record['stage'] if stop=='before-rename' else 'baseline-'+record['cut'])
        file = publication/'manifest'
        data = file.read_bytes()
        file.write_bytes(data+b' ')  # valid content, different raw digest
        with pytest.raises(cut.CutoverNotReady):
            verified()
        assert cut._phase(db)==record
        file.write_bytes(data)
        if stop=='after-rename':
            sync = cut._fsync_directory
            def fail_parent(p):
                if p==root:
                    raise OSError('fixture: parent fsync failed')
                sync(p)
            with monkeypatch.context() as m:
                m.setattr(cut,'_fsync_directory',fail_parent)
                with pytest.raises(OSError,match='parent fsync'):
                    verified()
            assert cut._phase(db)==record
        assert verified().cut==record['cut']
        assert cut._phase(db)=={**record,'phase':'paired'}


@pytest.mark.parametrize('damage',['unknown-version','domain','source','role-swap','short-image','missing-section','extra-section'])
def test_manifest_refuses_incomplete_or_wrong_domain_before_admission(sealed_source,damage):
    s = sealed_source
    file = s.baseline/'manifest'
    manifest = json.loads(file.read_bytes())
    main = manifest['images']['main']
    assert manifest['cut'] == s.cut and manifest['source']['private_version'] == cut.ns.VERSION
    with closing(sqlite3.connect(s.main.as_uri() + '?mode=ro', uri=True)) as live:
        revisions = [row[0] for row in live.execute('SELECT version_num FROM alembic_version ORDER BY version_num')]
    assert len(revisions) == 1 and manifest['source']['revisions'] == revisions
    assert manifest['layout']=='present' and file.stat().st_size>1024
    if damage=='unknown-version':
        manifest['version']+=1
    elif damage=='domain':
        main['domain']['health']['domain_sha256']='0'*64
    elif damage=='source':
        manifest['source']['private_version']=None
    elif damage=='role-swap':
        a,b = s.baseline/'main.sqlite3',s.baseline/'private.sqlite3'
        tmp = s.baseline/'swap'
        a.rename(tmp)
        b.rename(a)
        tmp.rename(b)
        for role,image in manifest['images'].items():
            image['sha256']=cut._digest(s.baseline/(role+'.sqlite3'))
    elif damage=='short-image':
        image = s.baseline/'main.sqlite3'
        image.write_bytes(image.read_bytes()[:40])
        main['sha256']=cut._digest(image)
    elif damage=='missing-section':
        del main['sections']['callback_runs']
    else:
        main['sections']['unexpected']=[0,'0'*64]
    file.write_text(json.dumps(manifest))
    with pytest.raises(cut.CutoverNotReady):
        cut._verify_pair(s.baseline,s.cut,True)  # independent of mismatch to the outer anchor


def test_registration_and_durability_precede_publication(service,monkeypatch,released_empty_file):
    from storage import mobile_store_file
    released_empty_file()
    main_seal()
    events=[]
    connect, fsync, dirsync, rename = cut._connect,cut._fsync_file,cut._fsync_directory,mobile_store_file.rename_exclusive
    root = mobile_store_path().parent
    def phase():
        with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
            return cut._phase(db)
    def open_db(path,mode):
        if path.parent.name.startswith('.pair-') and mode=='rw':
            r=phase()
            assert r['stage'] == path.parent.name and r['stage'].startswith('.pair-' + r['cut'] + '-')
            assert events[0]=='parent' and 'manifest' not in r
            events.append('write:'+path.name)
        return connect(path,mode)
    def file_sync(p):
        fsync(p)
        events.append('sync:'+p.name)
    def dir_sync(p):
        dirsync(p)
        events.append('parent' if p==root else 'stage')
    def publish(stage,path):
        assert phase()['manifest']==cut._digest(stage/'manifest')
        events.append('rename')
        rename(stage,path)
    monkeypatch.setattr(cut,'_connect',open_db)
    monkeypatch.setattr(cut,'_fsync_file',file_sync)
    monkeypatch.setattr(cut,'_fsync_directory',dir_sync)
    monkeypatch.setattr(mobile_store_file,'rename_exclusive',publish)
    verified()
    assert events==['parent','write:private.sqlite3','sync:private.sqlite3','write:main.sqlite3','sync:main.sqlite3',
                    'sync:manifest','stage','rename','parent']


def test_exclusive_directory_primitive_keeps_existing_empty_destination(tmp_path,monkeypatch):
    import os
    import runpy
    import sys
    from storage import mobile_store_file
    # Native first publication + negative against an empty (replaceable by a
    # plain POSIX rename) destination. Existing inode and losing source survive.
    first,next_one,dst=(tmp_path/n for n in ('first','second','dst'))
    first.mkdir()
    next_one.mkdir()
    mobile_store_file.rename_exclusive(first,dst)
    before=dst.stat()
    with pytest.raises(OSError):
        mobile_store_file.rename_exclusive(next_one,dst)
    assert os.path.samestat(before,dst.stat()) and next_one.is_dir()
    # Also exercise platform selection on POSIX CI: Windows must select the
    # native no-replace API, not ctypes' Darwin/Linux-only implementation.
    with monkeypatch.context() as patch:
        patch.setattr(sys,'platform','win32')
        assert runpy.run_path(mobile_store_file.__file__)['rename_exclusive'] is os.rename


def test_interrupted_publication_probe_cleans_only_its_empty_shape(service):
    from storage.mobile_store import mobile_store_path
    root=mobile_store_path().parent
    root.mkdir(mode=0o700,exist_ok=True)
    stale=root/'.publication-check-abcdefgh'
    keep=root/'.publication-check-bcdefghi'
    for p in (stale,keep):
        p.mkdir(mode=0o700)
        (p/'src').mkdir()
        (p/'dst').mkdir()
    (keep/'src'/'neighbor').write_text('untouched')
    main_seal()
    assert not stale.exists() and (keep/'src'/'neighbor').read_text()=='untouched' and (keep/'dst').is_dir()


@pytest.mark.parametrize('fresh_probe_fails', [False, True])
def test_unremovable_stale_probe_does_not_decide_publication(tmp_path, monkeypatch, fresh_probe_fails):
    import errno
    from pathlib import Path
    from storage import mobile_store_file as store

    probe_parent = tmp_path / 'probe-parent'
    probe_parent.mkdir()
    stale = probe_parent / '.publication-check-abcdefgh'
    stale.mkdir()
    (stale / 'src').mkdir()
    rmdir = Path.rmdir
    def deny_stale(path):
        if path == stale / 'src':
            raise PermissionError(errno.EACCES, 'stale directory is busy')
        return rmdir(path)
    monkeypatch.setattr(Path, 'rmdir', deny_stale)

    rename = store.rename_exclusive
    calls = []
    def fresh(src, dst):
        calls.append((src, dst))
        if fresh_probe_fails:
            raise OSError(errno.ENOTSUP, 'fresh probe refused')
        return rename(src, dst)
    monkeypatch.setattr(store, 'rename_exclusive', fresh)
    if fresh_probe_fails:
        with pytest.raises(OSError, match='fresh probe refused'):
            store.require_directory_publication(probe_parent)
    else:
        store.require_directory_publication(probe_parent)
    assert len(calls) == (1 if fresh_probe_fails else 2)
    assert list(probe_parent.iterdir()) == [stale] and (stale / 'src').is_dir()


def test_publication_primitive_refuses_before_main_seal(service,monkeypatch):
    from storage import mobile_store_file
    import errno
    def unsupported(*_):
        raise OSError(errno.ENOTSUP,'fixture: no directory rename')
    monkeypatch.setattr(mobile_store_file,'rename_exclusive',unsupported)
    with pytest.raises(OSError,match='no directory rename'):
        main_seal()
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
        assert db.execute('SELECT count(*) FROM system_schedule_operations').fetchone()==(0,)
        assert not db.execute('SELECT 1 FROM state_meta WHERE key=?',(cut.PHASE_KEY,)).fetchone()


def test_no_service_or_busy_before_seals(service, released_empty_file):
    with closing(sqlite3.connect(released_empty_file())) as old:
        old.execute('BEGIN IMMEDIATE')
        with pytest.raises(cut.CutoverNotReady, match='busy; retry'):
            main_seal()
    service.close()
    with pytest.raises(cut.CutoverNotReady):
        main_seal()
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
        assert db.execute('SELECT count(*) FROM system_schedule_attempts').fetchone() == (0,)
        assert db.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone() == ('3',)


@pytest.mark.parametrize('mode', ['wal', 'delete'])
@pytest.mark.parametrize('late', [False, True])
def test_private_classification_writer_survives_through_seal_commit(service, monkeypatch, mode, late, released_empty_file):
    if late:
        main_seal()
    path = released_empty_file()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('PRAGMA journal_mode='+mode).fetchone() == (mode,)
    if not late:
        main_seal()
    events = []
    connect, classify, install = cut._connect, cut.released_shape, cut._seal_private
    def traced(file, access):
        db = connect(file, access)
        if file == path and access == 'rw':
            events.append(('open',db))
            db.set_trace_callback(lambda sql: events.append((sql.split()[0].upper(),db)))
        return db
    def shape(db):
        assert db.in_transaction
        events.append(('shape',db))
        return classify(db)
    def seal(db, identity):
        assert db.in_transaction
        with closing(sqlite3.connect(paths.get_sqlite_state_path().as_uri()+'?mode=ro',uri=True)) as reg:
            receipt = json.loads(reg.execute('SELECT value_json FROM state_meta WHERE key=?',(cut.PHASE_KEY,)).fetchone()[0])
        assert receipt['phase'] == 'main' and receipt['file'] is True
        events.append(('seal',db))
        install(db,identity)
    monkeypatch.setattr(cut,'_connect',traced)
    monkeypatch.setattr(cut,'released_shape',shape)
    monkeypatch.setattr(cut,'_seal_private',seal)
    if late:
        before = path.read_bytes()
        with pytest.raises(cut.CutoverNotReady):
            verified()
        assert path.read_bytes() == before and not events
        return
    assert verified().private == path
    phases = [event for event,db in events if event in ('open','BEGIN','shape','seal','ALTER','COMMIT','ROLLBACK')]
    assert phases == ['open','BEGIN','shape','seal',*['ALTER']*len(cut.ns.TABLES),'COMMIT']
    assert len({id(db) for _,db in events}) == 1


def test_busy_after_main_retries_without_replacing_private(service, released_empty_file):
    path = released_empty_file()
    main_seal()
    with closing(sqlite3.connect(path)) as old:
        old.execute('BEGIN IMMEDIATE')
        with pytest.raises(cut.CutoverNotReady, match='busy; retry'):
            verified()
    assert verified().private == path


@pytest.mark.parametrize('after_main', [False, True])
def test_leftover_shm_without_wal_is_not_a_corruption_signal(service, after_main, released_empty_file):
    path = released_empty_file()
    if after_main:
        main_seal()
    shm = path.with_name(path.name+'-shm')
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
        db.execute('SELECT count(*) FROM requests').fetchone()
        index = shm.read_bytes()
    # SQLite closed its final handle cleanly. Model only a leftover index;
    # never unlink live sidecars or put a different WAL beside the database.
    assert not path.with_name(path.name+'-wal').exists() and not shm.exists()
    shm.touch(mode=0o600, exist_ok=False)
    shm.write_bytes(index)
    if not after_main:
        main_seal()
    assert verified().private == path


@pytest.mark.parametrize('after_main', [False, True])
def test_sidecar_must_be_a_private_file_before_any_recovery_open(service, monkeypatch, after_main, released_empty_file):
    path = released_empty_file()
    if after_main:
        main_seal()
    journal = path.with_name(path.name+'-journal')
    journal.mkdir(mode=0o700)  # not a SQLite sidecar; preserve it untouched
    connect = cut._connect
    def guard(candidate, mode):
        assert candidate != path, 'opened SQLite before checking its sidecars'
        return connect(candidate, mode)
    monkeypatch.setattr(cut, '_connect', guard)
    with pytest.raises(cut.CutoverNotReady):
        (verified if after_main else main_seal)()
    assert journal.is_dir()


def test_recovery_never_opens_a_replacement_for_the_witnessed_file(service, monkeypatch, released_empty_file):
    path = released_empty_file()
    main_seal()
    path.rename(path.with_name('original'))
    released_empty_file()
    connect = cut._connect
    def guard(candidate, mode):
        assert candidate != path, 'opened private replacement before checking its identity'
        return connect(candidate, mode)
    monkeypatch.setattr(cut, '_connect', guard)
    with pytest.raises(cut.CutoverNotReady):
        verified()


def test_different_cut_private_is_not_servable(prepare_moved_device, tagged_device_seed, tmp_path, monkeypatch):
    from config.v2_config import V2Config
    from tests.fixtures.device_fresh_paired import started_pair

    first = prepare_moved_device('pair')
    other = tmp_path / 'other-instance'
    shutil.copytree(tagged_device_seed('pair'), other)
    with monkeypatch.context() as m:
        m.setenv('AVIBE_HOME', str(other))
        with started_pair(m, V2Config.load(), test_root=tmp_path) as second:
            assert second.cut != first.cut
    assert not any(second.private.with_name(second.private.name + s).exists() for s in ('-wal','-journal'))
    first.private.rename(first.private.with_suffix('.kept'))
    shutil.copy2(second.private, first.private)
    before = first.private.read_bytes()
    with closing(sqlite3.connect(first.main.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        with pytest.raises(cut.CutoverNotReady):
            cut.open_paired_source(db)
    assert first.private.read_bytes() == before


def test_documented_limit_hand_replaced_health_file_in_the_window_is_continued(service, released_empty_file):
    """If the Health file is replaced by hand between a power loss during the move and the next start, its
    contents can be damaged: the Health days (the phone can send them again), the phone's pairing (pair it
    again) and the record of what was read (not recoverable).

    This documents a stated limit and asserts nothing about what survives: the move continues with the
    released-shape file that is at the path and seals it with main's cut.
    """
    path = released_empty_file()
    main_seal()
    service.close()
    path.unlink()
    released_empty_file(phase='callback-request')
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as reg:
        reg.execute('BEGIN')
        generation = cut._phase(reg)['cut']
    # Leaving the fresh borrow hands the service lock to its ordinary owner.
    service.callback(runtime.release_service_instance_lock)
    with CutoverUILease() as gate, admitted(gate):
        assert verified().cut == generation
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute(f'SELECT cut FROM {cut.PRIVATE_SEAL}').fetchall() == [(generation,)]


@pytest.mark.parametrize('late_private', [False, True])
def test_restart_after_main_observes_actual_private_root(service, late_private, released_empty_file):
    main_seal()
    assert not mobile_store_path().exists()
    if late_private:
        path = released_empty_file()
        before = path.read_bytes()
        with pytest.raises(cut.CutoverNotReady):
            verified()
        assert path.read_bytes() == before
        return
    else:
        s = verified()
        assert s.private is None and mobile_store_path().is_dir()
        assert not (s.baseline / 'private.sqlite3').exists()
        with pytest.raises(cut.CutoverNotReady):
            s.mobile_store()
        new = s.mobile_store(create=True)
        assert new.path.name == 'device-v1.sqlite3'
        assert s.mobile_store().path == new.path
    assert verified() == s


@pytest.mark.parametrize('present', [True, False])
def test_interrupted_after_private_commit_reopens_forward_only(service, monkeypatch, present, released_empty_file):
    if present:
        released_empty_file()
    main_seal()
    name = '_commit_private' if present else '_absent'
    original = getattr(cut, name)
    def interrupt(*args, **kwargs):
        original(*args, **kwargs)
        raise InterruptedError
    with monkeypatch.context() as m:
        m.setattr(cut, name, interrupt)
        with pytest.raises(InterruptedError):
            verified()
    from core.mobile_health_contract import MobileError
    with pytest.raises(MobileError):
        MobileStore()
    assert bool(verified().private) == present


def test_resolver_uses_only_borrowed_wal_snapshot(service, monkeypatch, released_empty_file):
    # Keep the pre-cut reader open so the final paired commit lives only in WAL.
    main = paths.get_sqlite_state_path()
    with closing(sqlite3.connect(main)) as old:
        old.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        old.execute('BEGIN')
        assert old.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone() == ('3',)
        released_empty_file()
        with pytest.raises(cut.CutoverNotReady):
            cut.open_paired_source(old)
        main_seal()
        with closing(sqlite3.connect(main)) as reg:
            reg.execute('BEGIN')
            with pytest.raises(cut.CutoverNotReady):
                cut.open_paired_source(reg)
        source = verified()
        service.close()
        with pytest.raises(cut.CutoverNotReady):
            cut.open_paired_source(old)
        from core import device_channel_release
        from storage.migrations import IncompatibleDatabaseRevisionError
        engine = get_cached_sqlite_engine()
        if not device_channel_release.SHIPS_V1:
            with pytest.raises(IncompatibleDatabaseRevisionError, match='unsupported compatibility_epoch 4'):
                with engine.connect():
                    pytest.fail('OFF application opened the sealed registry')
            # Storage-format inspection only. Borrow a real read-only handle
            # without claiming an OFF application can admit it for serving.
            from sqlalchemy import create_engine
            from sqlalchemy.pool import NullPool
            engine = create_engine('sqlite:///' + main.as_uri() + '?mode=ro&uri=true', poolclass=NullPool)
        with engine.connect() as live:
            live.exec_driver_sql('BEGIN')
            db = live.connection.driver_connection
            connect = sqlite3.connect
            def private_only(filename, *args, **kw):
                assert filename == source.private.as_uri() + '?mode=ro' and kw['uri']
                return connect(filename, *args, **kw)
            monkeypatch.setattr(sqlite3, 'connect', private_only)
            writes = (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            db.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action in writes else sqlite3.SQLITE_OK)
            try:
                assert cut.open_paired_source(live) == source
                assert source.mobile_store().path == source.private
                assert db.in_transaction
            finally:
                db.set_authorizer(lambda *_: sqlite3.SQLITE_OK)


def test_resolver_never_begins_or_reconnects_a_registry(service):
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
        with pytest.raises(cut.CutoverNotReady):
            cut.open_paired_source(db)
        assert not db.in_transaction
    engine = get_cached_sqlite_engine()
    with engine.connect() as reg:
        reg.invalidate()
        assert reg.invalidated
        with pytest.raises(cut.CutoverNotReady):
            cut.open_paired_source(reg)
        assert reg.invalidated and not reg.in_transaction()
    with pytest.raises(cut.CutoverNotReady):
        cut.open_paired_source(reg)


@pytest.mark.parametrize('damage', ['sealed', 'cut', 'digest', 'manifest', 'epoch', 'half-layout', 'private-id', 'lost', 'registered'])
def test_resolver_does_not_recover_missing_or_mismatched_state(service, damage, released_empty_file):
    if damage != 'registered':
        released_empty_file()
    main_seal()
    source = verified()
    service.close()
    with closing(sqlite3.connect(source.main)) as db:
        key = ('device.storage.cut.v1',)
        record = json.loads(db.execute('SELECT value_json FROM state_meta WHERE key=?', key).fetchone()[0])
        if damage == 'lost':
            source.private.rename(source.private.with_suffix('.kept'))
        elif damage == 'epoch':
            db.execute("UPDATE state_meta SET value_json='3' WHERE key='compatibility_epoch'")
        elif damage == 'manifest':
            (source.baseline / 'manifest').write_bytes(b' '*1025)
        elif damage == 'registered':
            db.execute("INSERT INTO state_meta VALUES('device_channel_queue_incarnation_v1','\"fixture\"','0')")
        else:
            field, value = {'sealed':('phase','sealed'), 'digest':('manifest','a'*64), 'cut':('cut','b'*32),
                            'half-layout':('file',None), 'private-id':('file',[0,0])}[damage]
            record[field] = value
            db.execute('UPDATE state_meta SET value_json=? WHERE key=?', (json.dumps(record), *key))
        db.commit()
        db.execute('BEGIN')
        with pytest.raises(cut.CutoverNotReady):
            cut.open_paired_source(db)
        assert db.in_transaction


def test_absent_resolver_and_existing_handle_do_not_touch_the_constructor(service, monkeypatch):
    main_seal()
    source = verified()
    service.close()
    root = mobile_store_path().parent
    lock = mobile_store_path().with_suffix('.migration.lock')
    lock.unlink()  # A non-creating read must not even recreate this file.
    def entries():
        return {p.relative_to(root): p.stat().st_mtime_ns for p in root.rglob('*')}
    with closing(sqlite3.connect(source.main)) as reg:
        reg.execute('BEGIN')
        before = entries()
        with monkeypatch.context() as m:
            m.setattr(sqlite3, 'connect', lambda *a, **k: pytest.fail('opened SQLite'))
            assert cut.open_paired_source(reg) == source
            with pytest.raises(cut.CutoverNotReady):
                source.mobile_store()
        assert entries() == before
        new = source.mobile_store(create=True)
        lock.unlink()
        before = entries()
        with monkeypatch.context() as m:
            connect = sqlite3.connect
            def lazy_only(filename, *args, **kw):
                assert filename == new.path.as_uri() + '?mode=ro' and kw['uri']
                return connect(filename, *args, **kw)
            m.setattr(sqlite3, 'connect', lazy_only)
            assert cut.open_paired_source(reg).mobile_store().path == new.path
        assert entries() == before
        new.path.rename(new.path.with_suffix('.kept'))
        with pytest.raises(cut.CutoverNotReady):
            cut.open_paired_source(reg)
        with pytest.raises(cut.CutoverNotReady):
            source.mobile_store(create=True)
        assert not new.path.exists()


@pytest.mark.parametrize('damage', ['unknown-version','wrong-schema','truncated','missing-registered','zero-registered'])
def test_preflight_preserves_both_inputs_on_refusal(service, damage, released_empty_file):
    path = released_empty_file()
    if damage in ('missing-registered', 'zero-registered'):
        with closing(sqlite3.connect(paths.get_sqlite_state_path())) as reg, reg:
            reg.execute("INSERT INTO state_meta VALUES('device_channel_queue_incarnation_v1','\"fixture\"','0')")
    if damage == 'missing-registered':
        path.unlink()
    elif damage == 'zero-registered':
        path.write_bytes(b'')
    elif damage == 'truncated':
        path.write_bytes(path.read_bytes()[:100])
    else:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('PRAGMA user_version=9' if damage == 'unknown-version' else 'ALTER TABLE requests RENAME TO other')
    original = path.read_bytes() if path.exists() else None
    with pytest.raises(cut.CutoverNotReady, match='Preserve both stores'):
        main_seal()
    assert (path.read_bytes() if path.exists() else None) == original
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as reg:
        assert reg.execute('SELECT count(*) FROM system_schedule_attempts').fetchone() == (0,)
        assert reg.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone() == ('3',)
        assert not reg.execute('SELECT 1 FROM state_meta WHERE key=?', (cut.PHASE_KEY,)).fetchone()


@pytest.mark.parametrize('late', ['empty','initialized','invalid'])
def test_unregistered_zero_file_is_reclassified_at_private_commit(service, late, released_empty_file):
    path = mobile_store_path()
    path.parent.mkdir(mode=0o700)
    path.touch(mode=0o600)
    main_seal()
    assert path.stat().st_size == 0
    if late == 'initialized':
        released_empty_file(fill_zero=True)
        before = path.read_bytes()
        with pytest.raises(cut.CutoverNotReady):
            verified()
        assert path.read_bytes() == before
        return
    elif late == 'invalid':
        path.write_bytes(b'fixture-incomplete')
        with pytest.raises(cut.CutoverNotReady, match='Preserve both stores'):
            verified()
        assert path.read_bytes() == b'fixture-incomplete'
        return
    source = verified()
    assert (source.private is None) == (late == 'empty')
    assert path.is_dir() == (late == 'empty')


@pytest.mark.parametrize('populated', [False, True])
def test_explicit_history_schedule_and_retirement_readers(service, populated, released_empty_file):
    from storage import mobile_store, device_request_store as queue, device_health_retirement as retire
    from tests.test_mobile_health import pair_device, upload_payload, device_for
    if populated:
        released_empty_file()
    main_seal()
    source = verified()
    service.close()
    if not populated:
        lock = mobile_store_path().with_suffix('.migration.lock')
        lock.unlink()
        assert mobile_store.has_health_history(source=source) is False
        assert mobile_store.mobile_job_mode(source=source) is None
        assert retire._file_id(source) is None
        assert not lock.exists() and not mobile_store_path().with_name('device-v1.sqlite3').exists()
    store = source.mobile_store(create=True)
    phone, _ = pair_device(store, names=['steps'])
    store.upload(device_for(store, phone), upload_payload(seq=23,names=('steps',)))
    marker = json.dumps(queue.install(store))
    assert mobile_store.has_health_history(source=source) and mobile_store.mobile_job_mode(source=source) == 'paired'
    assert retire._verified_store(retire._file_id(source), json.loads(marker), source).path == store.path
    with queue.snapshot(marker, source=source) as db:
        assert db.execute('SELECT device_seq FROM devices').fetchone()[0] == 23
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute('UPDATE device_private_seal SET cut=?', ('0'*32,))
    with pytest.raises(cut.CutoverNotReady):
        with store.transaction():
            pytest.fail('writer without seal')
    with pytest.raises(cut.CutoverNotReady):
        with queue.snapshot(marker, source=source):
            pytest.fail('reader without seal')
