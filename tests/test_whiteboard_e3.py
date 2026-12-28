"""Focused checks for the E3 whiteboard mechanics."""
from __future__ import annotations

import json

from sqlalchemy import create_engine

from storage import session_digest
from storage.models import metadata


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
