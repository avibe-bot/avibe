"""Codex draws by itself, and its picture hangs on its last message, which nobody reads where the Session speaks with ``vibe send``.

Found on 2026-12-30 before that became the way of every program: he would have read "here it is", and seen no picture.
"""
import re
from dataclasses import replace

import pytest

from core import closing_slip, speech
from core.message_output import terminal_turn_output
from storage import message_deliveries as store, turn_speech
from tests.test_app_rooms import bind
from tests.test_closing_slip import _in_a_room
from tests.test_one_slip_for_all import world  # noqa: F401
from tests.test_other_backends_speak import asks, chat, management_http, partner, submit, talk  # noqa: F401
from tests.test_partner_topic_talk import create, send
from tests.two_rooms import begin, step

PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 64
SLIP = '{"doing": {"cat": "drawn"}}'


@pytest.fixture
def drawn(tmp_path):
    """What Codex hands over with its last message."""
    (tmp_path / 'cat.png').write_bytes(PNG)
    link = f"![generated image]({(tmp_path / 'cat.png').as_uri()})"
    return closing_slip.Drawn('', link, f'Generated image:\n\n{link}')


def _ends(world, drawn, context, final):  # noqa: F811
    drawn = replace(drawn, said=final)
    return world.ending(context, drawn.below(final), replace(terminal_turn_output(), metadata={closing_slip.DRAWN: drawn}))


def _page(world):  # noqa: F811
    """What stands in his chat, with P where he sees a picture."""
    rows = world.chat.owner('GET', f'/api/sessions/{world.chat.sid}/messages').get_json()['messages']
    return [re.sub(r'!\[[^]]*\]\(/api/media/[^)]+\)', 'P', row['text']) for row in rows if row['author'] == 'agent' and row['type'] == 'result']


@pytest.mark.asyncio
@pytest.mark.parametrize('word, final, seen', [
    ('Here it is.', 'I told him.', ['Here it is.', 'Generated image:\n\nP']), ('Here it is.', '', ['Here it is.', 'Generated image:\n\nP']),
    ('Here it is.', SLIP, ['Here it is.', 'Generated image:\n\nP']),
    # It has shown the picture itself.
    ('Here it is. LINK', 'I told him.', ['Here it is. P']),
    # Told nothing, he has the last message as he would always have had it, and at once.
    (None, 'Here it is.', ['Here it is.\n\nP']), (None, '', ['Generated image:\n\nP']), (None, SLIP, ['Generated image:\n\nP']), (None, f'Here it is.\n{SLIP}', ['Here it is.\n\nP']),
    (None, '<silent>He waits.</silent>', ['Generated image:\n\nP']),
])
async def test_what_codex_has_drawn_is_seen(world, drawn, word, final, seen):  # noqa: F811
    context = world.turn(text='Draw a cat', told=False)
    if word:
        assert (await submit(asks(world.chat.sid, message=word.replace('LINK', drawn.rest))))['ok']
    evidence = await _ends(world, drawn, context, final)
    assert _page(world) == seen and world.lines() == []  # And nobody is asked for it.
    assert 'generated image' not in repr(evidence)
    assert 'cat' in world.in_hand() or SLIP not in final
    if word is None:  # It answers him.
        his = next(row for row in world.chat.owner('GET', f'/api/sessions/{world.chat.sid}/messages').get_json()['messages'] if row['text'] == 'Draw a cat')
        assert world.look('SELECT answers FROM agent_messages WHERE sender_turn_id=?', 'turn_one') == [(his['number'],)]


async def _behind_the_line(world, first='I shall draw it.'):  # noqa: F811
    await world.ending(world.turn(told=False), first)
    assert len(world.lines()) == 1 and _page(world) == []
    with world.chat.engine.connect() as conn:
        [row] = conn.exec_driver_sql("SELECT * FROM message_deliveries WHERE session_id=? AND state='queued' AND dedupe_key LIKE 'closing_net:%'", (world.chat.sid,)).mappings().all()
    return world.turn('turn_two', delivery=dict(row), told=False)


@pytest.mark.asyncio
@pytest.mark.parametrize('word, final, seen', [
    ('Here it is.', 'Done.', ['Here it is.', 'Generated image:\n\nP']), (None, 'Here it is.', ['Here it is.\n\nP']), (None, '', ['Generated image:\n\nP']), (None, SLIP, ['Generated image:\n\nP']),
])
async def test_drawn_behind_the_line_for_lost_words(world, drawn, word, final, seen):  # noqa: F811
    """He never reads what stood before the line: the picture came later, and says more."""
    context = await _behind_the_line(world)
    if word:
        assert (await submit(asks(world.chat.sid, message=word)))['ok']
    await _ends(world, drawn, context, final)
    assert _page(world) == seen and world.lines() == []


@pytest.mark.asyncio
async def test_a_note_behind_a_picture_it_has_shown_is_not_for_him(world, drawn):  # noqa: F811
    from tests.test_other_backends_speak import joins

    context = world.turn(text='Draw a cat', told=False)
    assert (await submit(asks(world.chat.sid, message=f'Here it is. {drawn.rest}')))['ok']
    joins(world.chat, 'turn_one', 'Thanks, no need to reply')
    await _ends(world, drawn, context, 'He says thanks, so I send nothing.')
    assert _page(world) == ['Here it is. P'] and len(world.lines()) == 1  # Asked once, like any other end.


@pytest.mark.asyncio
async def test_said_before_a_cut_and_drawn_after_it(world, drawn, monkeypatch):  # noqa: F811
    """The Turn went on after a wait for the quota: one piece of work."""
    from storage import message_revisions

    real = message_revisions.goes_on_from
    monkeypatch.setattr(message_revisions, 'goes_on_from', lambda conn, turn: {'turn_one'} if turn == 'turn_two' else real(conn, turn))
    context = world.turn(text='Draw a cat', told=False)
    assert (await submit(asks(world.chat.sid, message='I am drawing it.')))['ok']
    await world.ending(context, '')
    second = world.turn('turn_two', text='go on', told=False)
    with world.chat.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE messages SET author='harness' WHERE content_text='go on'")
    await _ends(world, drawn, second, 'Done.')
    assert _page(world) == ['I am drawing it.', 'Generated image:\n\nP'] and world.lines() == []


@pytest.mark.asyncio
async def test_a_source_it_names_is_written_out(world, drawn):  # noqa: F811
    from core.citations import CitationSource, register_citations
    from tests.test_codex_citations import GUIDE_URL, marker

    text, sources = register_citations(f"Drawn after this.{marker('turn0view0')}", {'turn0view0': CitationSource(ref_id='turn0view0', url=GUIDE_URL, title='T')}, unresolved_label='source')
    mine = replace(drawn, said=text)
    await world.ending(world.turn(told=False), mine.below(text), replace(terminal_turn_output(), metadata={closing_slip.DRAWN: mine}), citations=sources)
    assert _page(world) == [f'Drawn after this. [developers.openai.com]({GUIDE_URL})\n\nP']


@pytest.mark.asyncio
async def test_what_he_asked_after_the_word_is_answered_with_them(world, drawn):  # noqa: F811
    from tests.test_other_backends_speak import joins

    context = world.turn(told=False)
    assert (await submit(asks(world.chat.sid, message='I am at it.')))['ok']
    joins(world.chat, 'turn_one', 'And how large is it?')
    await _ends(world, drawn, context, 'It is 64 pixels wide.')
    assert _page(world) == ['I am at it.', 'It is 64 pixels wide.\n\nP'] and world.lines() == []


@pytest.mark.asyncio
async def test_a_turn_without_pictures_ends_as_ever(world):  # noqa: F811
    await world.ending(world.turn(told=False), 'Here it is.')
    assert _page(world) == [] and len(world.lines()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('word, seen', [(None, []), ('The picture of today.', ['The picture of today.', 'Generated image:\n\nP'])])
async def test_where_a_task_began_the_turn_they_follow_a_word_and_come_with_nothing_else(world, drawn, word, seen):  # noqa: F811
    context = world.turn(told=False)
    with world.chat.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE messages SET author='harness' WHERE session_id=?", (world.chat.sid,))
    if word:
        assert (await submit(asks(world.chat.sid, message=word)))['ok']
    await _ends(world, drawn, context, 'Drawn.')
    assert _page(world) == seen and world.lines() == []


ADMIN, STRANGER, GROUP = 'telegram::user::7', 'telegram::user::99', 'telegram::channel::-100123'


@pytest.mark.asyncio
@pytest.mark.parametrize('asked, spoke, place', [
    ('topic', ['topic'], 'topic'), ('topic', ['main'], 'topic'), ('topic', ['topic', 'main'], 'topic'), ('main', ['main'], 'main'), ('main', ['main', 'topic'], 'topic'),
    # Of several rooms nobody can tell for which one it was drawn. Strangers never see it, wherever it spoke last.
    ('topic', ['topic', GROUP], 'topic'), ('topic', ['topic', STRANGER], 'topic'), ('topic', ['topic', ADMIN], 'topic'), ('main', ['main', GROUP], 'main'),
    # He reads "here it is" in the group, and the picture in his own chat.
    (GROUP, [GROUP], 'main'), (GROUP, [], 'main'), (ADMIN, [ADMIN], ADMIN), (ADMIN, ['main'], ADMIN),
    # A Task began the Turn.
    (None, ['topic'], 'topic'), (None, ['main'], 'main'), (None, ['main', 'topic'], 'topic'), (None, [ADMIN], ADMIN), (None, [GROUP, 'main'], 'main'),
    (None, [GROUP], None), (None, [STRANGER], None), (None, [], None),
])
async def test_a_partner_that_draws_shows_it_where_fewest_read(talk, partner, drawn, asked, spoke, place):  # noqa: F811
    from core.im_reply import parse_room

    engine, owner, wakes = talk
    bot, _ = partner
    rooms = {'topic': create(owner), 'main': bot.session_id}
    bind(engine, ADMIN, handle=bot.handle)
    if asked and '::' in asked:
        how = _in_a_room('admin', asked)
        with engine.begin() as conn:
            wake = store.insert_delivery(conn, delivery_id=store.new_delivery_id(), session_id=bot.session_id, state='queued', priority='p1', dispatch_text='Draw a cat', snapshot=store.message_snapshot(
                scope_id=None, session_id=bot.session_id, platform='avibe', author='harness', source='harness', message_type='harness', text='Draw a cat', author_name=how['author_name'], metadata=how['metadata']))
    else:
        send(owner, rooms[asked or 'main'], 'Draw a cat', key='q')
        wake = wakes.pop()
    tid = await begin(engine, wake, 'turn_q')
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE scope_settings SET role='admin' WHERE scope_id=?", (ADMIN,))
        if not asked:
            conn.exec_driver_sql("UPDATE messages SET author='harness' WHERE author='user'")
    for n, room in enumerate(spoke):
        if room in rooms:
            await step(engine, tid, f'say{n}', address=rooms[room], words=f'Here it is, {n}.', person=bot.session_id)
            continue
        with engine.begin() as conn:
            row = speech._keep(conn, bot.session_id, None, f'Something else, {n}.', tid, None, 'telegram', app_room=parse_room(room))
            conn.exec_driver_sql("UPDATE messages SET metadata_json=json_set(metadata_json,'$.carried',json('{\"ok\":true}')) WHERE id=?", (row['id'],))
            conn.exec_driver_sql("UPDATE agent_messages SET sender_turn_id=? WHERE room_message_id=?", (tid, row['id']))
    with engine.connect() as conn:
        found = closing_slip.undrawn(conn, bot.session_id, tid, 'I told him.', drawn)
    assert (found and (found.address, found.words, found.app)) == (place and (rooms.get(place, place).removeprefix('ses_'), drawn.alone if spoke else drawn.below('I told him.'), place == ADMIN))


@pytest.mark.asyncio
async def test_he_sees_it_in_the_topic(talk, partner, drawn):  # noqa: F811
    engine, owner, wakes = talk
    bot, _ = partner
    topic = create(owner)
    send(owner, topic, 'Draw a cat', key='q')
    tid = await begin(engine, wakes.pop(), 'turn_q')
    await step(engine, tid, 'say', address=topic, words='Here it is.', person=bot.session_id)
    assert closing_slip.bring_out(engine, bot.session_id, tid, 'I told him.', drawn)
    with engine.connect() as conn:
        rows = conn.exec_driver_sql("SELECT session_id, content_text FROM messages WHERE author='agent' AND type='result' ORDER BY created_at").all()
    assert [row[0] for row in rows] == [topic, topic] and rows[0][1] == 'Here it is.' and '/api/media/' in rows[1][1]
