"""Every surface offers one Direct menu: the Web pickers, `vibe agent models` and the IM routing form.

A removed model leaves all of them at once and comes back only when restored; the restore
list is the rows the backend offers now that the menu hides. Through the real store and HTTP routes; only the
backend's catalog (the supply) and the OpenCode server are fixtures.
"""

import asyncio
from types import SimpleNamespace

import pytest

from core.modals import BackendRouteMenu
from vibe import api, backend_model_catalog

CODEX = {
    "ok": True,
    "backend": "codex",
    "models": ["gpt-6.2-sol", "gpt-5.5"],
    "model_labels": {"gpt-6.2-sol": "GPT-6.2-Sol"},
    "reasoning_options": {"": [{"value": "high", "label": "High"}], "gpt-6.2-sol": [], "gpt-5.5": []},
}


@pytest.fixture
def owner(tmp_path, monkeypatch):
    from config.v2_config import V2Config
    from tests.ui_server_test_helpers import csrf_headers
    from vibe.ui_server import app

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    V2Config.default().save()
    monkeypatch.setattr(backend_model_catalog, "backend_model_snapshot", lambda backend, **_: dict(CODEX))
    client = app.test_client()
    return client, csrf_headers(client)


def _im_menu(handler_loader, backend: str, hub_agent=None) -> list[str]:
    from core.handlers.settings_handler import SettingsHandler

    handler = SettingsHandler.__new__(SettingsHandler)

    async def read_agent_sources(_backend):
        return hub_agent or {"mode": "direct"}

    handler.controller = SimpleNamespace(
        get_cwd=lambda context: "/tmp",
        model_hub_service=SimpleNamespace(read_agent_sources=read_agent_sources),
    )
    menu = BackendRouteMenu(backend)
    asyncio.run(handler_loader(handler, None, menu, None, set()))
    return [option.value for option in menu.models]


def test_telegram_topic_claude_effort_reads_the_native_profile_off_asgi(owner, tmp_path, monkeypatch):
    # TELEGRAM-TOPIC-001: unlike a bare settings write this path normalizes a model-specific effort.
    from config.v2_config import V2Config
    from core.handlers import direct_inventory_identity as identity
    from core.handlers.direct_model_menu import PickerModel, publish_inventory
    from core.vibe_agents import VibeAgentStore

    client, headers = owner
    config = V2Config.load()
    config.agents.claude.enabled = True
    config.model_hub.agents["claude"].mode = "direct"
    config.save()
    store = VibeAgentStore()
    try:
        store.create(name="reviewer", backend="claude")
    finally:
        store.close()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture")
    key = identity.inventory_identity("claude", config)
    assert key
    publish_inventory("claude", key, [PickerModel("custom", reasoning_efforts=("high",))])
    # Check the caller of the synchronous wait, not only the worker doing the file read.
    scope = identity.inventory_scope
    on_loop = []

    def observe(*args, **kwargs):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop.append(False)
        else:
            on_loop.append(True)
        return scope(*args, **kwargs)

    monkeypatch.setattr(identity, "inventory_scope", observe)
    response = client.post("/api/settings/thread", headers=headers, json={
        "platform": "telegram", "channel_id": "-1001", "thread_id": "42",
        "settings": {"routing": {"agent_name": "reviewer", "model": "custom", "reasoning_effort": "low"}},
    })
    assert response.status_code == 200, response.text
    assert response.get_json()["settings"]["routing"].get("reasoning_effort") is None
    assert on_loop == [False]


def test_removed_model_leaves_every_surface_until_restored(owner, monkeypatch):
    from core.handlers.settings_handler import SettingsHandler

    client, headers = owner
    monkeypatch.setattr(api, "codex_agents", lambda cwd: {"ok": True, "agents": []})
    url = "/api/backend/codex/models/visibility"

    def surfaces():
        return {
            "web": client.get("/api/codex/models").get_json()["models"],
            "cli": [row["value"] for row in api.route_menu_options("codex")["models"]],
            "im": _im_menu(SettingsHandler._load_codex_route_menu, "codex"),
            "restore": [row["id"] for row in client.get(url).get_json()["removed"]],
        }

    everywhere = ["gpt-6.2-sol", "gpt-5.5"]
    assert surfaces() == {"web": everywhere, "cli": everywhere, "im": everywhere, "restore": []}
    assert client.get("/api/backend/vibey/models/visibility").status_code == 400

    assert client.put(url, json={"model_id": "gpt-6.2-sol", "removed": True}, headers=headers).status_code == 200
    assert surfaces() == {"web": ["gpt-5.5"], "cli": ["gpt-5.5"], "im": ["gpt-5.5"], "restore": ["gpt-6.2-sol"]}
    assert client.get(url).get_json() == {
        "ok": True,
        "models": [{"id": "gpt-5.5", "label": "gpt-5.5"}],
        "removed": [{"id": "gpt-6.2-sol", "label": "GPT-6.2-Sol"}],
        "catalog_refresh_pending": False,
    }
    # A Session or Agent already on the removed model keeps it: checks of a stored choice still find it.
    from vibe import cli

    assert cli._catalog_mismatches("codex", "gpt-6.2-sol", None) == ([], False)
    assert cli._menu_entry(api.route_menu_options("codex"), "gpt-6.2-sol") is not None
    assert "gpt-6.2-sol" not in client.get("/api/codex/models").get_json()["model_labels"]

    assert client.put(url, json={"model_id": "gpt-6.2-sol", "removed": False}, headers=headers).status_code == 200
    assert surfaces() == {"web": everywhere, "cli": everywhere, "im": everywhere, "restore": []}


def test_surfaces_follow_the_accounts_inventory_and_keep_removals(owner, monkeypatch):
    """A model the backend lists for this account appears without a release; removing it keeps it gone."""
    from config import paths
    from core.handlers import direct_inventory_identity
    from core.handlers.direct_model_menu import PickerModel, publish_inventory
    from core.handlers.settings_handler import SettingsHandler

    client, headers = owner
    monkeypatch.setattr(api, "codex_agents", lambda cwd: {"ok": True, "agents": []})
    account = {"id": None}
    monkeypatch.setattr(
        direct_inventory_identity, "inventory_scope",
        lambda backend, config, cwd=None: account["id"] and direct_inventory_identity.NativeScope(account["id"], "", "native"),
    )
    db = paths.get_sqlite_state_path()
    publish_inventory(
        "codex",
        "account-a",
        [PickerModel("gpt-7-sol", "GPT-7-Sol", reasoning_efforts=("low", "high")), PickerModel("gpt-6.2-sol")],
        db_path=db,
    )
    url = "/api/backend/codex/models/visibility"

    def menus():
        return (
            client.get("/api/codex/models").get_json()["models"],
            [row["value"] for row in api.route_menu_options("codex")["models"]],
            _im_menu(SettingsHandler._load_codex_route_menu, "codex"),
        )

    # Unproven account: the public catalog, never another account's answer.
    assert menus() == (["gpt-6.2-sol", "gpt-5.5"],) * 3
    account["id"] = "account-a"
    assert menus() == (["gpt-7-sol", "gpt-6.2-sol"],) * 3
    web = client.get("/api/codex/models").get_json()
    assert web["model_labels"]["gpt-7-sol"] == "GPT-7-Sol"
    assert [entry["value"] for entry in web["reasoning_options"]["gpt-7-sol"]] == ["__default__", "low", "high"]

    assert client.put(url, json={"model_id": "gpt-7-sol", "removed": True}, headers=headers).status_code == 200
    publish_inventory("codex", "account-a", [PickerModel("gpt-7-sol"), PickerModel("gpt-6.2-sol")], db_path=db)
    assert menus() == (["gpt-6.2-sol"],) * 3
    assert client.get(url).get_json()["removed"] == [{"id": "gpt-7-sol", "label": "gpt-7-sol"}]


def test_codex_direct_restore_list_reads_the_unfiltered_catalog(tmp_path, monkeypatch):
    """With Codex Direct, the catalog snapshot already applies removals for its own callers; the restore list
    and stored-choice checks must still find the removed row (they read the catalog, not a filtered menu)."""
    from config.v2_config import V2Config
    from core.handlers.direct_model_menu import set_removed

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = V2Config.default()
    config.model_hub.agents["codex"].mode = "direct"
    config.save()
    shown = api.codex_models(schedule_refresh=False)
    model = shown["models"][0]
    set_removed("codex", model, True)

    assert model not in api.codex_models(schedule_refresh=False)["models"]
    hidden = api.direct_model_menu("codex", schedule_refresh=False, removed=True)
    assert hidden["models"] == [model]
    # The restore list names it as the menu did: the catalog's display name.
    assert hidden["model_labels"][model] == shown["model_labels"][model]
    assert [entry["value"] for entry in api.removed_menu_entries("codex")] == [model]


def test_im_form_reads_the_hub_menu_for_a_hub_backend(monkeypatch):
    """Before, the IM form offered Claude and Codex their Direct catalog even on the gateway."""
    from core.handlers.settings_handler import SettingsHandler

    def direct_read(*_args, **_kwargs):
        raise AssertionError("a Hub backend's form read its Direct catalog")

    monkeypatch.setattr(api, "codex_models", direct_read)
    monkeypatch.setattr(api, "codex_agents", lambda cwd: {"ok": True, "agents": []})
    hub = {
        "mode": "hub",
        "catalog_models": [
            {"id": "gpt-6.2-astra", "routeable": True, "reasoning_efforts": ["high", "xhigh"], "effort_menu": {"omitted": ["xhigh"]}},
            {"id": "default", "routeable": False},
        ],
    }
    assert _im_menu(SettingsHandler._load_codex_route_menu, "codex", hub) == ["gpt-6.2-astra"]


def test_opencode_menu_and_restore_list_split_on_the_picker_key(owner, monkeypatch):
    """Settings reads OpenCode from its cached options (never starting it); the menu drops `provider/id`."""
    import os
    import time

    client, headers = owner

    async def no_live_read(*_args, **_kwargs):
        raise AssertionError("opening Settings read OpenCode live")

    url = "/api/backend/opencode/models/visibility"
    with monkeypatch.context() as patched:
        patched.setattr(api, "opencode_options_async", no_live_read)
        assert client.get(url).get_json() == {"ok": True, "models": None, "removed": []}

    from config.v2_config import V2Config

    config = V2Config.load()
    config.model_hub.agents["opencode"].mode = "direct"
    config.save()
    data = {
        "models": {
            "providers": [
                {"id": "openai", "models": {"gpt-6.2-sol": {}, "gpt-5.5": {}}},
                {"id": "relay", "models": [{"id": "gpt-6.2-sol"}]},
            ]
        },
        "reasoning_options": {"openai/gpt-6.2-sol": [], "openai/gpt-5.5": [], "relay/gpt-6.2-sol": []},
    }
    monkeypatch.setitem(
        api._OPENCODE_OPTIONS_CACHE,
        os.path.expanduser("~"),
        {"data": data, "updated_at": time.monotonic(), "model_hub_projection": "{}", "mode": "direct"},
    )
    assert client.put(url, json={"model_id": "openai/gpt-6.2-sol", "removed": True}, headers=headers).status_code == 200

    def ids(rows):
        return [row["id"] for row in rows]

    answer = client.get(url).get_json()
    assert ids(answer["models"]) == ["openai/gpt-5.5", "relay/gpt-6.2-sol"]
    assert ids(answer["removed"]) == ["openai/gpt-6.2-sol"]
    picker = client.post("/api/opencode/options", json={"cwd": "~"}, headers=headers).get_json()
    assert picker["cached"] is True
    assert api.opencode_menu_values(picker["data"]) == ["openai/gpt-5.5", "relay/gpt-6.2-sol"]
    assert set(picker["data"]["reasoning_options"]) == {"openai/gpt-5.5", "relay/gpt-6.2-sol"}
    # An Agent on the removed row stays valid, whichever working directory's options were read.
    from vibe import cli

    with monkeypatch.context() as patched:
        other = {"/tmp/other-cwd": api._OPENCODE_OPTIONS_CACHE[os.path.expanduser("~")]}
        patched.setattr(api, "_OPENCODE_OPTIONS_CACHE", other)
        stored = cli._agent_models_current(
            SimpleNamespace(model="openai/gpt-6.2-sol", reasoning_effort=None),
            {"backend": "opencode", "models": [{"value": "openai/gpt-5.5", "reasoning_efforts": []}]},
        )
    assert stored["model_known"] is True and stored["valid"] is True
    # The cache keeps the full live list, so restoring needs no new read.
    assert api.opencode_menu_values(api._OPENCODE_OPTIONS_CACHE[os.path.expanduser("~")]["data"]) == [
        "openai/gpt-6.2-sol",
        "openai/gpt-5.5",
        "relay/gpt-6.2-sol",
    ]
