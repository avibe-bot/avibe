"""Definitions and media survive the first start at a different path."""
from contextlib import closing
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from config import paths
from config.home_record import note_service_home
from config.v2_settings import ChannelSettings, UserSettings
from core.agent_core.tools.base import CallInstance
from core.agent_core.tools.jobs import LocalJobHost
from core.scheduled_tasks import ScheduledTaskStore
from core.watches import ManagedWatchStore, _job_host, agent_jobs_dir
from core.workbench_media import materialize_workbench_attachment
from storage import media_service
from storage.db import create_sqlite_engine
from storage.home_relocation import relocate_home_stores
from storage.models import media_object_references, media_objects
from storage.session_reclaim import reclaim_bound_definitions
from storage.settings_service import SQLiteSettingsService
from tests.test_home_relocation import move, record, standalone, stopped  # noqa: F401 -- shared fixture
from vibe.cli import _definition_metadata_with_scope


async def test_schedule_session_seed_and_job_watch_use_the_moved_home(stopped, monkeypatch):
    old, cfg = stopped
    note_service_home()
    cwd = old / 'project'
    sid = standalone('bound', str(cwd))
    tasks = ScheduledTaskStore()
    command = ['printf', str(old / 'leave command alone')]
    task = tasks.add_task(session_key='', session_id=sid, prompt='', schedule_type='cron', cron='0 1 * * *',
                          timezone_name='UTC', cwd=str(cwd), command=command,
                          metadata=_definition_metadata_with_scope(None, scope_id=None, session_workdir=str(cwd)))
    with tasks._sqlite.engine.begin() as conn:
        reclaim_bound_definitions(conn, sid, mode='pause')
    tasks._sqlite.close()
    host = LocalJobHost(str(agent_jobs_dir()))
    job = await host.start('echo moved-job', cwd=str(cwd), env={'PATH': os.defpath}, timeout_s=10,
                           call=CallInstance(sid, 'response1', 1, 'call1'))
    assert (await host.wait(job, deadline_s=10)).state == 'exited'
    watches = ManagedWatchStore()
    watch = watches.adopt_or_create_job_watch(host.meta(job), session_key='')
    watches._sqlite.close()
    with closing(SQLiteSettingsService(paths.get_sqlite_state_path())) as settings:
        state = settings.load_state()
        state.channels['slack::C1'] = ChannelSettings(custom_cwd=str(cwd))
        state.users['slack::U1'] = UserSettings(custom_cwd=str(cwd))
        settings.save_state(state)
    new = move(old, monkeypatch)
    relocate_home_stores(cfg)
    assert record(new)['former'][0]['stores_done']
    tasks = ScheduledTaskStore()
    try:
        tasks.load()
        row = tasks.get_task(task.id)
        assert row.cwd == row.metadata['session_workdir'] == row.metadata['session_settings_snapshot']['workdir'] == str(new / 'project')
        assert row.command == command
        seed = standalone('new placement', row.metadata['session_workdir'])
        from tests.test_home_relocation import saved
        assert saved(seed)['workdir'] == str(new / 'project')
    finally:
        tasks._sqlite.close()
    watches = ManagedWatchStore()
    try:
        watches.load()
        row = watches.get_watch(watch)
        assert row.cwd == str(new / 'project')
        target = row.metadata['watch_target']
        assert Path(target['state_dir']) == agent_jobs_dir() / job
        assert b'moved-job' in _job_host(target).output(job)[0]
    finally:
        watches._sqlite.close()
    with closing(SQLiteSettingsService(paths.get_sqlite_state_path())) as settings:
        state = settings.load_state()
        assert state.channels['slack::C1'].custom_cwd == state.users['slack::U1'].custom_cwd == str(new / 'project')
    assert not old.exists()


def test_late_media_failure_rolls_back_earlier_stores_and_non_job_target_is_untouched(stopped, monkeypatch):
    old, cfg = stopped
    note_service_home()
    cwd = str(old / 'project')
    sid = standalone('late failure', cwd)
    target = {'kind': 'command', 'state_dir': str(old / 'not-a-job')}
    tasks = ScheduledTaskStore()
    try:
        task = tasks.add_task(session_key='', session_id=sid, prompt='', schedule_type='cron', cron='0 1 * * *',
                              timezone_name='UTC', cwd=cwd, command=['true'], metadata={'watch_target': target})
        with tasks._sqlite.engine.begin() as conn:
            token = media_service.register(conn, scope_id=None, session_id=sid, kind='file', source='agent_reply',
                                           local_path=str(old / 'project/media'))
            # ABORT rolls back only the last statement. The pass must undo all earlier writes.
            conn.exec_driver_sql("CREATE TRIGGER fail_media BEFORE UPDATE OF local_path ON media_objects "
                                 "BEGIN SELECT RAISE(ABORT, 'late failure'); END")
    finally:
        tasks._sqlite.close()
    new = move(old, monkeypatch)
    relocate_home_stores(cfg)
    assert not record(new)['former'][0]['stores_done']
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db, db:
        assert db.execute('SELECT workdir FROM agent_sessions WHERE id=?', (sid,)).fetchone() == (cwd,)
        assert db.execute('SELECT cwd FROM run_definitions WHERE id=?', (task.id,)).fetchone() == (cwd,)
        db.execute('DROP TRIGGER fail_media')
    relocate_home_stores(cfg)
    assert record(new)['former'][0]['stores_done']
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
        row = db.execute('SELECT cwd, metadata_json FROM run_definitions WHERE id=?', (task.id,)).fetchone()
        assert row[0] == str(new / 'project') and json.loads(row[1])['watch_target'] == target
        assert db.execute('SELECT local_path FROM media_objects WHERE token=?', (token,)).fetchone() == (str(new / 'project/media'),)


@pytest.mark.parametrize('site', ['workbench', 'opencode', 'codex', 'transport', 'control', 'probe', 'claude'])
async def test_creation_sites_do_not_recreate_an_uncorrected_former_cwd(stopped, monkeypatch, site):
    from core.agent_auth_service import AgentAuthService
    from core.handlers.session_handler import SessionHandler
    from modules.agents.codex.agent import CodexAgent
    from modules.agents.codex.transport import CodexTransport
    from modules.agents.opencode.session import OpenCodeSessionManager
    from storage.workbench_sessions_service import create_session
    from vibe import claude_config

    def unexpected_launch(*args, **kwargs):
        pytest.fail('continued into backend setup after cwd refusal')

    monkeypatch.setattr(claude_config, 'build_claude_subprocess_env', unexpected_launch)
    monkeypatch.setattr('asyncio.create_subprocess_exec', unexpected_launch)

    old, _ = stopped
    note_service_home()
    new = move(old, monkeypatch)
    monkeypatch.chdir(new)
    cwd = str(old / 'missing')
    # Do not initialize OAuth recovery or any backend. Only exercise cwd admission.
    auth = object.__new__(AgentAuthService)
    auth.controller = SimpleNamespace(config=SimpleNamespace(claude=SimpleNamespace(cwd=cwd)),
                                      session_handler=SimpleNamespace(get_working_path=lambda _: cwd))
    if site == 'probe':
        assert auth._resolve_backend_probe_cwd('claude', prepare=True) == str(new)
    elif site == 'claude':
        class AtPrompt(Exception):
            pass

        async def prompt(context, *, working_path, **kwargs):
            assert working_path == str(new)
            raise AtPrompt

        handler = SimpleNamespace(_build_claude_system_prompt=prompt)
        with pytest.raises(AtPrompt):
            await SessionHandler._create_claude_session(
                handler, context=SimpleNamespace(), composite_key='key', base_session_id='base',
                working_path=cwd, session_key='session', stored_claude_session_id=None, effective_agent=None,
                explicit_model=None, effective_effort=None, launch_inputs=SimpleNamespace(epoch=0, config=None),
                resolved_agent=SimpleNamespace(system_prompt=None, allowed_tools=None, model=None))
    else:
        with pytest.raises(FileNotFoundError) as error:
            if site == 'workbench':
                engine = create_sqlite_engine()
                try:
                    with engine.begin() as conn:
                        create_session(conn, scope_id=None, agent_backend='vibey', workdir=cwd)
                finally:
                    engine.dispose()
            elif site == 'opencode':
                await OpenCodeSessionManager(None, 'opencode').ensure_working_dir(cwd)
            elif site == 'codex':
                CodexAgent._launch_inputs(SimpleNamespace(), cwd)
            elif site == 'transport':
                await CodexTransport(str(new / 'no-executable'), cwd).start()
            else:
                await auth._create_claude_control_client(SimpleNamespace())
        assert error.value.filename == cwd
    assert not old.exists()


async def test_link_selected_copy_serves_its_own_image_and_preserves_revocation(stopped, monkeypatch):
    from vibe import ui_server

    old, cfg = stopped
    note_service_home()
    sid = standalone('upload')
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            files = [materialize_workbench_attachment(conn, scope_id=None, session_id=sid, file_name=f'{n}.png',
                     content_type='image/png', source=BytesIO(b'\x89PNG\r\n\x1a\n' + bytes([n]) * 64)) for n in (1, 2)]
            conn.execute(media_objects.update().where(media_objects.c.token == files[1].token).values(revoked_at='2026-01-01'))
            before = [dict(media_service.get_by_token(conn, f.token)) for f in files]
            refs = conn.execute(select(media_object_references)).all()
    finally:
        engine.dispose()
    new = move(old, monkeypatch, copy=True)
    link = new.with_name('selected')
    link.symlink_to(new, target_is_directory=True)
    monkeypatch.setenv('AVIBE_HOME', str(link))
    note_service_home()
    relocate_home_stores(cfg)
    original = Path(files[0].path)
    destination = new / original.relative_to(old)
    original.write_bytes(b'bytes in the original only')
    engine = create_sqlite_engine()
    try:
        with engine.connect() as conn:
            for f, expected in zip(files, before):
                expected['local_path'] = str(new / Path(f.path).relative_to(old))
                assert media_service.get_by_token(conn, f.token) == expected
            assert conn.execute(select(media_object_references)).all() == refs
        monkeypatch.setattr(ui_server, '_projects_engine', lambda: engine)
        monkeypatch.setattr(ui_server, '_request_can_read_media_row', lambda *_: True)
        sent = []
        def send(path, **_):
            sent.append(Path(path).read_bytes())
            from unittest.mock import Mock
            return Mock(headers={})
        monkeypatch.setattr(ui_server, 'MediaFileResponse', send)
        with ui_server.app.test_request_context('/'):
            await ui_server._registered_media_response(files[0].token)
            assert sent == [destination.read_bytes()] and sent != [original.read_bytes()]
            assert (await ui_server._registered_media_response(files[1].token))[1] == 404
    finally:
        engine.dispose()
