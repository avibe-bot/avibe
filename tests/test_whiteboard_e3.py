"""Focused checks for the E3 whiteboard mechanics and read-only measurements."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import sqlite3

from sqlalchemy import create_engine

from core.services.digest_question import question, validate
from storage import session_digest
from storage.models import metadata


REPORT = importlib.util.module_from_spec(
    importlib.util.spec_from_file_location("whiteboard_report", "scripts/whiteboard_report.py")
)
assert REPORT.__spec__ and REPORT.__spec__.loader
REPORT.__spec__.loader.exec_module(REPORT)


def test_digest_wrapper_subtracts_attention_and_asks_but_reader_keeps_compatibility():
    text = question(datetime(2026, 12, 20, tzinfo=timezone.utc), None, "English").text
    assert '"attention"' not in text
    assert '"relation": "asks"' not in text
    parsed = validate('{"doing":"still waiting","state":"needs-owner","attention":"soon",'
                      '"refs":[{"relation":"asks","ref":"owner","text":"which way?"}]}')
    assert parsed["attention"] == "soon"
    assert parsed["refs"][0]["relation"] == "asks"


def test_digest_question_hands_in_bounded_open_envelopes():
    now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    text = question(now, None, "English", [
        {"subject": "Choose the release path", "expects": "reply", "when": "blocked",
         "created_at": "2026-12-20T10:00:00Z"},
    ]).text
    assert 'Your open envelopes (rows on the user\'s board; only you can close them):' in text
    assert '"Choose the release path" (reply, blocked, 2h)' in text


def test_enabled_at_is_written_once_and_keeps_unknown_sections(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "state.sqlite"))
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO state_meta(key,value_json,updated_at) VALUES (?,?,?)",
            ("experimental.session-whiteboard", json.dumps({"enabled": False, "future": {"x": 1}}), "now"),
        )
        first = session_digest.update_settings(conn, {"enabled": True})
        second = session_digest.update_settings(conn, {"enabled": True})
    engine.dispose()
    assert first["enabled_at"] == second["enabled_at"]
    assert first["future"] == {"x": 1}


def test_whiteboard_report_arithmetic_has_after_baseline_and_shares(tmp_path):
    path = tmp_path / "vibe.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE state_meta(key TEXT PRIMARY KEY, value_json TEXT);
        CREATE TABLE cache_requests(session_id TEXT, started_at TEXT, at TEXT,
            cache_read_tokens INTEGER, fresh_input_tokens INTEGER, input_tokens INTEGER);
        CREATE TABLE messages(id TEXT PRIMARY KEY, session_id TEXT, created_at TEXT,
            metadata_json TEXT, content_json TEXT);
        CREATE TABLE session_envelopes(message_id TEXT PRIMARY KEY, session_id TEXT, subject TEXT,
            subject_key TEXT, expects TEXT, when_ TEXT, created_at TEXT, closed_at TEXT,
            closed_by TEXT, closed_by_message_id TEXT);
        CREATE TABLE session_digest_runs(id TEXT PRIMARY KEY, session_id TEXT, started_at TEXT,
            finished_at TEXT, outcome TEXT, model TEXT, fresh_tokens INTEGER, cache_read_tokens INTEGER,
            cache_write_tokens INTEGER, output_tokens INTEGER, seconds REAL, open_rows_handed_in INTEGER);
    """)
    conn.execute("INSERT INTO state_meta VALUES (?,?)", (
        "experimental.session-whiteboard", json.dumps({"enabled": True, "enabled_at": "2026-12-10T00:00:00Z"}),
    ))
    conn.executemany("INSERT INTO cache_requests VALUES (?,?,?,?,?,?)", [
        ("before", "2026-12-08T00:00:00Z", "2026-12-08T00:00:00Z", 0, 100, 100),
        ("after", "2026-12-12T00:00:00Z", "2026-12-12T00:00:00Z", 100, 20, 120),
    ])
    conn.execute("INSERT INTO messages VALUES (?,?,?,?,?)", (
        "m1", "after", "2026-12-12T01:00:00Z", "{}",
        json.dumps({"envelope": {"subject": "A long enough decision", "closes_matched": False}}),
    ))
    conn.execute("INSERT INTO session_envelopes VALUES (?,?,?,?,?,?,?,?,?,?)", (
        "m1", "after", "A long enough decision", "a long enough decision", "reply", "today",
        "2026-12-12T01:00:00Z", None, None, None,
    ))
    conn.execute("INSERT INTO session_digest_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
        "r1", "after", "2026-12-12T02:00:00Z", "2026-12-12T02:00:03Z", "ready", "m",
        20, 100, 3, 4, 3.0, 1,
    ))
    conn.commit()
    report = REPORT.report_window(conn, datetime(2026, 12, 12).date(), datetime(2026, 12, 12).date(),
                                 "2026-12-10T00:00:00Z")
    baseline = REPORT.report_window(conn, datetime(2026, 12, 3).date(), datetime(2026, 12, 9).date(), "baseline")
    conn.close()
    assert report["envelopes"]["count"] == 1
    assert report["envelopes"]["closes_matched_false"] == 1
    assert report["digest_runs"]["runs"] == 1
    assert report["prompt"]["cached_tokens"] > 0
    assert baseline["prompt"]["requests"] == 1
    assert abs(sum(report["share"].values()) - 1.0) < 1e-9
