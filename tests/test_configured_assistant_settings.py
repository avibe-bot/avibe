"""The actor/command that passed a trial is the only evidence the settings writer accepts."""

import os
import shlex
import subprocess

import pytest

from tests.helpers.fake_acp_server import fake_acp_server_command
from tests.ui_server_test_helpers import csrf_headers, save_config
from vibe import internal_client
from vibe.ui_assistant_routes import BASE
from vibe.ui_server import app


@pytest.mark.parametrize("has_menu", [True, False])
def test_save_requires_matching_trial_and_removal_preserves_routing_identity(tmp_path, monkeypatch, has_menu):
    from storage.db import get_cached_sqlite_engine
    from storage.models import agents
    from sqlalchemy import select

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    save_config(tmp_path)
    applied = []

    async def reconcile(keys):
        applied.extend(keys)
        return {"status_code": 200, "body": {"ok": True}}

    monkeypatch.setattr(internal_client, "reconcile_agent_backends", reconcile)
    client = app.test_client()
    headers = csrf_headers(client)
    config = {} if has_menu else {"configOptions": [], "legacyModels": False}
    argv = fake_acp_server_command(state_file=tmp_path / "peer.json", config=config)
    cmd = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    evidence = client.post(BASE + "/trial", headers=headers, json={"command": cmd, "message": "say:ok"}).get_json()
    assert evidence["trial_id"] and evidence["offers_models"] is has_menu
    saved = {"name": "First name", "command": cmd, "trial_id": evidence["trial_id"]}
    refused = client.post(BASE, headers=headers, json={**saved, "command": "not-the-tested-command"})
    assert refused.status_code == 409 and applied == []
    assert client.get(BASE).get_json() == {"ok": True, "assistants": []}
    created = client.post(BASE, headers=headers, json=saved)
    assert created.status_code == 200
    row = created.get_json()["assistant"]
    key = row["id"]
    assert row["enabled"] and row["capabilities"]["offers_models"] is has_menu
    state = (tmp_path / "peer.json").read_bytes()
    edited = client.patch(BASE + "/" + key, headers=headers, json={"name": "Renamed", "enabled": False})
    assert edited.get_json()["assistant"] == {**row, "name": "Renamed", "enabled": False}
    assert client.delete(BASE + "/" + key, headers=headers).get_json() == {"ok": True}
    assert client.get(BASE).get_json()["assistants"] == [] and applied == [key, key, key]
    with get_cached_sqlite_engine().connect() as conn:
        agent = conn.execute(select(agents).where(agents.c.id == key)).one()
        assert agent.archived_at and not agent.enabled and agent.backend == key
    assert (tmp_path / "peer.json").read_bytes() == state  # mutations never prompt
