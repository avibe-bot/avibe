"""Archived rows and their count follow the reader, not a global archive."""
from urllib.parse import quote
import pytest

from storage import projects_service, topic_list_setting, workbench_sessions_service as sessions
from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID
from storage.db import get_cached_sqlite_engine
from storage.models import agent_sessions, show_pages
from storage.settings_service import upsert_scope
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.test_partner_topics import _answer, partner, topic  # noqa: F401
from tests.test_session_archive import NOW, _insert_def, _insert_run
from tests.test_topic_list import _chat, _create, _restrict
from vibe.sse_broker import broker


URL = '/api/archived-chats'


def test_archive_page_and_count_agree_for_each_reader(management_http, tmp_path):
    with get_cached_sqlite_engine().begin() as conn:
        closed, private, shared = [_create(conn, tmp_path / name) for name in ('closed', 'private', 'shared')]
        _restrict(conn, private, ['someone'])
        _chat(conn, shared)  # still open
        live, stopped, hidden = _chat(conn, shared), _chat(conn, closed), _chat(conn, private)
        root = _chat(conn, title='at home')
        background = _chat(conn, visibility='background')
        im = _chat(conn)
        room = upsert_scope(conn, platform='slack', scope_type='channel', native_id='C1', now=NOW)
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == im).values(scope_id=room))
        _insert_run(conn, session_id=live, run_id='running', status='running')
        for i, sid in enumerate((live, stopped, hidden, root, background, im)):
            sessions.archive_session(conn, sid)
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(updated_at=f'2026-11-0{i+1}'))
        for reserved in ('ses_main', WORKSPACE_NOTICE_SESSION_ID):
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == _chat(conn)).values(
                id=reserved, status='archived', session_anchor='archived:' + reserved))
        projects_service.archive_project(conn, closed['id'])
    owner, viewer = management_http('owner'), management_http('viewer')
    assert owner('GET', URL + '?limit=0').get_json() == {'total': 4, 'rows': [], 'next': None}
    assert viewer('GET', URL + '?limit=0').get_json()['total'] == 1
    [seen] = viewer('GET', URL).get_json()['rows']
    assert seen['id'] == live and seen['code'] == 'forbidden' and not seen['restorable']
    first = owner('GET', URL + '?limit=2&cursor=').get_json()
    assert first['total'] == 4 and first['next']
    assert [r['id'] for r in first['rows']] == [root, hidden]
    assert first['rows'][0] == dict(id=root, project_id=None, project_name=None, title='at home',
                                    archived_at='2026-11-04', restorable=True, code=None, partner=None)
    assert owner('POST', f'/api/sessions/{hidden}/restore').status_code == 200
    last = owner('GET', URL + '?limit=2&cursor=' + first['next']).get_json()
    assert last['next'] is None and last['total'] == 3
    assert [(r['id'], r['project_name'], r['code']) for r in last['rows']] == [
        (stopped, closed['display_name'], 'project_archived'), (live, shared['display_name'], 'archive_unfinished')]
    for row in last['rows']:
        assert not row['restorable']
        assert owner('POST', f"/api/sessions/{row['id']}/restore").get_json()['code'] == row['code']
    assert owner('GET', URL + '?cursor=no').status_code == 400
    assert owner('GET', URL + '?limit=-1').status_code == 400


def test_who_manages_the_instance_lists_and_restores_an_archived_topic_while_topics_are_on(management_http, topic, monkeypatch):
    sid, pid = topic
    owner = management_http('owner')
    path = f'/api/sessions/{sid}'
    with get_cached_sqlite_engine().begin() as conn:
        chat = _chat(conn)
        sessions.archive_session(conn, chat)
    stamp = '2099-01-01T00:00:00Z'
    monkeypatch.setattr(sessions, '_utc_now_iso', lambda: stamp)
    assert owner('DELETE', path).get_json()['updated_at'] == stamp
    assert owner('GET', URL + '?limit=0').get_json()['total'] == 2
    first = owner('GET', URL + '?limit=1').get_json()
    [row] = first['rows']
    assert first['total'] == 2 and first['next'] and row['restorable']
    assert (row['id'], row['partner'], row['project_id'], row['archived_at']) == (sid, 'research', pid, stamp)
    last = owner('GET', URL + '?limit=1&cursor=' + first['next']).get_json()
    assert last['next'] is None and [r['id'] for r in last['rows']] == [chat]
    for role in ('viewer', 'member', 'owner'):
        reader = management_http(role, access_source='organization_group')
        page = reader('GET', URL).get_json()
        expected = [] if role == 'viewer' else [sid, chat]
        assert [r['id'] for r in page['rows']] == expected
        assert page['total'] == reader('GET', URL + '?limit=0').get_json()['total'] == len(expected)
        if role == 'viewer':
            assert reader('POST', path + '/restore').status_code in (403, 404)
        else:
            assert reader('POST', path + '/restore').status_code == 200
            assert reader('DELETE', path).get_json()['status'] == 'archived'


def test_archived_topic_keeps_a_late_answer_after_partner_removal(management_http, topic, partner, monkeypatch):
    sid, pid = topic
    owner = management_http('owner')
    path = f'/api/sessions/{sid}'
    assert owner('DELETE', path).get_json()['status'] == 'archived'
    with get_cached_sqlite_engine().begin() as conn:
        answer = _answer(conn, sid)
    partner[1].remove_bot(partner[0].handle)
    [row] = owner('GET', URL).get_json()['rows']
    assert row['id'] == sid and row['partner'] == 'research' and row['restorable']
    assert owner('GET', f'/api/topic-list/row/{sid}').status_code == 404
    events = []
    monkeypatch.setattr(broker, 'publish', lambda kind, data: events.append((kind, data)))
    monkeypatch.setattr(sessions, '_utc_now_iso', lambda: '2099-02-01T00:00:00Z')
    restored = owner('POST', path + '/restore').get_json()['session']
    assert restored['updated_at'] == '2099-02-01T00:00:00Z'
    assert restored['session_anchor'] == sid and restored['project_id'] == pid
    assert owner('POST', path + '/restore').get_json()['session'] == restored
    [(kind, event)] = events
    assert (kind, event['event'], event['project_id']) == ('session.activity', 'restored', pid)
    live = owner('GET', f'/api/topic-list/row/{sid}').get_json()['row']
    assert live['unread'] == 1 and live['sentence']['message_id'] == answer
    assert answer in owner('GET', path + '/messages').text
    assert owner('POST', path + '/messages', payload={'text': 'no'}).get_json()['code'] == 'bot_unavailable'


def test_archived_project_blocks_both_topic_restore_paths(management_http, topic):
    sid, pid = topic
    owner = management_http('owner')
    path = f'/api/sessions/{sid}'
    assert owner('DELETE', path).status_code == 200
    with get_cached_sqlite_engine().begin() as conn:
        projects_service.archive_project(conn, pid)
    [row] = owner('GET', URL).get_json()['rows']
    assert not row['restorable'] and row['code'] == 'project_archived'
    for response in (owner('POST', path + '/restore'), owner('PATCH', path, payload={'status': 'active'})):
        assert response.status_code == 409 and response.get_json()['code'] == row['code']


def test_archive_preview_distinguishes_live_offline_and_absent_pages(management_http):
    owner = management_http('member')
    with get_cached_sqlite_engine().begin() as conn:
        sid = _chat(conn)
        _insert_def(conn, def_id='one', session_id=sid, definition_type='scheduled')
        _insert_def(conn, def_id='two', session_id=sid, definition_type='watch')
    path = f'/api/sessions/{sid}/archive-preview'
    assert owner('GET', path).get_json()['show_page_online'] is False
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(show_pages.insert().values(session_id=sid, access_mode='public', access_revision=0,
                                                 share_id='link', created_at=NOW, updated_at=NOW))
    assert owner('GET', path).get_json() == {'tasks': 1, 'watches': 1, 'queued': 0, 'runs': 0, 'show_page_online': True}
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(show_pages.update().where(show_pages.c.session_id == sid).values(offline_at=NOW))
    assert owner('GET', path).get_json()['show_page_online'] is False


def test_archived_chats_search_matches_title_live_partner_and_project_with_cursor_pagination(
    management_http, partner, tmp_path
):
    bot, bot_service = partner
    extra_bot = bot_service.create_bot(display_name='产品伙伴', handle='planner')
    main_bot = bot_service.ensure_main_bot()
    with get_cached_sqlite_engine().begin() as conn:
        proj_alpha = _create(conn, tmp_path / 'alpha')
        proj_beta = _create(conn, tmp_path / 'beta')
        _restrict(conn, proj_beta, ['someone'])

        t_partner = sessions.create_partner_topic(
            conn, agent_id=extra_bot.agent.id, title='发布节奏复盘', project_id=proj_alpha['id'], opened_from=None
        )
        t_main = sessions.create_partner_topic(
            conn, agent_id=main_bot.agent.id, title='主伙伴话题', project_id=None, opened_from=None
        )
        t_removed = sessions.create_partner_topic(
            conn, agent_id=bot.agent.id, title='旧伙伴遗留', project_id=proj_alpha['id'], opened_from=None
        )
        c_alpha_1 = _chat(conn, proj_alpha, title='100% 覆盖率检查')
        c_alpha_2 = _chat(conn, proj_alpha, title='Straße Über review')
        c_beta = _chat(conn, proj_beta, title='Private Beta Note')
        c_home = _chat(conn, title='Weekly Review')

        ordered = [c_home, c_beta, c_alpha_2, c_alpha_1, t_removed, t_main, t_partner]
        for idx, sid in enumerate(ordered, start=1):
            sessions.archive_session(conn, sid)
            conn.execute(
                agent_sessions.update()
                .where(agent_sessions.c.id == sid)
                .values(updated_at=f'2026-12-0{idx}T00:00:00Z')
            )
    # Removing `research` keeps its stored display_name ("Research") visible as partner_name.
    bot_service.remove_bot(bot.handle)

    owner = management_http('owner')
    viewer = management_http('viewer')

    # 1. Title substring (ASCII case-insensitive, Unicode casefold Straße/Über, and SQL LIKE `%`).
    res_title = owner('GET', f'{URL}?q={quote("weekly")}&limit=10').get_json()
    assert res_title['total'] == 1 and [r['id'] for r in res_title['rows']] == [c_home]

    res_pct = owner('GET', f'{URL}?q={quote("100%")}&limit=10').get_json()
    assert res_pct['total'] == 1 and [r['id'] for r in res_pct['rows']] == [c_alpha_1]

    res_unicode_exact = owner('GET', f'{URL}?q={quote("Straße")}&limit=10').get_json()
    assert res_unicode_exact['total'] == 1 and [r['id'] for r in res_unicode_exact['rows']] == [c_alpha_2]
    res_unicode_folded = owner('GET', f'{URL}?q={quote("strasse über")}&limit=10').get_json()
    assert res_unicode_folded['total'] == 1 and [r['id'] for r in res_unicode_folded['rows']] == [c_alpha_2]

    # 2. Live partner display_name, handle, and main Bot default zh/en names (歪比 / Vibey).
    res_partner_name = owner('GET', f'{URL}?q={quote("产品伙伴")}&limit=10').get_json()
    assert res_partner_name['total'] == 1 and [r['id'] for r in res_partner_name['rows']] == [t_partner]
    assert res_partner_name['rows'][0]['partner_name'] == '产品伙伴'

    res_partner_handle = owner('GET', f'{URL}?q={quote("planner")}&limit=10').get_json()
    assert res_partner_handle['total'] == 1 and [r['id'] for r in res_partner_handle['rows']] == [t_partner]

    res_main_zh = owner('GET', f'{URL}?q={quote("歪比")}&limit=10').get_json()
    assert res_main_zh['total'] == 1 and [r['id'] for r in res_main_zh['rows']] == [t_main]
    res_main_en = owner('GET', f'{URL}?q={quote("Vibey")}&limit=10').get_json()
    assert res_main_en['total'] == 1 and [r['id'] for r in res_main_en['rows']] == [t_main]

    # 3. Removed partner: stored display_name ("Research") is returned on the row and searchable,
    #    while internal project IDs (proj_...) do not leak when display_name is present.
    res_removed_partner = owner('GET', f'{URL}?q={quote("Research")}&limit=10').get_json()
    assert res_removed_partner['total'] == 1 and [r['id'] for r in res_removed_partner['rows']] == [t_removed]
    assert res_removed_partner['rows'][0]['partner_name'] == 'Research'

    assert owner('GET', f'{URL}?q={quote("proj_")}&limit=10').get_json() == {'total': 0, 'rows': [], 'next': None}

    res_removed_title = owner('GET', f'{URL}?q={quote("旧伙伴遗留")}&limit=10').get_json()
    assert res_removed_title['total'] == 1 and [r['id'] for r in res_removed_title['rows']] == [t_removed]

    # 4. Project name matches with cursor pagination across multiple pages.
    p1 = owner('GET', f'{URL}?q={quote("alpha")}&limit=2').get_json()
    assert p1['total'] == 4 and p1['next']
    assert [r['id'] for r in p1['rows']] == [t_partner, t_removed]
    p2 = owner('GET', f'{URL}?q={quote("alpha")}&limit=2&cursor={quote(p1["next"])}').get_json()
    assert p2['total'] == 4 and p2['next'] is None
    assert [r['id'] for r in p2['rows']] == [c_alpha_1, c_alpha_2]

    # 5. Multi-term query spans partner + project (or title + project).
    res_multi = owner('GET', f'{URL}?q={quote("产品伙伴 alpha")}&limit=10').get_json()
    assert res_multi['total'] == 1 and [r['id'] for r in res_multi['rows']] == [t_partner]

    # 6. Viewer authorization holds under search (cannot discover restricted project or archived partner topics).
    viewer_alpha = viewer('GET', f'{URL}?q={quote("alpha")}&limit=10').get_json()
    assert viewer_alpha['total'] == 2 and [r['id'] for r in viewer_alpha['rows']] == [c_alpha_1, c_alpha_2]
    assert viewer('GET', f'{URL}?q={quote("beta")}&limit=10').get_json() == {'total': 0, 'rows': [], 'next': None}
    assert viewer('GET', f'{URL}?q={quote("产品伙伴")}&limit=10').get_json() == {'total': 0, 'rows': [], 'next': None}

    # 7. Nothing found & whitespace-only query.
    assert owner('GET', f'{URL}?q={quote("no-such-match")}&limit=10').get_json() == {'total': 0, 'rows': [], 'next': None}
    assert owner('GET', f'{URL}?q=%20%20%20&limit=10').get_json()['total'] == 7
