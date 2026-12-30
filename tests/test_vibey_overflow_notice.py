"""Vibey adapter overflow-display tests through the real loop, failure pipeline, and room storage.

Regression contracts protected:
1. Verbatim ``vibeyAgent.error.contextExhausted`` copy (en/zh) and ``error_key`` / ``error_text`` gating so only
   ``kind == "overflow"`` with ``overflow_relieved=True`` maps to ``vibeyAgent.error.streamInterrupted``;
   ``overflow`` without relief, ``context_exhausted``, and all other kinds keep their existing copy.
   - Credible regression: wording drift, mapping ``context_exhausted`` or unrelated kinds to ``streamInterrupted``,
     or ignoring ``overflow_relieved=True``.
   - Gap in existing coverage: ``test_every_kind_the_engine_names_has_copy_of_its_own`` checks distinct non-empty
     keys only, not exact copy or ``overflow_relieved`` gating.
2. Regular chat overflow after streamed text (delta with no partial, and text partial) follows
   ``RunEnded.overflow_relieved`` rather than streaming/partial heuristics, while preserving recorded
   ``error_kind == "overflow"``, original ``terminal_error``, unfinished partial display, local origin, and
   ``notice_retryable``.
   - Credible regression: heuristic display showing ``streamInterrupted`` when no room could be cut, rewriting
     ``error_kind`` to ``interrupted``, losing the unfinished partial bubble, or breaking retry eligibility.
   - Gap in existing coverage: ``test_vibey_agent_context.py`` covers pre-output exhaustion only.
3. Partner main chat and topic overflow display preserves ``backend_failure`` routing, ``error_kind == "overflow"``,
   ``retry_owner_only`` / topic privacy, ``speaks_by_send`` partial suppression, manager visibility, and push
   notification behavior across both ``overflow_relieved=False`` and ``overflow_relieved=True``.
4. One-shot replacement after silent refusal that hits ``overflow`` still delivers the refusal notice and obeys
   ``RunEnded.overflow_relieved`` for the terminal failure line while preserving ``error_kind == "overflow"``.
"""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from core import backend_failure_retry, web_push_notifications
from core.agent_core.ai.provider import Done, ProviderError, TextDelta
from core.agent_core.messages import AssistantMessage, Origin, UserMessage, text
from modules.agents.base import AgentRequest
from modules.agents.vibey.errors import RESET_HELPS, error_key, error_text
from storage import message_deliveries as store, messages_service
from storage.models import messages
from tests.agent_core.fakes import ORIGIN, assistant, quiet_ends  # noqa: F401
from tests.test_partner_topic_talk import create, end, history, send, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_vibey_agent import (
    NOW,
    _Harness,
    _as_agent,
    _context,
    engine,  # noqa: F401
    published,  # noqa: F401
    session,  # noqa: F401
)
from vibe.i18n import t as i18n_t

ANTHROPIC = Origin("anthropic", "anthropic", "claude-test")

EXPECTED_EXHAUSTED = {
    "zh": "这个对话对现在的模型来说太长了，整理过也放不下。换一个上下文更大的模型，就能接着聊。",
    "en": "This chat is too long for the current model, even after condensing. Switch to a model with a larger context to go on.",
}
EXPECTED_INTERRUPTED = {
    "zh": "模型服务商的回复中途断开了。可以重试。",
    "en": "The model provider's response broke off before it finished. Try again.",
}


def _tokens(count: int) -> str:
    return "x" * (4 * count)


def _is_topic_opened(row: dict) -> bool:
    return (
        row.get("type") == "notify"
        and row.get("author") == "system"
        and (row.get("metadata") or {}).get("event") == messages_service.TOPIC_OPENED_EVENT
    )


def _notices(reader, sid: str) -> list[dict]:
    return [
        row
        for row in reader("GET", f"/api/sessions/{sid}/messages").get_json()["messages"]
        if row["type"] == "notify" and not _is_topic_opened(row)
    ]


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


def test_context_exhausted_copy_and_overflow_relieved_key_mapping() -> None:
    assert "vibeyAgent.error.contextExhausted" not in RESET_HELPS
    assert "vibeyAgent.error.historyUnreadable" in RESET_HELPS
    for lang, expected in EXPECTED_EXHAUSTED.items():
        assert i18n_t("vibeyAgent.error.contextExhausted", lang) == expected
        assert error_text("overflow", lang) == expected
        assert error_text("overflow", lang, partner=True) == expected
        assert error_text("overflow", lang, overflow_relieved=False) == expected
        assert error_text("context_exhausted", lang, overflow_relieved=True) == expected
        assert error_text("overflow", lang, overflow_relieved=True) == EXPECTED_INTERRUPTED[lang]
        assert error_text("overflow", lang, partner=True, overflow_relieved=True) == EXPECTED_INTERRUPTED[lang]

    assert error_key("overflow", overflow_relieved=False) == "vibeyAgent.error.contextExhausted"
    assert error_key("overflow", overflow_relieved=True) == "vibeyAgent.error.streamInterrupted"
    assert error_key("context_exhausted", overflow_relieved=True) == "vibeyAgent.error.contextExhausted"
    for other_kind in ("tool_output_too_large", "input_too_large", "step_too_large", "server", "refusal"):
        assert error_key(other_kind, overflow_relieved=True) == error_key(other_kind, overflow_relieved=False)


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize(
    ("relieved", "has_partial"),
    [
        pytest.param(False, False, id="unrelieved-delta-no-partial"),
        pytest.param(False, True, id="unrelieved-text-partial"),
        pytest.param(True, False, id="relieved-delta-no-partial"),
        pytest.param(True, True, id="relieved-text-partial"),
    ],
)
async def test_overflow_after_text_display_follows_overflow_relieved_and_preserves_kind_partial_and_retry(
    engine, session, tmp_path, published, language: str, relieved: bool, has_partial: bool  # noqa: F811
) -> None:
    reported: list[str] = []

    async def record_native_failure(context, diagnostic, *, error_kind=None) -> bool:
        reported.append(diagnostic)
        return False

    partial = AssistantMessage((text("half answer"),), ORIGIN, "error") if has_partial else None
    overflow_stream = [
        TextDelta(0, "half answer" if has_partial else "partial "),
        ProviderError("overflow", "prompt is too long", False, partial=partial),
    ]
    scripts = (
        [[Done(assistant("first answer " + _tokens(500)))], [Done(assistant("second answer " + _tokens(500)))], overflow_stream]
        if relieved
        else [overflow_stream]
    )
    harness = _Harness(engine, tmp_path, "avibe", scripts, language=language)
    harness.controller.model_hub_runtime.record_native_failure = record_native_failure

    if relieved:
        await harness.agent.handle_message(harness.request("first question " + _tokens(2_000)))
        await harness.agent.handle_message(harness.request("second question " + _tokens(2_000)))

    await harness.agent.handle_message(harness.request("final question"))

    expected_copy = EXPECTED_INTERRUPTED[language] if relieved else EXPECTED_EXHAUSTED[language]

    assert not reported
    assert harness.controller.terminals[-1]["is_error"] is True
    assert harness.controller.terminal_errors[-1] == "prompt is too long"

    [notice_row] = harness.rows("notify")
    assert notice_row["content_text"] == f"❌ {expected_copy}"
    metadata = json.loads(notice_row["metadata_json"])
    assert metadata["event"] == "backend_failure"
    assert metadata["error_kind"] == "overflow"
    assert not metadata.get("connection_lost")

    with engine.connect() as conn:
        stored_notice = messages_service.get_message(conn, notice_row["id"], session_id=harness.session_id)
    assert backend_failure_retry.notice_retryable(stored_notice) is True

    interim_rows = harness.rows("interim")
    if has_partial:
        assert [row["content_text"] for row in interim_rows] == ["half answer"]
        assert json.loads(interim_rows[0]["metadata_json"]).get("unfinished")
    else:
        assert interim_rows == []


@pytest.mark.parametrize("room_kind", ["main", "topic"])
@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("relieved", [False, True], ids=["unrelieved", "relieved"])
async def test_partner_main_and_topic_overflow_display_preserves_permissions_and_notifications(
    quiet_ends, talk, partner, management_http, tmp_path, published, monkeypatch, room_kind: str, language: str, relieved: bool  # noqa: F811
) -> None:
    db_engine, owner, wakes = talk
    bot, bots = partner
    push = Mock()
    monkeypatch.setattr(web_push_notifications, "maybe_notify_inbox_message", push)

    topic_id = create(owner)
    other_topic = create(owner)
    target_room = bot.session_id if room_kind == "main" else topic_id

    partial = AssistantMessage((text("half answer"),), ORIGIN, "error")
    overflow_stream = [
        TextDelta(0, "half answer"),
        ProviderError("overflow", "prompt is too long", False, partial=partial),
    ]
    scripts = (
        [[Done(assistant("first answer " + _tokens(500)))], [Done(assistant("second answer " + _tokens(500)))], overflow_stream]
        if relieved
        else [overflow_stream]
    )
    h = _Harness(db_engine, tmp_path, "avibe", scripts, session_id=bot.session_id, language=language)
    h.controller.vibe_agent_store = bots.store

    if relieved:
        for idx in (1, 2):
            send(owner, target_room, f"seed {idx} " + _tokens(2_000), key=f"seed_{room_kind}_{language}_{idx}")
            dlv = wakes.pop()
            tid = start(db_engine, [dlv], tid=f"turn_seed_{room_kind}_{language}_{idx}")
            await h.agent.handle_message(_partner_request(bot, dlv, tid))
            assert end(db_engine, tid, "completed", "")
        push.reset_mock()

    send(owner, target_room, "PrivateTopicOverflow", key=f"ovf_{room_kind}_{language}_{relieved}")
    delivery = wakes.pop()
    tid = start(db_engine, [delivery], tid=f"turn_ovf_{room_kind}_{language}_{relieved}")
    await h.agent.handle_message(_partner_request(bot, delivery, tid))
    assert end(db_engine, tid, "failed", "prompt is too long")

    expected_copy = EXPECTED_INTERRUPTED[language] if relieved else EXPECTED_EXHAUSTED[language]
    assert h.controller.terminals[-1]["is_error"] is True
    assert h.controller.terminal_errors[-1] == "prompt is too long"

    main_rows = [
        row
        for row in owner("GET", f"/api/sessions/{bot.session_id}/messages").get_json()["messages"]
        if not _is_topic_opened(row)
    ]
    main_notices = [row for row in main_rows if row["type"] == "notify"]
    assert len(main_notices) == 1
    assert main_notices[0]["text"] == f"❌ {expected_copy}"
    assert main_notices[0]["metadata"]["event"] == "backend_failure"
    assert main_notices[0]["metadata"]["error_kind"] == "overflow"
    assert "half answer" not in repr(main_rows)

    with db_engine.connect() as conn:
        stored_notice = messages_service.get_message(conn, main_notices[0]["id"], session_id=bot.session_id)
    assert backend_failure_retry.notice_retryable(stored_notice) is True

    member_notices = _notices(management_http("member"), bot.session_id)
    assert [row["text"] for row in member_notices] == [f"❌ {expected_copy}"]

    if room_kind == "topic":
        assert main_notices[0]["metadata"].get("retry_owner_only") is True
        assert "PrivateTopicOverflow" not in repr(main_rows)
        assert _notices(owner, topic_id) == []
        assert _notices(management_http("member"), topic_id) == []
        with db_engine.connect() as conn:
            topic_types = conn.execute(select(messages.c.type).where(messages.c.session_id == topic_id)).scalars().all()
        assert "notify" not in topic_types and "error" not in topic_types
    else:
        assert history(db_engine, topic_id) == []
    assert history(db_engine, other_topic) == []
    assert push.called is True


@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("relieved", [False, True], ids=["unrelieved", "relieved"])
async def test_one_shot_refusal_replacement_overflow_preserves_refusal_notice_and_follows_relief(
    quiet_ends, talk, partner, tmp_path, published, language: str, relieved: bool  # noqa: F811
) -> None:
    db_engine, owner, wakes = talk
    bot, bots = partner
    create(owner)

    refusal = AssistantMessage((), ANTHROPIC, "refusal")
    overflow_stream = [ProviderError("overflow", "prompt is too long", False)]
    scripts = (
        [
            [Done(assistant("first answer " + _tokens(500)))],
            [Done(assistant("second answer " + _tokens(500)))],
            [Done(refusal)],
            [Done(refusal)],
            overflow_stream,
        ]
        if relieved
        else [[Done(refusal)], [Done(refusal)], overflow_stream]
    )
    h = _Harness(db_engine, tmp_path, "avibe", scripts, session_id=bot.session_id, language=language)
    h.controller.vibe_agent_store = bots.store

    if relieved:
        for idx in (1, 2):
            send(owner, bot.session_id, f"seed {idx} " + _tokens(2_000), key=f"ref_seed_{language}_{idx}")
            dlv = wakes.pop()
            tid = start(db_engine, [dlv], tid=f"turn_ref_seed_{language}_{idx}")
            await h.agent.handle_message(_partner_request(bot, dlv, tid))
            assert end(db_engine, tid, "completed", "")

    prior_tid = f"turn_ext_{language}_{relieved}"
    with db_engine.begin() as conn:
        ext = _slack_delivery(conn, bot.session_id, f"dlv_ext_{language}_{relieved}", "ExternalSlackMsg")
        store.claim_start_batch(
            conn,
            turn_id=prior_tid,
            session_id=bot.session_id,
            backend="vibey",
            deliveries=[ext],
            dispatch_text="ExternalSlackMsg",
        )
        t_ext = store.get_turn(conn, prior_tid)
        assert store.bind_native_start(
            conn,
            prior_tid,
            expected_version=int(t_ext["version"]),
            runtime_key="runtime",
            runtime_turn_id=prior_tid,
            native_turn_id=f"native_ext_{language}_{relieved}",
        )
        assert store.materialize_start_acceptance(conn, turn_id=prior_tid, evidence={})
        ext_msg_id = store.get_delivery(conn, ext["id"])["message_id"]
    await h.agent.store.consume_input(bot.session_id, ext_msg_id, UserMessage((text("ExternalSlackMsg"),)))
    assert end(db_engine, prior_tid, "failed", "prior")

    send(owner, bot.session_id, "OwnerQuestion", key=f"ref_ovf_{language}_{relieved}")
    delivery = wakes.pop()
    tid = start(db_engine, [delivery], tid=f"turn_ref_ovf_{language}_{relieved}")
    await h.agent.handle_message(_partner_request(bot, delivery, tid))
    assert end(db_engine, tid, "failed", "prompt is too long")

    expected_copy = EXPECTED_INTERRUPTED[language] if relieved else EXPECTED_EXHAUSTED[language]
    assert h.controller.terminals[-1]["is_error"] is True
    assert h.controller.terminal_errors[-1] == "prompt is too long"

    notices = _notices(owner, bot.session_id)
    refusal_rows = [row for row in notices if row["metadata"].get("event") == "refusal_notice"]
    failure_rows = [row for row in notices if row["metadata"].get("event") == "backend_failure"]
    assert len(refusal_rows) == 1
    assert len(failure_rows) == 1
    assert failure_rows[0]["text"] == f"❌ {expected_copy}"
    assert failure_rows[0]["metadata"]["error_kind"] == "overflow"
