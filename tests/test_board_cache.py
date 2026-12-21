"""Whiteboard sharing must not cross readers or outlive committed reader actions."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from core.services import live_board
from storage import envelopes, session_digest
from storage.db import get_cached_sqlite_engine
from tests.test_inbox_questions import _chat, _run
from tests.test_open_envelopes import _ask
from tests.test_ui_session_stream import _make_session, isolated_state  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import board_cache, ui_server
from vibe.authorization import AuthorizationContext


@pytest.mark.parametrize('inbox', [False, True])
def test_same_principal_shares_one_read_until_expiry_or_switch_change(isolated_state, monkeypatch, inbox):
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        session_digest.update_settings(conn, {'enabled': True})
    entered, joined, release = Event(), Event(), Event()
    wait_for = board_cache._ready.wait_for

    def joining(predicate):
        joined.set()
        return wait_for(predicate)

    monkeypatch.setattr(board_cache._ready, 'wait_for', joining)
    module, name = (envelopes, 'open_rows') if inbox else (live_board, 'read_snapshot')
    original = getattr(module, name)
    calls = []

    def observe(*args):
        calls.append(args[1].subject)
        entered.set()
        assert release.wait(5)
        return original(*args)

    def read(subject='alice', language='en', role='member'):
        with engine.connect() as conn:
            return board_cache.read(conn, AuthorizationContext(instance_role=role, subject=subject), language, inbox=inbox)

    now = 0.0
    monkeypatch.setattr(board_cache, 'monotonic', lambda: now)
    monkeypatch.setattr(module, name, observe)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(read)
        assert entered.wait(5)
        second = pool.submit(read)
        try:
            assert joined.wait(5)
        finally:
            release.set()
        assert first.result()['enabled'] and second.result()['enabled']
    now = 2.49
    assert read()['enabled'] and calls == ['alice']
    if not inbox:
        # Even a panel miss shares this principal's board, never a tree per URL.
        with engine.connect() as conn:
            context = AuthorizationContext(instance_role='member', subject='alice')
            assert board_cache.read(conn, context, 'en', dispatches_for='missing') is None
        assert calls == ['alice']
    read('bob')
    read(language='zh')
    read(role='owner')
    assert calls == ['alice', 'bob', 'alice', 'alice']
    now = 2.5
    assert read()['enabled'] and len(calls) == 5
    with engine.begin() as conn:
        session_digest.update_settings(conn, {'enabled': False})
    assert not read()['enabled']


def test_dismiss_fences_a_slow_snapshot_and_undo_refreshes_both_feeds(isolated_state, tmp_path, monkeypatch):
    _, sid = _make_session(tmp_path)
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        session_digest.update_settings(conn, {'enabled': True})
        _ask(conn, sid, 'ask')
        _chat(conn, 'lead')
        _run(conn, sid, 'lead', 'child')
    client = ui_server.app.test_client()
    panel = '/api/board/sessions/lead/dispatches'
    assert client.get(panel).get_json()['rows'][0]['asks_open'] == 1
    root = '/api/inbox/envelopes'
    assert client.get('/api/board').get_json()['sessions'][0]['asks_open'] == 1
    entered, release = Event(), Event()
    original = envelopes.open_rows

    def blocked(*args):
        result = original(*args)
        entered.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(envelopes, 'open_rows', blocked)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(ui_server.app.test_client().get, root)
        assert entered.wait(5)
        try:
            assert client.post(root + '/ask/dismiss', headers=csrf_headers(client)).status_code == 200
        finally:
            release.set()
        assert pending.result().get_json()['rows'] == []
    assert client.get(root).get_json()['rows'] == []
    assert client.get('/api/board').get_json()['sessions'] == []
    assert client.get(panel).get_json()['rows'] == []
    assert client.post(root + '/ask/reopen', headers=csrf_headers(client)).status_code == 200
    assert client.get(root).get_json()['rows'][0]['message_id'] == 'ask'
    assert client.get(panel).get_json()['rows'][0]['asks_open'] == 1
    assert client.get('/api/board').get_json()['sessions'][0]['asks_open'] == 1
