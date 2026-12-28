"""Tests for missed scheduled Agent lines and localized Command missed messages."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.agent_input import AgentInputMetadata
from storage import harness_delivery
from storage.db import get_cached_sqlite_engine
from storage.missed_task_lines import (
    AGENT_MISSED_ONE,
    AGENT_MISSED_SEVERAL,
    AGENT_ON_TIME_ONE,
    AGENT_ON_TIME_SEVERAL,
    format_elapsed,
    render_agent_missed_line,
    render_command_missed_message,
)
from storage.models import agent_runs, metadata as sa_metadata


def _insert_run(conn, run_id: str, *, created_at: str, facts: dict | None = None, raw_metadata: str | None = None):
    conn.execute(
        agent_runs.insert().values(
            id=run_id,
            run_type="scheduled",
            status="running",
            source_kind="scheduler",
            source_actor="task-1",
            session_id="ses_main",
            definition_id="task-1",
            created_at=created_at,
            updated_at=created_at,
            metadata_json=raw_metadata if raw_metadata is not None else json.dumps(facts or {}),
        )
    )


@pytest.fixture
def engine(tmp_path):
    eng = get_cached_sqlite_engine(tmp_path / "missed.db")
    sa_metadata.create_all(eng)
    return eng


@pytest.fixture
def set_clock(monkeypatch):
    def _set(instant: datetime):
        clock = Mock(wraps=datetime)
        clock.now.return_value = instant
        monkeypatch.setattr(harness_delivery, "datetime", clock)
        return clock

    return _set


# ---------------------------------------------------------------------------
# 1. Exact Product literals (Agent templates + en/zh i18n catalog entries)
# ---------------------------------------------------------------------------


def test_every_product_string_matches_literally():
    """Every Agent line template and every en/zh i18n catalog entry matches Product's approved strings."""
    assert AGENT_MISSED_ONE == "Scheduled for {due}. It did not run then and Avibe told nobody; this run replaces it, {elapsed} late"
    assert AGENT_MISSED_SEVERAL == (
        "{count} scheduled runs did not happen, from {first_due} to {latest_due}, and Avibe told nobody. "
        "This one run replaces all of them"
    )
    assert AGENT_ON_TIME_ONE == (
        "This run is on time. The run scheduled for {first_due} before it did not happen. "
        "No other run will replace it"
    )
    assert AGENT_ON_TIME_SEVERAL == (
        "This run is on time. Before it, {count} scheduled runs did not happen, "
        "from {first_due} to {latest_due}. No other run will replace them"
    )

    i18n_dir = Path(__file__).resolve().parents[1] / "vibe" / "i18n"
    en = json.loads((i18n_dir / "en.json").read_text(encoding="utf-8"))["harness"]["task"]
    zh = json.loads((i18n_dir / "zh.json").read_text(encoding="utf-8"))["harness"]["task"]

    assert en["missedCommandOne"] == "Scheduled for {first_due}, not run then. A missed command is not run later."
    assert en["missedCommandSeveral"] == (
        "{count} scheduled runs from {first_due} to {latest_due} did not happen. "
        "Missed commands are not run later."
    )
    assert zh["missedCommandOne"] == "原定 {first_due}，当时没有运行。命令不会补跑。"
    assert zh["missedCommandSeveral"] == "{first_due} 到 {latest_due} 之间，有 {count} 次到点没有运行。命令不会补跑。"


# ---------------------------------------------------------------------------
# 2. Elapsed formatting: negative, seconds, 119/120 minutes, hours, days
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("delay", "expected"),
    [
        (timedelta(minutes=-10), "0 seconds"),
        (timedelta(seconds=0), "0 seconds"),
        (timedelta(seconds=1), "1 second"),
        (timedelta(seconds=59), "59 seconds"),
        (timedelta(seconds=119), "119 seconds"),
        (timedelta(minutes=2), "2 minutes"),
        (timedelta(minutes=71), "71 minutes"),
        (timedelta(minutes=119), "119 minutes"),
        (timedelta(minutes=119, seconds=59), "119 minutes"),
        (timedelta(minutes=120), "2 h"),
        (timedelta(minutes=121), "2 h 1 min"),
        (timedelta(hours=9), "9 h"),
        (timedelta(hours=9, minutes=5), "9 h 5 min"),
        (timedelta(days=2, hours=3, minutes=5), "51 h 5 min"),
        (timedelta(days=3), "72 h"),
    ],
)
def test_elapsed_formatting_boundaries_and_multi_day_hours(delay, expected):
    """Minutes below two hours stay in minutes; from two hours on use H h [M min], days stay in hours, never negative."""
    assert format_elapsed(delay) == expected


# ---------------------------------------------------------------------------
# 3. Four Agent cases + delayed absorbing live_due boundary (Option 1)
# ---------------------------------------------------------------------------


def test_four_agent_cases_in_the_input_header(engine, set_clock):
    """The approved sentence belongs in its own Task header, once, not in the body."""
    now = datetime(2026, 12, 23, 2, 31, 0, tzinfo=timezone.utc)
    set_clock(now)
    with engine.begin() as conn:
        # 1) one (71 minutes late, Asia/Shanghai)
        _insert_run(
            conn,
            "r-one",
            created_at="2026-12-23T01:20:00Z",
            facts={
                "held_for_restart": True,  # new line replaces today's late line; never both
                "cron_fire": {
                    "first_due": "2026-12-23T01:20:00Z",
                    "latest_due": "2026-12-23T01:20:00Z",
                    "missed_count": 1,
                    "live_due": None,
                    "timezone": "Asia/Shanghai",
                    "notice": True,
                },
            },
        )
        # 2) several (4 missed, live_due null)
        _insert_run(
            conn,
            "r-several",
            created_at="2026-12-23T02:20:00Z",
            facts={
                "cron_fire": {
                    "first_due": "2026-12-23T01:05:00Z",
                    "latest_due": "2026-12-23T01:20:00Z",
                    "missed_count": 4,
                    "live_due": None,
                    "timezone": "Asia/Shanghai",
                    "notice": True,
                },
            },
        )
        # 3) on_time_one (absorbing live_due 3 seconds ago)
        _insert_run(
            conn,
            "r-on-time-one",
            created_at="2026-12-23T02:30:57Z",
            facts={
                "cron_fire": {
                    "first_due": "2026-12-23T01:00:00Z",
                    "latest_due": "2026-12-23T01:00:00Z",
                    "missed_count": 1,
                    "live_due": "2026-12-23T02:30:57Z",
                    "timezone": "UTC",
                    "notice": True,
                },
            },
        )
        # 4) on_time_several (absorbing live_due 3 seconds ago)
        _insert_run(
            conn,
            "r-on-time-several",
            created_at="2026-12-23T02:30:57Z",
            facts={
                "cron_fire": {
                    "first_due": "2026-12-23T01:05:00Z",
                    "latest_due": "2026-12-23T01:15:00Z",
                    "missed_count": 3,
                    "live_due": "2026-12-23T02:30:57Z",
                    "timezone": "Asia/Shanghai",
                    "notice": True,
                },
            },
        )

    with engine.connect() as conn:
        one, = list(harness_delivery.late_facts(conn, ["r-one"]).values())
        several, = list(harness_delivery.late_facts(conn, ["r-several"]).values())
        on_time_one, = list(harness_delivery.late_facts(conn, ["r-on-time-one"]).values())
        on_time_several, = list(harness_delivery.late_facts(conn, ["r-on-time-several"]).values())

    assert one == "Scheduled for 2026-12-23T09:20:00+08:00. It did not run then and Avibe told nobody; this run replaces it, 71 minutes late"
    assert several == (
        "4 scheduled runs did not happen, from 2026-12-23T09:05:00+08:00 to 2026-12-23T09:20:00+08:00, and Avibe told nobody. "
        "This one run replaces all of them"
    )
    assert on_time_one == (
        "This run is on time. The run scheduled for 2026-12-23T01:00:00+00:00 before it did not happen. "
        "No other run will replace it"
    )
    assert on_time_several == (
        "This run is on time. Before it, 3 scheduled runs did not happen, "
        "from 2026-12-23T09:05:00+08:00 to 2026-12-23T09:15:00+08:00. No other run will replace them"
    )

    for line in (one, several, on_time_one, on_time_several):
        assert not line.startswith("[") and not line.endswith("]")
        rendered = AgentInputMetadata(
            harness_source='Task task-1 "Check"', harness_members=(('Task task-1 "Check"', "", line),)
        ).render("body", SimpleNamespace(include_time_info=False))
        assert rendered.splitlines() == [f'[Harness: Task task-1 "Check", {line}]', "body"]


def test_absorbing_live_due_five_minute_boundary_and_restart_hold(engine, set_clock):
    """on_time_* holds at <=5 min without restart hold; >5 min or any hold becomes several with count+1 through live_due."""
    live_due = datetime(2026, 12, 23, 9, 0, 0, tzinfo=timezone.utc)
    base_one = {
        "cron_fire": {
            "first_due": "2026-12-23T08:00:00Z",
            "latest_due": "2026-12-23T08:00:00Z",
            "missed_count": 1,
            "live_due": "2026-12-23T09:00:00Z",
            "timezone": "UTC",
            "notice": True,
        }
    }
    base_several = {
        "cron_fire": {
            "first_due": "2026-12-23T08:00:00Z",
            "latest_due": "2026-12-23T08:30:00Z",
            "missed_count": 3,
            "live_due": "2026-12-23T09:00:00Z",
            "timezone": "UTC",
            "notice": True,
        }
    }
    held_one = {**base_one, "held_for_restart": True}
    held_several = {**base_several, "held_for_restart": True}

    with engine.begin() as conn:
        _insert_run(conn, "one", created_at="2026-12-23T09:00:00Z", facts=base_one)
        _insert_run(conn, "several", created_at="2026-12-23T09:00:00Z", facts=base_several)
        _insert_run(conn, "held-one", created_at="2026-12-23T09:00:00Z", facts=held_one)
        _insert_run(conn, "held-several", created_at="2026-12-23T09:00:00Z", facts=held_several)

    # Exactly 5 minutes after live_due (inclusive): still on time.
    set_clock(live_due + timedelta(minutes=5))
    with engine.connect() as conn:
        assert list(harness_delivery.late_facts(conn, ["one"]).values()) == [
            "This run is on time. The run scheduled for 2026-12-23T08:00:00+00:00 before it did not happen. "
            "No other run will replace it"
        ]
        assert list(harness_delivery.late_facts(conn, ["several"]).values()) == [
            "This run is on time. Before it, 3 scheduled runs did not happen, "
            "from 2026-12-23T08:00:00+00:00 to 2026-12-23T08:30:00+00:00. No other run will replace them"
        ]

    # 5 minutes + 1 second after live_due: no longer on time -> several with count+1 and latest_due=live_due, one line.
    set_clock(live_due + timedelta(minutes=5, seconds=1))
    with engine.connect() as conn:
        assert list(harness_delivery.late_facts(conn, ["one"]).values()) == [
            "2 scheduled runs did not happen, from 2026-12-23T08:00:00+00:00 to 2026-12-23T09:00:00+00:00, and Avibe told nobody. "
            "This one run replaces all of them"
        ]
        assert list(harness_delivery.late_facts(conn, ["several"]).values()) == [
            "4 scheduled runs did not happen, from 2026-12-23T08:00:00+00:00 to 2026-12-23T09:00:00+00:00, and Avibe told nobody. "
            "This one run replaces all of them"
        ]

    # Held for restart even for 3 seconds: not on time -> several with count+1 through live_due, no second late line.
    set_clock(live_due + timedelta(seconds=3))
    with engine.connect() as conn:
        assert list(harness_delivery.late_facts(conn, ["held-one"]).values()) == [
            "2 scheduled runs did not happen, from 2026-12-23T08:00:00+00:00 to 2026-12-23T09:00:00+00:00, and Avibe told nobody. "
            "This one run replaces all of them"
        ]
        assert list(harness_delivery.late_facts(conn, ["held-several"]).values()) == [
            "4 scheduled runs did not happen, from 2026-12-23T08:00:00+00:00 to 2026-12-23T09:00:00+00:00, and Avibe told nobody. "
            "This one run replaces all of them"
        ]


def test_earlier_or_equal_live_due_is_not_absorbing():
    """A blocker's earlier live_due (<= latest_due) renders one/several, not on_time_*."""
    now = datetime(2026, 12, 23, 12, 5, 0, tzinfo=timezone.utc)
    facts_one = {
        "cron_fire": {
            "first_due": "2026-12-23T03:00:00Z",
            "latest_due": "2026-12-23T03:00:00Z",
            "missed_count": 1,
            "live_due": "2026-12-23T03:00:00Z",
            "timezone": "UTC",
            "notice": True,
        }
    }
    assert (
        render_agent_missed_line(facts_one, now=now, on_time_limit=harness_delivery.TASK_IDLE_LIMIT)
        == "Scheduled for 2026-12-23T03:00:00+00:00. It did not run then and Avibe told nobody; this run replaces it, 9 h 5 min late"
    )

    facts_several = {
        "cron_fire": {
            "first_due": "2026-12-23T09:10:00Z",
            "latest_due": "2026-12-23T09:20:00Z",
            "missed_count": 2,
            "live_due": "2026-12-23T09:00:00Z",
            "timezone": "UTC",
            "notice": True,
        }
    }
    assert (
        render_agent_missed_line(facts_several, now=now, on_time_limit=harness_delivery.TASK_IDLE_LIMIT)
        == "2 scheduled runs did not happen, from 2026-12-23T09:10:00+00:00 to 2026-12-23T09:20:00+00:00, and Avibe told nobody. "
        "This one run replaces all of them"
    )


# ---------------------------------------------------------------------------
# 4. DST, half-hour zones, unknown timezone -> UTC, and days
# ---------------------------------------------------------------------------


def test_dst_transitions_half_hour_zone_unknown_zone_and_multi_day_elapsed():
    """DST spring-forward/fall-back offsets, Asia/Kolkata (+05:30), unknown zone -> UTC, and multi-day hours."""
    # DST spring-forward in America/New_York: 2026-03-08 06:30Z (-05:00) -> 07:30Z (-04:00)
    spring = {
        "cron_fire": {
            "first_due": "2026-03-08T06:30:00Z",
            "latest_due": "2026-03-08T07:30:00Z",
            "missed_count": 2,
            "live_due": None,
            "timezone": "America/New_York",
            "notice": True,
        }
    }
    assert (
        render_agent_missed_line(
            spring,
            now=datetime(2026, 3, 8, 9, 0, 0, tzinfo=timezone.utc),
            on_time_limit=harness_delivery.TASK_IDLE_LIMIT,
        )
        == "2 scheduled runs did not happen, from 2026-03-08T01:30:00-05:00 to 2026-03-08T03:30:00-04:00, and Avibe told nobody. "
        "This one run replaces all of them"
    )

    # DST fall-back fold in America/New_York: 2026-11-01 05:30Z (-04:00) -> 06:30Z (-05:00)
    fall = {
        "cron_fire": {
            "first_due": "2026-11-01T05:30:00Z",
            "latest_due": "2026-11-01T06:30:00Z",
            "missed_count": 2,
            "live_due": None,
            "timezone": "America/New_York",
            "notice": True,
        }
    }
    assert (
        render_agent_missed_line(
            fall,
            now=datetime(2026, 11, 1, 9, 0, 0, tzinfo=timezone.utc),
            on_time_limit=harness_delivery.TASK_IDLE_LIMIT,
        )
        == "2 scheduled runs did not happen, from 2026-11-01T01:30:00-04:00 to 2026-11-01T01:30:00-05:00, and Avibe told nobody. "
        "This one run replaces all of them"
    )

    # Half-hour timezone (Asia/Kolkata, +05:30) with multi-day elapsed (51 h 5 min)
    half_hour = {
        "cron_fire": {
            "first_due": "2026-12-20T06:00:00Z",
            "latest_due": "2026-12-20T06:00:00Z",
            "missed_count": 1,
            "live_due": None,
            "timezone": "Asia/Kolkata",
            "notice": True,
        }
    }
    assert (
        render_agent_missed_line(
            half_hour,
            now=datetime(2026, 12, 22, 9, 5, 0, tzinfo=timezone.utc),
            on_time_limit=harness_delivery.TASK_IDLE_LIMIT,
        )
        == "Scheduled for 2026-12-20T11:30:00+05:30. It did not run then and Avibe told nobody; this run replaces it, 51 h 5 min late"
    )

    # Unknown timezone falls back to UTC (+00:00), exact 3 days -> 72 h
    unknown_tz = {
        "cron_fire": {
            "first_due": "2026-12-20T06:00:00Z",
            "latest_due": "2026-12-20T06:00:00Z",
            "missed_count": 1,
            "live_due": None,
            "timezone": "Mars/Olympus",
            "notice": True,
        }
    }
    assert (
        render_agent_missed_line(
            unknown_tz,
            now=datetime(2026, 12, 23, 6, 0, 0, tzinfo=timezone.utc),
            on_time_limit=harness_delivery.TASK_IDLE_LIMIT,
        )
        == "Scheduled for 2026-12-20T06:00:00+00:00. It did not run then and Avibe told nobody; this run replaces it, 72 h late"
    )


# ---------------------------------------------------------------------------
# 5. Commands: en & zh catalog rendering via helper
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("facts", "lang", "expected"),
    [
        (
            {
                "first_due": "2026-12-23T01:00:00Z",
                "latest_due": "2026-12-23T01:00:00Z",
                "missed_count": 1,
                "live_due": None,
                "timezone": "Asia/Kolkata",
                "notice": True,
            },
            "en",
            "Scheduled for 2026-12-23T06:30:00+05:30, not run then. A missed command is not run later.",
        ),
        (
            {
                "first_due": "2026-12-23T01:00:00Z",
                "latest_due": "2026-12-23T01:00:00Z",
                "missed_count": 1,
                "live_due": None,
                "timezone": "Asia/Shanghai",
                "notice": True,
            },
            "zh",
            "原定 2026-12-23T09:00:00+08:00，当时没有运行。命令不会补跑。",
        ),
        (
            {
                "cron_fire": {
                    "first_due": "2026-03-08T06:30:00Z",
                    "latest_due": "2026-03-08T07:30:00Z",
                    "missed_count": 2,
                    "live_due": None,
                    "timezone": "America/New_York",
                    "notice": True,
                }
            },
            "en",
            "2 scheduled runs from 2026-03-08T01:30:00-05:00 to 2026-03-08T03:30:00-04:00 did not happen. "
            "Missed commands are not run later.",
        ),
        (
            {
                "first_due": "2026-12-23T01:05:00Z",
                "latest_due": "2026-12-23T01:20:00Z",
                "missed_count": 4,
                "live_due": None,
                "timezone": "Unknown/Zone",
                "notice": True,
            },
            "zh",
            "2026-12-23T01:05:00+00:00 到 2026-12-23T01:20:00+00:00 之间，有 4 次到点没有运行。命令不会补跑。",
        ),
    ],
)
def test_command_missed_message_renders_en_and_zh_with_task_timezone(facts, lang, expected):
    """render_command_missed_message formats times in the Task's zone (unknown -> UTC) in both en and zh."""
    assert render_command_missed_message(facts, lang=lang) == expected


def test_command_missed_message_rejects_malformed_facts():
    with pytest.raises(ValueError):
        render_command_missed_message({"first_due": "bad", "latest_due": "bad", "missed_count": 1}, lang="en")
    with pytest.raises(ValueError):
        render_command_missed_message(
            {"first_due": "2026-12-23T01:00:00Z", "latest_due": "2026-12-23T01:00:00Z", "missed_count": 0},
            lang="zh",
        )


# ---------------------------------------------------------------------------
# 6. No notice, old Run without cron_fire, malformed facts, and merged input
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cron_fire",
    [
        # notice absent or false (PR 1 Runs / inside five minutes)
        {
            "first_due": "2026-12-23T01:00:00Z",
            "latest_due": "2026-12-23T01:00:00Z",
            "missed_count": 1,
            "live_due": None,
            "timezone": "UTC",
        },
        {
            "first_due": "2026-12-23T01:00:00Z",
            "latest_due": "2026-12-23T01:00:00Z",
            "missed_count": 1,
            "live_due": None,
            "timezone": "UTC",
            "notice": False,
        },
        {
            "first_due": "2026-12-23T01:00:00Z",
            "latest_due": "2026-12-23T01:00:00Z",
            "missed_count": 1,
            "live_due": None,
            "timezone": "UTC",
            "notice": 1,
        },
        # malformed shapes
        "not-a-dict",
        {"notice": True},
        {"notice": True, "first_due": "2026-12-23", "latest_due": "2026-12-23", "missed_count": 1},
        {"notice": True, "first_due": "2026-12-23T01:00:00", "latest_due": "2026-12-23T01:00:00", "missed_count": 1},
        {"notice": True, "first_due": "bad", "latest_due": "2026-12-23T01:00:00Z", "missed_count": 1},
        {"notice": True, "first_due": "2026-12-23T01:00:00Z", "latest_due": "2026-12-23T01:00:00Z", "missed_count": 0},
        {"notice": True, "first_due": "2026-12-23T01:00:00Z", "latest_due": "2026-12-23T01:00:00Z", "missed_count": True},
        {"notice": True, "first_due": "2026-12-23T01:00:00Z", "latest_due": "2026-12-23T01:05:00Z", "missed_count": 1},
        {"notice": True, "first_due": "2026-12-23T01:05:00Z", "latest_due": "2026-12-23T01:00:00Z", "missed_count": 2},
        {"notice": True, "first_due": "2026-12-23T01:00:00Z", "latest_due": "2026-12-23T01:00:00Z", "missed_count": 2},
        {
            "notice": True,
            "first_due": "2026-12-23T01:00:00Z",
            "latest_due": "2026-12-23T01:00:00Z",
            "missed_count": 1,
            "live_due": "not-a-timestamp",
        },
    ],
)
def test_no_notice_or_malformed_cron_fire_keeps_todays_behaviour_byte_for_byte(engine, set_clock, cron_fire):
    """Absent/false notice and malformed cron_fire never stop dispatch and produce today's exact late line."""
    set_clock(datetime(2026, 12, 23, 2, 10, 0, tzinfo=timezone.utc))
    with engine.begin() as conn:
        _insert_run(conn, "baseline", created_at="2026-12-23T01:55:12Z", facts={})
        _insert_run(conn, "candidate", created_at="2026-12-23T01:55:12Z", facts={"cron_fire": cron_fire})

    with engine.connect() as conn:
        expected = list(harness_delivery.late_facts(conn, ["baseline"]).values())
        actual = list(harness_delivery.late_facts(conn, ["candidate"]).values())

    assert len(expected) == 1 and expected[0].endswith(", 15 minutes late")
    assert actual == expected


def test_old_run_without_cron_fire_and_merged_input_keep_one_line_each_in_order(engine, set_clock):
    """The header associates each fact with its Delivery even when FIFO is not chronological."""
    set_clock(datetime(2026, 12, 23, 3, 0, 0, tzinfo=timezone.utc))
    with engine.begin() as conn:
        # 1st by created_at: old Run without cron_fire (delivered 15 min late)
        _insert_run(conn, "r1-old", created_at="2026-12-23T02:45:00Z", facts={})
        # 2nd by created_at: cron_fire catch-up (one, 119 minutes late)
        _insert_run(
            conn,
            "r2-one",
            created_at="2026-12-23T02:50:00Z",
            facts={
                "cron_fire": {
                    "first_due": "2026-12-23T01:01:00Z",
                    "latest_due": "2026-12-23T01:01:00Z",
                    "missed_count": 1,
                    "live_due": None,
                    "timezone": "UTC",
                    "notice": True,
                }
            },
        )
        # 3rd by created_at: cron_fire absorbing live (on_time_several)
        _insert_run(
            conn,
            "r3-on-time",
            created_at="2026-12-23T02:59:00Z",
            facts={
                "cron_fire": {
                    "first_due": "2026-12-23T01:00:00Z",
                    "latest_due": "2026-12-23T02:00:00Z",
                    "missed_count": 2,
                    "live_due": "2026-12-23T02:59:00Z",
                    "timezone": "Asia/Shanghai",
                    "notice": True,
                }
            },
        )
        # 4th by created_at: cron_fire with notice=False inside 5 minutes -> produces no line
        _insert_run(
            conn,
            "r4-quiet",
            created_at="2026-12-23T02:59:30Z",
            facts={
                "cron_fire": {
                    "first_due": "2026-12-23T02:58:00Z",
                    "latest_due": "2026-12-23T02:58:00Z",
                    "missed_count": 1,
                    "live_due": None,
                    "timezone": "UTC",
                    "notice": False,
                }
            },
        )

    with engine.connect() as conn:
        ids = ["r3-on-time", "r1-old", "r4-quiet", "r2-one"]
        hints = harness_delivery.late_facts(conn, ids)

    assert set(hints) == {"r1-old", "r2-one", "r3-on-time"}
    assert hints["r1-old"].endswith(", 15 minutes late")
    assert hints["r2-one"] == (
        "Scheduled for 2026-12-23T01:01:00+00:00. It did not run then and Avibe told nobody; this run replaces it, 119 minutes late"
    )
    assert hints["r3-on-time"] == (
        "This run is on time. Before it, 2 scheduled runs did not happen, "
        "from 2026-12-23T09:00:00+08:00 to 2026-12-23T10:00:00+08:00. No other run will replace them"
    )
    rendered = AgentInputMetadata(
        harness_source="Task", harness_members=tuple((key, "", hints.get(key, "")) for key in ids),
    ).render("merged body", SimpleNamespace(include_time_info=False))
    header = rendered.splitlines()[0]
    inline = {key: line.removesuffix(".") for key, line in hints.items()}
    assert "; ".join(key + (", " + inline[key] if key in inline else "") for key in ids) in header
    assert all(rendered.count(line) == 1 for line in inline.values())
