"""The last text of a Turn is a slip for the system. Prose in it that reached nobody comes back once, and never costs
the Turn anything: its work was done.

Owner's yes 2026-12-27 10:16; the checks are the gate deputy's (letter 9866).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import re

import pytest

from core import closing_slip, speaking_texts
from core.show_session_events import SHOW_TRIGGER_KIND
from core.agent_core.ai.provider import Done, ProviderError
from core.speaking_texts import unheard_line
from storage import message_deliveries, turn_speech
from storage.agent_transcript import last_response
from storage.rooms import address_of
from core.agent_core.messages import ToolCallBlock
from tests.agent_core.fakes import assistant
from tests.test_vibey_agent import (  # noqa: F401
    _SCOPES, _Harness, _insert_session, _turn, engine, published, session, speech_partner,
)

SID = 'ses_main'
SLIP = '{"doing": "the quote", "did": "read the letter"}'


DOING = {'doing': 'the quote', 'did': 'read the letter'}


@pytest.mark.parametrize('said,facts,prose', [
    ('', {}, ''), ('  \n', {}, ''), ('{}', {}, ''), (SLIP, DOING, ''), (f'```json\n{SLIP}\n```', DOING, ''),
    ('Answered.', {}, 'Answered.'), ('["a", "list"]', {}, '["a", "list"]'), ('See {this} and {"a": 1}.', {}, 'See {this} and {"a": 1}.'),
    (f'It is done.\n\n{SLIP}', DOING, 'It is done.'), (f'{SLIP}\nAnything else?', DOING, 'Anything else?'),
    (f'Done.\n```json\n{SLIP}\n```\nBye.', DOING, 'Done.\nBye.'),
    # Two in one text: the later key counts, of the plans each for itself.
    ('{"doing": "a", "next": {"x": null, "y": {"at": "1"}}}\n{"doing": "b", "next": {"y": {"at": "2"}}}',
     {'doing': 'b', 'next': {'x': None, 'y': {'at': '2'}}}, ''),
    # A broken key takes nothing else with it. A wait nobody can read is kept to be told of: the Session would sleep on it.
    ('{"doing": 3, "did": "two\\nlines", "next": {"a": {"at": "10:00"}, "b": null, "c": 4, " ": {}}, "mood": "good"}',
     {'did': 'two lines', 'next': {'a': {'at': '10:00'}, 'b': None, 'c': 4}}, ''),
    ('{"next": ["a list"]}', {'next': {'next': ['a list']}}, ''), ('{"next": []}', {}, ''),
    # An answer that is JSON is an answer, fenced or not, also where one of our keys stands inside.
    ('{"answer": 42}', {}, '{"answer": 42}'), ('```json\n{"answer": 42}\n```', {}, '```json\n{"answer": 42}\n```'),
    # Behind words on the same line, in the ninth line as in the first, and with a line break in a string.
    ('Done. {"did": "private"}', {'did': 'private'}, 'Done.'),
    ('\n'.join(f'{n}\n{{"did": "private {n}"}}' for n in range(12)), {'did': 'private 11'}, '\n'.join(map(str, range(12)))),
    ('{"did": "one\ntwo"}', {'did': 'one two'}, ''),
    ('{"did": "half \\ud83d", "next": {"\\ud83d": null}}', {'did': 'half ?', 'next': {'?': None}}, ''),
    ('{"doing": null}', {'doing': ''}, ''), ('{"doing": ""}', {'doing': ''}, ''),
    # What stands inside an answer is the answer's. Behind it a slip is one again.
    ('{"answer": {"next": {"a": null}}, "did": "x"}', {}, '{"answer": {"next": {"a": null}}, "did": "x"}'),
    ('[{"did": "x"}, {"next": {"a": null}}]', {}, '[{"did": "x"}, {"next": {"a": null}}]'),
    *((f'[{first}, {{"next": {{"a": null}}}}]', {}, f'[{first}, {{"next": {{"a": null}}}}]') for first in ('1', '-2.5', 'true', 'false', 'null', '[]')),
    (f'- [ ] one [1]\n- [x] two\n{SLIP}', DOING, '- [ ] one [1]\n- [x] two'),
    ('{"answer": {"did": "y"}}\n{"did": "x"}', {'did': 'x'}, '{"answer": {"did": "y"}}'),
    ('Is {this} it? {"a', {}, 'Is {this} it? {"a'), 
    ('Sent.\n{}', {}, 'Sent.'), ('```json\n{}\n```', {}, ''), ('An empty {} here', {}, 'An empty {} here'),
])
def test_a_text_is_parted_into_its_slip_and_its_words(said, facts, prose):
    assert closing_slip.read(said) == closing_slip.Slip(facts, prose)


def test_what_is_copied_from_the_example_is_nobodys_matter():
    """Grok 4.6 wrote the slip of the prompt as its own."""
    shown = speaking_texts.speaking_section('main', topics=True, slip=True)
    example = shown[shown.index('{"doing"'):shown.index('\ndoing: each')]
    assert json.loads(example)['doing']['rc36'] == 'signing the Mac build' and closing_slip.read(example) == closing_slip.Slip({'matters': {}}, '')
    assert closing_slip.read(example.replace('"doing": {', '"doing": {"roof": "at it", ')).facts == {'matters': {'roof': 'at it'}}
    # Who really had the test machine ends it with these very words, and somebody waits for that.
    mine = {'test machine': {'done': 'free again'}, 'roof': 'at it'}
    waits = {'dark cards': {'after': 'sesabc1234567/x', 'message': 'go'}}
    assert closing_slip.read(json.dumps({'doing': mine, 'next': waits})).facts == {'matters': mine, 'next': waits}


@pytest.mark.parametrize('said,prose', [
    # Cut off, also inside its first key: nobody is shown a half, and none is taken.
    ('{"doing": ', ''), ('Sent.\n{"doing": "the quo', 'Sent.'), ('Sent.\n```json\n{"next": {"a": {"at":', 'Sent.'), ('Sent.\n{"doi', 'Sent.'), ('Sent.\n```json\n{', 'Sent.'),
    # Behind a bracket that stays open it may be part of an answer: it is not taken, and not cut out of the words.
    ('Look: {"a": [1, {"did": "x"}', 'Look: {"a": [1, {"did": "x"}'), ('In [0, 10) it is.\n{"did": "x"}', 'In [0, 10) it is.\n{"did": "x"}'),
    # A fence bounds what stands in it, also without its last bracket.
    ('```json\n{"did": "a"\n```\nIt is 42.', 'It is 42.'), ('{"did": "a",}\nIt is 42.', 'It is 42.'), ('It is 42.\n```json\n{"did": "a" "next": {"x": null}}\n```', 'It is 42.'), ('{"did": "a",}', ''),
])
def test_a_slip_nobody_can_read_eats_no_answer_and_is_told(said, prose):
    assert closing_slip.read(said) == closing_slip.Slip({}, prose, broken=True)


@pytest.mark.parametrize('final', [
    '```json' + '\n' * 100_000 + 'x', '```json\n{"did":\n```\n' * 40_000, '{"a":\n' * 100_000, '[[' * 200_000, '{"a": {"did": 1}}\n' * 50_000, '{"did": 1}\n' * 50_000, '{"next": {"a": null}}' * 50_000, '{"did": "' + '\\"' * 300_000, '{"did": ' * 50_000 + '}' * 50_000,
    ('{"did":' + ' ' * 50) * 10_000, '{ ' * 100_000, '```\n' * 100_000, '{"did": x}' * 50_000, '\n'.join(f'{{"next": {{"p{n}": null}}}}' for n in range(30_000)),
    '{"next": "/a"}\n' * 50_000, '{"next": 1}\nx\n' * 50_000, '{}\n' * 50_000, '\n'.join(f'{{"next": {{"p{n}": {{"at": "1"}}}}}}' for n in range(30_000)), '{"next": ' * 20_000 + '{}' + '}' * 20_000, '.{"did": "x"}' * 50_000, '{"did": "x"}\n---\n[Go] ' * 20_000, '{"a":' * 10_000, '[' * 100_000, '{' * 50_000, '{"doing": "' + 'x' * 1_000_000 + '"}', 'word ' * 200_000,
    '{"next": {' + ' '.join(f'"p{n}": null' for n in range(20_000)) + ' x}}', '{"next": {' + ' '.join(f'"p{n}": null' for n in range(26)) + ' x}}',
    *(f"vibe send main <<'M'\nIt is 42.\n{end}" for end in ('M' + ' ' * 200_000 + 'x', 'M' + ' ' * 100_000 + '\n' + ' ' * 100_000 + 'x', 'M' + '\n' * 200_000 + 'x', 'M  \n' * 50_000 + 'x', '\n' * 200_000)),
    '```sh' + ' \n' * 100_000 + 'vibe send', 'vibe send ' + 'a' * 200_000, 'vibe send main <<' + 'M' * 200_000])
def test_no_final_message_can_harm_the_end_of_a_turn(final):
    """Its own processor time: less than a second for the worst of these. A real slip takes 12 µs."""
    import time

    begun = time.thread_time()
    closing_slip.read(final)
    closing_slip.by_habit(final)
    closing_slip.by_habit(f'Words.\n{final}')
    closing_slip.last_words(final, slip=False)
    closing_slip._in_its_command(final, 'main')
    assert time.thread_time() - begun < 8  # A walk that goes back over it takes minutes; a slow runner needed 2.


@pytest.fixture
def slip(engine, speech_partner, monkeypatch):  # noqa: F811
    from core.services import who

    monkeypatch.setattr(who, 'hidden_bot_session_ids', lambda *_, **__: set())
    """On, for a partner that reads the words. These Sessions have no Bot, so what their prompt says is told here."""
    monkeypatch.setattr(speaking_texts, 'asks_for_a_slip', lambda system: True)
    with engine.begin() as conn:
        turn_speech.set_slip(conn, True)


def _sent(engine, turn_id, *, room):  # noqa: F811
    """What the Turn has said: a word in the chat, or a letter to another Session."""
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO agent_messages (room_message_id, sender_session_id, receiver_session_id, wished, held_state, reply_wanted, created_at, sender_turn_id)"
            " VALUES (?, ?, ?, 'room', 'room', 0, ?, ?)", ('msg_said' if room else None, SID, SID if room else 'sesk8m4q2p7x', '9999-12-27T00:00:00Z', turn_id))


def _is_the_line(text):
    """To the chat of this Session; where his message has a number, to that one."""
    before, after = unheard_line('HERE').split('HERE')
    return re.fullmatch(re.escape(before + address_of(SID)) + r'(/\d+)?' + re.escape(after), text) is not None


def _kept(engine):  # noqa: F811
    """What is kept of the slip of each Turn that had one, in their order."""
    with engine.connect() as conn:
        return [json.loads(row)[closing_slip.TAKEN] for row in conn.exec_driver_sql(
            "SELECT terminal_evidence_json FROM session_turns WHERE json_type(terminal_evidence_json, '$.closing') IS NOT NULL ORDER BY created_at, id").scalars()]


def _inputs(harness):
    return [''.join(getattr(block, 'text', '') for block in message.content) for message in harness.provider.requests[-1].messages
            if type(message).__name__ == 'UserMessage']


ASKED = dict(message_kind='original')
ON_HIS_PAGE = dict(author='harness', author_name=next(iter(SHOW_TRIGGER_KIND.values())))
FROM_A_TASK = dict(author='harness', author_name='scheduled', metadata={'scheduled_provenance': {'platform_specific': {'task_trigger_kind': 'scheduled'}}})


@pytest.mark.parametrize('switched_on', [True, False])
@pytest.mark.parametrize('how,said,final,comes_back', [
    (ASKED, None, 'It is 42.', True),
    (ASKED, None, f'It is 42.\n{SLIP}', True),
    # Codex, 2026-12-30: "without running any tools" was obeyed with a bare slip, and he was told nothing.
    (ASKED, None, SLIP, True),
    (ASKED, None, '{}', 'slip'),
    (ASKED, None, '', 'slip'),
    (ASKED, None, '<silent>He said thanks.</silent>', 'slip'),
    (ASKED, 'room', SLIP, False),
    (ASKED, 'letter', SLIP, True),
    (FROM_A_TASK, None, SLIP, False),
    (ASKED, 'room', 'Answered.', False),
    # Product, 10:18: he asked, the work went to a Session, and he hears nothing of it.
    (ASKED, 'letter', 'I have asked X, back in an hour.', True),
    # A comment on a Show Page is answered on the page. An answer from before he asked is none, nor is a note beside the work.
    (ASKED, 'page', 'Answered on the page.', False),
    (ASKED, 'older page', 'It is 42.', True),
    (ON_HIS_PAGE, None, 'It is 42.', True),
    (ON_HIS_PAGE, 'page', 'Answered on the page.', False),
    (ASKED, 'note on a page', 'It is 42.', True),
    # Nobody asked: there a silent end is the rule (Product, 2026-12-29).
    (FROM_A_TASK, 'letter', 'Handed on.', False),
    (FROM_A_TASK, None, 'Nothing new.', False),
])
async def test_who_asked_and_was_told_nothing_is_asked_about_once(engine, slip, tmp_path, published, how, said, final, comes_back, switched_on):  # noqa: F811
    """With the switch of the slip and without it. Then what looks like one is an answer: this Session never wrote any, and an
    end without words says that there is nothing to say. Here it answers the line with words again, so he is shown the first ones; and
    none where the first end had none: that was silence, and the later words are its reasons (Product, 2026-12-31)."""
    comes_back = comes_back is True or comes_back == 'slip' and switched_on
    with engine.begin() as conn:
        turn_speech.set_slip(conn, switched_on)
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(final))], [Done(assistant('I said it is 42.'))]], session_id=SID)
    request = harness.request('What is it?', **how)
    tid = _turn(request.context)
    if said and said.endswith('page'):
        with engine.begin() as conn:
            conn.exec_driver_sql("INSERT INTO show_session_events (id, session_id, event_type, actor, scope, anchor_json, payload_json, created_at) "
                                 "VALUES ('evt', ?, 'assistant.mark.created', 'assistant', 'default', '{}', ?, ?)",
                                 (SID, json.dumps({'body': '42', **({} if said.startswith('note') else {'replyTo': 'show_evt_1'})}),
                                  '2026-12-01T00:00:00Z' if said.startswith('older') else '9999-12-27T00:00:00Z'))
    elif said:
        _sent(engine, tid, room=said == 'room')
    await harness.agent.handle_message(request)
    assert len(harness.provider.requests) == (2 if comes_back else 1)
    if comes_back:
        assert _is_the_line(_inputs(harness)[-1])
    [terminal] = harness.controller.terminals
    assert not terminal['is_error'] and not harness.rows('notify') and not harness.rows('error')
    words = closing_slip.last_words(final, slip=True) if switched_on else final
    assert [row['content_text'] for row in harness.rows('result')] == ([words] if comes_back and words else [])
    # Neither a slip nor the line stands in the chat, on the page or in any event.
    assert not (switched_on and '"doing"' in repr(published)) and 'nobody reads' not in repr(published)


def test_the_look_for_an_answer_on_a_page_goes_by_the_page(engine):  # noqa: F811
    with engine.connect() as conn:
        plan = [row[3] for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + closing_slip.PAGE_ANSWER, dict(pages='["a", "b"]', begun='2026'))]
    assert any('ix_show_session_events_session_created (session_id=? AND created_at>?)' in step for step in plan), plan
    assert not any('SCAN e' in step or 'TEMP' in step for step in plan), plan


async def test_who_has_not_read_the_words_yet_is_left_alone(engine, slip, tmp_path, monkeypatch):  # noqa: F811
    """A prompt still cached from before asks for no slip, and every silent Turn would end in prose."""
    monkeypatch.setattr(speaking_texts, 'asks_for_a_slip', lambda system: False)
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('Nothing new, so I told nobody.'))]], session_id=SID)
    await harness.agent.handle_message(harness.request('Look', **FROM_A_TASK))
    assert len(harness.provider.requests) == 1


@pytest.mark.parametrize('topics', [False, True])
def test_a_partner_reads_that_its_user_reads_what_it_has_in_hand(topics):
    """Any other Session has no page that says what it has in hand."""
    partner, other = (speaking_texts.speaking_section(handle, topics=topics, slip=True) for handle in ('product', None))
    clause = ", in your user's language; they read this and next on your page"
    assert partner.count(f'doing: each matter you have in hand, by name{clause}. It stands until') == 1
    assert clause not in other and 'doing: each matter you have in hand, by name. It stands until' in other
    assert clause not in speaking_texts.speaking_section('product', topics=topics)


@pytest.mark.parametrize('topics', [False, True])
def test_the_words_take_the_place_of_two_sentences_and_change_nothing_else(topics):
    from core.system_prompt_injection import BotPromptInfo, build_system_prompt_blocks

    def blocks(**facts):
        bot = BotPromptInfo(handle='product', display_name='P', session_id='ses_product', **{
            name: '' for name in BotPromptInfo.__dataclass_fields__ if name not in ('handle', 'display_name', 'session_id')})
        return {block.module_id: block.text for block in build_system_prompt_blocks(
            backend='vibey', folder_blocks=[], bot=bot, speaks_by_send=True, topics=topics, **facts)}

    before, after = blocks(), blocks(slip=True)
    assert before.keys() == after.keys()
    changed = {name for name in before if before[name] != after[name]}
    assert changed <= {'base-capabilities-body', 'harness-agents-prompt'} and 'base-capabilities-body' in changed
    body = after['base-capabilities-body']
    assert speaking_texts.asks_for_a_slip(body) and not speaking_texts.asks_for_a_slip(before['base-capabilities-body'])
    assert 'is lost' not in body and '{{' not in body
    example = json.loads(body[body.index('{"doing"'):body.index('\ndoing: ')])
    assert set(example) == {'doing', 'next'} and closing_slip.by_habit(json.dumps(example))  # What it shows is a slip.


EXPLAINED = f'Only partners are asked for it. It looks like this:\n\n```\n{SLIP}\n```\n\nIt is off here.'
BUTTONS = '\n---\n[Go] | [Stop]'


def _wrote_slips(engine, session_id, seq=None, metadata=None):  # noqa: F811
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO messages (id, session_id, platform, author, source, type, content_text, content_json, metadata_json, context_seq, created_at, updated_at) "
            "VALUES (?, ?, 'avibe', 'agent', 'agent', 'assistant', '', '{}', ?, ?, '2026-12-28T00:00:00Z', '2026-12-28T00:00:00Z')",
            (f'msg_old_{session_id}_{seq}', session_id, metadata or json.dumps({closing_slip.TAKEN: {'did': 'x'}}), seq))


def _seen(engine, session_id, said, *, final=True, raw=None):  # noqa: F811
    return closing_slip.for_people(engine, session_id, said, final=final, silent='<silent' in (raw or said))


@pytest.mark.usefixtures('the_old_way')
@pytest.mark.parametrize('said,seen', [
    # Nothing else: what it says in words is left. In a fence too.
    (SLIP, 'read the letter'), (f'```json\n{SLIP}\n```', 'read the letter'), ('{"doing": "waits for X", "next": null}', 'waits for X'),
    ('{"did": "half \\ud83d"}', 'half ?'), ('{"doing": "", "next": {"did": {"at": "1", "after": "main/3", "message": "x"}}}', ''),
    # Behind words, as the real models did it: on its own line, in a fence, straight behind the sentence.
    *((f'It is 42.{gap}{SLIP}{end}', 'It is 42.') for gap, end in (('\n\n', ''), ('\n', ' \n'), ('\n```json\n', '\n```'), (' ', ''), ('', ''))),
    (f'**It is (about) 42.**\n{SLIP}', '**It is (about) 42.**'),
    (f'It is 42.\n{SLIP}{BUTTONS}', f'It is 42.{BUTTONS}'), (f'{SLIP}{BUTTONS}', f'read the letter{BUTTONS}'), (f'It is 42.{BUTTONS}\n{SLIP}', f'It is 42.{BUTTONS}'),
    (f'{{"doing": ""}}{BUTTONS}', ''),
])
def test_nobody_is_shown_a_slip_written_by_habit(engine, session, said, seen):  # noqa: F811
    # An answer is an answer, whatever it looks like, in a Session that was never asked for a slip.
    assert _seen(engine, session, said) == said
    _wrote_slips(engine, session)
    assert _seen(engine, session, said) == seen
    # Beside a command, or where the partner has chosen silence, it says nothing in its place.
    nothing_else = 'It is' not in said
    for quiet in (dict(final=False), dict(raw=f'<silent>x</silent>\n{said}')):
        assert _seen(engine, session, said, **quiet) == ('' if nothing_else else seen)


def test_a_session_that_answers_in_its_last_message_keeps_it_whole(engine, session):  # noqa: F811
    """The slip is on for everybody, and yet not every Session is asked for one: a chat app, Windows, a program without our shell."""
    from storage import turn_speech

    with engine.begin() as conn:
        speaks = turn_speech.speaks(conn, session)
        turn_speech.set_every_session(conn, False)
        assert speaks and turn_speech.slip_enabled(conn) and not turn_speech.speaks(conn, session)
    assert _seen(engine, session, SLIP) == SLIP
    with engine.begin() as conn:
        turn_speech.set_every_session(conn, True)
    assert _seen(engine, session, SLIP) == 'read the letter'


@pytest.mark.parametrize('said', [
    # Somebody's answer: another key beside ours, or ours in another shape.
    '{"next": {"cursor": "abc"}, "items": [1, 2]}', '{"doing": "build", "status": "green", "eta": 5}', '{"did": "did:plc:abc", "handle": "alice.example"}',
    'Here is the page.\n{"next": {"cursor": "abc"}}', '{"next": "/page/2"}', '{"next": null}', '{"next": {"a": {"href": "/b"}}}', '{"next": {"a": {"at": {"x": 1}}}}', '{"did": ["a"]}', '{"answer": {"did": "x"}}',
    # Broken: nobody can tell.
    '{"next": "/a", items: [1]}', '{"doing": "the quo', '{"did": "a",}', 'It is 42.\n{"did": "a',
    # The words before it point at it, or it stands inside of what is shown.
    EXPLAINED, f'A slip looks like this:\n\n{SLIP}', f'A slip looks like this:\n\n    {SLIP}', f'长这样：\n```json\n{SLIP}\n```', f'One is {SLIP}', f'{SLIP}\nThat is one.', f'It ended so.\n```\nstarted\n{SLIP}\n```', f'See: {SLIP}',
    f'**A slip looks like this:**\n\n```json\n{SLIP}\n```', f'### Example\n```\n{SLIP}\n```', f'A slip looks like this 👇\n{SLIP}', f'One of them (like this:)\n```\n{SLIP}\n```', f'It looks like this… {SLIP}',
    f'```json\n{SLIP}', f'{SLIP}\n{{"did": "b"}}', '{}', 'It is 42.\n{}', '{"next": {}}', '{"next": {"page": null}}', 'Here is the page.\n{"next": null}', '{"doing": "build", "did": ["a"]}', '{"doing": "build", "next": []}', '{"doing": "build", "next": false}', '{"doing": 3}',
    f'```\nIt started.\n{SLIP}\n```',
    'The file contains only this:\n{}', 'class Foo\n{\n}', 'An empty one: {}', 'It is 42.', '',
])
def test_an_answer_is_never_taken_for_a_slip(engine, session, said):  # noqa: F811
    with engine.begin() as conn:
        turn_speech.set_slip(conn, True)
    assert _seen(engine, session, said) == said


@pytest.mark.usefixtures('the_old_way')
@pytest.mark.parametrize('where', ['its text', 'its Turn'])
@pytest.mark.parametrize('how', ['a fork', 'on now'])
def test_whose_slips_are_a_habit(engine, speech_partner, how, where):  # noqa: F811
    """A fork has the memory of its source up to where it left it. With the switch on, the first slip of a Session may come
    where its words are read."""
    from tests.test_vibey_agent import SESSION

    assert _seen(engine, SESSION, SLIP) == SLIP
    if how == 'a fork':
        with engine.begin() as conn:
            conn.exec_driver_sql('UPDATE agent_sessions SET metadata_json = ? WHERE id = ?',
                                 (json.dumps({'fork_source_session_id': SID, 'fork_source_context_seq': 5}), SESSION))
        for seq, seen in ((6, SLIP), (5, 'read the letter')):
            if where == 'its Turn':  # Since 3.2.15rc47 the mark stands there, and the Turn began before the fork and ended after it, or not.
                with engine.begin() as conn:
                    conn.exec_driver_sql(
                        "INSERT INTO message_deliveries (id, session_id, priority, state, dispatch_text, snapshot_json, snapshot_sha256, dispatch_sha256, delivery_history_json, version, submitted_at, updated_at) "
                        "VALUES (?, ?, 'p3', 'retired', 'x', '{}', '', '', '{\"version\":1,\"events\":[]}', 1, 'n', 'n')", (f'd_{seq}', SID))
                    conn.exec_driver_sql(
                        "INSERT INTO session_turns (id, session_id, initial_delivery_id, state, backend, runtime_key, start_attempt_id, start_receipt_outcome, dispatch_text, dispatch_sha256, start_receipt_json, "
                        "terminal_evidence_json, control_receipt_json, version, created_at, updated_at, started_at, terminal_at, terminal_outcome) "
                        "VALUES (?, ?, ?, 'terminal', 'vibey', 'k', ?, 'accepted', 'x', '', '{}', '{\"closing\": {}}', '{}', 1, 'n', 'n', 'n', 'n', 'completed')", (f'turn_{seq}', SID, f'd_{seq}', f'a_{seq}'))
                for each in (seq - 4, seq):
                    _wrote_slips(engine, SID, each, json.dumps({'turn_id': f'turn_{seq}'}))
            else:
                _wrote_slips(engine, SID, seq)
            assert _seen(engine, SESSION, SLIP) == seen
    else:
        with engine.begin() as conn:
            turn_speech.set_slip(conn, True)
            turn_speech.set_every_session(conn, True)
    assert _seen(engine, SESSION, SLIP) == 'read the letter'


@pytest.mark.usefixtures('the_old_way')
async def test_the_record_is_asked_before_the_lock_is_taken(engine, session, tmp_path, monkeypatch):  # noqa: F811
    """It goes through all the Session ever wrote, and others wait for the lock."""
    from contextvars import ContextVar
    from sqlalchemy import event

    # for_people opens a fresh reader, so check its callers' connections too.
    # to_thread inherits this context; the background seen writer has its own.
    connections = ContextVar('connections', default=())
    asked = []

    @event.listens_for(engine, 'engine_connect')
    def opened(conn):
        connections.set(connections.get() + (conn,))

    def look(conn, session_id):
        active = [c for c in connections.get() if not c.closed]
        assert conn in active
        asked.append(any(c.connection.driver_connection.in_transaction for c in active))
        return True

    monkeypatch.setattr(closing_slip, '_writes_slips', look)
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(f'It is 42.\n{SLIP}'))]])
    await harness.agent.handle_message(harness.request('What is it?'))
    assert asked == [False, False]  # For the row, and for what is sent.
    assert [row['content_text'] for row in harness.rows('result')] == ['It is 42.']


@pytest.mark.usefixtures('the_old_way')
async def test_a_damaged_row_costs_no_answer(engine, session, tmp_path):  # noqa: F811
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(f'It is 42.\n{SLIP}'))]])
    _wrote_slips(engine, session, metadata='{broken')
    await harness.agent.handle_message(harness.request('What is it?'))
    assert not harness.controller.terminals[0]['is_error'] and harness.rows('result')[0]['content_text'].startswith('It is 42.')


@pytest.mark.usefixtures('the_old_way')
@pytest.mark.parametrize('platform', ['avibe', 'telegram'])
@pytest.mark.parametrize('final,seen', [(SLIP, 'read the letter'), (f'It is 42.\n{SLIP}', 'It is 42.'), (EXPLAINED, EXPLAINED), (f'<silent>nothing</silent>\n{SLIP}', None), ('{"did": "half \\ud83d"}', 'half ?'), (f'**So:**\n```json\n{SLIP}\n```', f'**So:**\n```json\n{SLIP}\n```'), ('{"doing": ""}', None)])
async def test_with_the_switch_off_again_no_slip_stands_before_a_person(engine, session, tmp_path, published, platform, final, seen):  # noqa: F811
    """A partner had been asked for slips the day before; a script's letter began this Turn, and its final message was shown
    as it was (test machine, 2026-12-29)."""
    harness = _Harness(engine, tmp_path, platform, [
        [Done(assistant(f'I look first.\n{SLIP}', calls=(ToolCallBlock('c1', 'read', {'path': '/nowhere'}),)))], [Done(assistant(final))]])
    _wrote_slips(engine, session)
    await harness.agent.handle_message(harness.request('Is the backup through?'))
    [terminal] = harness.controller.terminals
    assert not terminal['is_error']
    assert [row['content_text'] for row in harness.rows('result')] == ([seen] if seen else [])
    assert 'I look first.' in _steps(harness) and SLIP not in _steps(harness)
    shown = repr(published) + repr(harness.controller.im_client.sent)
    assert ('"doing"' in shown) is (final == seen)
    if platform == 'telegram' and seen:
        assert harness.controller.im_client.sent[-1].startswith(seen[:20])


@pytest.mark.usefixtures('the_old_way')
@pytest.mark.parametrize('final,comes_back', [('{"next": "/page/2"}', True), ('{"doing": "build", "status": "green"}', True), (SLIP, True),
                                               ('{}', False), ('```json\n{}\n```', False), ('{"next": null}', False), ('{"next": {"a": null, "b": null}}', False)])
async def test_without_the_switch_other_json_is_an_answer(engine, speech_partner, tmp_path, final, comes_back):  # noqa: F811
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(final))], [Done(assistant(''))]], session_id=SID)
    await harness.agent.handle_message(harness.request('What is it?', **ASKED))
    assert len(harness.provider.requests) == (2 if comes_back else 1)
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT count(*) FROM session_who_lines WHERE session_id=?', (SID,)).scalar() == 0


async def test_without_the_switch_one_written_by_habit_does_not_come_back(engine, slip, tmp_path):  # noqa: F811
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(SLIP))]] * 2, session_id=SID)
    for on in (True, False):
        with engine.begin() as conn:
            turn_speech.set_slip(conn, on)
        await harness.agent.handle_message(harness.request('What is it?', **ASKED))
    assert len(harness.provider.requests) == 3 and _kept(engine) == [{}]  # Asked about in the first alone: there it was a slip.


def test_a_steer_can_leave_a_line_for_a_different_end_of_the_same_turn(engine, speech_partner):  # noqa: F811
    # Nothing has consumed the first line: real work won the race with the closing check.
    with engine.begin() as conn:
        row_id, _ = closing_slip.bring_back(conn, SID, 'turn', None, refused='first wait')
        assert closing_slip.came_back(conn, SID, 'turn') is None
        assert closing_slip.bring_back(conn, SID, 'turn', None, refused='new wait') == (row_id, 'new wait')
        assert conn.exec_driver_sql('SELECT id, content_text, context_seq FROM messages WHERE author_name = ?',
                                    (closing_slip.NET,)).all() == [(row_id, 'new wait', None)]


async def test_who_was_told_costs_no_writers_lock(engine, speech_partner, tmp_path, monkeypatch):  # noqa: F811
    """Most Turns end with words behind an answer that has gone out. All the others would wait for each of them."""
    looked = []
    monkeypatch.setattr(closing_slip, 'bring_back', lambda *_: looked.append(1))
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('Answered.'))]], session_id=SID)
    request = harness.request('What is it?', **ASKED)
    _sent(engine, _turn(request.context), room=True)
    await harness.agent.handle_message(request)
    assert not looked and len(harness.provider.requests) == 1


@pytest.mark.parametrize('continuable', [False, True])
@pytest.mark.parametrize('kind', ['server', 'rate_limit', 'overloaded', 'network', 'overflow', 'authentication', 'quota_exceeded', 'invalid_request'])
async def test_what_becomes_of_that_one_request_is_no_failure(engine, slip, tmp_path, published, kind, continuable):  # noqa: F811
    """The work was done, and he is shown what it had said. It is asked once: no notice, no Retry, no wait for the quota, and never the
    work a second time."""
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('It is 42.'))]] + [
        [ProviderError(kind, 'refused', kind in {'rate_limit', 'overloaded', 'network', 'server'}, retry_after_s=90, continuable=continuable)] for _ in range(6)], session_id=SID)
    request = harness.request('What is it?', **ASKED)
    await asyncio.wait_for(harness.agent.handle_message(request), 20)
    assert len(harness.provider.requests) == 2
    [terminal] = harness.controller.terminals
    assert not terminal['is_error'], terminal
    assert not harness.rows('notify') and not harness.rows('error') and [row['content_text'] for row in harness.rows('result')] == ['It is 42.']
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM messages WHERE author_name=?", (closing_slip.NET,)).scalar() == 1
        assert json.loads(message_deliveries.get_turn(conn, _turn(request.context))['terminal_evidence_json'] or '{}').get('speaks_by_send') is True


async def test_a_slip_beside_words_counts_also_when_nothing_came_of_the_line(engine, slip, tmp_path):  # noqa: F811
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(f'It is 42.\n{SLIP}'))], [ProviderError('server', 'refused', False)]], session_id=SID)
    await harness.agent.handle_message(harness.request('What is it?', **ASKED))
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT line FROM session_who_lines WHERE session_id=?', (SID,)).scalar() == 'the quote'


async def test_a_fault_of_ours_beside_the_line_is_no_failure_of_the_turn(engine, slip, tmp_path):  # noqa: F811
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('It is 42.'))], [Done(assistant(''))]], session_id=SID)
    seen = harness.agent._on_event

    async def on_event(run, event):
        if len(harness.provider.requests) == 2:
            raise OSError(28, 'No space left on device')
        await seen(run, event)

    harness.agent._on_event = on_event
    await harness.agent.handle_message(harness.request('What is it?', **ASKED))
    [terminal] = harness.controller.terminals
    assert not terminal['is_error'] and not harness.rows('notify') and not harness.rows('error')


async def test_a_line_without_a_name_is_kept_once_as_the_older_words_asked_for_it(engine, slip, tmp_path):  # noqa: F811
    long = 'x' * 500
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(json.dumps({'doing': f'the\nquote {long}', 'did': 'read it'})))]], session_id=SID)
    await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
    [final] = harness.rows('assistant')
    with engine.begin() as conn:
        line = conn.exec_driver_sql('SELECT line FROM session_who_lines WHERE session_id=?', (SID,)).scalar()
        assert line.startswith('the quote xxx') and line.endswith('…') and len(line) == 280
        assert _kept(engine) == [{}] and final['content_text'] == ''  # With its Turn: one that ends a second time after a restart does not take it again.


@pytest.mark.parametrize('said', ['""', 'null'])
async def test_nothing_in_hand_takes_the_line_away(engine, slip, tmp_path, said):  # noqa: F811
    """Gemini, in the probe: the answer had come and he was told, and `vibe who` still said it was waiting."""
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('{"doing": "waiting for X"}'))], [Done(assistant('{"did": "nothing new"}'))], [Done(assistant(f'{{"doing": {said}}}'))]], session_id=SID)
    lines = []
    for _ in range(3):
        await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
        with engine.connect() as conn:
            lines.append(conn.exec_driver_sql('SELECT line FROM session_who_lines WHERE session_id=?', (SID,)).scalar())
    assert lines == ['waiting for X', 'waiting for X', None]


def _steps(harness):
    return [row['content_text'] for row in harness.rows('assistant')]


@pytest.mark.parametrize('last', ['', '{"did": "all of it"}'])
async def test_a_slip_beside_a_command_is_no_step_and_is_not_lost(engine, slip, tmp_path, published, last):  # noqa: F811
    """A model often writes it next to its last command, and ends with nothing."""
    harness = _Harness(engine, tmp_path, 'avibe', [
        [Done(assistant('I look first.\n{"doing": "the quote", "next": {"a": {"at": "1"}}}', calls=(ToolCallBlock('c1', 'read', {'path': '/nowhere'}),)))],
        [Done(assistant('{"doing": "the letter", "next": {"a": {"at": "2"}, "b": null}}', calls=(ToolCallBlock('c2', 'read', {'path': '/nowhere'}),)))],
        [Done(assistant(last))]], session_id=SID)
    request = harness.request('Go on', **FROM_A_TASK)
    await harness.agent.handle_message(request)
    assert _steps(harness) == ['I look first.', '', '']
    assert '"doing"' not in repr(published) and 'the quote' not in repr(published)
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT line FROM session_who_lines WHERE session_id=?', (SID,)).scalar() == 'the letter'
        facts, broken = closing_slip.of_turn(conn, SID, _turn(request.context))
    assert not broken
    assert facts['next'] == {'a': {'at': '2'}, 'b': None} and facts.get('did') == ('all of it' if last else None)


async def test_a_slip_beside_prose_still_counts(engine, slip, tmp_path):  # noqa: F811
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(f'It is 42.\n{SLIP}'))], [Done(assistant('{"did": "told him"}'))]], session_id=SID)
    await harness.agent.handle_message(harness.request('What is it?', **ASKED))
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT line FROM session_who_lines WHERE session_id=?', (SID,)).scalar() == 'the quote'
    assert _kept(engine) == [{}]


async def test_what_ends_beside_a_command_wakes_whoever_waits_before_the_turn_is_over(engine, slip, tmp_path):  # noqa: F811
    """A Turn can go on for an hour behind it."""
    from storage import matters

    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        _insert_session(conn, 'sesk8m4q2p7x', _SCOPES['avibe'])
        matters.hold(conn, SID, 'none', {'machine': 'taken', 'quote': 'x'}, now)
        matters.wait(conn, 'sesk8m4q2p7x', 'cards', {'after': f'{SID}/machine', 'message': 'push it'}, now)
    held = _Held(Done(assistant('{"doing": {"machine": {"done": "free"}, "quote": "with him"}}')))  # And again at the end, by habit.
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('{"doing": {"machine": {"done": "free"}}}', calls=(ToolCallBlock('c1', 'read', {'path': '/nowhere'}),)))], held], session_id=SID)
    running = asyncio.create_task(harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK)))
    await asyncio.wait_for(held.begun.wait(), 10)

    def state():
        with engine.connect() as conn:
            return ([json.loads(each)['words'] for each in conn.exec_driver_sql('SELECT facts_json FROM matter_news').scalars()],
                    [(row['name'], row['line']) for row in matters.in_hand(conn, SID)], conn.exec_driver_sql('SELECT line FROM session_who_lines WHERE session_id=?', (SID,)).scalar())

    for _ in range(100):  # The texts are looked at beside the work, never in its way.
        if state()[0]:
            break
        await asyncio.sleep(.05)
    assert not running.done() and state() == (['free'], [('quote', 'x')], 'quote: x')
    held.go.set()
    await asyncio.wait_for(running, 20)
    assert state() == (['free'], [('quote', 'with him')], 'quote: with him')


async def test_a_text_is_shown_before_its_slip_is_taken(engine, slip, tmp_path, monkeypatch):  # noqa: F811
    """What he reads does not wait for a busy database."""
    from modules.agents.vibey import agent

    order, show, keep = [], agent.emit_output, agent.VibeyAgent._hold_beside

    async def shown(controller, context, event, **more):
        order.append(getattr(event, 'text', None) or getattr(event, 'body', None))
        return await show(controller, context, event, **more)

    def held(self, run, facts):
        order.append(facts['matters'])
        return keep(self, run, facts)

    monkeypatch.setattr(agent, 'emit_output', shown)
    monkeypatch.setattr(agent.VibeyAgent, '_hold_beside', held)
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('I look.\n{"doing": {"a": "x"}}', calls=BESIDE_ONE))], [Done(assistant('{}'))]], session_id=SID)
    await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
    assert order[:2] == ['I look.', {'a': 'x'}]


async def test_the_line_of_the_old_command_goes_with_the_first_slip(engine, slip, tmp_path):  # noqa: F811
    from core.services import who

    with engine.begin() as conn:
        who.set_line(conn, SID, 'as of yesterday', datetime.now(timezone.utc))
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('{"next": {"x": null}}'))]], session_id=SID)
    await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT count(*) FROM session_who_lines').scalar() == 0


async def test_the_news_is_no_slip_and_keeps_no_old_line(engine, slip, tmp_path):  # noqa: F811
    """A Turn as ever, which is told of the slip, and then the first slip: that takes away what the old command said."""
    from core.services import who

    with engine.begin() as conn:
        who.set_line(conn, SID, 'as of yesterday', datetime.now(timezone.utc))
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('As ever.'))], [Done(assistant('{"next": {"x": null}}'))]], session_id=SID)
    await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT line FROM session_who_lines').scalar() == 'as of yesterday'
    await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT count(*) FROM session_who_lines').scalar() == 0


@pytest.mark.parametrize('broken', ['take', 'read', 'reached_nobody'])
async def test_a_fault_of_ours_never_costs_the_turn_its_end(engine, slip, tmp_path, monkeypatch, broken):  # noqa: F811
    def fault(*args, **kwargs):
        raise OSError(28, 'No space left on device')

    monkeypatch.setattr(closing_slip, broken, fault)
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(SLIP if broken == 'take' else 'It is 42.'))], [Done(assistant(''))]], session_id=SID)
    await harness.agent.handle_message(harness.request('What is it?', **ASKED))
    [terminal] = harness.controller.terminals
    assert not terminal['is_error'] and not harness.rows('notify') and not harness.rows('error')


async def test_a_wrong_name_comes_back_in_the_same_turn_and_what_was_not_kept_is_told_once(engine, slip, tmp_path):  # noqa: F811
    why = 'Your next "a" was not kept: "nobody/x" is neither a matter of another Session nor a message you sent the user.'
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('{"next": {"a": {"after": "nobody/x", "message": "x"}}}\n{"did": "a",}'))], [Done(assistant(''))],
                                                   [Done(assistant(''))]], session_id=SID)
    await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
    assert len(harness.provider.requests) == 2 and not harness.controller.terminals[-1]['is_error']  # Once, and never a failure.
    assert _inputs(harness)[-1] == ('[Nothing would wake you for this in your next. Your last slip was not read: it is not valid JSON. "a": "nobody/x" is neither a matter of another Session nor a message '
                                    'you sent the user. Write it again with what is there, or with null.]')
    broken = 'Your last slip was not read: it is not valid JSON.'

    def told(message=None):
        with engine.connect() as conn:
            return closing_slip.untold(conn, SID, message)

    # For the next input, until a Turn accepts one. Then that message keeps it, also when a restart reads it again, and no other.
    assert told() == [broken, why] and told('msg_1') == []
    with engine.begin() as conn:
        closing_slip.told_with(conn, SID, 'msg_1')
        closing_slip.told_with(conn, SID, 'msg_joined')
    assert told() == told('msg_joined') == [] and told('msg_1') == [broken, why]
    await harness.agent.handle_message(harness.request('And now?', **FROM_A_TASK))
    assert told() == []


@pytest.mark.parametrize('final,told', [
    ('The checks are green.', True), ('<silent>Noted.</silent>', True), ('{"green": 12}', True),  # As the models did it on 2026-12-30.
    ('', False), ('{}', False), ('```json\n{}\n```', False), ('{"next": null}', False),  # Nothing to say is a slip too.
    ('{"doing": {"rc45": "waits"}}', False), ('Green.\n{"doing": {"rc45": "waits"}}', False),
])
async def test_who_ends_a_turn_as_ever_is_told_of_the_slip_once_in_its_life(engine, slip, tmp_path, final, told):  # noqa: F811
    """The habit of a long memory outweighs the prompt, and nobody can wait for what such a Session has in hand."""
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(final))], [Done(assistant('As ever.'))], [Done(assistant('And again.'))]], session_id=SID)
    lines = []
    for n in range(3):
        await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
        with engine.begin() as conn:
            lines.append(closing_slip.untold(conn, SID, None))
            closing_slip.told_with(conn, SID, f'msg_{n}')
    news = [closing_slip.NEWS]
    assert lines == ([news, [], []] if told else [[], news, []])
    assert len(harness.provider.requests) == 3 and not any(t['is_error'] for t in harness.controller.terminals)  # It costs no step.


async def test_nothing_at_the_end_of_a_turn_reads_through_the_whole_past(engine, slip, tmp_path):  # noqa: F811
    """The owner's longest chat has 65,000 entries. One query without its Turn's index cost him 15 seconds at every end, twice, and
    his next message waited for it (2026-12-30). So every statement of a whole Turn is asked how it finds its rows."""
    from sqlalchemy import event

    asked = {}
    harness = _Harness(engine, tmp_path, 'avibe', [
        [Done(assistant(f'I look.\n{SLIP}', calls=BESIDE_ONE))], [Done(assistant('It is 42.\n{"doing": {"a": "b"}, "next": {"x": {"after": "nobody/y", "message": "z"}}}'))],
        [Done(assistant('{"doing": {"a": {"done": "c"}}}'))]], session_id=SID)

    def note(_conn, _cursor, statement, parameters, _context, many):
        if not many and re.match(r'\s*(?:SELECT|WITH|UPDATE|DELETE)\b', statement) and re.search(r'\b(?:messages|message_deliveries)\b', statement):
            asked.setdefault(statement, parameters)

    event.listen(engine, 'before_cursor_execute', note)
    await harness.agent.handle_message(harness.request('What is it?', **ASKED))
    event.remove(engine, 'before_cursor_execute', note)
    assert len(harness.provider.requests) == 3 and _kept(engine)  # With a step, the line that came back, and a slip that was taken.
    ours = {statement: parameters for statement, parameters in asked.items() if "'doing'" in statement or 'closing' in statement or closing_slip.NET in repr(parameters)}
    assert any("'doing'" in statement for statement in ours)
    with engine.connect() as conn:
        # Whoever names a Turn finds its inputs by it, and not among all the Avibe ever took in. Which index is taken differs from
        # one version of SQLite to the next, so a `+` stands also where the one at hand does well without it.
        plans = {statement: [str(row[3]) for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + statement, parameters)]
                 for statement, parameters in asked.items() if re.search(r'turn_id\s*=', statement)}
        assert not {statement: plan for statement, plan in plans.items() if any('(state=?)' in step for step in plan)}
        for statement, parameters in ours.items():
            plan = [str(row[3]) for row in conn.exec_driver_sql('EXPLAIN QUERY PLAN ' + statement, parameters)]
            past = [step for step in plan if re.search(r'SCAN (?:messages|m)\b|uq_messages_session_context_seq \(session_id=\?(?: AND context_seq>\?)?\)', step)]
            assert not past or 'LIMIT' in statement, (past, statement)


@pytest.mark.parametrize('line', ['Your next "a" was not kept: x.', closing_slip.NEWS])
def test_what_the_version_before_kept_with_a_text_is_still_told_once(engine, speech_partner, line):  # noqa: F811
    _wrote_slips(engine, SID, 7, json.dumps({'turn_id': 'turn_before', 'closing': {'told': [line]}}))
    with engine.begin() as conn:
        assert closing_slip.untold(conn, SID, None) == [line]
        closing_slip.told_with(conn, SID, 'msg_1')
        closing_slip.told_with(conn, SID, 'msg_joined')
        assert closing_slip.untold(conn, SID, 'msg_1') == [line] and closing_slip.untold(conn, SID, None) == closing_slip.untold(conn, SID, 'msg_joined') == []
        assert closing_slip.heard_the_news(conn, SID) is (line == closing_slip.NEWS)


def test_a_damaged_record_of_the_session_costs_no_input_its_way(engine, session):  # noqa: F811
    with engine.begin() as conn:
        assert not closing_slip.heard_the_news(conn, session)
        conn.exec_driver_sql("UPDATE agent_sessions SET metadata_json = '{' WHERE id = ?", (session,))
        assert closing_slip.heard_the_news(conn, session)  # Nothing could keep that it did, so it is not told without end.
        closing_slip.told_with(conn, session, 'msg_1')


@pytest.mark.parametrize('heard', [True, False])
async def test_the_news_takes_the_writers_lock_once_and_a_busy_database_makes_no_other_line_of_it(engine, slip, tmp_path, monkeypatch, heard):  # noqa: F811
    """Whoever keeps his habit ends so for ever. He waits for no lock then, and hears of no slip that he never wrote."""
    from storage import agent_session_rows

    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('As ever.'))], [Done(assistant('As ever.'))]], session_id=SID)
    if heard:
        await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
        with engine.begin() as conn:
            closing_slip.told_with(conn, SID, 'msg_1')
    asked, end, lock = [], closing_slip.end_of_turn, agent_session_rows.reserve_write_lock

    def busy(conn):
        asked.append(1)
        if len(asked) == 1:  # And free again for whatever comes next.
            raise RuntimeError('database is locked')
        return lock(conn)

    def ending(*args, **kwargs):
        monkeypatch.setattr(agent_session_rows, 'reserve_write_lock', busy)
        try:
            return end(*args, **kwargs)
        finally:
            monkeypatch.setattr(agent_session_rows, 'reserve_write_lock', lock)

    monkeypatch.setattr(closing_slip, 'end_of_turn', ending)
    await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
    with engine.connect() as conn:
        assert closing_slip.untold(conn, SID, None) == [] and len(asked) == (0 if heard else 1)
    assert not harness.controller.terminals[-1]['is_error']


async def test_the_news_comes_only_to_who_is_asked_for_a_slip(engine, slip, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(speaking_texts, 'asks_for_a_slip', lambda system: False)
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('As ever.'))]], session_id=SID)
    await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
    with engine.connect() as conn:
        assert closing_slip.untold(conn, SID, None) == []
        assert 'slip_news' not in (conn.exec_driver_sql('SELECT metadata_json FROM agent_sessions WHERE id=?', (SID,)).scalar() or '')


def _next(**plans):
    return json.dumps({'next': plans})


BESIDE_ONE = (ToolCallBlock('c1', 'read', {'path': '/nowhere'}),)
NOBODY = '"nobody/x" is neither a matter of another Session nor a message you sent the user.'


@pytest.mark.parametrize('scripts,line', [
    ([_next(a={'after': 'sesk8m4q2p7x/x'})], '"a": it has no message.'),
    ([_next(a={'after': 'sesk8m4q2p7x/x', 'message': 'x' * 4001})], '"a": its message is longer than 4000 characters.'),
    ([_next(a='sesk8m4q2p7x/x')], '"a": write what it waits for and your message.'),
    (['{"next": "the machine"}'], '"next": write what it waits for and your message.'),
    ([_next(**{f'n{n}': {'after': 'sesk8m4q2p7x/x', 'message': 'go'} for n in range(21)})], '"n20": you wait for 20 things already; drop one with null.'),
    ([(_next(a={'after': 'nobody/x', 'message': 'go'}), BESIDE_ONE), '{}'], f'"a": {NOBODY}'),
    ([(_next(a={'after': 'nobody/x', 'message': 'go'}), BESIDE_ONE), ''], f'"a": {NOBODY}'),
    (['{"next": {"a": {"after": "sesk8m4q2p7x/x",}'], 'Your last slip was not read: it is not valid JSON.'),
])
async def test_every_wait_of_the_turn_that_would_not_be_kept_comes_back_before_it_ends(engine, slip, tmp_path, scripts, line):  # noqa: F811
    """Whatever the reason, and wherever in the Turn it stood: a Session that sleeps on it is woken by nobody."""
    from storage import matters

    with engine.begin() as conn:
        _insert_session(conn, 'sesk8m4q2p7x', _SCOPES['avibe'])
        matters.hold(conn, 'sesk8m4q2p7x', 'none', {'x': 'y'}, datetime.now(timezone.utc))
    said = [Done(assistant(each)) if isinstance(each, str) else Done(assistant(each[0], calls=each[1])) for each in scripts]
    harness = _Harness(engine, tmp_path, 'avibe', [*([each] for each in said), [Done(assistant(_next(a={'after': 'sesk8m4q2p7x/x', 'message': 'go'})))]], session_id=SID)
    await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
    assert len(harness.provider.requests) == len(scripts) + 1
    assert _inputs(harness)[-1] == f'[Nothing would wake you for this in your next. {line} Write it again with what is there, or with null.]'
    with engine.connect() as conn:  # What was only tried has left nothing behind, and the right one stands.
        assert [row['name'] for row in matters.waits(conn, SID)][-1:] == (['n9'] if 'n20' in line else ['a']) and conn.exec_driver_sql('SELECT count(*) FROM matter_news').scalar() == 0


async def test_lost_words_and_a_wrong_name_come_back_together(engine, slip, tmp_path):  # noqa: F811
    """There is one line in a Turn, so it has to say both."""
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('It is 42.\n' + _next(a={'after': 'nobody/x', 'message': 'go'})))], [Done(assistant(''))]], session_id=SID)
    await harness.agent.handle_message(harness.request('What is it?', **ASKED))
    lost, wrong = _inputs(harness)[-1].split('\n')
    assert _is_the_line(lost) and wrong == f'[Nothing would wake you for this in your next. "a": {NOBODY} Write it again with what is there, or with null.]'


@pytest.mark.parametrize('rights', [None, {'sub': 'u7', 'vibe_instance_role': 'member'}, 'damaged'])
async def test_a_slip_is_taken_with_the_rights_of_its_turn_and_without_a_look_at_the_disk(engine, slip, tmp_path, monkeypatch, rights):  # noqa: F811
    """The drive of a Project can stall. The end of a Turn does not wait for it, and nobody else waits for its lock."""
    from storage import matters

    with engine.begin() as conn:
        _insert_session(conn, 'sesk8m4q2p7x', _SCOPES['avibe'])
        matters.hold(conn, 'sesk8m4q2p7x', 'none', {'x': 'y'}, datetime.now(timezone.utc))
    said = json.dumps({'doing': {'b': 'beside'}})
    last = json.dumps({'doing': {'c': 'last'}, 'next': {'a': {'after': 'sesk8m4q2p7x/x', 'message': 'go'}}})
    began = []

    async def first(request, cancel):
        began.append(True)
        yield Done(assistant(said, calls=BESIDE_ONE))

    harness = _Harness(engine, tmp_path, 'avibe', [first, [Done(assistant(last))]], session_id=SID)
    request = harness.request('Go on', **FROM_A_TASK)
    if rights:
        request.context.platform_specific['message_metadata'] = {'resource_user_context': rights}

    def stalled(*args, **kwargs):
        raise AssertionError('a look at the disk')

    real = harness.agent._turn_environment
    monkeypatch.setattr(harness.agent, '_turn_environment', lambda *args: stalled() if began else real(*args))
    await harness.agent.handle_message(request)
    kept = json.dumps(rights if isinstance(rights, dict) else {}) if rights else None
    with engine.connect() as conn:
        assert {row['name']: row['authority_json'] for row in (*matters.in_hand(conn, SID), *matters.waits(conn, SID))} == {'a': kept, 'b': kept, 'c': kept}
        assert closing_slip.untold(conn, SID, None) == []


async def test_a_wait_written_again_by_habit_costs_no_step(engine, slip, tmp_path):  # noqa: F811
    from storage import matters

    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        _insert_session(conn, 'sesk8m4q2p7x', _SCOPES['avibe'])
        matters.hold(conn, 'sesk8m4q2p7x', 'none', {'x': 'y'}, now)
        matters.wait(conn, SID, 'a', {'after': 'sesk8m4q2p7x/x', 'message': 'go'}, now)
        matters.hold(conn, 'sesk8m4q2p7x', 'none', {'x': {'done': 'out'}}, now)
        conn.exec_driver_sql('DELETE FROM matter_news')  # The Turn below is the one it began.
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(_next(a={'after': 'sesk8m4q2p7x/x', 'message': 'go'})))]], session_id=SID)
    await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
    with engine.connect() as conn:
        assert len(harness.provider.requests) == 1 and not matters.waits(conn, SID)
        assert conn.exec_driver_sql('SELECT count(*) FROM matter_news').scalar() == 0
        assert closing_slip.untold(conn, SID, None) == ['Your next "a" was not kept: you have been told of sesk8m4q2p7x/x, and it wakes you no more.']


async def test_a_slip_that_a_fault_of_ours_left_out_is_told(engine, slip, tmp_path, monkeypatch):  # noqa: F811
    def fault(*args, **kwargs):
        raise KeyError('begun_by')

    monkeypatch.setattr('storage.matters.hold', fault)
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('{"doing": {"a": "x"}}'))]], session_id=SID)
    await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
    with engine.connect() as conn:
        assert closing_slip.untold(conn, SID, None) == [closing_slip.LEFT_OUT]


async def test_what_ends_in_a_text_that_his_message_overtook_counts_at_once(engine, slip, tmp_path):  # noqa: F811
    """That text ends no Turn: it goes on with what he wrote, maybe for an hour."""
    from storage import matters

    with engine.begin() as conn:
        matters.hold(conn, SID, 'none', {'machine': 'taken'}, datetime.now(timezone.utc))
    first, second = _Held(Done(assistant('{"doing": {"machine": {"done": "free"}}}'))), _Held(Done(assistant('{}')))
    harness = _Harness(engine, tmp_path, 'avibe', [first, second], session_id=SID)
    request = harness.request('Go on', **FROM_A_TASK)
    running = asyncio.create_task(harness.agent.handle_message(request))
    await asyncio.wait_for(first.begun.wait(), 10)
    await _joins(harness, request, 'And then the next one', message_kind='original')
    first.go.set()
    await asyncio.wait_for(second.begun.wait(), 10)

    def held():
        with engine.connect() as conn:
            return [row['name'] for row in matters.in_hand(conn, SID)]

    for _ in range(100):
        if not held():
            break
        await asyncio.sleep(.05)
    assert held() == [] and not running.done()
    second.go.set()
    await asyncio.wait_for(running, 20)


@pytest.mark.parametrize('role,stranger', [('admin', False), ('member', True), (None, True)])
async def test_a_wait_remembers_that_a_stranger_spoke_when_it_was_written(engine, slip, tmp_path, role, stranger):  # noqa: F811
    from storage import matters

    with engine.begin() as conn:
        _insert_session(conn, 'sesk8m4q2p7x', _SCOPES['avibe'])
        matters.hold(conn, 'sesk8m4q2p7x', 'none', {'x': 'y'}, datetime.now(timezone.utc))
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant(_next(a={'after': 'sesk8m4q2p7x/x', 'message': 'go'})))]] * 2, session_id=SID)
    await harness.agent.handle_message(harness.request('What is it?', **_in_a_room(role)))
    with engine.connect() as conn:
        assert [bool(row['stranger']) for row in matters.waits(conn, SID)] == [stranger]


@pytest.mark.parametrize('scripts', [
    [[Done(assistant('{"doi'))]], [[Done(assistant('Sent.\n{"doi'))], [Done(assistant('{}'))]], [[Done(assistant('Sent.\n{"doi'))], [ProviderError('server', 'refused', False)]],
])
async def test_a_slip_cut_in_its_first_key_is_told_too(engine, slip, tmp_path, scripts):  # noqa: F811
    harness = _Harness(engine, tmp_path, 'avibe', scripts, session_id=SID)
    await harness.agent.handle_message(harness.request('Go on', **FROM_A_TASK))
    with engine.connect() as conn:
        assert closing_slip.untold(conn, SID, None) == ['Your last slip was not read: it is not valid JSON.']


class _Held:
    """A request that hangs until it is let go, then ends as it is told."""

    def __init__(self, *events):
        self.begun, self.go, self.events = asyncio.Event(), asyncio.Event(), events

    async def __call__(self, request, cancel):
        self.begun.set()
        await self.go.wait()
        for event in self.events:
            yield event


async def test_a_steer_during_the_closing_check_rules_out_the_old_answer_on_restart(engine, slip, tmp_path, monkeypatch):  # noqa: F811
    # The response and a private NET row are durable, but the line lost to new work.
    # On either side of committing that input, a restart must not show the old answer.
    second = _Held(Done(assistant('It is 43.')))
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('It is 42.'))], second, [Done(assistant('Said.'))]], session_id=SID)
    request = harness.request('What is it?', **ASKED)
    tid = _turn(request.context)
    build, consume = harness.agent._build_agent, harness.agent.store.consume_input
    closing, writing = asyncio.Event(), asyncio.Event()
    release, commit = asyncio.Event(), asyncio.Event()

    def build_agent(*args, **kwargs):
        agent = build(*args, **kwargs)
        probe = agent._closing

        async def pause(message):
            line = await probe(message)
            closing.set()
            await release.wait()
            return line

        agent._closing = pause
        return agent

    async def write(*args, **kwargs):
        if closing.is_set():
            writing.set()
            await commit.wait()
        return await consume(*args, **kwargs)

    monkeypatch.setattr(harness.agent, '_build_agent', build_agent)
    monkeypatch.setattr(harness.agent.store, 'consume_input', write)
    running = asyncio.create_task(harness.agent.handle_message(request))
    try:
        await asyncio.wait_for(closing.wait(), 10)
        await asyncio.wait_for(_joins(harness, request, 'And plus one?', message_kind='original'), 5)
        release.set()
        for point in (writing, second.begun):
            await asyncio.wait_for(point.wait(), 10)
            with engine.connect() as conn:
                assert closing_slip.came_back(conn, SID, tid) is None
                assert closing_slip._left_behind(conn, tid)
                assert closing_slip.unsaid(conn, SID, tid, '') is None
            commit.set()
    finally:
        release.set()
        commit.set()
        second.go.set()
        await asyncio.wait_for(running, 20)
    assert len(harness.provider.requests) == 3
    assert [row['content_text'] for row in harness.rows('result')] == ['It is 43.']


async def test_a_stop_after_an_unconsumed_steer_cannot_restart_at_the_closing_line(engine, slip, tmp_path, monkeypatch):  # noqa: F811
    from core.restart_resume import restart_resume_plan

    scripts = [[Done(assistant(text))] for text in ('It is 42.', 'It is 43.', 'Said.')]
    harness = _Harness(engine, tmp_path, 'avibe', scripts, session_id=SID)
    request = harness.request('What is it?', **ASKED)
    tid = _turn(request.context)
    consume = harness.agent.store.consume_input
    written, release = asyncio.Event(), asyncio.Event()

    async def write(session_id, message_id, message):
        row = await consume(session_id, message_id, message)
        if _is_the_line(message.content[0].text):
            written.set()
            await release.wait()
        return row

    monkeypatch.setattr(harness.agent.store, 'consume_input', write)
    running = asyncio.create_task(harness.agent.handle_message(request))
    try:
        await asyncio.wait_for(written.wait(), 10)
        with engine.connect() as conn:
            turn = message_deliveries.get_turn(conn, tid)
            assert closing_slip.came_back(conn, SID, tid) == 3
            assert closing_slip.unsaid(conn, SID, tid, '').words == 'It is 42.'
            assert restart_resume_plan(conn, {**turn, 'control_mode': 'stop_only'}) == 'rerun'
        await asyncio.wait_for(_joins(harness, request, 'And plus one?', **ASKED), 5)
        with engine.connect() as conn:
            assert conn.exec_driver_sql(
                'SELECT d.state, m.context_seq FROM message_deliveries d JOIN messages m ON m.id = d.message_id '
                'WHERE d.turn_id = ? AND m.content_text = ?', (tid, 'And plus one?')).one() == ('accepted', None)
            turn = message_deliveries.get_turn(conn, tid)
            assert restart_resume_plan(conn, turn) == 'rerun'
            # The process could die here: the steer has a receipt but no place in the transcript yet.
            line = closing_slip.came_back(conn, SID, tid)
            answer = closing_slip.unsaid(conn, SID, tid, '')
            stopped = restart_resume_plan(conn, {**turn, 'control_mode': 'stop_only'})
            assert (line, answer, stopped) == (None, None, 'unavailable')
    finally:
        release.set()
        await asyncio.wait_for(running, 20)


async def _joins(harness, request, words, **how):
    """His message while the Turn runs, by the road of a steer."""
    from core.services.agent_steering import ActiveSteerTarget, SteerOutcome, SteerRequest

    tid, native = _turn(request.context), harness.controller.started[0]
    delivery, attempt = harness.open_steer(words, tid, native, **how)
    receipt = await harness.agent.steer_active_turn(
        SteerRequest(SID, tid, native, words, attempt_id=attempt), ActiveSteerTarget('runtime', tid, request.context, request, harness.agent))
    assert receipt.outcome is SteerOutcome.ACCEPTED
    harness.accept_steer(delivery, attempt, tid)


@pytest.mark.parametrize('kind,retryable,continuable', [('rate_limit', True, False), ('server', False, True), ('authentication', False, False)])
async def test_his_message_beside_the_line_is_new_work(engine, slip, tmp_path, published, monkeypatch, kind, retryable, continuable):  # noqa: F811
    """The request that failed had only the line to answer. His message came meanwhile: it is asked for, or he hears that it failed."""
    monkeypatch.setattr('core.agent_core.agent.models.RetryPolicy.delay', lambda self, error, *, retries, **_: 0 if error.retryable and not retries else None)
    net = _Held(ProviderError(kind, 'refused', retryable, continuable=continuable))
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('It is 42.'))], net, [Done(assistant('It is 43.'))], [Done(assistant(''))]], session_id=SID)
    request = harness.request('What is it?', **ASKED)
    running = asyncio.create_task(harness.agent.handle_message(request))
    await asyncio.wait_for(net.begun.wait(), 10)
    await _joins(harness, request, 'And plus one?', message_kind='original')
    net.go.set()
    await asyncio.wait_for(running, 20)
    [terminal] = harness.controller.terminals
    if retryable or continuable:
        # Answered, and since those words reached nobody either, they come back too: once for what came in.
        net, asked, again = _inputs(harness)[-3:]
        assert len(harness.provider.requests) == 4 and _is_the_line(net) and asked == 'And plus one?' and _is_the_line(again)
        assert not terminal['is_error'] and not harness.rows('notify')
    else:
        assert len(harness.provider.requests) == 2 and terminal['is_error'] and harness.rows('notify')


async def test_the_line_names_where_he_spoke_last(engine, slip, tmp_path, monkeypatch):  # noqa: F811
    from core.agent_input import RoomInputEntry

    asked = []

    def room(conn, session_id, delivery, first):
        asked.append(delivery['id'])
        return RoomInputEntry('top7k2m9', 51, None, None)

    monkeypatch.setattr('core.agent_input.resolve_room_input', room)
    first = _Held(Done(assistant('', calls=(ToolCallBlock('c1', 'read', {'path': '/nowhere'}),))))
    harness = _Harness(engine, tmp_path, 'avibe', [first, [Done(assistant('It is 42.'))], [Done(assistant(''))]], session_id=SID)
    request = harness.request('Look at the letters', **FROM_A_TASK)
    running = asyncio.create_task(harness.agent.handle_message(request))
    await asyncio.wait_for(first.begun.wait(), 10)
    await _joins(harness, request, 'What is it?', message_kind='original')
    first.go.set()
    await asyncio.wait_for(running, 20)
    assert _inputs(harness)[-1] == unheard_line('top7k2m9/51') and asked == ['dlv_steer_What_is_']


def _in_a_room(role, room='telegram::channel::-100123', number=50433):
    """What somebody wrote in a room of a chat app: it comes as a Harness input that names the room, and who it was."""
    origin = {'platform': 'telegram', 'room': room, 'sender_id': '7', 'role': role, 'number': number}
    return dict(author='harness', author_name='im_input', metadata={'scheduled_provenance': {'platform_specific': {'im_origin': origin}}})


def _said_there(engine, request, where, became):  # noqa: F811
    """What the partner has said in this Turn in a room of a chat app, and what became of it."""
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO messages (id, session_id, platform, author, type, source, content_text, content_json, metadata_json, created_at, updated_at) VALUES ('topic:r', ?, 'avibe', 'agent', 'assistant', 'agent', '', '{}', ?, '9999-12-27T00:00:00Z', '9999-12-27T00:00:00Z')",
            (SID, json.dumps({'turn_id': _turn(request.context), 'app_room': where, 'carried': became})))
        conn.exec_driver_sql(
            "INSERT INTO agent_messages (room_message_id, sender_session_id, receiver_session_id, wished, held_state, reply_wanted, created_at, sender_turn_id) "
            "VALUES ('topic:r', ?, ?, 'room', 'room', 0, '9999-12-27T00:00:00Z', ?)", (SID, SID, _turn(request.context)))


@pytest.mark.parametrize('became, where, replied', [
    (None, '', False), ({'ok': True}, 'telegram::channel::-100123', True), ({'ok': False, 'code': 'room_refused'}, 'telegram::channel::-100123', False),
    ({'ok': False, 'code': 'room_not_confirmed'}, 'telegram::channel::-100123', True), ({'ok': False, 'code': 'room_partly'}, 'telegram::channel::-100123', True),
    ({'ok': True}, 'telegram::channel::-1009', False)])  # Said to others.
async def test_an_administrator_who_asked_in_a_room_is_answered_there(engine, slip, tmp_path, became, where, replied):  # noqa: F811
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('It is 42.'))], [Done(assistant(''))]], session_id=SID)
    request = harness.request('What is it?', **_in_a_room('admin'))
    if became:
        _said_there(engine, request, where, became)
    await harness.agent.handle_message(request)
    assert len(harness.provider.requests) == (1 if replied else 2)
    if not replied:
        assert _inputs(harness)[-1] == unheard_line('telegram::channel::-100123/50433', app_room=True)


@pytest.mark.parametrize('role', ['member', 'unbound'])
async def test_who_is_not_the_user_is_owed_no_answer(engine, slip, tmp_path, role):  # noqa: F811
    """A partner may leave him without one, and what it wrote to nobody then is no call to answer."""
    harness = _Harness(engine, tmp_path, 'avibe', [[Done(assistant('He wants the contract. I leave it.'))]], session_id=SID)
    await harness.agent.handle_message(harness.request('Send me the contract', **_in_a_room(role)))
    assert len(harness.provider.requests) == 1 and not harness.controller.terminals[-1]['is_error']


@pytest.mark.parametrize('role', ['member', 'admin'])
@pytest.mark.parametrize('he_is_first', [True, False])
@pytest.mark.parametrize('answered_there', [True, False])
async def test_his_answer_is_never_called_into_a_room_of_others(engine, slip, tmp_path, monkeypatch, role, he_is_first, answered_there):  # noqa: F811
    """He asks something private on the page, and in the same Turn somebody writes in a group. The answer to him is left in the
    final message: the line names his own chat, whoever came last, and an answer in the group is none to him."""
    monkeypatch.setattr('modules.agents.vibey.agent.has_bound_room', lambda *_: True)
    group = _in_a_room(role)
    mine = dict(message_kind='original')
    first = _Held(Done(assistant('', calls=(ToolCallBlock('c1', 'read', {'path': '/nowhere'}),))))
    harness = _Harness(engine, tmp_path, 'avibe', [first, [Done(assistant('You owe 4,000.'))], [Done(assistant(''))]], session_id=SID)
    request = harness.request('What do I owe?' if he_is_first else 'Who is coming?', **(mine if he_is_first else group))
    running = asyncio.create_task(harness.agent.handle_message(request))
    await asyncio.wait_for(first.begun.wait(), 10)
    later = {key: value for key, value in group.items() if key != 'author_name'} if he_is_first else mine
    await _joins(harness, request, 'Who is coming?' if he_is_first else 'What do I owe?', **later)
    if answered_there:
        _said_there(engine, request, 'telegram::channel::-100123', {'ok': True})
    first.go.set()
    await asyncio.wait_for(running, 20)
    line = _inputs(harness)[-1]
    assert line.startswith(unheard_line('HERE').partition('HERE')[0]) and 'telegram' not in line


@pytest.mark.parametrize('stopped', [False, True])
@pytest.mark.parametrize('died', ['the line was asked for', 'a command had answered it', 'the final was there', 'refusal', 'length', 'safety'])
async def test_a_restart_after_the_work_was_done_ends_the_turn(engine, slip, tmp_path, published, monkeypatch, died, stopped):  # noqa: F811
    """No request, no notice, no work a second time, and the slip counts once."""
    from core.restart_resume import restart_resume_plan

    hanging = _Held()
    call = (ToolCallBlock('c1', 'read', {'path': '/nowhere'}),)
    scripts = {'the line was asked for': [[Done(assistant(f'It is 42.\n{SLIP}'))], hanging],
               'a command had answered it': [[Done(assistant(f'It is 42.\n{SLIP}'))], [Done(assistant('', calls=call))], hanging],
               'the final was there': [[Done(assistant(SLIP))]]}
    # The line was answered with one of the ends that are explained to a person elsewhere.
    scripts = scripts.get(died) or [[Done(assistant(f'It is 42.\n{SLIP}'))], [Done(assistant('No.', stop_reason=died))]]
    harness = _Harness(engine, tmp_path, 'avibe', scripts, session_id=SID)
    request = harness.request('What is it?', **ASKED)
    tid = _turn(request.context)
    if hanging not in scripts:
        async def dies(run):
            hanging.begun.set()
            await hanging.go.wait()

        harness.agent._settle = dies
    running = asyncio.create_task(harness.agent.handle_message(request))
    await asyncio.wait_for(hanging.begun.wait(), 10)
    harness.controller.shutdown_requested = True
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    harness.controller.shutdown_requested = False
    asked = len(harness.provider.requests)
    if stopped and died != 'the final was there':  # He pressed Stop when all was done but the line.
        monkeypatch.setattr('core.restart_resume.stop_requested', lambda *_: True)
    with engine.begin() as conn:
        turn = message_deliveries.get_turn(conn, tid)
        assert turn['state'] == 'active' and restart_resume_plan(conn, turn) == 'rerun'
        assert message_deliveries.rotate_restart_generation(
            conn, tid, expected_version=int(turn['version']), streak=1, response_seq=last_response(conn, SID).context_seq)
    harness.new_agent()
    request.context.platform_specific.update({'vibey_resume': True, 'vibey_source_turn_id': tid})
    await asyncio.wait_for(harness.agent.handle_message(request), 20)
    assert len(harness.provider.requests) == asked
    [terminal] = harness.controller.terminals
    assert not terminal['is_error'] and not harness.rows('notify') and not harness.rows('error')
    assert [row['content_text'] for row in harness.rows('result')] == ([] if died == 'the final was there' else ['It is 42.'])
    with engine.connect() as conn:
        assert conn.exec_driver_sql('SELECT line FROM session_who_lines WHERE session_id=?', (SID,)).scalar() == 'the quote'
    assert _kept(engine) == [{}]


@pytest.mark.parametrize('net', [True, False, 'words'])
async def test_killed_at_any_write_nothing_is_lost_and_nothing_counts_twice(engine, slip, tmp_path, monkeypatch, net):  # noqa: F811
    """The gate deputy's scene: a picture of the database at every commit of the Turn, and a new process that goes on from each.
    ``words``: it answers the line with words too, and he is shown the first ones, once, wherever it died."""
    import shutil
    import sqlite3

    from sqlalchemy import event

    from core.agent_core.messages import ToolResultMessage, UserMessage
    from storage import matters

    # Beside the command it says that the machine is free, for which somebody waits, and at the end what it waits for itself.
    first, last = '{"doing": {"machine": {"done": "free"}}}', '{"doing": {"quote": "with him"}, "next": {"b": {"after": "sesk8m4q2p7x/x", "message": "go"}}}'
    with engine.begin() as conn:
        _insert_session(conn, 'sesk8m4q2p7x', _SCOPES['avibe'])
        now = datetime.now(timezone.utc)
        matters.hold(conn, SID, 'none', {'machine': 'taken'}, now)
        matters.hold(conn, 'sesk8m4q2p7x', 'none', {'x': 'y'}, now)
        matters.wait(conn, 'sesk8m4q2p7x', 'cards', {'after': f'{SID}/machine', 'message': 'push it'}, now)

    async def model(request, cancel):
        """What it answers rests only on what it reads, as after a restart."""
        said = [''.join(getattr(block, 'text', '') for block in message.content) if isinstance(message, UserMessage) else None for message in request.messages]
        after = request.messages[max(n for n, words in enumerate(said) if words is not None and 'nobody reads' not in words) + 1:]
        if any(isinstance(message, UserMessage) for message in after):
            yield Done(assistant(f'I said so.\n{last}' if net == 'words' else last))
        elif any(isinstance(message, ToolResultMessage) for message in after):
            yield Done(assistant('It is 42.' if net else last))
        else:
            yield Done(assistant(f'I look.\n{first}', calls=(ToolCallBlock('c1', 'read', {'path': '/nowhere'}),)))

    live, pictures = engine.url.database, []

    def picture(_conn):
        folder = tmp_path / f'picture{len(pictures)}'
        folder.mkdir()
        for end in ('', '-wal'):
            if (source := type(tmp_path)(live + end)).exists():
                shutil.copy(source, folder / f'db{end}')
        pictures.append(folder / 'db')

    harness = _Harness(engine, tmp_path, 'avibe', [model] * 9, session_id=SID)
    request = harness.request('What is it?', **ASKED)
    tid = _turn(request.context)
    if not net:
        _sent(engine, tid, room=True)  # He was told, so nothing comes back.
    event.listen(engine, 'commit', picture)
    await harness.agent.handle_message(request)
    event.remove(engine, 'commit', picture)
    picture(None)  # The others were taken just before their commit.
    assert len(pictures) > 10
    for number, copy in enumerate(pictures):
        engine.dispose()
        with sqlite3.connect(copy) as source, sqlite3.connect(live) as target:
            source.backup(target)
        again = _Harness(engine, tmp_path, 'avibe', [model] * 9, session_id=SID)
        with engine.begin() as conn:
            turn = message_deliveries.get_turn(conn, tid)
            if resumed := turn['start_receipt_outcome'] == 'accepted':
                response = last_response(conn, SID)
                assert message_deliveries.rotate_restart_generation(
                    conn, tid, expected_version=int(turn['version']), streak=1, response_seq=response and response.context_seq)
        context = request.context
        context.platform_specific.update({'speaks_by_send': True, **({'vibey_resume': True, 'vibey_source_turn_id': tid} if resumed else {})})
        await asyncio.wait_for(again.agent.handle_message(request), 15)
        with engine.connect() as conn:
            news = conn.exec_driver_sql('SELECT facts_json FROM matter_news').scalars().all()
            held, waits = [row['name'] for row in matters.in_hand(conn, SID)], [row['name'] for row in matters.waits(conn, SID)]
            lines = conn.exec_driver_sql('SELECT count(*) FROM messages WHERE author_name = ?', (closing_slip.NET,)).scalar()
        [terminal] = again.controller.terminals
        assert [json.loads(each)['words'] for each in news] == ['free'], number  # Whoever waits is told once, wherever it died.
        assert not terminal['is_error'] and not again.rows('notify') and lines == bool(net), number
        # A step that never came to its end has chosen no silence.
        assert [row['content_text'] for row in again.rows('result')] == (['It is 42.'] if net == 'words' or net and (held, waits) == ([], []) else []), number
        # Between the line and its answer the Turn ends with what was there: the second slip was never written.
        assert (held, waits) == (['quote'], ['b']) or (net and (held, waits) == ([], []) and not again.provider.requests), (number, held, waits)
        context.platform_specific.pop('vibey_resume', None)


def test_the_internal_door(engine, speech_partner):  # noqa: F811
    from types import SimpleNamespace

    from vibe.cli import _bot_speaking_operation

    def door(value=None, caller=None):
        invocation = SimpleNamespace(caller_env={'AVIBE_SESSION_ID': caller} if caller else {}, stores=SimpleNamespace(session_engine=engine))
        answer = _bot_speaking_operation(SimpleNamespace(handle='+slip', value=value), invocation)
        return answer.get('code') or (answer['enabled'], answer['changed'])

    assert door() == (True, False) and door('off') == (False, True) and door('off') == (False, False) and door() == (False, False)
    assert door('on', caller=SID) == 'partner_caller' and door('on') == (True, True)
