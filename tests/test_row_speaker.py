"""A row's words follow its visible clock; its read boundary does not."""
import json

import pytest
from sqlalchemy import select

from storage import messages_service as service, topic_list, topic_list_setting
from storage.db import get_cached_sqlite_engine
from storage.models import messages
from tests.test_core_services_sessions import isolated_state  # noqa: F401
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.test_partner_topics import partner  # noqa: F401
from tests.test_topic_list import _answer, _chat, _create, _event, event_counter
from tests.two_rooms import in_every_room, open_conversation
from vibe.authorization import AuthorizationContext, instance_owner_context


def _send(conn, sid, text, *, author='user', author_id='local', kind='user', **fields):
    return service.append(conn, scope_id=None, session_id=sid, platform='avibe', author=author,
                          author_id=author_id, message_type=kind, text=text, **fields)['id']


def test_latest_words_do_not_move_the_unread_boundary(management_http, tmp_path):
    db = get_cached_sqlite_engine()
    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
        sid = _chat(conn, _create(conn, tmp_path / 'example'))
        reply = _answer(conn, sid, 'old', content={'revision': 2})
        last = _send(conn, sid, 'My question?\nExtra')
        at = conn.scalar(select(messages.c.created_at).where(messages.c.id == last))
        _answer(conn, sid, 'work', kind='assistant')
        conn.execute(messages.update().where(messages.c.id == reply).values(content_text='rewritten'))
        raw = service.get_inbox_session(conn, sid)
    assert 'speaker' not in json.dumps(raw) and 'author_id' not in json.dumps(raw)
    phone = AuthorizationContext(instance_role='owner', is_remote=True, instance_access_source='owner', subject='owner')
    short = {'text': 'My question?', 'speaker': {'kind': 'you'}}
    card, = management_http('owner')('GET', f'/api/inbox?session={sid}').get_json()['sessions']
    for result in (card, _event('inbox.session.updated', raw, phone)):
        assert result['summary'] == short
        assert result['preview_message_id'] == reply and result['preview_text'] == 'rewritten'
        assert result['last_activity_at'] == at and result['unread_count'] == 1
    with db.connect() as conn:
        row = topic_list.read_row(conn, phone, sid)['row']
    assert row['sentence'] == _event('inbox.session.updated', raw, phone)['sentence'] == dict(short, message_id=last, at=at)


@pytest.mark.parametrize('kind,author,text,content,expected', [
    ('user', 'user', '', {'attachments': [{'kind': 'image', 'name': 'IMG.png'}]}, {'kind': 'image', 'text': ''}),
    ('user', 'user', '', {'attachments': [{'kind': 'file', 'name': 'minutes.pdf'}]}, {'text': 'minutes.pdf'}),
    ('user', 'user', '？', {}, {'text': '？'}),
    ('user', 'user', '', {'attachments': [{'kind': 'file', 'name': '**#<sesabc>**.md'}]}, {'text': '**#<sesabc>**.md'}),
    ('result', 'agent', '!' * 100, {}, {'text': '!' * 30 + '…'}),
    ('result', 'agent', '🙂', {}, {'text': '🙂'}),
    ('notify', 'agent', 'Note', {}, {'text': 'Note'}),
    ('error', 'agent', 'Failure', {}, {'text': 'Failure'}),
    ('annotation', 'harness', 'Review', {'annotation': {'direction': 'user'}}, {'text': 'Review'}),
    ('annotation', 'agent', '', {'annotation': {'direction': 'agent'}}, {'text': '', 'kind': 'annotation'}),
])
def test_one_line_for_both_lists(isolated_state, kind, author, text, content, expected):
    owner = instance_owner_context()
    with get_cached_sqlite_engine().begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
        sid = _chat(conn)
        _answer(conn, sid, 'before')
        mid = _send(conn, sid, text, author=author, kind=kind, content=content)
        if author != 'agent':
            expected = dict(expected, speaker={'kind': 'you'})
        card, = service.list_inbox_sessions(conn, authorization_context=owner)['sessions']
        row, = topic_list.snapshot(conn, owner)['root']['rows']
        assert card['summary'] == expected
        assert row['sentence'] == dict(expected, message_id=mid, at=card['last_activity_at'])


def test_harness_previews_do_not_speak_or_admit_a_chat(isolated_state):
    owner = instance_owner_context()
    with get_cached_sqlite_engine().begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
        sid, empty = _chat(conn), _chat(conn)
        mid = _answer(conn, sid, 'Visible')
        at = conn.scalar(select(messages.c.created_at).where(messages.c.id == mid))
        vault = _answer(conn, sid, 'Internal', kind='vault')
        _answer(conn, empty, 'Only internal', kind='vault')
        card, = service.list_inbox_sessions(conn, authorization_context=owner)['sessions']
        assert card['last_activity_at'] == at and card['summary'] == {'text': 'Visible'}
        assert card['preview_message_id'] == vault and card['preview_text'] == 'Internal'
        assert topic_list.read_row(conn, owner, sid)['row']['sentence'] == {'message_id': mid, 'at': at, 'text': 'Visible'}
        assert topic_list.read_row(conn, owner, empty)['row']['sentence'] is None
        _answer(conn, sid, '', content={'withdrawn': True, 'revision': 2})
        card = service.get_inbox_session(conn, sid)
        assert card['preview_message_id'] == vault and card['summary'] == {'text': 'Visible'}
        assert card['last_activity_at'] != at


def test_local_show_note_comes_from_the_owner(isolated_state):
    from contextlib import closing
    from core.show_session_events import ShowSessionEventStore

    db = get_cached_sqlite_engine()
    with db.begin() as conn:
        sid = _chat(conn)
        _answer(conn, sid, 'Before')
    with closing(ShowSessionEventStore()) as store:
        store.append(sid, {'type': 'human.annotation.created', 'annotation': {'comment': 'Here',
                         'anchor': {'kind': 'text-range', 'textQuote': 'Section'}}})
    with db.connect() as conn:
        card = service.get_inbox_session(conn, sid, authorization_context=instance_owner_context())
        assert card['summary'] == {'text': 'Here', 'speaker': {'kind': 'you'}}


def test_broken_card_is_dropped_not_a_stream_failure(isolated_state, monkeypatch):
    from vibe.ui_server import _workbench_event_payload_for_context

    def fail(*args, **kwargs):
        raise RuntimeError('unavailable')

    monkeypatch.setattr(service, 'get_inbox_session', fail)
    for data in [{'session_id': 'sesabc', 'preview_message_id': 'id'}, {'revision': 1}]:
        assert _workbench_event_payload_for_context(instance_owner_context(), 'inbox.session.updated',
                                                   json.dumps({'data': data})) is None


@pytest.mark.parametrize('case', ['note', 'steps', 'topic input', 'withdrawn', 'changed', 'Vault', 'suppressed',
                                 'notice', 'error', 'file', 'output'])
def test_line_only_shows_the_readers_transcript(partner, tmp_path, case):
    from contextlib import closing
    from core.show_session_events import ShowSessionEventStore
    from tests.test_partner_topics import _topic

    db = get_cached_sqlite_engine()
    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
        project = _create(conn, tmp_path / 'examples')
        sid = _topic(conn, partner[0], project['id'])
        first = _answer(conn, sid, 'Earlier')
        if case in ('steps', 'Vault', 'suppressed'):
            _answer(conn, sid, 'Internal', kind={'steps': 'assistant', 'Vault': 'vault', 'suppressed': 'interim'}[case],
                    metadata={'delivery_suppressed': True})
        elif case == 'withdrawn':
            _answer(conn, sid, '', content={'withdrawn': True, 'revision': 2, 'model': {'text': 'Original'}})
        elif case == 'changed':
            _answer(conn, sid, 'Changed', content={'revision': 2, 'model': {'text': 'Original'}})
        elif case in ('notice', 'error', 'output'):
            _answer(conn, sid, 'Public', kind='notify' if case == 'notice' else case,
                    metadata={'local_error_detail': 'Diagnostic', '_memory_private': 'Internal'})
        elif case == 'topic input':
            _send(conn, sid, 'Question')
        elif case == 'file':
            _send(conn, sid, '', content={'attachments': [{'kind': 'file', 'name': 'Paper.pdf', 'path': 'Internal'}]})
    if case == 'note':
        with closing(ShowSessionEventStore()) as store:
            store.append(sid, {'type': 'human.annotation.created', 'annotation': {'comment': 'Private note'}})
    with db.connect() as conn:
        raw = service.get_inbox_session(conn, sid)
        for reader in (instance_owner_context(), AuthorizationContext(instance_role='member', is_remote=True, subject='manager'),
                       AuthorizationContext(instance_role='viewer', is_remote=True, subject='viewer')):
            transcript = service.list_session_messages(conn, session_id=sid, authorization_context=reader,
                                                       types=service.TRANSCRIPT_TYPES)['messages']
            by_id = {m['id']: m for m in transcript}
            sentence = topic_list.read_row(conn, reader, sid)['row']['sentence']
            assert sentence and sentence['message_id'] in by_id
            if case in ('steps', 'Vault', 'suppressed', 'withdrawn'):
                assert sentence['message_id'] == first
            visible = by_id[sentence['message_id']]
            words = visible['content']['attachments'][0]['name'] if case == 'file' else visible['text']
            line = {k: v for k, v in sentence.items() if k not in ('message_id', 'revision', 'at')}
            assert line['text'] == words
            if not words:
                assert line == {'text': '', 'kind': 'annotation'}
            card = service.get_inbox_session(conn, sid, authorization_context=reader)
            assert card['summary'] == line
            event = _event('inbox.session.updated', raw, reader)
            if event is not None:
                assert event['summary'] == line and event['sentence'] == sentence
            live = _event('session.activity', {'session_id': sid, 'event': 'user_message'}, reader)
            assert live['sentence'] == sentence


def test_live_base_event_survives_failed_list_projection(isolated_state, monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError('list unavailable')

    with get_cached_sqlite_engine().begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
        sid = _chat(conn)
        _answer(conn, sid, 'Before')
        _send(conn, sid, 'My words')
        raw = service.get_inbox_session(conn, sid)
    monkeypatch.setattr(topic_list, 'activity_fields', unavailable)
    activity = {'session_id': sid, 'event': 'archived'}
    assert _event('session.activity', activity) == activity
    card = _event('inbox.session.updated', raw)
    assert card['summary'] == {'text': 'My words', 'speaker': {'kind': 'you'}}
    assert 'sentence' not in card and 'sorted_at' not in card


def test_blank_filename_has_no_summary(isolated_state):
    with get_cached_sqlite_engine().begin() as conn:
        sid = _chat(conn)
        _answer(conn, sid, 'Before')
        _send(conn, sid, '', content={'attachments': [{'kind': 'file', 'name': '   '}]})
        assert service.get_inbox_session(conn, sid)['summary'] is None


def test_user_only_activity_has_a_sentence_not_an_inbox_card(isolated_state):
    with get_cached_sqlite_engine().begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
        sid = _chat(conn)
        mid = _send(conn, sid, 'First')
        assert service.get_inbox_session(conn, sid) is None
    event = _event('session.activity', {'session_id': sid, 'event': 'user_message'})
    assert event['sentence'] == {'message_id': mid, 'at': event['sorted_at'], 'text': 'First', 'speaker': {'kind': 'you'}}


@pytest.mark.parametrize('instance_kind', ['personal', 'organization'])
def test_one_label_batch_and_two_readers_of_the_same_event(isolated_state, instance_kind):
    from config.v2_settings import SettingsStore
    from tests.test_org_sender_identity import _authorize, INSTANCE_ID, FOREIGN_INSTANCE_ID
    from tests.ui_server_test_helpers import _save_config

    _save_config(isolated_state, paired=True, instance_kind=instance_kind)
    SettingsStore.reset_instance()
    _authorize(instance_id=INSTANCE_ID, subject='amy', email='Amy@example.org')
    _authorize(instance_id=FOREIGN_INSTANCE_ID, subject='gone', email='Other@example.org')
    db = get_cached_sqlite_engine()
    owner = instance_owner_context()
    amy = AuthorizationContext(instance_role='member', subject='amy', instance_id=INSTANCE_ID, is_remote=True)
    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {'enabled': True})
        project = _create(conn, isolated_state / 'team')
        ids = []
        for author_id in ('remote:amy', 'remote:gone', None):
            sid = _chat(conn, project)
            ids.append(sid)
            _answer(conn, sid, 'Earlier')
            _send(conn, sid, 'Question', author_id=author_id)
        raw = service.get_inbox_session(conn, ids[0])
        with event_counter(db) as calls:
            cards = {v['session_id']: v['summary'] for v in service.list_inbox_sessions(conn, authorization_context=owner)['sessions']}
        assert cards[ids[0]] == {'text': 'Question', 'speaker': {'kind': 'person', 'name': 'Amy'}}
        assert cards[ids[1]] == cards[ids[2]] == {'text': 'Question'}
        assert sum('FROM remote_access_authorizations' in sql for sql, _ in calls) == 1
    assert raw['summary'] == {'text': 'Question'}
    for reader, who in [(amy, {'kind': 'you'}), (owner, {'kind': 'person', 'name': 'Amy'})]:
        event = _event('inbox.session.updated', raw, reader)
        assert event['sentence']['speaker'] == event['summary']['speaker'] == who
        assert not any(key in json.dumps(event) for key in ('remote:', 'example.org', 'author_id'))


@pytest.mark.parametrize('state,expiry', [('current', None), ('current', 1), ('revoked', None)])
def test_legacy_remote_owner_uses_paired_grant_without_snapshot(isolated_state, state, expiry):
    from config.v2_settings import SettingsStore
    from storage.remote_access_authorization_service import upsert_scoped
    from tests.test_org_sender_identity import INSTANCE_ID
    from tests.ui_server_test_helpers import _save_config

    _save_config(isolated_state, paired=True, instance_kind='personal')
    SettingsStore.reset_instance()
    upsert_scoped(reference=None, instance_id=INSTANCE_ID, subject='account', email='Pat@example.org',
                  scope_kind='instance', scope_ref=INSTANCE_ID, authorization_state=state,
                  claims={'vibe_instance_access_source': None, 'instance_access_source': 'owner'}, last_checked_at=1, updated_at=1)
    db = get_cached_sqlite_engine()
    if expiry:
        with db.begin() as conn:
            conn.exec_driver_sql('UPDATE remote_access_authorizations SET expires_at=? WHERE subject=?', (expiry, 'account'))
    phone = AuthorizationContext(is_remote=True, subject='account', instance_role='owner', instance_access_source='owner')
    member = AuthorizationContext(is_remote=True, subject='member', instance_role='member')
    with db.begin() as conn:
        sid = _chat(conn, _create(conn, isolated_state / 'paired'))
        _answer(conn, sid, 'Before')
        _send(conn, sid, 'Legacy', author_id='remote:account')
        raw = service.get_inbox_session(conn, sid)
    for reader, speaker in [(instance_owner_context(), {'kind': 'you'}), (phone, {'kind': 'you'}),
                            (member, {'kind': 'person', 'name': 'Pat'})]:
        with event_counter(db) as calls:
            assert _event('inbox.session.updated', raw, reader)['summary'] == {'text': 'Legacy', 'speaker': speaker}
        assert sum('FROM remote_access_authorizations' in sql for sql, _ in calls) <= 1


@pytest.fixture
def conversation(request, isolated_state):
    db = get_cached_sqlite_engine()
    topic_list_setting.apply(db, {'enabled': True})
    if request.param == 'chat':
        with db.begin() as conn:
            return _chat(conn)
    return open_conversation(request.param)


@in_every_room
def test_accepted_message_after_revision_is_published_in_its_own_room(conversation, monkeypatch):
    from core.inbox_events import bus
    from core.session_turns import SessionTurnManager
    from storage.agent_session_rows import is_bot_session_id, is_partner_topic
    from storage.resource_access_service import metadata_with_resource_user_context
    from storage.rooms import heard_id

    sid = conversation
    phone = AuthorizationContext(instance_role='owner', is_remote=True, instance_access_source='owner', subject='account')
    with get_cached_sqlite_engine().begin() as conn:
        _answer(conn, sid, 'Revised', content={'revision': 2})
        mid = _send(conn, sid, 'Mine', author_id='remote:account', metadata=metadata_with_resource_user_context({}, phone))
        _send(conn, sid, 'machine input', author='harness', author_id=None, kind='harness')
    sent = {}
    monkeypatch.setattr(bus, 'publish', lambda kind, data: sent.update({kind: data}))
    SessionTurnManager()._publish_materialized_delivery(heard_id(sid, mid))
    raw = sent['inbox.session.updated']
    assert raw['summary'] == {'text': 'Mine'}
    if is_bot_session_id(sid) or is_partner_topic(sid):
        assert raw['revision'] == 2
    event = _event('inbox.session.updated', raw)
    assert event['summary'] == {'text': 'Mine', 'speaker': {'kind': 'you'}}
    assert event['preview_text'] == 'Revised'


def test_nondispatched_show_note_refreshes_existing_card(isolated_state, monkeypatch):
    from vibe.sse_broker import broker
    from vibe.ui_server import _publish_show_session_event

    with get_cached_sqlite_engine().begin() as conn:
        sid = _chat(conn)
        _answer(conn, sid, 'Before')
        mid = _send(conn, sid, 'On the page', author='agent', kind='annotation', content={'annotation': {'direction': 'agent'}})
        message = service.get_message(conn, mid)
    sent = {}
    monkeypatch.setattr(broker, 'publish', lambda kind, data: sent.update({kind: data}))
    _publish_show_session_event({'session_id': sid, 'message': message})
    assert sent['inbox.session.updated']['summary'] == {'text': 'On the page'}
