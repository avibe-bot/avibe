"""A model name nobody here has heard of works on the day its source lists it.

If your change makes this fail, it has put a list of model names (or a prefix, a family, a version rule) between a
source and the person using it. Ask whoever knows instead: the source, for which models exist; the source, the engine
or models.dev, for what one can do. What nobody states is unknown, and unknown is never a refusal.
"""

from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from config.v2_config import MODEL_HUB_BACKENDS, ModelHubAgentSupplyConfig, V2Config, model_hub_fixed_menu_ids
from core.handlers.model_hub.adapter import RawCallOutcome, RawOutcomeKind
from core.handlers.model_hub.config_store import V2ModelHubConfigStore
from core.handlers.model_hub.service import ModelHubError
from core.native_inventory_refresh import ask_source_cli
from modules.agents.model_hub import ModelHubRuntimeRouter
from modules.agents.opencode.utils import normalize_claude_reasoning_effort
from tests.cli_control_support import lent
from tests.test_model_hub_resolution import FakeAdapter, _config, _service, _source
from tests.test_session_model_cli import _row, _run, _seed, _setup
from vibe import api, cli

VENDORS = {"claude": "anthropic", "codex": "openai"}
# A new version of a known family, and a family no table, prefix or pattern of ours can place.
NEW = {"claude": ("claude-opus-9-9", "zephyr-1"), "codex": ("gpt-9", "zephyr-1")}
SOURCE = "src_native0001"


class _NativeCli:
    """The CLI behind a Hub source, signed in to a subscription; it alone knows ``listed``."""

    def __init__(self, backend, tmp_path, monkeypatch):
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CODEX_API_KEY",
                     "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE", "CLAUDE_CODE_OAUTH_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        home = tmp_path / "native"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("CODEX_HOME", str(home))
        self.answer, self.binary = tmp_path / "answer.json", tmp_path / "native-cli"
        self.account = {"apiProvider": "firstParty", "subscriptionType": "Claude Max"}
        self.binary.write_text(
            f"#!{sys.executable}\nimport sys\nassert sys.argv[1:] == ['debug', 'models']\n"
            f"print(open({str(self.answer)!r}).read())\n"
        )
        self.binary.chmod(0o700)
        (home / "auth.json").write_text(json.dumps(
            {"auth_mode": "chatgpt", "tokens": {"access_token": "fixture", "refresh_token": "fixture",
                                                "id_token": "fixture", "account_id": "fixture"}}))
        cli_answer = self

        class Client:
            def __init__(self, *, options):
                assert options.cli_path == str(cli_answer.binary)

            async def connect(self):
                pass

            async def get_server_info(self):
                return {"account": cli_answer.account, "models": json.loads(cli_answer.answer.read_text())["models"]}

        monkeypatch.setattr("claude_agent_sdk.ClaudeSDKClient", Client)

    def lists(self, *names):
        # What the CLIs say today, with no word about what the model can do.
        self.answer.write_text(json.dumps({"models": [
            {"slug": name, "visibility": "list", "priority": index, "value": f"choice-{index}",
             "resolvedModel": f"{name}[1m]"}
            for index, name in enumerate(names)
        ]}))


@pytest.fixture
def native(request, tmp_path, monkeypatch):
    """A person whose Hub source runs on their CLI's sign-in, as an earlier release stored it."""
    backend = request.param
    engine = _setup(monkeypatch, tmp_path)
    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    native_cli = _NativeCli(backend, tmp_path, monkeypatch)
    source = _source(SOURCE, model_hub_fixed_menu_ids(backend), kind="subscription", vendor=VENDORS[backend],
                     channel="native_cli", credential_ref=None)
    source.last_discovered_at = "2026-08-01T00:00:00+00:00"
    for model in source.models:
        model.discovered_at = source.last_discovered_at
    config = V2Config.default()
    config.model_hub.sources = [source]
    config.model_hub.agents[backend] = ModelHubAgentSupplyConfig.default(backend, mode="hub")
    config.model_hub.agents[backend].sources.order = [SOURCE]
    settings = getattr(config.agents, backend)
    settings.enabled, settings.cli_path = True, str(native_cli.binary)
    config.save()
    service, _, _ = _service(tmp_path, config.model_hub)
    service.store = V2ModelHubConfigStore()
    controller = SimpleNamespace(
        agent_service=SimpleNamespace(wait_backend_ready=AsyncMock()),
        agent_auth_service=SimpleNamespace(_disconnect_claude_probe_client=AsyncMock()),
    )
    service.ask_source_cli = lambda *asked: ask_source_cli(controller, *asked)
    return SimpleNamespace(backend=backend, cli=native_cli, service=service, engine=engine,
                           router=ModelHubRuntimeRouter(service=service))


def _menu(service, backend):
    menu = api.route_menu_options(backend, hub_agent_reader=service.get_agent_sources)
    assert menu["authoritative"] is True
    return [entry["value"] for entry in menu["models"]]


def _switch_a_session(engine, service, backend, name, capsys):
    _seed(engine, "sesaaa", backend=backend, model="earlier")
    with patch.object(lent, "model_hub_service", service):
        code, payload = _run(
            cli.cmd_session_update, ["session", "update", "--session-id", "sesaaa", "--model", name], capsys)
    assert code == 0, payload
    assert _row(engine, "sesaaa")[0] == name


def _rows(service):
    return {model.id: model for model in service.store.load().sources[0].models}


@pytest.mark.usefixtures("in_process_cli_control")
@pytest.mark.parametrize(("native", "name"), [(b, n) for b, names in NEW.items() for n in names], indirect=["native"])
def test_a_model_only_the_cli_lists_is_chosen_and_run_under_its_own_name(native, name, capsys):
    backend, service = native.backend, native.service
    before = _rows(service)
    with pytest.raises(ModelHubError):
        asyncio.run(native.router.resolve(backend, name))

    native.cli.lists(name)
    asyncio.run(service.refresh_source(SOURCE))
    asyncio.run(service.backfill_subscription_models())

    # The CLI lists what it recommends: a model it leaves out is still the person's.
    assert _rows(service).keys() == {*before, name}
    assert name in _menu(service, backend)

    _switch_a_session(native.engine, service, backend, name, capsys)

    launch = asyncio.run(native.router.resolve(backend, name))
    assert (launch.channel, launch.runtime_model) == ("native_cli", name)
    # The CLI said nothing about reasoning, so an ordinary choice is passed on, not dropped.
    assert "high" in launch.reasoning_efforts
    if backend == "claude":
        assert normalize_claude_reasoning_effort(name, "high", list(launch.reasoning_efforts)) == "high"


@pytest.mark.parametrize("native", VENDORS, indirect=True)
def test_until_the_cli_answers_a_source_only_guesses_and_signing_in_again_keeps_what_was_chosen(native):
    service, backend = native.service, native.backend
    chosen = NEW[backend][0]
    native.cli.lists(chosen)
    asyncio.run(service.refresh_source(SOURCE))

    def sign_in_again():
        source = service._source(service._clone_config(service.store.load()), SOURCE)
        asyncio.run(service._list_signed_in_native(source))
        return source, {model.id: model.discovered_at for model in source.models}

    native.cli.answer.write_text("{")
    source, dates = sign_in_again()
    assert source.last_discovered_at is None and set(dates.values()) == {None}
    assert {chosen, *model_hub_fixed_menu_ids(backend)} <= dates.keys()
    assert service._background_discovery_due(source, service.now()) <= service.now()

    native.cli.lists("newer-still")
    source, dates = sign_in_again()
    assert source.last_discovered_at is not None
    assert [name for name, at in dates.items() if at] == ["newer-still"]
    assert chosen in dates


@pytest.mark.parametrize("native", ["claude"], indirect=True)
@pytest.mark.parametrize("account", [
    {}, {"apiProvider": "bedrock"}, {"apiProvider": "firstParty", "subscriptionType": "Claude Max", "apiKeySource": "x"},
])
def test_an_answer_from_another_credential_is_not_this_sources(native, account):
    native.cli.account = account
    native.cli.lists("claude-opus-9-9")
    before = native.service.store.load().to_payload()
    with pytest.raises(ModelHubError):
        asyncio.run(native.service.refresh_source(SOURCE))
    assert native.service.store.load().to_payload() == before


@pytest.mark.parametrize("native", ["codex"], indirect=True)
def test_an_answer_that_arrives_after_another_sign_in_is_dropped(native):
    service = native.service

    async def answer(*_):
        config = service._clone_config(service.store.load())
        config.sources[0].credential_generation = "vp_" + "0" * 32
        await service._save_config(config)
        return ["gpt-9"]

    service.ask_source_cli = answer
    with pytest.raises(ModelHubError):
        asyncio.run(service.refresh_source(SOURCE))
    assert "gpt-9" not in _rows(service)


@pytest.mark.usefixtures("in_process_cli_control")
@pytest.mark.parametrize("name", ["claude-opus-9-9", "gpt-9", "gemini-9-new", "zephyr-1"])
@pytest.mark.parametrize("backend", MODEL_HUB_BACKENDS)
def test_a_model_only_a_key_lists_is_chosen_and_sent_under_its_own_name(tmp_path, monkeypatch, capsys, backend, name):
    engine = _setup(monkeypatch, tmp_path)
    source = _source("src_key000001", ("already-there",))
    config = _config([source])
    config.agents[backend].mode, config.agents[backend].sources.order = "hub", [source.id]
    adapter = FakeAdapter(("already-there", name))
    adapter.outcomes.append(RawCallOutcome(
        kind=RawOutcomeKind.SUCCESS, http_status=200, error_code=None, redacted_message=None,
        stream_started=False, model_id=name, source_id=source.id,
    ))
    service, _, _ = _service(tmp_path, config, adapter)
    asyncio.run(service.refresh_source(source.id))

    [offered] = [row for row in service.agent_model_candidates(backend)["providers"] if row["id"] == name]
    baseline = service.backend_catalog_models(backend)
    fields = {"id", "display_name", "origin", "reasoning_efforts", "native_protocol"}
    asyncio.run(service.set_agent_models(
        backend, baseline, [*baseline, {key: value for key, value in offered.items() if key in fields}]))
    assert name in _menu(service, backend)
    _switch_a_session(engine, service, backend, name, capsys)

    asyncio.run(service.resolve(backend=backend, model_id=name, request={"messages": []}))
    assert adapter.invocations == [(source.id, name)]
