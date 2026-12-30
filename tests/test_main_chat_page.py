"""A page of a partner's main chat is counted in what its reader sees.

With "Hide details" on, the reports of Watches and Tasks and the letters of other Agents are not drawn. They are most of
what a busy partner's main chat holds, and a page of them showed nothing.
"""

import pytest

from storage import messages_service
from tests.test_partner_topic_talk import create, talk  # noqa: F401
from tests.test_room_cards import ask, cards  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401

PERSON = 'ses_main'
PATH = f'/api/sessions/{PERSON}'


@pytest.fixture
def busy(talk):  # noqa: F811
    """300 rows: fifty exchanges, and after them two hundred reports he does not see."""
    engine, owner, _ = talk
    with engine.begin() as conn:
        for n in range(300):
            seen = n < 100
            author = ('user', 'agent')[n % 2] if seen else 'harness'
            row = messages_service.append(
                conn, scope_id=None, session_id=PERSON, platform='avibe', author=author, source=author,
                message_type={'user': 'user', 'agent': 'result', 'harness': 'harness'}[author],
                text=f'{"word" if seen else "report"} {n}')
            conn.exec_driver_sql('UPDATE messages SET created_at=?, delivered_at=NULL WHERE id=?',
                                 (f'2026-12-26T{n // 60:02d}:{n % 60:02d}:00Z', row['id']))
    return engine, owner


def texts(page):
    return [row['text'] for row in page['messages']]


def words(first, last):
    return [f'word {n}' for n in range(first, last)]


def test_it_opens_with_a_page_he_can_see(busy):
    _, owner = busy
    for page in (owner('GET', PATH + '/bootstrap').get_json(), owner('GET', PATH + '/messages?tail=1&limit=50').get_json()):
        assert texts(page) == words(50, 100) and page['next_before_id']
    older = owner('GET', f'{PATH}/messages?limit=50&before_id={page["next_before_id"]}').get_json()
    assert texts(older) == words(0, 50) and older['next_before_id'] is None  # The beginning.


def test_a_jump_and_what_comes_after_it_are_counted_the_same(busy):
    engine, owner = busy
    with engine.connect() as conn:
        [target, report] = [conn.exec_driver_sql('SELECT id FROM messages WHERE content_text=?', (text,)).scalar_one()
                            for text in ('word 60', 'report 250')]
    around = owner('GET', f'{PATH}/messages?limit=10&around_id={target}').get_json()
    assert texts(around) == words(50, 71) and around['next_before_id'] and around['next_after_id']
    newer = owner('GET', f'{PATH}/messages?limit=50&after_id={around["next_after_id"]}').get_json()
    assert texts(newer) == words(71, 100) and newer['next_after_id'] is None
    # A link to a report he does not see leads to where it stood.
    assert texts(owner('GET', f'{PATH}/messages?limit=10&around_id={report}').get_json()) == words(90, 100)


def test_who_sees_the_details_gets_them_and_who_only_reads_never_does(busy, management_http):  # noqa: F811
    _, owner = busy
    reader = management_http('viewer')
    assert owner('PATCH', '/api/bots/main', payload={'hide_details': False}).status_code == 200
    assert texts(owner('GET', PATH + '/bootstrap').get_json()) == [f'report {n}' for n in range(250, 300)]
    assert texts(reader('GET', PATH + '/bootstrap').get_json()) == words(50, 100)
    assert owner('PATCH', '/api/bots/main', payload={'hide_details': True}).status_code == 200
    assert texts(owner('GET', PATH + '/bootstrap').get_json()) == words(50, 100)


def test_a_topic_is_counted_the_same_also_when_its_partner_is_gone(talk):  # noqa: F811
    engine, owner, _ = talk
    topic = create(owner)
    with engine.begin() as conn:
        for n in range(60):
            author = 'user' if n < 2 else 'harness'
            messages_service.append(conn, scope_id=None, session_id=topic, platform='avibe', author=author, source=author,
                                    message_type=author, text=f'{"word" if n < 2 else "report"} {n}')
    assert texts(owner('GET', f'/api/sessions/{topic}/bootstrap').get_json()) == words(0, 2)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agent_sessions SET metadata_json=json_set(metadata_json,'$.partner_agent_id','gone') WHERE id=?", (topic,))
    page = owner('GET', f'/api/sessions/{topic}/bootstrap').get_json()
    assert texts(page) == words(0, 2) and page['details_hidden']


def test_what_he_does_not_see_still_counts_for_what_it_began(busy, ask, monkeypatch):  # noqa: F811
    """A form asked for after a report has no message to hang on, and what failed before a report cannot be tried again."""
    engine, owner = busy
    with engine.connect() as conn:
        [word, report] = [conn.exec_driver_sql('SELECT id FROM messages WHERE content_text=?', (text,)).scalar_one()
                          for text in ('word 98', 'report 299')]
    for name, message in (('WORD_KEY', word), ('REPORT_KEY', report)):
        monkeypatch.setenv('AVIBE_CALLER_MESSAGE_ID', message)
        assert ask(name) == 0

    def elsewhere():
        return {name for name, row in cards(owner, PERSON).items() if row.get('from_elsewhere')}

    def last():
        return [owner('GET', PATH + path).get_json()['last_detail_at'] for path in ('/bootstrap', '/messages?tail=1&limit=50')]

    assert elsewhere() == {'REPORT_KEY'}
    assert last() == ['2026-12-26T04:59:00Z'] * 2
    assert owner('PATCH', '/api/bots/main', payload={'hide_details': False}).status_code == 200
    assert elsewhere() == set() and last() == [None] * 2
