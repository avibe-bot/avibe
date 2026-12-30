"""Byte contracts for the Mail notice text, [Harness: Mail], and prior trigger/label mappings."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core.agent_input import (
    MAIL_NOTICE_TEXT,
    AgentInputMetadata,
    harness_hint,
    harness_label,
    harness_source,
    mail_failure_notice_text,
    mail_notice_text,
)
from core.message_priority import delivery_intent_for_trigger


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        pytest.param(1, "1 unread letter from another Avibe. `vibe inbox read` prints it.", id="singular"),
        pytest.param(2, "2 unread letters from other Avibes. `vibe inbox read` prints them.", id="plural-two"),
        pytest.param(5, "5 unread letters from other Avibes. `vibe inbox read` prints them.", id="plural-five"),
    ],
)
def test_mail_notice_text_exact_bytes(count: int, expected: str) -> None:
    assert isinstance(MAIL_NOTICE_TEXT, str)
    assert mail_notice_text(count) == expected


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        (1, "1 letter you sent was not delivered, or that is not certain. `vibe outbox` shows which."),
        (2, "2 letters you sent were not delivered, or that is not certain. `vibe outbox` shows which."),
    ],
)
def test_mail_failure_notice_text_exact_bytes(count: int, expected: str) -> None:
    assert mail_failure_notice_text(count) == expected


def test_the_notice_of_files_says_of_the_files_and_not_of_the_letters_that_nobody_heard() -> None:
    files = "avibe.bot has not heard within seven days that the files of {} you sent arrived, and has deleted those files there. `vibe outbox` shows which."
    assert mail_failure_notice_text(0, 1) == files.format("1 letter")
    assert mail_failure_notice_text(2, 1) == "2 letters you sent were not delivered, or that is not certain. " + files.format("1 letter")


def test_mail_trigger_renders_harness_mail_label_and_notice() -> None:
    spec = {
        "task_trigger_kind": "mail",
        "task_execution_id": "run-1",
        "task_definition_id": "def-1",
        "source_kind": "agent",
        "source_actor": "ses_main",
    }
    assert harness_source({"task_trigger_kind": "mail"}) == "Mail"
    assert harness_source(spec) == "Mail"
    assert harness_label(spec) == "Mail"
    assert harness_hint(spec) == ""

    metadata = AgentInputMetadata(harness_source=harness_source(spec))
    no_time = SimpleNamespace(include_time_info=False, include_user_info=True)
    assert metadata.render(mail_notice_text(1), no_time) == (
        "[Harness: Mail]\n"
        "1 unread letter from another Avibe. `vibe inbox read` prints it."
    )

    with_time = SimpleNamespace(include_time_info=True, include_user_info=True)
    now = datetime(2026, 12, 21, 3, 20, 0, tzinfo=timezone(timedelta(hours=8)))
    assert metadata.render(mail_notice_text(2), with_time, now=now) == (
        "[Harness: Mail, 2026-12-21 03:20 UTC+08:00]\n"
        "2 unread letters from other Avibes. `vibe inbox read` prints them."
    )


@pytest.mark.parametrize("trigger, intent, label", [
    ("im", "steer", "im"),
    ("scheduled", "queue", "Task"),
    ("task_run", "queue", "task_run"),
    ("watch", "steer", "Watch"),
    ("hook", "steer", "hook send"),
    ("webhook", "steer", "webhook"),
    ("agent_run", "steer", "agent run"),
    ("show_annotation", "steer", "show_annotation"),
    ("callback", "steer", "callback"),
    ("mail", "queue", "Mail"),
])
def test_trigger_defaults_and_bare_labels(trigger, intent, label):
    # tests/test_agent_input.py covers the full labels with names, ids and callback provenance.
    assert delivery_intent_for_trigger(trigger) == intent
    assert harness_source({"task_trigger_kind": trigger}) == label


@pytest.mark.parametrize("count,outside,unproven,expected", [
    (1, 1, 0, "1 unread letter from an ordinary mail address. `vibe inbox read` prints it."),
    (1, 1, 1, "1 unread letter from an ordinary mail address. `vibe inbox read` prints it. "
              "It comes from a domain that offers no proof of who sent it."),
    (3, 1, 1, "3 unread letters from other Avibes and ordinary mail addresses. `vibe inbox read` prints them. "
              "One of them comes from a domain that offers no proof of who sent it."),
    (4, 4, 2, "4 unread letters from ordinary mail addresses. `vibe inbox read` prints them. "
              "2 of them come from domains that offer no proof of who sent them."),
    (2, 2, 2, "2 unread letters from ordinary mail addresses. `vibe inbox read` prints them. "
              "All of them come from domains that offer no proof of who sent them."),
])
def test_ordinary_mail_is_named_as_that(count: int, outside: int, unproven: int, expected: str) -> None:
    assert mail_notice_text(count, outside=outside, unproven=unproven) == expected
