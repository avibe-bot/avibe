"""A model name nobody here has heard of works on the day its source lists it.

If your change makes this fail, it has put a list of model names (or a prefix, a family, a version rule) between a
source and the person using it. Ask whoever knows instead: the source, for which models exist; the source, the engine
or models.dev, for what one can do. What nobody states is unknown, and unknown is never a refusal.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from config import paths as config_paths
from config.v2_config import (
    MODEL_HUB_BACKENDS,
    ModelHubAgentSupplyConfig,
    ModelHubBackendModelConfig,
    ModelHubConfig,
    ModelHubModelConfig,
    ModelHubRouteConfig,
    ModelHubRouteHopConfig,
    V2Config,
    model_hub_fixed_menu_ids,
)
from core.backend_restart import NativeCredentialLease, finish_native_operation
from core.handlers.direct_model_menu import set_removed
from core.handlers.message_handler import MessageHandler
from core.handlers.model_hub.adapter import (
    DiscoveredModel,
    ObservationDiscovery,
    ObservationOutcome,
    RawCallOutcome,
    RawOutcomeKind,
    SourceObservation,
)
from core.handlers.model_hub.config_store import V2ModelHubConfigStore
from core.handlers.model_hub.fast_mode import FastModeCatalog
from core.handlers.model_hub.member_declarations import listed_context
from core.handlers.model_hub.pricing import load_price_table
from core.handlers.model_hub.service import ModelHubError
from core.native_inventory_refresh import NativeInventoryRefresh, ask_source_cli
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from modules.agents.opencode.utils import normalize_claude_reasoning_effort
from tests.cli_control_support import lent
from tests.test_message_handler_typing import _StubController
from tests.test_model_hub_api import FakeAdapter as OAuthAdapter
from tests.test_model_hub_resolution import FakeAdapter, _config, _service, _source
from tests.test_session_model_cli import _row, _run, _seed, _setup
from vibe import api, cli, models_dev_catalog
from vibe.cli_agent import _agent_models_current, _new_session_model_overrides
from vibe.models_dev_catalog import load_model_vendor_map, models_dev_metadata_matches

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
        self.account = {"apiProvider": "firstParty", "subscriptionType": "Claude Max",
                        "email": "fixture@example.invalid", "organization": "Fixture"}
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

        monkeypatch.setattr("modules.claude_sdk_compat.ClaudeSDKClient", Client, raising=False)

    def lists(self, *names, **stated):
        # What the CLIs say today; unless ``stated``, with no word about what the model can do.
        self.answer.write_text(json.dumps({"models": [
            {"slug": name, "visibility": "list", "priority": index, "value": f"choice-{index}",
             "resolvedModel": f"{name}[1m]", **stated}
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


def _switch_a_session(engine, service, backend, name, capsys, *flags):
    _seed(engine, "sesaaa", backend=backend, model="earlier")
    with patch.object(lent, "model_hub_service", service):
        code, payload = _run(
            cli.cmd_session_update, ["session", "update", "--session-id", "sesaaa", "--model", name, *flags], capsys)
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

    # The CLI lists what it recommends: a model it leaves out is still the person's.
    assert _rows(service).keys() == {*before, name}
    assert name in _menu(service, backend)

    _switch_a_session(native.engine, service, backend, name, capsys)

    launch = asyncio.run(native.router.resolve(backend, name))
    assert (launch.channel, launch.runtime_model) == ("native_cli", name)
    # The CLI said nothing about reasoning, so an ordinary choice is passed on, not dropped.
    assert "high" in launch.reasoning_efforts
    if backend == "claude":
        assert normalize_claude_reasoning_effort("high", list(launch.reasoning_efforts)) == "high"


@pytest.mark.usefixtures("in_process_cli_control")
@pytest.mark.parametrize("native", VENDORS, indirect=True)
def test_the_efforts_a_cli_states_for_a_new_model_are_the_ones_offered(native, capsys):
    backend, service, name = native.backend, native.service, NEW[native.backend][0]

    def after_the_cli_states(*efforts):
        native.cli.lists(name, **({"supportedEffortLevels": efforts,
                                   "supported_reasoning_levels": [{"effort": e} for e in efforts]} if efforts else {}))
        asyncio.run(service.refresh_source(SOURCE))
        asyncio.run(service.reconcile_source_reasoning_tiers())  # A restart keeps what the CLI stated.
        menu = api.route_menu_options(backend, hub_agent_reader=service.get_agent_sources)
        [offered] = [entry["reasoning_efforts"] for entry in menu["models"] if entry["value"] == name]
        return offered

    protocols = after_the_cli_states()
    assert "high" in protocols
    # A later CLI may say more, say it differently, or fall silent; the menu follows each time.
    assert after_the_cli_states("low", "high") == ["low", "high"]
    assert after_the_cli_states() == protocols
    efforts = ["high", "persistent"]  # Neither the protocol's list nor any of ours has this pair.
    assert after_the_cli_states(*efforts) == efforts
    _switch_a_session(native.engine, service, backend, name, capsys, "--reasoning-effort", "persistent")
    assert _row(native.engine, "sesaaa")[1] == "persistent"
    assert asyncio.run(native.router.resolve(backend, name)).reasoning_efforts == tuple(efforts)

    config = service._clone_config(service.store.load())
    [row] = [row for row in config.agents[backend].models if row.id == name]
    row.reasoning_efforts = ["high"]  # A person's own choice for the menu is not the CLI's to change.
    asyncio.run(service._save_config(config))
    assert after_the_cli_states("low", "high") == ["high"]


def _sign_in_again(native):
    """The whole journey: the old sign-in is given up, a new one succeeds, and its Source is saved."""

    service, login = native.service, OAuthAdapter()
    service.native_oauth_adapter = login

    async def journey():
        flow_id = (await service.reauth_source(SOURCE, {"acknowledge_irreversible": True}))["flow"]["flow_id"]
        with pytest.raises(ModelHubError):  # Signed out, nothing runs, whatever names are kept.
            await native.router.resolve(native.backend, NEW[native.backend][0])
        login.flows[flow_id] = replace(login.flows[flow_id], state="success")
        return await service.oauth_status(flow_id)

    return asyncio.run(journey())


@pytest.mark.parametrize("native", VENDORS, indirect=True)
def test_signing_in_again_keeps_what_was_chosen_and_dates_only_what_the_cli_lists(native):
    service, backend = native.service, native.backend
    chosen = NEW[backend][0]
    native.cli.lists(chosen)
    asyncio.run(service.refresh_source(SOURCE))

    after = _sign_in_again(native)
    # Nobody answered for this sign-in: every row is a guess, the chosen model among them, and it runs.
    assert after["source"]["last_discovered_at"] is None
    assert {row.discovered_at for row in _rows(service).values()} == {None}
    assert {chosen, *model_hub_fixed_menu_ids(backend)} <= _rows(service).keys()
    assert asyncio.run(native.router.resolve(backend, chosen)).runtime_model == chosen
    assert service._background_discovery_due(service.store.load().sources[0], service.now()) <= service.now()

    native.cli.lists("newer-still")
    asyncio.run(service._refresh_due_sources())
    assert [row.id for row in _rows(service).values() if row.discovered_at] == ["newer-still"]
    # A name left from the sign-in before is kept, but only what this one listed is put on the menu.
    assert _menu(service, backend).count(chosen) == 1 and "newer-still" in _menu(service, backend)


@pytest.mark.parametrize("native", VENDORS, indirect=True)
def test_a_name_enters_the_menu_only_because_the_cli_lists_it(native, monkeypatch):
    service, backend = native.service, native.backend
    config = service._clone_config(service.store.load())
    [source], agent = config.sources, config.agents[backend]
    guess = {"claude": "claude-opus-9-8", "codex": "gpt-9-guess"}[backend]
    dated = source.last_discovered_at
    for name, provenance in ((guess, "discovered"), ("typed-by-hand", "manual"),
                             ("taken-off-the-menu", "discovered"), ("taken-off-the-source", "discovered")):
        source.models.append(ModelHubModelConfig(
            id=name, provenance=provenance, discovered_at=dated if provenance == "discovered" else None,
            retired=True if name == "taken-off-the-source" else None))
    agent.removed_model_ids.append("taken-off-the-menu")
    asyncio.run(service._save_config(config))
    before = _menu(service, backend)

    # models.dev knowing the guess is no reason either; a name its vendor retired stays out wherever it is read.
    described = {"tool_call": True, "modalities": {"input": ["text"], "output": ["text"]}}
    service.models_dev_catalog = lambda: {VENDORS[backend]: {"models": {guess: described}}}
    retired = service._withdrawn_builtin_model_ids
    monkeypatch.setattr(service, "_withdrawn_builtin_model_ids", lambda of: retired(of) | {"retired-by-its-vendor"})

    native.cli.lists("typed-by-hand", "taken-off-the-menu", "taken-off-the-source", "retired-by-its-vendor")
    asyncio.run(service.refresh_source(SOURCE))
    asyncio.run(service.backfill_subscription_models())

    assert [name for name in _menu(service, backend) if name not in before] == ["typed-by-hand"]
    # Asking a CLI is no reason to touch the engine.
    assert service.adapter.synced == []


@pytest.mark.parametrize("native", VENDORS, indirect=True)
def test_what_models_dev_says_of_a_name_the_cli_lists_reaches_the_menu(native, monkeypatch):
    service, backend, names = native.service, native.backend, NEW[native.backend]
    chat = {"tool_call": True, "modalities": {"input": ["text"], "output": ["text"]}}
    monkeypatch.setattr("vibe.models_dev_catalog.cached_models_dev_catalog", lambda **_: {
        "a-reseller": {"models": {name: {**chat, "limit": {"context": 1000, "output": 100}} for name in names}},
        VENDORS[backend]: {"models": {name: {**chat, "limit": {"context": 321000, "output": 4000}} for name in names}}})
    native.cli.lists(*names)
    asyncio.run(service.refresh_source(SOURCE))
    rows = {row.id: row for row in service.store.load().agents[backend].models}
    for name in names:
        assert (rows[name].models_dev_id, rows[name].context_window) == (f"{VENDORS[backend]}/{name}", 321000)


@pytest.mark.parametrize("native", ["claude"], indirect=True)
@pytest.mark.parametrize("account", [
    {}, {"apiProvider": "bedrock"}, {"apiKeySource": "x"}, {"tokenSource": "CLAUDE_CODE_OAUTH_TOKEN"},
    {"subscriptionType": "Claude API"},
])
def test_an_answer_from_another_credential_is_not_this_sources(native, account):
    native.cli.account = {**native.cli.account, **account} if account else {}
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
        return {"gpt-9": None}

    service.ask_source_cli = answer
    with pytest.raises(ModelHubError):
        asyncio.run(service.refresh_source(SOURCE))
    assert "gpt-9" not in _rows(service)


@pytest.mark.parametrize("native", ["claude"], indirect=True)
def test_a_cli_that_does_not_answer_holds_up_neither_a_turn_nor_a_sign_in(native, monkeypatch):
    service, asked, ended = native.service, [], []

    async def silence(*_):
        asked.append(True)
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(True)

    monkeypatch.setattr("core.native_inventory_refresh.discover", silence)

    class Login(OAuthAdapter):
        async def start_reauth(self, *args, **kwargs):
            # Its CLI is gone before the sign-in starts one. One that asks now, whatever it had checked before, waits.
            assert ended == [True]
            late = asyncio.create_task(service._discover(service.store.load().sources[0]))
            await asyncio.sleep(1)
            assert len(asked) == 1
            late.cancel()
            await asyncio.wait({late})
            return await super().start_reauth(*args, **kwargs)

    service.native_oauth_adapter = Login()

    async def meanwhile():
        asking = asyncio.create_task(service.refresh_source(SOURCE))
        while not asked:
            await asyncio.sleep(0.01)
        await asyncio.wait_for(service._mutation_lock.acquire(), timeout=1)
        service._mutation_lock.release()
        await asyncio.wait_for(service.reauth_source(SOURCE, {"acknowledge_irreversible": True}), timeout=5)
        with pytest.raises(ModelHubError):
            await asking

    asyncio.run(asyncio.wait_for(meanwhile(), timeout=30))


@pytest.mark.parametrize("native", ["claude"], indirect=True)
def test_a_sign_in_never_waits_under_the_hubs_lock_for_a_cli_that_does_not_end(native, monkeypatch):
    service, asked = native.service, []
    monkeypatch.setattr("core.backend_restart._LISTING_ENDS_WITHIN_SECONDS", 0.5)

    class Login(OAuthAdapter):
        async def start_reauth(self, *args, **kwargs):
            (await NativeCredentialLease(("claude",)).claim()).release()  # As the real one does, under the Hub's lock.
            return await super().start_reauth(*args, **kwargs)

    service.native_oauth_adapter = Login()

    async def meanwhile():
        ends = asyncio.Event()

        async def silence(*_):
            asked.append(True)
            try:
                await asyncio.Event().wait()
            finally:
                await finish_native_operation(ends.wait())

        monkeypatch.setattr("core.native_inventory_refresh.discover", silence)
        asking = asyncio.create_task(service.refresh_source(SOURCE))
        while not asked:
            await asyncio.sleep(0.01)
        signing_in = asyncio.create_task(service.reauth_source(SOURCE, {"acknowledge_irreversible": True}))
        while not signing_in.done():
            await asyncio.wait_for(service._mutation_lock.acquire(), timeout=0.2)
            service._mutation_lock.release()
            await asyncio.sleep(0.02)
        with pytest.raises(ModelHubError, match="migration_native_busy"):
            await signing_in
        ends.set()
        with pytest.raises(ModelHubError):
            await asking
        assert (await service.reauth_source(SOURCE, {"acknowledge_irreversible": True}))["flow"]

    asyncio.run(asyncio.wait_for(meanwhile(), timeout=30))


@pytest.fixture
def direct(request, tmp_path, monkeypatch):
    """A person who uses the CLI Directly, signed in to a subscription."""
    backend = request.param
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    native_cli = _NativeCli(backend, tmp_path, monkeypatch)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "native"))
    (tmp_path / "native/.claude.json").write_text(json.dumps({"oauthAccount": {
        "accountUuid": "account-a", "organizationUuid": "organization-a", "emailAddress": "fixture@example.invalid",
        "organizationName": "Fixture"}}))
    config = V2Config.default()
    config.model_hub.agents[backend].mode = "direct"
    settings = getattr(config.agents, backend)
    settings.enabled, settings.cli_path = True, str(native_cli.binary)
    config.save()
    refresh = NativeInventoryRefresh(SimpleNamespace(
        agent_service=SimpleNamespace(is_backend_ready=lambda _: True),
        agent_auth_service=SimpleNamespace(_disconnect_claude_probe_client=AsyncMock()),
    ))
    return SimpleNamespace(
        backend=backend, cli=native_cli, home=tmp_path / "native",
        menu=lambda: [entry["value"] for entry in api.route_menu_options(backend)["models"]],
        ask=lambda: asyncio.run(refresh._refresh(V2Config.load(), backend, None)),
        renew=refresh.attempts.clear,
    )


@pytest.mark.parametrize(("direct", "name"), [(b, n) for b, names in NEW.items() for n in names], indirect=["direct"])
def test_a_model_only_the_cli_lists_is_on_the_direct_menu(direct, name):
    before = direct.menu()
    assert name not in before
    # Nobody states what it takes yet: the effort a person chose is sent as chosen.
    assert normalize_claude_reasoning_effort("max", api.direct_reasoning_efforts(direct.backend, name)) == "max"

    direct.cli.lists(name, supportedEffortLevels=["high", "persistent"],
                     supported_reasoning_levels=[{"effort": "high"}, {"effort": "persistent"}])
    direct.ask()

    # Claude Code recommends a few of the models an account may run; Codex lists them all.
    assert direct.menu() == [name, *(before if direct.backend == "claude" else ())]
    assert api.direct_reasoning_efforts(direct.backend, name) == ["high", "persistent"]
    set_removed(direct.backend, name, True)  # Off the menu is not forgotten: a Session on it keeps its effort.
    assert name not in direct.menu()
    assert api.direct_reasoning_efforts(direct.backend, name) == ["high", "persistent"]

    direct.cli.lists(name, supportedEffortLevels=[], supported_reasoning_levels=[])
    direct.renew()
    direct.ask()
    assert api.direct_reasoning_efforts(direct.backend, name) == []  # "None at all" is a statement.


@pytest.mark.parametrize("direct", ["claude"], indirect=True)
def test_another_claude_account_never_sees_this_ones_models(direct):
    direct.cli.lists("claude-opus-9-9")
    direct.ask()
    assert "claude-opus-9-9" in direct.menu()
    state = direct.home / ".claude.json"
    signed_in = state.read_text()
    for other in (signed_in.replace("organization-a", "organization-b"), "{}", signed_in[:-9]):
        state.write_text(other)  # Another account, signed out, half written.
        assert "claude-opus-9-9" not in direct.menu()


@pytest.mark.parametrize("direct", ["claude"], indirect=True)
@pytest.mark.parametrize("elsewhere", ["answer", "settings", "legacy"])
def test_an_answer_counts_only_for_the_profile_that_gave_it(direct, elsewhere):
    if elsewhere == "answer":
        direct.cli.account["organization"] = "Another"
    elif elsewhere == "settings":  # Claude Code would be started on this profile, and we would read the other.
        (direct.home / "settings.json").write_text(json.dumps({"env": {"CLAUDE_CONFIG_DIR": "/elsewhere"}}))
    else:
        (direct.home / ".config.json").write_text("{}")
    direct.cli.lists("claude-opus-9-9")
    direct.ask()
    (direct.home / "settings.json").unlink(missing_ok=True)
    (direct.home / ".config.json").unlink(missing_ok=True)
    assert "claude-opus-9-9" not in direct.menu()


@pytest.mark.parametrize("direct", ["claude"], indirect=True)
def test_a_selector_takes_the_efforts_of_the_model_it_stands_for(direct):
    before = direct.menu()
    rows = [
        {"value": "opus", "resolvedModel": "claude-opus-9-9", "supportedEffortLevels": ["high", "persistent"]},
        {"value": "opus[1m]", "resolvedModel": "claude-opus-9-9[1m]"},  # Says nothing, which takes nothing back.
        {"value": "sonnet", "resolvedModel": " "},  # Names no model, which spoils nobody else's answer.
        {"value": "default"},
    ]
    for answer in (rows, rows[::-1]):
        direct.cli.answer.write_text(json.dumps({"models": answer}))
        direct.renew()
        direct.ask()
        assert direct.menu() == ["claude-opus-9-9", *before]
        for name in ("opus", "opus[1m]", "claude-opus-9-9"):
            assert api.direct_reasoning_efforts("claude", name) == ["high", "persistent"]


def test_a_name_our_own_list_only_mentions_states_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    V2Config.default().save()
    monkeypatch.setattr("vibe.backend_model_catalog.load_catalog_models", lambda: ["claude-opus-5-99"])
    assert "claude-opus-5-99" in [entry["value"] for entry in api.route_menu_options("claude")["models"]]
    assert api.direct_reasoning_efforts("claude", "claude-opus-5-99") is None
    assert "max" in api.direct_reasoning_efforts("claude", "claude-opus-5-5")
    remote = {"backends": {"claude": {"models": [
        {"id": "claude-plain-1", "reasoning_efforts": []}, {"id": "claude-new-1"},
        {"id": "claude-opus-5-5", "reasoning_efforts": []}, {"id": "claude-sonnet-5-5"}]}}}
    monkeypatch.setattr("vibe.backend_model_catalog.load_cached_remote_catalog", lambda **_: remote)
    offered = {entry["value"]: entry["reasoning_efforts"] for entry in api.route_menu_options("claude")["models"]}
    for name in ("claude-plain-1", "claude-opus-5-5"):  # Stated to take none, whatever an older list of ours says.
        assert api.direct_reasoning_efforts("claude", name) == []
        assert offered[name] == []
    assert api.direct_reasoning_efforts("claude", "claude-new-1") is None and offered["claude-new-1"]
    assert "high" in api.direct_reasoning_efforts("claude", "claude-sonnet-5-5")  # Mentioned only, which takes nothing back.


@pytest.mark.parametrize("backend", VENDORS)
def test_a_new_family_is_its_vendors_where_that_vendors_subscription_lists_it(tmp_path, monkeypatch, backend):
    """Two witnesses say who made a model our map cannot place: a vendor's own subscription, and its own description."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    vendor, claude = VENDORS[backend], "claude-opus-9-9"
    google = _source("src_google0001", (claude,), kind="subscription", vendor="gemini")
    own = _source("src_vendor0001", ("known-before",), kind="subscription", vendor=vendor)
    key = _source("src_apikey0001", ("gust-1",), vendor=vendor)
    config = _config([google, own, key])
    config.agents["vibey"] = ModelHubAgentSupplyConfig.default("vibey", mode="hub")
    for name in (backend, "vibey"):
        config.agents[name].mode, config.agents[name].sources.order = "hub", [google.id, own.id, key.id]
    service, store, _ = _service(tmp_path, config)
    chat = {"tool_call": True, "modalities": {"input": ["text"], "output": ["text"]}}
    service.models_dev_catalog = lambda: {
        "a-reseller": {"models": {name: {**chat, "name": "Resold"} for name in ("zephyr-1", "gust-1", "resold-1")}},
        vendor: {"models": {"zephyr-1": {**chat, "name": "Zephyr"}, "gust-1": chat}},
        "anthropic": {"models": {claude: chat, **({"zephyr-1": {**chat, "name": "Zephyr"}} if backend == "claude" else {})}},
        "google": {"models": {claude: chat}},
    }
    assert service.agent_model_candidates("vibey")["new_model_ids"] == []

    before = _menu(service, backend)
    for listing in store.load().sources[:2]:
        listing.models += [ModelHubModelConfig(id=name, provenance="discovered") for name in ("zephyr-1", "resold-1")]
    assert service.agent_model_candidates("vibey")["new_model_ids"] == ["zephyr-1"]
    asyncio.run(service.backfill_subscription_models())
    # On its maker's own menu, and on nobody's for a name only a reseller describes, a key lists, or another vendor made.
    added = {name for name in _menu(service, backend) if name not in before}
    assert added == {"zephyr-1", *([claude] if backend == "claude" else [])}
    [row] = [row for row in store.load().agents[backend].models if row.id == "zephyr-1"]
    assert (row.models_dev_id, row.display_name) == (f"{vendor}/zephyr-1", "Zephyr")



@pytest.mark.parametrize("listed_by, described_by, maker", [
    ({"openai"}, ("a-reseller", "openai"), "openai"),
    ({"google", "openai"}, ("a-reseller", "openai"), "openai"),
    (set(), ("a-reseller", "openai"), None),  # Only a key lists it.
    ({"openai"}, ("a-reseller",), None),
    ({"openrouter"}, ("openrouter", "openai"), None),
    ({"anthropic", "openai"}, ("anthropic", "openai"), None),  # Two that could both have made it.
    ({"anthropic", "openai"}, ("openai", "anthropic"), None),
])
def test_a_new_familys_maker_is_the_one_vendor_that_lists_and_describes_it(listed_by, described_by, maker):
    chat = {"tool_call": True, "modalities": {"input": ["text"], "output": ["text"]}}
    # A family our map knows keeps its maker, behind a prefix and in capitals too.
    known = ("claude-opus-9-9", "router/claude-opus-9-9", "router/CLAUDE-opus-9-9")
    catalog = {vendor: {"models": dict.fromkeys(("zephyr-1", *known), chat)} for vendor in described_by}
    listing = dict.fromkeys(("zephyr-1", *known), listed_by)
    found = models_dev_metadata_matches(listing, catalog, listed_by=listing)
    assert (found["zephyr-1"]["provider_id"] if found["zephyr-1"]["first_party"] else None) == maker
    assert {name: found[name] for name in known} == models_dev_metadata_matches(known, catalog)


@pytest.mark.parametrize("listing", ["a guess stored for a CLI", "retired while models.dev was read"])
def test_only_a_listing_that_still_stands_puts_a_new_family_on_a_menu(tmp_path, monkeypatch, listing):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    guess = listing.startswith("a guess")
    google = _source("src_google0001", ("zephyr-1",), kind="subscription", vendor="gemini")
    own = _source("src_vendor0001", ("zephyr-1",), kind="subscription", vendor="openai",
                  **({"channel": "native_cli", "credential_ref": None, "status": "active"} if guess else {}))
    own.models[0].discovered_at = own.last_discovered_at = "2026-12-01T00:00:00Z"
    config = _config([google, own])
    config.agents["codex"].mode, config.agents["codex"].sources.order = "hub", [google.id, own.id]
    service, store, _ = _service(tmp_path, config)

    def catalog():
        if not guess:
            later = service._clone_config(store.load())
            later.sources[1].models[0].retired = True
            store.save(later)
        return {"openai": {"models": {"zephyr-1": {
            "tool_call": True, "modalities": {"input": ["text"], "output": ["text"]}}}}}

    service.models_dev_catalog = catalog
    before = _menu(service, "codex")
    asyncio.run(service.backfill_subscription_models())
    assert _menu(service, "codex") == before


def test_a_new_familys_limits_are_its_present_vendors(tmp_path, monkeypatch):
    """A row's limits are filled once, so a vendor that stopped listing the model meanwhile does not state them."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    first = _source("src_vendor0001", ("zephyr-1",), kind="subscription", vendor="openai")
    then = _source("src_vendor0002", ("claude-opus-9-9",), kind="subscription")
    config = _config([first, then])
    config.agents["codex"].models.append(ModelHubBackendModelConfig(id="zephyr-1", origin="provider"))
    service, store, _ = _service(tmp_path, config)
    chat = {"tool_call": True, "modalities": {"input": ["text"], "output": ["text"]}}

    def catalog():
        later = service._clone_config(store.load())
        later.sources[0].models[0].retired = True
        later.sources[1].models.append(ModelHubModelConfig(id="zephyr-1", provenance="discovered"))
        store.save(later)
        service.models_dev_catalog = lambda: described
        return described

    described = {"openai": {"models": {"zephyr-1": {**chat, "limit": {"context": 256000, "output": 64000}}}},
                 "anthropic": {"models": {"zephyr-1": {**chat, "limit": {"context": 32000, "output": 4000}}}}}
    service.models_dev_catalog = catalog
    asyncio.run(service.backfill_models_dev_limits())
    asyncio.run(service.backfill_models_dev_limits())
    [row] = [row for row in store.load().agents["codex"].models if row.id == "zephyr-1"]
    assert (row.models_dev_id, row.context_window, row.max_output_tokens) == ("anthropic/zephyr-1", 32000, 4000)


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


def test_vibey_budgets_a_model_nobody_describes_with_the_length_its_source_lists(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    first, second = (_source(sid, ("already-there",), vendor="openai") for sid in ("src_key000001", "src_key000002"))
    config = _config([first, second])
    config.enabled = True
    config.agents["vibey"] = agent = ModelHubAgentSupplyConfig.default("vibey", mode="hub")
    agent.sources.order = [first.id, second.id]
    agent.models = [ModelHubBackendModelConfig(id=name, origin="provider", context_window=length) for name, length in (
        ("zephyr-1", None), ("routed-1", None), ("silent-1", None), ("tiny-1", None), ("sized-1", 50_000))]
    agent.routes["routed-1"] = ModelHubRouteConfig((ModelHubRouteHopConfig(second.id, "zephyr-1"),))
    adapter = FakeAdapter()
    service, store, _ = _service(tmp_path, config, adapter)

    def lists(source, **lengths):
        async def stated(*_args, **_kwargs):
            return [DiscoveredModel(id=name, context_window=lengths.get(name.replace("-", "_")))
                    for name in ("zephyr-1", "routed-1", "silent-1", "tiny-1", "sized-1")]

        monkeypatch.setattr(adapter, "discover_models", stated)
        asyncio.run(service.refresh_source(source.id))

    def budget(name, of=None):
        async def describe():
            gateway = ModelHubTurnGateway(of or service)
            try:
                router = ModelHubRuntimeRouter(service=of or service, turn_gateway=gateway)
                return await router.describe_vibey_request(name)
            finally:
                await gateway.close()

        return asyncio.run(describe()).context_window

    lists(first, zephyr_1=1_000_000, routed_1=1_000_000, sized_1=90_000, tiny_1=4_096)
    lists(second, zephyr_1=32_000)
    # The source and the model that serve the Turn decide, whatever else goes by the same name. A length in which
    # Vibey could not say a word is no length.
    assert {name: budget(name) for name in ("zephyr-1", "routed-1", "silent-1", "tiny-1", "sized-1")} == {
        "zephyr-1": 1_000_000, "routed-1": 32_000, "silent-1": None, "tiny-1": None, "sized-1": 50_000}
    # Nothing of it is in the config, which an earlier release reads too; a restart finds it again.
    assert "1000000" not in json.dumps(store.load().to_payload())
    assert budget("zephyr-1", _service(tmp_path, store.load(), FakeAdapter())[0]) == 1_000_000
    # A new listing replaces the old one, also where nothing else changed; one that is refused does not.
    lists(first, zephyr_1=200_000)
    assert budget("zephyr-1") == 200_000

    async def twice_the_same(*_args, **_kwargs):
        return [DiscoveredModel(id="zephyr-1", context_window=9_000), DiscoveredModel(id=" zephyr-1 ", context_window=8_000)]

    async def again(*_args, **_kwargs):
        return [DiscoveredModel(id=model.id, context_window=300_000) for model in store.load().sources[0].models]

    for listing in (again, twice_the_same):
        monkeypatch.setattr(adapter, "discover_models", listing)
        asyncio.run(service._refresh_source_in_background(first.id))
        assert budget("zephyr-1") == 300_000
    with patch("core.handlers.model_hub.member_declarations.write_state_document") as written:
        monkeypatch.setattr(adapter, "discover_models", again)
        asyncio.run(service._refresh_source_in_background(first.id))
    assert not written.called and budget("zephyr-1") == 300_000
    # Where the new lengths cannot be kept, the old ones go; another key has yet to list anything.
    with patch("core.handlers.model_hub.member_declarations.write_state_document", side_effect=OSError):
        lists(first, zephyr_1=100_000)
    assert budget("zephyr-1") is None
    lists(first, zephyr_1=100_000)
    store.load().sources[0].credential_ref = "cred_another"
    assert budget("zephyr-1") is None


def test_a_newly_connected_source_states_its_lengths_at_once(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    adapter = FakeAdapter()
    adapter.observation = SourceObservation(
        outcome=ObservationOutcome.OBSERVED, reachable=True, authenticated=True, protocol="openai_chat",
        discovery=ObservationDiscovery.SUCCEEDED, models=(DiscoveredModel(id="zephyr-1", context_window=32_000),))
    service, store, _ = _service(tmp_path, ModelHubConfig(), adapter)
    asyncio.run(service.create_source({
        "kind": "api_key", "vendor": "custom", "base_url": "https://relay.example/v1", "key": "sk-test-lengths",
        "protocol": "openai_chat"}))
    [source] = store.load().sources
    assert listed_context(source, "zephyr-1") == 32_000
    assert [path.stem for path in (tmp_path / "avibe").rglob("listed-context/*")] == [source.id]
    adapter.revoke_error = True  # A removal that fails is taken back, with all that is known of the source.
    with pytest.raises(ModelHubError):
        asyncio.run(service.delete_source(source.id, force=True))
    assert listed_context(store.load().sources[0], "zephyr-1") == 32_000
    adapter.revoke_error = False
    asyncio.run(service.delete_source(source.id, force=True))
    assert not list((tmp_path / "avibe").rglob("listed-context/*"))


@pytest.mark.usefixtures("in_process_cli_control")
@pytest.mark.parametrize("states_none", [False, True])
def test_a_level_nobody_states_is_the_persons_to_choose(tmp_path, monkeypatch, capsys, states_none):
    """A Vibey menu shows only stated levels, and refuses only where the model is stated to take none."""
    engine = _setup(monkeypatch, tmp_path)
    source, name = _source("src_key000001", ("zephyr-1", "other")), "zephyr-1"
    config = _config([source])
    agent = config.agents["vibey"] = ModelHubAgentSupplyConfig.default("vibey", mode="hub")
    agent.sources.order = [source.id]
    agent.models = [
        ModelHubBackendModelConfig(id=name, origin="provider", supports_reasoning=False if states_none else None),
        ModelHubBackendModelConfig(id="other", origin="provider")]
    service, _, _ = _service(tmp_path, config)

    entry = next(row for row in api._hub_route_menu(service.get_agent_sources("vibey")) if row["value"] == name)
    assert entry["reasoning_efforts"] == [] and entry.get("efforts_unstated", False) is not states_none
    _seed(engine, "sesaaa", model="earlier", effort=None)
    with patch.object(lent, "model_hub_service", service):
        code, payload = _run(cli.cmd_session_update, [
            "session", "update", "--session-id", "sesaaa", "--model", name, "--reasoning-effort", "high"], capsys)
        # An Agent's own model and level were chosen together; the level it keeps for another model was not.
        controller = _StubController(platform="avibe", ack_mode="reaction", typing_result=True)
        controller.model_hub_service = service
        inherited = MessageHandler(controller)._inherited_effort_for_model
        kept = [asyncio.run(inherited("vibey", name, "high", own_model=own)) for own in (name, "earlier")]
        # Naming the model it already runs on again is no change, so the level stays.
        _run(cli.cmd_session_update, ["session", "update", "--session-id", "sesaaa", "--model", name], capsys)
        row = _row(engine, "sesaaa")[:2]
        _run(cli.cmd_session_update, ["session", "update", "--session-id", "sesaaa", "--model", "other"], capsys)
    assert (code == 0) is not states_none, payload
    assert row == ((name, None) if states_none else (name, "high"))
    assert _row(engine, "sesaaa")[:2] == ("other", None)
    menu = {"models": [entry, {"value": "other", "reasoning_efforts": [], "efforts_unstated": True}]}
    current = _agent_models_current(SimpleNamespace(model=name, reasoning_effort="high", backend="vibey"), menu)
    assert current["reasoning_effort_valid"] is (False if states_none else None)
    assert current["valid"] is not states_none
    for own, left in ((name, "high"), ("other", None)):  # An Agent's level goes with the Agent's own model.
        writes, _ = _new_session_model_overrides(
            backend="vibey", agent_label="worker", model=name, reasoning_effort=None, help_command="",
            inherited_reasoning_effort="high", inherited_model=own, hub_agent_reader=service.get_agent_sources)
        assert writes.get("reasoning_effort", "high") == (None if states_none else left)
    assert kept == [None if states_none else "high", None]


@pytest.mark.parametrize("backend", VENDORS)
def test_a_new_family_has_its_vendors_price_and_fast_mode(tmp_path, monkeypatch, backend):
    """The same two witnesses as for its menu: a vendor's own subscription lists it, and its own entry prices it."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    vendor, field = VENDORS[backend], {"claude": {"speed": "fast"}, "codex": {"service_tier": "priority"}}[backend]
    # Names of others the vendor's own service may list and even price: a short name of ours, and two placed families.
    others = ("haiku", "gemini-9", "router/grok-9")
    own = _source("src_vendor0001", ("zephyr-1", "resold-1", *others), kind="subscription", vendor=vendor)
    own.models.append(ModelHubModelConfig(id="typed-1", provenance="manual"))
    key = _source("src_apikey0001", ("zephyr-1", "gust-1"), vendor=vendor)

    def entry(price):
        return {"cost": {"input": price, "output": price}, "experimental": {"modes": {"fast": {"provider": {"body": field}}}}}

    catalog = {vendor: {"models": {"zephyr-1": entry(3), "gust-1": entry(5),
                                   **{name: entry(7) for name in (*others, "typed-1")}}},
               "a-reseller": {"models": {name: entry(9) for name in ("zephyr-1", "gust-1", "resold-1")}}}
    cache = models_dev_catalog._cache_path()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"url": models_dev_catalog._models_dev_url(), "catalog": catalog, "fetched_at": time.time()}))

    def price(name):
        found = load_price_table(tmp_path).price(name)
        return found.input if found else None

    config = V2Config.default()
    config.save()
    assert price("zephyr-1") is None  # Nobody's subscription lists it.
    config.model_hub.sources = [own, key]
    config.save()
    # The table is kept between reads, and a new listing renews it.
    assert load_price_table(tmp_path) is load_price_table(tmp_path)
    unknown = ("gust-1", "resold-1", "typed-1", *others)
    assert {name: price(name) for name in ("zephyr-1", "zephyr-1-high", *unknown)} == {
        "zephyr-1": 3, "zephyr-1-high": 3, **dict.fromkeys(unknown)}

    fast = FastModeCatalog.from_models_dev(catalog, load_model_vendor_map())
    assert {(source.kind, name): fast.body_for(source, name, source.protocol)
            for source in (own, key) for name in ("zephyr-1", *unknown)
            if name != "haiku" and fast.body_for(source, name, source.protocol)
            } == {("subscription", "zephyr-1"): field}

    # A price asked of a config that cannot be read is what the table alone knows, and nothing is written for it.
    path = config_paths.get_config_path()
    path.write_text("{")
    before = sorted(path.parent.iterdir())
    assert price("zephyr-1") is None and sorted(path.parent.iterdir()) == before
