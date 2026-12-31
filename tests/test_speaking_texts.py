"""Focused unit tests for Piece D (``speaks_by_send`` Agent-facing words and wiring)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from core import im_reply, speaking_texts
from core.agent_core.ai.hosted import record_text
from core.agent_core.ai.provider import ModelEndpoint
from core.agent_core.harness.context import CHECKPOINT_REQUEST, CHECKPOINT_REQUEST_END, checkpoint_request
from core.agent_core.messages import HostedImage, HostedRecord, TextBlock, UserMessage
from core.agent_core.tools.base import ToolSpec
from core.agent_input import harness_hint, harness_source
from core.system_prompt_injection import AgentPromptInfo, BotPromptInfo, build_system_prompt_blocks
from modules.agents.vibey import prompt as vibey_prompt
from modules.agents.vibey import prompt_snapshot
from modules.im import MessageContext
from storage import carry_members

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
        "`vibe send` is your voice and never counts as using a tool: you speak only with it, in any room, whenever you have something to say. "
        "Nobody sees your final message: an answer you write there is lost. "
        "The first line of an input shows where it came from; to write there:\n"
        "vibe send product/50433 <<'MSG_END'\n"
        "your words\n"
        "MSG_END\n"
        "Your main chat is `product`: when an input has no address and you have something to say, send it there."
    )
    # Where it says how to speak, it says that the final message is no way to: some models answer there when he asks
    # for one command and a word (probe of 2026-12-26).
    for topics in (False, True):
        assert (", whenever you have something to say. Nobody sees your final message: an answer you write there is lost. The first line"
                in speaking_texts.speaking_section("product", topics=topics))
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
    assert speaking_texts.APP_ROOMS not in on_plain and speaking_texts.APP_ROOMS not in off_plain
    assert vibey_prompt.SESSION_ID_RULE in on_plain

    off_rooms = vibey_prompt.coding_prompt(("bash",), builtin_agent=True, rg=True, speaks_by_send=False, app_rooms=True)
    assert vibey_prompt.ROOMS_FINAL_RULE in off_rooms and speaking_texts.APP_ROOMS in off_rooms

    on_rooms = vibey_prompt.coding_prompt(("bash",), builtin_agent=True, rg=True, speaks_by_send=True, app_rooms=True)
    assert speaking_texts.APP_ROOMS in on_rooms
    assert vibey_prompt.ROOMS_FINAL_RULE not in on_rooms
    assert "<silent>" not in on_rooms
    assert "final reply" not in on_rooms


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

    off, on = read(names_topics=False), read(topics=True, names_topics=True)
    assert "## Speaking\n" in off and "vibe topic" not in off and "a topic" not in off
    assert "## Topics\n" in on and "## Speaking" not in on and "`#<topk7m2x9qf4c>` name a Bot, an Agent, a Session and a topic;" in on
    # What a topic is called reads every Session, on every backend: it can name one to the user (Product, 2026-12-28).
    for backend in ("vibey", "claude", "codex"):
        said = ["\n".join(block.text for block in build_system_prompt_blocks(
            backend=backend, context=_context(), enabled_agents=_roster(), names_topics=named)) for named in (False, True)]
        assert "a topic" not in said[0] and "`#<topk7m2x9qf4c>` name a Bot, an Agent, a Session and a topic;" in said[1]
        assert "vibe topic" not in said[1]
    # Every command it names is one the parser takes.
    parser = cli.build_parser()
    commands = re.findall(r"`vibe ((?:send|topic)[^`]*)`", speaking_texts.speaking_section("product", topics=True))
    parsed = [parser.parse_args([word.strip("'") for word in re.findall(r"'[^']*'|\S+", command)]) for command in commands if command != "send"]
    assert [(a.command, getattr(a, "topic_command", None)) for a in parsed] == [
        ("send", None), ("send", None), ("send", None), ("send", None), ("topic", "new"), ("topic", None), ("topic", "read")]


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
        == ""
    )
    assert (
        harness_hint({**cli_numbered, "no_reply": True}, receiver="ses_product")
        == "No reply needed."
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


def test_the_reply_tool_is_offered_for_chat_apps_only(tmp_path, monkeypatch):
    from core.bots import BotService
    from storage import topic_list_setting

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    now = "2026-12-25T00:00:00Z"
    with BotService() as bots:
        bot = bots.create_bot(display_name="Product", handle="product", role="Product partner")
        with bots.engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT OR REPLACE INTO state_meta (key, value_json, updated_at) VALUES (?, ?, ?)",
                (topic_list_setting.KEY, json.dumps({"enabled": True}), now),
            )
        # A topic in the list is no room of a chat app.
        assert im_reply.has_bound_room(bots.engine, bot.session_id) is False
        with bots.engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
            conn.exec_driver_sql(
                "INSERT INTO scope_settings (scope_id, enabled, settings_version, settings_json, created_at, updated_at) "
                "VALUES ('slack::channel::C1', 1, 1, '{\"routing\": {\"bot_handle\": \"product\"}}', ?, ?)",
                (now, now),
            )
        assert im_reply.has_bound_room(bots.engine, bot.session_id) is True


def _prompt(backend):
    context = MessageContext(user_id="u", channel_id="c", platform="avibe", platform_specific={"agent_session_id": "sesabc1234567", "speaks_by_send": True, "slip": True})
    blocks = build_system_prompt_blocks(
        agent_instructions="My own rule: vibe send main <<'MSG_END'\nwords\nMSG_END", backend=backend, context=context, enabled_agents=_roster(),
        folder_blocks=(), speaks_by_send=True, topics=True, slip=True)
    return {block.module_id: block.text for block in blocks}


@pytest.mark.parametrize("backend", ["vibey", "codex", "opencode", "antigravity"])
def test_on_windows_a_command_is_shown_as_a_powershell_takes_it(monkeypatch, backend):
    """The form a real Codex and a real OpenCode piped a Chinese answer with, whole, in both PowerShells (2026-12-31)."""
    monkeypatch.setattr(speaking_texts, "os", SimpleNamespace(name="posix"))
    before = _prompt(backend)
    monkeypatch.setattr(speaking_texts, "os", SimpleNamespace(name="nt"))
    shown = _prompt(backend)
    speaking, letters = shown["base-capabilities-body"], shown["harness-agents-prompt"]
    assert ("to write there:\n$OutputEncoding = [Text.UTF8Encoding]::new(); @'\nyour words\n'@ | vibe send sesabc1234567/50433\n") in speaking
    assert "`... | vibe send sesabc1234567 --todo 'choose A or B'` keeps your message" in speaking
    assert "`... | vibe send sesabc1234567` writes to a Session" in letters
    assert "`... | vibe agent run --agent <agent> --title '<job>' --message-file -` (see" in letters
    assert "MSG_END" not in speaking + letters
    # What is not ours stands as it was written.
    assert {name for name in shown if shown[name] != before[name]} == {"base-capabilities-body", "harness-agents-prompt"}
    assert "<<'MSG_END'" in shown["agent-instructions"]


def test_claude_code_has_a_bash_on_windows_too(monkeypatch):
    monkeypatch.setattr(speaking_texts, "os", SimpleNamespace(name="posix"))
    before = _prompt("claude")
    monkeypatch.setattr(speaking_texts, "os", SimpleNamespace(name="nt"))
    assert _prompt("claude") == before and "<<'MSG_END'\nyour words\nMSG_END" in before["base-capabilities-body"]
