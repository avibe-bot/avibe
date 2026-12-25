"""Focused unit tests for Piece D (``speaks_by_send`` Agent-facing words and wiring)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import re
from types import SimpleNamespace

from core import im_reply, speaking_texts
from core.agent_core.ai.hosted import record_text
from core.agent_core.ai.provider import ModelEndpoint
from core.agent_core.harness.context import CHECKPOINT_REQUEST, CHECKPOINT_REQUEST_END, checkpoint_request
from core.agent_core.messages import HostedImage, HostedRecord, TextBlock, UserMessage
from core.agent_core.tools.base import ToolSpec
from core.agent_input import harness_hint, harness_source
from core.handlers import cli_requests
from core.system_prompt_injection import AgentPromptInfo, BotPromptInfo, build_system_prompt_blocks
from core.task_execution_store import TaskExecutionStore
from modules.agents.vibey import prompt as vibey_prompt
from modules.agents.vibey import prompt_snapshot
from modules.im import MessageContext
from storage import carry_members, turn_speech

CONTRACT_PATH = Path(__file__).resolve().parents[1] / "docs" / "plans" / "agent-core-contracts" / "context.md"


def _endpoint() -> ModelEndpoint:
    return ModelEndpoint(
        provider="anthropic",
        protocol="anthropic-messages",
        model_id="claude-opus-5-6",
        token="test",
        base_url="https://example.invalid",
    )


def _tool(name: str):
    return SimpleNamespace(spec=ToolSpec(name=name, description=name, input_schema={"type": "object"}))


def _bot() -> BotPromptInfo:
    return BotPromptInfo(
        handle="product",
        display_name="Product",
        role="Product partner",
        session_id="ses_product",
    )


def _context() -> MessageContext:
    return MessageContext(
        user_id="local",
        channel_id="ses_product",
        platform="avibe",
        platform_specific={"agent_session_id": "ses_product"},
    )


def _roster() -> list[AgentPromptInfo]:
    return [
        AgentPromptInfo(
            name="product",
            description="Product partner",
            backend="vibey",
            bot_handle="product",
            bot_display_name="Product",
        ),
        AgentPromptInfo(name="vibey", description="Default Agent", backend="vibey"),
    ]


def test_speaking_texts_verbatim_constants_and_renderers():
    assert speaking_texts.speaking_section("product") == (
        "## Speaking\n"
        "You speak only with `vibe send`, in any room, whenever you have something to say. "
        "The first line of an input shows where it came from; to write there:\n"
        "vibe send product/50433 <<'MSG_END'\n"
        "your words\n"
        "MSG_END\n"
        "Your main chat is `product`: when an input has no address and you have something to say, send it there.\n"
        "Nobody sees your final message; keep it to a few words."
    )
    woodpecker = speaking_texts.speaking_section("woodpecker").splitlines()
    assert woodpecker[2] == "vibe send woodpecker/50433 <<'MSG_END'"
    assert (
        woodpecker[5]
        == "Your main chat is `woodpecker`: when an input has no address and you have something to say, send it there."
    )
    assert (
        speaking_texts.cli_input_source(number=50433)
        == "message 50433 from the CLI. It has no address, so it cannot be answered."
    )
    assert (
        speaking_texts.cli_input_source(run_id="run123")
        == "agent run run123 from the CLI. It has no address, so it cannot be answered."
    )
    for removed in (
        "T06_REACH_OTHERS",
        "T06_REACH_OTHERS_DEFAULT",
        "T10_TOPIC_LINE",
        "T10_TOPIC_LINE_TITLED",
        "topic_input_line",
        "T12_REPORT_HINT",
        "report_hint",
        "T16_UNANSWERED_REMINDER",
        "reminder_line",
        "reminder_lines",
        "T19_SENT_ROOM",
        "T19_NO_TOPIC",
        "T19_NO_LIVE_TURN",
        "sent_room_echo",
        "no_topic_error",
        "no_live_turn_error",
    ):
        assert not hasattr(speaking_texts, removed)
    assert (
        speaking_texts.sync_no_address_message("product")
        == "product ended its Turn and sent nothing to this command. It can only answer an address."
    )
    assert speaking_texts.T22_QUOTA_CONTINUATION_DONE == "If that work is done by now, send nothing."


def test_coding_prompt_off_unchanged_and_on_drops_final_reply_rule():
    off_plain = vibey_prompt.coding_prompt(("bash", "read"), builtin_agent=True, rg=True)
    off_plain_explicit = vibey_prompt.coding_prompt(
        ("bash", "read"), builtin_agent=True, rg=True, speaks_by_send=False,
    )
    assert off_plain == off_plain_explicit
    assert vibey_prompt.FINAL_REPLY_RULE in off_plain

    on_plain = vibey_prompt.coding_prompt(("bash", "read"), builtin_agent=True, rg=True, speaks_by_send=True)
    assert vibey_prompt.FINAL_REPLY_RULE not in on_plain
    assert vibey_prompt.BOT_REPLY_RULE not in on_plain
    assert speaking_texts.T02_IM_REPLY_RULE not in on_plain
    assert vibey_prompt.SESSION_ID_RULE in on_plain

    off_reply = vibey_prompt.coding_prompt(("bash", "reply"), builtin_agent=True, rg=True, speaks_by_send=False)
    assert vibey_prompt.BOT_REPLY_RULE in off_reply

    on_reply = vibey_prompt.coding_prompt(("bash", "reply"), builtin_agent=True, rg=True, speaks_by_send=True)
    assert speaking_texts.T02_IM_REPLY_RULE in on_reply
    assert vibey_prompt.BOT_REPLY_RULE not in on_reply
    assert "<silent>" not in on_reply
    assert "final reply" not in on_reply


def test_system_prompt_blocks_and_tier1_rebuild_on_mark_toggle():
    blocks_off = build_system_prompt_blocks(
        backend="vibey",
        context=_context(),
        enabled_agents=_roster(),
        bot=_bot(),
        projects=[],
        speaks_by_send=False,
    )
    blocks_on = build_system_prompt_blocks(
        backend="vibey",
        context=_context(),
        enabled_agents=_roster(),
        bot=_bot(),
        projects=[],
        speaks_by_send=True,
    )
    by_id_off = {block.module_id: block.text for block in blocks_off}
    by_id_on = {block.module_id: block.text for block in blocks_on}

    assert "## Silent replies" in by_id_off["base-capabilities-body"]
    assert "## Speaking" not in by_id_off["base-capabilities-body"]

    assert "## Silent replies" not in by_id_on["base-capabilities-body"]
    assert speaking_texts.speaking_section("product") in by_id_on["base-capabilities-body"]
    assert "## Send files" in by_id_on["base-capabilities-body"]
    assert by_id_on["harness-agents-prompt"] == by_id_off["harness-agents-prompt"]
    assert "vibe send" in by_id_on["harness-agents-prompt"]
    assert "vibe who set '<line>'" in by_id_on["harness-agents-prompt"]

    endpoint = _endpoint()
    tools = (_tool("bash"), _tool("read"))
    prefix_off = prompt_snapshot.candidate_prefix(
        tools, endpoint, blocks_off, (), builtin_agent=True, rg=True, speaks_by_send=False,
    )
    prefix_on = prompt_snapshot.candidate_prefix(
        tools, endpoint, blocks_on, (), builtin_agent=True, rg=True, speaks_by_send=True,
    )
    assert prefix_on.revision != prefix_off.revision

    route = prompt_snapshot.route_identity(endpoint, agent="product", model="claude-opus-5-6")
    initial = prompt_snapshot.decide(None, prefix_off, now=100.0, route=route, checkpoint_seq=0, cold=False)
    turn_on = prompt_snapshot.decide(initial.state, prefix_on, now=101.0, route=route, checkpoint_seq=0, cold=False)
    assert turn_on.reason == "tier1"
    assert turn_on.state.snapshot.prefix.revision == prefix_on.revision

    turn_off = prompt_snapshot.decide(turn_on.state, prefix_off, now=102.0, route=route, checkpoint_seq=0, cold=False)
    assert turn_off.reason == "tier1"
    assert turn_off.state.snapshot.prefix.revision == prefix_off.revision


def test_a_partner_reads_of_topics_only_where_they_are_on():
    from vibe import cli

    def read(**switches):
        blocks = build_system_prompt_blocks(backend="vibey", context=_context(), enabled_agents=_roster(), bot=_bot(),
                                            projects=[], speaks_by_send=True, **switches)
        return "\n".join(block.text for block in blocks)

    off, on = read(), read(topics=True)
    assert "## Speaking\n" in off and "vibe topic" not in off and "a topic" not in off
    assert "## Topics\n" in on and "## Speaking" not in on and "`#<topk7m2x9qf4c>` name a Bot, an Agent, a Session and a topic;" in on
    # Every command it names is one the parser takes.
    parser = cli.build_parser()
    commands = re.findall(r"`vibe ((?:send|topic)[^`]*)`", speaking_texts.speaking_section("product", topics=True))
    parsed = [parser.parse_args([word.strip("'") for word in re.findall(r"'[^']*'|\S+", command)]) for command in commands if command != "send"]
    assert [(a.command, getattr(a, "topic_command", None)) for a in parsed] == [
        ("send", None), ("topic", "new"), ("topic", None), ("topic", "read")]


def test_checkpoint_request_matches_contract_and_includes_full_reply_only_when_marked():
    contract = CONTRACT_PATH.read_text()
    section = contract[contract.index("## 11. Checkpoint request") :]
    request_block = re.findall(r"```text\n(.*?)\n```", section, re.S)[0]
    assert f"{CHECKPOINT_REQUEST}\n{CHECKPOINT_REQUEST_END}" == request_block

    off_text = checkpoint_request().content[0].text
    on_text = checkpoint_request(speaks_by_send=True).content[0].text
    assert speaking_texts.T15_CHECKPOINT_FULL_REPLY not in off_text
    assert speaking_texts.T15_CHECKPOINT_FULL_REPLY in on_text
    assert len(on_text) == len(off_text) + 1 + len(speaking_texts.T15_CHECKPOINT_FULL_REPLY)


def test_harness_source_and_hint_under_mark():
    cli_numbered = {
        "task_trigger_kind": "agent_run",
        "task_execution_id": "run123",
        "source_kind": "cli",
        "message_number": 50433,
    }
    assert harness_source(cli_numbered, speaks_by_send=False) == "message 50433 from the CLI"
    assert (
        harness_source(cli_numbered, speaks_by_send=True)
        == "message 50433 from the CLI. It has no address, so it cannot be answered."
    )

    cli_unnumbered = {"task_trigger_kind": "agent_run", "task_execution_id": "run123", "source_kind": "cli"}
    assert harness_source(cli_unnumbered, speaks_by_send=False) == "agent run run123 from the CLI"
    assert (
        harness_source(cli_unnumbered, speaks_by_send=True)
        == "agent run run123 from the CLI. It has no address, so it cannot be answered."
    )

    from_session = {
        "task_trigger_kind": "agent_run",
        "source_kind": "agent",
        "source_actor": "sesq4d8n2w6xk",
        "message_sender": "sesq4d8n2w6xk",
        "message_number": 50414,
    }
    assert harness_source(from_session, speaks_by_send=False) == "message from sesq4d8n2w6xk/50414"
    assert harness_source(from_session, speaks_by_send=True) == "message from sesq4d8n2w6xk/50414"
    assert (
        harness_hint(from_session, receiver="ses_product")
        == "Write back with `vibe send sesq4d8n2w6xk/50414 <<'MSG_END'` when the work is done, when you need a decision, "
        "or when a problem changes the plan; not for progress."
    )

    from_bot = {
        "task_trigger_kind": "agent_run",
        "source_kind": "agent",
        "source_actor": "ses_main",
        "message_sender": "main",
        "message_number": 50415,
    }
    assert (
        harness_hint(from_bot, receiver="ses_product")
        == "Write back with `vibe send main/50415 <<'MSG_END'` when the work is done, when you need a decision, "
        "or when a problem changes the plan; not for progress."
    )
    from_bot_no_sender = {
        "task_trigger_kind": "agent_run",
        "source_kind": "agent",
        "source_actor": "ses_main",
        "message_number": 50415,
    }
    assert (
        harness_hint(from_bot_no_sender, receiver="ses_product")
        == "Write back with `vibe send ses_main/50415 <<'MSG_END'` when the work is done, when you need a decision, "
        "or when a problem changes the plan; not for progress."
    )
    assert (
        harness_hint({**from_session, "no_reply": True}, receiver="ses_product")
        == "No reply needed. If you do not do it, tell the sender."
    )
    assert (
        harness_hint({**cli_numbered, "no_reply": True}, receiver="ses_product")
        == "No reply needed."
    )
    assert (
        harness_hint({**from_session, "suppress_report_hint": True}, receiver="ses_product")
        == ""
    )


def test_carry_members_preserves_marked_headers_on_partial_carry():
    spec_a = {
        "task_trigger_kind": "agent_run",
        "source_kind": "agent",
        "source_actor": "ses_alpha",
        "message_sender": "alpha",
        "message_number": 50414,
    }
    spec_b = {
        "task_trigger_kind": "agent_run",
        "source_kind": "cli",
        "task_execution_id": "run999",
        "message_number": 50415,
    }
    payload_a = {
        "session_id": "ses_product",
        "source": "harness",
        "text": "from alpha",
        "dispatch_text": "from alpha",
        "content": {},
        "metadata": {"scheduled_provenance": {"platform_specific": spec_a}},
    }
    payload_b = {
        "session_id": "ses_product",
        "source": "harness",
        "text": "from cli",
        "dispatch_text": "from cli",
        "content": {},
        "metadata": {"scheduled_provenance": {"platform_specific": spec_b}},
    }
    expected_hint = (
        "Write back with `vibe send alpha/50414 <<'MSG_END'` when the work is done, when you need a decision, "
        "or when a problem changes the plan; not for progress."
    )
    rec_off = carry_members.member_record(payload_a, speaks_by_send=False)
    rec_on = carry_members.member_record(payload_a, speaks_by_send=True)
    assert rec_off["hint"] == expected_hint
    assert rec_on["hint"] == expected_hint
    assert carry_members.member_record(payload_b, speaks_by_send=False)["source"] == "message 50415 from the CLI"
    assert (
        carry_members.member_record(payload_b, speaks_by_send=True)["source"]
        == "message 50415 from the CLI. It has no address, so it cannot be answered."
    )

    label_a = harness_source(spec_a, speaks_by_send=True)
    label_b = harness_source(spec_b, speaks_by_send=True)
    hint_a = harness_hint(spec_a, receiver="ses_product")
    header = f"[Harness: {label_a}; {label_b}]\n[{hint_a}]\n[Now: 2026-12-25 10:00:00 UTC+08:00]\n"
    body = "from alpha\n\n---\n\nfrom cli"
    digests = {
        "d1": hashlib.sha256(b"from alpha").hexdigest(),
        "d2": hashlib.sha256(b"from cli").hexdigest(),
    }
    legacy = carry_members._legacy(
        UserMessage((TextBlock(header + body),)),
        {"text": "from alpha\nfrom cli"},
        {"merged_delivery_ids": ["d1", "d2"], "merged_harness_sources": [spec_a, spec_b]},
        ["d1", "d2"],
        "ses_product",
        digests,
    )
    assert legacy is not None
    records, _, _ = legacy
    assert records[0]["hint"] == hint_a
    assert records[1]["source"] == label_b


def test_hosted_image_line_changes_only_when_marked():
    record = HostedRecord(
        status="completed",
        images=(HostedImage(path="/tmp/generated.png", mime="image/png", width=512, height=512, bytes=1024),),
    )
    off_text = record_text("image_gen", record, query="cat", speaks_by_send=False)
    on_text = record_text("image_gen", record, query="cat", speaks_by_send=True)
    assert "include ![caption](file:///tmp/generated.png) in your reply." in off_text
    assert "include ![caption](file:///tmp/generated.png) in the words you send." in on_text
    assert "in your reply" not in on_text


def test_the_reply_tool_is_offered_for_chat_apps_and_the_older_topics_only(tmp_path, monkeypatch):
    from core.bots import BotService
    from storage import rooms_setting, topic_list_setting

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    now = "2026-12-25T00:00:00Z"
    with BotService() as bots:
        bot = bots.create_bot(display_name="Product", handle="product", role="Product partner")
        with bots.engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT OR REPLACE INTO state_meta (key, value_json, updated_at) VALUES (?, ?, ?)",
                (topic_list_setting.KEY, json.dumps({"enabled": True}), now),
            )
        # A topic in the list is spoken into with `vibe send`, never with `reply`.
        assert im_reply.has_bound_room(bots.engine, bot.session_id, include_topics=True) is False
        with bots.engine.begin() as conn:
            topic_list_setting.update_settings(conn, {"enabled": False})
            rooms_setting.set_topics_enabled(conn, True)
        assert im_reply.has_bound_room(bots.engine, bot.session_id, include_topics=True) is True
        assert im_reply.has_bound_room(bots.engine, bot.session_id, include_topics=False) is False

        with bots.engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
            conn.exec_driver_sql(
                "INSERT INTO scope_settings (scope_id, enabled, settings_version, settings_json, created_at, updated_at) "
                "VALUES ('slack::channel::C1', 1, 1, '{\"routing\": {\"bot_handle\": \"product\"}}', ?, ?)",
                (now, now),
            )
        assert im_reply.has_bound_room(bots.engine, bot.session_id, include_topics=False) is True


def test_sync_agent_run_outcome_with_real_task_execution_store(tmp_path, monkeypatch):
    from core.control_requests import new_request
    from vibe import cli

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    request_store = TaskExecutionStore()
    assert not hasattr(request_store, "engine")
    assert request_store.sqlite_backend is not None

    monkeypatch.setattr(cli, "_cli_invocation_authority", lambda _env: SimpleNamespace())
    monkeypatch.setattr(cli, "_require_command_path_admission", lambda _path: None)
    monkeypatch.setattr(
        cli,
        "_enqueue_agent_run",
        lambda *_args, **_kwargs: ({"ok": True, "run": {"id": "run_1", "status": "queued"}}, None),
    )
    monkeypatch.setattr(cli, "_sync_run_detached", lambda _payload: False)

    status_holder = {"status": "completed"}

    async def fake_wait(_store, _run_id, **_kwargs):
        return {"id": "run_1", "status": status_holder["status"]}

    monkeypatch.setattr(cli, "_wait_for_run_result", fake_wait)

    controller = SimpleNamespace(
        vibe_agent_store=SimpleNamespace(),
        scheduled_task_service=SimpleNamespace(request_store=request_store),
    )
    args = SimpleNamespace(sync_run=True, wait_timeout=10.0)
    req = new_request("agent.run", {"bot": "product", "sync_run": True})

    async def run_sync(fn):
        return fn()

    try:
        # 1. Unaddressed CLI caller -> exit 1 with exact Product sentence via real TaskExecutionStore.
        monkeypatch.setattr(
            turn_speech,
            "run_outcome",
            lambda _conn, _run_id: {"handle": "product", "numbers": [], "addressed": False},
            raising=False,
        )
        unaddressed = asyncio.run(cli_requests._agent_run_request(controller, req, args, run_sync, sync_run_id="run_1"))
        assert unaddressed["exit_code"] == 1
        assert unaddressed["execution"] == "completed"
        assert unaddressed["payload"]["code"] == "no_answer_address"
        assert (
            unaddressed["payload"]["error"]
            == "product ended its Turn and sent nothing to this command. It can only answer an address."
        )

        # 2. Canceled and failed Runs must NOT be turned into no_answer_address.
        for terminal in ("canceled", "cancelled", "failed"):
            status_holder["status"] = terminal
            canceled = asyncio.run(
                cli_requests._agent_run_request(controller, req, args, run_sync, sync_run_id="run_1")
            )
            assert canceled["exit_code"] == 0
            assert canceled["payload"]["run"]["status"] == terminal

        # 3. Addressed Session caller -> exit 0 with numbers.
        status_holder["status"] = "completed"
        monkeypatch.setattr(
            turn_speech,
            "run_outcome",
            lambda _conn, _run_id: {"handle": "product", "numbers": [50434, 50435], "addressed": True},
            raising=False,
        )
        addressed = asyncio.run(cli_requests._agent_run_request(controller, req, args, run_sync, sync_run_id="run_1"))
        assert addressed["exit_code"] == 0
        assert addressed["payload"]["run"]["numbers"] == [50434, 50435]
    finally:
        request_store.sqlite_backend.engine.dispose()


def test_marked_run_outcome_errors_log_and_count_as_unmarked(monkeypatch, caplog):
    import logging
    from types import SimpleNamespace
    from core.handlers import cli_requests
    from storage import turn_speech

    class BrokenEngine:
        def connect(self):
            raise RuntimeError("database is locked")

    class OkEngine:
        def connect(self):
            class _Ctx:
                def __enter__(self):
                    return object()

                def __exit__(self, *_a):
                    return False

            return _Ctx()

    with caplog.at_level(logging.WARNING, logger=cli_requests.logger.name):
        monkeypatch.setattr(turn_speech, "run_outcome", lambda _c, _r: None, raising=False)
        assert cli_requests._marked_run_outcome(SimpleNamespace(engine=BrokenEngine()), "run_db_err") is None
        monkeypatch.setattr(
            turn_speech, "run_outcome", lambda _c, _r: (_ for _ in ()).throw(RuntimeError("boom")), raising=False,
        )
        assert cli_requests._marked_run_outcome(SimpleNamespace(engine=OkEngine()), "run_reader_err") is None

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("run_db_err" in msg for msg in warnings)
    assert any("run_reader_err" in msg for msg in warnings)
