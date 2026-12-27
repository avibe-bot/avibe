"""A person's `#<id>` mentions appear as a `mentions` fact in the one input header line,
resolved under the sender's own authority and closed when the reader is unknown or topics are off.
"""
from __future__ import annotations

import asyncio

from core.agent_input import MentionedEntry
from core.mention_resolution import resolve_input_mentions
from storage import (
    project_access_service as access,
    topic_list_setting,
    workbench_sessions_service as sessions,
)
from storage.agent_session_rows import visible_bot_session_agent_id
from storage.db import get_cached_sqlite_engine
from tests.test_partner_topic_talk import create, end, local_owner, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quotes_both_ways import _read, _say, _spoken
from tests.test_rooms import PERSON, here  # noqa: F401
from tests.test_topic_list import _chat, _create, _restrict
from vibe.authorization import AuthorizationContext, instance_owner_context


def _topic(conn, agent_id: str, title: str, project=None) -> str:
    return sessions.create_partner_topic(
        conn,
        agent_id=agent_id,
        title=title,
        project_id=project["id"] if project else None,
        opened_from=None,
    )


async def test_partner_reads_mentioned_topics_and_sessions_in_facts_line_before_quotes(talk, partner, here, tmp_path):  # noqa: F811
    """Covers own topic, another partner's topic (`of <partner>`), untitled topic, ended topic,
    duplicate titles, deduplication of the same id, ordinary `#<ses...>`, and ordering before `quotes`."""
    engine, owner, wakes = talk
    research_bot, _ = partner

    with engine.begin() as conn:
        main_agent_id = visible_bot_session_agent_id(conn, "ses_main")
        assert main_agent_id is not None
        proj = _create(conn, tmp_path / "proj")
        own_topic = _topic(conn, main_agent_id, "Deploy", proj)
        other_topic = _topic(conn, research_bot.agent.id, "Deploy", proj)
        untitled = _topic(conn, main_agent_id, "", proj)
        ended_topic = _topic(conn, research_bot.agent.id, "Archive item", proj)
        ordinary = _chat(conn, proj, title="Build log")
        sessions.set_partner_topic_archived(conn, ended_topic, True, authorization_context=instance_owner_context())

    # First let the partner say something so we can also test `mentions` before `quotes`.
    said = await _spoken(engine, owner, wakes, here, "Status report.")
    body = (
        f"Check #<{own_topic}>, #<{other_topic}>, #<{own_topic}> again, "
        f"#<{untitled}>, #<{ended_topic}>, and #<{ordinary}>."
    )
    _say(owner, here, body, "mention_and_quote", {"message_id": said["id"], "text": None})
    start(engine, wakes[-1:], "turn_mentions")
    lines = await asyncio.to_thread(_read, engine, wakes[-1:], "turn_mentions")

    expected_mentions = (
        f'mentions {own_topic} "Deploy", '
        f'{other_topic} "Deploy" of research, '
        f"{untitled}, "
        f'{ended_topic} "Archive item" of research, '
        f'{ordinary} "Build log"'
    )
    address = "main" if here == PERSON else here
    assert lines[0].startswith(f"[Topic {address}")
    assert f", {expected_mentions}, quotes all of {said['number']} " in lines[0]
    assert lines[0].endswith("]")
    assert "(ended)" not in lines[0]
    assert "(no title yet)" not in lines[0]
    assert " of main" not in lines[0]
    assert lines[-1] == body


def test_local_owner_sender_also_resolves_mentions(talk, partner, tmp_path):  # noqa: F811
    """Direct loopback sends (author_id='local', no remote cookie) resolve under owner authority."""
    engine, _owner, wakes = talk
    research_bot, _ = partner
    local = local_owner()

    with engine.begin() as conn:
        proj = _create(conn, tmp_path / "local_proj")
        other_topic = _topic(conn, research_bot.agent.id, "Local notes", proj)

    res = local(
        "POST",
        f"/api/sessions/{PERSON}/messages",
        payload={"text": f"Read #<{other_topic}>", "metadata": {"client_message_id": "local_one"}},
    )
    assert res.status_code in (200, 202), res.text
    start(engine, wakes[-1:], "turn_local")
    lines = _read(engine, wakes[-1:], "turn_local")
    assert f'mentions {other_topic} "Local notes" of research]' in lines[0]


def test_sender_authority_unknown_reader_and_switch_off(partner, management_http, tmp_path):  # noqa: F811
    """A reader who may not see a private topic gets nothing resolved for it; unknown reader
    and switch-off both fail closed."""
    research_bot, _ = partner
    db = get_cached_sqlite_engine()

    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        main_agent_id = visible_bot_session_agent_id(conn, "ses_main")
        assert main_agent_id is not None

        shared = _create(conn, tmp_path / "shared")
        private = _create(conn, tmp_path / "private")
        _restrict(conn, private, ["someone-else"])
        access.apply_project_access_intent(
            conn,
            {
                "project_id": shared["id"],
                "mode": "restricted",
                "revision": 1,
                "bindings": [{"principal_kind": "email", "principal_value": "editor@example.com", "access_role": "editor"}],
            },
        )

        root_secret = _topic(conn, main_agent_id, "Private root")
        restricted_topic = _topic(conn, main_agent_id, "Private project", private)
        shared_topic = _topic(conn, research_bot.agent.id, "Shared topic", shared)
        shared_session = _chat(conn, shared, title="Shared chat")
        text = f"See #<{root_secret}>, #<{restricted_topic}>, #<{shared_topic}>, and #<{shared_session}>."

    editor_ctx = AuthorizationContext(
        instance_role="viewer",
        is_remote=True,
        subject="editor",
        email="editor@example.com",
    )
    with db.connect() as conn:
        # Owner resolves all four; main's own topics omit `of main`, research's topic carries `of research`.
        assert resolve_input_mentions(
            conn,
            text,
            authorization_context=instance_owner_context(),
            receiver_session_id="ses_main",
        ) == (
            MentionedEntry(root_secret, "Private root", None),
            MentionedEntry(restricted_topic, "Private project", None),
            MentionedEntry(shared_topic, "Shared topic", "research"),
            MentionedEntry(shared_session, "Shared chat", None),
        )
        # Non-manager editor in `shared` resolves ONLY the shared topic and shared session.
        assert resolve_input_mentions(
            conn,
            text,
            authorization_context=editor_ctx,
            receiver_session_id=shared_session,
        ) == (
            MentionedEntry(shared_topic, "Shared topic", "research"),
            MentionedEntry(shared_session, "Shared chat", None),
        )
        # Unknown reader fails closed.
        assert resolve_input_mentions(
            conn,
            text,
            authorization_context=None,
            receiver_session_id="ses_main",
        ) == ()

    # Switch off: fails closed for everyone (everything stays as today).
    with db.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": False})
    with db.connect() as conn:
        assert resolve_input_mentions(
            conn,
            text,
            authorization_context=instance_owner_context(),
            receiver_session_id="ses_main",
        ) == ()
