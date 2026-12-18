"""Model Hub discovery through the parsed CLI and the controller client's RPC boundary."""

from __future__ import annotations

import json
import shlex
import sys
from types import SimpleNamespace

import pytest

from core.vibe_agents import VibeAgentAccessError
from vibe import api, cli, model_hub_client


def _run(monkeypatch, capsys, *argv, code=0):
    monkeypatch.setattr(sys, "argv", ["vibe", *argv])
    with pytest.raises(SystemExit) as result:
        cli.main()
    out, err = capsys.readouterr()
    assert result.value.code == code, (out, err)
    assert not (out if code else err)
    assert "private-marker" not in out + err
    result = json.loads(err if code else out)
    assert result["schema_version"] == 1 and result["ok"] is (code == 0)
    if code:
        assert result["kind"] == "error"
        assert result["help_command"] == "vibe models list --help"
    return result


def test_chat_default_reads_the_same_live_menu_as_agent_models(monkeypatch, capsys):
    def rpc(operation, payload):
        assert (operation, payload) == ("get_agent_sources", {"backend": "vibey"})
        return {"mode": "hub", "catalog_models": [
            {"id": "one", "routeable": True, "reasoning_efforts": ["high"], "fast_mode": True},
            {"id": "hidden", "routeable": False},
        ]}

    monkeypatch.setattr(model_hub_client, "_rpc_sync", rpc)
    listed = _run(monkeypatch, capsys, "models", "list", "--json")
    assert listed == _run(monkeypatch, capsys, "agent", "models", "--backend", "vibey")
    assert listed["kind"] == "agent_models" and listed["live"]
    assert listed["models"] == [{"value": "one", "label": "one", "reasoning_efforts": ["high"], "fast": "offered"}]


def test_chat_unavailability_does_not_echo_provider_diagnostics(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_remote_hub_agent_reader", lambda: None)
    monkeypatch.setattr(api, "agent_model_options", lambda *a, **kw: {"ok": False, "error": "private-marker"})
    error = _run(monkeypatch, capsys, "models", "list", code=1)
    assert error["code"] == "agent_models_unavailable" and error["details"] == {"backend": "vibey"}


def test_named_agent_checks_access_and_preserves_the_target_across_pages(monkeypatch, capsys):
    def require(name):
        if name != "my-agent":
            raise VibeAgentAccessError("forbidden")
        return SimpleNamespace(name=name, backend="codex", model="one", reasoning_effort="high")

    monkeypatch.setattr(cli, "_agent_store", lambda *, read_only: SimpleNamespace(require_accessible=require))
    monkeypatch.setattr(model_hub_client, "_rpc_sync", lambda *_: {"mode": "hub", "catalog_models": [
        {"id": key, "routeable": True, "reasoning_efforts": ["high"]} for key in ("one", "two")
    ]})
    first = _run(monkeypatch, capsys, "models", "list", "--type", "chat", "--agent", "my-agent", "--limit", "1")
    assert (first["agent"], first["backend"]) == ("my-agent", "codex")
    second = _run(monkeypatch, capsys, *shlex.split(first["pagination"]["next_command"])[1:])
    assert second["models"][0]["value"] == "two"
    assert second["current"]["model"] == "one" and second["current"]["valid"]
    denied = _run(monkeypatch, capsys, "models", "list", "--agent", "denied", code=1)
    assert denied["code"] == "agent_access_forbidden"


def test_chat_backend_filters_and_continuation_use_the_models_namespace(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_remote_hub_agent_reader", lambda: None)

    def direct(backend, *, provider):
        assert (backend, provider) == ("opencode", "local")
        return {"ok": True, "providers": [{"id": "local"}], "models": [
            {"value": "local/other", "provider": "local"}, {"value": "local/chat", "provider": "local"},
        ]}

    monkeypatch.setattr(api, "agent_model_options", direct)
    argv = ["models", "list", "--backend", "opencode", "--provider", "local", "--model", "local/chat"]
    first = _run(monkeypatch, capsys, *argv, "--limit", "1")
    assert first["providers"] == [{"id": "local"}] and not first["models"]
    assert shlex.split(first["pagination"]["next_command"]) == ["vibe", *argv, "--page", "2", "--limit", "1"]
    second = _run(monkeypatch, capsys, *argv, "--page", "2", "--limit", "1")
    assert second["models"] == [{"value": "local/chat", "provider": "local"}]
    assert not second["pagination"]["has_more"]


@pytest.fixture
def image_tool(monkeypatch):
    tool = {
        "name": "image_generate", "enabled": True,
        "default_model": {"model_id": "ink", "source_id": "old", "available": False},
        "effective_default": {"model_id": "ink", "source_id": "live"},
        "models": [
            {"model_id": "ink", "source_id": "live", "source_name": "Live", "description": " INK ",
             "params": ["size"], "size_forms": ["pixels"], "price": None, "billing": "monthly"},
            {"model_id": "paint", "source_id": "second", "source_name": "Other", "description": " Oil   paint ",
             "params": [], "size_forms": [], "price": {"usd": 0.02, "basis": "list"}, "billing": "metered",
             "credential_ref": "private-marker"},
        ],
    }

    async def rpc(operation, payload):
        assert (operation, payload) == ("hosted_tools_status", {})
        return {"hosted_tools": {"tools": [{"name": "web_search", "services": "private-marker"}, tool]}}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    return tool


IMAGE = ("models", "list", "--type", "image")


def test_image_inventory_keeps_saved_and_effective_defaults_distinct(monkeypatch, capsys, image_tool):
    listed = _run(monkeypatch, capsys, *IMAGE, "--json")
    assert listed["kind"] == "image_models" and listed["enabled"] is True
    assert listed["default"] == {"model_id": "ink", "source_id": "live", "source_name": "Live"}
    assert listed["configured_default"] == {"model_id": "ink", "source_id": "old", "available": False}
    assert listed["models"] == [
        {"model_id": "ink", "source_id": "live", "source_name": "Live", "is_default": True,
         "params": ["size"], "size_forms": ["pixels"], "price": None, "billing": "monthly"},
        {"model_id": "paint", "source_id": "second", "source_name": "Other", "is_default": False,
         "description": "Oil paint", "params": [], "size_forms": [], "price": {"usd": 0.02, "basis": "list"},
         "billing": "metered"},
    ]
    assert listed["pagination"] == {"page": 1, "limit": 100, "returned": 2, "has_more": False, "next_page": None}
    image_tool["enabled"] = False
    filtered = _run(monkeypatch, capsys, *IMAGE, "--model", "paint")
    assert not filtered["enabled"] and filtered["models"] == listed["models"][1:]
    assert filtered["default"] == listed["default"] and filtered["pagination"]["returned"] == 1


def test_image_continuation_keeps_the_type_and_global_default(monkeypatch, capsys, image_tool):
    first = _run(monkeypatch, capsys, *IMAGE, "--limit", "1")
    command = shlex.split(first["pagination"]["next_command"])
    assert command == ["vibe", *IMAGE, "--page", "2", "--limit", "1"]
    second = _run(monkeypatch, capsys, *command[1:])
    assert first["default"] == second["default"] and second["models"][0]["model_id"] == "paint"
    assert not second["models"][0]["is_default"] and not second["pagination"]["has_more"]


def test_older_controller_does_not_turn_unknown_capabilities_into_empty_lists(monkeypatch, capsys, image_tool):
    image_tool["models"][0] = {"model_id": "ink", "source_id": "live", "description": "ink", "billing": "monthly", "price": None}
    listed = _run(monkeypatch, capsys, *IMAGE)
    row = listed["models"][0]
    assert row["is_default"] and listed["default"]["source_name"] is None
    assert row["params"] is row["size_forms"] is None


def test_no_image_models_is_not_a_failed_rpc(monkeypatch, capsys, image_tool):
    image_tool.update(models=[], default_model=None, effective_default=None)
    listed = _run(monkeypatch, capsys, *IMAGE)
    assert listed["enabled"] and listed["default"] is listed["configured_default"] is None
    assert listed["models"] == [] and listed["pagination"]["returned"] == 0


@pytest.mark.parametrize("flags,code", [
    ((*IMAGE, "--agent", "named"), "invalid_arguments"),
    ((*IMAGE, "--provider", "local"), "invalid_arguments"),
    ((*IMAGE, "--backend", "vibey"), "invalid_arguments"),
    ((*IMAGE, "--page", "0"), "invalid_pagination"),
    ((*IMAGE, "--limit", "-1"), "invalid_pagination"),
    (("models", "list", "--provider", "local"), "provider_not_supported"),
])
def test_invalid_flags_do_not_read_a_catalog(monkeypatch, capsys, flags, code):
    monkeypatch.setattr(model_hub_client, "ModelHubRemoteService", lambda: pytest.fail("unexpected RPC"))
    assert _run(monkeypatch, capsys, *flags, code=1)["code"] == code


@pytest.mark.parametrize("flags", [("--agent", "named", "--backend", "codex"), ("--type", "unknown")])
def test_parser_rejects_ambiguous_targets_or_unknown_types(monkeypatch, capsys, flags):
    assert _run(monkeypatch, capsys, "models", "list", *flags, code=2)["code"] == "invalid_arguments"


@pytest.mark.parametrize("failure", ["offline", "disabled", "incompatible"])
def test_unavailable_image_service_returns_only_a_structured_error(monkeypatch, capsys, failure):
    async def rpc(*_):
        if failure == "offline":
            raise OSError("private-marker")
        if failure == "disabled":
            raise model_hub_client.ModelHubError("feature_disabled", status=404, data={"detail": "private-marker"})
        return {"hosted_tools": {"tools": []}}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    assert _run(monkeypatch, capsys, *IMAGE, code=1)["code"] == "model_hub_unavailable"
