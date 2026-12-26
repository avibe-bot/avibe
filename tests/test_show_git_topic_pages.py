"""The page of a topic has the history every page has, though its Turns are its partner's."""
import asyncio
import os
import subprocess
import time

import pytest

from config import paths
from core import show_git
from core.inbox_events import InboxEventBus
from core.show_git import ShowGitCheckpointService, TurnCheckpointContext
from storage import rooms
from tests.fixtures.checkpoint_git import checkpoint_git as resolved_git  # noqa: F401
from tests.test_partner_topic_talk import create, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401

PERSON = 'ses_main'


def write(page, text, name='src/App.tsx'):
    path = paths.get_show_page_dir(page) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def history(page, name='src/App.tsx'):
    """What stood in the file at each saved state, oldest first, with the first line of its commit."""
    git = ['git', '--git-dir', str(paths.get_show_git_dir(page))]
    if not paths.get_show_git_dir(page).is_dir():
        return []
    rows = subprocess.run([*git, 'log', '--reverse', '--format=%H %s', 'main'], capture_output=True, text=True, check=True).stdout.splitlines()
    return [(subprocess.run([*git, 'show', f'{row.split()[0]}:{name}'], capture_output=True, text=True).stdout, row.partition(' ')[2]) for row in rows]


@pytest.fixture
def pages(talk, monkeypatch, resolved_git):  # noqa: F811
    """A running checkpoint service, and a way to let a Session have a Turn that does something."""
    engine, owner, _ = talk
    monkeypatch.setattr('vibe.permissions.resolve_current_instance_ownership', lambda **_: {'instance_id': None, 'status': 'unbound'})
    monkeypatch.setattr(show_git, 'load_turn_checkpoint_context', lambda *a, **k: TurnCheckpointContext(message_id='m', message='Make it blue'))
    service, bus = ShowGitCheckpointService(resolved_git), InboxEventBus()
    service.start(bus)

    def page(session_id):
        assert owner('POST', f'/api/show-pages/{session_id}/ensure', payload={}).status_code == 200
        return session_id

    async def turn(session_id, *work):
        bus.publish('turn.start', {'session_id': session_id})
        assert await asyncio.wait_for(service.wait_for_turn_start(session_id), 20)
        for step in work:
            step()
        bus.publish('turn.end', {'session_id': session_id})
        for _ in range(2):  # The Turn's own job, then those of its topics' pages.
            await asyncio.wrap_future(service._worker.submit(lambda: None))

    yield engine, owner, service, page, turn
    service.stop()


@pytest.mark.asyncio
async def test_the_page_of_a_topic_has_the_history_of_a_main_chats(pages):
    engine, owner, service, page, turn = pages
    here, there, foreign = page(create(owner, 'main')), page(create(owner, 'main')), page(create(owner))
    page(PERSON)
    rooms = (PERSON, here, there)
    for room in (*rooms, foreign):
        write(room, 'yesterday')
    # Whichever room the Turn works for. The first change does not overwrite the only copy.
    await turn(PERSON, *(lambda room=room: write(room, 'today') for room in rooms))
    want = [('yesterday', 'adopt existing workspace'), ('today', 'Make it blue')]
    assert {room: history(room) for room in rooms} == dict.fromkeys(rooms, want)
    assert history(foreign) == []  # Its own partner keeps that one.
    # What somebody else changed between two Turns is saved before the next one goes on.
    write(here, 'by hand')
    await turn(PERSON, lambda: write(here, 'tomorrow'))
    assert history(here) == [*want, ('by hand', 'out-of-band changes'), ('tomorrow', 'Make it blue')]
    assert history(there) == want


@pytest.mark.asyncio
async def test_a_page_that_was_not_touched_costs_no_git(pages, monkeypatch):
    engine, owner, service, page, turn = pages
    here = page(create(owner, 'main'))
    await turn(PERSON)
    await turn(PERSON)  # The first save writes the pointer to the history into the workspace.
    asked, repository = [], service._repository
    monkeypatch.setattr(service, '_repository', lambda session_id: asked.append(session_id) or repository(session_id))
    await turn(PERSON)
    assert here not in asked
    write(here, 'cache', 'node_modules/one/index.js')
    await turn(PERSON)
    before = asked.count(here)
    write(here, 'more cache', 'node_modules/one/index.js')
    await turn(PERSON)
    assert asked.count(here) == before
    old = write(here, 'new')
    os.utime(old, (1, 1))  # As a copy that keeps the old time.
    await turn(PERSON)
    assert asked.count(here) > before and history(here)[-1] == ('new', 'out-of-band changes')
    old.unlink()
    await turn(PERSON)
    assert history(here)[-1][0] == ''
    # The clock was set back after the last save: what is new carries an older time than that save.
    ahead = time.time_ns() + 3600 * 10**9
    os.utime(paths.get_show_git_dir(here) / show_git.TOPIC_PAGE_SAVED, ns=(ahead, ahead))
    await turn(PERSON, lambda: write(here, 'after the clock'))
    assert history(here)[-1][0] == 'after the clock'


@pytest.mark.asyncio
async def test_a_page_changed_only_between_turns_is_packed_after_the_next(pages, monkeypatch):
    """Its state is saved at the start, and nothing is new at the end. Without the end's word its history grew without limit."""
    engine, owner, service, page, turn = pages
    here, packed = page(create(owner, 'main')), []
    monkeypatch.setattr(show_git.ShowGitRepository, 'maintain', lambda repo: packed.append(repo.session_id))
    monkeypatch.setattr(show_git, 'MAINTENANCE_QUIET_SECONDS', 0)

    async def packed_in(*work):
        packed.clear()
        await turn(PERSON, *work)
        await asyncio.wait_for(asyncio.wrap_future(service._maintenance.submit(lambda: None)), 20)
        return packed.count(here)

    await turn(PERSON)
    await turn(PERSON)
    assert await packed_in() == 0
    write(here, 'by hand')
    assert await packed_in() == 1 and history(here)[-1] == ('by hand', 'out-of-band changes')


def test_which_pages_are_asked_for_by_what_is_open_now(pages):
    """In every Turn of a partner: never by all the topics or pages there have been, and not at all for other Sessions."""
    engine, owner, service, page, turn = pages
    here, away, bare = page(create(owner, 'main')), page(create(owner, 'main')), create(owner, 'main')
    assert owner('DELETE', f'/api/sessions/{away}').get_json()['status'] == 'archived'
    with engine.connect() as conn:
        assert rooms.topic_pages(conn, PERSON) == [here] and rooms.topic_pages(conn, 'sesplain00000') == []
        plan = [row[3] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + rooms.TOPIC_PAGES, ('agent',))]
    assert not [step for step in plan if step.startswith('SCAN')], plan
    assert any('status=? AND visibility=?' in step for step in plan) and any('session_id=?' in step for step in plan), plan
