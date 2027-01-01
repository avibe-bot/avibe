"""Parity and skip-feed proof for ``GET /api/inbox?counts_only=1``."""

from __future__ import annotations

from pathlib import Path
import pytest

from storage import messages_service
from storage.db import create_sqlite_engine, dispose_cached_sqlite_engines
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions


@pytest.fixture()
def isolated_ui_state(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    yield tmp_path
    dispose_cached_sqlite_engines()


def _seed_ui_session(conn, session_id: str, scope_id: str) -> None:
    now = messages_service._utc_now_iso()
    conn.execute(
        agent_sessions.insert().values(
            id=session_id,
            scope_id=scope_id,
            agent_backend="vibey",
            agent_variant="default",
            session_anchor=f"anchor_{session_id}",
            native_session_id="",
            title=session_id,
            status="active",
            visibility="foreground",
            metadata_json="{}",
            created_at=now,
            updated_at=now,
            last_active_at=now,
        )
    )


def test_inbox_counts_only_skips_feed_listing_and_preserves_unread_parity(
    isolated_ui_state: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``GET /api/inbox?counts_only=1`` skips ``list_inbox_sessions`` while keeping badge/unread parity."""
    from core.bots import BotService
    from storage.projects_service import create_project
    from vibe.ui_server import app

    with BotService() as bots:
        main_bot = bots.ensure_main_bot()

    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            proj_dir = isolated_ui_state / "proj_counts_only"
            proj_dir.mkdir()
            proj = create_project(conn, str(proj_dir), display_name="Counts Only")
            _seed_ui_session(conn, "ses_co", proj["scope_id"])
            messages_service.append(
                conn,
                scope_id=proj["scope_id"],
                session_id="ses_co",
                platform="avibe",
                author="agent",
                message_type="result",
                text="hello from session",
            )
            messages_service.append(
                conn,
                scope_id=None,
                session_id=main_bot.session_id,
                platform="avibe",
                author="agent",
                message_type="result",
                text="hello from bot",
            )
    finally:
        engine.dispose()

    client = app.test_client()
    base_url = "http://127.0.0.1:5123"
    from core.read_attribution import read_stats_snapshot

    previous = read_stats_snapshot()["logical"]["ui_inbox_list"]
    full_resp = client.get("/api/inbox?platform=avibe&limit=1", base_url=base_url)
    assert full_resp.status_code == 200
    full_body = full_resp.get_json()
    assert len(full_body["sessions"]) == 1

    feed_calls = 0
    real_list_inbox_sessions = messages_service.list_inbox_sessions

    def _spy_list_inbox_sessions(*args, **kwargs):
        nonlocal feed_calls
        feed_calls += 1
        return real_list_inbox_sessions(*args, **kwargs)

    monkeypatch.setattr(messages_service, "list_inbox_sessions", _spy_list_inbox_sessions)

    counts_resp = client.get("/api/inbox?platform=avibe&limit=1&counts_only=1", base_url=base_url)
    assert counts_resp.status_code == 200
    counts_body = counts_resp.get_json()
    assert feed_calls == 0
    assert counts_body["sessions"] == []
    assert counts_body["next_cursor"] is None
    for key in (
        "marked_unread",
        "unread_by_session",
        "seen_by_session",
        "at_hand",
        "unread_total",
        "unread_sessions",
        "category_by_session",
        "unread_by_category",
        "first_letters",
        "badge_total",
    ):
        assert counts_body.get(key) == full_body.get(key), key

    # Explicit ``session=`` still returns that session's card even if counts_only=1 is passed.
    targeted_resp = client.get(
        "/api/inbox?platform=avibe&session=ses_co&limit=1&counts_only=1",
        base_url=base_url,
    )
    assert targeted_resp.status_code == 200
    targeted_body = targeted_resp.get_json()
    assert feed_calls == 1
    assert [row["session_id"] for row in targeted_body["sessions"]] == ["ses_co"]
    current = read_stats_snapshot()["logical"]["ui_inbox_list"]
    assert {k: current[k] - previous[k] for k in current} == {"counts_only": 1, "targeted": 1, "feed": 1}
