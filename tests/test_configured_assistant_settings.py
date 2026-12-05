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
    receipts = iter(("restarted", "disabled", "absent"))

    async def reconcile(keys):
        applied.extend(keys)
        return {"status_code": 200, "body": {"ok": True, "backends": keys, "states": {keys[0]: next(receipts)}}}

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
    assert refused.status_code == 409 and refused.get_json()["error"] == "trial_expired" and applied == []
    assert client.get(BASE).get_json() == {"ok": True, "assistants": []}
    invalid = client.post(BASE, headers=headers, json={**saved, "name": "  "})
    assert invalid.status_code == 400 and applied == []  # a rolled-back attempt is not a save
    created = client.post(BASE, headers=headers, json=saved)
    assert created.status_code == 200
    row = created.get_json()["assistant"]
    replay = client.post(BASE, headers=headers, json=saved)
    assert replay.status_code == 409 and replay.get_json()["error"] == "trial_expired"
    assert client.get(BASE).get_json()["assistants"] == [row] and applied == [row["id"]]
    key = row["id"]
    assert row["enabled"] and row["capabilities"]["offers_models"] is has_menu
    from vibe.api import agent_model_options, remove_vibe_agent, update_vibe_agent

    refusal = remove_vibe_agent(key)
    assert refusal["code"] == "assistant_settings_required" and not refusal["ok"]
    assert update_vibe_agent(key, {"enabled": False}) == refusal
    assert update_vibe_agent(key, {"name": "another-name"}) == refusal
    catalog_path = f"/api/models/agents/{key}/models"
    picker = client.get(catalog_path).get_json()["agent"]
    assert (picker["mode"], picker["source"]) == ("direct", "assistant_trial")
    assert [item["id"] for item in picker["catalog_models"]] == (["model-alpha", "model-beta"] if has_menu else [])
    if has_menu:
        assert picker["catalog_models"][0] == {"id": "model-alpha", "display_name": "Model Alpha", "routeable": True,
                                              "reasoning_efforts": ["low", "medium", "high"]}
    menu = agent_model_options(key)
    assert menu["ok"] and menu["source"] == "assistant_trial"
    assert bool(menu["models"]) is has_menu
    assert all("command" not in model for model in menu["models"])
    state = (tmp_path / "peer.json").read_bytes()
    from core.vibe_agents import VibeAgentStore, instance_owner_context

    store = VibeAgentStore()
    try:
        store.set_default_agent_name(key, user_context=instance_owner_context())
    finally:
        store.close()
    edited = client.patch(BASE + "/" + key, headers=headers, json={"name": "Renamed", "enabled": False})
    assert edited.get_json()["assistant"] == {**row, "name": "Renamed", "enabled": False}
    for path in ("/api/agents?include_disabled=true", f"/api/agents/{key}"):
        catalog = client.get(path)
        assert catalog.status_code == 200 and catalog.get_json()["default_agent_name"] == key
    assert agent_model_options(key)["error"] == "assistant_not_found"
    assert client.get(catalog_path).status_code == 404
    assert client.delete(BASE + "/" + key, headers=headers).get_json() == {"ok": True}
    assert client.get(BASE).get_json()["assistants"] == [] and applied == [key, key, key]
    with get_cached_sqlite_engine().connect() as conn:
        agent = conn.execute(select(agents).where(agents.c.id == key)).one()
        assert agent.archived_at and not agent.enabled and agent.backend == key
    assert (tmp_path / "peer.json").read_bytes() == state  # mutations never prompt


@pytest.mark.parametrize(("receipt", "status", "error"), [
    (None, 503, "backend_ipc_unavailable"),
    ({"status_code": 503, "body": {"ok": False, "error": "backend_runtime_unavailable"}}, 503, "backend_runtime_unavailable"),
    ({"status_code": 502, "body": {"ok": False, "error": "backend_reconcile_unacknowledged"}}, 502, "backend_reconcile_unacknowledged"),
    ({"status_code": 200, "body": {"ok": True}}, 502, "backend_reconcile_unacknowledged"),
])
def test_delete_without_retirement_receipt_reports_persisted_once(tmp_path, monkeypatch, receipt, status, error):
    from storage import configured_assistants as registry
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    save_config(tmp_path)
    ensure_sqlite_state()
    with get_cached_sqlite_engine().begin() as conn:
        key = registry.create(conn, name="Retire me", verified=registry.CheckedCommand("private-test-command", False, []))
    requests = []

    async def reconcile(keys):
        requests.append(keys)
        if receipt is None:
            raise internal_client.InternalServerUnavailable("unreachable")
        return receipt

    monkeypatch.setattr(internal_client, "reconcile_agent_backends", reconcile)
    client = app.test_client()
    result = client.delete(BASE + "/" + key, headers=csrf_headers(client))
    assert result.status_code == status
    assert result.get_json() == {"ok": False, "persisted": True, "id": key, "error": error}
    assert client.get(BASE).get_json()["assistants"] == []
    assert requests == [[key]]
