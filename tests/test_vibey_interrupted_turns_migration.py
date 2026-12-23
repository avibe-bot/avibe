"""Query-plan, parity, and additive no-copy migration proofs for ix_session_turns_vibey_interrupted (0114)."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3

from alembic import command
import pytest

from modules.agents.vibey.agent import VibeyAgent
from storage import migrations
from storage.db import create_sqlite_engine, dispose_cached_sqlite_engines
from storage.migration_policy import classify_migration

pytestmark = pytest.mark.no_sqlite_template

PARENT_REVISION = "20261213_0113"
INDEX_REVISION = "20261213_0114"
INDEX_NAME = "ix_session_turns_vibey_interrupted"
INDEX_COLUMNS = ["terminal_outcome", "backend", "state", "session_id"]
MIGRATION_FILE = (
    Path(__file__).resolve().parents[1]
    / "storage"
    / "alembic"
    / "versions"
    / "20261213_0114_vibey_interrupted_turns_index.py"
)


def _tool_call_content(call_id: str) -> str:
    return json.dumps(
        {
            "model": {
                "version": 1,
                "message": {
                    "role": "assistant",
                    "content": [{"type": "tool_call", "id": call_id, "name": "bash", "arguments": {}}],
                },
            }
        }
    )


def _plain_content(text: str) -> str:
    return json.dumps(
        {
            "model": {
                "version": 1,
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": text}],
                },
            }
        }
    )


def _seed_interrupted_turns_fixture(db_path: Path) -> None:
    now = "2026-12-13T00:00:00Z"
    sessions = [
        "ses-failed-open",
        "ses-canceled-open",
        "ses-failed-settled",
        "ses-completed-open",
        "ses-nonvibey-failed",
        "ses-failed-null-seq",
    ]
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        for sid in sessions:
            conn.execute(
                "INSERT INTO agent_sessions (id, agent_backend, agent_variant, session_anchor, "
                "native_session_id, status, metadata_json, created_at, updated_at, last_active_at, "
                "title, agent_name) VALUES (?, 'vibey', 'default', ?, '', 'active', '{}', ?, ?, ?, ?, 'vibey')",
                (sid, sid, now, now, now, sid),
            )
        conn.executemany(
            "INSERT INTO session_turns (id, session_id, initial_delivery_id, state, backend, "
            "start_attempt_id, start_receipt_outcome, dispatch_text, dispatch_sha256, "
            "terminal_outcome, terminal_at, created_at, updated_at, started_at) "
            "VALUES (?, ?, ?, 'terminal', ?, ?, 'accepted', 'hi', 'sha', ?, ?, ?, ?, ?)",
            [
                ("turn-f-open", "ses-failed-open", "del-1", "vibey", "att-1", "failed", now, now, now, now),
                ("turn-c-open", "ses-canceled-open", "del-2", "vibey", "att-2", "canceled", now, now, now, now),
                ("turn-f-settled", "ses-failed-settled", "del-3", "vibey", "att-3", "failed", now, now, now, now),
                ("turn-completed", "ses-completed-open", "del-4", "vibey", "att-4", "completed", now, now, now, now),
                ("turn-codex", "ses-nonvibey-failed", "del-5", "codex", "att-5", "failed", now, now, now, now),
                ("turn-null-seq", "ses-failed-null-seq", "del-6", "vibey", "att-6", "failed", now, now, now, now),
            ],
        )
        conn.executemany(
            "INSERT INTO messages (id, session_id, platform, author, type, content_text, content_json, "
            "metadata_json, created_at, updated_at, context_seq) VALUES (?, ?, 'avibe', 'agent', ?, '', ?, '{}', ?, ?, ?)",
            [
                # Failed session: earlier settled response (seq 1) + later open tool_call (seq 3) + trailing NULL seq
                ("m-fo-1", "ses-failed-open", "output", _plain_content("earlier"), now, now, 1),
                ("m-fo-2", "ses-failed-open", "output", _tool_call_content("call-fo"), now, now, 3),
                ("m-fo-null", "ses-failed-open", "output", _plain_content("no-seq"), now, now, None),
                # Canceled session: open tool_call at latest response (seq 2)
                ("m-co-1", "ses-canceled-open", "assistant", _tool_call_content("call-co"), now, now, 2),
                # Failed session whose tool_call has a matching tool_result after it -> settled
                ("m-fs-1", "ses-failed-settled", "output", _tool_call_content("call-fs"), now, now, 1),
                # Completed turn (not failed/canceled) -> excluded even with open tool_call
                ("m-comp-1", "ses-completed-open", "output", _tool_call_content("call-comp"), now, now, 1),
                # Non-vibey failed turn -> excluded
                ("m-nv-1", "ses-nonvibey-failed", "output", _tool_call_content("call-nv"), now, now, 1),
                # Failed session with only NULL context_seq messages -> excluded
                ("m-ns-1", "ses-failed-null-seq", "output", _tool_call_content("call-ns"), now, now, None),
            ],
        )
        conn.execute(
            "INSERT INTO agent_events (id, session_id, platform, event_type, visibility, content_json, "
            "metadata_json, created_at, updated_at, context_seq) "
            "VALUES ('ev-fs-res', 'ses-failed-settled', 'avibe', 'tool_result', 'trace', '{}', '{}', ?, ?, 2)",
            (now, now),
        )


def test_migration_is_mechanically_additive_and_no_copy_on_epoch_four(tmp_path: Path) -> None:
    classification = classify_migration(MIGRATION_FILE)
    assert classification.declared == "additive"
    assert classification.permitted == "additive", classification.reason

    db_path = tmp_path / "state" / "vibe.sqlite"
    migrations.run_migrations(db_path, revision=PARENT_REVISION)
    dispose_cached_sqlite_engines(db_path)

    decision = migrations.preflight_database(db_path, revision=INDEX_REVISION)
    assert decision.backup_omitted is True
    assert decision.compatibility_epoch == 4

    migrations.run_migrations(db_path, revision=INDEX_REVISION)
    assert not (db_path.parent / "backups").exists()
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [(INDEX_REVISION,)]
        assert conn.execute("SELECT value_json FROM state_meta WHERE key = 'compatibility_epoch'").fetchone() == ("4",)


def test_upgrade_downgrade_reupgrade_preserves_data_and_index(tmp_path: Path) -> None:
    db_path = tmp_path / "roundtrip.sqlite"
    migrations.run_migrations(db_path, revision=INDEX_REVISION)
    _seed_interrupted_turns_fixture(db_path)
    cfg = migrations.alembic_config(db_path)

    def _index_columns(conn: sqlite3.Connection) -> list[str]:
        return [row[2] for row in conn.execute(f"PRAGMA index_info({INDEX_NAME})")]

    for target_rev, present in [(PARENT_REVISION, False), (INDEX_REVISION, True)]:
        (command.upgrade if present else command.downgrade)(cfg, target_rev)
        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("SELECT count(*) FROM session_turns").fetchone() == (6,)
            assert _index_columns(conn) == (INDEX_COLUMNS if present else [])


def test_unsettled_interrupted_query_parity_and_covering_plan(tmp_path: Path) -> None:
    db_path = tmp_path / "parity.sqlite"
    migrations.run_migrations(db_path, revision=PARENT_REVISION)
    _seed_interrupted_turns_fixture(db_path)

    probe = object.__new__(VibeyAgent)
    stmt = probe._unsettled_interrupted_sessions_query()

    def _run_query() -> set[str]:
        engine = create_sqlite_engine(db_path)
        try:
            with engine.connect() as conn:
                return set(conn.execute(stmt).scalars())
        finally:
            engine.dispose()

    before = _run_query()
    assert before == {"ses-failed-open", "ses-canceled-open"}

    dispose_cached_sqlite_engines(db_path)
    migrations.run_migrations(db_path, revision=INDEX_REVISION)
    dispose_cached_sqlite_engines(db_path)

    after = _run_query()
    assert after == before

    with closing(sqlite3.connect(db_path)) as conn:
        plan = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {stmt}")]
    assert sum(f"SEARCH session_turns USING COVERING INDEX {INDEX_NAME}" in line for line in plan) == 2, plan
    assert not any("SCAN session_turns" in line for line in plan), plan
    assert not any("SCAN messages" in line for line in plan), plan
    assert sum("SEARCH messages" in line for line in plan) == 1, plan

    with closing(sqlite3.connect(db_path)) as conn:
        for analyzed in (False, True):
            if analyzed:
                conn.execute("ANALYZE")
            # A durable result settles only one of two calls.
            pair = json.loads(_tool_call_content("call-fs"))
            pair["model"]["message"]["content"].append({"type": "tool_call", "id": "second"})
            conn.execute("UPDATE messages SET content_json=? WHERE id='m-fs-1'", (json.dumps(pair),))
            assert {row[0] for row in conn.execute(str(stmt))} == before | {"ses-failed-settled"}
            conn.execute("UPDATE messages SET content_json=? WHERE id='m-fs-1'", (_tool_call_content("call-fs"),))
            # An earlier open call must not win over a newer final. Conversely,
            # do not assume that only an assistant row can contain a call.
            for message_type in ("result", "error"):
                for raw, open_call in (
                    (_plain_content("mentions tool_call"), False),
                    ('{"model": "tool_call"', False),
                    ("", False),
                    (_tool_call_content("escaped").replace("tool_call", r"tool_\u0063all"), True),
                ):
                    conn.execute(
                        "INSERT INTO messages (id, session_id, platform, author, type, content_text, content_json, "
                        "metadata_json, created_at, updated_at, context_seq) VALUES "
                        "('later', 'ses-canceled-open', 'avibe', 'agent', ?, '', ?, '{}', 'now', 'now', 4)",
                        (message_type, raw),
                    )
                    assert {row[0] for row in conn.execute(str(stmt))} == (
                        before if open_call else {"ses-failed-open"}
                    )
                    conn.execute("DELETE FROM messages WHERE id = 'later'")
