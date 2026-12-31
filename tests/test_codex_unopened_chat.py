"""A Codex chat whose thread cannot be opened says so once and stays free for the next message (#6809)."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.backend_failure_retry import notice_retryable
from modules.agents.codex.transport import CodexResponseTooLargeError, CodexRPCError, CodexTransport
from tests.test_codex_provider_change import OWN, codex_chat  # noqa: F401
from tests.test_partner_topic_talk import local_owner, send
from tests.test_rooms import page
from tests.test_vibey_agent import SESSION, engine, session  # noqa: F401
from vibe import internal_client

# As the real Codex 0.169.0 and 0.180.0 say them.
GONE = CodexRPCError({"code": -32600, "message": "no rollout found for thread id thread-0"})
CONFIGURATION = CodexRPCError({"code": -32603, "message": (
    "failed to read configuration layers: /home/someone/.codex/config.toml:2:8: unclosed table, expected `]`")})
DAMAGED = CodexRPCError({"code": -32603, "message": "failed to read thread: failed to read session metadata"})
ARCHIVED = CodexRPCError({"code": -32600, "message": "session thread-0 is archived. Run `codex unarchive thread-0` first."})
UNKNOWN = CodexRPCError({"code": -32603, "message": "thread store is busy"})
OLDER_CONFIGURATION = CodexRPCError({"code": -32600, "message": "failed to load configuration: expected `=`, found newline"})
KEY = "sk-proj-madeup0123456789abcdefghijklmnop"


@pytest.fixture
def unopened(codex_chat, monkeypatch, tmp_path):  # noqa: F811
    """The chat, a person to write in it, and what stands where the thread cannot be opened for ``cause``."""
    chat, agent, _store = codex_chat(began_on=OWN, now_on=OWN)
    monkeypatch.setattr(internal_client, "dispatch_async", AsyncMock(return_value={"status_code": 202, "body": {"ok": True}}))
    owner = local_owner()

    def break_(cause):
        chat.unopened = {"gone": GONE, "damaged": DAMAGED, "archived": ARCHIVED, "unknown": UNKNOWN,
                         "too-large": CodexResponseTooLargeError()}.get(cause, cause)
        if cause == "gone":
            chat.path = str(tmp_path / "sessions" / "rollout.jsonl")
        elif cause == "damaged":
            chat.refuses["thread/read"] = DAMAGED
        elif cause == "archived":
            chat.path = str(tmp_path / "archived_sessions" / "rollout.jsonl")
        elif isinstance(cause, CodexRPCError):
            chat.refuses["config/read"] = cause

    def repair():
        chat.unopened, chat.path = None, str(tmp_path)
        chat.refuses.clear()

    def say(words):
        send(owner, SESSION, words, key=words)

        async def settle():
            await chat.settled()

        asyncio.run(settle())
        return [row["content_text"] for row in chat.notices()]

    chat.owner, chat.agent, chat.break_, chat.repair, chat.write = owner, agent, break_, repair, say
    yield chat
    asyncio.run(chat.gateway.close())


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("cause, sentence", [
    ("gone", "This chat's history can't be loaded, so Codex can't continue it. Start a new chat"),
    ("damaged", "Codex error: failed to read thread: failed to read session metadata"),
    ("too-large", "Codex returned a response larger than 128 MiB"),
    (CONFIGURATION, "Codex error: failed to read configuration layers: /home/someone/.codex/config.toml:2:8: unclosed table"),
    (OLDER_CONFIGURATION, "Codex error: failed to load configuration: expected `=`, found newline"),
    ("unknown", "Codex error: thread store is busy"),
], ids=["gone", "damaged", "too-large", "configuration", "older-configuration", "unknown"])
def test_it_is_said_once_and_truthfully_and_the_next_message_is_free(unopened, monkeypatch, cause, sentence):
    """MESSAGE-DELIVERY-348."""
    # Where the chat can go on from Avibe's record it does (``test_go_on_from_record.py``).
    monkeypatch.setattr("storage.agent_session_rows.leave_lost_native", Mock(side_effect=OSError("the store is busy")))
    chat = unopened
    chat.break_(cause)
    for count, words in enumerate(("first", "second"), start=1):
        told = chat.write(words)
        assert (len(chat.starts), chat.held(), len(told), chat.bound()) == (count, [], count, "thread-0")
        assert sentence in told[-1] and "expired" not in told[-1]
        assert ("Start a new chat" in told[-1]) == (cause == "gone")
        rows = page(chat.owner, SESSION, "queue")["queued"]
        assert [(row["text"], row["unsent"]) for row in rows] == [("first", True), ("second", True)][:count]
        assert not any(notice_retryable({**row, "metadata": json.loads(row["metadata_json"])}) for row in chat.notices())
    chat.repair()
    chat.write("third")
    assert (chat.answers(), chat.turns_on, chat.bound()) == (["answer"], ["thread-0"], "thread-0")


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("disk", ["refused", "silent"])
def test_a_history_that_only_cannot_be_looked_at_is_not_told_as_gone(unopened, monkeypatch, disk):
    chat = unopened
    chat.break_("gone")
    real, answers = os.stat, threading.Event()

    def stat(path, *args, **kwargs):
        if str(path) != chat.path:
            return real(path, *args, **kwargs)
        if disk == "silent":
            answers.wait(30)
        raise PermissionError(1, "Operation not permitted", path)

    monkeypatch.setattr(os, "stat", stat)
    try:
        (told,) = chat.write("first")
        assert "Codex error: no rollout found for thread id thread-0" in told and "Start a new chat" not in told
        assert (chat.held(), len(chat.starts), chat.bound()) == ([], 1, "thread-0")
        chat.repair()
        chat.write("second")
        assert chat.answers() == ["answer"]
    finally:
        answers.set()


@pytest.mark.usefixtures("the_old_way")
def test_an_archived_conversation_is_taken_out_and_goes_on(unopened):
    chat = unopened
    chat.break_("archived")
    assert chat.write("first") == []
    assert (chat.answers(), chat.turns_on, chat.unarchived, chat.held()) == (["answer"], ["thread-0"], 1, [])


def test_an_archive_that_does_not_give_it_back_is_said_once(unopened):
    chat = unopened
    chat.break_("archived")
    chat.refuses["thread/unarchive"] = CodexRPCError({"code": -32603, "message": "disk is read-only"})
    (told,) = chat.write("first")
    assert "disk is read-only" in told and not chat.held() and len(chat.starts) == 1


@pytest.mark.parametrize("quoted, names", [
    # The first three as the real Codex 0.169.0 and 0.180.0 say them, the others in forms a parser can use as well.
    (f"invalid configuration: invalid type: string \"Authorization: Bearer {KEY}\", expected a map\nin `model_providers.x.http_headers`\n",
     "expected a map in `model_providers.x.http_headers`"),
    ("invalid configuration: invalid type: string \"correct-horse-battery\", expected a map\nin `model_providers.x.http_headers`\n",
     "expected a map in `model_providers.x.http_headers`"),
    ("invalid configuration: unknown variant `correct-horse-battery`, expected one of `untrusted`, `never`\nin `approval_policy`\n",
     "expected one of `untrusted`, `never` in `approval_policy`"),
    ("failed to load configuration: config.toml:2:9: expected `=`, found `correct-horse-battery`",
     "failed to load configuration: config.toml:2:9: expected `=`, found “…”"),
    ("invalid configuration: invalid type: string 'correct-horse-battery', expected a map", "string “…”, expected a map"),
    ("invalid configuration: oauth 401 unauthorized: unknown value `correct-horse-battery`", "unknown value “…”"),
    (f"config.toml:3:1: TOML parse error at line 3, column 1\n  |\n3 | experimental_bearer_token {KEY}\n  | ^\nexpected `=`",
     "config.toml:3:1: TOML parse error at line 3, column 1 expected `=`"),
])
def test_a_key_that_the_error_quotes_reaches_nobody(unopened, quoted, names, caplog):
    chat = unopened
    chat.break_(CodexRPCError({"code": -32603, "message": quoted}))
    (told,) = chat.write("first")
    assert names in told
    with chat.engine.connect() as conn:
        kept = "".join(repr(row) for table in ("messages", "session_turns", "message_deliveries")
                       for row in conn.exec_driver_sql(f"SELECT * FROM {table}"))
    for secret in (KEY, "correct-horse-battery"):
        assert secret not in told and secret not in kept and secret not in caplog.text


def test_a_word_in_the_configuration_is_no_reason_to_sign_in_again(unopened):
    chat = unopened
    recover = AsyncMock(return_value=True)
    chat.controller.agent_auth_service = SimpleNamespace(maybe_emit_auth_recovery_message=recover)
    chat.break_(CodexRPCError({"code": -32603, "message": (
        "failed to read configuration layers: config.toml:2:1: oauth authentication required 401 unauthorized")}))
    assert len(chat.write("first")) == 1 and not chat.held()
    recover.assert_not_awaited()


def test_a_sign_in_that_ran_out_still_offers_to_sign_in(unopened):
    """Codex then refuses to read the thread as well, which says nothing about its history."""
    chat = unopened
    recover = AsyncMock(return_value=True)
    chat.controller.agent_auth_service = SimpleNamespace(maybe_emit_auth_recovery_message=recover)
    chat.unopened = chat.refuses["thread/read"] = CodexRPCError({"code": -32603, "message": "401 unauthorized: not logged in"})
    chat.write("first")
    recover.assert_awaited()


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("method", ["thread/read", "config/read"])
def test_a_busy_codex_is_neither_a_lost_history_nor_a_broken_configuration(unopened, method):
    chat = unopened
    chat.unopened = UNKNOWN
    chat.refuses[method] = CodexRPCError({"code": -32603, "message": "server overloaded"})
    (told,) = chat.write("first")
    assert "Codex error: thread store is busy" in told and not chat.held()
    chat.repair()
    chat.write("second")
    assert (chat.answers(), chat.bound()) == (["answer"], "thread-0")


def test_what_codex_writes_on_its_own_error_output_keeps_no_quoted_value(caplog):
    """As the real Codex 0.180.0 writes it when it starts, and as its parser draws the line."""
    transport = CodexTransport("codex", "/tmp")
    output = (
        b'2026-12-28T18:45:26.9Z ERROR codex_app_server: Invalid configuration; using defaults. /home/x/.codex/config.toml:5:16: '
        b'invalid type: string "correct-horse-battery", expected a map\n'
        b'5 | http_headers = "correct-horse-battery"\n'
        b'unknown variant `correct-horse-battery`, expected one of `untrusted`, `never`\n'
        b'2026-12-28T18:45:27.1Z ERROR stream: "connection reset"\n'
    )

    async def read():
        stderr = asyncio.StreamReader()
        stderr.feed_data(output)
        stderr.feed_eof()
        transport._process = SimpleNamespace(stderr=stderr)
        await transport._stderr_reader()

    with caplog.at_level("INFO"):
        asyncio.run(read())
    assert "correct-horse-battery" not in caplog.text
    assert "config.toml:5:16: invalid type: string “…”, expected a map" in caplog.text and '"connection reset"' in caplog.text
