"""Seeing and switching a Session's model, reasoning effort, and speed from the CLI.

The menu is the Web route picker's (``hubCatalogModels`` in ``ui/src/lib/backendModels.ts``), projected from Model
Hub's Agent payload; a change is the same ``update_session`` write the Web PATCH makes. A running Vibey Turn takes
it at its next model request; a Claude Code, Codex, or OpenCode Session takes it at its next Turn.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from config import paths
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions
from storage.settings_service import upsert_scope
from tests.cli_control_support import lent
from vibe import api, cli

pytestmark = pytest.mark.usefixtures("in_process_cli_control")


def _hub_row(model_id, *, efforts=("low", "medium", "high"), omitted=(), fast=False, confirmed=None, **extra):
    return {
        "id": model_id,
        "display_name": extra.pop("display_name", None),
        "routeable": extra.pop("routeable", True),
        "supports_reasoning": extra.pop("supports_reasoning", True),
        "reasoning_efforts": list(efforts),
        "effort_menu": {"omitted": list(omitted), "not_on": {}},
        "fast_mode": fast,
        "fast_mode_confirmed": confirmed,
        **extra,
    }


HUB = {
    "vibey": {
        "mode": "hub",
        "catalog_models": [
            _hub_row("claude-opus-5-5", display_name="Claude Opus 5.5", efforts=("low", "high", "max"), fast=True),
            _hub_row("gpt-6.1-sol", efforts=("low", "medium", "high", "xhigh"), omitted=("xhigh",), fast=True,
                     confirmed=False),
            _hub_row("grok/grok-4.6", efforts=("low", "high")),
            _hub_row("plain-model", supports_reasoning=False),
            _hub_row("hidden-model", routeable=False),
            _hub_row("claude-opus-5-5", efforts=("low",)),
        ],
    },
    "claude": {
        "mode": "hub",
        "catalog_models": [_hub_row("claude-opus-5-5", fast=True), _hub_row("claude-sonnet-5-5")],
    },
    "antigravity": {
        "mode": "direct",
        "catalog_models": [],
    },
}


def _hub_reader(backend):
    return HUB[backend]


def test_route_menu_mirrors_the_web_picker_projection():
    menu = api.route_menu_options("vibey", hub_agent_reader=_hub_reader)

    assert menu["authoritative"] is True and menu["mode"] == "hub"
    assert menu["models"] == [
        {"value": "claude-opus-5-5", "label": "Claude Opus 5.5", "reasoning_efforts": ["low", "high", "max"],
         "fast": "offered"},
        # An effort every hop refuses is left out; a fast response that did not confirm the tier marks it.
        {"value": "gpt-6.1-sol", "label": "gpt-6.1-sol", "reasoning_efforts": ["low", "medium", "high"],
         "fast": "unconfirmed"},
        {"value": "grok/grok-4.6", "label": "grok/grok-4.6", "reasoning_efforts": ["low", "high"]},
        # A model that does not reason takes no effort; unrouteable and repeated ids are not menu entries.
        {"value": "plain-model", "label": "plain-model", "reasoning_efforts": []},
    ]


@pytest.mark.parametrize("reader", [lambda backend: {"mode": "direct", "catalog_models": []}, None])
def test_route_menu_without_a_hub_answer_uses_the_backend_catalog_without_fast(monkeypatch, reader):
    def unreachable(backend):
        raise RuntimeError("engine_down")

    monkeypatch.setattr(
        api,
        "agent_model_options",
        lambda backend, **kwargs: {"ok": True, "backend": backend, "models": [
            {"value": "claude-opus-5-5", "reasoning_efforts": ["high"]}]},
    )
    menu = api.route_menu_options("claude", hub_agent_reader=reader or unreachable)

    assert menu["authoritative"] is False
    assert [entry.get("fast") for entry in menu["models"]] == [None]


def _setup(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.delenv("AVIBE_SESSION_ID", raising=False)
    paths.ensure_data_dirs()
    ensure_sqlite_state(primary_platform="avibe")
    monkeypatch.setattr(cli, "_post_session_activity_to_live_ui", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "_remote_hub_agent_reader", lambda: _hub_reader)
    return create_sqlite_engine(paths.get_sqlite_state_path())


def _seed(engine, sid, *, backend="vibey", model="claude-opus-5-5", effort="high", speed=None, running=False,
          agent_name=None, metadata=None):
    now = "2026-11-10T09:00:00Z"
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj", now=now)
        conn.execute(
            agent_sessions.insert().values(
                id=sid, scope_id=scope_id, agent_id="agent_" + sid, agent_name=agent_name or backend, agent_backend=backend,
                agent_variant=backend, session_anchor="anc_" + sid, native_session_id="nat_" + sid, status="active",
                visibility="foreground", agent_status="running" if running else "idle", model=model,
                reasoning_effort=effort,
                metadata_json=json.dumps({**({"speed": speed} if speed else {}), **(metadata or {})}),
                created_at=now, updated_at=now, last_active_at=now,
            )
        )


def _row(engine, sid):
    with engine.connect() as conn:
        row = conn.execute(agent_sessions.select().where(agent_sessions.c.id == sid)).mappings().one()
    return row["model"], row["reasoning_effort"], json.loads(row["metadata_json"] or "{}").get("speed")


def _run(cmd, argv, capsys):
    code = cmd(cli.build_parser().parse_args(argv))
    captured = capsys.readouterr()
    return code, json.loads(captured.out if code == 0 else captured.err)


async def _read_agent_sources(backend):
    return _hub_reader(backend)


def _update(capsys, sid, *flags):
    # The service reads the menu with ``read_agent_sources`` on its loop, which owns Model Hub's recovery state.
    with patch.object(lent, "model_hub_service", SimpleNamespace(read_agent_sources=_read_agent_sources)):
        return _run(cli.cmd_session_update, ["session", "update", "--session-id", sid, *flags], capsys)


@pytest.mark.parametrize("running", [False, True])
def test_update_switches_model_effort_and_speed(monkeypatch, tmp_path, capsys, running):
    engine = _setup(monkeypatch, tmp_path)
    _seed(engine, "sesaaa", running=running)

    code, payload = _update(
        capsys, "sesaaa", "--model", "gpt-6.1-sol", "--reasoning-effort", "medium", "--speed", "fast"
    )

    assert code == 0, payload
    assert payload["turn_running"] is running
    assert payload["session"]["model"] == "gpt-6.1-sol" and payload["session"]["speed"] == "fast"
    assert _row(engine, "sesaaa") == ("gpt-6.1-sol", "medium", "fast")
    assert any("did not confirm" in note for note in payload["notes"])

    code, payload = _update(capsys, "sesaaa", "--speed", "standard")
    assert code == 0 and _row(engine, "sesaaa") == ("gpt-6.1-sol", "medium", None)


@pytest.mark.parametrize(("backend", "applies_from"), [("vibey", "next_request"), ("claude", "next_turn")])
def test_a_change_says_when_it_reaches_a_running_turn(monkeypatch, tmp_path, capsys, backend, applies_from):
    """Vibey resolves its route for every model request, so the caller need not wait for its Turn or stop it; a
    native CLI is given its model when a Turn starts."""
    engine = _setup(monkeypatch, tmp_path)
    _seed(engine, "sesaaa", backend=backend, running=True)

    code, payload = _update(capsys, "sesaaa", "--reasoning-effort", "low")
    _, menu = _run(cli.cmd_session_models, ["session", "models", "--session-id", "sesaaa"], capsys)

    assert code == 0, payload
    assert (payload["applies_from"], payload["turn_running"]) == (applies_from, True)
    assert ("next model request" in menu["notes"][0]) is (applies_from == "next_request")
    assert ("next Turn" in menu["notes"][0]) is (applies_from == "next_turn")


def test_model_change_clears_an_effort_the_new_model_does_not_offer(monkeypatch, tmp_path, capsys):
    engine = _setup(monkeypatch, tmp_path)
    _seed(engine, "sesaaa", effort="max", speed="fast")

    code, payload = _update(capsys, "sesaaa", "--model", "grok/grok-4.6")

    assert code == 0, payload
    assert _row(engine, "sesaaa") == ("grok/grok-4.6", None, "fast")
    assert any("'max' is not offered" in note for note in payload["notes"])
    assert any("standard tier" in note for note in payload["notes"])


@pytest.mark.parametrize(
    ("backend", "flags", "code"),
    [
        ("vibey", ["--model", "not-on-menu"], "session_model_unavailable"),
        ("vibey", ["--reasoning-effort", "xhigh"], "session_effort_unavailable"),
        ("vibey", ["--model", "grok/grok-4.6", "--speed", "fast"], "fast_unavailable"),
        ("claude", ["--model", "gpt-6.1-sol"], "session_model_unavailable"),
    ],
)
def test_update_refuses_what_the_menu_does_not_offer(monkeypatch, tmp_path, capsys, backend, flags, code):
    engine = _setup(monkeypatch, tmp_path)
    _seed(engine, "sesaaa", backend=backend)

    status, payload = _update(capsys, "sesaaa", *flags)

    assert status == 1 and payload["code"] == code
    assert payload["hint"]
    assert _row(engine, "sesaaa") == ("claude-opus-5-5", "high", None)


@pytest.mark.parametrize(("model", "code"), [("gpt-6.1-sol", "model_family_unsupported"), ("claude-opus-9-9", None),
                                             ("zephyr-1", None)])
def test_a_direct_catalog_that_may_lag_accepts_a_new_name_and_refuses_another_vendors(
    monkeypatch, tmp_path, capsys, model, code,
):
    engine = _setup(monkeypatch, tmp_path)
    _seed(engine, "sesaaa", backend="claude")
    monkeypatch.setitem(HUB, "claude", {"mode": "direct", "catalog_models": []})

    status, payload = _update(capsys, "sesaaa", "--model", model)

    if code:
        assert status == 1 and payload["code"] == code
    else:
        assert status == 0 and _row(engine, "sesaaa")[0] == model
        assert any("newer than the catalog" in note for note in payload["notes"])


@pytest.mark.parametrize(
    ("caller", "allowed"),
    [(None, True), ("ses_main", True), ("sesother", False)],
)
def test_a_bot_session_changes_only_for_its_user_or_itself(monkeypatch, tmp_path, capsys, caller, allowed):
    engine = _setup(monkeypatch, tmp_path)
    _seed(engine, "ses_main")
    _seed(engine, "sesother")
    if caller:
        monkeypatch.setenv("AVIBE_SESSION_ID", caller)

    status, payload = _update(capsys, "ses_main", "--reasoning-effort", "low")

    if allowed:
        assert status == 0, payload
        assert _row(engine, "ses_main")[1] == "low"
    else:
        assert status == 1 and payload["code"] == "bot_model_is_users"
        assert _row(engine, "ses_main")[1] == "high"
        status, payload = _run(cli.cmd_session_models, ["session", "models", "--session-id", "ses_main"], capsys)
        assert status == 0 and payload["changeable"] is False and payload["reason"] == "bot_model_is_users"


def test_cli_session_and_agent_updates_share_the_bot_route(monkeypatch, tmp_path, capsys):
    from core.bots import BotService

    engine = _setup(monkeypatch, tmp_path)
    with BotService() as bots:
        bot = bots.create_bot(display_name="Writer", model="claude-opus-5-5", reasoning_effort="low")
        status, payload = _update(capsys, bot.session_id, "--model", "gpt-6.1-sol", "--reasoning-effort", "high")
        assert status == 0, payload
        agent = bots.store.require(bot.agent.name)
        assert (agent.model, agent.reasoning_effort) == ("gpt-6.1-sol", "high")
        status, payload = _run(cli.cmd_agent_update, ["agent", "update", bot.agent.name,
                               "--model", "claude-opus-5-5", "--clear-reasoning-effort"], capsys)
        assert status == 0, payload
        assert _row(engine, bot.session_id) == ("claude-opus-5-5", None, None)
        monkeypatch.setenv("AVIBE_SESSION_ID", "sesother")
        status, payload = _run(cli.cmd_agent_update, ["agent", "update", bot.agent.name,
                               "--model", "gpt-6.1-sol"], capsys)
        assert status == 1 and payload["code"] == "bot_model_is_users"
        assert bots.store.require(bot.agent.name).model == "claude-opus-5-5"
        monkeypatch.setenv("AVIBE_SESSION_ID", bot.session_id)
        status, payload = _run(cli.cmd_agent_update, ["agent", "update", bot.agent.name,
                               "--model", "gpt-6.1-sol"], capsys)
        assert status == 0, payload
        assert _row(engine, bot.session_id)[0] == "gpt-6.1-sol"


def test_session_models_shows_current_settings_and_the_menu(monkeypatch, tmp_path, capsys):
    engine = _setup(monkeypatch, tmp_path)
    _seed(engine, "sesaaa", backend="claude", effort=None, speed="fast", running=True)

    code, payload = _run(cli.cmd_session_models, ["session", "models", "--session-id", "sesaaa"], capsys)

    assert code == 0, payload
    assert payload["kind"] == "session_models" and payload["backend"] == "claude"
    assert payload["changeable"] is True
    current = payload["current"]
    assert (current["model"], current["speed"], current["turn_running"]) == ("claude-opus-5-5", "fast", True)
    assert current["from"] == {"model": "session", "reasoning_effort": "agent"}
    assert [(entry["value"], entry.get("fast")) for entry in payload["models"]] == [
        ("claude-opus-5-5", "offered"), ("claude-sonnet-5-5", None),
    ]
    # A Hub menu speaks for itself; which family a CLI runs by default is no limit on it.
    assert not any("only Claude models" in note for note in payload["notes"])
    assert payload["pagination"]["returned"] == 2


def test_agent_run_speed_applies_only_to_a_new_session(monkeypatch, tmp_path, capsys):
    _setup(monkeypatch, tmp_path)

    args = cli.build_parser().parse_args(
        ["agent", "run", "--session-id", "sesaaa", "--speed", "fast", "--message", "hi"]
    )
    with pytest.raises(cli.TaskCliError) as refused:
        cli._validate_run_session_policy(args, help_command="vibe agent run --help")
    assert refused.value.code == "model_override_with_existing_session"

    with pytest.raises(cli.TaskCliError) as refused:
        cli._new_session_model_overrides(
            backend="vibey", agent_label="vibey", model="grok/grok-4.6", reasoning_effort="low",
            speed="fast", hub_agent_reader=_hub_reader, help_command="vibe agent run --help",
        )
    assert refused.value.code == "fast_unavailable"
    assert cli._new_session_model_overrides(
        backend="vibey", agent_label="vibey", model="claude-opus-5-5", reasoning_effort="high",
        speed="fast", hub_agent_reader=_hub_reader, help_command="vibe agent run --help",
    )[1] == {}


def test_session_models_reports_an_explicitly_pinned_null_as_the_sessions_own(monkeypatch, tmp_path, capsys):
    from storage.session_reclaim import SESSION_SETTINGS_OVERRIDE_KEY

    engine = _setup(monkeypatch, tmp_path)
    cli._agent_store().create(name="tuned", backend="vibey", model="gpt-6.1-sol", reasoning_effort="high")
    _seed(engine, "sespin", agent_name="tuned", model="claude-opus-5-5", effort=None,
          metadata={SESSION_SETTINGS_OVERRIDE_KEY: ["reasoning_effort"]})
    _seed(engine, "sesinh", agent_name="tuned", model=None, effort=None)

    _, pinned = _run(cli.cmd_session_models, ["session", "models", "--session-id", "sespin"], capsys)
    _, inherited = _run(cli.cmd_session_models, ["session", "models", "--session-id", "sesinh"], capsys)

    assert pinned["current"]["reasoning_effort"] is None
    assert pinned["current"]["from"] == {"model": "session", "reasoning_effort": "session"}
    assert (inherited["current"]["model"], inherited["current"]["reasoning_effort"]) == ("gpt-6.1-sol", "high")
    assert inherited["current"]["from"] == {"model": "agent", "reasoning_effort": "agent"}


def test_antigravity_direct_models_use_authoritative_live_menu(monkeypatch, tmp_path, capsys):
    from config.v2_config import V2Config
    from modules.agents.antigravity.models import record_antigravity_live_models

    engine = _setup(monkeypatch, tmp_path)

    cfg = V2Config.default()
    cfg.agents.antigravity.auth_mode = "gemini-api-key"
    cfg.agents.antigravity.api_key = "fixture-key"
    cfg.save()
    record_antigravity_live_models(cfg, {
        "configOptions": [{
            "id": "model", "category": "model", "currentValue": "gemini-4-neon",
            "options": [{"value": "gemini-4-neon"}, {"value": "claude-sonnet-5-5"},
                        {"value": "gemini-4-hydrogen-tiered-xhigh"}],
        }],
    })
    _seed(engine, "sesag", backend="antigravity", model="gemini-4-neon", effort=None)

    for model in ("gemini-4-neon", "claude-sonnet-5-5"):
        code, payload = _update(capsys, "sesag", "--model", model)
        assert code == 0, payload
        assert payload["session"]["model"] == model
        assert _row(engine, "sesag") == (model, None, None)
        assert cli._new_session_model_overrides(
            backend="antigravity", agent_label="antigravity", model=model,
            reasoning_effort=None, hub_agent_reader=_hub_reader,
            help_command="vibe agent run --help",
        )[1] == {}

    code, menu = _run(cli.cmd_session_models, ["session", "models", "--session-id", "sesag"], capsys)
    assert code == 0, menu
    assert not any("only Gemini models" in note for note in menu["notes"])
    direct = api.route_menu_options("antigravity", hub_agent_reader=_hub_reader)
    assert direct["authoritative"] is True
    alias = next(row for row in direct["models"] if row["value"] == "gemini-4-hydrogen-tiered-xhigh")
    assert alias["reasoning_efforts"] == ["low", "medium", "high", "xhigh"]
    assert next(row for row in menu["models"] if row["value"] == alias["value"])["reasoning_efforts"] == alias["reasoning_efforts"]

    status, err = _update(capsys, "sesag", "--model", "gemini-4-carbon-medium")
    assert status == 1 and err["code"] == "session_model_unavailable"
    assert _row(engine, "sesag") == ("claude-sonnet-5-5", None, None)
    with pytest.raises(cli.TaskCliError) as refused:
        cli._new_session_model_overrides(
            backend="antigravity", agent_label="antigravity", model="gemini-4-carbon-medium",
            reasoning_effort=None, hub_agent_reader=_hub_reader,
            help_command="vibe agent run --help",
        )
    assert refused.value.code == "session_model_unavailable"


@pytest.mark.parametrize("explicit_effort", [False, True])
@pytest.mark.parametrize("backend,model,default_effort,offered", [
    ("antigravity", "gemini-pro-orchestrator", "medium", []),
    ("antigravity", "gemini-4-carbon", "xhigh", ["low", "medium", "high"]),
    ("antigravity", "gemini-4-carbon", "high", ["low", "medium", "high"]),
    ("vibey", "plain-model", "medium", []),
])
def test_agent_run_model_change_clears_only_inherited_incompatible_effort(
    monkeypatch, tmp_path, capsys, backend, model, default_effort, offered, explicit_effort,
):
    # Exercise reservation, authoritative validation and the queued Run together: existing
    # override tests supplied a compatible explicit effort and missed inherited defaults.
    from config.v2_config import V2Config
    from modules.agents.antigravity.models import record_antigravity_live_models

    engine = _setup(monkeypatch, tmp_path)
    if backend == "antigravity":
        cfg = V2Config.default()
        cfg.agents.antigravity.auth_mode = "gemini-api-key"
        cfg.agents.antigravity.api_key = "fixture-key"
        cfg.save()
        options = [{"id": "model", "category": "model", "currentValue": model,
                    "options": [{"value": model}]}]
        if offered:
            options.append({"id": "thought_level", "category": "thought_level", "currentValue": "high",
                            "options": [{"value": value} for value in offered]})
        record_antigravity_live_models(cfg, {"configOptions": options})
    agent = cli._agent_store().create(
        name="tuned", backend=backend, model="gemini-4-neon" if backend == "antigravity" else "gpt-6.1-sol",
        reasoning_effort=default_effort,
    )
    flags = ["--reasoning-effort", default_effort] if explicit_effort else []
    with patch.object(lent, "model_hub_service", SimpleNamespace(read_agent_sources=_read_agent_sources)):
        code, payload = _run(cli.cmd_agent_run, [
            "agent", "run", "--agent", agent.name, "--model", model, *flags, "--no-callback", "--message", "hello",
        ], capsys)

    incompatible = default_effort not in offered
    if explicit_effort and incompatible:
        assert code == 1, payload
        assert payload["code"] == "session_effort_unavailable"
        return
    assert code == 0, payload
    expected_effort = None if incompatible else default_effort
    assert _row(engine, payload["run"]["session_id"]) == (model, expected_effort, None)
    run = cli._task_request_store().get_run(payload["run"]["id"])
    assert run["model"] == model and run["reasoning_effort"] == expected_effort
    assert any(default_effort in note and "cleared" in note for note in payload.get("warnings", [])) == incompatible
    assert cli._agent_store().get(agent.name).reasoning_effort == default_effort


def test_saved_effort_alias_stays_valid_across_agent_models_and_session_checks(monkeypatch, tmp_path, capsys):
    """A saved duplicate spelling listed in ``effort_aliases`` stays valid without adding duplicate options or changing copy."""
    engine = _setup(monkeypatch, tmp_path)
    aliased_menu = {
        "ok": True,
        "backend": "vibey",
        "mode": "hub",
        "source": "model_hub",
        "live": True,
        "authoritative": True,
        "models": [
            {
                "value": "gemini-4-carbon",
                "label": "Gemini 4 Carbon",
                "reasoning_efforts": ["low", "medium", "high"],
                "effort_aliases": {"xhigh": "high"},
            },
            {
                "value": "gemini-4-carbon-refused",
                "label": "Gemini 4 Carbon Refused",
                "reasoning_efforts": ["low", "medium"],
            },
            {
                "value": "gpt-6.1-sol",
                "label": "GPT 6.1 Sol",
                "reasoning_efforts": ["low", "medium", "high", "xhigh"],
            },
        ],
    }
    monkeypatch.setattr(api, "route_menu_options", lambda backend, **kwargs: aliased_menu)
    monkeypatch.setattr(api, "agent_model_options", lambda backend, **kwargs: aliased_menu)

    # 1. `vibe agent models <name>` considers a saved valid alias valid, keeps the saved spelling,
    #    does not add duplicates to listed efforts, and still rejects a refused alias.
    cli._agent_store().create(name="carbon-alias", backend="vibey", model="gemini-4-carbon", reasoning_effort="xhigh")
    cli._agent_store().create(
        name="carbon-refused", backend="vibey", model="gemini-4-carbon-refused", reasoning_effort="xhigh"
    )
    code, valid_payload = _run(cli.cmd_agent_models, ["agent", "models", "carbon-alias"], capsys)
    assert code == 0, valid_payload
    assert valid_payload["current"] == {
        "model": "gemini-4-carbon",
        "reasoning_effort": "xhigh",
        "model_known": True,
        "reasoning_effort_valid": True,
        "valid": True,
    }
    carbon_row = next(row for row in valid_payload["models"] if row["value"] == "gemini-4-carbon")
    assert carbon_row["reasoning_efforts"] == ["low", "medium", "high"]

    code, refused_payload = _run(cli.cmd_agent_models, ["agent", "models", "carbon-refused"], capsys)
    assert code == 0, refused_payload
    assert refused_payload["current"]["reasoning_effort_valid"] is False
    assert refused_payload["current"]["valid"] is False

    # 2. `_catalog_mismatches` accepts valid aliases (model-specific and backend-wide) and keeps error copy intact.
    assert cli._catalog_mismatches("vibey", "gemini-4-carbon", "xhigh") == ([], True)
    assert cli._catalog_mismatches("vibey", None, "xhigh") == ([], True)
    assert cli._catalog_mismatches("vibey", "gemini-4-carbon", "max") == (
        ["reasoning_effort 'max' is not valid for model 'gemini-4-carbon'"],
        True,
    )
    assert cli._catalog_mismatches("vibey", "gemini-4-carbon-refused", "xhigh") == (
        ["reasoning_effort 'xhigh' is not valid for model 'gemini-4-carbon-refused'"],
        True,
    )

    # 3. `vibe session update` keeps a saved alias across a model switch to an aliasing model, accepts explicit alias,
    #    keeps invalid-effort error copy/allowed list duplicate-free, and refuses/clears when the alias is omitted.
    _seed(engine, "sesalias", backend="vibey", model="gpt-6.1-sol", effort="xhigh")
    code, switched = _update(capsys, "sesalias", "--model", "gemini-4-carbon")
    assert code == 0, switched
    assert _row(engine, "sesalias") == ("gemini-4-carbon", "xhigh", None)
    assert not switched.get("notes")

    code, explicit = _update(capsys, "sesalias", "--reasoning-effort", "xhigh")
    assert code == 0, explicit
    assert _row(engine, "sesalias") == ("gemini-4-carbon", "xhigh", None)

    status, err = _update(capsys, "sesalias", "--reasoning-effort", "max")
    assert status == 1 and err["code"] == "session_effort_unavailable"
    assert err["error"] == "reasoning effort 'max' is not offered for model 'gemini-4-carbon'; it offers low, medium, high"
    assert err["details"]["allowed"] == ["low", "medium", "high"]

    status, refused_err = _update(capsys, "sesalias", "--model", "gemini-4-carbon-refused", "--reasoning-effort", "xhigh")
    assert status == 1 and refused_err["code"] == "session_effort_unavailable"

    code, cleared = _update(capsys, "sesalias", "--model", "gemini-4-carbon-refused")
    assert code == 0, cleared
    assert _row(engine, "sesalias") == ("gemini-4-carbon-refused", None, None)
    assert any("'xhigh' is not offered" in note for note in cleared["notes"])

    # 4. `vibe agent run` keeps an Agent's inherited alias when overriding to a model that aliases it.
    cli._agent_store().create(name="sol-alias", backend="vibey", model="gpt-6.1-sol", reasoning_effort="xhigh")
    with patch.object(lent, "model_hub_service", SimpleNamespace(read_agent_sources=_read_agent_sources)):
        code, run_payload = _run(
            cli.cmd_agent_run,
            ["agent", "run", "--agent", "sol-alias", "--model", "gemini-4-carbon", "--no-callback", "--message", "hi"],
            capsys,
        )
    assert code == 0, run_payload
    assert _row(engine, run_payload["run"]["session_id"]) == ("gemini-4-carbon", "xhigh", None)
    assert not run_payload.get("warnings")
