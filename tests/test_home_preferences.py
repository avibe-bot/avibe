"""The account's Workbench home preferences: Getting started put off or not needed, and the tips."""

from __future__ import annotations

import pytest

from storage.importer import ensure_sqlite_state
from tests.ui_server_test_helpers import csrf_headers
from vibe.ui_server import app

_BASE = "http://127.0.0.1:5123"
_DEFAULTS = {"setup_later_on": None, "setup_not_needed": [], "tip_hidden_on": None, "tips_enabled": True}


@pytest.fixture()
def isolated_state(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    yield tmp_path


def test_preferences_merge_known_fields_and_keep_the_rest(isolated_state):
    from core.chat_discovery import get_state_meta, set_state_meta
    from core.home_preferences import (
        get_home_preferences,
        preferences_key,
        public_home_preferences,
        set_home_preferences,
    )

    assert public_home_preferences(get_home_preferences("local")) == _DEFAULTS

    set_state_meta(preferences_key("local"), {"tips_enabled": False, "setup_not_needed": ["phone", "nope"], "future": 1})
    stored = set_home_preferences("local", {"setup_later_on": "2026-11-04"})
    assert public_home_preferences(stored) == {
        "setup_later_on": "2026-11-04",
        # An unknown item read back is dropped, a known one kept.
        "setup_not_needed": ["phone"],
        "tip_hidden_on": None,
        "tips_enabled": False,
    }
    assert get_state_meta(preferences_key("local"))["future"] == 1

    # "Not needed" only ever adds: an item one device dismissed survives another device's dismissal.
    stored = set_home_preferences("local", {"setup_not_needed": ["notifications"]})
    assert stored["setup_not_needed"] == ["notifications", "phone"]
    stored = set_home_preferences("local", {"setup_not_needed": []})
    assert stored["setup_not_needed"] == ["notifications", "phone"]

    # A day is cleared with null.
    assert set_home_preferences("local", {"setup_later_on": None})["setup_later_on"] is None


@pytest.mark.parametrize(
    "updates",
    [
        {"setup_later_on": "tomorrow"},
        {"tip_hidden_on": 20261104},
        {"setup_not_needed": "phone"},
        {"setup_not_needed": ["fax"]},
        {"tips_enabled": "no"},
    ],
)
def test_preferences_refuse_malformed_values(isolated_state, updates):
    from core.home_preferences import get_home_preferences, set_home_preferences

    with pytest.raises(ValueError):
        set_home_preferences("local", updates)
    assert get_home_preferences("local")["setup_not_needed"] == []


def test_preferences_are_per_account(isolated_state):
    from core.home_preferences import get_home_preferences, set_home_preferences

    set_home_preferences("remote:alice", {"tips_enabled": False})
    assert get_home_preferences("remote:alice")["tips_enabled"] is False
    assert get_home_preferences("remote:bob")["tips_enabled"] is True
    assert get_home_preferences("local")["tips_enabled"] is True


def test_vibey_hint_views_follow_account_not_candidate_reads(isolated_state, monkeypatch):
    """MH-VIBEY-012: only a visible menu counts; closing is per id and per account."""
    from vibe import ui_server
    from vibe.authorization import AuthorizationContext

    class Candidates:
        def agent_model_candidates(self, backend):
            return {"providers": [{"id": mid} for mid in ("one", "two")], "new_model_ids": ["one", "two"]}

    monkeypatch.setattr(ui_server, "_model_hub_service", Candidates)
    client = app.test_client()
    headers = csrf_headers(client, _BASE)

    def get():
        return client.get("/api/models/agents/vibey/models/candidates", base_url=_BASE).get_json()["candidates"]

    def put(action, ids):
        return client.put("/api/home/preferences", json={f"vibey_hint_{action}": ids}, headers=headers, base_url=_BASE)

    for _ in range(4):
        assert get()["new_model_ids"] == ["one", "two"]
    assert put("viewed", {"one": 3}).status_code == 400
    assert put("viewed", ["one", "one", "two"]).status_code == 200
    assert put("dismissed", ["two"]).status_code == 200
    owner = AuthorizationContext(instance_role="owner", instance_access_source="owner", is_remote=True, subject="owner-1")
    monkeypatch.setattr(ui_server, "_request_authorization_context", lambda: owner)
    assert get()["new_model_ids"] == ["one"]
    for _ in range(2):
        assert get()["new_model_ids"] == ["one"]
        assert put("viewed", ["one"]).status_code == 200
    assert get() == {"providers": [{"id": "one"}, {"id": "two"}], "new_model_ids": []}
    member = AuthorizationContext(instance_role="member", is_remote=True, subject="member-2")
    monkeypatch.setattr(ui_server, "_request_authorization_context", lambda: member)
    assert get()["new_model_ids"] == ["one", "two"]


def test_preferences_api_round_trip_and_csrf(isolated_state):
    client = app.test_client()

    default = client.get("/api/home/preferences", base_url=_BASE)
    assert default.status_code == 200
    assert default.get_json() == {"ok": True, "preferences": _DEFAULTS}

    forbidden = client.put("/api/home/preferences", json={"tips_enabled": False}, base_url=_BASE)
    assert forbidden.status_code == 403

    headers = csrf_headers(client, _BASE)
    updated = client.put(
        "/api/home/preferences",
        json={"tip_hidden_on": "2026-11-04", "setup_not_needed": ["chat_apps"], "ignored": True},
        headers=headers,
        base_url=_BASE,
    )
    assert updated.status_code == 200
    assert updated.get_json()["preferences"] == {**_DEFAULTS, "tip_hidden_on": "2026-11-04", "setup_not_needed": ["chat_apps"]}
    assert client.get("/api/home/preferences", base_url=_BASE).get_json()["preferences"]["setup_not_needed"] == ["chat_apps"]

    for body in ({}, {"ignored": True}, {"tips_enabled": "no"}):
        refused = client.put("/api/home/preferences", json=body, headers=headers, base_url=_BASE)
        assert refused.status_code == 400
