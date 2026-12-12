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
    if proof == 'bot':
        assert saved(bot.session_id)['workdir'] == str(new / 'bots/writer')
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


@pytest.mark.parametrize('raw', [b'{', b'[]', b'{}', b'{"runtime":null}', b'{"runtime":{"default_cwd":null}}',
                                 b'{"runtime":{"default_cwd":""}}', b'{"runtime":{"default_cwd":"   "}}', None])
def test_unusable_config_leaves_recovered_default_and_finishes(stopped, monkeypatch, raw):
    old, cfg = stopped
    note_service_home()
    new = move(old, monkeypatch)
    path = paths.get_config_path()
    if raw is None:
        path.unlink()
    else:
        path.write_bytes(raw)
    cfg.runtime.default_cwd = str(new / 'recovered')
    relocation.relocate_home_stores(cfg)
    assert cfg.runtime.default_cwd == str(new / 'recovered')
    assert (path.read_bytes() if path.exists() else None) == raw
    assert record(new)['former'][0]['stores_done']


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


def test_process_cwd_is_not_a_stored_candidate(stopped, monkeypatch):
    from core.services.agent_run_target import _resolve_workdir

    old, _ = stopped
    note_service_home()
    move(old, monkeypatch, copy=True)
    monkeypatch.chdir(old / 'project')
    controller = SimpleNamespace(config=SimpleNamespace(claude=SimpleNamespace(cwd=str(old / 'default'))))
    assert _resolve_workdir(str(old / 'scope'), controller=controller, platform='avibe', settings_key='',
                            session_key='', source='scope') == str(old / 'project')
    assert not (old / 'default').exists() and not (old / 'scope').exists()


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


@pytest.mark.parametrize('prior', ['fresh', 'v1-selected', 'v1-former'])
def test_link_before_parent_segment_cannot_adopt_an_unrelated_directory(tmp_path, monkeypatch, prior):
    first, second = (tmp_path.resolve() / name for name in ('dir1', 'dir2'))
    (first / 'real_a').mkdir(parents=True)
    second.mkdir()
    (second / 'link_to_a').symlink_to(first / 'real_a', target_is_directory=True)
    selected = second / 'link_to_a/../real_home'
    home = first / 'real_home'
    unrelated = second / 'real_home'
    unrelated.mkdir()
    monkeypatch.setenv('AVIBE_HOME', str(home))
    ensure_sqlite_state()
    cfg = V2Config.default()
    cfg.save()
    sid = standalone('external', str(unrelated / 'work'))
    before = saved(sid)
    assert before['workdir'] == str(unrelated / 'work')
    assert selected.samefile(home) and not unrelated.samefile(home)
    monkeypatch.setenv('AVIBE_HOME', str(selected))
    if prior == 'fresh':
        note_service_home()
    else:
        current = {'physical': str(home), 'selected': str(selected if prior == 'v1-selected' else home)}
        former = [] if prior == 'v1-selected' else [{'path': str(selected), 'spelling': 'selected', 'stores_done': False}]
        (home / 'state/home-location.json').write_text(json.dumps({
            'version': 1, 'current': current, 'former': former, 'content_checked': False}))
    monkeypatch.setenv('AVIBE_HOME', str(home))
    note_service_home()
    relocation.relocate_home_stores(cfg)
    assert saved(sid) == before
    assert record(home)['content_checked'] and record(home)['former'] == []
    assert record(home)['current'] == {'selected': str(home), 'physical': str(home)}
    assert home_record.rebase_into_home(unrelated / 'work') is None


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


def set_stored_workdir(sid, path):
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db, db:
        assert db.execute('UPDATE agent_sessions SET workdir=? WHERE id=?', (str(path), sid)).rowcount == 1


@pytest.mark.parametrize('problem', [OSError('stale mount'), ValueError('directory identity unavailable')])
def test_undecidable_root_does_not_hide_other_proofs(stopped, monkeypatch, problem):
    old, cfg = stopped
    valid, other = standalone('valid'), standalone('uncertain')
    candidate = old.with_name('uncertain')
    set_stored_workdir(other, candidate / 'show' / other)
    new = move(old, monkeypatch)
    def identity(path, current):
        if path == str(candidate):
            raise problem
        return home_record.different_home(path, current)
    monkeypatch.setattr(relocation, 'different_home', identity)
    relocation.relocate_home_stores(cfg)
    assert record(new)['content_checked']
    assert record(new)['former'] == [{'path': str(old), 'spelling': 'both', 'stores_done': True, 'files_done': True}]
    assert saved(valid)['workdir'] == str(new / 'show' / valid)
    assert saved(other)['workdir'] == str(candidate / 'show' / other)


@pytest.mark.parametrize('case', ['selected', 'root', 'subdir', 'missing', 'redirect'])
def test_show_requires_a_foreign_home_and_exact_ordinary_workspace(stopped, monkeypatch, case):
    home, cfg = stopped
    sid = standalone('show proof')
    workspace = home / 'show' / sid
    foreign = home.with_name('foreign')
    if case == 'selected':
        foreign.symlink_to(home, target_is_directory=True)
        monkeypatch.setenv('AVIBE_HOME', str(foreign))
    elif case == 'root':
        foreign = home.parents[-1]
    elif case == 'missing':
        workspace.rename(home / 'removed')
    elif case == 'redirect':
        workspace.symlink_to(workspace.rename(home / 'elsewhere'), target_is_directory=True)
    stored = foreign / 'show' / sid
    if case == 'subdir':
        (workspace / 'sub').mkdir()
        stored = stored / 'sub'
    set_stored_workdir(sid, stored)
    note_service_home()
    if case in ('root', 'selected'):
        monkeypatch.setattr(relocation, 'different_home', lambda *_: pytest.fail('not a candidate for identity checks'))
    relocation.relocate_home_stores(cfg)
    assert record(home)['content_checked'] and not record(home)['former']
    assert saved(sid)['workdir'] == str(stored)


@pytest.mark.parametrize('damage', ['redirect', 'archived'])
def test_broken_bot_placement_is_not_proof(stopped, monkeypatch, damage):
    old, cfg = stopped
    with BotService() as bots:
        bots.store.ensure_builtin_default_agents([])
        bot = bots.create_bot(display_name='Writer')
        if damage == 'archived':
            with bots.engine.begin() as conn:
                conn.execute(agent_sessions.update().where(agent_sessions.c.id == bot.session_id).values(status='archived'))
    new = move(old, monkeypatch)
    if damage == 'redirect':
        elsewhere = (new / 'bots').rename(new / 'elsewhere')
        (new / 'bots').symlink_to(elsewhere, target_is_directory=True)
    relocation.relocate_home_stores(cfg)
    assert record(new)['content_checked'] and not record(new)['former']
    assert saved(bot.session_id)['workdir'] == str(old / 'bots/writer')


@pytest.mark.parametrize('during_discovery', [True, False])
def test_discovered_root_is_published_pending_only_after_complete_scan(stopped, monkeypatch, during_discovery):
    old, cfg = stopped
    sid = standalone('show')
    new = move(old, monkeypatch)
    def interrupt(*args):
        raise RuntimeError('interrupted before commit')
    with monkeypatch.context() as patch:
        # Interrupt after discovering a potential root, or after publishing it.
        patch.setattr(relocation, 'different_home' if during_discovery else '_rewrite', interrupt)
        relocation.relocate_home_stores(cfg)
    pending = [{'path': str(old), 'spelling': 'both', 'stores_done': False}]
    assert record(new)['content_checked'] is not during_discovery
    assert record(new)['former'] == ([] if during_discovery else pending)
    assert saved(sid)['workdir'] == str(old / 'show' / sid)
    relocation.relocate_home_stores(cfg)
    assert saved(sid)['workdir'] == str(new / 'show' / sid)
    assert record(new)['former'][0]['stores_done']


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
    assert record(new)['former'] == [{'path': str(old), 'spelling': 'both', 'stores_done': True, 'files_done': True}]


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


def test_missing_registry_is_not_created(stopped, monkeypatch):
    old, cfg = stopped
    note_service_home()
    new = move(old, monkeypatch)
    db = paths.get_sqlite_state_path()
    db.unlink()
    before = record(new)
    relocation.relocate_home_stores(cfg)
    assert not db.exists() and record(new) == before


def test_incompatible_epoch_refused_before_yield(stopped):
    from time import monotonic
    from storage.migrations import IncompatibleDatabaseRevisionError

    home, _ = stopped
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db, db:
        assert db.execute("UPDATE state_meta SET value_json='999' WHERE key='compatibility_epoch'").rowcount == 1
    with pytest.raises(IncompatibleDatabaseRevisionError, match='unsupported compatibility_epoch'):
        with relocation.prepared_home_writer(home, monotonic() + 10):
            pytest.fail('incompatible registry was admitted')


def test_writer_held_past_budget_does_not_start_repair(stopped, monkeypatch, caplog):
    from time import monotonic

    old, cfg = stopped
    note_service_home()
    sid = standalone('busy beyond budget', str(old / 'project'))
    new = move(old, monkeypatch)
    before = record(new), paths.get_config_path().read_bytes(), saved(sid)
    monkeypatch.setattr(relocation, '_BUDGET', 0.05)
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
        db.execute('BEGIN IMMEDIATE')
        start = monotonic()
        relocation.relocate_home_stores(cfg)
        elapsed = monotonic() - start
    assert 0.04 <= elapsed < 1.0
    assert 'Home store relocation deferred' in caplog.text
    assert (record(new), paths.get_config_path().read_bytes(), saved(sid)) == before


def test_sqlite_interrupts_in_flight_statement_at_deadline(stopped, monkeypatch):
    import time

    home, _ = stopped
    # Advance the clock inside the VM, after admission and before the next
    # Python deadline check. Keep the statement small even without a handler.
    now = time.monotonic()
    def advance():
        nonlocal now
        now += 2
        return 0
    with monkeypatch.context() as patch:
        patch.setattr(time, 'monotonic', lambda: now)
        with pytest.raises(sqlite3.OperationalError) as error:
            with relocation.prepared_home_writer(home, now + 1) as conn:
                db = conn.connection.driver_connection
                db.create_function('advance', 0, advance)
                db.execute('WITH RECURSIVE n(i) AS (SELECT advance() UNION ALL SELECT i+1 FROM n WHERE i<500) '
                           'SELECT sum(i) FROM n').fetchone()
                pytest.fail('VM completed after deadline')
        assert error.value.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT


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


@pytest.mark.parametrize('constant', [None, 'NaN', 'Infinity', '-Infinity'])
def test_malformed_json_only_skips_its_keys_and_logs_once(stopped, monkeypatch, caplog, constant):
    old, cfg = stopped
    note_service_home()
    sid = standalone('malformed', str(old / 'project'))
    other = standalone('healthy', str(old / 'other'))
    raw = '{broken' if constant is None else '{"project_base":' + json.dumps(str(old / 'project')) + ',"n":' + constant + '}'
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db, db:
        db.execute('UPDATE agent_sessions SET metadata_json=? WHERE id=?', (raw, sid))
        db.execute('UPDATE agent_sessions SET metadata_json=? WHERE id=?', ('{ "unrelated" : 1.1000 }', other))
    new = move(old, monkeypatch)
    with caplog.at_level('INFO', logger=relocation.__name__):
        relocation.relocate_home_stores(cfg)
    assert (saved(sid)['metadata_json'], saved(sid)['workdir']) == (raw, str(new / 'project'))
    assert V2Config.load().runtime.default_cwd == str(new / 'project')
    assert (saved(other)['metadata_json'], saved(other)['workdir']) == ('{ "unrelated" : 1.1000 }', str(new / 'other'))
    assert record(new)['former'][0]['stores_done']
    assert sum('malformed JSON rows: 1' in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize('moved', [False, True])
def test_legacy_main_requires_a_foreign_root_and_dedicated_bot(stopped, monkeypatch, moved):
    home, cfg = stopped
    with BotService() as bots:
        bots.store.ensure_builtin_default_agents([])
        main = bots.ensure_main_bot()
        legacy = bots.store.get_builtin_default_agent_for_backend('vibey')
        assert main.agent.id != legacy.id
        with bots.engine.begin() as conn:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == main.session_id).values(
                agent_id=legacy.id, agent_name=legacy.name, workdir=str(home / 'main/owner')))
    if moved:
        current = move(home, monkeypatch)
    else:
        current = home
        note_service_home()
    relocation.relocate_home_stores(cfg)
    assert record(current)['content_checked']
    assert [e['path'] for e in record(current)['former']] == ([str(home)] if moved else [])
    assert saved(main.session_id)['workdir'] == str(current / 'main/owner')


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
