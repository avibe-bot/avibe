"""Codex draws by itself, and its picture hangs on its last message, which nobody reads where the Session speaks with ``vibe send``.

Found on 2026-12-30 before that became the way of every program: he would have read "here it is", and seen no picture.
"""
import re
from dataclasses import replace
from types import SimpleNamespace

import pytest

from core import closing_slip
from core.message_output import terminal_turn_output
from storage import turn_speech
from tests.test_one_slip_for_all import world  # noqa: F401
from tests.test_other_backends_speak import asks, chat, management_http, partner, submit, talk  # noqa: F401
from tests.test_partner_topic_talk import create, send
from tests.two_rooms import begin, step

PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 64
SLIP = '{"doing": {"cat": "drawn"}}'


@pytest.fixture
def drawn(tmp_path):
    """The link Codex' picture hangs with, and the pictures by themselves."""
    (tmp_path / 'cat.png').write_bytes(PNG)
    link = f"![generated image]({(tmp_path / 'cat.png').as_uri()})"
    return SimpleNamespace(link=link, alone=f'Generated image:\n\n{link}')


def _ends(world, drawn, context, final):  # noqa: F811
    return world.ending(context, '\n\n'.join(filter(None, (final, drawn.link))), replace(terminal_turn_output(), metadata={closing_slip.DRAWN: drawn.alone}))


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
    (None, 'Here it is.', ['Here it is.\n\nP']), (None, '', ['P']), (None, SLIP, ['P']), (None, f'Here it is.\n{SLIP}', ['Here it is.\nP']),
])
async def test_what_codex_has_drawn_is_seen(world, drawn, word, final, seen):  # noqa: F811
    context = world.turn(text='Draw a cat', told=False)
    if word:
        assert (await submit(asks(world.chat.sid, message=word.replace('LINK', drawn.link))))['ok']
    evidence = await _ends(world, drawn, context, final)
    assert _page(world) == seen and world.lines() == []  # And nobody is asked for it.
    assert 'generated image' not in repr(evidence)
    assert 'cat' in world.in_hand() or SLIP not in final
    if word is None:  # It answers him.
        his = next(row for row in world.chat.owner('GET', f'/api/sessions/{world.chat.sid}/messages').get_json()['messages'] if row['text'] == 'Draw a cat')
        assert world.look('SELECT answers FROM agent_messages WHERE sender_turn_id=?', 'turn_one') == [(his['number'],)]


@pytest.mark.asyncio
async def test_drawn_behind_the_line_it_follows_the_word_said_there(world, drawn):  # noqa: F811
    await world.ending(world.turn(told=False), 'I shall draw it.')
    row = world.look("SELECT id FROM message_deliveries WHERE session_id=? AND state='queued' AND dedupe_key LIKE 'closing_net:%'", world.chat.sid)
    assert len(row) == 1
    from storage import message_deliveries as store

    with world.chat.engine.connect() as conn:
        delivery = store.get_delivery(conn, row[0][0])
    context = world.turn('turn_two', delivery=delivery, told=False)
    assert (await submit(asks(world.chat.sid, message='Here it is.')))['ok']
    await _ends(world, drawn, context, 'Done.')
    assert _page(world) == ['Here it is.', 'Generated image:\n\nP'] and world.lines() == []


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


@pytest.mark.asyncio
async def test_they_follow_a_partner_into_the_topic_where_it_spoke(talk, partner, drawn):  # noqa: F811
    engine, owner, wakes = talk
    bot, _ = partner
    topic = create(owner)
    send(owner, topic, 'Draw a cat', key='q')
    tid = await begin(engine, wakes.pop(), 'turn_q')
    with engine.connect() as conn:
        assert turn_speech.marked(conn, tid)
    await step(engine, tid, 'say', address=topic, words='Here it is.', person=bot.session_id)
    assert closing_slip.bring_out(engine, bot.session_id, tid, 'I told him.', drawn.alone)
    with engine.connect() as conn:
        rows = conn.exec_driver_sql("SELECT session_id, content_text FROM messages WHERE author='agent' AND type='result' ORDER BY created_at").all()
    assert [row[0] for row in rows] == [topic, topic] and rows[0][1] == 'Here it is.' and '/api/media/' in rows[1][1]
