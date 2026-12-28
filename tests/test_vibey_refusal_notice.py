"""End-to-end Vibey adapter refusal notice tests through the real loop and room storage."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from core import web_push_notifications
from core.agent_core.ai.provider import Done
from core.agent_core.messages import AssistantMessage, Origin, ToolCallBlock, UserMessage, text
from modules.agents.base import AgentRequest
from modules.agents.vibey.errors import error_text, refusal_notice_text
from storage import message_deliveries as store, messages_service
from storage.models import messages
from storage.refusal_notices import resolve_destination
from storage.settings_service import make_scope_id, upsert_scope
from tests.agent_core.fakes import ORIGIN, assistant
from tests.test_partner_topic_talk import accept, create, end, history, send, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_vibey_agent import (
    NOW,
    SESSION,
    _Harness,
    _as_agent,
    _context,
    engine,  # noqa: F401
    published,  # noqa: F401
    session,  # noqa: F401
)

ANTHROPIC = Origin("anthropic", "anthropic", "claude-test")
OPENAI = Origin("openai", "openai_responses", "gpt-test")
GEMINI = Origin("gemini", "google", "gemini-test")


def _refusal(origin: Origin = ORIGIN) -> AssistantMessage:
    return AssistantMessage((), origin, "refusal")


def _partner_request(bot, delivery: dict, tid: str) -> AgentRequest:
    context = _context("avibe", bot.session_id, turn_id=tid, delivery_id=delivery["id"])
    body = delivery["dispatch_text"]
    return _as_agent(
        AgentRequest(
            context=context,
            message=body,
            user_message=body,
            working_path=str(bot.directory),
            base_session_id=bot.session_id,
            composite_session_id=bot.session_id,
            session_key="avibe::" + bot.session_id,
            vibe_agent_model="test-model",
        ),
        bot.agent,
    )


def _slack_delivery(conn, session_id: str, delivery_id: str, body: str) -> dict:
    return store.insert_delivery(
        conn,
        delivery_id=delivery_id,
        session_id=session_id,
        priority="p3",
        state="reserved",
        snapshot=store.message_snapshot(
            scope_id=None,
            session_id=session_id,
            platform="avibe",
            author="harness",
            source="harness",
            message_type="harness",
            text=body,
            metadata={
                "scheduled_provenance": {
                    "platform_specific": {
                        "im_origin": {
                            "platform": "slack",
                            "sender_name": "Mallory",
                            "sender_id": "U_MALLORY",
                            "role": "member",
                            "room": "slack::channel::C_EXT",
                            "channel_name": "external",
                            "number": 1,
                        }
                    }
                }
            },
        ),
        dispatch_text=body,
        now=NOW,
    )


def _notices(reader, sid: str) -> list[dict]:
    return [
        row for row in reader("GET", f"/api/sessions/{sid}/messages").get_json()["messages"]
        if row["type"] == "notify"
    ]


@pytest.mark.parametrize(
    ("lang", "provider", "who", "plural", "expected"),
    [
        (
            "zh",
            "anthropic",
            "slack",
            False,
            "Anthropic拒绝回答Slack的这句话，已经跳过，不影响后面的对话。",
        ),
        (
            "en",
            "anthropic",
            "slack",
            False,
            "Anthropic refused to answer this message from Slack. It was skipped, and the chat goes on.",
        ),
        (
            "zh",
            "anthropic",
            "wechat",
            False,
            "Anthropic拒绝回答微信的这句话，已经跳过，不影响后面的对话。",
        ),
        (
            "en",
            "anthropic",
            "lark",
            False,
            "Anthropic refused to answer this message from Feishu/Lark. It was skipped, and the chat goes on.",
        ),
        (
            "zh",
            "openai",
            None,
            False,
            "OpenAI拒绝回答这句话，已经跳过。换个说法再发，或者换个模型。",
        ),
        (
            "en",
            "openai",
            None,
            False,
            "OpenAI refused to answer this message. It was skipped. Say it another way, or choose another model.",
        ),
        (
            "zh",
            "gemini",
            None,
            True,
            "Gemini拒绝回答这几句话，已经一起跳过。换个说法再发，或者换个模型。",
        ),
        (
            "en",
            "gemini",
            None,
            True,
            "Gemini refused to answer these messages. They were skipped together. Say it another way, or choose another model.",
        ),
        (
            "zh",
            "custom",
            None,
            False,
            "供应商拒绝回答这句话，已经跳过。换个说法再发，或者换个模型。",
        ),
        (
            "en",
            "custom",
            None,
            False,
            "Provider refused to answer this message. It was skipped. Say it another way, or choose another model.",
        ),
    ],
)
def test_refusal_notice_copy_and_platform_labels(
    lang: str, provider: str, who: str | None, plural: bool, expected: str
) -> None:
    notice = SimpleNamespace(provider=provider, who=who, message_id="m1", plural=plural)
    assert refusal_notice_text(notice, lang) == expected


@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("recovery_shape", ["final", "tool_then_final"])
async def test_external_slack_refusal_recovers_quietly_in_partner_main_chat_without_name_or_ring(
    talk, partner, management_http, tmp_path, published, monkeypatch, language: str, recovery_shape: str  # noqa: F811
) -> None:
    db_engine, owner, wakes = talk
    bot, bots = partner
    topic_id = create(owner)
    push = Mock(return_value=True)
    monkeypatch.setattr(web_push_notifications, "maybe_notify_inbox_message", push)

    with db_engine.begin() as conn:
        ext = _slack_delivery(conn, bot.session_id, f"dlv_slack_{language}_{recovery_shape}", "MallorySecretWords")
    tid = start(db_engine, [ext], tid=f"turn_slack_{language}_{recovery_shape}")

    call = ToolCallBlock("c1", "echo", {"text": "ok"})
    scripts = (
        [[Done(_refusal(ANTHROPIC))], [Done(_refusal(ANTHROPIC))], [Done(assistant("recovered"))], [Done(assistant("later"))]]
        if recovery_shape == "final"
        else [
            [Done(_refusal(ANTHROPIC))],
            [Done(_refusal(ANTHROPIC))],
            [Done(assistant("", calls=(call,)))],
            [Done(assistant("recovered"))],
            [Done(assistant("later"))],
        ]
    )
    h = _Harness(db_engine, tmp_path, "avibe", scripts, session_id=bot.session_id, language=language)
    h.controller.vibe_agent_store = bots.store

    await h.agent.handle_message(_partner_request(bot, ext, tid))
    assert end(db_engine, tid, "completed", "")

    expected = refusal_notice_text(SimpleNamespace(provider="anthropic", who="slack", plural=False), language)
    expected_im = ['🔧 echo {"text": "ok"}'] if recovery_shape == "tool_then_final" else []
    assert h.controller.terminals[-1]["is_error"] is False
    assert h.controller.terminal_errors[-1] is None
    assert h.controller.im_client.sent == expected_im
    assert all(expected not in line for line in h.controller.im_client.sent)
    assert not push.called

    # Same readership (owner + manager), platform label only, never sender name or words, no topic leak.
    for reader in (owner, management_http("member")):
        rows = _notices(reader, bot.session_id)
        assert [row["text"] for row in rows] == [expected]
        assert rows[0]["metadata"]["event"] == "refusal_notice"
        assert "Mallory" not in rows[0]["text"] and "MallorySecretWords" not in rows[0]["text"]
        assert _notices(reader, topic_id) == []

    with db_engine.connect() as conn:
        assert messages_service.unread_counts_by_session(
            conn, topics=True, include_visible_bots=True, only_session=bot.session_id
        ).get(bot.session_id, 0) == 0

    # A subsequent Turn replaying this transcript never reannounces the notice.
    send(owner, bot.session_id, "Follow-up", key=f"fu_{language}_{recovery_shape}")
    follow_delivery = wakes.pop()
    follow_tid = start(db_engine, [follow_delivery], tid=f"turn_fu_{language}_{recovery_shape}")
    await h.agent.handle_message(_partner_request(bot, follow_delivery, follow_tid))
    assert end(db_engine, follow_tid, "completed", "")
    assert len(_notices(owner, bot.session_id)) == 1


@pytest.mark.parametrize("room_kind", ["main", "topic"])
@pytest.mark.parametrize("language", ["en", "zh"])
async def test_web_recovery_notice_binds_to_skipped_room_for_managers_without_ring_even_if_another_room_joins(
    talk, partner, management_http, tmp_path, published, monkeypatch, room_kind: str, language: str  # noqa: F811
) -> None:
    db_engine, owner, wakes = talk
    bot, bots = partner
    topic_id = create(owner)
    other_topic = create(owner)
    target_room = bot.session_id if room_kind == "main" else topic_id
    other_room = topic_id if room_kind == "main" else bot.session_id
    push = Mock(return_value=True)
    monkeypatch.setattr(web_push_notifications, "maybe_notify_inbox_message", push)

    send(owner, target_room, "BlockedWebQuestion", key=f"web_{room_kind}_{language}")
    delivery = wakes.pop()
    tid = start(db_engine, [delivery], tid=f"turn_web_{room_kind}_{language}")

    scripts = [[Done(_refusal(OPENAI))], [Done(_refusal(OPENAI))], [Done(assistant("recovered"))]]
    h = _Harness(db_engine, tmp_path, "avibe", scripts, session_id=bot.session_id, language=language)
    h.controller.vibe_agent_store = bots.store

    # On the 3rd (recovery) attempt, accept a main-chat input into this topic Turn so
    # topic_only(tid) flips to False; notice binding to message_id must keep it in topic_id.
    if room_kind == "topic":
        real_stream = h.provider.stream
        calls = [0]

        def stream(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 3:
                native = h.controller.started[-1]
                with db_engine.begin() as conn:
                    d = store.insert_delivery(
                        conn,
                        delivery_id=store.new_delivery_id(),
                        session_id=bot.session_id,
                        priority="p1",
                        state="queued",
                        snapshot=store.message_snapshot(
                            scope_id=None,
                            session_id=bot.session_id,
                            platform="avibe",
                            author="user",
                            source="user",
                            text="Main chat joined",
                        ),
                        dispatch_text="Main chat joined",
                    )
                    assert store.open_steer_attempt(
                        conn, d["id"], expected_version=int(d["version"]),
                        turn_id=tid, attempt_id="att_join", expected_native_turn_id=native,
                    )
                    assert store.materialize_steer_acceptance(
                        conn, leader_delivery_id=d["id"], expected_attempt_id="att_join",
                        turn_id=tid, evidence={},
                    )
            return real_stream(*args, **kwargs)

        h.provider.stream = stream

    await h.agent.handle_message(_partner_request(bot, delivery, tid))
    assert end(db_engine, tid, "completed", "")

    expected = refusal_notice_text(SimpleNamespace(provider="openai", who=None, plural=False), language)
    assert h.controller.terminals[-1]["is_error"] is False
    assert not push.called

    # Stands where the skipped message stands; visible to owner AND managers; never moved to another room.
    for reader in (owner, management_http("member")):
        rows = _notices(reader, target_room)
        assert [row["text"] for row in rows] == [expected]
        assert rows[0]["metadata"]["event"] == "refusal_notice"
        assert _notices(reader, other_room) == []
        assert _notices(reader, other_topic) == []

    with db_engine.connect() as conn:
        for sid in (bot.session_id, topic_id):
            assert messages_service.unread_counts_by_session(
                conn, topics=True, include_visible_bots=True, only_session=sid
            ).get(sid, 0) == 0


@pytest.mark.parametrize("room_kind", ["main", "topic"])
@pytest.mark.parametrize("language", ["en", "zh"])
async def test_mixed_further_refusal_terminal_uses_plural_copy_once_in_existing_private_path(
    talk, partner, management_http, tmp_path, published, room_kind: str, language: str  # noqa: F811
) -> None:
    db_engine, owner, wakes = talk
    bot, bots = partner
    topic_id = create(owner)
    other_topic = create(owner)
    target_room = bot.session_id if room_kind == "main" else topic_id

    h = _Harness(
        db_engine,
        tmp_path,
        "avibe",
        [[Done(_refusal(GEMINI))], [Done(_refusal(GEMINI))], [Done(_refusal(GEMINI))]],
        session_id=bot.session_id,
        language=language,
    )
    h.controller.vibe_agent_store = bots.store

    # Prior unanswered external Slack input in the same partner transcript makes the next user Turn mixed.
    prior_tid = f"turn_prior_{room_kind}_{language}"
    with db_engine.begin() as conn:
        ext = _slack_delivery(conn, bot.session_id, f"dlv_prior_{room_kind}_{language}", "MalloryPrior")
        store.claim_start_batch(
            conn, turn_id=prior_tid, session_id=bot.session_id, backend="vibey",
            deliveries=[ext], dispatch_text="MalloryPrior",
        )
        t_ext = store.get_turn(conn, prior_tid)
        assert store.bind_native_start(
            conn, prior_tid, expected_version=int(t_ext["version"]),
            runtime_key="runtime", runtime_turn_id=prior_tid, native_turn_id="native_prior",
        )
        assert store.materialize_start_acceptance(conn, turn_id=prior_tid, evidence={})
        ext_msg_id = store.get_delivery(conn, ext["id"])["message_id"]
    await h.agent.store.consume_input(bot.session_id, ext_msg_id, UserMessage((text("MalloryPrior"),)))
    assert end(db_engine, prior_tid, "failed", "prior")

    send(owner, target_room, "PrivateBlockedQuestion", key=f"mix_{room_kind}_{language}")
    delivery = wakes.pop()
    tid = start(db_engine, [delivery], tid=f"turn_mix_{room_kind}_{language}")

    await h.agent.handle_message(_partner_request(bot, delivery, tid))
    expected = refusal_notice_text(SimpleNamespace(provider="gemini", who=None, plural=True), language)
    old_copy = error_text("refusal", language)
    assert end(db_engine, tid, "failed", expected)

    assert len(h.provider.requests) == 3
    assert h.controller.terminals[-1]["is_error"] is True
    assert h.controller.terminal_errors[-1] == expected

    main_rows = owner("GET", f"/api/sessions/{bot.session_id}/messages").get_json()["messages"]
    main_notices = [row for row in main_rows if row["type"] == "notify"]
    assert len(main_notices) == 1
    assert main_notices[0]["text"] == f"❌ {expected}"
    assert old_copy not in main_notices[0]["text"]
    assert main_notices[0]["metadata"]["event"] == "backend_failure"
    if room_kind == "topic":
        assert "PrivateBlockedQuestion" not in repr(main_rows)
        assert main_notices[0]["metadata"].get("retry_owner_only") is True
        assert history(db_engine, topic_id) == [("user", "PrivateBlockedQuestion")]
    else:
        assert history(db_engine, topic_id) == []
    assert history(db_engine, other_topic) == []
    with db_engine.connect() as conn:
        topic_rows = conn.execute(select(messages.c.type).where(messages.c.session_id == topic_id)).scalars().all()
    assert "notify" not in topic_rows and "error" not in topic_rows


@pytest.mark.parametrize("language", ["en", "zh"])
async def test_tool_result_alone_shows_no_notice_and_falls_back_to_existing_refusal_copy(
    engine, session, tmp_path, published, language: str  # noqa: F811
) -> None:
    call1 = ToolCallBlock("c1", "echo", {"text": "first"})
    call2 = ToolCallBlock("c2", "echo", {"text": "second"})
    harness = _Harness(
        engine,
        tmp_path,
        "telegram",
        [
            [Done(assistant("", calls=(call1,)))],
            [Done(_refusal())],
            [Done(_refusal())],
            [Done(assistant("recovered after tool"))],
            [Done(assistant("", calls=(call2,)))],
            [Done(_refusal())],
            [Done(_refusal())],
            [Done(_refusal())],
        ],
        language=language,
    )
    await harness.agent.handle_message(harness.request("run tool one"))
    await harness.agent.handle_message(harness.request("run tool two"))

    old_copy = error_text("refusal", language)
    assert harness.controller.im_client.sent[-1] == old_copy
    assert "recovered after tool" in harness.controller.im_client.sent
    assert [t["is_error"] for t in harness.controller.terminals] == [False, True]
    assert harness.controller.terminal_errors == [None, old_copy]
    assert harness.rows("notify") == []
    assert [row["content_text"] for row in harness.rows("error")] == [old_copy]


def test_missing_topic_or_delivery_for_topic_prefixed_input_never_falls_back_to_main(
    talk, partner  # noqa: F811
) -> None:
    db_engine, owner, wakes = talk
    bot, _bots = partner
    topic_id = create(owner)
    send(owner, topic_id, "orphan", key="k_orphan")
    dlv = wakes.pop()
    tid = start(db_engine, [dlv], tid="turn_orphan")
    with db_engine.begin() as conn:
        assert accept(conn, tid)
        orphan_msg_id = store.get_delivery(conn, dlv["id"])["message_id"]
        # Missing delivery for a topic:-prefixed message id must fail closed, never fall back to main.
        assert (
            resolve_destination(
                conn,
                session_id=bot.session_id,
                context_platform="avibe",
                skipped_message_id="topic:missing_msg",
                external=False,
            )
            is None
        )
        # Delivery pointing to a deleted/missing topic row must fail closed, never fall back to main.
        conn.exec_driver_sql(
            "UPDATE message_deliveries SET room_id = ? WHERE id = ?",
            ("top_deleted_room", dlv["id"]),
        )
        assert (
            resolve_destination(
                conn,
                session_id=bot.session_id,
                context_platform="avibe",
                skipped_message_id=orphan_msg_id,
                external=False,
            )
            is None
        )
        # Missing message_id on a topic-started context must also fail closed.
        assert (
            resolve_destination(
                conn,
                session_id=bot.session_id,
                context_platform="avibe",
                context_delivery_id="topic:dlv_ctx",
                skipped_message_id=None,
                external=False,
            )
            is None
        )


def test_external_admin_origin_always_routes_to_partner_web_main_chat(
    talk, partner  # noqa: F811
) -> None:
    db_engine, _owner, _wakes = talk
    bot, _bots = partner
    with db_engine.begin() as conn:
        admin_ext = messages_service.append(
            conn,
            scope_id=None,
            session_id=bot.session_id,
            platform="avibe",
            author="harness",
            source="harness",
            message_type="harness",
            text="Admin Slack words",
            metadata={
                "scheduled_provenance": {
                    "platform_specific": {
                        "im_origin": {
                            "platform": "slack",
                            "sender_name": "Owner",
                            "sender_id": "U_OWNER",
                            "role": "admin",
                            "room": "slack::channel::C_EXT",
                        }
                    }
                }
            },
        )
        # Even if external=False or the active context were Slack, im_origin routes ONLY to Web main chat.
        dest = resolve_destination(
            conn,
            session_id=bot.session_id,
            context_platform="slack",
            context_scope_id=make_scope_id("slack", "channel", "C_EXT"),
            skipped_message_id=admin_ext["id"],
            external=False,
        )
        assert dest is not None and dest.room_id == bot.session_id and dest.platform == "avibe"


def test_direct_im_notice_requires_matching_platform_scope_and_thread(
    engine, session  # noqa: F811
) -> None:
    # Direct own IM chat: sends only when active context matches exact platform, scope, and thread.
    with engine.begin() as conn:
        scope_c1 = upsert_scope(conn, platform="telegram", scope_type="channel", native_id="C1", now=NOW)
        scope_c2 = make_scope_id("telegram", "channel", "C2")
        im_msg = messages_service.append(
            conn,
            scope_id=scope_c1,
            session_id=SESSION,
            platform="telegram",
            author="user",
            source="user",
            message_type="user",
            text="Direct telegram input",
            parent_native_message_id="thread-1",
        )
        matched = resolve_destination(
            conn,
            session_id=SESSION,
            context_platform="telegram",
            context_scope_id=scope_c1,
            context_thread_id="thread-1",
            skipped_message_id=im_msg["id"],
            external=False,
        )
        assert matched is not None and matched.platform == "telegram" and matched.scope_id == scope_c1
        assert (
            resolve_destination(
                conn,
                session_id=SESSION,
                context_platform="telegram",
                context_scope_id=scope_c2,
                context_thread_id="thread-1",
                skipped_message_id=im_msg["id"],
                external=False,
            )
            is None
        )
        assert (
            resolve_destination(
                conn,
                session_id=SESSION,
                context_platform="telegram",
                context_scope_id=scope_c1,
                context_thread_id="thread-2",
                skipped_message_id=im_msg["id"],
                external=False,
            )
            is None
        )
        assert (
            resolve_destination(
                conn,
                session_id=SESSION,
                context_platform="avibe",
                context_scope_id=None,
                context_thread_id=None,
                skipped_message_id=im_msg["id"],
                external=False,
            )
            is None
        )
