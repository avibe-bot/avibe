"""The trial endpoint may launch a peer only for a backend-settings writer."""

import json
import os
import shlex
import subprocess

import pytest

from tests.helpers.fake_acp_server import fake_acp_server_command
from tests.ui_server_test_helpers import csrf_headers, remote_peer, remote_session_cookie, save_config
from vibe import remote_access
from vibe.ui_assistant_routes import BASE
from vibe.ui_server import app


def _trial(tmp_path):
    state = tmp_path / "trial-state.json"
    argv = fake_acp_server_command(state_file=state, config={"agentCapabilities": {}})
    return {"command": subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv),
            "message": "say:Trial reply"}, state


@pytest.mark.parametrize("role", [None, "viewer", "editor", "member", "owner"])
def test_remote_trial_requires_backend_settings_write(tmp_path, monkeypatch, role):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = save_config(tmp_path)
    client = app.test_client()
    host = "https://alex.avibe.bot"
    payload, state = _trial(tmp_path)
    if role:
        client.set_cookie(remote_access.SESSION_COOKIE_NAME,
                          remote_session_cookie(config, "a@example.test", "sub", role=role,
                                                access_source="owner" if role == "owner" else "email"),
                          domain="alex.avibe.bot")
        headers = csrf_headers(client, base_url=host)
    else:
        headers = {"Origin": host}
    response = client.post(BASE + "/trial", base_url=host, environ_base=remote_peer(), headers=headers, json=payload)
    if role in {"owner", "member", "editor"}:
        assert response.status_code == 200
        result = response.get_json()
        assert result["can_converse"] and result["reply"] == "Trial reply" and result["trial_id"]
        assert json.loads(state.read_text())["next_session_num"] == 2
    else:
        assert response.status_code in {401, 403}
        assert not state.exists()


def test_unbound_setup_trial_stream_requires_csrf_then_runs_one_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    save_config(tmp_path)
    client = app.test_client()
    payload, state = _trial(tmp_path)
    url = BASE + "/trial"
    assert client.post(url, json=payload, headers={"Origin": "http://localhost"}).status_code == 403
    assert not state.exists()
    response = client.post(url, json=payload, headers={**csrf_headers(client), "Accept": "application/x-ndjson"})
    assert response.status_code == 200 and response.headers["content-type"].startswith("application/x-ndjson")
    progress, menu, done = [json.loads(line) for line in response.text.splitlines()]
    assert progress == {"type": "progress", "can_resume": False, "offers_models": None, "sign_in": "unknown"}
    assert menu == {**progress, "offers_models": True}
    result = done["result"]
    assert done["type"] == "done" and result["trial_id"] and result["sign_in"] == "usable"
    assert result["reply"] == "Trial reply" and "command" not in result
    # Pin the literal URL and payload the Settings page uses, not the router's BASE.
    # Only the controller acknowledgement is simulated; the HTTP write and read are real.
    from vibe import internal_client

    applied = []

    async def reconcile(keys):
        applied.extend(keys)
        return {"status_code": 200, "body": {"ok": True, "backends": keys, "states": {keys[0]: "restarted"}}}

    monkeypatch.setattr(internal_client, "reconcile_agent_backends", reconcile)
    collection = "/api/settings/assistants"
    saved = client.post(collection, headers=csrf_headers(client), json={
        "name": "Trial assistant", "command": payload["command"], "trial_id": result["trial_id"],
    })
    assert saved.status_code == 200, saved.text
    assistant = saved.get_json()["assistant"]
    assert assistant["name"] == "Trial assistant" and applied == [assistant["id"]]
    assert client.get(collection).get_json()["assistants"] == [assistant]
    sessions = json.loads(state.read_text())["sessions"]
    assert len(sessions) == 1 and next(iter(sessions.values()))["history"] == [{"prompt": "say:Trial reply", "reply": "Trial reply"}]
