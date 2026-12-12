"""Stopped-home relocation: observable stores, interruption boundaries and first-use safety."""
from contextlib import closing
import json
import shutil
import sqlite3
from threading import Event, Thread, Timer
from types import SimpleNamespace
import pytest
from sqlalchemy import select

from config import home_record, paths
from config.home_record import note_service_home, recorded_home_moves
from config.v2_config import V2Config
from core.bots import BotService
from storage import home_relocation as relocation, projects_service
from storage.db import create_sqlite_engine, dispose_cached_sqlite_engines
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions
from storage.sessions_service import SQLiteSessionsService
from tests.test_session_show_workdir import resolve


@pytest.fixture
def stopped(tmp_path, monkeypatch):
    home = tmp_path.resolve() / 'old'
    monkeypatch.setenv('AVIBE_HOME', str(home))
    ensure_sqlite_state()
    config = V2Config.default()
    config.runtime.default_cwd = str(home / 'project')
    config.save()
    (home / 'project').mkdir()
    return home, config


def record(home):
    return json.loads((home / 'state/home-location.json').read_bytes())


def move(home, monkeypatch, *, copy=False):
    dispose_cached_sqlite_engines()
    new = home.with_name('new')
    if copy:
        shutil.copytree(home, new)
    else:
        home.rename(new)
    monkeypatch.setenv('AVIBE_HOME', str(new))
    note_service_home()
    return new


def standalone(anchor, cwd=None):
    with closing(SQLiteSessionsService(paths.get_sqlite_state_path())) as service:
        return service.reserve_standalone_agent_session(agent_backend='vibey', session_anchor=anchor, workdir=cwd)


def saved(sid):
    engine = create_sqlite_engine()
    try:
        with engine.connect() as conn:
            return conn.execute(select(agent_sessions).where(agent_sessions.c.id == sid)).mappings().one()
    finally:
        engine.dispose()


@pytest.mark.parametrize('proof', ['bot', 'show', 'neither'])
def test_discover_only_generated_identity_in_a_recordless_move(stopped, monkeypatch, proof):
    old, cfg = stopped
    ordinary = standalone('ordinary', str(old / 'project'))
    if proof == 'bot':
        with BotService() as bots:
            bots.store.ensure_builtin_default_agents([])
            bot = bots.create_bot(display_name='Writer')
            assert saved(bot.session_id)['workdir'] == str(old / 'bots/writer')
    elif proof == 'show':
        sid = standalone('own show')
        assert saved(sid)['workdir'] == str(old / 'show' / sid)
    assert not (old / 'state/home-location.json').exists()
    new = move(old, monkeypatch)
    assert recorded_home_moves() == ()
    relocation.relocate_home_stores(cfg)
    assert record(new)['content_checked']
    expected = [] if proof == 'neither' else [str(old)]
    assert [e['path'] for e in record(new)['former']] == expected
    assert saved(ordinary)['workdir'] == str((old if proof == 'neither' else new) / 'project')
    assert all(e['stores_done'] for e in record(new)['former'])
    with monkeypatch.context() as patch:
        patch.setattr(relocation, 'prepared_home_writer', lambda *_: pytest.fail('completed home opened a database'))
        relocation.relocate_home_stores(cfg)


@pytest.mark.parametrize('copy', [False, True])
def test_first_start_uses_moved_projects_sessions_and_config(stopped, monkeypatch, copy):
    old, cfg = stopped
    note_service_home()
    with closing(SQLiteSessionsService(paths.get_sqlite_state_path())) as service:
        with service.engine.begin() as conn:
            project = projects_service.create_project(conn, str(old / 'project'), 'unchanged project')
        sid = service.reserve_agent_session(scope_key=project['scope_id'], agent_backend='vibey', session_anchor='scope')
        ordinary = service.reserve_standalone_agent_session(agent_backend='vibey', session_anchor='ordinary',
                                                            workdir=str(old / 'bots/main/sub'))
    assert saved(sid)['workdir'] == str(old / 'project')
    new = move(old, monkeypatch, copy=copy)
    original_db = (old / 'state/vibe.sqlite').read_bytes() if copy else None
    relocation.relocate_home_stores(cfg)
    assert cfg.runtime.default_cwd == str(new / 'project') == V2Config.load().runtime.default_cwd
    assert json.loads(saved(sid)['metadata_json'])['project_base'] == str(new / 'project')
    with closing(SQLiteSessionsService(paths.get_sqlite_state_path())) as service:
        with service.engine.connect() as conn:
            assert projects_service.get_project_workdir(conn, project['id']) == str(new / 'project')
        assert resolve(service.engine, ordinary) == str(new / 'bots/main/sub')
    if copy:
        assert (old / 'state/vibe.sqlite').read_bytes() == original_db
        assert json.loads((old / 'config/config.json').read_bytes())['runtime']['default_cwd'] == str(old / 'project')
    else:
        assert not old.exists()


@pytest.mark.parametrize('stop', ['sqlite', 'config', 'marker'])
def test_failure_retries_without_partial_database_or_lost_config(stopped, monkeypatch, stop):
    old, cfg = stopped
    note_service_home()
    sid = standalone('receipt', str(old / 'project'))
    new = move(old, monkeypatch)
    cfgfile = paths.get_config_path()
    doc = json.loads(cfgfile.read_bytes())
    doc['unrelated'] = {'preserve': ['everywhere']}
    cfgfile.write_text(json.dumps(doc))
    with monkeypatch.context() as patch:
        if stop == 'sqlite':
            # Interrupt after the plain/JSON tables, before all stores can commit.
            rewrite = relocation._rewrite_metadata
            def interrupt(*args, tasks, **kw):
                if tasks:
                    raise TimeoutError()
                return rewrite(*args, tasks=tasks, **kw)
            patch.setattr(relocation, '_rewrite_metadata', interrupt)
        elif stop == 'config':
            patch.setattr(relocation, 'write_atomic', lambda *_: (_ for _ in ()).throw(PermissionError()))
        else:
            publish = relocation.publish_service_record
            def stop_done(doc):
                if all(e['stores_done'] for e in doc['former']):
                    raise PermissionError()
                publish(doc)
            patch.setattr(relocation, 'publish_service_record', stop_done)
        relocation.relocate_home_stores(cfg)
    assert not record(new)['former'][0]['stores_done']
    assert saved(sid)['workdir'] == str((old if stop == 'sqlite' else new) / 'project')
    assert json.loads(cfgfile.read_bytes())['runtime']['default_cwd'] == str((new if stop == 'marker' else old) / 'project')
    relocation.relocate_home_stores(cfg)
    assert record(new)['former'][0]['stores_done']
    assert saved(sid)['workdir'] == str(new / 'project') == cfg.runtime.default_cwd
    assert json.loads(cfgfile.read_bytes())['unrelated'] == {'preserve': ['everywhere']}


def test_config_lock_defers_done_and_latest_default_reaches_controller(stopped, monkeypatch):
    from config.v2_config import config_file_lock

    old, cfg = stopped
    note_service_home()
    sid = standalone('config race', str(old / 'project'))
    new = move(old, monkeypatch)
    path = paths.get_config_path()
    chosen = str(new.parent / 'chosen elsewhere')
    entered, release = Event(), Event()

    def edit_config():
        with config_file_lock(path):
            doc = json.loads(path.read_bytes())
            doc['runtime']['default_cwd'] = chosen
            path.write_text(json.dumps(doc))
            entered.set()
            release.wait(5)

    writer = Thread(target=edit_config)
    writer.start()
    try:
        assert entered.wait(5)
        before = path.read_bytes()
        relocation.relocate_home_stores(cfg)
        assert saved(sid)['workdir'] == str(new / 'project')
        assert not record(new)['former'][0]['stores_done']
    finally:
        release.set()
        writer.join()
    relocation.relocate_home_stores(cfg)
    assert cfg.runtime.default_cwd == chosen and path.read_bytes() == before
    assert record(new)['former'][0]['stores_done']


def test_missing_former_scope_falls_back_without_recreating_it(stopped, monkeypatch):
    from core.services.agent_run_target import _resolve_workdir

    old, _ = stopped
    note_service_home()
    new = move(old, monkeypatch)
    controller = SimpleNamespace(config=SimpleNamespace(claude=SimpleNamespace(cwd=str(new / 'project'))))
    assert _resolve_workdir(str(old / 'project'), controller=controller, platform='avibe', settings_key='',
                            session_key='', source='scope') == str(new / 'project')
    with pytest.raises(FileNotFoundError):
        standalone('cannot recreate', str(old / 'project'))
    assert not old.exists()


def test_record_only_note_preserves_store_progress_across_moves(stopped, monkeypatch):
    old, cfg = stopped
    note_service_home()
    new = move(old, monkeypatch)
    relocation.relocate_home_stores(cfg)
    done = record(new)
    last = new.rename(new.with_name('last'))
    monkeypatch.setenv('AVIBE_HOME', str(last))
    note_service_home()
    assert done['content_checked'] and record(last)['content_checked']
    assert record(last)['former'] == [*done['former'], {'path': str(new), 'spelling': 'both', 'stores_done': False}]
    assert all(e['stores_done'] for e in done['former'])


def test_linked_database_and_unnoted_copy_never_mutated(stopped, monkeypatch):
    old, cfg = stopped
    note_service_home()
    sid = standalone('external', str(old / 'project'))
    dispose_cached_sqlite_engines()
    new = old.with_name('new')
    shutil.copytree(old, new)
    monkeypatch.setenv('AVIBE_HOME', str(new))
    before = record(new)
    relocation.relocate_home_stores(cfg)
    assert record(new) == before and saved(sid)['workdir'] == str(old / 'project')
    note_service_home()
    db = paths.get_sqlite_state_path()
    db.unlink()
    db.symlink_to(old / 'state/vibe.sqlite')
    initial = db.read_bytes()
    relocation.relocate_home_stores(cfg)
    assert db.read_bytes() == initial and not record(new)['content_checked']
    assert not record(new)['former'][0]['stores_done']


def test_unmoved_home_does_not_adopt_external_workdirs_or_media(stopped):
    from storage import media_service

    home, cfg = stopped
    foreign = home.with_name('unrelated')
    own = standalone('own workspace')
    external = foreign / 'show' / own
    sid = standalone('another row', str(external))
    bot_lookalike = standalone('ordinary in bots', str(foreign / 'bots/writer'))
    image = foreign / 'attachments' / sid / '0123456789abcdef.png'
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            token = media_service.register(conn, scope_id=None, session_id=sid, kind='image', source='user_upload',
                                           local_path=str(image))
        note_service_home()
        relocation.relocate_home_stores(cfg)
        assert record(home)['content_checked'] and record(home)['former'] == []
        assert saved(sid)['workdir'] == str(external)
        assert saved(bot_lookalike)['workdir'] == str(foreign / 'bots/writer')
        with engine.connect() as conn:
            assert media_service.get_by_token(conn, token)['local_path'] == str(image)
    finally:
        engine.dispose()


def test_recordless_discovery_with_inaccessible_former_root(stopped, monkeypatch):
    old, cfg = stopped
    sid = standalone('own workspace')
    new = move(old, monkeypatch)
    stat = home_record.os.stat
    def deny(path, *args, **kwargs):
        if str(path) == str(old):
            raise PermissionError()
        return stat(path, *args, **kwargs)
    monkeypatch.setattr(home_record.os, 'stat', deny)
    relocation.relocate_home_stores(cfg)
    assert saved(sid)['workdir'] == str(new / 'show' / sid)
    assert record(new)['former'] == [{'path': str(old), 'spelling': 'both', 'stores_done': True}]


def test_inaccessible_former_account_is_not_current_home(stopped, monkeypatch):
    old, _ = stopped
    note_service_home()
    new = old.rename(old.with_name('restored'))
    monkeypatch.setenv('AVIBE_HOME', str(new))
    real_stat = home_record.os.stat
    def deny(path, *a, **kw):
        if str(path) == str(old):
            raise PermissionError()
        return real_stat(path, *a, **kw)
    monkeypatch.setattr(home_record.os, 'stat', deny)
    note_service_home()
    assert recorded_home_moves() == (home_record.HomeMove(str(old), str(new)),)


def test_busy_registry_waits_for_short_lived_writer(stopped, monkeypatch):
    old, cfg = stopped
    note_service_home()
    sid = standalone('busy', str(old / 'project'))
    new = move(old, monkeypatch)
    with closing(sqlite3.connect(paths.get_sqlite_state_path(), check_same_thread=False)) as db:
        db.execute('BEGIN IMMEDIATE')
        unlock = Timer(0.1, db.rollback)
        unlock.start()
        try:
            relocation.relocate_home_stores(cfg)
        finally:
            unlock.join()
    assert saved(sid)['workdir'] == str(new / 'project')


def test_malformed_json_only_skips_its_keys_and_logs_once(stopped, monkeypatch, caplog):
    old, cfg = stopped
    note_service_home()
    sid = standalone('malformed', str(old / 'project'))
    other = standalone('healthy', str(old / 'other'))
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db, db:
        db.execute('UPDATE agent_sessions SET metadata_json=? WHERE id=?', ('{broken', sid))
        db.execute('UPDATE agent_sessions SET metadata_json=? WHERE id=?', ('{ "unrelated" : 1.1000 }', other))
    new = move(old, monkeypatch)
    with caplog.at_level('INFO', logger=relocation.__name__):
        relocation.relocate_home_stores(cfg)
    assert (saved(sid)['metadata_json'], saved(sid)['workdir']) == ('{broken', str(new / 'project'))
    assert (saved(other)['metadata_json'], saved(other)['workdir']) == ('{ "unrelated" : 1.1000 }', str(new / 'other'))
    assert record(new)['former'][0]['stores_done']
    assert sum('malformed JSON rows: 1' in r.getMessage() for r in caplog.records) == 1


def test_pre_bot_main_finishes_after_generic_rewrite(stopped, monkeypatch):
    from storage import bot_session_maintenance
    from storage.agent_session_rows import create_agent_session_row
    from storage.db import get_cached_sqlite_engine

    old, cfg = stopped
    note_service_home()
    with BotService() as bots:
        legacy = bots.store.ensure_builtin_default_agent(backend='vibey')
        with bots.engine.begin() as conn:
            create_agent_session_row(conn, scope_id=None, session_id='ses_main', session_anchor='ses_main',
                                     agent_id=legacy.id, agent_name=legacy.name, agent_backend='vibey', agent_variant='vibey',
                                     workdir=str(old / 'main/owner'), metadata={'kind': 'main'})
    new = move(old, monkeypatch)
    relocation.relocate_home_stores(cfg)
    assert saved('ses_main')['workdir'] == str(new / 'main/owner')
    with BotService() as bots:
        bots.store.ensure_builtin_default_agents([])
        get_cached_sqlite_engine()
        monkeypatch.setattr(bot_session_maintenance, 'current_process_owns_service_instance', lambda: True)
        bot_session_maintenance.repair_existing_bot_sessions(Event())
        assert saved('ses_main')['workdir'] == str(new / 'bots/main')
        assert saved('ses_main')['agent_id'] != legacy.id


@pytest.mark.parametrize('copy', [False, True])
def test_uncorrected_session_refusal_after_own_show_recovery(stopped, monkeypatch, copy):
    old, _ = stopped
    note_service_home()
    sid = standalone('own show')
    ordinary = standalone('ordinary', str(old / 'project'))
    new = move(old, monkeypatch, copy=copy)
    with closing(SQLiteSessionsService(paths.get_sqlite_state_path())) as service:
        if copy:
            with pytest.raises(RuntimeError, match='workdir is not usable'):
                resolve(service.engine, sid)
        else:
            assert resolve(service.engine, sid) == str(new / 'show' / sid)
        with pytest.raises(RuntimeError, match='workdir is not usable'):
            resolve(service.engine, ordinary)
    if not copy:
        assert not old.exists()
