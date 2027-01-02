from __future__ import annotations

import ast
import asyncio
import copy
import inspect
import io
import json
import re
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import pytest
from jsonschema import Draft7Validator, FormatChecker
from referencing import Registry, Resource

from config.v2_config import (
    MODEL_HUB_BACKENDS,
    ModelHubAgentSupplyConfig,
    ModelHubBackendModelConfig,
    ModelHubConfig,
    ModelHubModelConfig,
    ModelHubRouteConfig,
    ModelHubRouteHopConfig,
    ModelHubSourceConfig,
    ModelHubSourceStateConfig,
)
from core.agent_auth_service import BackendLoginInProgressError
from core.backend_restart import NativeMigrationBlockedError
from core.handlers.model_hub.adapter import (
    ApiKeyModelsCheck,
    DiscoveredModel,
    EngineEnsureResult,
    EngineHealth,
    EngineStatus,
    ObservationDiscovery,
    ObservationOutcome,
    OAuthFlowState,
    OAuthSubmissionRejectedError,
    RawCallOutcome,
    RawOutcomeKind,
    RetainedMaterialDisposition,
    RuntimePlatformUnsupportedError,
    SearchCredentialCheck,
    MODEL_PROTOCOLS,
    SourceObservation,
)
from core.handlers.model_hub.catalog_admission import admissible_backend_model
from core.handlers.model_hub.errors import ModelDiscoveryError
from core.handlers.model_hub.pricing import PriceTable
from core.handlers.model_hub.identifiers import canonical_model_id, usage_ledger_key
from core.handlers.model_hub.events import BoundedEventLog, ResolutionEvent
from core.handlers.model_hub.oauth import (
    NativeOAuthSourceStatus,
    OAuthFlowRegistry,
)
from core.handlers.model_hub.provenance import BoundedProvenanceStore
from core.handlers.model_hub.revocations import CredentialRevocationJournal
from core.handlers.model_hub.stream_wire import ProtocolUsageReport
from core.handlers.model_hub.usage import BoundedUsageLedger
from core.handlers.model_hub.service import (
    CONTRACT_VERSION,
    ModelHubError,
    ModelHubService,
    create_default_service,
    seeded_source_name,
)
from tests.scenario_harness.model_hub import separate_asyncio_timeout
from tests.ui_server_test_helpers import (
    _save_config,
    csrf_headers,
    remote_peer,
    remote_session_cookie,
    save_config,
)
from vibe import backend_model_catalog, remote_access, ui_server
from vibe.i18n import t as i18n_t
from vibe.model_hub_client import ModelHubRemoteService, _decode
from vibe.model_hub_runtime.api_key_vendors import api_key_vendor_catalog
from vibe.model_hub_runtime.state import EngineStateError, _validate_source_target
from vibe.ui_server import app

CONTRACTS = Path("docs/plans/model-hub-contracts")
SOURCE_EDIT_VALIDATION_CASES = json.loads(
    Path("tests/fixtures/model_hub_source_edit_validation.json").read_text(encoding="utf-8")
)


@pytest.fixture(autouse=True)
def _use_default_model_hub_release_environment(monkeypatch):
    monkeypatch.delenv("VIBE_MODEL_HUB_ENABLED", raising=False)


@pytest.fixture(autouse=True)
def _seed_default_state_database(request, tmp_path, sqlite_db_factory):
    """Give this module's default state database the pre-migrated head.

    The shared seeder decides from a module's own source whether it reaches
    default SQLite state, and skips one that never names it. Nothing here does:
    the database is reached through ``config.save()`` and the routes under test,
    so the skip was a false negative and every case in this file replayed the
    whole migration chain to arrive at the same empty head. Seeded through the
    same factory the shared fixture uses, at the isolated home it creates, so
    the template and the per-test copy keep their single owner.
    """

    if request.node.get_closest_marker("no_sqlite_template"):
        return
    sqlite_db_factory(tmp_path / "home" / ".avibe" / "state" / "vibe.sqlite")


def _schema(name: str) -> dict:
    return json.loads((CONTRACTS / name).read_text(encoding="utf-8"))


API_RESPONSE_CONTRACT = _schema("api-response.schema.json")
API_RESPONSE_ROUTES = API_RESPONSE_CONTRACT["x-model-hub-routes"]
API_RESPONSE_EXERCISES = [
    (route, exercise) for route in API_RESPONSE_ROUTES for exercise in route.get("exercises", [route.get("exercise")])
]
CATALOG_API_KEY_SOURCE_CASES = tuple(
    pytest.param(entry.id, entry.label, entry.protocol, id=entry.id) for entry in api_key_vendor_catalog()
)


def _assert_valid(name: str, payload: dict) -> None:
    errors = sorted(
        Draft7Validator(
            _schema(name),
            registry=_api_response_registry(),
            format_checker=FormatChecker(),
        ).iter_errors(payload),
        key=lambda error: list(error.path),
    )
    assert not errors, [error.message for error in errors]


class MemoryStore:
    def __init__(self):
        self.config = ModelHubConfig(
            agents={
                backend: ModelHubAgentSupplyConfig.default(backend, mode="hub")
                for backend in ("claude", "codex", "opencode")
            }
        )
        self.requested_models = {}
        self.recovery = False

    def load(self):
        return self.config

    def save(self, config):
        self.config = config

    def mutate(self, mutator):
        config = copy.deepcopy(self.config)
        if mutator(config):
            self.save(config)

    def ensure_writable(self):
        if self.recovery:
            raise ModelHubError("config_recovery", status=409)

    def requested_model(self, backend):
        return self.requested_models.get(backend, "")


class FakeInvokeHandle:
    def __init__(self, outcome):
        self._outcome = outcome

    @property
    def stream(self):
        return None

    @property
    def observed(self):
        return None

    async def outcome(self):
        return self._outcome

    async def close_stream(self):
        pass


class FakeAdapter:
    def __init__(self):
        self.secret_lengths = []
        self.revoked = []
        self.cancelled = []
        self.synced = []
        self.flows = {}
        self.fail_sync = False
        self.fail_cancel = False
        self.native_signed_in = True
        self.native_account_label = None
        self.oauth_start_calls = []
        self.orphan_cleanup_calls = []
        self.orphan_cleanup_succeeds = False
        self.cancel_disposition = RetainedMaterialDisposition.NONE
        self.start_calls = 0
        self.stop_runtime_calls = 0
        self.install_calls = 0
        self.ensure_calls: list[bool] = []
        self.ensure_offline_calls: list[bool] = []
        self.credential_count = 0
        self.observation: SourceObservation | None = None
        self.observed_protocol_orders: list[tuple[str, ...]] = []
        self.retargeted_credentials: list[tuple[str, str, str, str | None, str]] = []
        self.refreshable_credential_refs: set[str] = set()
        self.discovery_credential_refs: list[str] = []
        self.search_check_outcome = "unknown"

    async def ensure_installed(self, *, force=False, offline=False):
        self.ensure_calls.append(force)
        self.ensure_offline_calls.append(offline)
        return EngineEnsureResult(
            status=await self.status(),
            changed=force,
        )

    async def install(self):
        self.install_calls += 1
        return await self.status()

    async def recover_installation(self):
        return await self.status()

    async def start(self):
        self.start_calls += 1
        return await self.status()

    async def stop_runtime(self):
        self.stop_runtime_calls += 1
        return EngineStatus(
            health=EngineHealth.NOT_STARTED,
            installed_version="v7.2.95",
            verified=True,
            listen_host="127.0.0.1",
            listen_port=None,
            last_check_iso="2026-07-23T03:40:00+00:00",
        )

    async def stop(self):
        return None

    async def status(self):
        return EngineStatus(
            health=EngineHealth.OK,
            installed_version="v7.2.95",
            verified=True,
            listen_host="127.0.0.1",
            listen_port=15220,
            last_check_iso="2026-07-23T03:40:00+00:00",
        )

    async def gateway_token(self):
        return "local-gateway-test-token"

    async def provision_credential(self, vendor, protocol, secret, base_url):
        self.secret_lengths.append(len(secret))
        self.credential_count += 1
        return f"cred_test{self.credential_count:03d}"

    async def retarget_api_key_credential(
        self,
        credential_ref,
        vendor,
        protocol,
        base_url,
    ):
        self.credential_count += 1
        replacement_ref = f"cred_test{self.credential_count:03d}"
        self.retargeted_credentials.append((credential_ref, vendor, protocol, base_url, replacement_ref))
        return replacement_ref

    async def credential_supports_refresh(self, credential_ref):
        return credential_ref in self.refreshable_credential_refs

    async def credential_auth_scheme(self, credential_ref):
        return None

    async def provision_transient_credential(self, vendor, secret, base_url):
        self.secret_lengths.append(len(secret))
        self.credential_count += 1
        return f"cred_test{self.credential_count:03d}"

    async def check_search_credential(self, credential_ref, catalog):
        return SearchCredentialCheck(self.search_check_outcome)

    async def revoke_credential(self, credential_ref):
        self.revoked.append(credential_ref)

    async def revoke_api_key_credential(self, credential_ref):
        await self.revoke_credential(credential_ref)

    async def revoke_search_credential(self, credential_ref):
        await self.revoke_api_key_credential(credential_ref)

    async def cleanup_orphaned_oauth_material(self, credential_ref):
        self.orphan_cleanup_calls.append(credential_ref)
        return self.orphan_cleanup_succeeds

    async def sync_sources(self, bindings):
        self.synced.append(tuple(bindings))
        if self.fail_sync:
            raise RuntimeError("upstream failure with sk-secret-material")

    async def discover_models(self, vendor, protocol, base_url, credential_ref, *, start_engine=True):
        self.discovery_credential_refs.append(credential_ref)
        return (
            DiscoveredModel(id="claude-opus-4-6"),
            DiscoveredModel(id="claude-sonnet-4-6"),
        )

    async def check_api_key_models(
        self, vendor, protocol, base_url, *, secret=None, credential_ref=None, timeout,
    ):
        try:
            models = await asyncio.wait_for(
                self.discover_models(vendor, protocol, base_url, credential_ref), timeout=timeout,
            )
        except ModelDiscoveryError as exc:
            return ApiKeyModelsCheck(authenticated=False if exc.rejected_status is not None else None)
        except (ModelHubError, asyncio.TimeoutError):
            return ApiKeyModelsCheck(authenticated=None)
        return ApiKeyModelsCheck(authenticated=None, models=tuple(models))

    async def observe_source(self, vendor, base_url, credential_ref, protocol_order):
        self.observed_protocol_orders.append(tuple(protocol_order))
        if self.observation is not None:
            return self.observation
        models = await self.discover_models(
            vendor,
            protocol_order[0],
            base_url,
            credential_ref,
        )
        return SourceObservation(
            outcome=ObservationOutcome.OBSERVED,
            reachable=True,
            authenticated=True,
            protocol=protocol_order[0],
            discovery=ObservationDiscovery.SUCCEEDED,
            models=tuple(models),
        )

    async def invoke(self, source_id, model_id, request, stream, origin, *, on_admitted=None):
        if on_admitted is not None:
            on_admitted()
        return FakeInvokeHandle(
            RawCallOutcome(
                kind=RawOutcomeKind.SUCCESS,
                recovery_verified=True,
                http_status=200,
                error_code=None,
                redacted_message=None,
                stream_started=False,
                model_id=model_id,
                source_id=source_id,
            )
        )

    def _flow(self, source_id, flow_id):
        return OAuthFlowState(
            flow_id=flow_id,
            source_id=source_id,
            vendor="anthropic",
            state="awaiting_action",
            auth_url="https://claude.ai/oauth/authorize?test=true",
            device_code=None,
            expects="paste_code",
            instructions_key="models.oauth.claude.paste_code",
            error_key=None,
            expires_at_iso="2026-07-23T04:15:00+00:00",
            credential_ref=None,
        )

    async def start_oauth(self, source_id, vendor):
        self.oauth_start_calls.append((source_id, vendor))
        flow = self._flow(source_id, f"oaf_{len(self.flows) + 1:08d}")
        flow = OAuthFlowState(**{**flow.__dict__, "vendor": vendor})
        self.flows[flow.flow_id] = flow
        return flow

    async def start_reauth(
        self,
        source_id,
        vendor,
        *,
        on_irreversible_start=None,
    ):
        if on_irreversible_start is not None:
            on_irreversible_start()
        return await self.start_oauth(source_id, vendor)

    async def oauth_status(self, flow_id):
        return self.flows[flow_id]

    async def submit_oauth(self, flow_id, value):
        self.secret_lengths.append(len(value))
        flow = OAuthFlowState(**{**self.flows[flow_id].__dict__, "state": "verifying"})
        self.flows[flow_id] = flow
        return flow

    async def cancel_oauth(self, flow_id):
        self.cancelled.append(flow_id)
        if self.fail_cancel:
            raise RuntimeError("temporary engine failure")
        flow = self.flows[flow_id]
        if flow.state not in {"success", "failed", "cancelled"}:
            self.flows[flow_id] = OAuthFlowState(
                **{
                    **flow.__dict__,
                    "state": "cancelled",
                    "retained_material_disposition": self.cancel_disposition,
                    "retained_credential_ref": None,
                }
            )

    def completed_source_status(self, flow_id):
        if flow_id not in self.flows:
            raise KeyError(flow_id)
        return NativeOAuthSourceStatus(
            signed_in=self.native_signed_in,
            account_label=self.native_account_label,
        )


_PRICE_TABLE = PriceTable(
    catalog={"anthropic": {"models": {"claude-opus-5": {"cost": {
        "input": 5, "output": 25, "cache_read": 0.5, "cache_write": 6.25,
    }}}}},
    vendor_map={"families": [{"prefix": "claude-", "vendor_id": "anthropic"}]},
    overrides={},
    price_table_date="2026-07-22",
)


# Hermetic: the default reads the machine's cached models.dev copy.
_MODELS_DEV_CATALOG: dict = {}


def _service(tmp_path, adapter=None):
    store = MemoryStore()
    adapter = adapter or FakeAdapter()
    service = ModelHubService(
        store=store,
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        provenance=BoundedProvenanceStore(tmp_path / "provenance.json"),
        usage=BoundedUsageLedger(
            tmp_path / "usage.json",
            now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
        ),
        native_oauth_adapter=adapter,
        oauth_flows=OAuthFlowRegistry(
            tmp_path / "oauth_flows.json",
            now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
        ),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
        requested_model_override=lambda backend: store.requested_model(backend),
        migration_home=tmp_path / "native-home",
        price_table=lambda: _PRICE_TABLE,
        models_dev_catalog=lambda: _MODELS_DEV_CATALOG,
    )
    return service, store, adapter


def _refresh_fixture_routes(config: ModelHubConfig) -> None:
    by_id = {source.id: source for source in config.sources}
    for backend, agent in config.agents.items():
        agent.sources.order = config.recommended_source_order(backend)
        agent.routes = {model.id: ModelHubRouteConfig() for model in agent.models}
        for source_id in agent.sources.order:
            source = by_id[source_id]
            for model in source.models:
                if agent.menu_kind == "fixed" and model.id not in agent.routes:
                    continue
                if agent.menu_kind == "open" and (agent.menu is None or model.id not in agent.menu.checked):
                    continue
                route = agent.routes.setdefault(model.id, ModelHubRouteConfig())
                route.hops = (*route.hops, ModelHubRouteHopConfig(source.id, model.id))


def _set_claude_route_fixture(
    store: MemoryStore,
    source_ids: tuple[str, ...],
    model_id: str,
) -> tuple[ModelHubRouteHopConfig, ...]:
    sources = [
        ModelHubSourceConfig(
            id=source_id,
            kind="api_key",
            vendor="anthropic",
            display_name=source_id,
            protocol="anthropic",
            supply_channel="hub",
            billing="metered",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[ModelHubModelConfig(id=model_id, provenance="discovered")],
            credential_ref=f"cred_{source_id}",
        )
        for source_id in source_ids
    ]
    hops = tuple(ModelHubRouteHopConfig(source.id, model_id) for source in sources)
    store.config.sources = sources
    store.config.agents["claude"].sources.order = list(source_ids)
    store.config.agents["claude"].routes[model_id] = ModelHubRouteConfig(hops=hops)
    return hops


def test_vibey_route_cache_ttl_persists_30m_and_12h(tmp_path):
    service, store, _ = _service(tmp_path)
    model_id = "gpt-6-astra"
    source = ModelHubSourceConfig(
        id="src_openai001",
        kind="api_key",
        vendor="openai",
        display_name="OpenAI",
        protocol="openai_responses",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id=model_id, provenance="discovered")],
        credential_ref="cred_openai001",
    )
    store.config.sources = [source]
    agent = store.config.agents["vibey"]
    agent.mode = "hub"
    agent.models = [ModelHubBackendModelConfig(id=model_id)]
    agent.sources.order = [source.id]
    service._engine_synced = True

    saved = asyncio.run(service.set_agent_chain(
        "vibey",
        model_id,
        {"hops": [{"source_id": source.id, "model_id": model_id}], "cache_ttl": "30m"},
    ))
    assert saved["chain"]["manual_override"]["cache_ttl"] == "30m"
    assert store.config.agents["vibey"].routes[model_id].cache_ttl == "30m"

    saved = asyncio.run(service.set_agent_chain(
        "vibey",
        model_id,
        {"hops": [{"source_id": source.id, "model_id": model_id}], "cache_ttl": "12h"},
    ))
    assert saved["chain"]["manual_override"]["cache_ttl"] == "12h"
    assert store.config.agents["vibey"].routes[model_id].cache_ttl == "12h"


async def _create_source(service: ModelHubService, payload: dict) -> dict:
    return (await service.create_source(payload))["source"]


def _assert_envelope(payload: dict, *, ok: bool = True):
    assert payload["ok"] is ok
    assert payload["contract_version"] == CONTRACT_VERSION


def _canonical_contract_route(path: str) -> str:
    route_path = path.split("?", 1)[0]
    return re.sub(r"(?:<[^>]+>|\{[^}]+\})", "<param>", route_path)


def _api_response_registry() -> Registry:
    registry = Registry()
    for path in sorted(CONTRACTS.glob("*.schema.json")):
        schema = json.loads(path.read_text(encoding="utf-8"))
        registry = registry.with_resource(
            schema["$id"],
            Resource.from_contents(schema),
        )
    return registry


def _response_validation_error(errors) -> object:
    candidates = []

    def collect(error) -> None:
        candidates.append(error)
        for nested in error.context:
            collect(nested)

    for error in errors:
        collect(error)
    return max(
        candidates,
        key=lambda error: (
            len(error.absolute_path),
            error.validator == "required",
            error.validator == "additionalProperties",
        ),
    )


def _response_error_path(error) -> str:
    path = "$"
    for part in error.absolute_path:
        path += f"[{part}]" if isinstance(part, int) else f".{part}"
    if error.validator == "required":
        missing = re.match(r"'([^']+)' is a required property", error.message)
        if missing is not None:
            path += f".{missing.group(1)}"
    elif error.validator == "additionalProperties":
        unexpected = re.search(r"\('([^']+)' was unexpected\)", error.message)
        if unexpected is not None:
            path += f".{unexpected.group(1)}"
    return path


def _seed_response_conformance_service(tmp_path: Path) -> ModelHubService:
    service, store, _adapter = _service(tmp_path)
    service.migration_home = tmp_path / "native-home"
    sources = [
        ModelHubSourceConfig(
            id="src_conform001",
            kind="api_key",
            vendor="anthropic",
            display_name="Contract source",
            protocol="anthropic",
            supply_channel="hub",
            billing="metered",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[
                ModelHubModelConfig(
                    id="claude-opus-4-6",
                    provenance="discovered",
                ),
                ModelHubModelConfig(
                    id="retire-model",
                    provenance="discovered",
                ),
            ],
            credential_ref="cred_conform001",
        ),
        ModelHubSourceConfig(
            id="src_delete0001",
            kind="api_key",
            vendor="anthropic",
            display_name="Delete candidate",
            protocol="anthropic",
            supply_channel="hub",
            billing="metered",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[],
            credential_ref="cred_delete0001",
        ),
        ModelHubSourceConfig(
            id="src_searchbalance",
            kind="api_key",
            vendor="tavily",
            display_name="Search balance source",
            protocol="search",
            supply_channel="hub",
            billing="metered",
            state=ModelHubSourceStateConfig(
                status="needs_action",
                detail_key="models.source.needs_action.balance_exhausted",
            ),
            models=[],
            credential_ref="cred_searchbalance",
        ),
        ModelHubSourceConfig(
            id="src_subscribe01",
            kind="subscription",
            vendor="anthropic",
            display_name="Subscription source",
            protocol="anthropic",
            supply_channel="hub",
            billing="monthly",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[],
            credential_ref="cred_subscribe01",
        ),
    ]
    store.config.sources = sources
    claude = store.config.agents["claude"]
    claude.sources.order = ["src_conform001"]
    claude.routes["claude-opus-4-6"] = ModelHubRouteConfig(
        hops=(
            ModelHubRouteHopConfig(
                source_id="src_conform001",
                model_id="claude-opus-4-6",
            ),
        )
    )

    event_payload = copy.deepcopy(_schema("resolution-event.schema.json")["examples"][0])
    service.events.append(ResolutionEvent(**event_payload))
    provenance = copy.deepcopy(_schema("turn-provenance.schema.json")["examples"][0])
    provenance["turn_id"] = "turn_contract01"
    service.provenance.put(provenance)
    service.usage.record(
        source_id="src_conform001",
        model_id="claude-opus-4-6",
        usage=ProtocolUsageReport(
            input_tokens=148230,
            cached_input_tokens=96010,
            output_tokens=4120,
        ),
        at=service.now(),
    )
    service.usage.record(
        source_id="src_conform001",
        model_id="claude-opus-4-6",
        usage=None,
        at=service.now(),
    )
    asyncio.run(service.oauth_start({"vendor": "anthropic", "channel": "hub"}))
    service.models_dev_matches = lambda _query: []
    return service


def _as_ui_client(service):
    """Give a controller service the sync/async shape the UI routes are written against.

    The routes call `ModelHubRemoteService`, and one of its reads is deliberately
    async where the service's is sync: `usage_summary` blocks on the lock the
    ledger's writers hold across an fsync, so the RPC hop crosses a thread and the
    UI side awaits rather than occupying a worker. A stub shaped like the service
    instead makes every route look synchronous, which is a shape no deployment
    has — the conformance driver below reported HTTP 500 on a route that works.

    Derived from the client class rather than from a list of method names, so the
    next async-only read is carried without editing this helper.
    """

    class UIClientShape:
        def __getattr__(self, name):
            attribute = getattr(service, name)
            over_the_wire = getattr(ModelHubRemoteService, name, None)
            if not inspect.iscoroutinefunction(over_the_wire) or inspect.iscoroutinefunction(attribute):
                return attribute

            async def awaited(*args, **kwargs):
                return attribute(*args, **kwargs)

            return awaited

    return UIClientShape()


def _remote_model_hub_client(tmp_path, *, role="member", kind="organization", organization_role="member"):
    """Use the real paired-session signature, authorization and CSRF path."""
    config = _save_config(tmp_path, paired=True, instance_kind=kind)
    client = app.test_client()
    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        remote_session_cookie(
            config,
            "model-hub@example.com",
            "model-hub-user",
            role=role,
            access_source="organization_group" if kind == "organization" else "email",
            organization_id="org-model-hub" if kind == "organization" else None,
            organization_member_id="membership-model-hub" if kind == "organization" else None,
            organization_role=organization_role if kind == "organization" else None,
            group_ids=[] if kind == "organization" else None,
        ),
        domain="alex.avibe.bot",
    )
    return client, "https://alex.avibe.bot"


def test_api_response_registry_exactly_covers_contract_and_server_routes():
    api_contract = (CONTRACTS / "api.md").read_text(encoding="utf-8")
    documented = {
        (method, path)
        for method, path in re.findall(
            r"^\| (GET|POST|PUT|PATCH|DELETE) `([^`]+)`",
            api_contract,
            re.MULTILINE,
        )
    }
    registered = {(entry["method"], entry["path"]) for entry in API_RESPONSE_ROUTES}
    assert registered == documented, (
        "api-response.schema.json must enumerate exactly the api.md route table; "
        f"missing={sorted(documented - registered)}, extra={sorted(registered - documented)}"
    )
    assert len(registered) == len(API_RESPONSE_ROUTES), "api-response.schema.json contains duplicate endpoint entries"

    response_schemas = API_RESPONSE_CONTRACT["definitions"]
    for entry in API_RESPONSE_ROUTES:
        endpoint = f"{entry['method']} {entry['path']}"
        exercises = entry.get("exercises", [entry.get("exercise")])
        assert all(exercises), f"{endpoint}: response exercise is missing"
        assert entry["response_schema"] in response_schemas, (
            f"{endpoint}: response schema {entry['response_schema']!r} is missing"
        )

    actual = {
        (method, _canonical_contract_route(route.path))
        for route in app.routes
        if route.path.startswith("/api/models/")
        for method in route.methods or ()
    }
    expected = {(method, _canonical_contract_route(path)) for method, path in documented}
    assert actual == expected, (
        "Model Hub server routes must match api.md; "
        f"missing={sorted(expected - actual)}, extra={sorted(actual - expected)}"
    )


def test_api_response_conformance_diagnostic_names_the_offending_field(tmp_path):
    service, _store, _adapter = _service(tmp_path)
    body = {
        "ok": True,
        "contract_version": CONTRACT_VERSION,
        "agents": service.list_agents(),
    }
    # The first backend with a model menu; the built-in Avibe Agent leads the list with none.
    index = next(index for index, agent in enumerate(body["agents"]) if agent["model_supply"])
    body["agents"][index]["model_supply"][0].pop("has_runnable_hop")
    validator = Draft7Validator(
        {"$ref": ("model-hub/api-response.schema.json#/definitions/AgentListResponse")},
        registry=_api_response_registry(),
        format_checker=FormatChecker(),
    )

    error = _response_validation_error(list(validator.iter_errors(body)))

    assert _response_error_path(error) == f"$.agents[{index}].model_supply[0].has_runnable_hop"


def test_oauth_result_response_discriminates_terminal_intent_and_tail():
    validator = Draft7Validator(
        {"$ref": ("model-hub/api-response.schema.json#/definitions/OAuthResultResponse")},
        registry=_api_response_registry(),
        format_checker=FormatChecker(),
    )
    flow = copy.deepcopy(_schema("oauth-flow.schema.json")["examples"][0])
    source = copy.deepcopy(_schema("source.schema.json")["examples"][0])
    for model in source["models"]:
        model["retired"] = False
    source["adopted_by"] = [{"backend": "claude", "menu_model": "claude-opus-4-6"}]
    envelope = {"ok": True, "contract_version": CONTRACT_VERSION}

    assert not list(validator.iter_errors({**envelope, "flow": flow}))

    success_flow = {**flow, "state": "success"}
    assert list(validator.iter_errors({**envelope, "flow": success_flow}))

    create_result = {
        **envelope,
        "flow": success_flow,
        "source": source,
        "added_to": [],
        "adopted_by": source["adopted_by"],
    }
    assert not list(validator.iter_errors(create_result))

    reauth_result = {
        **envelope,
        "flow": {**success_flow, "intent": "reauth"},
        "source": source,
        "recovered": True,
        "interrupted_pairs": [],
    }
    assert not list(validator.iter_errors(reauth_result))
    assert list(validator.iter_errors({**create_result, "flow": {**success_flow, "intent": "reauth"}}))
    assert list(validator.iter_errors({**reauth_result, "flow": {**success_flow, "intent": "create"}}))


@pytest.mark.parametrize(
    ("route_contract", "exercise"),
    API_RESPONSE_EXERCISES,
    ids=lambda value: (f"{value['method']} {value['path']}" if "method" in value else value.get("setup", "plain")),
)
@pytest.mark.parametrize("access", [
    "local", "personal-member", "organization-owner", "organization-member",
    "organization-editor", "organization-viewer",
])
def test_every_model_hub_endpoint_returns_its_contract_response(
    monkeypatch,
    tmp_path,
    route_contract,
    exercise,
    access,
):
    endpoint = f"{route_contract['method']} {route_contract['path']}"

    isolated_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(isolated_home))
    monkeypatch.setenv("AVIBE_HOME", str(isolated_home / ".avibe"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(isolated_home / ".config"))
    if access == "local":
        save_config(isolated_home)
        client = app.test_client()
        base_url = "http://127.0.0.1:15131"
    else:
        kind, role = access.split("-", 1)
        client, base_url = _remote_model_hub_client(isolated_home, role=role, kind=kind)
    service = _seed_response_conformance_service(tmp_path)
    if endpoint == "POST /api/models/runtime/stop":
        for backend in ("claude", "codex", "opencode"):
            service.store.config.agents[backend].mode = "direct"
    admitted = access != "organization-viewer"

    if route_contract["path"].endswith("/reset-cards/use"):
        # A signed-in Owner, or a caller the instance treats as its Owner by where the
        # request comes from (here: this machine's own address). A signed-in Member is not.
        admitted = access in {"local", "organization-owner"}

    def get_service():
        assert admitted, "authorization must deny before entering a Model Hub handler"
        return _as_ui_client(service)

    monkeypatch.setattr(ui_server, "_model_hub_service", get_service)
    request_kwargs = {
        "headers": csrf_headers(client, base_url),
        "base_url": base_url,
    }
    if access != "local":
        request_kwargs["environ_base"] = remote_peer()
    setup = exercise.get("setup")
    if setup in {"backend_model_guard", "backend_model_forced_removal"}:
        baseline = service.backend_catalog_models("claude")
        model_id = "claude-opus-4-6"
        request_kwargs["json"] = {
            "baseline": baseline,
            "models": [model for model in baseline if model["id"] != model_id],
        }
        if setup == "backend_model_forced_removal":
            request_kwargs["json"].update(
                {
                    "force": True,
                    "would_remove_hops": [
                        {
                            "backend": "claude",
                            "menu_model": model_id,
                            "source_id": "src_conform001",
                            "model_id": model_id,
                            "position": 1,
                        }
                    ],
                    "would_interrupt": [],
                }
            )
    elif setup == "candidate_suppliers_guard":
        baseline = service.backend_catalog_models("claude")
        model_id = "claude-provider-candidate"
        request_kwargs["json"] = {
            "baseline": baseline,
            "models": [
                *baseline,
                {
                    "id": model_id,
                    "display_name": None,
                    "origin": "provider",
                    "models_dev_id": None,
                    "context_window": None,
                    "max_output_tokens": None,
                    "input_modalities": [],
                    "output_modalities": [],
                    "supports_tools": None,
                    "supports_reasoning": None,
                    "reasoning_efforts": [],
                    "locked": False,
                    "routeable": True,
                },
            ],
            "expected_suppliers": {model_id: [{"source_id": "src_conform001", "model_id": model_id}]},
        }
    elif "json" in exercise:
        request_kwargs["json"] = exercise["json"]

    response = getattr(client, route_contract["method"].lower())(
        exercise["path"],
        **request_kwargs,
    )
    body = response.get_json()
    if not admitted:
        assert response.status_code == 403
        assert body["error"] == "instance_access_forbidden"
        return
    assert response.status_code == exercise["status"], (
        f"{endpoint}: expected HTTP {exercise['status']}, got {response.status_code}: {body}"
    )

    validator = Draft7Validator(
        {"$ref": (f"model-hub/api-response.schema.json#/definitions/{route_contract['response_schema']}")},
        registry=_api_response_registry(),
        format_checker=FormatChecker(),
    )
    errors = list(validator.iter_errors(body))
    if errors:
        error = _response_validation_error(errors)
        pytest.fail(f"{endpoint}: response field {_response_error_path(error)}: {error.message}")
    if route_contract["path"].endswith("/reenable"):
        for trial_armed in (False, True):
            assert validator.is_valid({**body, "trial_armed": trial_armed})
    elif route_contract["response_schema"] == "SourceMutationResponse":
        for trial_armed in (False, True):
            assert not validator.is_valid({**body, "trial_armed": trial_armed}), (
                f"{endpoint}: trial_armed is exclusive to search re-enable responses"
            )
    agent_payloads = []
    if isinstance(body.get("agent"), dict):
        agent_payloads.append(body["agent"])
    if isinstance(body.get("agents"), list):
        agent_payloads.extend(item for item in body["agents"] if isinstance(item, dict))
    for agent_payload in agent_payloads:
        assert "removed_model_ids" not in agent_payload


def test_default_service_uses_real_engine_adapter(monkeypatch, tmp_path):
    from vibe.model_hub_runtime import adapter as runtime_adapter
    from vibe.model_hub_runtime import supervisor as runtime_supervisor
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe-home"))
    monkeypatch.setattr(runtime_adapter, "_adapter", None)
    monkeypatch.setattr(runtime_supervisor, "_supervisor", None)

    service = create_default_service(native_oauth_adapter=FakeAdapter())

    assert isinstance(service.adapter, CLIProxyEngineAdapter)
    assert service.adapter.supervisor.state_store.root.is_relative_to(tmp_path)


def test_default_service_uses_real_native_oauth_adapter(monkeypatch, tmp_path):
    from core.handlers.model_hub.native_oauth import AgentAuthNativeOAuthAdapter
    from vibe import api

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe-home"))
    agent_auth_service = object()
    monkeypatch.setattr(api, "_get_oauth_service", lambda: agent_auth_service)

    service = create_default_service(adapter=FakeAdapter())

    assert isinstance(service.native_oauth_adapter, AgentAuthNativeOAuthAdapter)
    assert service.native_oauth_adapter._agent_auth_service is agent_auth_service


def test_default_service_leaves_startup_reconcile_to_controller(monkeypatch):
    calls = []

    async def record_reconcile(_service, *_args, **_kwargs):
        calls.append(True)

    monkeypatch.setattr(
        ModelHubService,
        "reconcile_builtin_models",
        record_reconcile,
    )

    service = create_default_service(
        adapter=FakeAdapter(),
        native_oauth_adapter=FakeAdapter(),
    )

    assert isinstance(service, ModelHubService)
    assert calls == []


def test_runtime_status_observes_engine_without_starting_it(tmp_path):
    class LifecycleAdapter(FakeAdapter):
        def __init__(self):
            super().__init__()
            self.start_calls = 0
            self.status_calls = 0

        async def start(self):
            self.start_calls += 1
            return await super().start()

        async def status(self):
            self.status_calls += 1
            return await super().status()

    adapter = LifecycleAdapter()
    service = ModelHubService(
        store=MemoryStore(),
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
    )

    runtime = asyncio.run(service.runtime_status())

    assert adapter.start_calls == 0
    assert adapter.status_calls == 1
    assert runtime["enabled"] is True
    assert runtime["status"]["health"] == "ok"
    assert runtime["status"]["verified"] is True


@pytest.mark.parametrize("known", [False, True])
def test_runtime_status_carries_effective_manifest_without_packaged_fallback(tmp_path, known):
    # A standalone renderer cannot discover the engine that served this status.
    # The production adapter carries its worker snapshot; unknown stays unknown.
    from dataclasses import replace

    service, _store, adapter = _service(tmp_path)
    effective = {
        "name": "cliproxyapi", "resolution": "resolved", "version": "v8.0.64",
        "asset_release_tag": "model-hub-engine-v8.0.64-7", "source_sha": "f" * 40,
        "assets": [],
    }
    original = adapter.status

    async def status():
        return replace(
            await original(), manifest=effective if known else None,
            committed_release=effective["asset_release_tag"] if known else None,
            running_release=effective["asset_release_tag"] if known else None,
        )

    adapter.status = status
    runtime = asyncio.run(service.runtime_status())
    assert runtime["manifest"] == (effective if known else {"name": "cliproxyapi", "resolution": "unresolved", "assets": []})
    assert runtime["committed_release"] == (effective["asset_release_tag"] if known else None)
    assert runtime["running_release"] == (effective["asset_release_tag"] if known else None)
    _assert_valid("runtime-dependency.schema.json", runtime)


def test_runtime_start_is_explicit_and_returns_v4_status(tmp_path):
    service, store, adapter = _service(tmp_path)

    runtime = asyncio.run(service.runtime_start())

    assert adapter.start_calls == 1
    assert store.config.enabled is True
    assert runtime["enabled"] is True
    assert runtime["contract_version"] == 23
    assert runtime["status"]["health"] == "ok"
    _assert_valid("runtime-dependency.schema.json", runtime)


def test_a_persons_start_gives_a_locked_engine_one_more_try_before_it_starts(tmp_path):
    service, _store, adapter = _service(tmp_path)
    order, start = [], adapter.start

    async def retry():
        order.append("retry")

    async def started():
        order.append("start")
        return await start()

    adapter.retry_locked_engine, adapter.start = retry, started
    asyncio.run(service.runtime_start())
    assert order == ["retry", "start"]
    service._runtime_resume_stopped = False
    asyncio.run(service._resume_runtime_intent())  # Avibe's own start after a restart: it may not.
    assert order.count("retry") == 1


@pytest.mark.parametrize("cut_off,due_in,when_quiet,tried", [
    (False, 600, False, True), (True, 600, False, False), (True, -1, False, True), (True, -1, True, False),
])
def test_a_page_that_starts_the_engine_by_itself_never_takes_avibe_down_again(tmp_path, cut_off, due_in, when_quiet, tried):
    """The setup does it each time it opens, also when it comes back with an Avibe that had just gone down."""
    from unittest.mock import AsyncMock

    from vibe.model_hub_runtime.lifecycle import NextTry

    service, _store, adapter = _service(tmp_path)
    adapter.next_engine_try = AsyncMock(return_value=NextTry(service.now().timestamp() + due_in, cut_off, when_quiet))
    adapter.retry_locked_engine = AsyncMock()
    asyncio.run(service.runtime_start(automatic=True))
    assert adapter.retry_locked_engine.await_count == tried
    asyncio.run(service.runtime_start(automatic=True))  # A second tab opens, or he comes back to the page.
    assert adapter.retry_locked_engine.await_count == tried
    asyncio.run(service.runtime_start())  # He presses.
    assert adapter.retry_locked_engine.await_count == tried + 1


def test_runtime_stop_requires_native_backends_to_be_direct(tmp_path):
    service, _store, adapter = _service(tmp_path)

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.runtime_stop())

    assert exc_info.value.code == "runtime_in_use"
    assert exc_info.value.status == 409
    assert exc_info.value.data == {"backends": ["claude", "codex", "opencode"]}
    assert adapter.stop_runtime_calls == 0


def test_runtime_stop_protects_configured_vibey_models(tmp_path):
    # The new empty Hub row must not strand old installations in the runtime,
    # but adding a consumer model makes its engine dependency real.
    service, store, adapter = _service(tmp_path)
    for backend in ("claude", "codex", "opencode"):
        store.config.agents[backend].mode = "direct"
    store.config.agents["vibey"].models = [ModelHubBackendModelConfig(id="agent-model")]

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.runtime_stop())

    assert exc_info.value.code == "runtime_in_use"
    assert exc_info.value.data == {"backends": ["vibey"]}
    assert adapter.stop_runtime_calls == 0


def test_runtime_stop_returns_explicit_not_started_state(tmp_path):
    service, store, adapter = _service(tmp_path)
    store.config.enabled = True
    for backend in ("claude", "codex", "opencode"):
        store.config.agents[backend].mode = "direct"

    runtime = asyncio.run(service.runtime_stop())

    assert adapter.stop_runtime_calls == 1
    assert store.config.enabled is False
    assert runtime["enabled"] is False
    assert runtime["status"]["health"] == "not_started"
    _assert_valid("runtime-dependency.schema.json", runtime)


async def _recover_runtime(service):
    await service.recover_runtime_intent()
    await service._runtime_resume_task


def test_runtime_recovery_respects_the_persisted_default_on_intent(tmp_path):
    service, store, adapter = _service(tmp_path)

    asyncio.run(_recover_runtime(service))

    assert adapter.start_calls == 1
    assert adapter.ensure_calls == [False]

    store.config.enabled = False
    restarted = ModelHubService(
        store=store,
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "restarted-events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "restarted-oauth-flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "restarted-revocations.json"),
        migration_home=tmp_path / "restarted-native-home",
    )

    asyncio.run(_recover_runtime(restarted))

    assert adapter.start_calls == 1
    assert adapter.ensure_calls == [False]


@pytest.mark.parametrize("ending", ["download_completes", "runtime_stop", "shutdown"])
def test_runtime_recovery_does_not_wait_for_the_engine_download(tmp_path, ending):
    """MH-RUNTIME-011: readiness follows custody recovery; the engine download is background work."""

    class DownloadingAdapter(FakeAdapter):
        def __init__(self):
            super().__init__()
            self.downloading = asyncio.Event()
            self.release = threading.Event()
            self.calls: list[str] = []

        async def ensure_installed(self, *, force=False, offline=False):
            self.downloading.set()
            # Like the real installer, the download runs in a worker thread
            # that cancelling its awaiter cannot stop.
            await asyncio.to_thread(self.release.wait, 5)
            self.calls.append("download_done")
            return await super().ensure_installed(force=force, offline=offline)

        async def stop(self):
            self.calls.append("adapter_stop")

    async def scenario():
        adapter = DownloadingAdapter()
        service, store, _ = _service(tmp_path, adapter)

        await asyncio.wait_for(service.recover_runtime_intent(), 1)
        await asyncio.wait_for(adapter.downloading.wait(), 1)
        assert adapter.start_calls == 0
        resume = service._runtime_resume_task
        if ending == "download_completes":
            adapter.release.set()
            await asyncio.wait_for(resume, 1)
            await asyncio.wait_for(service.stop(), 1)
            return adapter, store
        if ending == "runtime_stop":
            # An explicit stop is served during the download, and the resume
            # then honors it instead of starting the engine.
            for backend in ("claude", "codex", "opencode"):
                store.config.agents[backend].mode = "direct"
            payload = await asyncio.wait_for(service.runtime_stop(), 1)
            assert payload["enabled"] is False
            adapter.release.set()
            await asyncio.wait_for(resume, 1)
            return adapter, store
        # Shutdown drains the download before stopping the adapter beneath it.
        shutdown = asyncio.create_task(service.stop())
        await asyncio.sleep(0.2)
        assert not shutdown.done()
        adapter.release.set()
        await asyncio.wait_for(shutdown, 1)
        return adapter, store

    adapter, store = asyncio.run(scenario())
    if ending == "download_completes":
        assert adapter.start_calls == 1
        assert adapter.calls == ["download_done", "adapter_stop"]
    elif ending == "runtime_stop":
        assert adapter.start_calls == 0
        assert store.load().enabled is False
    else:
        assert adapter.start_calls == 0
        assert adapter.calls == ["download_done", "adapter_stop"]


class _StartingAdapter(FakeAdapter):
    """The first install owns the engine; concurrent preparation would fail."""

    def __init__(self):
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        from vibe.model_hub_runtime.admission import EngineAdmission

        self.admission = EngineAdmission()
        self.withdrawn = self.admission.withdrawn
        self.busy = True

    async def ensure_installed(self, **kwargs):
        if not self.entered.is_set():
            self.entered.set()
            await self.release.wait()
        elif self.busy and not self.release.is_set():
            raise RuntimeError("engine busy")
        return await super().ensure_installed(**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["ready", "timeout", "cancel", "shutdown", "runtime_stop", "withdrawal", "failed"])
async def test_model_demand_during_startup(tmp_path, monkeypatch, caplog, ending):
    """MH-RUNTIME-011: only model demand waits, not readiness, Start, Stop or the startup owner."""
    service, store, adapter = _service(tmp_path, _StartingAdapter())
    model = "claude-opus-4-6"
    _set_claude_route_fixture(store, ("src_first0001",), model)
    if ending == "ready":
        vibey = store.config.agents["vibey"]
        vibey.models = [ModelHubBackendModelConfig(id=model)]
        vibey.sources.order = ["src_first0001"]
        vibey.routes[model] = store.config.agents["claude"].routes[model]
    await service.recover_runtime_intent()
    await asyncio.wait_for(adapter.entered.wait(), 1)
    resume = service._runtime_resume_task
    caplog.set_level("INFO", logger="core.handlers.model_hub.service")
    waiting = asyncio.Queue()
    real_wait = asyncio.wait

    async def observe(tasks, *, timeout=None, **kwargs):
        if resume in tasks:
            waiting.put_nowait(timeout)
            if ending == "timeout":
                timeout = 0
        return await real_wait(tasks, timeout=timeout, **kwargs)

    monkeypatch.setattr(asyncio, "wait", observe)

    async def demand(backend="claude"):
        task = asyncio.create_task(service.resolve(backend=backend, model_id=model, request={}))
        timeout = await asyncio.wait_for(waiting.get(), 1)
        assert not service._mutation_lock.locked() and not service._runtime_lifecycle_lock.locked()
        return task, timeout

    first, budget = await demand()
    assert budget == pytest.approx(10, abs=0.1)
    if ending == "ready":
        loop = asyncio.get_running_loop()
        now = loop.time
        monkeypatch.setattr(loop, "time", lambda: now() + 4)
        second, remaining = await demand("vibey")
        assert 0 < remaining <= 6
        adapter.release.set()
        for result in await asyncio.wait_for(asyncio.gather(first, second), 1):
            assert result.outcome.http_status == 200
        assert adapter.start_calls == 1
        assert caplog.text.count("outcome=ready") == 2
        return
    if ending == "failed":
        async def fail():
            raise RuntimeError("do-not-log-this-failure")

        adapter.start = fail
        adapter.release.set()
        assert (await asyncio.wait_for(first, 1)).outcome.http_status == 200
        assert caplog.text.count("outcome=failed") == 1
        assert "cause=RuntimeError" in caplog.text and "do-not-log-this-failure" not in caplog.text
        return
    if ending == "cancel":
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        adapter.busy = False
        await asyncio.wait_for(service.runtime_start(), 1)
    else:
        if ending == "shutdown":
            shutdown = asyncio.create_task(service.stop())
        elif ending == "runtime_stop":
            for name in ("claude", "codex", "opencode"):
                store.config.agents[name].mode = "direct"
            await asyncio.wait_for(service.runtime_stop(), 1)
        elif ending == "withdrawal":
            adapter.admission.close("engine_withdrawn")
        with pytest.raises(ModelHubError) as caught:
            await asyncio.wait_for(first, 1)
        assert caught.value.status == 503
        assert caught.value.code == ("engine_withdrawn" if ending == "withdrawal" else "engine_down")
    assert not resume.done()
    assert caplog.text.count("outcome=timed_out" if ending == "timeout" else "outcome=stopped") == 1
    adapter.release.set()
    await asyncio.wait_for(resume, 1)
    if ending == "shutdown":
        await asyncio.wait_for(shutdown, 1)


@pytest.mark.asyncio
async def test_source_add_waits_for_a_routine_engine_swap_to_take_orders(tmp_path, monkeypatch):
    """A first Source added during startup activation waits for admission instead of 503."""
    import vibe.model_hub_runtime.admission as admission_module
    from vibe.model_hub_runtime.admission import EngineAdmission, engine_operation

    monkeypatch.setattr(admission_module, "ENGINE_OPERATION_ORDERS_WAIT_SECONDS", 2.0)

    class GatedAdapter(FakeAdapter):
        lifecycle = None

        def __init__(self):
            super().__init__()
            self._engine_admission = EngineAdmission()
            self.withdrawn = self._engine_admission.withdrawn

        def engine_release(self):
            return "fixture-release"

        @engine_operation
        async def provision_transient_credential(self, vendor, secret, base_url):
            return await super().provision_transient_credential(vendor, secret, base_url)

    service, store, adapter = _service(tmp_path, GatedAdapter())
    adapter._engine_admission.close("engine_updating")
    task = asyncio.create_task(
        service.create_source(
            {
                "kind": "api_key",
                "vendor": "custom",
                "display_name": "Relay",
                "base_url": "https://relay.example/v1",
                "key": "sk-test-orders-wait",
            }
        )
    )
    await asyncio.sleep(0.02)
    assert not task.done() and store.config.sources == []
    adapter._engine_admission.reopen()
    created = await asyncio.wait_for(task, 1)
    assert created["source"]["vendor"] == "custom"
    assert len(store.config.sources) == 1


@pytest.mark.asyncio
async def test_source_add_wait_for_a_routine_engine_swap_is_bounded(tmp_path, monkeypatch):
    import vibe.model_hub_runtime.admission as admission_module
    from vibe.model_hub_runtime.admission import EngineAdmission, engine_operation

    monkeypatch.setattr(admission_module, "ENGINE_OPERATION_ORDERS_WAIT_SECONDS", 0.05)

    class GatedAdapter(FakeAdapter):
        lifecycle = None

        def __init__(self):
            super().__init__()
            self._engine_admission = EngineAdmission()
            self.withdrawn = self._engine_admission.withdrawn

        def engine_release(self):
            return "fixture-release"

        @engine_operation
        async def provision_transient_credential(self, vendor, secret, base_url):
            return await super().provision_transient_credential(vendor, secret, base_url)

    service, store, adapter = _service(tmp_path, GatedAdapter())
    adapter._engine_admission.close("engine_updating")
    with pytest.raises(ModelHubError) as error:
        await asyncio.wait_for(
            service.create_source(
                {
                    "kind": "api_key",
                    "vendor": "custom",
                    "display_name": "Relay",
                    "base_url": "https://relay.example/v1",
                    "key": "sk-test-orders-timeout",
                }
            ),
            1,
        )
    assert (error.value.code, error.value.status) == ("engine_down", 503)
    assert store.config.sources == []


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["reopened", "too long", "withdrawn"])
async def test_a_save_waits_out_a_routine_engine_swap_before_the_lock_of_the_requests(tmp_path, monkeypatch, ends):
    """A route saved in the seconds of a swap said engine_down. Waiting under the lock would hold up every model request."""
    import vibe.model_hub_runtime.adapter as adapter_module
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc
    from vibe.model_hub_runtime.admission import EngineAdmission, engine_operation

    monkeypatch.setattr(adapter_module, "ENGINE_OPERATION_ORDERS_WAIT_SECONDS", 0.05 if ends == "too long" else 5)

    class GatedAdapter(FakeAdapter):
        lifecycle = None
        wait_out_routine_swap = adapter_module.CLIProxyEngineAdapter.wait_out_routine_swap

        def __init__(self):
            super().__init__()
            self._engine_admission = EngineAdmission()
            self.withdrawn = self._engine_admission.withdrawn

        def engine_release(self):
            return "fixture-release"

        @engine_operation
        async def sync_sources(self, bindings):
            return await super().sync_sources(bindings)

    service, store, adapter = _service(tmp_path, GatedAdapter())
    model = "claude-opus-4-6"
    _set_claude_route_fixture(store, ("src_first0001", "src_second001"), model)
    gate = adapter._engine_admission
    gate.close("engine_updating")
    save = asyncio.create_task(dispatch_model_hub_rpc(
        service, "add_custom_model", {"source_id": "src_first0001", "model": {"model_id": "one-more", "reasoning_efforts": []}}))
    if ends == "reopened":
        await asyncio.sleep(0.02)
        assert not save.done() and not service._mutation_lock.locked()
        assert await asyncio.wait_for(dispatch_model_hub_rpc(service, "list_sources", {}), 2)  # Reading goes on.
        gate.reopen()
    elif ends == "withdrawn":
        await asyncio.sleep(0.02)
        gate.close("engine_withdrawn")
    if ends == "reopened":
        await asyncio.wait_for(save, 2)
    else:
        with pytest.raises(ModelHubError) as error:
            await asyncio.wait_for(save, 2)
        assert error.value.code == "engine_down"
    assert ("one-more" in [model.id for model in store.config.sources[0].models]) is (ends == "reopened")


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["off", "withdrawn"])
async def test_no_wait_for_disabled_or_withdrawn_engine(tmp_path, caplog, state):
    service, store, adapter = _service(tmp_path, _StartingAdapter())
    model = "claude-opus-4-6"
    _set_claude_route_fixture(store, ("src_first0001",), model)
    await service.recover_runtime_intent()
    await asyncio.wait_for(adapter.entered.wait(), 1)
    if state == "off":
        store.config.enabled = False
    else:
        adapter.admission.close("engine_withdrawn")
    caplog.set_level("INFO", logger="core.handlers.model_hub.service")
    with pytest.raises(ModelHubError, match="engine_down"):
        await asyncio.wait_for(service.resolve(backend="claude", model_id=model, request={}), 1)
    assert "startup wait" not in caplog.text
    adapter.release.set()
    await service._runtime_resume_task


@pytest.mark.asyncio
async def test_startup_failure_cause_and_no_wait_after_failure(tmp_path, caplog):
    from vibe.model_hub_runtime.supervisor import EngineUnavailableError

    service, store, adapter = _service(tmp_path, _StartingAdapter())
    model = "claude-opus-4-6"
    _set_claude_route_fixture(store, ("src_first0001",), model)
    caplog.set_level("INFO", logger="core.handlers.model_hub.service")
    await service.recover_runtime_intent()
    await asyncio.wait_for(adapter.entered.wait(), 1)
    adapter.busy = False
    await service.runtime_ensure_dependency()

    async def fail(*args, **kwargs):
        raise EngineUnavailableError("secret text", reason="model_hub_engine_install_already_running")

    adapter.start = fail

    async def broken(**kwargs):
        raise OSError(13, "secret text")

    adapter.ensure_installed = broken
    adapter.release.set()
    await asyncio.wait_for(service._runtime_resume_task, 1)
    assert "cause=model_hub_engine_install_already_running" in caplog.text
    assert "cause=PermissionError:13" in caplog.text and "secret text" not in caplog.text
    with pytest.raises(ModelHubError, match="engine_down"):
        await asyncio.wait_for(service.resolve(backend="claude", model_id=model, request={}), 1)
    assert "startup wait" not in caplog.text


def _crossed_starts(adapter, crossings, reason="model_hub_engine_install_already_running"):
    """Another part of the start holds the engine's installation for the first ``crossings`` attempts."""
    from vibe.model_hub_runtime.supervisor import EngineUnavailableError

    attempts = []
    ensure = adapter.ensure_installed

    async def crossed(**kwargs):
        attempts.append(asyncio.get_running_loop().time())
        if len(attempts) <= crossings:
            raise EngineUnavailableError("secret text", reason=reason)
        return await ensure(**kwargs)

    adapter.ensure_installed = crossed
    return attempts


@pytest.mark.asyncio
@pytest.mark.parametrize("python_3_10", [False, True])
@pytest.mark.parametrize("crossings", [1, 3])
async def test_startup_waits_for_a_crossing_installation(tmp_path, monkeypatch, caplog, crossings, python_3_10):
    """Nobody has to ask for the engine first: the start goes on when the other installation is done."""
    if python_3_10:
        separate_asyncio_timeout(monkeypatch)
    monkeypatch.setattr("core.handlers.model_hub.service_usage_probe._INSTALL_WAITS_S", (0.01, 0.01, 0.01))
    service, _store, adapter = _service(tmp_path, FakeAdapter())
    attempts = _crossed_starts(adapter, crossings)
    await service.recover_runtime_intent()
    assert await asyncio.wait_for(service._runtime_resume_task, 2) is True
    assert len(attempts) == crossings + 1 and not service._runtime_resume_failed
    assert "runtime resume failed" not in caplog.text


@pytest.mark.asyncio
async def test_startup_gives_up_waiting_for_an_installation_that_never_ends(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr("core.handlers.model_hub.service_usage_probe._INSTALL_WAITS_S", (0.01, 0.01))
    service, _store, adapter = _service(tmp_path, FakeAdapter())
    attempts = _crossed_starts(adapter, 99)
    await service.recover_runtime_intent()
    await asyncio.wait_for(service._runtime_resume_task, 2)
    assert len(attempts) == 3 and service._runtime_resume_failed
    assert "cause=model_hub_engine_install_already_running" in caplog.text and "secret text" not in caplog.text


@pytest.mark.asyncio
async def test_stop_does_not_sit_out_the_wait_for_an_installation(tmp_path, monkeypatch):
    monkeypatch.setattr("core.handlers.model_hub.service_usage_probe._INSTALL_WAITS_S", (30, 30))
    service, _store, adapter = _service(tmp_path, FakeAdapter())
    attempts = _crossed_starts(adapter, 99)
    await service.recover_runtime_intent()
    while not attempts:
        await asyncio.sleep(0)
    await asyncio.wait_for(service.stop(), 2)
    assert len(attempts) == 1


async def _start_without_a_net(tmp_path, monkeypatch, failures, waits):
    monkeypatch.setattr("core.handlers.model_hub.service_usage_probe._FETCH_WAITS_S", waits)
    service, _store, adapter = _service(tmp_path, FakeAdapter())
    attempts = _crossed_starts(adapter, failures, "model_hub_engine_archive_download_failed")
    await service.recover_runtime_intent()
    await asyncio.wait_for(service._runtime_resume_task, 2)
    return service, attempts


@pytest.mark.asyncio
async def test_a_start_without_a_net_starts_the_engine_when_the_net_is_back(tmp_path, monkeypatch):
    """More attempts than there are waits: the last wait repeats, and nobody has to ask for the engine."""
    service, attempts = await _start_without_a_net(tmp_path, monkeypatch, 5, (0.01, 0.02))
    for _ in range(400):
        if not service._runtime_resume_failed and service._runtime_resume_task.done():
            break
        await asyncio.sleep(0.005)
    assert service._runtime_resume_task.result() is True
    assert len(attempts) == 6


@pytest.mark.asyncio
async def test_a_page_that_shows_the_download_is_not_kept_waiting_for_minutes(tmp_path, monkeypatch):
    """Without anybody looking the long wait stays; a page that asks every few seconds brings the next attempt nearer once."""
    monkeypatch.setattr("core.handlers.model_hub.service_usage_probe.ENGINE_MISSING_RETRY_SECONDS", 0.2)
    service, attempts = await _start_without_a_net(tmp_path, monkeypatch, 1, (300,))
    await asyncio.sleep(0.3)
    assert len(attempts) == 1
    for _ in range(100):
        await service.runtime_status()
        if len(attempts) == 2:
            break
        await asyncio.sleep(0.02)
    assert len(attempts) == 2 and await asyncio.wait_for(service._runtime_resume_task, 2) is True


@pytest.mark.asyncio
async def test_who_asks_while_the_start_waits_for_the_net_tries_at_once(tmp_path, monkeypatch):
    service, attempts = await _start_without_a_net(tmp_path, monkeypatch, 1, (30,))
    await asyncio.wait_for(service._prepare_engine_for_demand(), 2)
    assert len(attempts) == 2


@pytest.mark.asyncio
async def test_a_repair_while_the_start_waits_for_the_net_starts_the_engine(tmp_path, monkeypatch):
    service, _attempts = await _start_without_a_net(tmp_path, monkeypatch, 1, (30,))
    await service.runtime_ensure_dependency()
    assert await asyncio.wait_for(service._runtime_resume_task, 2) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["stop", "switched off"])
async def test_no_engine_is_fetched_for_a_service_that_stopped_or_a_hub_that_is_off(tmp_path, monkeypatch, how):
    service, attempts = await _start_without_a_net(tmp_path, monkeypatch, 99, (0.05,))
    if how == "stop":
        await service.stop()
    else:
        for backend, agent in service.store.load().agents.items():
            agent.mode = "hub" if backend == "vibey" else "direct"
        await service.runtime_stop()
    before = len(attempts)
    await asyncio.sleep(0.2)
    assert len(attempts) == before


def test_runtime_start_syncs_sources_before_starting_once(tmp_path):
    class OrderedAdapter(FakeAdapter):
        def __init__(self):
            super().__init__()
            self.calls = []

        async def sync_sources(self, bindings):
            self.calls.append("sync")
            await super().sync_sources(bindings)

        async def start(self):
            self.calls.append("start")
            return await super().start()

    store = MemoryStore()
    store.config.sources.append(
        ModelHubSourceConfig(
            id="src_runtime01",
            kind="api_key",
            vendor="openai",
            display_name="Runtime source",
            protocol="openai_responses",
            supply_channel="hub",
            billing="metered",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[ModelHubModelConfig(id="gpt-5", provenance="manual")],
            credential_ref="cred_runtime01",
        )
    )
    adapter = OrderedAdapter()
    service = ModelHubService(
        store=store,
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
    )

    async def start_then_enter_normal_gateway_path():
        runtime = await service.runtime_start()
        await service._ensure_engine_synced()
        return runtime

    runtime = asyncio.run(start_then_enter_normal_gateway_path())

    assert runtime["status"]["health"] == "ok"
    assert adapter.calls == ["sync", "start"]
    assert [binding.source_id for binding in adapter.synced[0]] == ["src_runtime01"]


@pytest.mark.parametrize(
    ("idle_health", "installed_version", "verified", "recovered_health"),
    [
        (EngineHealth.NOT_STARTED, "v7.2.95", True, "not_started"),
        (EngineHealth.NOT_INSTALLED, None, False, "not_installed"),
    ],
)
def test_runtime_start_sync_failure_is_reported_as_down(
    tmp_path,
    idle_health,
    installed_version,
    verified,
    recovered_health,
):
    class IdleAdapter(FakeAdapter):
        async def status(self):
            return EngineStatus(
                health=idle_health,
                installed_version=installed_version,
                verified=verified,
                listen_host="127.0.0.1",
                listen_port=None,
                last_check_iso=None,
            )

    store = MemoryStore()
    store.config.sources.append(
        ModelHubSourceConfig(
            id="src_runtime01",
            kind="api_key",
            vendor="openai",
            display_name="Runtime source",
            protocol="openai_responses",
            supply_channel="hub",
            billing="metered",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[ModelHubModelConfig(id="gpt-5", provenance="manual")],
            credential_ref="cred_runtime01",
        )
    )
    adapter = IdleAdapter()
    adapter.fail_sync = True
    service = ModelHubService(
        store=store,
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
    )

    with pytest.raises(ModelHubError, match="engine_down"):
        asyncio.run(service.runtime_start())
    runtime = asyncio.run(service.runtime_status())

    assert adapter.start_calls == 0
    assert runtime["status"]["health"] == "down"

    adapter.fail_sync = False
    asyncio.run(service._ensure_engine_synced())

    recovered = asyncio.run(service.runtime_status())
    assert recovered["status"]["health"] == recovered_health


def test_runtime_start_in_progress_remains_not_started(tmp_path):
    class IdleAdapter(FakeAdapter):
        def __init__(self):
            super().__init__()
            self.started = False

        async def start(self):
            self.started = True
            return await super().start()

        async def status(self):
            return EngineStatus(
                health=(EngineHealth.OK if self.started else EngineHealth.NOT_STARTED),
                installed_version="v7.2.95",
                verified=True,
                listen_host="127.0.0.1",
                listen_port=15220 if self.started else None,
                last_check_iso=None,
            )

    service = ModelHubService(
        store=MemoryStore(),
        adapter=IdleAdapter(),
        events=BoundedEventLog(tmp_path / "events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
    )

    async def status_while_start_waits_for_sync():
        await service._mutation_lock.acquire()
        start = asyncio.create_task(service.runtime_start())
        await asyncio.sleep(0)
        assert not start.done()
        pending = await service.runtime_status()
        service._mutation_lock.release()
        started = await start
        return pending, started

    pending, started = asyncio.run(status_while_start_waits_for_sync())

    assert pending["status"]["health"] == "not_started"
    assert started["status"]["health"] == "ok"


def test_runtime_start_crosses_the_controller_rpc_boundary(monkeypatch):
    from vibe import model_hub_client

    calls = []

    async def rpc(operation, payload=None):
        calls.append((operation, payload))
        return {"contract_version": 23, "status": {"health": "ok"}}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)

    runtime = asyncio.run(ModelHubRemoteService().runtime_start())

    assert runtime["status"]["health"] == "ok"
    assert calls == [("runtime_start", {"automatic": False})]


def test_runtime_stop_crosses_the_controller_rpc_boundary(monkeypatch):
    from vibe import model_hub_client

    calls = []

    async def rpc(operation, payload=None):
        calls.append((operation, payload))
        return {"contract_version": 23, "status": {"health": "not_started"}}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)

    runtime = asyncio.run(ModelHubRemoteService().runtime_stop())

    assert runtime["status"]["health"] == "not_started"
    assert calls == [("runtime_stop", None)]


def test_runtime_install_crosses_the_controller_rpc_boundary(monkeypatch):
    from vibe import model_hub_client

    calls = []

    async def rpc(operation, payload=None):
        calls.append((operation, payload))
        return {"contract_version": 23, "status": {"health": "installing"}}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)

    runtime = asyncio.run(ModelHubRemoteService().runtime_install())

    assert runtime["status"]["health"] == "installing"
    assert calls == [("runtime_install", None)]


def test_runtime_dependency_ensure_crosses_the_controller_rpc_boundary(monkeypatch):
    from vibe import model_hub_client

    calls = []

    def rpc(operation, payload=None):
        calls.append((operation, payload))
        return {
            "contract_version": 23,
            "changed": True,
            "status": {"health": "not_started", "verified": True},
        }

    monkeypatch.setattr(model_hub_client, "_rpc_sync", rpc)

    runtime = ModelHubRemoteService().ensure_runtime_dependency(
        force=True,
        offline=True,
    )

    assert runtime["changed"] is True
    assert calls == [
        ("runtime_ensure_dependency", {"force": True, "offline": True})
    ]


def test_runtime_ensure_dependency_resumes_model_hub_after_avault_reconcile(tmp_path, monkeypatch):
    """Startup race: reconcile retries an authorized failed/in-flight resume without bypassing custody gates."""
    import core.avault_verification as av
    import core.handlers.model_hub.service as mh_service_mod
    from core.handlers.model_hub.migration import TakeoverStateError
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc
    from core.handlers.model_hub.service import EngineUnavailableError

    cache_clears: list[int] = []
    real_clear = av.clear_avault_verification_cache

    def _track_clear():
        cache_clears.append(1)
        real_clear()

    monkeypatch.setattr(av, "clear_avault_verification_cache", _track_clear)

    class FlakyAvaultAdapter(FakeAdapter):
        def __init__(self, *, fail_before_reconcile: bool = True):
            super().__init__()
            self.fail_before_reconcile = fail_before_reconcile
            self.in_first_attempt = asyncio.Event()
            self.release_first_attempt = asyncio.Event()
            self.block_first_attempt = False

        async def ensure_installed(self, *, force=False, offline=False):
            if self.block_first_attempt:
                self.block_first_attempt = False
                self.in_first_attempt.set()
                await self.release_first_attempt.wait()
                raise EngineUnavailableError("avault unverified during startup race")
            if self.fail_before_reconcile:
                raise EngineUnavailableError("avault unverified during startup")
            return await super().ensure_installed(force=force, offline=offline)

    # Case 1: initial authorized resume already failed before avault was repaired -> retries and starts.
    # Also works when another installer (e.g. controller credential migration) repaired avault earlier
    # so UI startup reconcile sees changed=False and sends ordinary runtime_ensure_dependency.
    async def run_completed_failure_case():
        adapter = FlakyAvaultAdapter(fail_before_reconcile=True)
        service, _store, _ = _service(tmp_path / "case1", adapter)
        await _recover_runtime(service)
        assert adapter.start_calls == 0
        assert service._engine_preparation_failed is True
        assert service._runtime_resume_failed is True

        adapter.fail_before_reconcile = False
        payload = await dispatch_model_hub_rpc(
            service,
            "runtime_ensure_dependency",
            {"force": False, "offline": False},
        )
        assert payload["enabled"] is True
        assert service._runtime_resume_task is not None
        await asyncio.wait_for(service._runtime_resume_task, 1)
        assert adapter.start_calls == 1
        assert service._engine_preparation_failed is False
        assert service._runtime_resume_failed is False

        # Subsequent ensure_dependency after resume already succeeded must not restart the engine.
        await dispatch_model_hub_rpc(service, "runtime_ensure_dependency", {"force": False, "offline": False})
        assert adapter.start_calls == 1
        await service.stop()

    asyncio.run(run_completed_failure_case())
    assert len(cache_clears) == 2

    # Case 2: initial authorized resume is still in-flight and fails after reconcile runs -> retries once and starts.
    async def run_inflight_race_case():
        adapter = FlakyAvaultAdapter(fail_before_reconcile=False)
        adapter.block_first_attempt = True
        service, _store, _ = _service(tmp_path / "case2", adapter)
        await service.recover_runtime_intent()
        await asyncio.wait_for(adapter.in_first_attempt.wait(), 1)
        assert adapter.start_calls == 0

        await service.runtime_ensure_dependency(force=False, offline=False)
        assert service._runtime_resume_retry_requested is True
        adapter.release_first_attempt.set()
        await asyncio.wait_for(service._runtime_resume_task, 1)
        assert adapter.start_calls == 1
        assert service._engine_preparation_failed is False
        assert service._runtime_resume_failed is False
        await service.stop()

    asyncio.run(run_inflight_race_case())

    # Case 3: native credential recovery failed -> runtime_ensure_dependency MUST NOT bypass the gate.
    async def run_failed_custody_recovery_case():
        adapter = FlakyAvaultAdapter(fail_before_reconcile=False)
        service, _store, _ = _service(tmp_path / "case3", adapter)

        async def _fail_migration(_svc):
            raise TakeoverStateError("exposed native takeover check failed")

        monkeypatch.setattr(mh_service_mod, "recover_native_migration", _fail_migration)
        with pytest.raises(ModelHubError) as exc_info:
            await service.recover_runtime_intent()
        assert exc_info.value.code == "migration_item_conflict"
        assert service._runtime_resume_authorized is False
        assert service._runtime_resume_task is None

        await service.runtime_ensure_dependency(force=False, offline=False)
        assert service._runtime_resume_task is None
        assert adapter.start_calls == 0
        await service.stop()

    asyncio.run(run_failed_custody_recovery_case())
    monkeypatch.undo()

    # Case 4: disabled Model Hub stays disabled and is NOT started.
    async def run_disabled_intent_case():
        adapter = FlakyAvaultAdapter(fail_before_reconcile=False)
        service, store, _ = _service(tmp_path / "case4", adapter)
        store.config.enabled = False
        await _recover_runtime(service)
        payload = await service.runtime_ensure_dependency(force=False, offline=False)
        assert payload["enabled"] is False
        assert adapter.start_calls == 0
        await service.stop()

    asyncio.run(run_disabled_intent_case())

    # Case 5: stop() retired the service before recover_runtime_intent() finishes -> must not enqueue resume.
    async def run_stopped_before_recovery_case():
        adapter = FlakyAvaultAdapter(fail_before_reconcile=False)
        service, _store, _ = _service(tmp_path / "case5", adapter)
        await service.stop()
        await service.recover_runtime_intent()
        assert service._runtime_resume_authorized is False
        assert service._runtime_resume_task is None
        assert adapter.start_calls == 0

    asyncio.run(run_stopped_before_recovery_case())

    # Case 6: deferred INSTALLING start whose post-install start failed before avault repair must be retried,
    # whereas a deferred start that already reached OK must not be restarted.
    class DeferredStartAdapter(FakeAdapter):
        def __init__(self, *, post_install_health: EngineHealth):
            super().__init__()
            self.post_install_health = post_install_health
            self.first_start = True

        async def start(self):
            self.start_calls += 1
            if self.first_start:
                self.first_start = False
                return EngineStatus(
                    health=EngineHealth.INSTALLING,
                    installed_version=None,
                    verified=False,
                    listen_host="127.0.0.1",
                    listen_port=None,
                    last_check_iso=None,
                )
            return EngineStatus(
                health=EngineHealth.OK,
                installed_version="v7.2.149",
                verified=True,
                listen_host="127.0.0.1",
                listen_port=15132,
                last_check_iso=None,
            )

        async def ensure_installed(self, *, force=False, offline=False):
            self.ensure_calls.append(force)
            self.ensure_offline_calls.append(offline)
            return EngineEnsureResult(
                status=EngineStatus(
                    health=self.post_install_health,
                    installed_version="v7.2.149",
                    verified=True,
                    listen_host="127.0.0.1",
                    listen_port=15132 if self.post_install_health is EngineHealth.OK else None,
                    last_check_iso=None,
                ),
                changed=False,
            )

    async def run_deferred_start_cases():
        # Subcase 6a: deferred start did not reach OK -> runtime_ensure_dependency retries resume.
        failed_adapter = DeferredStartAdapter(post_install_health=EngineHealth.NOT_STARTED)
        service, _store, _ = _service(tmp_path / "case6a", failed_adapter)
        await _recover_runtime(service)
        assert failed_adapter.start_calls == 1
        assert service._runtime_resume_deferred is True

        await service.runtime_ensure_dependency(force=False, offline=False)
        assert service._runtime_resume_task is not None
        await asyncio.wait_for(service._runtime_resume_task, 1)
        assert failed_adapter.start_calls == 2
        assert service._runtime_resume_deferred is False
        await service.stop()

        # Subcase 6b: deferred start already reached OK -> runtime_ensure_dependency clears deferred, no retry.
        ok_adapter = DeferredStartAdapter(post_install_health=EngineHealth.OK)
        ok_service, _ok_store, _ = _service(tmp_path / "case6b", ok_adapter)
        await _recover_runtime(ok_service)
        assert ok_adapter.start_calls == 1
        assert ok_service._runtime_resume_deferred is True

        await ok_service.runtime_ensure_dependency(force=False, offline=False)
        assert ok_service._runtime_resume_deferred is False
        assert ok_adapter.start_calls == 1
        await ok_service.stop()

    asyncio.run(run_deferred_start_cases())


def test_reenable_client_and_controller_rpc_forward_payload(monkeypatch):
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc
    from vibe import model_hub_client

    calls = []

    async def rpc(operation, payload=None):
        calls.append((operation, payload))
        return {"source": {"id": "src_search01"}}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    result = asyncio.run(ModelHubRemoteService().reenable_search_source("src_search01"))

    assert result == {"source": {"id": "src_search01"}}
    assert calls == [("reenable_search_source", {"source_id": "src_search01"})]

    dispatched = []

    async def service_reenable(source_id, payload=None):
        dispatched.append((source_id, payload))
        return {"source": {"id": source_id}}

    service = object.__new__(type("ServiceStub", (), {}))
    service.reenable_search_source = service_reenable
    result = asyncio.run(dispatch_model_hub_rpc(service, "reenable_search_source", {
        "source_id": "src_search01",
    }))

    assert result == {"source": {"id": "src_search01"}}
    assert dispatched == [("src_search01", None)]


def test_reorder_client_preserves_explicit_null_order(monkeypatch):
    from vibe import model_hub_client

    calls = []

    async def rpc(operation, payload=None):
        calls.append((operation, payload))
        return {"sources": {"order": []}, "routes": {}}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)

    asyncio.run(ModelHubRemoteService().reorder_agent_chains("claude", None))

    assert calls == [("reorder_agent_chains", {"backend": "claude", "order": None})]


@pytest.mark.parametrize("empty_input", [False, True])
def test_preview_and_restore_cross_client_and_controller_without_preview_sync(monkeypatch, tmp_path, empty_input):
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc
    from vibe import model_hub_client

    service, store, adapter = _service(tmp_path)
    model_id = "claude-opus-4-6"
    _set_claude_route_fixture(store, ("src_rpc00001",), model_id)
    store.config.agents["claude"].routes[model_id] = ModelHubRouteConfig()
    before = store.config.to_payload()
    calls = []

    async def rpc(operation, payload=None):
        calls.append((operation, payload))
        return await dispatch_model_hub_rpc(service, operation, payload or {})

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    monkeypatch.setattr(model_hub_client, "_rpc_sync", lambda operation, payload=None: asyncio.run(rpc(operation, payload)))
    remote = ModelHubRemoteService()
    override = {"hops": []} if empty_input else None
    draft = remote.preview_agent_chain("claude", model_id, {"manual_override": override})
    assert draft["route_origin"] == "automatic"
    assert draft["manual_override"] is None
    assert store.config.to_payload() == before
    assert adapter.synced == []

    restored = asyncio.run(
        remote.set_agent_chain("claude", model_id, {"hops": []})
        if empty_input else remote.delete_agent_chain("claude", model_id)
    )
    assert restored["chain"] == draft
    assert model_id not in store.config.agents["claude"].routes
    assert calls == [
        ("preview_agent_chain", {"backend": "claude", "model_id": model_id, "chain": {"manual_override": override}}),
        ("set_agent_chain" if empty_input else "delete_agent_chain", {
            "backend": "claude", "model_id": model_id, "chain": override,
        }),
    ]


@pytest.mark.parametrize("empty_input", [False, True])
def test_chain_preview_is_read_only_and_restore_accepts_no_http_body(monkeypatch, tmp_path, empty_input):
    service, store, adapter = _service(tmp_path)
    model_id = "claude-opus-4-6"
    _set_claude_route_fixture(store, ("src_http0001",), model_id)
    store.config.agents["claude"].routes[model_id] = ModelHubRouteConfig()
    before = store.config.to_payload()
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    origin = "http://127.0.0.1:15131"
    headers = csrf_headers(client, origin)
    response = client.post(
        f"/api/models/agents/claude/chain/preview?model={model_id}",
        json={"manual_override": {"hops": []} if empty_input else None}, headers=headers, base_url=origin,
    )
    assert response.status_code == 200
    draft = response.get_json()["chain"]
    assert draft["manual_override"] is None
    assert draft["route_origin"] == "automatic"
    assert store.config.to_payload() == before
    assert adapter.synced == []
    endpoint = f"/api/models/agents/claude/chain?model={model_id}"
    restored = (
        client.put(endpoint, json={"hops": []}, headers=headers, base_url=origin)
        if empty_input else client.delete(endpoint, headers=headers, base_url=origin)
    )
    assert restored.status_code == 200
    assert restored.get_json()["chain"] == draft
    assert model_id not in store.config.agents["claude"].routes


@pytest.mark.parametrize("body", [[], {}, {"manual_override": []}, {"manual_override": {"hops": [], "mode": "manual"}}])
def test_preview_rejects_invalid_shape_without_state_change(monkeypatch, tmp_path, body):
    service, store, adapter = _service(tmp_path)
    before = store.config.to_payload()
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    origin = "http://127.0.0.1:15131"
    response = client.post(
        "/api/models/agents/claude/chain/preview?model=claude-opus-4-6",
        json=body, headers=csrf_headers(client, origin), base_url=origin,
    )
    assert response.status_code in (400, 409)
    assert response.get_json()["ok"] is False
    assert store.config.to_payload() == before
    assert adapter.synced == []


def test_runtime_start_is_allowlisted_by_controller_rpc(tmp_path):
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc

    service, _store, adapter = _service(tmp_path)

    runtime = asyncio.run(dispatch_model_hub_rpc(service, "runtime_start", {}))

    assert runtime["status"]["health"] == "ok"
    assert adapter.start_calls == 1


def test_runtime_stop_is_allowlisted_by_controller_rpc(tmp_path):
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc

    service, store, adapter = _service(tmp_path)
    for backend in ("claude", "codex", "opencode"):
        store.config.agents[backend].mode = "direct"

    runtime = asyncio.run(dispatch_model_hub_rpc(service, "runtime_stop", {}))

    assert runtime["status"]["health"] == "not_started"
    assert adapter.stop_runtime_calls == 1


def test_runtime_install_is_allowlisted_by_controller_rpc(tmp_path):
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc

    class InstallingAdapter(FakeAdapter):
        async def install(self):
            self.install_calls += 1
            return EngineStatus(
                health=EngineHealth.INSTALLING,
                installed_version=None,
                verified=False,
                listen_host="127.0.0.1",
                listen_port=None,
                last_check_iso=None,
            )

        async def status(self):
            return EngineStatus(
                health=EngineHealth.NOT_INSTALLED,
                installed_version=None,
                verified=False,
                listen_host="127.0.0.1",
                listen_port=None,
                last_check_iso=None,
            )

    adapter = InstallingAdapter()
    service = ModelHubService(
        store=MemoryStore(),
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
    )

    runtime = asyncio.run(dispatch_model_hub_rpc(service, "runtime_install", {}))

    assert runtime["status"]["health"] == "installing"
    assert adapter.install_calls == 1


def test_runtime_dependency_ensure_is_allowlisted_without_starting_engine(tmp_path):
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc

    class PinnedAdapter(FakeAdapter):
        async def status(self):
            return EngineStatus(
                health=EngineHealth.NOT_STARTED,
                installed_version="v7.2.149",
                verified=True,
                listen_host="127.0.0.1",
                listen_port=None,
                last_check_iso=None,
            )

    adapter = PinnedAdapter()
    service = ModelHubService(
        store=MemoryStore(),
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
    )

    runtime = asyncio.run(
        dispatch_model_hub_rpc(
            service,
            "runtime_ensure_dependency",
            {"force": True, "offline": True},
        )
    )

    assert runtime["changed"] is True
    assert runtime["enabled"] is True
    assert runtime["status"]["installed_version"] == "v7.2.149"
    assert adapter.ensure_calls == [True]
    assert adapter.ensure_offline_calls == [True]
    assert adapter.start_calls == 0


def test_runtime_dependency_ensure_preserves_closed_install_failure_reason(tmp_path):
    class InstallFailure(RuntimeError):
        reason = "model_hub_engine_archive_download_failed"

    class FailingAdapter(FakeAdapter):
        async def ensure_installed(self, *, force=False, offline=False):
            raise InstallFailure

    service, _store, _adapter = _service(tmp_path, adapter=FailingAdapter())

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.runtime_ensure_dependency())

    assert exc_info.value.code == "engine_down"
    assert exc_info.value.data == {
        "reason": "model_hub_engine_archive_download_failed"
    }


def test_runtime_status_reports_observed_not_installed_state(tmp_path):
    class NotInstalledAdapter(FakeAdapter):
        async def start(self):
            raise AssertionError("runtime_status must not start the engine")

        async def status(self):
            return EngineStatus(
                health=EngineHealth.NOT_INSTALLED,
                installed_version=None,
                verified=False,
                listen_host="127.0.0.1",
                listen_port=None,
                last_check_iso=None,
            )

    service = ModelHubService(
        store=MemoryStore(),
        adapter=NotInstalledAdapter(),
        events=BoundedEventLog(tmp_path / "events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
    )

    runtime = asyncio.run(service.runtime_status())

    assert runtime["status"] == {
        "installed_version": None,
        "verified": False,
        "listening": None,
        "health": "not_installed",
        "last_check": None,
        "error_key": None,
        "error_reason": None,
        "download_failure_cause": None,
        "download_progress": None,
    }


def test_runtime_install_enters_one_idempotent_server_owned_job(tmp_path):
    class InstallingAdapter(FakeAdapter):
        def __init__(self):
            super().__init__()
            self.health = EngineHealth.NOT_INSTALLED

        async def install(self):
            self.install_calls += 1
            self.health = EngineHealth.INSTALLING
            return await self.status()

        async def status(self):
            return EngineStatus(
                health=self.health,
                installed_version=None,
                verified=False,
                listen_host="127.0.0.1",
                listen_port=None,
                last_check_iso=None,
            )

    adapter = InstallingAdapter()
    service = ModelHubService(
        store=MemoryStore(),
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
    )

    first = asyncio.run(service.runtime_install())
    repeated = asyncio.run(service.runtime_install())
    reloaded = asyncio.run(service.runtime_status())

    assert adapter.install_calls == 1
    assert first == repeated == reloaded
    assert first["host_platform"]
    assert first["status"] == {
        "installed_version": None,
        "verified": False,
        "listening": None,
        "health": "installing",
        "last_check": None,
        "error_key": None,
        "error_reason": None,
        "download_failure_cause": None,
        "download_progress": None,
    }
    _assert_valid("runtime-dependency.schema.json", first)


@pytest.mark.asyncio
async def test_runtime_status_carries_download_progress_and_stopped_download_reason(tmp_path, monkeypatch):
    monkeypatch.setattr("core.handlers.model_hub.service_usage_probe._FETCH_WAITS_S", (30,))
    adapter = FakeAdapter()
    adapter.health = EngineHealth.NOT_INSTALLED
    progress = {"downloaded_bytes": 23_000_000, "total_bytes": 54_000_000}

    async def status_with_progress():
        return EngineStatus(
            health=adapter.health,
            installed_version=None,
            verified=False,
            listen_host="127.0.0.1",
            listen_port=None,
            last_check_iso=None,
            download_progress=progress,
        )

    adapter.status = status_with_progress
    service = ModelHubService(
        store=MemoryStore(),
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
    )

    fetching = await service.runtime_status()
    assert fetching["status"]["health"] == "not_installed"
    assert fetching["status"]["download_progress"] == progress
    assert fetching["status"]["error_reason"] is None
    _assert_valid("runtime-dependency.schema.json", fetching)

    # When offline download fails during startup resume, status carries the exact reason token.
    progress = None
    _crossed_starts(adapter, 1, "model_hub_engine_archive_download_failed")
    await service.recover_runtime_intent()
    await asyncio.wait_for(service._runtime_resume_task, 2)
    try:
        stopped = await service.runtime_status()
        assert stopped["status"]["health"] == "down"
        assert stopped["status"]["download_progress"] is None
        assert stopped["status"]["error_reason"] == "model_hub_engine_archive_download_failed"
        _assert_valid("runtime-dependency.schema.json", stopped)
    finally:
        await service.stop()


@pytest.mark.parametrize(
    "health",
    [
        EngineHealth.NOT_STARTED,
        EngineHealth.OK,
        EngineHealth.DEGRADED,
        EngineHealth.DOWN,
        EngineHealth.INSTALLING,
    ],
)
def test_runtime_install_preserves_every_non_installable_state(tmp_path, health):
    class ExistingRuntimeAdapter(FakeAdapter):
        async def install(self):
            raise AssertionError("only not_installed may start installation")

        async def status(self):
            installed = health is not EngineHealth.INSTALLING
            return EngineStatus(
                health=health,
                installed_version="v7.2.95" if installed else None,
                verified=installed,
                listen_host="127.0.0.1",
                listen_port=15220 if health is EngineHealth.OK else None,
                last_check_iso=None,
            )

    service = ModelHubService(
        store=MemoryStore(),
        adapter=ExistingRuntimeAdapter(),
        events=BoundedEventLog(tmp_path / "events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
    )

    runtime = asyncio.run(service.runtime_install())

    assert runtime["status"]["health"] == health.value


def test_runtime_install_rejects_unsupported_server_host_without_mutation(
    monkeypatch,
    tmp_path,
):
    class NotInstalledAdapter(FakeAdapter):
        async def install(self):
            raise RuntimePlatformUnsupportedError

        async def status(self):
            return EngineStatus(
                health=EngineHealth.NOT_INSTALLED,
                installed_version=None,
                verified=False,
                listen_host="127.0.0.1",
                listen_port=None,
                last_check_iso=None,
            )

    monkeypatch.setattr(
        "core.managed_runtime.runtime_platform_tag",
        lambda: "linux-riscv64",
    )
    service = ModelHubService(
        store=MemoryStore(),
        adapter=NotInstalledAdapter(),
        events=BoundedEventLog(tmp_path / "events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
    )

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.runtime_install())

    assert exc_info.value.code == "runtime_platform_unsupported"
    assert exc_info.value.status == 422


def test_discovery_probe_failure_is_not_reported_as_engine_down(tmp_path):
    class DiscoveryFailureAdapter(FakeAdapter):
        async def discover_models(self, vendor, protocol, base_url, credential_ref, *, start_engine=True):
            raise ModelDiscoveryError("upstream rejected the credential")

    store = MemoryStore()
    adapter = DiscoveryFailureAdapter()
    service = ModelHubService(
        store=store,
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
    )

    with pytest.raises(ModelHubError) as error:
        asyncio.run(
            _create_source(
                service,
                {
                    "kind": "api_key",
                    "vendor": "openai",
                    "key": "sk-test-invalid-but-syntactically-valid",
                },
            )
        )

    assert error.value.code == "discovery_failed"
    assert adapter.revoked == ["cred_test001"]
    assert store.config.sources == []


def test_api_key_create_route_persists_client_nonce_for_list_reconciliation(
    monkeypatch,
    tmp_path,
):
    service, store, adapter = _service(tmp_path)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    request_body = {
        "kind": "api_key",
        "vendor": "custom",
        "display_name": "Relay",
        "base_url": "https://relay.example/v1",
        "key": "sk-test-source-create-nonce",
        "client_nonce": "scn_01j5w8z7p4n6q2rt",
    }

    response = client.post(
        "/api/models/sources",
        json=request_body,
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert response.status_code == 201
    body = response.get_json()
    _assert_envelope(body)
    assert body["source"]["client_nonce"] == request_body["client_nonce"]
    _assert_valid("source.schema.json", body["source"])
    assert store.config.sources[0].client_nonce == request_body["client_nonce"]
    assert adapter.secret_lengths == [
        len(request_body["key"]),
        len(request_body["key"]),
    ]
    assert request_body["key"] not in json.dumps(body)

    listed = client.get("/api/models/sources", base_url=base_url).get_json()
    assert [source["client_nonce"] for source in listed["sources"]] == [request_body["client_nonce"]]


@pytest.mark.parametrize(
    "client_nonce",
    [None, "scn_short", "SCN_01j5w8z7p4n6q2rt", "scn_01j5w8z7p4n6q2r!"],
)
def test_source_create_rejects_invalid_client_nonce_before_upstream(
    tmp_path,
    client_nonce,
):
    service, store, adapter = _service(tmp_path)

    with pytest.raises(ModelHubError) as rejected:
        asyncio.run(
            service.create_source(
                {
                    "kind": "api_key",
                    "vendor": "custom",
                    "key": "sk-test-invalid-source-create-nonce",
                    "client_nonce": client_nonce,
                }
            )
        )

    assert rejected.value.code == "discovery_failed"
    assert adapter.secret_lengths == []
    assert store.config.sources == []


def test_source_create_nonce_covers_in_flight_committed_and_deleted_states(tmp_path):
    async def scenario():
        class BlockingObservationAdapter(FakeAdapter):
            def __init__(self):
                super().__init__()
                self.observation_started = asyncio.Event()
                self.release_observation = asyncio.Event()
                self.block_once = True

            async def observe_source(
                self,
                vendor,
                base_url,
                credential_ref,
                protocol_order,
            ):
                if self.block_once:
                    self.block_once = False
                    self.observation_started.set()
                    await self.release_observation.wait()
                return await super().observe_source(
                    vendor,
                    base_url,
                    credential_ref,
                    protocol_order,
                )

        store = MemoryStore()
        adapter = BlockingObservationAdapter()
        service = ModelHubService(
            store=store,
            adapter=adapter,
            events=BoundedEventLog(tmp_path / "events.json"),
            oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
            revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        )
        payload = {
            "kind": "api_key",
            "vendor": "custom",
            "display_name": "Relay",
            "base_url": "https://relay.example/v1",
            "key": "sk-test-source-create-state-machine",
            "client_nonce": "scn_01j5w8z7p4n6q2rt",
        }

        first = asyncio.create_task(service.create_source(payload))
        await adapter.observation_started.wait()
        before_retry_work = list(adapter.secret_lengths)
        with pytest.raises(ModelHubError) as in_flight:
            await service.create_source(payload)
        assert in_flight.value.code == "source_create_in_progress"
        assert in_flight.value.status == 409
        assert adapter.secret_lengths == before_retry_work

        adapter.release_observation.set()
        committed = await first
        after_commit_work = list(adapter.secret_lengths)
        with pytest.raises(ModelHubError) as conflict:
            await service.create_source(payload)
        assert conflict.value.code == "source_nonce_conflict"
        assert conflict.value.status == 409
        assert adapter.secret_lengths == after_commit_work
        assert [
            source["client_nonce"]
            for source in service.list_sources()
            if source.get("client_nonce") == payload["client_nonce"]
        ] == [payload["client_nonce"]]

        with pytest.raises(ModelHubError) as delete_guard:
            await service.delete_source(committed["source"]["id"])
        await service.delete_source(
            committed["source"]["id"],
            force=True,
            confirmed_remove_hops=delete_guard.value.data["would_remove_hops"],
            confirmed_interruptions=delete_guard.value.data["would_interrupt"],
        )
        recreated = await service.create_source(payload)
        assert recreated["source"]["id"] != committed["source"]["id"]
        assert recreated["source"]["client_nonce"] == payload["client_nonce"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "malformed_fields",
    [
        pytest.param({"protocol_order": ["anthropic"]}, id="retired-protocol-order"),
        pytest.param({"protocol": None}, id="null-protocol"),
        pytest.param({"protocol": "unknown"}, id="unknown-protocol"),
        pytest.param(
            {"accept_unavailable_inventory": "yes"},
            id="non-boolean-unavailable-inventory-consent",
        ),
        pytest.param({"billing": "credits"}, id="billing"),
        pytest.param(
            {
                "models": [
                    {
                        "id": "duplicate-model",
                        "origin": "manual",
                        "reasoning_efforts": [],
                    },
                    {
                        "id": "duplicate-model",
                        "origin": "manual",
                        "reasoning_efforts": [],
                    },
                ]
            },
            id="duplicate-models",
        ),
    ],
)
def test_source_create_validates_all_fields_before_every_nonce_state(
    tmp_path,
    malformed_fields,
):
    async def scenario():
        class BlockingObservationAdapter(FakeAdapter):
            def __init__(self):
                super().__init__()
                self.observation_started = asyncio.Event()
                self.release_observation = asyncio.Event()
                self.block_once = True

            async def observe_source(
                self,
                vendor,
                base_url,
                credential_ref,
                protocol_order,
            ):
                if self.block_once:
                    self.block_once = False
                    self.observation_started.set()
                    await self.release_observation.wait()
                return await super().observe_source(
                    vendor,
                    base_url,
                    credential_ref,
                    protocol_order,
                )

        adapter = BlockingObservationAdapter()
        service = ModelHubService(
            store=MemoryStore(),
            adapter=adapter,
            events=BoundedEventLog(tmp_path / "events.json"),
            oauth_flows=OAuthFlowRegistry(tmp_path / "oauth-flows.json"),
            revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        )
        payload = {
            "kind": "api_key",
            "vendor": "custom",
            "key": "sk-test-source-create-probe-order",
            "client_nonce": "scn_01j5w8z7p4n6q2rt",
        }
        malformed = {**payload, **malformed_fields}

        unclaimed_work = list(adapter.secret_lengths)
        with pytest.raises(ModelHubError) as unclaimed:
            await service.create_source(
                {
                    **malformed,
                    "client_nonce": "scn_01j5w8z7p4n6q2ru",
                }
            )
        assert unclaimed.value.code == "discovery_failed"
        assert adapter.secret_lengths == unclaimed_work

        first = asyncio.create_task(service.create_source(payload))
        await adapter.observation_started.wait()
        in_flight_work = list(adapter.secret_lengths)
        with pytest.raises(ModelHubError) as in_flight:
            await service.create_source(malformed)
        assert in_flight.value.code == "discovery_failed"
        assert adapter.secret_lengths == in_flight_work

        adapter.release_observation.set()
        await first
        committed_work = list(adapter.secret_lengths)
        with pytest.raises(ModelHubError) as committed:
            await service.create_source(malformed)
        assert committed.value.code == "discovery_failed"
        assert adapter.secret_lengths == committed_work

        recreated = await service.create_source(
            {
                **payload,
                "client_nonce": "scn_01j5w8z7p4n6q2ru",
            }
        )
        assert recreated["source"]["client_nonce"] == "scn_01j5w8z7p4n6q2ru"

    asyncio.run(scenario())


def test_source_create_nonce_releases_only_after_credential_cleanup(tmp_path):
    async def scenario():
        adapter = FakeAdapter()
        adapter.observation = SourceObservation(
            outcome=ObservationOutcome.AUTHENTICATION_FAILED,
            reachable=True,
            authenticated=False,
            protocol=None,
            discovery=ObservationDiscovery.NOT_ATTEMPTED,
            models=(),
        )
        service = ModelHubService(
            store=MemoryStore(),
            adapter=adapter,
            events=BoundedEventLog(tmp_path / "events.json"),
            oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
            revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        )
        payload = {
            "kind": "api_key",
            "vendor": "custom",
            "key": "sk-test-source-create-retry",
            "client_nonce": "scn_01j5w8z7p4n6q2rt",
        }

        with pytest.raises(ModelHubError) as rejected:
            await service.create_source(payload)
        assert rejected.value.code == "discovery_failed"
        assert adapter.revoked == ["cred_test001"]

        adapter.observation = None
        created = await service.create_source(payload)
        assert created["source"]["client_nonce"] == payload["client_nonce"]

    asyncio.run(scenario())


def test_source_create_nonce_retains_unsettled_cleanup_until_restart(tmp_path):
    async def scenario():
        class CleanupFailingAdapter(FakeAdapter):
            async def revoke_credential(self, credential_ref):
                raise RuntimeError("cleanup unavailable")

        class UnwritableRevocations(CredentialRevocationJournal):
            def add(self, source_id, credential_ref, *, operation="revoke_credential"):
                raise OSError("journal unavailable")

        store = MemoryStore()
        adapter = CleanupFailingAdapter()
        adapter.observation = SourceObservation(
            outcome=ObservationOutcome.AUTHENTICATION_FAILED,
            reachable=True,
            authenticated=False,
            protocol=None,
            discovery=ObservationDiscovery.NOT_ATTEMPTED,
            models=(),
        )
        service = ModelHubService(
            store=store,
            adapter=adapter,
            events=BoundedEventLog(tmp_path / "events.json"),
            oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
            revocations=UnwritableRevocations(tmp_path / "revocations.json"),
        )
        payload = {
            "kind": "api_key",
            "vendor": "custom",
            "key": "sk-test-source-create-cleanup",
            "client_nonce": "scn_01j5w8z7p4n6q2rt",
        }

        with pytest.raises(ModelHubError) as cleanup_failed:
            await service.create_source(payload)
        assert cleanup_failed.value.code == "engine_down"
        upstream_work = list(adapter.secret_lengths)

        with pytest.raises(ModelHubError) as retained:
            await service.create_source(payload)
        assert retained.value.code == "source_create_in_progress"
        assert adapter.secret_lengths == upstream_work

        restarted_adapter = FakeAdapter()
        restarted = ModelHubService(
            store=store,
            adapter=restarted_adapter,
            events=BoundedEventLog(tmp_path / "restarted-events.json"),
            oauth_flows=OAuthFlowRegistry(tmp_path / "restarted-oauth-flows.json"),
            revocations=CredentialRevocationJournal(tmp_path / "restarted-revocations.json"),
        )
        created = await restarted.create_source(payload)
        assert created["source"]["client_nonce"] == payload["client_nonce"]

    asyncio.run(scenario())


def test_source_create_nonce_reconciles_pending_revocations_before_retry(tmp_path):
    async def scenario():
        class OrderedAdapter(FakeAdapter):
            def __init__(self):
                super().__init__()
                self.operations = []

            async def sync_sources(self, bindings):
                self.operations.append("sync")
                await super().sync_sources(bindings)

            async def revoke_credential(self, credential_ref):
                self.operations.append(f"revoke:{credential_ref}")
                await super().revoke_credential(credential_ref)

            async def provision_transient_credential(self, vendor, secret, base_url):
                self.operations.append("provision_transient")
                return await super().provision_transient_credential(
                    vendor,
                    secret,
                    base_url,
                )

        journal_path = tmp_path / "revocations.json"
        journal = CredentialRevocationJournal(journal_path)
        journal.add("src_failed01", "cred_orphaned")
        adapter = OrderedAdapter()
        service = ModelHubService(
            store=MemoryStore(),
            adapter=adapter,
            events=BoundedEventLog(tmp_path / "events.json"),
            oauth_flows=OAuthFlowRegistry(tmp_path / "oauth-flows.json"),
            revocations=CredentialRevocationJournal(journal_path),
        )

        created = await service.create_source(
            {
                "kind": "api_key",
                "vendor": "custom",
                "key": "sk-test-source-create-reconcile",
                "client_nonce": "scn_01j5w8z7p4n6q2rt",
            }
        )

        assert created["source"]["client_nonce"] == "scn_01j5w8z7p4n6q2rt"
        assert adapter.operations[:3] == [
            "sync",
            "revoke:cred_orphaned",
            "provision_transient",
        ]
        assert service.revocations.list() == []

    asyncio.run(scenario())


def test_source_create_nonce_owns_permanent_credential_through_cancellation(tmp_path):
    async def scenario():
        class BlockingProvisionAdapter(FakeAdapter):
            def __init__(self):
                super().__init__()
                self.provision_started = asyncio.Event()
                self.release_provision = asyncio.Event()

            async def provision_credential(self, vendor, protocol, secret, base_url):
                self.provision_started.set()
                await self.release_provision.wait()
                return await super().provision_credential(
                    vendor,
                    protocol,
                    secret,
                    base_url,
                )

        adapter = BlockingProvisionAdapter()
        service = ModelHubService(
            store=MemoryStore(),
            adapter=adapter,
            events=BoundedEventLog(tmp_path / "events.json"),
            oauth_flows=OAuthFlowRegistry(tmp_path / "oauth-flows.json"),
            revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        )
        payload = {
            "kind": "api_key",
            "vendor": "custom",
            "key": "sk-test-source-create-cancel",
            "client_nonce": "scn_01j5w8z7p4n6q2rt",
        }

        create = asyncio.create_task(service.create_source(payload))
        await adapter.provision_started.wait()
        revoked_before_cancel = list(adapter.revoked)
        create.cancel()
        adapter.release_provision.set()
        with pytest.raises(asyncio.CancelledError):
            await create

        assert adapter.revoked == [*revoked_before_cancel, "cred_test002"]
        assert service.revocations.list() == []
        recreated = await service.create_source(payload)
        assert recreated["source"]["client_nonce"] == payload["client_nonce"]

    asyncio.run(scenario())


def test_agents_endpoint_projects_builtin_models(tmp_path):
    """list_agents() carries each fixed menu from the backend catalog."""
    from vibe.backend_model_catalog import load_bundled_catalog, visible_backend_model_entries

    service, _store, _adapter = _service(tmp_path)
    agents = {agent["backend"]: agent for agent in service.list_agents()}
    for agent in agents.values():
        _assert_valid("agent-supply.schema.json", agent)

    catalog = load_bundled_catalog()
    for backend in ("claude", "codex"):
        expected = [entry["id"] for entry in visible_backend_model_entries(backend, catalog)]
        assert expected, f"bundled catalog must list built-in {backend} models"
        assert agents[backend]["builtin_models"] == expected

    assert agents["opencode"]["builtin_models"] is None


def test_agents_project_one_shared_backend_catalog_contract(tmp_path):
    service, _store, _adapter = _service(tmp_path)
    agents = {agent["backend"]: agent for agent in service.list_agents()}

    claude_models = agents["claude"]["catalog_models"]
    assert claude_models
    assert all(model["id"] != "default" for model in claude_models)
    assert all(model["locked"] is False for model in claude_models)
    assert all(model["routeable"] is True for model in claude_models)
    assert agents["codex"]["catalog_models"]
    assert agents["opencode"]["catalog_models"] == []


def test_catalog_model_protocol_condition_is_identical_in_both_contracts():
    model = {
        "id": "fixture-model",
        "display_name": None,
        "origin": "manual",
        "models_dev_id": None,
        "context_window": None,
        "max_output_tokens": None,
        "input_modalities": [],
        "output_modalities": [],
        "supports_tools": None,
        "supports_reasoning": None,
        "reasoning_efforts": [],
        "locked": False,
        "routeable": True,
    }
    supply_validator = Draft7Validator(
        _schema("agent-supply.schema.json"),
        registry=_api_response_registry(),
    )
    catalog_validator = Draft7Validator(
        {"$ref": "model-hub/api-response.schema.json#/definitions/AgentCatalogResponse"},
        registry=_api_response_registry(),
    )

    for backend in ("claude", "codex", "opencode"):
        for carries_protocol in (False, True):
            row = {
                **model,
                **(
                    {"native_protocol": "openai_responses"}
                    if carries_protocol
                    else {}
                ),
            }
            expected_valid = carries_protocol is (backend == "opencode")
            supply = {
                "backend": backend,
                "mode": "hub",
                "menu_kind": "open" if backend == "opencode" else "fixed",
                "catalog_models": [row],
            }
            catalog = {
                "ok": True,
                "contract_version": CONTRACT_VERSION,
                "agent": {
                    "backend": backend,
                    "mode": "hub",
                    "catalog_models": [row],
                },
            }
            assert (not list(supply_validator.iter_errors(supply))) is expected_valid
            assert (not list(catalog_validator.iter_errors(catalog))) is expected_valid


@pytest.mark.parametrize(
    ("backend", "model_id"),
    (
        ("claude", "claude-deepseek-v4"),
        ("codex", "deepseek-v4"),
        ("opencode", "deepseek-v4"),
    ),
)
def test_backend_catalog_add_edit_and_runtime_refresh(
    tmp_path,
    backend,
    model_id,
):
    service, store, _adapter = _service(tmp_path)
    refreshed = []

    async def refresh(changed_backend):
        refreshed.append(changed_backend)

    service.backend_catalog_changed = refresh
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == backend)
    added = {
        "id": model_id,
        "display_name": "DeepSeek V4",
        "origin": "models_dev",
        "models_dev_id": "deepseek/deepseek-v4",
        "context_window": 1_048_576,
        "max_output_tokens": 131_072,
        "input_modalities": ["text", "image"],
        "output_modalities": ["text"],
        "supports_tools": True,
        "supports_reasoning": True,
        "reasoning_efforts": ["low", "high"],
        "locked": False,
        "routeable": True,
        # Server-derived like ``locked``: a client may send back the row it read, and the read states it again.
        "effort_menu": {"omitted": [], "not_on": {}},
        "fast_mode": False,
        "fast_mode_confirmed": None,
    }
    if backend == "opencode":
        added["native_protocol"] = "openai_responses"

    response = asyncio.run(service.set_agent_models(backend, baseline, [*baseline, added]))

    assert response["agent"]["catalog_models"][-1] == added
    assert model_id not in store.config.agents[backend].routes
    assert refreshed == [backend]
    if backend == "opencode":
        assert store.config.agents[backend].menu.checked == [model_id]

    edited = {**added, "display_name": "DeepSeek V4 edited", "context_window": 262_144}
    desired_catalog = (
        [response["agent"]["catalog_models"][0], edited, *response["agent"]["catalog_models"][1:-1]]
        if backend == "claude"
        else [edited, *response["agent"]["catalog_models"][:-1]]
    )
    edited_response = asyncio.run(
        service.set_agent_models(
            backend,
            response["agent"]["catalog_models"],
            desired_catalog,
        )
    )
    assert next(model for model in edited_response["agent"]["catalog_models"] if model["id"] == model_id) == edited
    if backend != "claude":
        assert edited_response["agent"]["catalog_models"][0] == edited
    assert refreshed == [backend, backend]


def test_backend_catalog_candidates_project_builtin_provider_and_current_rows(
    monkeypatch,
    tmp_path,
):
    service, store, _adapter = _service(tmp_path)
    overlong_effort = "x" * 65
    first = ModelHubSourceConfig(
        id="src_first0001",
        kind="api_key",
        vendor="openai",
        display_name="First provider",
        protocol="openai_responses",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="shared-provider-model",
                provenance="discovered",
                display_name="First label",
                reasoning_efforts=["low"],
            ),
            ModelHubModelConfig(
                id="new-provider-model",
                provenance="discovered",
                display_name="First proposal",
                reasoning_efforts=["low"],
            ),
        ],
        credential_ref="cred_first0001",
    )
    second = ModelHubSourceConfig(
        id="src_second001",
        kind="api_key",
        vendor="custom",
        display_name="Second provider",
        protocol="openai_chat",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="shared-provider-model",
                provenance="manual",
                display_name="Second label",
                reasoning_efforts=["high", overlong_effort],
            ),
            ModelHubModelConfig(
                id="new-provider-model",
                provenance="manual",
                display_name="   ",
                reasoning_efforts=["   ", " high ", overlong_effort],
            ),
        ],
        credential_ref="cred_second001",
    )
    store.config.sources = [first, second]
    agent = store.config.agents["codex"]
    agent.sources.order = [second.id, first.id]
    agent.models.append(
        ModelHubBackendModelConfig(
            id="shared-provider-model",
            origin="provider",
            display_name="Saved label",
        )
    )
    legacy_overlong_id = "x" * (256 + 1)
    agent.models.append(
        ModelHubBackendModelConfig(
            id=legacy_overlong_id,
            origin="manual",
        )
    )
    agent.routes["shared-provider-model"] = ModelHubRouteConfig()
    agent.routes[legacy_overlong_id] = ModelHubRouteConfig()
    agent.removed_model_ids.extend(["gpt-restorable", "gpt-withdrawn"])
    existing_builtin_id = agent.models[0].id
    monkeypatch.setattr(
        service,
        "_current_builtin_models",
        lambda _backend: [
            {"id": existing_builtin_id},
            {
                "id": "gpt-restorable",
                "display_name": " GPT Restorable ",
                "reasoning_efforts": [" low ", "   ", overlong_effort],
            },
        ],
    )

    candidates = service.agent_model_candidates("codex")

    assert candidates["builtin"] == [
        {
            "id": "gpt-restorable",
            "display_name": "GPT Restorable",
            "reasoning_efforts": ["low"],
            "suppliers": [],
            "origin": "builtin",
        }
    ]
    current = next(item for item in candidates["in_list"] if item["id"] == "shared-provider-model")
    assert current == {
        "id": "shared-provider-model",
        "display_name": "Saved label",
        "reasoning_efforts": [],
        "suppliers": [
            {
                "source_id": second.id,
                "source_name": second.display_name,
                "model_id": "shared-provider-model",
            },
            {
                "source_id": first.id,
                "source_name": first.display_name,
                "model_id": "shared-provider-model",
            },
        ],
        "origin": "provider",
        "group_if_removed": "providers",
    }
    assert candidates["providers"] == [
        {
            "id": "new-provider-model",
            "display_name": "First proposal",
            "reasoning_efforts": ["low", "high"],
            "suppliers": [
                {
                    "source_id": second.id,
                    "source_name": second.display_name,
                    "model_id": "new-provider-model",
                },
                {
                    "source_id": first.id,
                    "source_name": first.display_name,
                    "model_id": "new-provider-model",
                },
            ],
            "origin": "provider",
        }
    ]
    assert len(candidates["in_list"]) == len(service.backend_catalog_models("codex"))
    assert next(
        item for item in candidates["in_list"] if item["id"] == existing_builtin_id
    )["group_if_removed"] == "builtin"
    assert next(
        item for item in candidates["in_list"] if item["id"] == legacy_overlong_id
    )["group_if_removed"] is None
    assert all("group_if_removed" not in item for item in candidates["builtin"])
    assert all("group_if_removed" not in item for item in candidates["providers"])
    assert legacy_overlong_id in {item["id"] for item in candidates["in_list"]}
    assert "gpt-withdrawn" not in {item["id"] for group in candidates.values() for item in group}
    validator = Draft7Validator(
        {"$ref": ("model-hub/api-response.schema.json#/definitions/AgentModelCandidatesResponse")},
        registry=_api_response_registry(),
        format_checker=FormatChecker(),
    )
    assert not list(
        validator.iter_errors(
            {
                "ok": True,
                "contract_version": CONTRACT_VERSION,
                "candidates": candidates,
            }
        )
    )
    rolling_upgrade = copy.deepcopy(candidates)
    for item in rolling_upgrade["in_list"]:
        item.pop("group_if_removed")
    assert not list(
        validator.iter_errors(
            {
                "ok": True,
                "contract_version": CONTRACT_VERSION,
                "candidates": rolling_upgrade,
            }
        )
    )
    invalid_group = copy.deepcopy(candidates)
    invalid_group["builtin"][0]["group_if_removed"] = "builtin"
    assert list(
        validator.iter_errors(
            {
                "ok": True,
                "contract_version": CONTRACT_VERSION,
                "candidates": invalid_group,
            }
        )
    )


def test_opencode_candidates_collapse_suppliers_into_one_bare_identity(tmp_path):
    service, store, _adapter = _service(tmp_path)
    sources = [
        ModelHubSourceConfig(
            id=f"src_custom00{index}",
            kind="api_key",
            vendor=vendor,
            display_name=f"Relay {index}",
            protocol="openai_chat",
            supply_channel="hub",
            billing="metered",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[ModelHubModelConfig(id="shared-model", provenance="discovered")],
            credential_ref=f"cred_custom00{index}",
        )
        for index, vendor in enumerate(("relay-a", "relay-b"), start=1)
    ]
    store.config.sources = sources
    store.config.agents["opencode"].sources.order = [source.id for source in sources]

    candidates = service.agent_model_candidates("opencode")

    assert candidates["builtin"] == []
    assert [item["id"] for item in candidates["providers"]] == ["shared-model"]
    assert candidates["providers"][0]["native_protocol"] == "openai_responses"
    assert [supplier["source_id"] for supplier in candidates["providers"][0]["suppliers"]] == [
        source.id for source in sources
    ]


def test_candidate_protocol_projection_is_total_only_for_opencode(tmp_path):
    from vibe.models_dev_catalog import native_protocol_for_model_id

    service, store, _adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_protocol1",
        kind="api_key",
        vendor="custom",
        display_name="Protocol fixtures",
        protocol="openai_chat",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(id="claude-protocol-fixture", provenance="discovered"),
            ModelHubModelConfig(id="gpt-protocol-fixture", provenance="discovered"),
        ],
        credential_ref="cred_protocol1",
    )
    store.config.sources = [source]
    for agent in store.config.agents.values():
        agent.sources.order = [source.id]

    for backend in ("claude", "codex", "opencode"):
        candidates = service.agent_model_candidates(backend)
        rows = [row for group in candidates.values() for row in group]
        assert rows
        for row in rows:
            assert ("native_protocol" in row) is (backend == "opencode")
            if backend == "opencode":
                assert row["native_protocol"] == native_protocol_for_model_id(
                    row["id"]
                )


def test_provider_candidates_carry_exact_models_dev_description(tmp_path):
    service, store, _adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_enrich001",
        kind="api_key",
        vendor="custom",
        display_name="Relay",
        protocol="openai_chat",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            # Bare `/v1/models` discovery: nothing but the id.
            ModelHubModelConfig(id="gpt-described", provenance="discovered"),
            ModelHubModelConfig(
                id="gpt-9-example-high",
                provenance="discovered",
                display_name="Relay label",
                reasoning_efforts=["high"],
            ),
            ModelHubModelConfig(id="gpt-unknown", provenance="discovered"),
            ModelHubModelConfig(id="gpt-no-reasoning", provenance="discovered"),
            # A near neighbour of a catalog id, which must not borrow its row.
            ModelHubModelConfig(id="gpt-described-mini", provenance="discovered"),
            ModelHubModelConfig(id="claude-unknown", provenance="discovered"),
            ModelHubModelConfig(
                id="gpt-relay-reasons",
                provenance="discovered",
                reasoning_efforts=["low", "high"],
            ),
        ],
        credential_ref="cred_enrich001",
    )
    store.config.sources = [source]
    for agent in store.config.agents.values():
        agent.sources.order = [source.id]
    service.models_dev_catalog = lambda: {
        "openai": {
            "name": "OpenAI",
            "models": {
                "gpt-described": {
                    "name": "GPT Described",
                    "reasoning": True,
                    "reasoning_options": [{"type": "effort", "values": ["low", "high"]}],
                    "tool_call": True,
                    "modalities": {"input": ["text", "image"], "output": ["text"]},
                    "limit": {"context": 400_000, "output": 128_000},
                },
                "gpt-9-example": {
                    "name": "Catalog label",
                    "reasoning": True,
                    "reasoning_options": [{"type": "effort", "values": ["low"]}],
                },
                "gpt-no-reasoning": {"name": "GPT No Reasoning", "reasoning": False},
                "gpt-relay-reasons": {"name": "GPT Relay Reasons", "reasoning": False},
            },
        }
    }

    rows = {row["id"]: row for row in service.agent_model_candidates("codex")["providers"]}

    assert rows["gpt-described"] == {
        "id": "gpt-described",
        "display_name": "GPT Described",
        "reasoning_efforts": ["low", "high"],
        "suppliers": rows["gpt-described"]["suppliers"],
        "origin": "provider",
        "models_dev_id": "openai/gpt-described",
        "match_kind": "exact",
        "context_window": 400_000,
        "max_output_tokens": 128_000,
        "input_modalities": ["text", "image"],
        "output_modalities": ["text"],
        "supports_tools": True,
        "supports_reasoning": True,
    }
    # What the suppliers state wins; models.dev only fills what they left unsaid.
    assert rows["gpt-9-example-high"]["display_name"] == "Relay label"
    assert rows["gpt-9-example-high"]["reasoning_efforts"] == ["high"]
    assert rows["gpt-9-example-high"]["models_dev_id"] == "openai/gpt-9-example"
    assert rows["gpt-9-example-high"]["match_kind"] == "closest"
    # Nobody states a ladder: the tiers the backend's request protocol accepts —
    # fixed for Codex and Claude, the model family's for OpenCode — and no
    # description.
    openai = ["minimal", "low", "medium", "high", "xhigh"]
    anthropic = ["low", "medium", "high", "xhigh", "max"]
    for model_id in ("gpt-unknown", "gpt-described-mini", "claude-unknown"):
        assert rows[model_id]["reasoning_efforts"] == openai
    assert "models_dev_id" not in rows["gpt-unknown"]
    assert "models_dev_id" not in rows["gpt-described-mini"]
    elsewhere = {
        backend: {row["id"]: row for row in service.agent_model_candidates(backend)["providers"]}
        for backend in ("claude", "opencode")
    }
    assert elsewhere["claude"]["gpt-unknown"]["reasoning_efforts"] == anthropic
    assert elsewhere["opencode"]["gpt-unknown"]["reasoning_efforts"] == openai
    assert elsewhere["opencode"]["claude-unknown"]["reasoning_efforts"] == anthropic
    # A supplier's ladder is not switched off by the catalog's reasoning flag.
    assert rows["gpt-relay-reasons"]["reasoning_efforts"] == ["low", "high"]
    assert rows["gpt-relay-reasons"]["supports_reasoning"] is None
    # A model stated not to reason gets no invented ladder.
    assert rows["gpt-no-reasoning"]["reasoning_efforts"] == []
    assert rows["gpt-no-reasoning"]["supports_reasoning"] is False


def test_provider_candidates_survive_an_unreadable_models_dev_catalog(tmp_path):
    service, store, _adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_enrich002",
        kind="api_key",
        vendor="custom",
        display_name="Relay",
        protocol="openai_chat",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id="gpt-described", provenance="discovered")],
        credential_ref="cred_enrich002",
    )
    store.config.sources = [source]
    store.config.agents["codex"].sources.order = [source.id]

    def unreadable():
        raise RuntimeError("cache is corrupt")

    service.models_dev_catalog = unreadable

    [row] = service.agent_model_candidates("codex")["providers"]

    assert row["id"] == "gpt-described"
    assert "models_dev_id" not in row


def test_candidates_exclude_only_noncanonical_ids(monkeypatch, tmp_path):
    service, store, _adapter = _service(tmp_path)
    invalid_claude_id = "not-a-claude-family"
    unencodable = "claude-invalid\ud800"
    source = ModelHubSourceConfig(
        id="src_invalid001",
        kind="api_key",
        vendor="custom",
        display_name="Invalid inventory",
        protocol="anthropic",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(id=invalid_claude_id, provenance="manual"),
            ModelHubModelConfig(id=unencodable, provenance="discovered"),
        ],
        credential_ref="cred_invalid001",
    )
    store.config.sources = [source]
    store.config.agents["claude"].sources.order = [source.id]
    monkeypatch.setattr(
        service,
        "_builtin_snapshots",
        lambda _backends: {
            "claude": {
                "generation": "invalid-candidate-snapshot",
                "models": [
                    {"id": invalid_claude_id},
                    {"id": unencodable},
                ],
            }
        },
    )

    candidates = service.agent_model_candidates("claude")

    ids = {item["id"] for group in candidates.values() for item in group}
    assert invalid_claude_id in ids
    assert unencodable not in ids


def test_provider_order_is_a_projection_not_a_catalog_edit(tmp_path):
    service, store, _adapter = _service(tmp_path)
    raw = ["xhigh", "z-tier", "high", "a-tier", "medium", "low"]
    agent = store.config.agents["vibey"]
    agent.models = [ModelHubBackendModelConfig(id="provider-model", origin="provider", reasoning_efforts=raw),
                    ModelHubBackendModelConfig(id="manual-model", origin="manual", reasoning_efforts=raw)]
    baseline = service.get_agent_sources("vibey")["catalog_models"]
    assert baseline[0]["reasoning_efforts"] == ["low", "medium", "high", "xhigh", "z-tier", "a-tier"]
    assert baseline[1]["reasoning_efforts"] == raw
    desired = [{**baseline[0], "display_name": "Edited"}, baseline[1]]
    asyncio.run(service.set_agent_models("vibey", baseline, desired))
    saved = store.config.agents["vibey"].models[0]
    assert saved.display_name == "Edited" and saved.reasoning_efforts == raw


def test_backend_catalog_add_validates_supplier_echo_and_stores_draft_literally(
    tmp_path,
):
    service, store, _adapter = _service(tmp_path)
    model_id = "provider-model"
    sources = [
        ModelHubSourceConfig(
            id=f"src_supply00{index}",
            kind="api_key",
            vendor="openai",
            display_name=f"Supplier {index}",
            protocol="openai_responses",
            supply_channel="hub",
            billing="metered",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[
                ModelHubModelConfig(
                    id=model_id,
                    provenance="manual" if index == 2 else "discovered",
                    display_name=f"Proposed {index}",
                    reasoning_efforts=["high"],
                )
            ],
            credential_ref=f"cred_supply00{index}",
        )
        for index in (1, 2)
    ]
    store.config.sources = sources
    agent = store.config.agents["codex"]
    agent.sources.order = [source.id for source in reversed(sources)]
    baseline = service.backend_catalog_models("codex")
    added = {
        "id": model_id,
        "display_name": None,
        "origin": "provider",
        "models_dev_id": None,
        "context_window": None,
        "max_output_tokens": None,
        "input_modalities": [],
        "output_modalities": [],
        "supports_tools": None,
        "supports_reasoning": None,
        "reasoning_efforts": [],
        "locked": False,
        "routeable": True,
        "effort_menu": {"omitted": [], "not_on": {}},
        "fast_mode": False,
        "fast_mode_confirmed": None,
    }
    before = store.config.to_payload()

    result = asyncio.run(
        service.set_agent_models(
            "codex",
            baseline,
            [*baseline, added],
            expected_suppliers={
                model_id: [{"source_id": source.id, "model_id": model_id} for source in reversed(sources)]
            },
        )
    )

    assert result["agent"]["catalog_models"][-1] == added
    assert model_id not in store.config.agents["codex"].routes
    assert [(hop["source_id"], hop["model_id"]) for hop in service.agent_chain("codex", model_id)["chain"]] == [
        (source.id, model_id) for source in reversed(sources)
    ]
    after = store.config.to_payload()
    assert after["sources"] == before["sources"]
    assert after["agents"]["claude"] == before["agents"]["claude"]
    assert after["agents"]["opencode"] == before["agents"]["opencode"]
    assert {key: value for key, value in after["agents"]["codex"]["routes"].items() if key != model_id} == before[
        "agents"
    ]["codex"]["routes"]


def test_backend_catalog_supplier_change_refuses_without_committing(tmp_path):
    service, store, adapter = _service(tmp_path)
    model_id = "provider-stale-model"
    source = ModelHubSourceConfig(
        id="src_stale0001",
        kind="api_key",
        vendor="openai",
        display_name="Current supplier",
        protocol="openai_responses",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id=model_id, provenance="discovered")],
        credential_ref="cred_stale0001",
    )
    store.config.sources = [source]
    store.config.agents["codex"].sources.order = [source.id]
    baseline = service.backend_catalog_models("codex")
    added = {**baseline[0], "id": model_id, "origin": "provider"}
    before = store.config.to_payload()

    with pytest.raises(ModelHubError) as raised:
        asyncio.run(
            service.set_agent_models(
                "codex",
                baseline,
                [*baseline, added],
                expected_suppliers={model_id: []},
            )
        )

    assert raised.value.code == "candidate_suppliers_changed"
    assert raised.value.status == 409
    assert raised.value.data == {"changed": {model_id: [{"source_id": source.id, "model_id": model_id}]}}
    assert store.config.to_payload() == before
    assert adapter.synced == []


def test_concurrent_same_id_add_keeps_the_route_matched_by_the_first_writer(tmp_path):
    service, store, _adapter = _service(tmp_path)
    model_id = "provider-concurrent-model"
    source = ModelHubSourceConfig(
        id="src_concur001",
        kind="api_key",
        vendor="openai",
        display_name="Concurrent supplier",
        protocol="openai_responses",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(id=model_id, provenance="discovered"),
            ModelHubModelConfig(id="first-writer-target", provenance="manual"),
        ],
        credential_ref="cred_concur001",
    )
    store.config.sources = [source]
    agent = store.config.agents["codex"]
    agent.sources.order = [source.id]
    baseline = service.backend_catalog_models("codex")
    added = {**baseline[0], "id": model_id, "origin": "provider"}
    agent.models.append(ModelHubBackendModelConfig.from_payload(added))
    agent.routes[model_id] = ModelHubRouteConfig(hops=(ModelHubRouteHopConfig(source.id, "first-writer-target"),))

    result = asyncio.run(
        service.set_agent_models(
            "codex",
            baseline,
            [*baseline, added],
            expected_suppliers={model_id: [{"source_id": source.id, "model_id": model_id}]},
        )
    )

    assert [model["id"] for model in result["agent"]["catalog_models"]].count(model_id) == 1
    assert [(hop.source_id, hop.model_id) for hop in store.config.agents["codex"].routes[model_id].hops] == [
        (source.id, "first-writer-target")
    ]


def test_builtin_reconcile_inserts_in_snapshot_order_and_preserves_every_other_row(
    monkeypatch,
    tmp_path,
):
    service, store, _adapter = _service(tmp_path)
    refreshed = []

    async def refresh(backend):
        refreshed.append(backend)

    service.backend_catalog_changed = refresh
    agent = store.config.agents["codex"]
    agent.models = [
        ModelHubBackendModelConfig(id="gpt-alpha", origin="builtin"),
        ModelHubBackendModelConfig(id="provider-row", origin="provider"),
        ModelHubBackendModelConfig(id="models-dev-row", origin="models_dev"),
        ModelHubBackendModelConfig(id="manual-row", origin="manual"),
        ModelHubBackendModelConfig(id="gpt-omega", origin="builtin"),
        ModelHubBackendModelConfig(id="gpt-withdrawn", origin="builtin"),
    ]
    agent.routes = {model.id: ModelHubRouteConfig() for model in agent.models}
    agent.removed_model_ids = ["gpt-hidden"]
    source = ModelHubSourceConfig(
        id="src_builtin001",
        kind="api_key",
        vendor="openai",
        display_name="Built-in supplier",
        protocol="openai_responses",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id="gpt-new", provenance="manual")],
        credential_ref="cred_builtin001",
    )
    store.config.sources = [source]
    agent.sources.order = [source.id]
    snapshot = [
        {"id": "gpt-alpha"},
        {
            "id": "gpt-new",
            "display_name": " GPT New ",
            "reasoning_efforts": [" low ", "   ", "x" * 65, "high"],
        },
        {"id": "gpt-omega"},
        {"id": "gpt-hidden"},
        {"id": "invalid\ud800"},
    ]
    unchanged = {model.id: model.to_payload() for model in agent.models}
    monkeypatch.setattr(
        service,
        "_builtin_snapshots",
        lambda _backends: {"codex": {"complete": True, "models": snapshot}},
    )

    changed = asyncio.run(service.reconcile_builtin_models(("codex",)))

    agent = store.config.agents["codex"]
    assert changed == ["codex"]
    assert [model.id for model in agent.models] == [
        "gpt-alpha",
        "provider-row",
        "models-dev-row",
        "manual-row",
        "gpt-new",
        "gpt-omega",
        "gpt-withdrawn",
    ]
    created = next(model for model in agent.models if model.id == "gpt-new")
    assert created.display_name == "GPT New"
    assert created.reasoning_efforts == ["low", "high"]
    assert "gpt-new" not in agent.routes
    assert service.agent_chain("codex", "gpt-new")["current"] == {"source_id": source.id, "model_id": "gpt-new"}
    assert "gpt-hidden" not in {model.id for model in agent.models}
    assert "invalid\ud800" not in {model.id for model in agent.models}
    assert {model.id: model.to_payload() for model in agent.models if model.id in unchanged} == unchanged
    assert refreshed == ["codex"]


def test_builtin_reconcile_gives_claude_rows_back_the_names_a_native_suffix_replaced(
    monkeypatch,
    tmp_path,
):
    """Earlier releases stored a Claude row's native ` [1M]` suffix as its name.

    Only rows added after an adoption got it, so one model in a picker read
    `claude-sonnet-5-5 [1M]` beside bare ids. A reconcile repairs exactly
    those built-in names and leaves every real name alone.
    """
    service, store, _adapter = _service(tmp_path)
    agent = store.config.agents["claude"]
    agent.models = [
        ModelHubBackendModelConfig(id="claude-opus-5-5", origin="builtin"),
        ModelHubBackendModelConfig(id="claude-sonnet-5-5", origin="builtin", display_name="claude-sonnet-5-5 [1M]"),
        ModelHubBackendModelConfig(id="opus", origin="builtin", display_name="opus [1M]"),
        ModelHubBackendModelConfig(id="claude-haiku-4-5", origin="builtin", display_name="Haiku"),
        ModelHubBackendModelConfig(id="claude-opus-5", origin="manual", display_name="claude-opus-5 [1M]"),
    ]
    agent.routes = {model.id: ModelHubRouteConfig() for model in agent.models}
    monkeypatch.setattr(
        service,
        "_builtin_snapshots",
        lambda _backends: {"claude": {"complete": True, "models": [{"id": model.id} for model in agent.models]}},
    )

    changed = asyncio.run(service.reconcile_builtin_models(("claude",)))

    names = {model.id: model.display_name for model in store.config.agents["claude"].models}
    assert changed == ["claude"]
    assert names == {
        "claude-opus-5-5": None,
        "claude-sonnet-5-5": None,
        "opus": None,
        "claude-haiku-4-5": "Haiku",
        # A name the user gave a row is theirs, whatever it says.
        "claude-opus-5": "claude-opus-5 [1M]",
    }


def test_retired_builtins_leave_the_picker_but_stay_routeable(monkeypatch, tmp_path):
    service, store, _adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_pinned0001",
        kind="api_key",
        vendor="anthropic",
        display_name="Pinned supplier",
        protocol="anthropic",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id="claude-sonnet-4", provenance="manual")],
        credential_ref="cred_pinned0001",
    )
    store.config.sources = [source]
    agent = store.config.agents["claude"]
    agent.sources.order = [source.id]
    pinned_hop = ModelHubRouteHopConfig(source_id=source.id, model_id="claude-sonnet-4")
    agent.models = [
        ModelHubBackendModelConfig(id="claude-opus-5", origin="builtin"),
        ModelHubBackendModelConfig(id="claude-opus-4", origin="builtin"),
        ModelHubBackendModelConfig(id="claude-sonnet-4", origin="builtin"),
        ModelHubBackendModelConfig(id="claude-haiku-4", origin="manual"),
    ]
    agent.routes = {"claude-sonnet-4": ModelHubRouteConfig(hops=(pinned_hop,))}
    monkeypatch.setattr(
        service,
        "_builtin_snapshots",
        lambda _backends: {"claude": {"complete": True, "models": [{"id": "claude-opus-5"}]}},
    )

    asyncio.run(service.reconcile_builtin_models(("claude",)))

    # Every persisted row survives, so session, channel, and Agent pins still route.
    assert [model.id for model in store.config.agents["claude"].models] == [
        "claude-opus-5",
        "claude-opus-4",
        "claude-sonnet-4",
        "claude-haiku-4",
    ]
    # Only the unpinned retired built-in leaves the picker.
    assert [row["id"] for row in service.backend_catalog_models("claude")] == [
        "claude-opus-5",
        "claude-sonnet-4",
        "claude-haiku-4",
    ]


def test_read_agent_sources_reads_recovery_state_on_the_owning_loop(tmp_path):
    """Recovery annotations may wake loop-owned waiters, so a loop caller reads them on that loop."""
    service, store, _adapter = _service(tmp_path)
    store.config.agents["vibey"].models = [ModelHubBackendModelConfig(id="vibey-model", origin="user")]
    annotations = service.recovery.annotations
    threads = []

    def recorded(config):
        threads.append(threading.get_ident())
        return annotations(config)

    service.recovery.annotations = recorded

    async def read():
        return threading.get_ident(), await service.read_agent_sources("vibey")

    loop_thread, payload = asyncio.run(read())

    assert threads == [loop_thread]
    assert payload == service.get_agent_sources("vibey")


def test_compatibility_projections_hide_retired_builtins_unless_requested(tmp_path):
    service, store, _adapter = _service(tmp_path)
    store.config.agents["claude"].models = [
        ModelHubBackendModelConfig(id="claude-opus-5", origin="builtin"),
        ModelHubBackendModelConfig(id="claude-opus-4", origin="builtin"),
        ModelHubBackendModelConfig(id="claude-sonnet-4", origin="builtin"),
    ]
    service._builtin_snapshot_cache["claude"] = [{"id": "claude-opus-5"}]
    store.requested_models["claude"] = "claude-sonnet-4"

    payload = service.get_agent_sources("claude")

    assert payload["builtin_models"] == ["claude-opus-5", "claude-sonnet-4"]
    assert [row["model_id"] for row in payload["model_supply"]] == ["claude-opus-5", "claude-sonnet-4"]
    assert [row["id"] for row in payload["catalog_models"]] == ["claude-opus-5", "claude-sonnet-4"]


def test_a_remote_only_tombstone_hides_an_existing_builtin(monkeypatch, tmp_path):
    from vibe import backend_model_catalog

    service, store, _adapter = _service(tmp_path)
    store.config.agents["claude"].models = [
        ModelHubBackendModelConfig(id="claude-opus-5", origin="builtin"),
        ModelHubBackendModelConfig(id="claude-opus-4-8", origin="builtin"),
    ]
    service._builtin_snapshot_cache["claude"] = [{"id": "claude-opus-5"}]
    monkeypatch.setattr(
        backend_model_catalog,
        "load_cached_remote_catalog",
        lambda **_kwargs: {"backends": {"claude": {"models": [{"id": "claude-opus-4-8", "visibility": "hide"}]}}},
    )

    assert [row["id"] for row in service.backend_catalog_models("claude")] == ["claude-opus-5"]
    assert [model.id for model in store.config.agents["claude"].models] == ["claude-opus-5", "claude-opus-4-8"]


def test_a_native_source_cannot_reoffer_a_hidden_retired_builtin(tmp_path):
    service, store, _adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_native0001",
        kind="api_key",
        vendor="anthropic",
        display_name="Native supplier",
        protocol="anthropic",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(id="claude-opus-4", provenance="manual"),
            ModelHubModelConfig(id="claude-opus-4-8", provenance="manual"),
        ],
        credential_ref="cred_native0001",
    )
    store.config.sources = [source]
    agent = store.config.agents["claude"]
    agent.sources.order = [source.id]
    agent.models = [
        ModelHubBackendModelConfig(id="claude-opus-5", origin="builtin"),
        ModelHubBackendModelConfig(id="claude-opus-4", origin="builtin"),
    ]
    service._builtin_snapshot_cache["claude"] = [{"id": "claude-opus-5"}]

    providers = [row["id"] for row in service.agent_model_candidates("claude")["providers"]]

    assert "claude-opus-4" not in providers
    assert "claude-opus-4-8" in providers


def test_a_native_source_cannot_reoffer_a_removed_retired_builtin(tmp_path):
    service, store, _adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_native0002",
        kind="api_key",
        vendor="anthropic",
        display_name="Native supplier",
        protocol="anthropic",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id="claude-opus-4", provenance="manual")],
        credential_ref="cred_native0002",
    )
    store.config.sources = [source]
    agent = store.config.agents["claude"]
    agent.sources.order = [source.id]
    agent.models = [ModelHubBackendModelConfig(id="claude-opus-5", origin="builtin")]
    agent.removed_model_ids = ["claude-opus-4"]
    service._builtin_snapshot_cache["claude"] = [{"id": "claude-opus-5"}]

    providers = [row["id"] for row in service.agent_model_candidates("claude")["providers"]]

    assert "claude-opus-4" not in providers


def test_a_legacy_only_retired_codex_row_leaves_the_picker(tmp_path):
    service, store, _adapter = _service(tmp_path)
    store.config.agents["codex"].models = [
        ModelHubBackendModelConfig(id="gpt-6-sol", origin="builtin"),
        ModelHubBackendModelConfig(id="gpt-5.1-codex-max", origin="builtin"),
    ]
    service._builtin_snapshot_cache["codex"] = [{"id": "gpt-6-sol"}]

    assert [row["id"] for row in service.backend_catalog_models("codex")] == ["gpt-6-sol"]
    assert [model.id for model in store.config.agents["codex"].models] == ["gpt-6-sol", "gpt-5.1-codex-max"]


def test_picker_reads_schedule_the_remote_catalog_refresh(monkeypatch, tmp_path):
    from vibe import backend_model_catalog

    service, store, _adapter = _service(tmp_path)
    store.config.agents["claude"].models = [
        ModelHubBackendModelConfig(id="claude-opus-5", origin="builtin"),
    ]
    service._builtin_snapshot_cache["claude"] = [{"id": "claude-opus-5"}]
    calls = []

    def cached(*, schedule_refresh=True, **_kwargs):
        calls.append(schedule_refresh)
        return {}

    monkeypatch.setattr(backend_model_catalog, "load_cached_remote_catalog", cached)

    service.get_agent_sources("claude")

    assert calls and all(calls)


def test_a_snapshot_revived_retired_builtin_stays_in_the_picker(monkeypatch, tmp_path):
    service, store, _adapter = _service(tmp_path)
    store.config.agents["claude"].models = [
        ModelHubBackendModelConfig(id="claude-opus-4", origin="builtin", display_name="Opus 4 (kept)"),
    ]
    monkeypatch.setattr(
        service,
        "_builtin_snapshots",
        lambda _backends: {"claude": {"complete": True, "models": [{"id": "claude-opus-4"}]}},
    )

    asyncio.run(service.reconcile_builtin_models(("claude",)))

    rows = service.backend_catalog_models("claude")
    assert [(row["id"], row["display_name"]) for row in rows] == [("claude-opus-4", "Opus 4 (kept)")]


def test_builtin_reconcile_is_blocked_only_by_store_writability(monkeypatch, tmp_path):
    for store_writable in (False, True):
        service, store, _adapter = _service(tmp_path)
        agent = store.config.agents["codex"]
        before = copy.deepcopy(agent.to_payload())
        store.recovery = not store_writable
        saves = []
        original_save = store.save

        def save(config):
            store.ensure_writable()
            saves.append(config.to_payload())
            original_save(config)

        monkeypatch.setattr(store, "save", save)
        monkeypatch.setattr(
            service,
            "_builtin_snapshots",
            lambda _backends: {
                "codex": {
                    "complete": False,
                    "generation": "partial-snapshot",
                    "models": [{"id": "gpt-partial-snapshot"}],
                }
            },
        )

        asyncio.run(service.reconcile_builtin_models(("codex",)))

        current = store.config.agents["codex"]
        assert len(saves) == int(store_writable)
        assert ("gpt-partial-snapshot" in {model.id for model in current.models}) is store_writable
        if not store_writable:
            assert current.to_payload() == before


@pytest.mark.parametrize(
    "producer",
    ("candidates_read", "reconcile_seed", "models_dev_typeahead"),
)
def test_model_producers_emit_admissible_backend_payloads(
    monkeypatch,
    tmp_path,
    producer,
):
    rejected_id = "gpt-metadata-invalid\ud800"
    admitted_id = "gpt-metadata-" + "模型🧪" * 1800
    long_display_name = "Model " + "x" * 80
    if producer == "candidates_read":
        producer_backend = "codex"
        service, store, _adapter = _service(tmp_path)
        source = ModelHubSourceConfig(
            id="src_metadata01",
            kind="api_key",
            vendor="openai",
            display_name="Metadata source",
            protocol="openai_responses",
            supply_channel="hub",
            billing="metered",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[
                ModelHubModelConfig(
                    id=admitted_id,
                    provenance="manual",
                    display_name=long_display_name,
                    reasoning_efforts=[" high "],
                ),
                ModelHubModelConfig(
                    id=rejected_id,
                    provenance="manual",
                    display_name="Rejected candidate",
                ),
            ],
            credential_ref="cred_metadata01",
        )
        store.config.sources = [source]
        store.config.agents["codex"].sources.order = [source.id]
        monkeypatch.setattr(
            service,
            "_builtin_snapshots",
            lambda _backends: {
                "codex": {"generation": "empty-candidate-snapshot", "models": []}
            },
        )
        candidates = service.agent_model_candidates("codex")["providers"]
        assert rejected_id not in {candidate["id"] for candidate in candidates}
        candidate = next(
            candidate
            for candidate in candidates
            if candidate["id"] == admitted_id
        )
        payload = {
            "id": candidate["id"],
            "origin": candidate["origin"],
            "display_name": candidate["display_name"],
            "reasoning_efforts": candidate["reasoning_efforts"],
        }
    elif producer == "reconcile_seed":
        producer_backend = "codex"
        service, store, _adapter = _service(tmp_path)
        monkeypatch.setattr(
            service,
            "_builtin_snapshots",
            lambda _backends: {
                "codex": {
                    "complete": True,
                    "models": [
                        {
                            "id": admitted_id,
                            "display_name": long_display_name,
                            "reasoning_efforts": [" high "],
                        },
                        {"id": rejected_id, "display_name": "Rejected seed"},
                    ],
                }
            },
        )
        asyncio.run(service.reconcile_builtin_models(("codex",)))
        payload = next(
            model.to_payload()
            for model in store.config.agents["codex"].models
            if model.id == admitted_id
        )
        assert rejected_id not in {
            model.id for model in store.config.agents["codex"].models
        }
    else:
        producer_backend = None
        from vibe import models_dev_catalog

        monkeypatch.setattr(
            models_dev_catalog,
            "load_models_dev_catalog",
            lambda: {
                "openai": {
                    "name": "OpenAI",
                    "models": {
                        admitted_id: {
                            "name": long_display_name,
                            "reasoning_options": [
                                {"type": "effort", "values": [" high "]}
                            ],
                        },
                        rejected_id: {"name": "Metadata rejected typeahead"},
                    },
                }
            },
        )
        matches = ModelHubService.models_dev_matches(admitted_id)
        service, _store, _adapter = _service(tmp_path)
        monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
        response = app.test_client().get(
            f"/api/models/catalog/models-dev?query={quote(admitted_id, safe='')}",
            base_url="http://127.0.0.1:15131",
        )
        assert response.status_code == 200
        assert response.get_json()["matches"] == matches
        assert rejected_id not in {match["model_id"] for match in matches}
        match = next(
            match
            for match in matches
            if match["model_id"] == admitted_id
        )
        payload = {
            "id": match["model_id"],
            "origin": "models_dev",
            "models_dev_id": match["models_dev_id"],
            "display_name": match["display_name"],
            "context_window": match["context_window"],
            "max_output_tokens": match["max_output_tokens"],
            "input_modalities": match["input_modalities"],
            "output_modalities": match["output_modalities"],
            "supports_tools": match["supports_tools"],
            "supports_reasoning": match["supports_reasoning"],
            "reasoning_efforts": match["reasoning_efforts"],
        }

    parsed = ModelHubBackendModelConfig.from_payload(payload)
    assert parsed.id == admitted_id
    assert parsed.display_name == long_display_name
    assert (
        admissible_backend_model(
            producer_backend,
            parsed.id,
            {key: value for key, value in payload.items() if key != "id"},
        )
        is not None
    )
    assert parsed == ModelHubBackendModelConfig.from_payload(parsed.to_payload())


def test_models_dev_route_passes_the_nonblocking_refresh_mode(monkeypatch):
    calls = []

    class FakeModelHub:
        def models_dev_matches(self, query, *, refresh_if_stale=False):
            calls.append((query, refresh_if_stale))
            return []

    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: FakeModelHub())

    response = app.test_client().get(
        "/api/models/catalog/models-dev?query=claude&refresh=if-stale",
        base_url="http://127.0.0.1:15131",
    )

    assert response.status_code == 200
    assert response.get_json()["matches"] == []
    assert calls == [("claude", True)]


def test_claude_reconcile_accepts_explicit_non_claude_cli_override(monkeypatch, tmp_path):
    service, store, _adapter = _service(tmp_path)
    monkeypatch.setattr(
        service,
        "_builtin_snapshots",
        lambda _backends: {
            "claude": {
                "complete": True,
                "models": [
                    {"id": "deepseek-v3.2"},
                    {"id": "claude-sonnet-9"},
                ],
            }
        },
    )

    asyncio.run(service.reconcile_builtin_models(("claude",)))

    model_ids = {model.id for model in store.config.agents["claude"].models}
    assert "deepseek-v3.2" in model_ids
    assert "claude-sonnet-9" in model_ids


def test_builtin_reconcile_records_generation_and_applies_a_changed_snapshot(
    monkeypatch,
    tmp_path,
):
    service, store, _adapter = _service(tmp_path)
    existing = store.config.agents["codex"].models[0].id
    snapshot = {
        "codex": {
            "complete": True,
            "generation": "generation-one",
            "models": [{"id": existing}],
        }
    }
    applies = []
    original_apply = service._apply_builtin_reconcile

    def apply(config, snapshots):
        applies.append(tuple(snapshots))
        return original_apply(config, snapshots)

    monkeypatch.setattr(service, "_builtin_snapshots", lambda _backends: snapshot)
    monkeypatch.setattr(service, "_apply_builtin_reconcile", apply)

    assert asyncio.run(service.reconcile_builtin_models(("codex",))) == []
    assert asyncio.run(service.reconcile_builtin_models(("codex",))) == []
    assert applies == [("codex",)]

    snapshot["codex"] = {
        "complete": True,
        "generation": "generation-two",
        "models": [{"id": existing}, {"id": "gpt-controller-refreshed"}],
    }
    before_read = copy.deepcopy(store.config.to_payload())
    payload = service.get_agent_sources("codex")

    assert "gpt-controller-refreshed" not in payload["builtin_models"]
    assert store.config.to_payload() == before_read
    assert applies == [("codex",)]

    asyncio.run(service.reconcile_builtin_models(("codex",)))

    assert "gpt-controller-refreshed" in {
        model.id for model in store.config.agents["codex"].models
    }
    assert applies == [("codex",), ("codex",)]


def test_candidates_read_reconciles_builtins_but_other_reads_do_not(
    monkeypatch,
    tmp_path,
):
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc

    service, store, _adapter = _service(tmp_path)
    existing = store.config.agents["codex"].models[0].id
    snapshot = {
        "codex": {
            "generation": "cli-generation-one",
            "models": [{"id": existing}],
        }
    }
    monkeypatch.setattr(service, "_builtin_snapshots", lambda _backends: snapshot)
    asyncio.run(service.reconcile_builtin_models(("codex",), notify=False))
    snapshot["codex"] = {
        "generation": "cli-generation-two",
        "models": [{"id": existing}, {"id": "gpt-cli-refresh"}],
    }

    asyncio.run(dispatch_model_hub_rpc(service, "list_agents", {}))
    assert "gpt-cli-refresh" not in {
        model.id for model in store.config.agents["codex"].models
    }

    asyncio.run(
        dispatch_model_hub_rpc(
            service,
            "list_agents",
            {"refresh_cli_presence": True},
        )
    )
    assert "gpt-cli-refresh" not in {
        model.id for model in store.config.agents["codex"].models
    }

    asyncio.run(
        dispatch_model_hub_rpc(
            service,
            "agent_model_candidates",
            {"backend": "codex"},
        )
    )
    assert "gpt-cli-refresh" in {
        model.id for model in store.config.agents["codex"].models
    }


def test_builtin_reconcile_loads_legacy_baseline_before_reading_snapshot(
    monkeypatch,
    tmp_path,
):
    service, store, _adapter = _service(tmp_path)
    calls = []
    original_load = store.load

    def load():
        calls.append("load")
        return original_load()

    def snapshots(_backends):
        calls.append("snapshot")
        return {"codex": {"complete": True, "models": []}}

    monkeypatch.setattr(store, "load", load)
    monkeypatch.setattr(service, "_builtin_snapshots", snapshots)

    asyncio.run(service.reconcile_builtin_models(("codex",)))

    assert calls[:2] == ["load", "snapshot"]


def test_builtin_reconcile_retries_failed_runtime_refresh(
    monkeypatch,
    tmp_path,
):
    service, store, _adapter = _service(tmp_path)
    existing = store.config.agents["codex"].models[0].id
    monkeypatch.setattr(
        service,
        "_builtin_snapshots",
        lambda _backends: {
            "codex": {
                "complete": True,
                "generation": "retry-generation",
                "models": [{"id": existing}, {"id": "gpt-refresh-retry"}],
            }
        },
    )
    attempts = []

    async def refresh(backend):
        attempts.append(backend)
        if len(attempts) == 1:
            raise ModelHubError("engine_down", status=503)

    service.backend_catalog_changed = refresh

    with pytest.raises(ModelHubError, match="engine_down"):
        asyncio.run(service.reconcile_builtin_models(("codex",)))

    assert "gpt-refresh-retry" in {
        model.id for model in store.config.agents["codex"].models
    }
    assert asyncio.run(service.reconcile_builtin_models(("codex",))) == []
    assert attempts == ["codex", "codex"]


def test_backend_catalog_mutations_leave_every_unrelated_model_shape_byte_identical(
    tmp_path,
):
    service, store, _adapter = _service(tmp_path)
    agent = store.config.agents["codex"]
    seeded = [
        ModelHubBackendModelConfig(id=f"shape-{origin}", origin=origin)
        for origin in ("builtin", "provider", "models_dev", "manual")
    ]
    agent.models = seeded
    agent.routes = {model.id: ModelHubRouteConfig() for model in seeded}

    def untouched_state():
        return json.dumps(
            {
                "models": [
                    model.to_payload() for model in store.config.agents["codex"].models if model.id.startswith("shape-")
                ],
                "routes": store.config.agents["codex"].to_payload()["routes"],
                "sources": [source.to_payload() for source in store.config.sources],
                "source_order": store.config.agents["codex"].sources.to_payload(),
                "other_agents": {
                    backend: candidate.to_payload()
                    for backend, candidate in store.config.agents.items()
                    if backend != "codex"
                },
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()

    expected_untouched = untouched_state()
    baseline = service.backend_catalog_models("codex")
    added = {**baseline[-1], "id": "mutation-row", "origin": "manual"}
    created = asyncio.run(service.set_agent_models("codex", baseline, [*baseline, added]))
    assert untouched_state() == expected_untouched

    edited = copy.deepcopy(created["agent"]["catalog_models"])
    next(model for model in edited if model["id"] == "mutation-row")["display_name"] = "Edited"
    updated = asyncio.run(
        service.set_agent_models(
            "codex",
            created["agent"]["catalog_models"],
            edited,
        )
    )
    assert untouched_state() == expected_untouched

    removed = [model for model in updated["agent"]["catalog_models"] if model["id"] != "mutation-row"]
    asyncio.run(
        service.set_agent_models(
            "codex",
            updated["agent"]["catalog_models"],
            removed,
        )
    )
    assert untouched_state() == expected_untouched


def test_backend_catalog_guarded_removal_excludes_removed_model_and_accepts_echo(
    monkeypatch,
    tmp_path,
):
    service, store, _adapter = _service(tmp_path)
    backend = "codex"
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == backend)
    model_id = baseline[0]["id"]
    source = ModelHubSourceConfig(
        id="src_catalog01",
        kind="api_key",
        vendor="openai",
        display_name="Catalog source",
        protocol="openai_responses",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id="upstream-model", provenance="discovered")],
        credential_ref="cred_catalog01",
    )
    store.config.sources = [source]
    store.config.agents[backend].sources.order = [source.id]
    store.config.agents[backend].routes[model_id] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(source.id, "upstream-model"),)
    )
    before_sources = copy.deepcopy(store.config.to_payload()["sources"])
    before_other_agents = {
        name: copy.deepcopy(agent.to_payload()) for name, agent in store.config.agents.items() if name != backend
    }
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: _as_ui_client(service))
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    headers = csrf_headers(client, base_url)
    endpoint = f"/api/models/agents/{backend}/models"
    request_body = {
        "baseline": baseline,
        "models": baseline[1:],
    }

    refused = client.put(
        endpoint,
        json=request_body,
        headers=headers,
        base_url=base_url,
    )

    assert refused.status_code == 409
    refusal = refused.get_json()
    assert refusal["error"] == "backend_model_in_route"
    assert refusal["would_remove_hops"] == [
        {
            "backend": backend,
            "menu_model": model_id,
            "source_id": source.id,
            "model_id": "upstream-model",
            "position": 1,
        }
    ]
    assert refusal["would_interrupt"] == []
    _assert_valid("guard-refusal.schema.json", refusal)
    assert store.config.agents[backend].models[0].id == model_id

    committed = client.put(
        endpoint,
        json={
            **request_body,
            "force": True,
            "would_remove_hops": refusal["would_remove_hops"],
            "would_interrupt": refusal["would_interrupt"],
        },
        headers=headers,
        base_url=base_url,
    )

    assert committed.status_code == 200
    result = committed.get_json()
    Draft7Validator(
        {"$ref": "model-hub/api-response.schema.json#/definitions/AgentModelsResponse"},
        registry=_api_response_registry(),
        format_checker=FormatChecker(),
    ).validate(result)
    assert result["removed_hops"] == refusal["would_remove_hops"]
    assert result["interrupted"] == []
    assert model_id not in store.config.agents[backend].routes
    assert model_id in store.config.agents[backend].removed_model_ids
    assert store.config.to_payload()["sources"] == before_sources
    assert {
        name: agent.to_payload() for name, agent in store.config.agents.items() if name != backend
    } == before_other_agents


@pytest.mark.parametrize(
    ("backend", "agent_model", "supplied", "mode"),
    (
        ("claude", None, False, "hub"),
        ("codex", None, False, "hub"),
        ("opencode", "openai/gpt-5.6-sol", False, "hub"),
        ("opencode", "openai/gpt-5.6-sol", True, "hub"),
        ("codex", None, False, "direct"),
    ),
)
def test_mh_unlisted_002_model_list_save_names_the_agents_a_removed_row_stops(
    monkeypatch,
    tmp_path,
    backend,
    agent_model,
    supplied,
    mode,
):
    """MH-UNLISTED-002: removing a row an enabled Agent selects names that Agent
    under the removed menu id, whatever the row's supply was before the save."""

    service, store, _adapter = _service(tmp_path)
    agent = store.config.agents[backend]
    agent.mode = mode
    if backend == "opencode":
        agent.models = [
            ModelHubBackendModelConfig(id=model_id, native_protocol="openai_responses")
            for model_id in ("gpt-5.6-sol", "gpt-kept")
        ]
        agent.menu.checked = ["gpt-5.6-sol", "gpt-kept"]
    model_id = agent.models[0].id
    if supplied:
        store.config.sources = [
            ModelHubSourceConfig(
                id="src_unlisted02",
                kind="api_key",
                vendor="openai",
                display_name="Unlisted source",
                protocol="openai_responses",
                supply_channel="hub",
                billing="metered",
                state=ModelHubSourceStateConfig(status="standby"),
                models=[ModelHubModelConfig(id=model_id, provenance="discovered")],
                credential_ref="cred_unlisted02",
            )
        ]
        agent.sources.order = ["src_unlisted02"]
    service.named_agents_override = lambda name: (
        [("写作助手", agent_model or model_id), ("pm", agent_model or model_id), ("other", "gpt-kept")]
        if name == backend
        else []
    )
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: _as_ui_client(service))
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    headers = csrf_headers(client, base_url)
    endpoint = f"/api/models/agents/{backend}/models"
    baseline = next(item["catalog_models"] for item in service.list_agents() if item["backend"] == backend)
    request_body = {
        "baseline": baseline,
        "models": [row for row in baseline if row["id"] != model_id],
    }

    response = client.put(endpoint, json=request_body, headers=headers, base_url=base_url)

    if mode == "direct":
        assert response.status_code == 200
        assert model_id not in {model.id for model in store.config.agents[backend].models}
        return
    assert response.status_code == 409
    refusal = response.get_json()
    _assert_valid("guard-refusal.schema.json", refusal)
    assert refusal["error"] == "backend_model_in_route"
    assert refusal["would_interrupt"] == [
        {"backend": backend, "model_id": model_id, "agents": ["pm", "写作助手"]}
    ]
    assert [hop["menu_model"] for hop in refusal["would_remove_hops"]] == (
        [model_id] if supplied else []
    )
    assert model_id in {model.id for model in store.config.agents[backend].models}

    committed = client.put(
        endpoint,
        json={
            **request_body,
            "force": True,
            "would_remove_hops": refusal["would_remove_hops"],
            "would_interrupt": refusal["would_interrupt"],
        },
        headers=headers,
        base_url=base_url,
    )

    assert committed.status_code == 200
    result = committed.get_json()
    Draft7Validator(
        {"$ref": "model-hub/api-response.schema.json#/definitions/AgentModelsResponse"},
        registry=_api_response_registry(),
        format_checker=FormatChecker(),
    ).validate(result)
    # The success reports the Agents it stopped even when no route went with them.
    assert result["removed_hops"] == refusal["would_remove_hops"]
    assert result["interrupted"] == refusal["would_interrupt"]
    assert model_id not in {model.id for model in store.config.agents[backend].models}


@pytest.mark.parametrize("fallback", ("kept", "added_in_same_save"))
@pytest.mark.parametrize(
    ("fallback_supplied", "expected_gaps"),
    (
        (True, []),
        (False, [{"backend": "opencode", "model_id": "kimi-k2", "agents": ["writer"]}]),
    ),
)
def test_mh_unlisted_002_opencode_fallback_row_keeps_an_agent_running(
    monkeypatch,
    tmp_path,
    fallback,
    fallback_supplied,
    expected_gaps,
):
    """MH-UNLISTED-002: an OpenCode selection that names a row of the saved
    catalog, kept or added by the same save, is stopped only when that row
    cannot run, and is then named under the row it now runs on. The plan is
    computed from the complete staged catalog, so the exact echo of the same
    request commits it."""

    service, store, _adapter = _service(tmp_path)
    agent = store.config.agents["opencode"]
    kept_ids = ("moonshotai/kimi-k2", "kimi-k2") if fallback == "kept" else ("moonshotai/kimi-k2",)
    agent.models = [
        ModelHubBackendModelConfig(id=model_id, native_protocol="openai_responses")
        for model_id in kept_ids
    ]
    agent.menu.checked = list(kept_ids)
    if fallback_supplied:
        store.config.sources = [
            ModelHubSourceConfig(
                id="src_fallback01",
                kind="api_key",
                vendor="openai",
                display_name="Fallback source",
                protocol="openai_responses",
                supply_channel="hub",
                billing="metered",
                state=ModelHubSourceStateConfig(status="standby"),
                models=[ModelHubModelConfig(id="kimi-k2", provenance="discovered")],
                credential_ref="cred_fallback01",
            )
        ]
        agent.sources.order = ["src_fallback01"]
    service.named_agents_override = lambda name: (
        [("writer", "moonshotai/kimi-k2")] if name == "opencode" else []
    )
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: _as_ui_client(service))
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    headers = csrf_headers(client, base_url)
    baseline = next(item["catalog_models"] for item in service.list_agents() if item["backend"] == "opencode")
    desired = [row for row in baseline if row["id"] != "moonshotai/kimi-k2"]
    if fallback == "added_in_same_save":
        desired.append({**baseline[0], "id": "kimi-k2", "origin": "manual"})
    request_body = {"baseline": baseline, "models": desired}
    endpoint = "/api/models/agents/opencode/models"

    response = client.put(endpoint, json=request_body, headers=headers, base_url=base_url)

    # The removed unlisted row has no automatic hop; a supplied fallback needs
    # no confirmation. Only a real interruption still asks for consent.
    if fallback_supplied:
        assert response.status_code == 200
        assert "removed_hops" not in response.get_json()
        assert "interrupted" not in response.get_json()
        assert [model.id for model in store.config.agents["opencode"].models] == ["kimi-k2"]
        return
    assert response.status_code == 409
    refusal = response.get_json()
    _assert_valid("guard-refusal.schema.json", refusal)
    assert refusal["would_interrupt"] == expected_gaps
    assert refusal["would_remove_hops"] == []

    committed = client.put(
        endpoint,
        json={
            **request_body,
            "force": True,
            "would_remove_hops": refusal["would_remove_hops"],
            "would_interrupt": refusal["would_interrupt"],
        },
        headers=headers,
        base_url=base_url,
    )

    assert committed.status_code == 200
    assert committed.get_json()["interrupted"] == expected_gaps
    assert [model.id for model in store.config.agents["opencode"].models] == ["kimi-k2"]


def test_backend_catalog_removes_model_with_empty_route(tmp_path):
    service, store, _adapter = _service(tmp_path)
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "codex")
    removed_id = baseline[0]["id"]

    response = asyncio.run(service.set_agent_models("codex", baseline, baseline[1:]))

    assert removed_id not in {model["id"] for model in response["agent"]["catalog_models"]}
    assert removed_id not in store.config.agents["codex"].routes
    assert removed_id in store.config.agents["codex"].removed_model_ids


def test_backend_catalog_preserves_requested_insertion_position_for_a_new_model(tmp_path):
    service, _store, _adapter = _service(tmp_path)
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "codex")
    added = {
        "id": "inserted-model",
        "display_name": None,
        "origin": "manual",
        "models_dev_id": None,
        "context_window": None,
        "max_output_tokens": None,
        "input_modalities": [],
        "output_modalities": [],
        "supports_tools": None,
        "supports_reasoning": None,
        "reasoning_efforts": [],
        "locked": False,
        "routeable": True,
    }

    response = asyncio.run(
        service.set_agent_models(
            "codex",
            baseline,
            [added, *baseline],
        )
    )

    assert [model["id"] for model in response["agent"]["catalog_models"]][: len(baseline) + 1] == [
        "inserted-model",
        *(model["id"] for model in baseline),
    ]


@pytest.mark.parametrize("backend", MODEL_HUB_BACKENDS)
def test_backend_catalog_allows_editing_a_persisted_legacy_long_id(tmp_path, backend):
    service, store, _adapter = _service(tmp_path)
    legacy_id = "legacy-" + "模型🧪/e\u0301" * 3000
    agent = store.config.agents[backend]
    agent.models.append(ModelHubBackendModelConfig(
        id=legacy_id, origin="manual",
        native_protocol="anthropic" if backend == "opencode" else None,
    ))
    agent.routes[legacy_id] = ModelHubRouteConfig()
    if agent.menu is not None:
        agent.menu.checked.append(legacy_id)
    store.config = ModelHubConfig.from_payload(store.config.to_payload())
    baseline = next(
        projected["catalog_models"] for projected in service.list_agents() if projected["backend"] == backend
    )
    desired = copy.deepcopy(baseline)
    next(model for model in desired if model["id"] == legacy_id)["display_name"] = "Persisted legacy model"

    response = asyncio.run(service.set_agent_models(backend, baseline, desired))

    assert (
        next(model for model in response["agent"]["catalog_models"] if model["id"] == legacy_id)["display_name"]
        == "Persisted legacy model"
    )
    _assert_valid("agent-supply.schema.json", response["agent"])
    assert ModelHubConfig.from_payload(store.config.to_payload()).to_payload() == store.config.to_payload()


def test_backend_catalog_allows_a_persisted_legacy_claude_alias_to_round_trip(
    tmp_path,
):
    service, store, _adapter = _service(tmp_path)
    legacy_id = "legacy-opus-alias"
    agent = store.config.agents["claude"]
    agent.models.append(ModelHubBackendModelConfig(id=legacy_id, origin="manual"))
    agent.routes[legacy_id] = ModelHubRouteConfig()
    baseline = next(
        projected["catalog_models"] for projected in service.list_agents() if projected["backend"] == "claude"
    )
    desired = copy.deepcopy(baseline)
    desired[1]["display_name"] = "Unrelated edit"

    response = asyncio.run(service.set_agent_models("claude", baseline, desired))

    assert any(model["id"] == legacy_id for model in response["agent"]["catalog_models"])
    assert response["agent"]["catalog_models"][1]["display_name"] == "Unrelated edit"


@pytest.mark.parametrize("backend", MODEL_HUB_BACKENDS)
def test_backend_catalog_rejects_a_new_unencodable_id(tmp_path, backend):
    service, _store, _adapter = _service(tmp_path)
    baseline = service.backend_catalog_models(backend)
    added = {
        "id": "claude-" + "x" * 17000 + "\ud800",
        "origin": "manual",
        **({"native_protocol": "anthropic"} if backend == "opencode" else {}),
    }

    with pytest.raises(ModelHubError) as raised:
        asyncio.run(service.set_agent_models(backend, baseline, [*baseline, added]))

    assert raised.value.code == "backend_model_id_invalid"


@pytest.mark.parametrize("backend", MODEL_HUB_BACKENDS)
@pytest.mark.parametrize(
    "identifier", ["x" * 257, "模型🧪/e\u0301" * 3000, "x" * 17000],
    ids=("past-former-bound", "long-unicode", "past-lexical-budget"),
)
def test_backend_catalog_accepts_complete_long_ids_and_reloads(tmp_path, backend, identifier):
    service, _store, _adapter = _service(tmp_path)
    baseline = service.backend_catalog_models(backend)
    model_id = "claude-" + identifier
    added = {
        "id": model_id,
        "origin": "manual",
        **({"native_protocol": "anthropic"} if backend == "opencode" else {}),
    }

    response = asyncio.run(service.set_agent_models(backend, baseline, [*baseline, added]))

    assert response["agent"]["catalog_models"][-1]["id"] == model_id
    _assert_valid("agent-supply.schema.json", response["agent"])
    loaded = ModelHubConfig.from_payload(_store.config.to_payload())
    assert loaded.agents[backend].models[-1].id == model_id
    assert loaded.to_payload() == _store.config.to_payload()


def test_backend_catalog_merges_an_unrelated_concurrent_edit(tmp_path):
    service, store, _adapter = _service(tmp_path)
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "codex")
    assert len(baseline) >= 2
    desired = copy.deepcopy(baseline)
    desired[0]["display_name"] = "Caller edit"
    store.config.agents["codex"].models[1].display_name = "Concurrent edit"

    response = asyncio.run(service.set_agent_models("codex", baseline, desired))

    assert response["agent"]["catalog_models"][0]["display_name"] == "Caller edit"
    assert response["agent"]["catalog_models"][1]["display_name"] == "Concurrent edit"


def test_backend_catalog_rejects_a_concurrent_edit_to_the_same_row(tmp_path):
    service, store, _adapter = _service(tmp_path)
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "codex")
    desired = copy.deepcopy(baseline)
    desired[0]["display_name"] = "Caller edit"
    store.config.agents["codex"].models[0].display_name = "Concurrent edit"

    with pytest.raises(ModelHubError) as raised:
        asyncio.run(service.set_agent_models("codex", baseline, desired))

    assert raised.value.code == "backend_model_conflict"
    assert raised.value.status == 409
    assert store.config.agents["codex"].models[0].display_name == "Concurrent edit"


def test_backend_catalog_is_editable_in_direct_mode(tmp_path):
    service, store, _adapter = _service(tmp_path)
    store.config.agents["codex"].mode = "direct"
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "codex")
    desired = copy.deepcopy(baseline)
    desired[0]["display_name"] = "Direct-mode edit"

    response = asyncio.run(service.set_agent_models("codex", baseline, desired))

    assert response["agent"]["mode"] == "direct"
    assert response["agent"]["routes"] is None
    assert response["agent"]["catalog_models"][0]["display_name"] == "Direct-mode edit"


def test_backend_catalog_reports_duplicate_ids(tmp_path):
    service, _store, _adapter = _service(tmp_path)
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "codex")

    with pytest.raises(ModelHubError) as raised:
        asyncio.run(
            service.set_agent_models(
                "codex",
                baseline,
                [*baseline, copy.deepcopy(baseline[0])],
            )
        )

    assert raised.value.code == "backend_model_duplicate"


def test_codex_catalog_treats_default_as_an_ordinary_model_id(tmp_path):
    service, _store, _adapter = _service(tmp_path)
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "codex")
    added = {
        **baseline[0],
        "id": "default",
        "display_name": "Gateway default",
        "origin": "manual",
    }

    created = asyncio.run(service.set_agent_models("codex", baseline, [*baseline, added]))
    desired = copy.deepcopy(created["agent"]["catalog_models"])
    next(model for model in desired if model["id"] == "default")["display_name"] = "Edited default"
    edited = asyncio.run(service.set_agent_models("codex", created["agent"]["catalog_models"], desired))

    assert (
        next(model for model in edited["agent"]["catalog_models"] if model["id"] == "default")["display_name"]
        == "Edited default"
    )


def test_backend_catalog_rejects_client_claimed_builtin_origin(tmp_path):
    service, _store, _adapter = _service(tmp_path)
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "claude")
    forged = {
        **baseline[1],
        "id": "unprefixed-third-party-model",
        "display_name": "Forged built-in",
    }

    with pytest.raises(ModelHubError) as raised:
        asyncio.run(service.set_agent_models("claude", baseline, [*baseline, forged]))

    assert raised.value.code == "backend_model_locked"


@pytest.mark.parametrize(
    ("origin", "replacement"),
    [
        (origin, replacement)
        for origin in ("builtin", "provider", "models_dev", "manual")
        for replacement in ("builtin", "provider", "models_dev", "manual")
        if origin != replacement
    ],
)
def test_backend_catalog_keeps_every_existing_origin_immutable(
    tmp_path,
    origin,
    replacement,
):
    service, store, _adapter = _service(tmp_path)
    model_id = "provenance-model"
    agent = store.config.agents["codex"]
    agent.models.append(ModelHubBackendModelConfig(id=model_id, origin=origin))
    agent.routes[model_id] = ModelHubRouteConfig()
    baseline = next(
        projected["catalog_models"] for projected in service.list_agents() if projected["backend"] == "codex"
    )
    desired = copy.deepcopy(baseline)
    next(model for model in desired if model["id"] == model_id)["origin"] = replacement

    with pytest.raises(ModelHubError) as raised:
        asyncio.run(service.set_agent_models("codex", baseline, desired))

    assert raised.value.code == "backend_model_origin_immutable"
    assert next(model for model in agent.models if model.id == model_id).origin == origin


def test_backend_catalog_rejects_an_origin_forged_into_the_baseline(tmp_path):
    service, store, _adapter = _service(tmp_path)
    model_id = "manual-provenance-model"
    agent = store.config.agents["codex"]
    agent.models.append(ModelHubBackendModelConfig(id=model_id, origin="manual"))
    agent.routes[model_id] = ModelHubRouteConfig()
    observed = next(
        projected["catalog_models"] for projected in service.list_agents() if projected["backend"] == "codex"
    )
    forged_baseline = copy.deepcopy(observed)
    forged_desired = copy.deepcopy(observed)
    for catalog in (forged_baseline, forged_desired):
        next(model for model in catalog if model["id"] == model_id)["origin"] = "models_dev"

    with pytest.raises(ModelHubError) as raised:
        asyncio.run(service.set_agent_models("codex", forged_baseline, forged_desired))

    assert raised.value.code == "backend_model_origin_immutable"
    assert next(model for model in agent.models if model.id == model_id).origin == "manual"


def test_backend_catalog_names_a_re_added_row_by_its_own_refusal(tmp_path):
    """A row removed and added back keeps the origin the server recorded.

    OpenCode publishes no built-in models at all, so the built-in refusal can
    never be the honest answer there. The save is refused for re-deciding an
    existing row's creation path, and has to say that and nothing else.
    """
    service, store, _adapter = _service(tmp_path)
    model_id = "grok-4.6"
    agent = store.config.agents["opencode"]
    agent.models.append(ModelHubBackendModelConfig(
        id=model_id, origin="provider", native_protocol="openai_responses",
    ))
    agent.routes[model_id] = ModelHubRouteConfig()
    if agent.menu is not None:
        agent.menu.checked.append(model_id)
    baseline = next(
        projected["catalog_models"] for projected in service.list_agents() if projected["backend"] == "opencode"
    )
    kept = [copy.deepcopy(model) for model in baseline if model["id"] != model_id]
    re_added = copy.deepcopy(next(model for model in baseline if model["id"] == model_id))
    re_added["origin"] = "models_dev"

    with pytest.raises(ModelHubError) as raised:
        asyncio.run(service.set_agent_models("opencode", baseline, [*kept, re_added]))

    assert raised.value.code == "backend_model_origin_immutable"
    assert next(model for model in agent.models if model.id == model_id).origin == "provider"


def test_backend_catalog_accepts_a_re_added_row_under_its_recorded_origin(tmp_path):
    """The same removal and re-add saves once the origin is the recorded one."""
    service, store, _adapter = _service(tmp_path)
    model_id = "grok-4.6"
    agent = store.config.agents["opencode"]
    agent.models.append(ModelHubBackendModelConfig(
        id=model_id, origin="provider", native_protocol="openai_responses",
    ))
    agent.routes[model_id] = ModelHubRouteConfig()
    if agent.menu is not None:
        agent.menu.checked.append(model_id)
    baseline = next(
        projected["catalog_models"] for projected in service.list_agents() if projected["backend"] == "opencode"
    )
    kept = [copy.deepcopy(model) for model in baseline if model["id"] != model_id]
    re_added = copy.deepcopy(next(model for model in baseline if model["id"] == model_id))
    re_added["display_name"] = "Grok 4.6"

    response = asyncio.run(service.set_agent_models("opencode", baseline, [*kept, re_added]))

    saved = next(model for model in response["agent"]["catalog_models"] if model["id"] == model_id)
    assert saved["origin"] == "provider"
    assert saved["display_name"] == "Grok 4.6"


@pytest.mark.parametrize("model_id", ["opus", "sonnet[1m]"])
def test_backend_catalog_restores_a_removed_claude_builtin_alias(
    tmp_path,
    model_id,
):
    service, store, _adapter = _service(tmp_path)
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "claude")
    without_alias = [model for model in baseline if model["id"] != model_id]
    removed = asyncio.run(service.set_agent_models("claude", baseline, without_alias))
    restored = {
        **next(model for model in baseline if model["id"] == model_id),
        "origin": "manual",
    }

    response = asyncio.run(
        service.set_agent_models(
            "claude",
            removed["agent"]["catalog_models"],
            [*removed["agent"]["catalog_models"], restored],
        )
    )

    assert response["agent"]["catalog_models"][-1] == restored
    assert model_id not in store.config.agents["claude"].removed_model_ids


def test_backend_catalog_saves_an_unknown_unprefixed_claude_id(tmp_path):
    service, _store, _adapter = _service(tmp_path)
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "claude")
    unknown = {
        **baseline[1],
        "id": "grok-4.7",
        "origin": "manual",
    }

    result = asyncio.run(service.set_agent_models("claude", baseline, [*baseline, unknown]))

    assert any(model["id"] == "grok-4.7" for model in result["agent"]["catalog_models"])


def test_backend_catalog_accepts_a_new_unprefixed_claude_id_in_baseline(
    tmp_path,
):
    service, _store, _adapter = _service(tmp_path)
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "claude")
    forged = {
        **baseline[1],
        "id": "deepseek-v4",
        "origin": "manual",
    }

    result = asyncio.run(
        service.set_agent_models(
            "claude",
            baseline,
            [*baseline, forged],
        )
    )

    assert any(model["id"] == "deepseek-v4" for model in result["agent"]["catalog_models"])


def test_backend_catalog_saves_claude_models_without_native_default(tmp_path):
    service, _store, _adapter = _service(tmp_path)
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "claude")

    result = asyncio.run(service.set_agent_models("claude", baseline, baseline))
    assert result["agent"]["catalog_models"] == baseline
    assert all(model["id"] != "default" for model in baseline)


def test_backend_catalog_rejects_claude_native_default_selection(tmp_path):
    service, _store, _adapter = _service(tmp_path)
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "claude")
    desired = copy.deepcopy(baseline)
    desired.append({**desired[0], "id": "default"})

    with pytest.raises(ModelHubError) as raised:
        asyncio.run(service.set_agent_models("claude", baseline, desired))

    assert raised.value.code == "backend_model_id_invalid"


def test_backend_catalog_accepts_a_new_unprefixed_claude_id(tmp_path):
    service, _store, _adapter = _service(tmp_path)
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "claude")
    invalid = {
        **baseline[1],
        "id": "deepseek-v4",
        "origin": "manual",
    }

    result = asyncio.run(service.set_agent_models("claude", baseline, [*baseline, invalid]))

    assert any(model["id"] == "deepseek-v4" for model in result["agent"]["catalog_models"])


def test_agents_endpoint_projects_cli_presence_from_runtime(tmp_path):
    service, _store, _adapter = _service(tmp_path)
    service.cli_present_override = lambda backend: backend in {"claude", "codex"}

    agents = {agent["backend"]: agent for agent in service.list_agents()}

    assert {backend: agent["cli_present"] for backend, agent in agents.items()} == {
        "claude": True,
        "codex": True,
        "opencode": False,
        "vibey": False,
    }


def test_agents_endpoint_projects_backend_enablement(tmp_path):
    # An installed backend switched off in Settings · Backends must read as off,
    # so the Models page stops drawing it as a live route (owner report 11-16).
    service, _store, _adapter = _service(tmp_path)
    service.cli_present_override = lambda backend: backend != "vibey"
    service.backend_enabled_override = lambda backend: backend == "claude"

    agents = {agent["backend"]: agent for agent in service.list_agents()}

    assert {backend: agent["backend_enabled"] for backend, agent in agents.items()} == {
        "claude": True,
        "codex": False,
        "opencode": False,
        "vibey": True,
    }
    for agent in agents.values():
        _assert_valid("agent-supply.schema.json", agent)

    def broken(backend):
        raise RuntimeError("config unavailable")

    service.backend_enabled_override = broken
    agents = service.list_agents()
    assert all(agent["backend_enabled"] is True for agent in agents)


def test_agents_collection_reads_cli_presence_without_running_discovery(tmp_path):
    service, _store, _adapter = _service(tmp_path)
    calls = []
    service.cli_presence_refresh = lambda include_npm_global, backends: calls.append((include_npm_global, backends))
    service.cli_present_override = lambda backend: backend == "codex"

    agents = {agent["backend"]: agent for agent in service.list_agents()}

    assert agents["codex"]["cli_present"] is True
    assert calls == []


def test_agents_endpoint_projects_exact_chain_runnability(tmp_path):
    service, store, _adapter = _service(tmp_path)
    model_id = "claude-opus-4-6"
    source = ModelHubSourceConfig(
        id="src_runnable01",
        kind="api_key",
        vendor="anthropic",
        display_name="Runnable source",
        protocol="anthropic",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id=model_id, provenance="discovered")],
        credential_ref="cred_runnable01",
    )
    store.config.sources.append(source)
    store.config.agents["claude"].routes[model_id] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(source.id, model_id),)
    )

    supplied = {row["model_id"]: row for row in service.get_agent_sources("claude")["model_supply"]}

    assert supplied[model_id] == {
        "model_id": model_id,
        "chain_length": 1,
        "has_runnable_hop": True,
        "route_origin": "manual",
    }
    empty_model = next(model for model, row in supplied.items() if row["chain_length"] == 0)
    assert supplied[empty_model]["has_runnable_hop"] is False

    source.state = ModelHubSourceStateConfig(
        status="needs_action",
        detail_key="models.source.needs_action.oauth_expired",
    )
    blocked = {row["model_id"]: row for row in service.get_agent_sources("claude")["model_supply"]}
    assert blocked[model_id]["chain_length"] == 1
    assert blocked[model_id]["has_runnable_hop"] is False


def test_agent_chains_returns_the_complete_overview_from_one_snapshot(tmp_path):
    service, store, _adapter = _service(tmp_path)
    agent = store.config.agents["claude"]
    routed_extra = "claude-route-only"
    selected_extra = "claude-selected-only"
    agent.routes[routed_extra] = ModelHubRouteConfig(hops=(ModelHubRouteHopConfig("src_snapshot01", "exact"),))
    agent.routes["empty-route-only"] = ModelHubRouteConfig()
    store.requested_models["claude"] = selected_extra
    expected_model_ids = list(
        dict.fromkeys(
            [
                *service.get_agent_sources("claude")["builtin_models"],
                selected_extra,
                routed_extra,
            ]
        )
    )

    load_count = 0
    original_load = store.load

    def counted_load():
        nonlocal load_count
        load_count += 1
        return original_load()

    store.load = counted_load
    chains = service.agent_chains("claude")

    assert load_count == 1
    model_ids = [chain["model_id"] for chain in chains]
    assert model_ids == expected_model_ids
    assert selected_extra in model_ids
    assert routed_extra in model_ids
    assert "empty-route-only" not in model_ids
    assert len(model_ids) == len(set(model_ids))
    for chain in chains:
        _assert_valid("agent-chain.schema.json", chain)


def test_agents_endpoint_cli_presence_probe_errors_fail_closed(tmp_path):
    service, _store, _adapter = _service(tmp_path)

    def broken_probe(_backend):
        raise OSError("probe failed")

    service.cli_present_override = broken_probe
    agents = {agent["backend"]: agent for agent in service.list_agents()}

    assert all(agent["cli_present"] is False for agent in agents.values())


def test_agent_supply_mutation_rpc_refreshes_cli_presence_before_writing(tmp_path):
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc

    service, store, _adapter = _service(tmp_path)
    calls = []
    service.cli_presence_refresh = lambda include_npm_global, backends: calls.append((include_npm_global, backends))
    service.cli_present_override = lambda backend: backend == "claude"

    payload = asyncio.run(
        dispatch_model_hub_rpc(
            service,
            "set_agent_sources",
            {
                "backend": "claude",
                "sources": {
                    "order": list(store.config.agents["claude"].sources.order),
                },
            },
        )
    )

    assert payload["cli_present"] is True
    assert calls == [(True, ("claude",))]


def test_agent_supply_rpc_publishes_explicit_deep_discovery_after_fast_reads(
    tmp_path,
):
    from core.handlers.model_hub import rpc as model_hub_rpc

    service, _store, _adapter = _service(tmp_path)
    calls: list[tuple[bool, tuple[str, ...] | None]] = []
    present = {"codex": False}
    deep_started = threading.Event()
    deep_release = threading.Event()

    def refresh(
        include_npm_global: bool,
        backends: tuple[str, ...] | None,
    ) -> None:
        calls.append((include_npm_global, backends))
        deep_started.set()
        deep_release.wait(timeout=2)
        present["codex"] = True

    service.cli_presence_refresh = refresh
    service.cli_present_override = lambda backend: present.get(backend, False)

    async def exercise() -> tuple[
        list[dict],
        list[dict],
        list[dict],
        list[dict],
    ]:
        first = await asyncio.wait_for(
            model_hub_rpc.dispatch_model_hub_rpc(service, "list_agents", {}),
            timeout=0.5,
        )
        assert calls == []

        refreshed = asyncio.create_task(
            model_hub_rpc.dispatch_model_hub_rpc(
                service,
                "list_agents",
                {"refresh_cli_presence": True},
            )
        )
        assert await asyncio.to_thread(deep_started.wait, 0.5)

        joined = asyncio.create_task(
            model_hub_rpc.dispatch_model_hub_rpc(
                service,
                "list_agents",
                {"refresh_cli_presence": True},
            )
        )
        second = await asyncio.wait_for(
            model_hub_rpc.dispatch_model_hub_rpc(service, "list_agents", {}),
            timeout=0.5,
        )
        deep_release.set()
        return first, second, await refreshed, await joined

    try:
        payloads = asyncio.run(exercise())
    finally:
        deep_release.set()

    first, second, refreshed, joined = payloads
    assert next(agent for agent in first if agent["backend"] == "codex")["cli_present"] is False
    assert next(agent for agent in second if agent["backend"] == "codex")["cli_present"] is False
    assert next(agent for agent in refreshed if agent["backend"] == "codex")["cli_present"] is True
    assert next(agent for agent in joined if agent["backend"] == "codex")["cli_present"] is True
    assert calls == [(True, None)]


def test_targeted_cli_refresh_does_not_wait_for_unrelated_full_inventory(tmp_path):
    from core.handlers.model_hub import rpc as model_hub_rpc

    service, _store, _adapter = _service(tmp_path)
    calls: list[tuple[bool, tuple[str, ...] | None]] = []
    full_started = threading.Event()
    full_release = threading.Event()

    def refresh(
        include_npm_global: bool,
        backends: tuple[str, ...] | None,
    ) -> None:
        calls.append((include_npm_global, backends))
        if backends is None:
            full_started.set()
            full_release.wait(timeout=2)

    service.cli_presence_refresh = refresh

    async def exercise() -> None:
        full = asyncio.create_task(model_hub_rpc._refresh_agent_presence(service))
        assert await asyncio.to_thread(full_started.wait, 0.5)
        await asyncio.wait_for(
            model_hub_rpc._refresh_agent_presence(service, ("opencode",)),
            timeout=0.5,
        )
        full_release.set()
        await full

    try:
        asyncio.run(exercise())
    finally:
        full_release.set()

    assert calls == [(True, None), (True, ("opencode",))]


def test_agent_presence_refresh_crosses_the_controller_rpc_boundary(monkeypatch):
    from vibe import model_hub_client

    calls = []

    def rpc(operation, payload=None):
        calls.append((operation, payload))
        return []

    monkeypatch.setattr(model_hub_client, "_rpc_sync", rpc)

    agents = ModelHubRemoteService().list_agents(refresh_cli_presence=True)

    assert agents == []
    assert calls == [("list_agents", {"refresh_cli_presence": True})]


def test_opencode_public_models_cross_the_controller_rpc_boundary(monkeypatch):
    from vibe import model_hub_client

    calls = []

    def rpc(operation, payload=None):
        calls.append((operation, payload))
        return {
            "current-model": {
                "id": "current-model",
                "native_protocol": "openai_responses",
            }
        }

    monkeypatch.setattr(model_hub_client, "_rpc_sync", rpc)

    models = ModelHubRemoteService().opencode_public_models()

    assert models == {
        "current-model": {
            "id": "current-model",
            "native_protocol": "openai_responses",
        }
    }
    assert calls == [("get_opencode_public_models", None)]


def test_agents_route_requests_deep_presence_only_when_explicit(monkeypatch):
    calls = []

    class AgentService:
        def list_agents(self, *, refresh_cli_presence=False):
            calls.append(refresh_cli_presence)
            return []

    monkeypatch.setattr(ui_server, "_model_hub_service", AgentService)
    client = app.test_client()

    assert client.get("/api/models/agents").status_code == 200
    assert client.get("/api/models/agents?refresh_cli_presence=1").status_code == 200
    assert calls == [False, True]


def test_agent_models_route_returns_only_picker_catalog_fields(monkeypatch):
    class AgentService:
        def get_agent_sources(self, backend):
            return {
                "backend": backend,
                "mode": "hub",
                "catalog_models": [{"id": "catalog-model", "routeable": True}],
                "routes": {"catalog-model": {"hops": [{"source_id": "secret-source"}]}},
                "sources": {"order": ["secret-source"]},
            }

    monkeypatch.setattr(ui_server, "_model_hub_service", AgentService)

    response = app.test_client().get("/api/models/agents/codex/models")

    assert response.status_code == 200
    assert response.get_json() == {
        "ok": True,
        "contract_version": 23,
        "agent": {
            "backend": "codex",
            "mode": "hub",
            "catalog_models": [{"id": "catalog-model", "routeable": True}],
        },
    }


def test_usage_summary_rpc_reads_the_ledger_off_the_controller_loop(tmp_path):
    """Review 4960570946: the read blocks as hard as the write it mirrors.

    Summarising reads the ledger file and the config store, and takes the same
    lock a concurrent `record()` holds across `fsync()`. Awaited on the
    controller loop that is every turn on this machine waiting on one settings
    page, so it belongs in a worker thread exactly as the two writers already do.
    """

    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc

    service, _store, _adapter = _service(tmp_path)
    summarised_on: list[threading.Thread] = []
    real_summary = service.usage_summary

    def observed(**kwargs):
        summarised_on.append(threading.current_thread())
        return real_summary(**kwargs)

    service.usage_summary = observed

    async def exercise() -> tuple[dict, threading.Thread]:
        payload = await dispatch_model_hub_rpc(service, "usage_summary", {"days": 7})
        return payload, threading.current_thread()

    payload, loop_thread = asyncio.run(exercise())

    assert payload["totals"]["requests"] == 0
    assert summarised_on and loop_thread not in summarised_on


def test_usage_summary_rpc_forwards_the_modern_window_without_days(tmp_path):
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc

    service, _store, _adapter = _service(tmp_path)
    observed: list[dict] = []

    def usage_summary(**kwargs):
        observed.append(kwargs)
        return {"window_key": kwargs["window"]}

    service.usage_summary = usage_summary

    async def exercise():
        return await dispatch_model_hub_rpc(service, "usage_summary", {"window": "24h"})

    payload = asyncio.run(exercise())

    assert payload == {"window_key": "24h"}
    assert observed == [{"window": "24h"}]


def test_agents_endpoint_projects_each_enabled_named_agent_live(tmp_path):
    service, store, _adapter = _service(tmp_path)
    store.requested_model = lambda backend: {
        "claude": "claude-sonnet-4-6",
        "codex": "gpt-5.3-codex",
    }.get(backend)
    service.named_agents_override = lambda backend: {
        "claude": [("pm", "claude-sonnet-4-6"), ("reviewer", "claude-opus-4-6")],
        "codex": [("codex", "gpt-5.3-codex")],
        "opencode": [],
        "vibey": [],
    }[backend]
    store.config.agents["claude"].routes["claude-sonnet-4-6"] = ModelHubRouteConfig(
        hops=[
            ModelHubRouteHopConfig(
                source_id="src_missing01",
                model_id="claude-sonnet-4-6",
            )
        ]
    )

    agents = {agent["backend"]: agent for agent in service.list_agents()}

    assert agents["claude"]["named_agents"] == [
        {
            "name": "pm",
            "effective_model_id": "claude-sonnet-4-6",
            "supply_status": "interrupted",
            "route_reason": None,
        },
        {
            "name": "reviewer",
            "effective_model_id": "claude-opus-4-6",
            "supply_status": "interrupted",
            "route_reason": "route_unconfigured",
        },
    ]
    assert agents["codex"]["named_agents"] == [
        {
            "name": "codex",
            "effective_model_id": "gpt-5.3-codex",
            "supply_status": "interrupted",
            "route_reason": "route_unconfigured",
        }
    ]
    assert agents["opencode"]["named_agents"] == []

    store.config.agents["claude"].mode = "direct"
    direct = service.get_agent_sources("claude")
    assert direct["named_agents"][0] == {
        "name": "pm",
        "effective_model_id": "claude-sonnet-4-6",
        "supply_status": None,
        "route_reason": None,
    }


@asynccontextmanager
async def _idle_mode_guard(backends, *, external_processes=True):
    async def verify_idle():
        pass
    yield verify_idle


def test_agent_payload_built_on_the_loop_reads_no_fast_mode_catalog(tmp_path, monkeypatch):
    """A mode switch answers with the Agent payload built on the controller loop; the fast-tier index it
    shows is the one last read, never a file read there (fast_mode.py)."""

    import threading

    from core.handlers.model_hub import service as service_module

    loop_reads = []

    def load():
        loop_reads.append(threading.current_thread() is threading.main_thread())
        return service_module.FastModeCatalog()

    monkeypatch.setattr(service_module, "load_fast_mode_catalog", load)
    service, store, _adapter = _service(tmp_path)
    service.migration_home = tmp_path / "native-home"
    service.migration_guard = _idle_mode_guard
    store.config.agents["claude"].mode = "direct"

    switched = asyncio.run(service.set_agent_mode("claude", "hub"))

    assert switched["mode"] == "hub"
    assert True not in loop_reads
    # A synchronous read, which the read routes serve off the loop, refreshes it.
    service.get_agent_sources("claude")
    assert loop_reads[-1:] == [True]


def test_direct_to_hub_changes_only_mode(tmp_path):
    service, store, _adapter = _service(tmp_path)
    service.migration_home = tmp_path / "native-home"
    service.migration_guard = _idle_mode_guard
    store.config.agents["claude"].mode = "direct"

    switched = asyncio.run(service.set_agent_mode("claude", "hub"))

    assert switched["mode"] == "hub"
    assert store.config.sources == []
    assert store.config.agents["claude"].sources.order == []
    assert store.config.agents["claude"].routes == {}

    repeated = asyncio.run(service.set_agent_mode("claude", "hub"))

    assert repeated["mode"] == "hub"
    assert store.config.sources == []


def test_direct_to_hub_without_recognized_login_changes_only_mode(tmp_path):
    service, store, adapter = _service(tmp_path)
    service.migration_home = tmp_path / "native-home"
    service.migration_guard = _idle_mode_guard
    store.config.agents["claude"].mode = "direct"

    switched = asyncio.run(service.set_agent_mode("claude", "hub"))

    assert switched["mode"] == "hub"
    assert store.config.sources == []
    assert adapter.synced == []


def test_hub_to_direct_fallback_does_not_require_engine_sync(tmp_path):
    service, store, adapter = _service(tmp_path)
    _set_claude_route_fixture(
        store,
        ("src_fallback001",),
        "claude-opus-4-6",
    )
    adapter.fail_sync = True
    service.migration_guard = _idle_mode_guard

    switched = asyncio.run(service.set_agent_mode("claude", "direct"))

    assert switched["mode"] == "direct"
    assert store.config.agents["claude"].mode == "direct"
    assert adapter.synced == []


@pytest.mark.parametrize(("start", "target"), [("direct", "hub"), ("hub", "direct")])
def test_mode_switch_interrupts_nothing_and_keeps_admitted_hub_turns_served(tmp_path, start, target):
    """MH-MIG-011: a mode switch is a launch-input change, not an exclusive cutover.

    It never enters the interrupting migration guard; it commits and lets each
    runtime move at its next turn. A Hub turn admitted before a switch to Direct
    keeps resolving its routes, so it is not failed by a later refusal.
    """
    service, store, _adapter = _service(tmp_path)
    service.migration_home = tmp_path / "native-home"
    store.config.agents["claude"].mode = start
    _set_claude_route_fixture(store, ("src_first0001",), "claude-opus-4-6")
    entered = []
    refreshed = []

    @asynccontextmanager
    async def guard(backends, *, external_processes=True):
        entered.append(backends)
        yield lambda: None

    async def catalog_changed(backend):
        refreshed.append((backend, store.config.agents[backend].mode))

    service.migration_guard = guard
    service.backend_catalog_changed = catalog_changed

    switched = asyncio.run(service.set_agent_mode("claude", target))

    assert switched["mode"] == target
    assert store.config.agents["claude"].mode == target
    assert entered == []
    assert refreshed == [("claude", target)]
    resolution = service._invocation_resolution(store.config, "claude", "claude-opus-4-6")
    assert resolution.requested_model == "claude-opus-4-6"


def test_a_mode_switch_whose_runtime_adoption_failed_is_finished_by_a_retry(tmp_path):
    """MH-MIG-011: a committed switch counts as applied only once the runtime adopted it."""
    service, store, _adapter = _service(tmp_path)
    service.migration_home = tmp_path / "native-home"
    store.config.agents["claude"].mode = "hub"
    attempts = []

    async def catalog_changed(backend):
        attempts.append(backend)
        if len(attempts) == 1:
            raise RuntimeError("runtime refresh failed")

    service.backend_catalog_changed = catalog_changed

    with pytest.raises(ModelHubError):
        asyncio.run(service.set_agent_mode("claude", "direct"))
    assert store.config.agents["claude"].mode == "direct"

    assert asyncio.run(service.set_agent_mode("claude", "direct"))["mode"] == "direct"
    assert attempts == ["claude", "claude"]
    asyncio.run(service.set_agent_mode("claude", "direct"))
    assert attempts == ["claude", "claude"]


async def _confirm_guard(call):
    try:
        return await call({})
    except ModelHubError as refusal:
        if "would_remove_hops" not in (refusal.data or {}):
            raise
        return await call({"force": True, **refusal.data})


def test_public_mutation_surface_has_one_engine_projection_owner(tmp_path):
    methods = {}
    for rel_path, class_name in (
        ("core/handlers/model_hub/service.py", "ModelHubService"),
        ("core/handlers/model_hub/service_hosted_tools.py", "_ModelHubHostedToolsMixin"),
        ("core/handlers/model_hub/service_usage_probe.py", "_ModelHubUsageAndProbeMixin"),
    ):
        class_node = next(
            node
            for node in ast.parse(Path(rel_path).read_text(encoding="utf-8")).body
            if isinstance(node, ast.ClassDef) and node.name == class_name
        )
        for node in class_node.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                methods[node.name] = node

    def called_service_methods(method: ast.AST) -> set[str]:
        calls = set()
        for node in ast.walk(method):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if isinstance(node.func.value, ast.Name) and node.func.value.id == "self":
                calls.add(node.func.attr)
            elif (
                node.func.attr == "save"
                and isinstance(node.func.value, ast.Attribute)
                and isinstance(node.func.value.value, ast.Name)
                and node.func.value.value.id == "self"
                and node.func.value.attr == "store"
            ):
                calls.add("_save_config")
        return calls

    call_graph = {name: called_service_methods(method) for name, method in methods.items()}

    def reachable(start: str) -> set[str]:
        visited: set[str] = set()
        pending = list(call_graph.get(start, ()))
        while pending:
            called = pending.pop()
            if called in visited:
                continue
            visited.add(called)
            pending.extend(call_graph.get(called, ()))
        return visited

    owners = {"_commit_synced", "_save_projection_neutral"}
    public_mutations = {name for name in methods if not name.startswith("_") and "_save_config" in reachable(name)}
    assert public_mutations
    assert all(reachable(name) & owners for name in public_mutations), sorted(
        name for name in public_mutations if not reachable(name) & owners
    )

    for name, method in methods.items():
        if name in owners:
            continue
        parents = {child: parent for parent in ast.walk(method) for child in ast.iter_child_nodes(parent)}
        for node in ast.walk(method):
            if (
                not isinstance(node, ast.Call)
                or not isinstance(node.func, ast.Attribute)
                or not isinstance(node.func.value, ast.Name)
                or node.func.value.id != "self"
                or node.func.attr != "_save_config"
            ):
                continue
            ancestor = parents.get(node)
            while ancestor is not None and not isinstance(ancestor, ast.ExceptHandler):
                ancestor = parents.get(ancestor)
            assert isinstance(ancestor, ast.ExceptHandler), (
                f"{name} bypasses the engine-projection owner outside rollback"
            )

    service, store, adapter = _service(tmp_path)
    model_id = "claude-opus-4-6"
    _set_claude_route_fixture(
        store,
        ("src_first0001", "src_second001"),
        model_id,
    )
    service._engine_synced = True
    previous = store.config
    reordered = service._clone_config(previous)
    route = reordered.agents["claude"].routes[model_id]
    route.hops = tuple(reversed(route.hops))

    asyncio.run(service._commit_synced(previous, reordered))

    assert adapter.synced == []
    assert service._engine_synced is True

    previous = store.config
    changed = service._clone_config(previous)
    changed.sources[0].models.append(ModelHubModelConfig(id="claude-sonnet-4-6", provenance="manual"))

    asyncio.run(service._commit_synced(previous, changed))

    assert len(adapter.synced) == 1
    assert service._engine_synced is True


def _catalog_without(service, model_id):
    baseline = next(agent["catalog_models"] for agent in service.list_agents() if agent["backend"] == "claude")
    return baseline, [model for model in baseline if model["id"] != model_id]


async def _delete_seeded_custom_model(service):
    service.store.config.sources[0].models.append(
        ModelHubModelConfig(id="claude-extra-model", provenance="manual")
    )
    return await service.delete_custom_model("src_first0001", "claude-extra-model")


async def _shorten_chain_past_a_newer_family_member(service):
    # The `opus` alias rows inherit each Source's newest opus, so the dropped
    # Source stops being asked for the chain's model only where it lists a newer one.
    service.store.config.sources[1].models.append(
        ModelHubModelConfig(id="claude-opus-4-8", provenance="discovered")
    )
    return await _confirm_guard(lambda guard: service.set_agent_chain(
        "claude",
        _PROJECTION_MODEL,
        {"hops": [{"source_id": "src_first0001", "model_id": _PROJECTION_MODEL}], **guard},
    ))


async def _reconcile_builtin_supplied_model(service):
    service.store.config.sources[0].models.append(
        ModelHubModelConfig(id="claude-extra-model", provenance="manual")
    )
    catalog = [{"id": model.id} for model in service.store.config.agents["claude"].models]
    service._builtin_snapshots = lambda _backends: {
        "claude": {"complete": True, "models": [*catalog, {"id": "claude-extra-model"}]},
    }
    return await service.reconcile_builtin_models(("claude",))


_PROJECTION_MODEL = "claude-opus-4-6"
_PROJECTION_MUTATIONS = {
    "rename_source": (
        lambda service: service.patch_source("src_first0001", {"display_name": "Renamed"}),
        None,
    ),
    "switch_mode_direct": (
        lambda service: service.set_agent_mode("claude", "direct"),
        None,
    ),
    "reorder_agent_sources": (
        lambda service: service.set_agent_sources("claude", {"order": ["src_second001", "src_first0001"]}),
        None,
    ),
    "reorder_chain": (
        lambda service: service.set_agent_chain(
            "claude",
            _PROJECTION_MODEL,
            {"hops": [
                {"source_id": "src_second001", "model_id": _PROJECTION_MODEL},
                {"source_id": "src_first0001", "model_id": _PROJECTION_MODEL},
            ]},
        ),
        None,
    ),
    "retarget_base_url": (
        lambda service: _confirm_guard(lambda guard: service.patch_source(
            "src_first0001", {"base_url": "https://relay.example/v1", **guard},
        )),
        lambda bindings: bindings["src_first0001"].base_url == "https://relay.example/v1",
    ),
    "delete_source": (
        lambda service: _confirm_guard(lambda guard: service.delete_source(
            "src_second001",
            force=guard.get("force", False),
            confirmed_remove_hops=guard.get("would_remove_hops"),
            confirmed_interruptions=guard.get("would_interrupt"),
        )),
        lambda bindings: set(bindings) == {"src_first0001"},
    ),
    "add_custom_model": (
        lambda service: service.add_custom_model(
            "src_first0001", {"model_id": "claude-extra-model", "reasoning_efforts": []},
        ),
        lambda bindings: "claude-extra-model" in bindings["src_first0001"].model_ids,
    ),
    "delete_custom_model": (
        _delete_seeded_custom_model,
        lambda bindings: bindings["src_first0001"].model_ids == (_PROJECTION_MODEL,),
    ),
    "reconcile_builtin_models": (
        _reconcile_builtin_supplied_model,
        lambda bindings: "claude-extra-model" in bindings["src_first0001"].route_model_ids,
    ),
    "refresh_source": (
        lambda service: service.refresh_source("src_first0001"),
        lambda bindings: bindings["src_first0001"].model_ids == (_PROJECTION_MODEL, "claude-sonnet-4-6"),
    ),
    "set_reasoning_efforts": (
        lambda service: service.update_model_reasoning_efforts(
            "src_first0001", _PROJECTION_MODEL, {"reasoning_efforts": ["low"]},
        ),
        lambda bindings: bindings["src_first0001"].model_reasoning_efforts == ((_PROJECTION_MODEL, ("low",)),),
    ),
    "drop_agent_source": (
        lambda service: _confirm_guard(lambda guard: service.set_agent_sources(
            "claude", {"order": ["src_first0001"], **guard},
        )),
        None,  # The surviving manual hop already registers this exact model.
    ),
    "shorten_chain": (
        _shorten_chain_past_a_newer_family_member,
        lambda bindings: _PROJECTION_MODEL not in bindings["src_second001"].route_model_ids,
    ),
    "remove_catalog_model": (
        lambda service: _confirm_guard(lambda guard: service.set_agent_models(
            "claude",
            *_catalog_without(service, "claude-opus-4-7"),
            force=guard.get("force", False),
            confirmed_remove_hops=guard.get("would_remove_hops"),
            confirmed_interruptions=guard.get("would_interrupt"),
        )),
        None,  # An unlisted automatic row never registered a transport target.
    ),
}


@pytest.mark.parametrize("mutation", _PROJECTION_MUTATIONS)
def test_public_mutations_sync_the_engine_only_when_bindings_change(tmp_path, mutation):
    service, store, adapter = _service(tmp_path)
    # A mode switch retires the runtime under the guard; nothing runs here.
    service.migration_guard = _idle_mode_guard
    _set_claude_route_fixture(store, ("src_first0001", "src_second001"), _PROJECTION_MODEL)
    service._engine_synced = True
    call, synced_projection = _PROJECTION_MUTATIONS[mutation]

    asyncio.run(call(service))

    if synced_projection is None:
        assert adapter.synced == []
    else:
        assert len(adapter.synced) == 1
        assert synced_projection({binding.source_id: binding for binding in adapter.synced[0]})
    assert service._engine_synced is True


def _vendor_route_fixture(store: MemoryStore, model_id: str) -> None:
    """One route over three openai_chat Sources: DeepSeek official, DeepSeek via a relay URL, and custom."""

    _set_claude_route_fixture(store, ("src_official01", "src_relayurl01", "src_custom0001"), model_id)
    for source, (vendor, base_url) in zip(store.config.sources, (
        ("deepseek", None),
        ("deepseek", "https://relay.example/v1"),
        ("custom", "https://api.example.test/v1"),
    )):
        source.vendor, source.protocol, source.base_url = vendor, "openai_chat", base_url


def _cache_models_dev(provider_models: dict) -> None:
    from vibe import models_dev_catalog

    models_dev_catalog._write_cache({
        "url": models_dev_catalog.DEFAULT_MODELS_DEV_URL,
        # A day-old copy is still the copy a sync reads; only its own readers refresh it.
        "fetched_at": 0,
        "catalog": {name: {"models": models} for name, models in provider_models.items()},
    })


def test_engine_sync_marks_models_their_official_upstream_declares_text_only(tmp_path, monkeypatch):
    """MH-MODALITIES-002: only a Source on its vendor's official endpoint is marked, from that vendor's own entry."""

    from vibe import models_dev_catalog

    refreshes = []
    monkeypatch.setattr(models_dev_catalog, "_refresh_in_background", lambda: refreshes.append(True))
    _cache_models_dev({
        "deepseek": {
            _PROJECTION_MODEL: {"modalities": {"input": ["text"]}},
            "vision-model": {"modalities": {"input": ["text", "image"]}},
        },
        # A relay's copy says nothing about DeepSeek's endpoint.
        "relay": {"routed-text-model": {"modalities": {"input": ["text"]}}},
    })
    service, store, adapter = _service(tmp_path)
    _vendor_route_fixture(store, _PROJECTION_MODEL)
    service._engine_synced = True

    asyncio.run(_confirm_guard(lambda guard: service.set_agent_chain(
        "claude",
        _PROJECTION_MODEL,
        {"hops": [
            {"source_id": "src_official01", "model_id": _PROJECTION_MODEL},
            {"source_id": "src_official01", "model_id": "vision-model"},
            {"source_id": "src_official01", "model_id": "routed-text-model"},
            {"source_id": "src_relayurl01", "model_id": _PROJECTION_MODEL},
            {"source_id": "src_custom0001", "model_id": _PROJECTION_MODEL},
        ], **guard},
    )))

    [synced] = adapter.synced
    by_id = {binding.source_id: binding for binding in synced}
    assert {"vision-model", "routed-text-model"} <= set(by_id["src_official01"].route_model_ids)
    assert by_id["src_official01"].text_only_model_ids == (_PROJECTION_MODEL,)
    assert by_id["src_relayurl01"].text_only_model_ids == ()
    assert by_id["src_custom0001"].text_only_model_ids == ()
    assert refreshes == []


def test_engine_sync_survives_a_source_whose_stored_port_cannot_be_read(tmp_path):
    """MH-MODALITIES-002: optional modality metadata never fails a sync, even for a URL an older release stored."""

    service, store, adapter = _service(tmp_path)
    _vendor_route_fixture(store, _PROJECTION_MODEL)
    store.config.sources[1].base_url = "https://api.deepseek.com:bad/v1"
    _cache_models_dev({"deepseek": {_PROJECTION_MODEL: {"modalities": {"input": ["text"]}}}})

    asyncio.run(service.runtime_start())

    by_id = {binding.source_id: binding for binding in adapter.synced[-1]}
    assert by_id["src_official01"].text_only_model_ids == (_PROJECTION_MODEL,)
    assert by_id["src_relayurl01"].text_only_model_ids == ()


def test_runtime_start_recomputes_text_only_marks_from_the_current_catalog_copy(tmp_path):
    """MH-MODALITIES-002: an explicit start renders marks from today's copy, not the copy of the last sync."""

    service, store, adapter = _service(tmp_path)
    _vendor_route_fixture(store, _PROJECTION_MODEL)
    _cache_models_dev({"deepseek": {_PROJECTION_MODEL: {"modalities": {"input": ["text"]}}}})
    asyncio.run(service.runtime_start())
    assert adapter.synced[-1][0].text_only_model_ids == (_PROJECTION_MODEL,)

    # The copy refreshes while the engine keeps its projection; a stop and a
    # start later, the model is known to accept images.
    _cache_models_dev({"deepseek": {_PROJECTION_MODEL: {"modalities": {"input": ["text", "image"]}}}})
    for backend in ("claude", "codex", "opencode"):
        store.config.agents[backend].mode = "direct"
    asyncio.run(service.runtime_stop())
    asyncio.run(service.runtime_start())

    assert len(adapter.synced) == 2
    assert adapter.synced[-1][0].text_only_model_ids == ()
    assert adapter.start_calls == 2


def test_source_adoption_projection_is_sorted_by_backend_and_menu_model(tmp_path):
    service, store, _adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_adopted001",
        kind="api_key",
        vendor="anthropic",
        display_name="Adopted source",
        protocol="anthropic",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id="claude-opus-4-6", provenance="discovered")],
        credential_ref="cred_adopted001",
    )
    store.config.sources = [source]
    store.config.agents["claude"].routes = {
        model_id: ModelHubRouteConfig(hops=(ModelHubRouteHopConfig(source.id, "claude-opus-4-6"),))
        for model_id in ("z-model", "a-model")
    }

    adopted_by = service.list_sources()[0]["adopted_by"]

    assert adopted_by == [
        {"backend": "claude", "menu_model": "a-model"},
        {"backend": "claude", "menu_model": "z-model"},
    ]


def test_source_adoption_projection_ignores_routes_for_direct_backends(tmp_path):
    service, store, _adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_direct_adopted",
        kind="api_key",
        vendor="anthropic",
        display_name="Direct source",
        protocol="anthropic",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id="claude-opus-4-6", provenance="discovered")],
        credential_ref="cred_direct_adopted",
    )
    store.config.sources = [source]
    store.config.agents["claude"].routes = {
        "claude-opus-4-6": ModelHubRouteConfig(hops=(ModelHubRouteHopConfig(source.id, "claude-opus-4-6"),))
    }
    store.config.agents["claude"].mode = "direct"

    assert service.list_sources()[0]["adopted_by"] == []


def test_direct_to_hub_adoption_does_not_leak_partial_state_on_save_failure(tmp_path):
    class FailingStore(MemoryStore):
        def save(self, config):
            raise OSError("persist failed")

    store = FailingStore()
    store.config.agents["claude"].mode = "direct"
    adapter = FakeAdapter()
    service = ModelHubService(
        store=store,
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        native_oauth_adapter=adapter,
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        migration_home=tmp_path / "native-home",
        migration_guard=_idle_mode_guard,
    )

    with pytest.raises(ModelHubError) as failure:
        asyncio.run(service.set_agent_mode("claude", "hub"))

    assert failure.value.code == "mode_switch_blocked"
    assert store.config.agents["claude"].mode == "direct"
    assert store.config.sources == []


def test_reorder_agent_chains_without_order_is_read_only(tmp_path):
    service, store, adapter = _service(tmp_path)
    model_id = "claude-opus-4-6"
    original = _set_claude_route_fixture(
        store,
        ("src_first0001", "src_second001"),
        model_id,
    )
    store.config.agents["claude"].sources.order = [
        "src_second001",
        "src_first0001",
    ]
    service._engine_synced = True

    agent = asyncio.run(service.reorder_agent_chains("claude"))
    reordered = store.config.agents["claude"].routes[model_id].hops

    assert [(hop.source_id, hop.model_id) for hop in reordered] == [
        ("src_first0001", model_id),
        ("src_second001", model_id),
    ]
    assert sorted((hop.source_id, hop.model_id) for hop in reordered) == sorted(
        (hop.source_id, hop.model_id) for hop in original
    )
    assert adapter.synced == []
    assert service._engine_synced is True
    assert agent["routes"][model_id]["hops"] == [
        {"source_id": "src_first0001", "model_id": model_id},
        {"source_id": "src_second001", "model_id": model_id},
    ]


def test_reorder_agent_chains_commits_defaults_without_reordering_manual_route(tmp_path):
    service, store, _ = _service(tmp_path)
    model_id = "claude-opus-4-6"
    _set_claude_route_fixture(
        store,
        ("src_first0001", "src_second001"),
        model_id,
    )

    agent = asyncio.run(
        service.reorder_agent_chains(
            "claude",
            ["src_second001", "src_first0001"],
        )
    )

    assert store.config.agents["claude"].sources.order == [
        "src_second001",
        "src_first0001",
    ]
    assert agent["sources"]["order"] == ["src_second001", "src_first0001"]
    assert [hop["source_id"] for hop in agent["routes"][model_id]["hops"]] == [
        "src_first0001",
        "src_second001",
    ]


def test_new_source_is_appended_to_defaults_only(tmp_path):
    service, store, _ = _service(tmp_path)
    model_id = "claude-opus-4-6"
    _set_claude_route_fixture(store, ("src_listed01", "src_heldout1"), model_id)
    store.config.agents["claude"].sources.order = ["src_listed01"]
    new_source = ModelHubSourceConfig(
        id="src_new0001",
        kind="api_key",
        vendor="anthropic",
        display_name="src_new0001",
        protocol="anthropic",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id=model_id, provenance="discovered")],
        credential_ref="cred_src_new0001",
    )
    config = service._clone_config(store.config)

    service._apply_source_placement(config, new_source)

    agent = config.agents["claude"]
    assert agent.sources.order == ["src_listed01", "src_new0001"]
    assert [hop.source_id for hop in agent.routes[model_id].hops] == [
        "src_listed01",
        "src_heldout1",
    ]


def test_new_source_preserves_explicit_route_order(tmp_path):
    service, store, _ = _service(tmp_path)
    model_id = "claude-opus-4-6"
    _set_claude_route_fixture(store, ("src_explicit01", "src_listed01"), model_id)
    store.config.agents["claude"].sources.order = ["src_listed01"]
    store.config.agents["claude"].routes[model_id] = ModelHubRouteConfig(
        hops=(
            ModelHubRouteHopConfig("src_explicit01", model_id),
            ModelHubRouteHopConfig("src_listed01", model_id),
        )
    )
    new_source = ModelHubSourceConfig(
        id="src_new0001",
        kind="api_key",
        vendor="anthropic",
        display_name="src_new0001",
        protocol="anthropic",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id=model_id, provenance="discovered")],
        credential_ref="cred_src_new0001",
    )
    config = service._clone_config(store.config)

    service._apply_source_placement(config, new_source)

    agent = config.agents["claude"]
    assert agent.sources.order == ["src_listed01", "src_new0001"]
    assert [hop.source_id for hop in agent.routes[model_id].hops] == [
        "src_explicit01",
        "src_listed01",
    ]


def test_reorder_route_accepts_source_order_atomically(monkeypatch, tmp_path):
    service, store, _ = _service(tmp_path)
    model_id = "claude-opus-4-6"
    _set_claude_route_fixture(
        store,
        ("src_first0001", "src_second001"),
        model_id,
    )
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"

    response = client.post(
        "/api/models/agents/claude/chains/reorder",
        json={"order": ["src_second001", "src_first0001"]},
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert response.status_code == 200
    payload = response.get_json()
    _assert_envelope(payload)
    assert payload["agent"]["sources"]["order"] == [
        "src_second001",
        "src_first0001",
    ]
    assert [hop["source_id"] for hop in payload["agent"]["routes"][model_id]["hops"]] == [
        "src_first0001",
        "src_second001",
    ]


def test_reorder_route_rejects_explicit_null_order(monkeypatch, tmp_path):
    service, _, _ = _service(tmp_path)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"

    response = client.post(
        "/api/models/agents/claude/chains/reorder",
        json={"order": None},
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert response.status_code == 400
    payload = response.get_json()
    _assert_envelope(payload, ok=False)
    assert payload["error"] == "invalid_source_order"


@pytest.mark.parametrize(
    ("body", "content_type"),
    [(b"null", "application/json"), (b"null", "text/plain")],
)
def test_reorder_route_rejects_non_object_body(monkeypatch, tmp_path, body, content_type):
    service, _, _ = _service(tmp_path)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    headers = {**csrf_headers(client, base_url), "content-type": content_type}

    response = client.post(
        "/api/models/agents/claude/chains/reorder",
        content=body,
        headers=headers,
        base_url=base_url,
    )

    assert response.status_code == 400
    payload = response.get_json()
    _assert_envelope(payload, ok=False)
    assert payload["error"] == "invalid_source_order"


def test_reorder_route_rejects_malformed_json(monkeypatch, tmp_path):
    service, _, _ = _service(tmp_path)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    headers = {
        **csrf_headers(client, base_url),
        "content-type": "application/json",
    }

    response = client.post(
        "/api/models/agents/claude/chains/reorder",
        content=b'{"order":',
        headers=headers,
        base_url=base_url,
    )

    assert response.status_code == 400
    payload = response.get_json()
    _assert_envelope(payload, ok=False)
    assert payload["error"] == "invalid_source_order"


def test_ui_model_hub_default_is_controller_rpc_client(monkeypatch):
    monkeypatch.setattr(ui_server, "_MODEL_HUB_SERVICE", None)

    service = ui_server._model_hub_service()

    assert isinstance(service, ModelHubRemoteService)
    assert not hasattr(service, "adapter")


def test_opencode_options_route_delegates_snapshot_loading(monkeypatch):
    from vibe import api

    calls = []

    async def options(cwd):
        calls.append(cwd)
        return {"ok": True, "data": {"models": {}}}

    monkeypatch.setattr(api, "opencode_options_async", options)

    with app.test_request_context(
        "/api/opencode/options",
        method="POST",
        json={"cwd": "/tmp/workspace"},
    ):
        response = asyncio.run(ui_server.opencode_options())

    assert response.status_code == 200
    assert calls == ["/tmp/workspace"]


def test_ui_model_hub_rpc_preserves_controller_error_contract():
    import httpx

    response = httpx.Response(
        409,
        json={
            "ok": False,
            "error": "mode_switch_blocked",
            "detail": "modelHub.errors.mode_switch_blocked",
        },
    )

    with pytest.raises(ModelHubError) as exc_info:
        _decode(response)

    assert exc_info.value.code == "mode_switch_blocked"
    assert exc_info.value.status == 409
    assert exc_info.value.detail == "modelHub.errors.mode_switch_blocked"


def test_ui_model_hub_rpc_preserves_structured_guard_data():
    import httpx

    would_interrupt = [
        {
            "backend": "claude",
            "model_id": "claude-opus-4-6",
            "agents": ["pm"],
        }
    ]
    response = httpx.Response(
        409,
        json={
            "ok": False,
            "error": "source_last_supplier",
            "detail": "modelHub.errors.source_last_supplier",
            "would_interrupt": would_interrupt,
        },
    )

    with pytest.raises(ModelHubError) as exc_info:
        _decode(response)

    assert exc_info.value.data == {"would_interrupt": would_interrupt}


@pytest.mark.parametrize(
    ("method", "path"),
    [
        (
            entry["method"],
            entry.get("exercises", [entry.get("exercise")])[0]["path"],
        )
        for entry in API_RESPONSE_ROUTES
        if entry["path"] != "/api/models/bots"  # Roster stays readable; see test_model_hub_bot_supply.
    ],
)
def test_disabled_model_hub_rest_surface_returns_feature_disabled_without_runtime_work(
    monkeypatch,
    method,
    path,
):
    from vibe.model_hub_runtime.installer import EngineRuntimeManager
    from vibe.model_hub_runtime.supervisor import EngineSupervisor

    remote_service_calls = []
    installer_calls = []
    supervisor_calls = []

    def unexpected_remote_access_read():
        raise AssertionError("disabled Model Hub must short-circuit before remote access config")

    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "0")
    monkeypatch.setattr(ui_server, "_load_remote_access_config", unexpected_remote_access_read)
    monkeypatch.setattr(
        "vibe.model_hub_client.ModelHubRemoteService",
        lambda: remote_service_calls.append(True),
    )
    monkeypatch.setattr(
        EngineRuntimeManager,
        "ensure",
        lambda *_args, **_kwargs: installer_calls.append(True),
    )
    monkeypatch.setattr(
        EngineSupervisor,
        "ensure_running",
        lambda *_args, **_kwargs: supervisor_calls.append(True),
    )
    client = app.test_client()

    response = getattr(client, method.lower())(path, json={})

    assert response.status_code == 404
    assert response.get_json() == {
        "ok": False,
        "contract_version": CONTRACT_VERSION,
        "error": "feature_disabled",
    }
    assert remote_service_calls == []
    assert installer_calls == []
    assert supervisor_calls == []


@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize(("env_value", "expected"), [(None, True), ("0", False), ("1", True)])
def test_config_capability_exactly_projects_backend_model_hub_gate(monkeypatch, tmp_path, method, env_value, expected):
    from config.v2_config import is_model_hub_enabled

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    if env_value is None:
        monkeypatch.delenv("VIBE_MODEL_HUB_ENABLED", raising=False)
    else:
        monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", env_value)

    client = app.test_client()
    response = (
        client.get("/api/config")
        if method == "get"
        else client.post("/api/config", json={}, headers=csrf_headers(client))
    )

    assert response.status_code == 200
    enabled = response.get_json()["capabilities"]["model_hub"]["enabled"]
    assert enabled is expected
    assert enabled is is_model_hub_enabled()


def test_final_model_hub_route_surface_has_observe_refresh_and_no_saved_test_route():
    routes = {route.path: set(route.methods or ()) for route in app.routes if route.path.startswith("/api/models/")}

    assert "POST" in routes["/api/models/sources/observe"]
    assert "POST" in routes["/api/models/sources/{source_id}/refresh"]
    assert all(not path.endswith("/test") for path in routes)
    assert all("/mappings" not in path for path in routes)


def test_models_live_api_calls_only_registered_server_routes():
    source = Path("ui/src/components/settings/models/modelsApi.ts").read_text(encoding="utf-8")
    live_api = source.split("export const modelsApi: ModelsApi = {", 1)[1]
    # The page's own routes, plus a Direct menu's (Settings · Models reads and edits it through this client).
    path_pattern = re.compile(
        r"'(?P<single>/api/(?:models|backend)/[^']*)'|`(?P<template>/api/(?:models|backend)/[^`]*)`"
    )

    path_matches = list(path_pattern.finditer(live_api))
    assert len(path_matches) == len(re.findall(r"\bcall(?:<|\()", live_api))

    client_routes = set()
    for match in path_matches:
        raw_path = match.group("single") or match.group("template")
        path = re.sub(r"\$\{[^}]*\?[^}]+\}", "", raw_path)
        path = path.split("?", 1)[0]
        path = re.sub(r"\$\{[^}]+\}", "{param}", path)
        next_entry = re.search(
            r"^  [A-Za-z][A-Za-z0-9]*:",
            live_api[match.end() :],
            re.MULTILINE,
        )
        entry_tail = live_api[match.end() : match.end() + next_entry.start()] if next_entry else live_api[match.end() :]
        method_match = re.search(r"jsonInit\('(POST|PUT|PATCH|DELETE)'", entry_tail)
        client_routes.add((method_match.group(1) if method_match else "GET", path))

    server_routes = {
        (
            method,
            re.sub(r"\{[^}]+\}", "{param}", route.path),
        )
        for route in app.routes
        if route.path.startswith(("/api/models/", "/api/backend/"))
        for method in (route.methods or ())
    }

    assert client_routes
    assert ("POST", "/api/models/hosted-tools/web_search/services/{param}/retry") in client_routes
    assert ("PUT", "/api/backend/{param}/models/visibility") in client_routes
    assert client_routes <= server_routes


def test_unsaved_observation_route_returns_valid_result_and_revokes_transient_ref(
    monkeypatch,
    tmp_path,
):
    service, store, adapter = _service(tmp_path)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"

    response = client.post(
        "/api/models/sources/observe",
        json={
            "vendor": "anthropic",
            "key": "sk-test-observation-only",
        },
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert response.status_code == 200
    body = response.get_json()
    _assert_envelope(body)
    _assert_valid("observation-result.schema.json", body["observation"])
    assert body["observation"]["protocol"] == MODEL_PROTOCOLS[0]
    assert store.config.sources == []
    assert adapter.revoked == ["cred_test001"]
    assert "credential_ref" not in json.dumps(body)


def test_unsaved_observation_route_restricts_a_manual_protocol_to_one_probe(
    monkeypatch,
    tmp_path,
):
    service, store, adapter = _service(tmp_path)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"

    response = client.post(
        "/api/models/sources/observe",
        json={
            "vendor": "custom",
            "base_url": "https://relay.example/v1",
            "key": "sk-test-observation-manual",
            "protocol": "openai_responses",
        },
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert response.status_code == 200
    assert response.get_json()["observation"]["protocol"] == "openai_responses"
    assert adapter.observed_protocol_orders == [("openai_responses",)]
    assert store.config.sources == []
    assert adapter.revoked == ["cred_test001"]


def test_unsaved_observation_route_defaults_a_catalog_vendor_to_its_pinned_protocol(
    monkeypatch,
    tmp_path,
):
    service, store, adapter = _service(tmp_path)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"

    response = client.post(
        "/api/models/sources/observe",
        json={
            "vendor": "deepseek",
            "key": "sk-test-observation-catalog",
        },
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert response.status_code == 200
    assert response.get_json()["observation"]["protocol"] == "openai_chat"
    assert adapter.observed_protocol_orders == [("openai_chat",)]
    assert store.config.sources == []
    assert adapter.revoked == ["cred_test001"]


def test_unsaved_observation_route_rejects_wrong_protocol_for_a_catalog_vendor(
    monkeypatch,
    tmp_path,
):
    service, _, adapter = _service(tmp_path)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"

    response = client.post(
        "/api/models/sources/observe",
        json={
            "vendor": "deepseek",
            "key": "sk-test-observation-wrong-protocol",
            "protocol": "anthropic",
        },
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "discovery_failed"
    assert adapter.secret_lengths == []
    assert adapter.observed_protocol_orders == []
    assert adapter.revoked == []


def test_unsaved_observation_route_rejects_omitted_protocol_for_an_uncataloged_vendor(
    monkeypatch,
    tmp_path,
):
    service, _, adapter = _service(tmp_path)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"

    response = client.post(
        "/api/models/sources/observe",
        json={
            "vendor": "deepsek",
            "base_url": "https://relay.example/v1",
            "key": "sk-test-observation-unknown-vendor",
        },
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "discovery_failed"
    assert adapter.secret_lengths == []
    assert adapter.observed_protocol_orders == []
    assert adapter.revoked == []


def test_create_source_defaults_a_search_catalog_vendor_to_search_protocol(tmp_path):
    service, store, adapter = _service(tmp_path)

    created = asyncio.run(
        _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": "tavily",
                "key": "tvly-test-create-pinned",
            },
        )
    )

    assert created["protocol"] == "search"
    assert created["models"] == []
    assert created["base_url"] is None
    assert store.config.sources[0].protocol == "search"
    assert adapter.observed_protocol_orders == []


def test_create_source_defaults_a_catalog_vendor_to_its_pinned_protocol(tmp_path):
    service, store, adapter = _service(tmp_path)

    created = asyncio.run(
        _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": "deepseek",
                "key": "sk-test-create-catalog",
            },
        )
    )

    assert created["protocol"] == "openai_chat"
    assert created["base_url"] is None
    assert adapter.observed_protocol_orders == [("openai_chat",)]
    assert store.config.sources[0].protocol == "openai_chat"
    assert store.config.sources[0].base_url is None
    assert store.config.sources[0].verification_pending is None
    assert adapter.revoked == ["cred_test001"]


@pytest.mark.parametrize(
    ("vendor", "expected_display_name", "expected_protocol"),
    CATALOG_API_KEY_SOURCE_CASES,
)
def test_create_source_defaults_catalog_display_names_for_all_shipped_api_key_vendors(
    tmp_path,
    vendor: str,
    expected_display_name: str,
    expected_protocol: str,
):
    service, store, adapter = _service(tmp_path)

    created = asyncio.run(
        _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": vendor,
                "key": f"sk-test-create-{vendor}",
                **({"protocol": "search"} if expected_protocol == "search" else {}),
            },
        )
    )

    assert created["display_name"] == expected_display_name
    assert created["protocol"] == expected_protocol
    assert created["base_url"] is None
    assert store.config.sources[0].display_name == expected_display_name
    assert store.config.sources[0].protocol == expected_protocol
    assert store.config.sources[0].base_url is None
    assert adapter.observed_protocol_orders == ([] if expected_protocol == "search" else [(expected_protocol,)])
    assert adapter.revoked == ([] if expected_protocol == "search" else ["cred_test001"])




def test_search_source_create_journals_cleanup_when_revocation_fails(tmp_path):
    service, store, adapter = _service(tmp_path)
    adapter.search_check_outcome = "invalid"

    async def fail_revocation(_credential_ref):
        raise OSError("credential store temporarily unavailable")

    adapter.revoke_api_key_credential = fail_revocation

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            service.create_source(
                {
                    "kind": "api_key",
                    "vendor": "tavily",
                    "protocol": "search",
                    "key": "tvly-test-journal",
                }
            )
        )

    assert exc_info.value.detail == "modelHub.errors.authentication_failed"
    assert store.config.sources == []
    entries = service.revocations._read()
    assert len(entries) == 1
    assert entries[0].credential_ref == "cred_test001"
    assert entries[0].operation == "revoke_search_credential"

def test_search_source_delete_keeps_journal_when_revocation_fails(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = asyncio.run(
        _create_source(
            service,
            {"kind": "api_key", "vendor": "tavily", "protocol": "search", "key": "tvly-delete"},
        )
    )

    async def fail_revocation(_credential_ref):
        raise OSError("credential directory fsync failed")

    adapter.revoke_api_key_credential = fail_revocation

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.delete_source(source["id"]))

    assert exc_info.value.code == "engine_down"
    assert store.config.sources == []
    pending = service.revocations.list()
    assert [(entry.source_id, entry.credential_ref, entry.operation) for entry in pending] == [
        (source["id"], source["credential_ref"], "revoke_search_credential"),
    ]
    before = adapter.credential_count
    with pytest.raises(ModelHubError) as blocked:
        asyncio.run(service.create_source({"kind": "api_key", "vendor": "tavily", "key": "test-next-key"}))
    assert (blocked.value.code, blocked.value.status) == ("engine_down", 503)
    assert adapter.credential_count == before
    assert store.config.sources == []
    assert service.revocations.list() == pending


@pytest.mark.parametrize("outcome", ["pass", "balance", "limit", "unknown", "invalid"])
def test_search_source_create_uses_only_the_free_check_transaction(tmp_path, outcome: str):
    service, store, adapter = _service(tmp_path)
    adapter.search_check_outcome = outcome

    if outcome == "invalid":
        with pytest.raises(ModelHubError) as exc_info:
            asyncio.run(
                service.create_source(
                    {"kind": "api_key", "vendor": "tavily", "protocol": "search", "key": "tvly-test"}
                )
            )
        assert exc_info.value.detail == "modelHub.errors.authentication_failed"
        assert store.config.sources == []
        assert adapter.revoked == ["cred_test001"]
        return

    source = asyncio.run(
        _create_source(
            service,
            {"kind": "api_key", "vendor": "tavily", "protocol": "search", "key": "tvly-test"},
        )
    )
    assert source["models"] == []
    assert source["base_url"] is None
    assert store.config.hosted_tools["web_search"].service_order == (source["id"],)
    if outcome in {"balance", "limit"}:
        assert source["state"]["status"] == "needs_action"
        assert source["state"]["detail_key"] == (
            "models.source.needs_action.balance_exhausted"
            if outcome == "balance"
            else "models.source.needs_action.spend_limit_reached"
        )
        assert source.get("verification_pending") is None
    elif outcome == "unknown":
        assert source["verification_pending"] is not None
    else:
        assert source.get("verification_pending") is None


@pytest.mark.parametrize("outcome", ["balance", "limit"])
@pytest.mark.parametrize("supply", ["sole", "backup", "already_blocked"])
def test_deepseek_replacement_guards_new_supply_gaps(monkeypatch, tmp_path, outcome, supply):
    save_config(tmp_path / "home")
    service, store, adapter = _service(tmp_path)
    adapter.search_check_outcome = outcome
    model_id = "deepseek-v4"
    source = ModelHubSourceConfig(
        id="src_deepseekguard",
        kind="api_key",
        vendor="deepseek",
        display_name="DeepSeek",
        protocol="openai_chat",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id=model_id, provenance="manual")],
        credential_ref="cred_original_deepseek",
        masked_credential="sk-old…test",
        last_discovered_at="2026-07-22T03:00:00+00:00",
    )
    if supply == "already_blocked":
        source.state = ModelHubSourceStateConfig(
            status="needs_action", detail_key="models.source.needs_action.balance_exhausted",
        )
    store.config.sources = [source]
    if supply == "backup":
        backup = copy.deepcopy(source)
        backup.id = "src_deepseekbackup"
        backup.credential_ref = "cred_backup_deepseek"
        store.config.sources.append(backup)
    agent = store.config.agents["codex"]
    agent.models = [ModelHubBackendModelConfig(id=model_id)]
    agent.sources.order = [item.id for item in store.config.sources]
    agent.routes = {model_id: ModelHubRouteConfig(hops=tuple(
        ModelHubRouteHopConfig(item.id, model_id) for item in store.config.sources
    ))}
    service.named_agents_override = lambda backend: [("assistant", model_id)] if backend == "codex" else []
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    origin = "http://127.0.0.1:15131"
    headers = csrf_headers(client, origin)
    endpoint = f"/api/models/sources/{source.id}/credential"
    before = copy.deepcopy(store.config.to_payload())
    expected_plan = {
        "would_remove_hops": [],
        "would_interrupt": [{"backend": "codex", "model_id": model_id, "agents": ["assistant"]}],
    }
    if supply == "sole":
        assert service.agent_chain("codex", model_id)["current"] == {
            "source_id": source.id, "model_id": model_id,
        }
        for confirmation in (
            {},
            {"force": False, **expected_plan},
            {"force": True},
            {"force": True, "would_remove_hops": [], "would_interrupt": []},
        ):
            response = client.put(endpoint, json={"key": "sk-new-test", **confirmation}, headers=headers, base_url=origin)
            assert response.status_code == 409
            refusal = response.get_json()
            _assert_valid("guard-refusal.schema.json", refusal)
            assert refusal["error"] == "source_last_supplier"
            assert {key: refusal[key] for key in expected_plan} == expected_plan
            assert store.config.to_payload() == before
            assert adapter.revoked[-1] == f"cred_test{adapter.credential_count:03d}"
            assert source.credential_ref not in adapter.revoked
            assert service.revocations.list() == []
    # A stale nonempty echo is inert when the mutation introduces no supply gap.
    response = client.put(
        endpoint, json={"key": "sk-new-test", "force": True, **expected_plan},
        headers=headers, base_url=origin,
    )
    assert response.status_code == 200
    committed = response.get_json()
    assert committed["removed_hops"] == []
    assert committed["interrupted"] == (expected_plan["would_interrupt"] if supply == "sole" else [])
    assert committed["source"]["state"]["status"] == "needs_action"
    assert committed["source"]["state"]["detail_key"] == (
        "models.source.needs_action.balance_exhausted" if outcome == "balance"
        else "models.source.needs_action.spend_limit_reached"
    )
    assert committed["source"].get("verification_pending") is None
    assert committed["source"]["credential_ref"] == f"cred_test{adapter.credential_count:03d}"
    assert committed["source"]["credential_generation"]
    assert store.config.sources[0].to_payload()["models"] == before["sources"][0]["models"]
    assert committed["source"]["last_discovered_at"] == source.last_discovered_at
    assert store.config.agents["codex"].to_payload()["routes"] == before["agents"]["codex"]["routes"]
    assert adapter.discovery_credential_refs == []
    assert adapter.revoked[-1] == source.credential_ref
    assert committed["source"]["credential_ref"] not in adapter.revoked
    assert service.revocations.list() == []
    current = service.agent_chain("codex", model_id)["current"]
    assert current == ({"source_id": "src_deepseekbackup", "model_id": model_id} if supply == "backup" else None)


def test_search_source_replacement_unknown_keeps_old_key_and_revokes_new_ref(tmp_path):
    service, store, adapter = _service(tmp_path)
    adapter.search_check_outcome = "unknown"
    source = ModelHubSourceConfig(
        id="src_searchreplace",
        kind="api_key",
        vendor="tavily",
        display_name="Tavily",
        protocol="search",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[],
        credential_ref="cred_old_search",
        masked_credential="••••rch",
    )
    store.config.sources = [source]

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.replace_credential(source.id, {"key": "tvly-new"}))

    assert exc_info.value.code == "discovery_failed"
    assert exc_info.value.status == 502
    assert exc_info.value.detail == "modelHub.errors.credential_replacement_unverified"
    persisted = store.load().sources[0]
    assert persisted.credential_ref == "cred_old_search"
    assert persisted.masked_credential == "••••rch"
    assert adapter.revoked == ["cred_test001"]


@pytest.mark.parametrize(
    ("outcome", "detail_key", "stays_pending"),
    [
        ("pass", None, False),
        ("balance", "models.source.needs_action.balance_exhausted", False),
        ("limit", "models.source.needs_action.spend_limit_reached", False),
        ("unknown", "models.source.needs_action.spend_limit_reached", True),
        ("invalid", "models.source.needs_action.credential_revoked", True),
    ],
)
def test_search_source_reenable_free_check_keeps_or_reclassifies_state(
    tmp_path,
    outcome: str,
    detail_key: str | None,
    stays_pending: bool,
):
    service, store, adapter = _service(tmp_path)
    adapter.search_check_outcome = outcome
    marker = "vp_" + "a" * 32
    # Tavily's free usage check distinguishes limits, not a balance blocker.
    source = ModelHubSourceConfig(
        id="src_searchbalance",
        kind="api_key",
        vendor="tavily",
        display_name="Tavily",
        protocol="search",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(
            status="needs_action",
            detail_key="models.source.needs_action.spend_limit_reached",
        ),
        models=[],
        credential_ref="cred_searchbalance",
        verification_pending=marker,
        credential_generation=marker,
    )
    store.config.sources = [source]

    result = asyncio.run(service.reenable_search_source(source.id, {}))

    assert result["trial_armed"] is False
    assert result["source"]["state"]["detail_key"] == detail_key
    assert result["source"]["state"]["status"] == ("standby" if detail_key is None else "needs_action")
    assert not service.search_reenable_trial_armed(source.id)
    persisted = store.load().sources[0]
    assert persisted.state.detail_key == detail_key
    assert result["source"].get("verification_pending") == (marker if stays_pending else None)
    assert persisted.verification_pending == (marker if stays_pending else None)
    assert result["source"]["credential_generation"] == marker
    assert persisted.credential_generation == marker
    assert persisted.credential_ref == "cred_searchbalance"



@pytest.mark.parametrize(("vendor", "blocker"), [
    ("exa", "spend_limit_reached"),  # No free check.
    ("tavily", "balance_exhausted"),  # Its free check cannot classify this blocker.
])
def test_search_source_reenable_arms_without_clearing_blocker(tmp_path, vendor, blocker):
    from unittest.mock import AsyncMock

    service, store, adapter = _service(tmp_path)
    check = AsyncMock(return_value=SearchCredentialCheck("pass"))
    adapter.check_search_credential = check
    detail_key = f"models.source.needs_action.{blocker}"
    source = ModelHubSourceConfig(
        id="src_searchtrial",
        kind="api_key",
        vendor=vendor,
        display_name=vendor,
        protocol="search",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(
            status="needs_action",
            detail_key=detail_key,
        ),
        models=[],
        credential_ref="cred_searchtrial",
    )
    store.config.sources = [source]
    result = asyncio.run(service.reenable_search_source(source.id, {}))

    assert result["trial_armed"] is True
    assert result["source"]["state"]["detail_key"] == detail_key
    assert result["source"]["state"]["status"] == "needs_action"
    assert result["source"]["trial_pending"] is True
    assert service.search_reenable_trial_armed(source.id)
    assert service.search_reenable_trial_pending(source.id)
    repeated = asyncio.run(service.reenable_search_source(source.id, {}))
    assert repeated["trial_armed"] is True
    assert repeated["source"]["trial_pending"] is True
    assert service.search_reenable_trial_armed(source.id)
    assert service.reserve_search_reenable_trial(source.id) is True
    assert not service.search_reenable_trial_armed(source.id)
    assert service.search_reenable_trial_pending(source.id)
    assert service.list_sources()[0]["trial_pending"] is True
    repeated_inflight = asyncio.run(service.reenable_search_source(source.id, {}))
    assert repeated_inflight["source"]["trial_pending"] is True
    service.settle_search_reenable_trial(source.id)
    assert not service.search_reenable_trial_pending(source.id)
    assert service.list_sources()[0]["trial_pending"] is False
    assert store.load().sources[0].state.detail_key == detail_key
    check.assert_not_awaited()


@pytest.mark.parametrize(("method", "suffix", "payload"), [
    ("PUT", "/credential", {"key": "test-replacement-key"}),
    ("POST", "/reenable", {}),
    ("PATCH", "", {"display_name": "Renamed retired service"}),
])
def test_preserved_search_vendor_is_readable_but_remove_only(monkeypatch, tmp_path, method, suffix, payload):
    save_config(tmp_path / "home")
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_retiredsearch", kind="api_key", vendor="retired-search-vendor",
        display_name="Retired search vendor", protocol="search", supply_channel="hub",
        billing="metered", state=ModelHubSourceStateConfig(
            status="needs_action", detail_key="models.source.needs_action.spend_limit_reached",
        ),
        models=[], credential_ref="cred_retiredsearch",
    )
    saved = store.config.to_payload()
    saved["sources"] = [source.to_payload()]
    store.config = ModelHubConfig.from_payload(saved)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    response = client.get("/api/models/sources")
    assert response.status_code == 200
    body = response.get_json()
    assert body["sources"][0]["vendor"] == "retired-search-vendor"
    Draft7Validator(
        {"$ref": "model-hub/api-response.schema.json#/definitions/SourceListResponse"},
        registry=_api_response_registry(), format_checker=FormatChecker(),
    ).validate(body)
    with pytest.raises(ModelHubError):
        asyncio.run(service.create_source({
            "kind": "api_key", "vendor": source.vendor, "protocol": "search", "key": "test-retired-key",
        }))
    assert adapter.credential_count == 0
    assert store.load().sources[0].vendor == source.vendor
    before = store.load().to_payload()
    headers = csrf_headers(client, "http://127.0.0.1:15131")
    rejected = getattr(client, method.lower())(
        f"/api/models/sources/{source.id}{suffix}", json=payload, headers=headers,
    )
    assert rejected.status_code == 400
    assert rejected.get_json()["error"] == "discovery_failed"
    assert store.load().to_payload() == before
    assert adapter.credential_count == 0
    assert adapter.revoked == []
    assert not service.search_reenable_trial_pending(source.id)
    assert client.delete(f"/api/models/sources/{source.id}", headers=headers).status_code == 200
    assert store.load().sources == []
    assert adapter.revoked == [source.credential_ref]
    assert adapter.synced == []


def test_create_source_rejects_wrong_protocol_for_a_catalog_vendor(tmp_path):
    service, store, adapter = _service(tmp_path)

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            service.create_source(
                {
                    "kind": "api_key",
                    "vendor": "deepseek",
                    "key": "sk-test-create-wrong-protocol",
                    "protocol": "anthropic",
                }
            )
        )

    assert exc_info.value.code == "discovery_failed"
    assert store.config.sources == []
    assert adapter.secret_lengths == []
    assert adapter.observed_protocol_orders == []
    assert adapter.revoked == []


def test_create_source_rejects_omitted_protocol_for_an_uncataloged_vendor(tmp_path):
    service, store, adapter = _service(tmp_path)

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            service.create_source(
                {
                    "kind": "api_key",
                    "vendor": "deepsek",
                    "base_url": "https://relay.example/v1",
                    "key": "sk-test-create-unknown-vendor",
                }
            )
        )

    assert exc_info.value.code == "discovery_failed"
    assert store.config.sources == []
    assert adapter.secret_lengths == []
    assert adapter.observed_protocol_orders == []
    assert adapter.revoked == []


@pytest.mark.parametrize(
    ("protocol", "model", "expected_efforts", "expected_source"),
    (
        (
            "openai_responses",
            DiscoveredModel(
                id="relay-reasoning-model",
                supported_parameters=("reasoning",),
            ),
            ["minimal", "low", "medium", "high", "xhigh"],
            "upstream",
        ),
        (
            "openai_responses",
            DiscoveredModel(id="gpt-5.6-sol"),
            ["low", "medium", "high", "xhigh", "max"],
            "catalog",
        ),
    ),
)
def test_source_creation_applies_the_first_reasoning_tier_provenance_rung(
    tmp_path,
    protocol,
    model,
    expected_efforts,
    expected_source,
):
    service, store, adapter = _service(tmp_path)
    adapter.observation = SourceObservation(
        outcome=ObservationOutcome.OBSERVED,
        reachable=True,
        authenticated=True,
        protocol=protocol,
        discovery=ObservationDiscovery.SUCCEEDED,
        models=(model,),
    )

    created = asyncio.run(
        service.create_source(
            {
                "kind": "api_key",
                "vendor": "custom",
                "base_url": "https://relay.example/v1",
                "key": "sk-test-tier-provenance-create",
                "protocol": protocol,
            }
        )
    )["source"]

    [created_model] = created["models"]
    assert created_model["reasoning_efforts"] == expected_efforts
    assert created_model["reasoning_efforts_source"] == expected_source
    assert store.config.sources[0].models[0].reasoning_efforts == expected_efforts


def test_discovery_batch_loads_the_bundled_reasoning_index_once(
    monkeypatch,
    tmp_path,
):
    service, _store, _adapter = _service(tmp_path)
    catalog_loads = 0

    def load_catalog():
        nonlocal catalog_loads
        catalog_loads += 1
        return {
            "backends": {
                "codex": {
                    "models": [
                        {"id": "catalog-a", "reasoning_efforts": ["low"]},
                        {"id": "catalog-b", "reasoning_efforts": ["high"]},
                    ]
                }
            }
        }

    monkeypatch.setattr(
        backend_model_catalog,
        "load_bundled_catalog",
        load_catalog,
    )
    source = ModelHubSourceConfig(
        id="src_catalog_batch",
        kind="api_key",
        vendor="custom",
        display_name="Catalog batch",
        protocol="openai_responses",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[],
    )

    service._apply_discovered_models(
        source,
        [],
        [DiscoveredModel(id="catalog-a"), DiscoveredModel(id="catalog-b")],
    )

    assert catalog_loads == 1
    assert [
        (model.id, model.reasoning_efforts, model.reasoning_efforts_source)
        for model in source.models
    ] == [
        ("catalog-a", ["low"], "catalog"),
        ("catalog-b", ["high"], "catalog"),
    ]


def test_source_create_requires_explicit_consent_for_proven_inventory_failure(
    monkeypatch,
    tmp_path,
):
    catalog_index_loads = 0

    def load_catalog_index():
        nonlocal catalog_index_loads
        catalog_index_loads += 1
        return {"catalog-manual": ("low", "ultra")}

    monkeypatch.setattr(
        "core.handlers.model_hub.service.bundled_catalog_wire_efforts_by_model",
        load_catalog_index,
    )
    store = MemoryStore()
    adapter = FakeAdapter()
    adapter.observation = SourceObservation(
        outcome=ObservationOutcome.OBSERVED,
        reachable=True,
        authenticated=True,
        protocol="anthropic",
        discovery=ObservationDiscovery.FAILED,
        models=(),
    )
    service = ModelHubService(
        store=store,
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
    )
    payload = {
        "kind": "api_key",
        "vendor": "custom",
        "base_url": "https://relay.example/v1",
        "key": "sk-test-inventory-consent",
        "protocol": "anthropic",
        "models": [
            {
                "id": "catalog-manual",
                "origin": "manual",
                "reasoning_efforts": [],
            },
            {
                "id": "relay-manual",
                "origin": "manual",
                "reasoning_efforts": ["careful"],
            },
        ],
    }

    with pytest.raises(ModelHubError) as rejected:
        asyncio.run(service.create_source(payload))

    assert rejected.value.status == 422
    assert rejected.value.data["observation"]["discovery"] == "failed"
    assert store.config.sources == []
    assert adapter.revoked == ["cred_test001"]
    assert catalog_index_loads == 0

    created = asyncio.run(service.create_source({**payload, "accept_unavailable_inventory": True}))["source"]

    assert created["protocol"] == "anthropic"
    assert [
        (
            model["id"],
            model["reasoning_efforts"],
            model["reasoning_efforts_source"],
        )
        for model in created["models"]
    ] == [
        ("catalog-manual", ["low", "ultra"], "catalog"),
        ("relay-manual", ["careful"], "user"),
    ]
    assert created["state"] == {
        "status": "error",
        "retry_at": None,
        "detail_key": "models.source.error.unclassified",
    }
    assert len(store.config.sources) == 1
    assert adapter.revoked == ["cred_test001", "cred_test002"]
    assert catalog_index_loads == 1


def test_source_order_route_rejects_retired_policy_payload(monkeypatch, tmp_path):
    service, _, _ = _service(tmp_path)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    retired_field = "pol" + "icy"
    retired_value = "fol" + "low"

    response = client.put(
        "/api/models/agents/claude/sources",
        json={retired_field: retired_value},
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "invalid_source_order"


def test_native_oauth_rejects_duplicate_source_before_adapter(tmp_path):
    service, store, adapter = _service(tmp_path)
    existing = ModelHubSourceConfig(
        id="src_native0001",
        kind="subscription",
        vendor="anthropic",
        display_name="Claude subscription",
        protocol="anthropic",
        supply_channel="native_cli",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
    )
    store.config.sources.append(existing)
    _refresh_fixture_routes(store.config)

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.oauth_start({"vendor": "anthropic", "channel": "native_cli"}))

    assert exc_info.value.code == "native_source_already_exists"
    assert exc_info.value.data == {"existing_source_id": existing.id}
    assert adapter.oauth_start_calls == []


def test_native_oauth_preserves_transient_login_conflict_identity(tmp_path):
    class LoginInProgressAdapter(FakeAdapter):
        async def start_oauth(self, source_id, vendor):
            raise BackendLoginInProgressError(vendor, "claude")

    service, _, _ = _service(tmp_path, LoginInProgressAdapter())

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.oauth_start({"vendor": "anthropic", "channel": "native_cli"}))

    assert exc_info.value.status == 409
    assert exc_info.value.code == "native_login_in_progress"
    assert exc_info.value.detail == "modelHub.errors.native_login_in_progress"
    assert exc_info.value.data == {}


@pytest.mark.parametrize(
    "reason,code",
    [
        ("native_auth_hub_owned", "migration_native_busy"),
        ("migration_recovery_pending", "migration_recovery_pending"),
        ("config_recovery", "config_recovery"),
    ],
)
def test_native_oauth_custody_refusal_is_not_reported_as_engine_down(tmp_path, reason, code):
    class CustodyRefusedAdapter(FakeAdapter):
        async def start_oauth(self, source_id, vendor):
            raise NativeMigrationBlockedError(reason, ("claude",))

    service, _, _ = _service(tmp_path, CustodyRefusedAdapter())

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.oauth_start({"vendor": "anthropic", "channel": "native_cli"}))

    assert exc_info.value.status == 409
    assert exc_info.value.code == code


def test_nonce_oauth_start_replays_committed_flow_before_native_slot_conflict(tmp_path):
    service, store, adapter = _service(tmp_path)
    request = {
        "vendor": "anthropic",
        "channel": "native_cli",
        "client_nonce": "ofn_01j5w8z7p4n6q2rt",
    }
    first = asyncio.run(service.oauth_start(request))["flow"]
    existing = ModelHubSourceConfig(
        id="src_native0001",
        kind="subscription",
        vendor="anthropic",
        display_name="Claude subscription",
        protocol="anthropic",
        supply_channel="native_cli",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id="claude-opus-4-6", provenance="discovered")],
    )
    store.config.sources.append(existing)
    _refresh_fixture_routes(store.config)

    replayed = asyncio.run(service.oauth_start(request))["flow"]

    assert replayed == first
    assert adapter.oauth_start_calls == [(first["source_id"], "anthropic")]


def test_native_oauth_malformed_start_keeps_flow_id_when_cleanup_fails(tmp_path):
    """A malformed provider response remains reconcilable if cancel fails."""
    service, _store, adapter = _service(tmp_path)
    original_start = adapter.start_oauth

    async def malformed_start(source_id, vendor):
        flow = await original_start(source_id, vendor)
        return OAuthFlowState(**{**flow.__dict__, "source_id": "src_provider_mismatch"})

    adapter.start_oauth = malformed_start
    adapter.fail_cancel = True
    with pytest.raises(ModelHubError) as failed:
        asyncio.run(service.oauth_start({"vendor": "anthropic", "channel": "native_cli"}))

    assert failed.value.code == "engine_down"
    # The flow id the provider was started under stays the cleanup handle even
    # though its own response disagreed about the source it belongs to.
    assert adapter.cancelled == ["oaf_00000001"]


def test_oauth_start_normalizes_vendor_before_singleton_and_adapter(tmp_path):
    service, _store, adapter = _service(tmp_path)

    flow = asyncio.run(service.oauth_start({"vendor": " Anthropic ", "channel": "hub"}))["flow"]

    assert flow["vendor"] == "anthropic"
    assert adapter.oauth_start_calls == [(flow["source_id"], "anthropic")]


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {"vendor": "anthropic", "channel": "hub", "client_nonce": None},
        {
            "vendor": "anthropic",
            "channel": "hub",
            "client_nonce": "invalid",
        },
        {
            "vendor": "anthropic",
            "channel": "hub",
            "client_nonce": "ofn_01j5w8z7p4n6q2rt",
            "unexpected": True,
        },
    ],
)
def test_oauth_start_rejects_invalid_nonce_payload_before_provider(tmp_path, payload):
    service, _, adapter = _service(tmp_path)

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.oauth_start(payload))

    assert exc_info.value.code == "flow_not_found"
    assert adapter.oauth_start_calls == []


def test_model_hub_oauth_blocks_recovery_before_external_auth(tmp_path):
    service, store, adapter = _service(tmp_path)
    flow = asyncio.run(service.oauth_start({"vendor": "anthropic", "channel": "native_cli"}))["flow"]
    store.recovery = True

    with pytest.raises(ModelHubError) as start_error:
        asyncio.run(service.oauth_start({"vendor": "anthropic", "channel": "native_cli"}))
    assert start_error.value.code == "config_recovery"
    assert len(adapter.oauth_start_calls) == 1

    with pytest.raises(ModelHubError) as submit_error:
        asyncio.run(service.oauth_submit({"flow_id": flow["flow_id"], "value": "auth-code"}))
    assert submit_error.value.code == "config_recovery"
    assert adapter.secret_lengths == []


def test_chain_route_preserves_submitted_hops_against_opposite_source_order(monkeypatch, tmp_path):
    service, store, _ = _service(tmp_path)
    first = asyncio.run(
        _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": "anthropic",
                "display_name": "First",
                "key": "sk-test-chain-first",
            },
        )
    )
    second = asyncio.run(
        _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": "anthropic",
                "display_name": "Second",
                "key": "sk-test-chain-second",
            },
        )
    )
    model_id = "claude-opus-4-6"
    store.config.agents["claude"].sources.order = [first["id"], second["id"]]
    hops = [
        {"source_id": second["id"], "model_id": model_id},
        {"source_id": first["id"], "model_id": model_id},
    ]
    assert store.config.agents["claude"].sources.order == [hop["source_id"] for hop in reversed(hops)]
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"

    response = client.put(
        f"/api/models/agents/claude/chain?model={model_id}",
        json={"hops": hops},
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert response.status_code == 200
    body = response.get_json()
    _assert_envelope(body)
    _assert_valid("agent-chain.schema.json", body["chain"])
    assert [(hop["source_id"], hop["model_id"]) for hop in body["chain"]["chain"]] == [
        (hop["source_id"], hop["model_id"]) for hop in hops
    ]
    assert body["chain"]["current"] == {"source_id": second["id"], "model_id": model_id}
    assert [(hop.source_id, hop.model_id) for hop in store.config.agents["claude"].routes[model_id].hops] == [
        (hop["source_id"], hop["model_id"]) for hop in hops
    ]


def test_chain_route_guard_requires_and_replays_the_exact_current_plan(monkeypatch, tmp_path):
    service, store, _ = _service(tmp_path)
    model_id = "claude-opus-4-6"
    first_id, second_id = "src_chain0101", "src_chain0102"
    old_hops = _set_claude_route_fixture(
        store,
        (first_id, second_id),
        model_id,
    )
    store.config.agents["claude"].sources.order = []
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    headers = csrf_headers(client, base_url)
    endpoint = f"/api/models/agents/claude/chain?model={model_id}"

    refused = client.put(
        endpoint,
        json={"hops": []},
        headers=headers,
        base_url=base_url,
    )

    assert refused.status_code == 409
    refusal = refused.get_json()
    _assert_envelope(refusal, ok=False)
    assert refusal["error"] == "source_last_supplier"
    assert refusal["would_remove_hops"] == [
        {
            "backend": "claude",
            "menu_model": model_id,
            "source_id": first_id,
            "model_id": model_id,
            "position": 1,
        },
        {
            "backend": "claude",
            "menu_model": model_id,
            "source_id": second_id,
            "model_id": model_id,
            "position": 2,
        },
    ]
    assert refusal["would_interrupt"] == [{"backend": "claude", "model_id": model_id, "agents": []}]

    unconfirmed = client.put(
        endpoint,
        json={
            "hops": [],
            "force": True,
            "would_remove_hops": [
                {**refusal["would_remove_hops"][0], "position": True},
                refusal["would_remove_hops"][1],
            ],
            "would_interrupt": refusal["would_interrupt"],
        },
        headers=headers,
        base_url=base_url,
    )

    assert unconfirmed.status_code == 409
    assert unconfirmed.get_json()["would_remove_hops"] == refusal["would_remove_hops"]
    assert [(hop.source_id, hop.model_id) for hop in store.config.agents["claude"].routes[model_id].hops] == [
        (hop.source_id, hop.model_id) for hop in old_hops
    ]

    committed = client.put(
        endpoint,
        json={
            "hops": [],
            "force": True,
            "would_remove_hops": refusal["would_remove_hops"],
            "would_interrupt": refusal["would_interrupt"],
        },
        headers=headers,
        base_url=base_url,
    )

    assert committed.status_code == 200
    success = committed.get_json()
    assert json.dumps(success["removed_hops"], separators=(",", ":")) == json.dumps(
        refusal["would_remove_hops"], separators=(",", ":")
    )
    assert json.dumps(success["interrupted"], separators=(",", ":")) == json.dumps(
        refusal["would_interrupt"], separators=(",", ":")
    )
    assert success["chain"]["chain"] == []
    assert model_id not in store.config.agents["claude"].routes


def test_chain_route_noninterrupting_success_is_force_invariant(monkeypatch, tmp_path):
    unforced_service, unforced_store, _ = _service(tmp_path / "unforced")
    model_id = "claude-opus-4-6"
    first_id, second_id = "src_chain0201", "src_chain0202"
    _set_claude_route_fixture(
        unforced_store,
        (first_id, second_id),
        model_id,
    )
    forced_service, forced_store, _ = _service(tmp_path / "forced")
    forced_store.config = ModelHubConfig.from_payload(unforced_store.config.to_payload())
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    headers = csrf_headers(client, base_url)
    endpoint = f"/api/models/agents/claude/chain?model={model_id}"
    hops = [{"source_id": first_id, "model_id": model_id}]

    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: unforced_service)
    unforced = client.put(
        endpoint,
        json={"hops": hops},
        headers=headers,
        base_url=base_url,
    )
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: forced_service)
    forced = client.put(
        endpoint,
        json={"hops": hops, "force": True},
        headers=headers,
        base_url=base_url,
    )

    assert unforced.status_code == forced.status_code == 200
    assert unforced.content == forced.content
    assert unforced.get_json()["removed_hops"] == [
        {
            "backend": "claude",
            "menu_model": model_id,
            "source_id": second_id,
            "model_id": model_id,
            "position": 2,
        }
    ]


def test_delete_guard_includes_all_newly_unsupplied_inherited_routes(tmp_path):
    service, store, _ = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_guard0001",
        kind="api_key",
        vendor="anthropic",
        display_name="Guarded",
        protocol="anthropic",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
        credential_ref="cred_guard0001",
    )
    store.config.sources.append(source)
    claude = store.config.agents["claude"]
    claude.sources.order = [source.id]
    claude.routes = {
        **{model.id: ModelHubRouteConfig() for model in claude.models},
        "claude-opus-4-6": ModelHubRouteConfig(hops=(ModelHubRouteHopConfig(source.id, "claude-opus-4-6"),)),
        "claude-sonnet-4-6": ModelHubRouteConfig(),
    }

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.delete_source(source.id))

    assert exc_info.value.code == "source_in_route_chain"
    assert exc_info.value.data["would_interrupt"] == [
        {
            "backend": "claude",
            "model_id": model,
            "agents": [],
        }
        for model in ["claude-opus-4-6", "opus", "opus[1m]"]
    ]


def test_disabled_gate_preserves_existing_model_hub_config_bytes(monkeypatch):
    from config import paths
    from core.services.settings import default_config

    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "0")
    config = default_config()
    config.save()
    config_path = paths.get_config_path()
    before = config_path.read_bytes()
    client = app.test_client()

    assert client.get("/api/config").status_code == 200
    assert client.get("/api/models/sources").status_code == 404

    assert config_path.read_bytes() == before


@pytest.mark.parametrize(
    ("path", "method", "error"),
    [
        ("/api/models/sources/src_test0001", "patch", "discovery_failed"),
        (
            "/api/models/sources/src_test0001/credential",
            "put",
            "discovery_failed",
        ),
        (
            "/api/models/sources/src_test0001/reauth",
            "post",
            "discovery_failed",
        ),
        ("/api/models/agents/claude/sources", "put", "invalid_source_order"),
        ("/api/models/agents/claude/mode", "patch", "mode_switch_blocked"),
        (
            "/api/models/sources/src_test0001/models",
            "post",
            "mapping_target_unavailable",
        ),
        (
            "/api/models/sources/src_test0001/models/custom-model",
            "patch",
            "mapping_target_unavailable",
        ),
        (
            "/api/models/sources/src_test0001/models/custom-model",
            "delete",
            "mapping_target_unavailable",
        ),
    ],
)
def test_model_hub_routes_reject_non_object_json_with_error_envelope(
    monkeypatch,
    tmp_path,
    path,
    method,
    error,
):
    service, _, _ = _service(tmp_path)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"

    for payload in ([], None):
        response = getattr(client, method)(
            path,
            json=payload,
            headers=csrf_headers(client, base_url),
            base_url=base_url,
        )

        assert response.status_code == 400
        body = response.get_json()
        _assert_envelope(body, ok=False)
        assert body["error"] == error


@pytest.mark.parametrize(("upstream_status", "detail"), (
    (401, "modelHub.errors.authentication_failed"),
    (403, "modelHub.errors.authentication_failed"),
    (503, "modelHub.errors.discovery_failed"),
    (None, "modelHub.errors.discovery_failed"),
))
def test_refresh_names_a_rejected_key_and_its_status(monkeypatch, tmp_path, upstream_status, detail):
    """The refresh API preserves upstream status/detail independently of its HTTP 502 envelope."""

    service, store, adapter = _service(tmp_path)
    store.config.sources.append(ModelHubSourceConfig(
        id="src_wrongkey01", kind="api_key", vendor="anthropic", display_name="Anthropic",
        protocol="anthropic", supply_channel="hub", billing="metered",
        state=ModelHubSourceStateConfig(status="standby"), models=[],
        credential_ref="cred_wrongkey01",
    ))

    async def refuse(*_args, **_kwargs):
        raise ModelDiscoveryError(
            "refused", rejected_status=upstream_status if upstream_status in {401, 403} else None,
            upstream_status=upstream_status, upstream_detail="Provider declined the model listing.",
        )

    adapter.discover_models = refuse
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    response = client.post(
        "/api/models/sources/src_wrongkey01/refresh", json={},
        headers=csrf_headers(client, base_url), base_url=base_url,
    )

    assert response.status_code == 502
    body = response.get_json()
    _assert_envelope(body, ok=False)
    assert body["error"] == "discovery_failed"
    assert body["detail"] == detail
    assert body.get("upstream_status") == upstream_status
    assert body.get("upstream_detail") == "Provider declined the model listing."
    assert store.config.sources[0].state.status == "error"


@pytest.mark.parametrize("mode", ["hub", "direct"])
def test_refresh_empty_inventory_returns_success_without_route_removal_confirmation(monkeypatch, tmp_path, mode):
    service, store, adapter = _service(tmp_path)
    for vendor, protocol in (("anthropic", "anthropic"), ("openai", "openai_responses")):
        store.config.sources.append(ModelHubSourceConfig(
            id=f"src_{vendor}01", kind="api_key", vendor=vendor, display_name=vendor,
            protocol=protocol, supply_channel="hub", billing="metered",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[ModelHubModelConfig(id="claude-opus-4-6", provenance="discovered")] if vendor == "anthropic" else [],
            credential_ref=f"cred_{vendor}01",
        ))
    for agent in store.config.agents.values():
        agent.sources.order = [source.id for source in store.config.sources]
        agent.routes = {}
    store.config.agents["codex"].mode = mode
    models = [model.id for model in store.config.agents["codex"].models]

    async def discover(*_args, **_kwargs):
        return tuple(DiscoveredModel(id=model) for model in models)

    adapter.discover_models = discover
    before = store.config.to_payload()
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    response = client.post(
        "/api/models/sources/src_openai01/refresh", json={},
        headers=csrf_headers(client, base_url), base_url=base_url,
    )
    assert response.status_code == 200
    body = response.get_json()
    _assert_envelope(body, ok=True)
    assert body["removed_hops"] == body["interrupted"] == []
    assert [model["id"] for model in body["source"]["models"]] == models
    after = store.config.to_payload()
    assert after["agents"] == before["agents"]
    assert after["sources"][0] == before["sources"][0]


def test_discovered_source_model_delete_persists_retirement_tombstone(
    monkeypatch,
    tmp_path,
):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_discovered01",
        kind="api_key",
        vendor="openai",
        display_name="Observed inventory",
        protocol="openai_responses",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id="gpt-5", provenance="discovered")],
        credential_ref="cred_discovered01",
    )
    store.config.sources.append(source)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"

    updated = client.patch(
        f"/api/models/sources/{source.id}/models/gpt-5",
        json={"reasoning_efforts": ["high"]},
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert updated.status_code == 200
    updated_model = updated.get_json()["source"]["models"][0]
    assert updated_model["origin"] == "discovered"
    assert updated_model["reasoning_efforts"] == ["high"]

    retired = client.delete(
        f"/api/models/sources/{source.id}/models/gpt-5",
        json={},
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert retired.status_code == 200
    retired_model = retired.get_json()["source"]["models"][0]
    assert retired_model["id"] == "gpt-5"
    assert retired_model["retired"] is True
    assert [model.id for model in store.config.sources[0].models] == ["gpt-5"]
    assert store.config.sources[0].models[0].retired is True
    assert store.config.sources[0].models[0].reasoning_efforts == ["high"]

    async def rediscover(*_args, **_kwargs):
        return (DiscoveredModel(id="gpt-5"), DiscoveredModel(id="gpt-5.1"))

    adapter.discover_models = rediscover
    refreshed = client.post(
        f"/api/models/sources/{source.id}/refresh",
        json={},
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert refreshed.status_code == 200
    refreshed_models = {model["id"]: model for model in refreshed.get_json()["source"]["models"]}
    assert refreshed_models["gpt-5"]["retired"] is True
    assert refreshed_models["gpt-5.1"]["retired"] is False


@pytest.mark.parametrize("managed_source", ("upstream", "catalog"))
def test_managed_reasoning_tiers_refuse_patch_with_provenance_detail(
    monkeypatch,
    tmp_path,
    managed_source,
):
    service, store, _adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id=f"src_{managed_source}01",
        kind="api_key",
        vendor="custom",
        display_name="Managed tiers",
        protocol="openai_responses",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="managed-model",
                provenance="discovered",
                reasoning_efforts=["low", "high"],
                reasoning_efforts_source=managed_source,
            )
        ],
        credential_ref="cred_managed01",
    )
    store.config.sources.append(source)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"

    response = client.patch(
        f"/api/models/sources/{source.id}/models/managed-model",
        json={"reasoning_efforts": ["medium"]},
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert response.status_code == 409
    assert response.get_json() == {
        "ok": False,
        "contract_version": CONTRACT_VERSION,
        "error": "source_model_tiers_managed",
        "detail": (
            f"settings.models.sourceDetail.tiers.managed.{managed_source}"
        ),
        "reasoning_efforts_source": managed_source,
    }
    assert source.models[0].reasoning_efforts == ["low", "high"]


@pytest.mark.parametrize(
    ("initial_efforts", "initial_source", "replacement", "expected_source"),
    (
        (["careful"], "user", [], None),
        ([], None, ["careful", "turbo"], "user"),
    ),
)
def test_unmanaged_reasoning_tiers_remain_editable(
    tmp_path,
    initial_efforts,
    initial_source,
    replacement,
    expected_source,
):
    service, store, _adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_unmanaged01",
        kind="api_key",
        vendor="custom",
        display_name="User tiers",
        protocol="openai_chat",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="relay-user-model",
                provenance="manual",
                reasoning_efforts=list(initial_efforts),
                reasoning_efforts_source=initial_source,
            )
        ],
        credential_ref="cred_unmanaged01",
    )
    store.config.sources.append(source)

    updated = asyncio.run(
        service.update_model_reasoning_efforts(
            source.id,
            "relay-user-model",
            {"reasoning_efforts": replacement},
        )
    )

    [updated_model] = updated["models"]
    assert updated_model["reasoning_efforts"] == replacement
    assert updated_model["reasoning_efforts_source"] == expected_source


def test_add_model_upsert_cannot_bypass_catalog_tier_lock(tmp_path):
    service, store, _adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_catalogadd1",
        kind="api_key",
        vendor="custom",
        display_name="Catalog model source",
        protocol="openai_responses",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[],
        credential_ref="cred_catalogadd1",
    )
    store.config.sources.append(source)

    created = asyncio.run(
        service.add_custom_model(
            source.id,
            {
                "model_id": "gpt-5.6-sol",
                "reasoning_efforts": ["made-up"],
            },
        )
    )["models"][0]

    assert created["reasoning_efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert created["reasoning_efforts_source"] == "catalog"
    with pytest.raises(ModelHubError) as error:
        asyncio.run(
            service.add_custom_model(
                source.id,
                {
                    "model_id": "gpt-5.6-sol",
                    "reasoning_efforts": ["made-up"],
                },
            )
        )
    assert error.value.code == "source_model_tiers_managed"
    assert error.value.status == 409


@pytest.mark.parametrize(
    ("metadata", "expected_efforts", "expected_source", "expected_reason"),
    (
        (
            DiscoveredModel(id="gpt-5.6-sol"),
            ["low", "medium", "high", "xhigh", "max"],
            "catalog",
            "catalog_tiers",
        ),
        (
            DiscoveredModel(
                id="gpt-5.6-sol",
                supported_parameters=("reasoning_effort",),
            ),
            # The protocol defaults, bounded by the model's catalog row.
            ["low", "medium", "high", "xhigh"],
            "upstream",
            "upstream_tiers",
        ),
    ),
)
def test_refresh_overrides_user_tiers_only_after_commit_and_records_one_event(
    tmp_path,
    metadata,
    expected_efforts,
    expected_source,
    expected_reason,
):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_override001",
        kind="api_key",
        vendor="custom",
        display_name="Authorization: sk-test-override-secret",
        protocol="openai_responses",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="gpt-5.6-sol",
                provenance="discovered",
                reasoning_efforts=["user-only"],
                reasoning_efforts_source="user",
            )
        ],
        credential_ref="cred_override001",
    )
    store.config.sources.append(source)

    async def discover(*_args, **_kwargs):
        return (metadata,)

    adapter.discover_models = discover
    save = store.save

    def fail_save(_config):
        raise OSError("injected persistence failure")

    store.save = fail_save
    with pytest.raises(OSError, match="injected persistence failure"):
        asyncio.run(service.refresh_source(source.id))
    assert service.events.list() == []
    assert store.config.sources[0].models[0].reasoning_efforts == ["user-only"]

    store.save = save
    refreshed = asyncio.run(service.refresh_source(source.id))["source"]

    [refreshed_model] = refreshed["models"]
    assert refreshed_model["reasoning_efforts"] == expected_efforts
    assert refreshed_model["reasoning_efforts_source"] == expected_source
    [event] = service.events.list()
    assert event["kind"] == "reasoning_efforts_override"
    assert event["agent"] == "system"
    assert event["model_id"] == "gpt-5.6-sol"
    assert event["from_source"] == source.id
    assert event["to_source"] is None
    assert event["reason"] == expected_reason
    assert event["severity"] == "info"
    serialized = json.dumps(event)
    assert "sk-test-override-secret" not in serialized
    assert "[redacted]" in serialized


def test_native_reauth_route_requires_ack_before_oauth_and_returns_reauth_tail(
    monkeypatch,
    tmp_path,
):
    service, store, adapter = _service(tmp_path)
    native = ModelHubSourceConfig(
        id="src_native0001",
        kind="subscription",
        vendor="anthropic",
        display_name="Claude subscription",
        protocol="anthropic",
        supply_channel="native_cli",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
    )
    store.config.sources.append(native)
    _refresh_fixture_routes(store.config)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    headers = csrf_headers(client, base_url)

    refused = client.post(
        f"/api/models/sources/{native.id}/reauth",
        json={},
        headers=headers,
        base_url=base_url,
    )

    assert refused.status_code == 409
    assert refused.get_json()["error"] == "reauth_confirmation_required"
    assert adapter.oauth_start_calls == []
    assert store.config.sources[0].state.status == "standby"
    assert [model.id for model in store.config.sources[0].models] == ["claude-opus-4-6"]

    original_start_reauth = adapter.start_reauth

    async def assert_source_unavailable_before_logout(
        source_id,
        vendor,
        *,
        on_irreversible_start=None,
    ):
        persisted = store.config.sources[0]
        assert persisted.state.status == "standby"
        assert [model.id for model in persisted.models] == ["claude-opus-4-6"]
        assert on_irreversible_start is not None
        on_irreversible_start()
        # The old reader stays stable; re-read to observe the committed edit.
        assert persisted.state.status == "standby"
        committed = store.load().sources[0]
        # The state stops the models; the names are the user's and outlast the sign-in.
        assert committed.state.status == "needs_action"
        assert [model.id for model in committed.models] == ["claude-opus-4-6"]
        return await original_start_reauth(source_id, vendor)

    adapter.start_reauth = assert_source_unavailable_before_logout
    started = client.post(
        f"/api/models/sources/{native.id}/reauth",
        json={"acknowledge_irreversible": True},
        headers=headers,
        base_url=base_url,
    ).get_json()
    flow = started["flow"]

    assert flow["intent"] == "reauth"
    assert adapter.oauth_start_calls == [(native.id, "anthropic")]
    assert store.config.sources[0].state.status == "needs_action"
    assert [model.id for model in store.config.sources[0].models] == ["claude-opus-4-6"]

    adapter.native_account_label = "claude@example.test"
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
        }
    )
    completed = client.get(
        f"/api/models/oauth/status/{flow['flow_id']}",
        base_url=base_url,
    ).get_json()

    assert completed["flow"]["intent"] == "reauth"
    assert set(completed) == {
        "ok",
        "contract_version",
        "flow",
        "source",
        "recovered",
        "interrupted_pairs",
    }
    assert completed["recovered"] is False
    assert completed["source"]["account_label"] == "claude@example.test"
    assert completed["source"]["state"]["status"] == "standby"


def test_native_reauth_reuses_pending_flow_per_source(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_native0001",
        kind="subscription",
        vendor="anthropic",
        display_name="Claude subscription",
        protocol="anthropic",
        supply_channel="native_cli",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    payload = {"acknowledge_irreversible": True}

    first = asyncio.run(service.reauth_source(source.id, payload))["flow"]
    second = asyncio.run(service.reauth_source(source.id, payload))["flow"]

    assert second["flow_id"] == first["flow_id"]
    assert adapter.oauth_start_calls == [(source.id, "anthropic")]


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["native", "native_status_failure", "hub"])
@pytest.mark.parametrize("finish", ["ready", "unreadable", "timeout", "cancel"])
async def test_reauth_interruption_read_is_advisory(tmp_path, monkeypatch, branch, finish):
    """AUTH-SETUP-106, AUTH-SETUP-107, AUTH-SETUP-109: a blocked CLI home cannot own a login or the controller."""
    from core import folder_health
    from core.handlers.model_hub import service as hub
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc

    service, store, adapter = _service(tmp_path)
    model = "claude-opus-4-6"
    native = ModelHubSourceConfig(
        id="src_native0001", kind="subscription", vendor="anthropic", display_name="Native",
        protocol="anthropic", supply_channel="native_cli", billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id=model, provenance="manual")],
    )
    store.config.sources.append(native)
    _refresh_fixture_routes(store.config)
    target = native
    if branch == "hub":
        # The protected Agent uses only the native Source, not the login being repaired.
        target = replace(native, id="src_huboauth01", display_name="Hub", supply_channel="hub",
                         credential_ref="cred_hub_old", models=[])
        store.config.sources.append(target)
    elif branch == "native_status_failure":
        def fail_status(_flow_id):
            raise RuntimeError("completed status unavailable")

        adapter.completed_source_status = fail_status
    loop = asyncio.get_running_loop()

    def agents(backend):
        assert asyncio.get_running_loop() is loop
        return [("writer", model)] if backend == "claude" else []

    service.named_agents_override = agents
    flow_id = (await service.reauth_source(target.id, {"acknowledge_irreversible": True}))["flow"]["flow_id"]
    adapter.flows[flow_id] = replace(
        adapter.flows[flow_id], state="success", credential_ref="cred_hub_new" if branch == "hub" else None,
    )
    before = store.load().to_payload()
    entered, release = asyncio.Event(), threading.Event()
    workers = []
    settings = tmp_path / "settings.json"
    if finish != "unreadable":
        settings.write_text("{}", encoding="utf-8")

    read_text = type(settings).read_text

    def stalled_read(path, *args, **kwargs):
        if path == settings:
            workers.append(threading.current_thread())
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(4), "unrelated RPC could not run while the read was stalled"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(type(settings), "read_text", stalled_read)

    def read_settings(backend, source):
        assert (backend, source.id) == ("claude", native.id)
        return settings.read_text(encoding="utf-8") == "{}"

    async def short_read(root, operation, **kwargs):
        return await folder_health.read_folder(root, operation, timeout=0.15, **kwargs)

    service.native_source_ready = read_settings
    if finish == "timeout":
        monkeypatch.setattr(hub, "read_folder", short_read)

    async def status():
        try:
            return await dispatch_model_hub_rpc(service, "oauth_status", {"flow_id": flow_id})
        except ModelHubError as exc:
            assert branch == "native_status_failure" and exc.code == "discovery_failed"
            return exc.data

    pending = asyncio.create_task(status())
    retries = []
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if finish == "timeout":
            retries = [asyncio.create_task(status()) for _ in range(4)]
        other = dispatch_model_hub_rpc(service, "get_opencode_public_models", {})
        assert isinstance(await asyncio.wait_for(other, 2), dict)
        assert not pending.done() and not release.is_set()
        assert workers[0] is not threading.current_thread() and workers[0].is_alive()
        if finish == "cancel":
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert not service._mutation_lock.locked()
        else:
            if finish != "timeout":
                release.set()
            result = await asyncio.wait_for(pending, 2)
            gap = {"backend": "claude", "model_id": model, "agents": ["writer"]}
            assert (gap in result["interrupted_pairs"]) == (finish != "ready" or branch == "native_status_failure")
            if branch == "native_status_failure":
                assert store.load().sources[0].state.status == "error"
            else:
                assert result["flow"]["state"] == "success"
                assert result["source"]["state"]["status"] == "standby"
            if finish == "timeout":
                for retry in await asyncio.wait_for(asyncio.gather(*retries), 2):
                    assert retry["interrupted_pairs"] == result["interrupted_pairs"]
                assert not release.is_set()
        assert len(workers) == 1
        if finish in {"timeout", "cancel"}:
            assert workers[0].is_alive()
        snapshot = store.load().to_payload()
    finally:
        release.set()
        await asyncio.gather(pending, *retries, return_exceptions=True)
        if workers and workers[0] is not threading.current_thread():
            await asyncio.to_thread(workers[0].join, 2)
            assert not workers[0].is_alive()
    assert store.load().to_payload() == snapshot
    if finish == "timeout" and branch != "native_status_failure":
        assert (await status())["interrupted_pairs"] == result["interrupted_pairs"]
        assert len(workers) == 1
    if finish == "cancel":
        assert snapshot == before
        assert not service.oauth_flows.binding(flow_id).completed
        assert not adapter.revoked
        # Only another explicit poll can consume the still-owned receipt.
        if branch == "native_status_failure":
            del adapter.completed_source_status
        retried = await status()
        assert retried["flow"]["state"] == "success"
        assert service.oauth_flows.binding(flow_id).completed
        assert adapter.revoked == (["cred_hub_old"] if branch == "hub" else [])


def test_native_reauth_post_login_discovery_failure_reports_honest_gaps(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_native0001",
        kind="subscription",
        vendor="anthropic",
        display_name="Claude subscription",
        protocol="anthropic",
        supply_channel="native_cli",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    store.requested_model = lambda backend: ("claude-opus-4-6" if backend == "claude" else "")
    service.named_agents_override = lambda backend: ([("claude", "claude-opus-4-6")] if backend == "claude" else [])
    flow = asyncio.run(
        service.reauth_source(
            source.id,
            {"acknowledge_irreversible": True},
        )
    )["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
        }
    )

    def fail_completed_status(_flow_id):
        raise RuntimeError("new login cannot be inspected")

    adapter.completed_source_status = fail_completed_status
    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.oauth_status(flow["flow_id"]))

    assert exc_info.value.code == "discovery_failed"
    assert exc_info.value.data["interrupted_pairs"] == [
        {
            "backend": "claude",
            "model_id": "claude-opus-4-6",
            "agents": ["claude"],
        }
    ]
    assert store.config.sources[0].models == []
    assert store.config.sources[0].state.status == "error"


def test_native_reauth_registry_failure_keeps_irreversible_state_honest(
    tmp_path,
):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_native0001",
        kind="subscription",
        vendor="anthropic",
        display_name="Claude subscription",
        protocol="anthropic",
        supply_channel="native_cli",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)

    def fail_remember(*args, **kwargs):
        raise OSError("registry unavailable")

    service.oauth_flows.remember = fail_remember
    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            service.reauth_source(
                source.id,
                {"acknowledge_irreversible": True},
            )
        )

    assert exc_info.value.code == "engine_down"
    assert adapter.oauth_start_calls == [(source.id, "anthropic")]
    assert [model.id for model in store.config.sources[0].models] == ["claude-opus-4-6"]
    assert store.config.sources[0].state.status == "needs_action"
    assert adapter.cancelled == [next(iter(adapter.flows))]


def test_native_reauth_pre_boundary_failure_preserves_prior_supply(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_native0001",
        kind="subscription",
        vendor="anthropic",
        display_name="Claude subscription",
        protocol="anthropic",
        supply_channel="native_cli",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    before = json.dumps(
        store.config.to_payload(),
        sort_keys=True,
        separators=(",", ":"),
    )

    async def fail_before_logout(
        source_id,
        vendor,
        *,
        on_irreversible_start=None,
    ):
        flow = OAuthFlowState(
            **{
                **adapter._flow(source_id, "oaf_failed01").__dict__,
                "vendor": vendor,
                "state": "failed",
                "error_key": "settings.models.oauth.error.generic",
            }
        )
        adapter.flows[flow.flow_id] = flow
        return flow

    adapter.start_reauth = fail_before_logout
    result = asyncio.run(
        service.reauth_source(
            source.id,
            {"acknowledge_irreversible": True},
        )
    )

    assert result["flow"]["state"] == "failed"
    assert (
        json.dumps(
            store.config.to_payload(),
            sort_keys=True,
            separators=(",", ":"),
        )
        == before
    )


def test_native_reauth_logout_spawn_failure_restores_prior_supply(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_native0001",
        kind="subscription",
        vendor="anthropic",
        display_name="Claude subscription",
        protocol="anthropic",
        supply_channel="native_cli",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    before = json.dumps(
        store.config.to_payload(),
        sort_keys=True,
        separators=(",", ":"),
    )

    async def fail_logout_spawn(
        source_id,
        vendor,
        *,
        on_irreversible_start=None,
    ):
        assert on_irreversible_start is not None
        restore = on_irreversible_start()
        assert store.config.sources[0].state.status == "needs_action"
        assert restore is not None
        restore()
        flow = OAuthFlowState(
            **{
                **adapter._flow(source_id, "oaf_failed01").__dict__,
                "vendor": vendor,
                "state": "failed",
                "error_key": "settings.models.oauth.error.generic",
            }
        )
        adapter.flows[flow.flow_id] = flow
        return flow

    adapter.start_reauth = fail_logout_spawn
    result = asyncio.run(
        service.reauth_source(
            source.id,
            {"acknowledge_irreversible": True},
        )
    )

    assert result["flow"]["state"] == "failed"
    assert (
        json.dumps(
            store.config.to_payload(),
            sort_keys=True,
            separators=(",", ":"),
        )
        == before
    )


def _renewal_fixture(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01", kind="subscription", vendor="anthropic",
        display_name="Hub subscription", protocol="anthropic", supply_channel="hub",
        billing="monthly", credential_ref="cred_existing",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id="claude-opus-4-6", provenance="discovered")],
    )
    store.config.sources.append(source)
    return service, store, adapter, source


def _v8_renewal_fixture(tmp_path):
    from types import SimpleNamespace
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.state import EngineStateStore

    service, store, adapter, source = _renewal_fixture(tmp_path)
    grant_store = EngineStateStore(tmp_path / "engine")
    source.credential_ref = grant_store.bind_oauth_credential(source.id, source.vendor, "fixture.json")
    runtime = CLIProxyEngineAdapter(supervisor=SimpleNamespace(state_store=grant_store), state_store=grant_store)
    adapter.subscription_renewal_mark = runtime.subscription_renewal_mark
    return service, store, adapter, source


@pytest.mark.parametrize('writer', ['discovery', 'reauth', 'reauth_sync_failure'])
async def test_same_reason_health_write_after_test_admission_wins(tmp_path, writer):
    service, store, adapter, source = _renewal_fixture(tmp_path)
    source.models = [ModelHubModelConfig(id='fixture-model', provenance='manual')]
    source.state = (ModelHubSourceStateConfig(status='error', detail_key='models.source.error.unclassified')
                    if writer == 'discovery' else ModelHubSourceStateConfig(
                        status='needs_action', detail_key='models.source.needs_action.oauth_expired'))
    if writer == 'reauth_sync_failure':
        source.models.append(ModelHubModelConfig(id='old-model', provenance='discovered'))
    if writer.startswith('reauth'):
        flow = (await service.reauth_source(source.id, {'acknowledge_irreversible': True}))['flow']['flow_id']
        adapter.flows[flow] = replace(adapter.flows[flow], state='failed', channel='hub',
                                      retained_material_disposition=RetainedMaterialDisposition.FLOW_SOURCE_REF,
                                      retained_credential_ref=source.credential_ref)
    invoke = adapter.invoke
    async def competing_write(*args, **kwargs):
        handle = await invoke(*args, **kwargs)
        if writer == 'discovery':
            async def fail(*args, **kwargs):
                raise ModelHubError('discovery_failed')
            adapter.discover_models = fail
            with pytest.raises(ModelHubError, match='discovery_failed'):
                await service.refresh_source(source.id)
        elif writer == 'reauth_sync_failure':
            adapter.fail_sync = True
            with pytest.raises(ModelHubError, match='engine_down'):
                await service.oauth_status(flow)
            assert [m.id for m in store.config.sources[0].models] == ['fixture-model']
        else:
            await service.oauth_status(flow)
        return handle
    adapter.invoke = competing_write
    assert (await service.probe_source(source.id, {'model': 'fixture-model'}))['reachable']
    assert store.config.sources[0].state == source.state
    assert not [e for e in service.events.list() if e['kind'] == 'recover']


@pytest.mark.parametrize("initially_blocked", [False, True])
async def test_manual_pass_owns_grant_across_restart_and_snapshots(tmp_path, initially_blocked):
    from core.handlers.model_hub.adapter import SignInRequired
    from core.handlers.model_hub.capability_evidence import identity_digest

    service, store, adapter, source = _v8_renewal_fixture(tmp_path)
    report = SignInRequired("invalid_grant", None)
    reads = []

    async def read(bindings):
        reads.append(bindings)
        return {source.id: report} if report else {}

    adapter.subscription_sign_in_required = read
    if initially_blocked:
        assert (await service.read_sources())[0]["state"]["status"] == "needs_action"
    assert (await service.probe_source(source.id, {"model": source.models[0].id}))["reachable"]
    saved = store.config.sources[0]
    assert saved.manual_test_identity == identity_digest(saved)
    assert "manual_test_identity" not in service._source_creation_result(saved.to_payload())["source"]
    snapshot = store.config.to_payload()
    service, store, _ = _service(tmp_path, adapter)
    store.config = ModelHubConfig.from_payload(snapshot)
    for report in (None, SignInRequired("refresh_token_expired", service.now() - timedelta(minutes=1))):
        row, = await service.read_sources()
        assert row["state"]["status"] == "standby" and "manual_test_identity" not in row
    assert len(reads) == int(initially_blocked) + 2  # Both views check for dated terminal evidence.
    assert len([e for e in service.events.list() if e["kind"] == "recover"]) == int(initially_blocked)
    service._mark_source_unverified(store.config.sources[0])  # Same credential_ref, different generation.
    assert (await service.read_sources())[0]["state"]["status"] == "needs_action"


async def test_snapshot_started_before_pass_cannot_settle_after_it(tmp_path):
    from core.handlers.model_hub.adapter import SignInRequired

    service, store, adapter, source = _v8_renewal_fixture(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()

    async def stalled(_bindings):
        entered.set()
        await release.wait()
        return {source.id: SignInRequired("invalid_grant", None)}

    adapter.subscription_sign_in_required = stalled
    pending = asyncio.create_task(service.read_sources())
    await asyncio.wait_for(entered.wait(), 2)
    try:
        assert (await service.probe_source(source.id, {"model": source.models[0].id}))["reachable"]
    finally:
        release.set()
        rows = await pending
    assert rows[0]["state"]["status"] == "standby"
    assert not [e for e in service.events.list() if e["kind"] in {"needs_action", "recover"}]


@pytest.mark.parametrize("error", [OSError("full"), ModelHubError("config_recovery", status=409)])
async def test_manual_pass_save_refusal_then_retry(tmp_path, monkeypatch, error):
    from core.handlers.model_hub.adapter import SignInRequired

    service, store, adapter, source = _v8_renewal_fixture(tmp_path)
    service._mark_source_unverified(source)

    async def read(_bindings):
        return {source.id: SignInRequired("invalid_grant", service.now() - timedelta(minutes=1))}

    adapter.subscription_sign_in_required = read
    assert (await service.read_sources())[0]["state"]["status"] == "needs_action"
    before = store.config.to_payload()

    def refuse(*args, **kwargs):
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(store, "save", refuse)
        assert (await service.probe_source(source.id, {"model": source.models[0].id}))["reachable"]
    assert store.config.to_payload() == before
    assert not [e for e in service.events.list() if e["kind"] == "recover"]
    service, store, _ = _service(tmp_path, adapter)
    store.config = ModelHubConfig.from_payload(before)
    await service.refresh_source(source.id)
    assert (await service.read_sources())[0]["state"]["status"] == "needs_action"
    assert (await service.probe_source(source.id, {"model": source.models[0].id}))["reachable"]
    assert (await service.read_sources())[0]["state"]["status"] == "standby"
    assert store.config.sources[0].verification_pending is None
    assert len([e for e in service.events.list() if e["kind"] == "recover"]) == 1


def test_pass_proof_is_private_through_config_http_round_trip(tmp_path, monkeypatch):
    from config import paths
    from config.v2_config import V2Config
    from core.handlers.model_hub.service import V2ModelHubConfigStore
    from core.services.settings import default_config

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    service, _, _, first = _renewal_fixture(tmp_path)
    second = replace(first, id="src_untested02", credential_ref="cred_other")
    config = default_config()
    config.model_hub.sources = [first, second]
    config.save()
    service.store = V2ModelHubConfigStore()
    assert asyncio.run(service.probe_source(first.id, {"model": first.models[0].id}))["reachable"]
    path = paths.get_config_path()
    document = json.loads(path.read_bytes())
    proof = V2Config.load().model_hub.sources[0].manual_test_identity
    assert proof and document["model_hub_manual_test_proofs"] == {first.id: proof}
    assert "manual_test_identity" not in json.dumps(document["model_hub"])

    client = app.test_client()
    read = client.get("/api/config")
    assert read.status_code == 200 and proof not in json.dumps(read.get_json())
    body = read.get_json()
    assert "model_hub_manual_test_proofs" not in body
    body["model_hub_manual_test_proofs"] = {second.id: proof}  # Client cannot erase or forge private state.
    written = client.post("/api/config", json=body, headers=csrf_headers(client))
    assert written.status_code == 200 and proof not in json.dumps(written.get_json())
    assert json.loads(path.read_bytes())["model_hub_manual_test_proofs"] == {first.id: proof}
    assert [s.manual_test_identity for s in V2Config.load().model_hub.sources] == [proof, None]


async def test_unchanged_inventory_poll_between_admission_and_pass_does_not_fence_test(tmp_path):
    from core.handlers.model_hub.adapter import SignInRequired

    service, store, adapter, source = _v8_renewal_fixture(tmp_path)

    async def read(_bindings):
        return {source.id: SignInRequired("invalid_grant", service.now() - timedelta(minutes=1))}

    adapter.subscription_sign_in_required = read
    assert (await service.read_sources())[0]["state"]["status"] == "needs_action"
    invoke = adapter.invoke

    async def poll_after_admission(*args, **kwargs):
        handle = await invoke(*args, **kwargs)
        assert (await service.read_sources())[0]["state"]["status"] == "needs_action"
        return handle

    adapter.invoke = poll_after_admission
    assert (await service.probe_source(source.id, {"model": source.models[0].id}))["reachable"]
    assert store.config.sources[0].manual_test_identity
    assert (await service.read_sources())[0]["state"]["status"] == "standby"
    assert len([e for e in service.events.list() if e["kind"] == "recover"]) == 1


async def test_manual_pass_unreadable_migration_journal_after_admission(tmp_path, monkeypatch):
    service, store, adapter, source = _renewal_fixture(tmp_path)
    source.state = ModelHubSourceStateConfig(status="needs_action", detail_key="models.source.needs_action.oauth_expired")
    before = store.config.to_payload()
    invoke = adapter.invoke

    def refuse():
        raise OSError("fixture: unreadable journal")

    async def fail_after_admission(*args, **kwargs):
        handle = await invoke(*args, **kwargs)
        monkeypatch.setattr(service.migration_journal, "load", refuse)
        return handle

    adapter.invoke = fail_after_admission
    assert (await service.probe_source(source.id, {"model": source.models[0].id}))["reachable"]
    assert store.config.to_payload() == before
    assert not [e for e in service.events.list() if e["kind"] == "recover"]


async def test_inventory_write_io_error_does_not_hide_sources(tmp_path, monkeypatch):
    from core.handlers.model_hub.adapter import SignInRequired

    service, _, adapter, source = _v8_renewal_fixture(tmp_path)

    async def read(_bindings):
        return {source.id: SignInRequired("invalid_grant", None)}

    def refuse(*args):
        raise OSError("fixture: disk full")

    adapter.subscription_sign_in_required = read
    with monkeypatch.context() as patch:
        patch.setattr(adapter.subscription_renewal_mark.__self__.state_store, "_secure_write_json", refuse)
        assert (await service.read_sources())[0]["state"]["status"] == "standby"
    assert (await service.read_sources())[0]["state"]["status"] == "needs_action"


@pytest.mark.asyncio
async def test_sources_read_persists_engine_sign_in_required_and_reauth_clears_it(tmp_path):
    from core.handlers.model_hub.adapter import SignInRequired
    from core.handlers.model_hub.classification import ResolutionDecision
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc
    from vibe.model_hub_runtime.client import EngineClientError

    service, store, adapter, source = _v8_renewal_fixture(tmp_path)
    report = {}
    unsupported = False

    async def renewal(bindings):
        assert bindings == {source.id: ("anthropic", source.credential_ref)}
        if unsupported:
            raise EngineClientError("fixture v0-only engine", status_code=404)
        return report.copy()
    adapter.subscription_sign_in_required = renewal

    async def state():
        rows = await dispatch_model_hub_rpc(service, "list_sources", {})
        return next(row["state"] for row in rows if row["id"] == source.id)

    assert (await state())["status"] == "standby"
    unsupported = True
    assert (await state())["status"] == "standby"
    unsupported = False
    failure_at = datetime(2026, 7, 22, 18, tzinfo=timezone.utc)
    earlier = service._reserve_settlement_generation(source.id)
    report[source.id] = SignInRequired(provider_code="invalid_grant", occurred_at=failure_at)
    assert (await state())["detail_key"] == "models.source.needs_action.oauth_expired"
    await service._settle_fallback_source(
        source, ResolutionDecision("fallback", reason="credential_revoked"), backend="claude", model_id=source.models[0].id,
        settlement_generation=earlier,
    )
    assert store.load().sources[0].state.detail_key == "models.source.needs_action.oauth_expired"
    assert (await state())["status"] == "needs_action"
    # Listing CPA's local models, successfully or not, is not a sign-in. Inspect the
    # stored state directly so another Sources read cannot hide a temporary unblock.
    await service.refresh_source(source.id)
    assert store.load().sources[0].state.detail_key == "models.source.needs_action.oauth_expired"
    listing = adapter.discover_models
    async def failed_listing(*args, **kwargs):
        raise ModelHubError("discovery_failed", status=502)
    adapter.discover_models = failed_listing
    with pytest.raises(ModelHubError, match="discovery_failed"):
        await service.refresh_source(source.id)
    adapter.discover_models = listing
    assert store.load().sources[0].state.detail_key == "models.source.needs_action.oauth_expired"
    [event] = service.events.list()
    assert (event["reason"], event["provider_code"], event["ts"]) == ("credential_expired", "invalid_grant", failure_at.isoformat())
    unsupported = True  # Losing v8 support on restart cannot undo the durable transition.
    restarted, restarted_store, _ = _service(tmp_path, adapter)
    restarted_store.config = ModelHubConfig.from_payload(store.load().to_payload())
    service = restarted
    assert (await state())["status"] == "needs_action"
    await service.refresh_source(source.id)
    assert restarted_store.load().sources[0].state.detail_key == "models.source.needs_action.oauth_expired"
    flow = (await service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]["flow_id"]
    adapter.flows[flow] = replace(adapter.flows[flow], state="success", credential_ref=source.credential_ref)
    await service.oauth_status(flow)
    assert (await state())["status"] == "standby"


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [False, True])
async def test_legacy_expiry_keeps_listing_recovery_unless_v8_confirms_current_grant(tmp_path, confirmed):
    from core.handlers.model_hub.adapter import SignInRequired
    from vibe.model_hub_runtime.client import EngineClientError

    service, store, adapter, source = _v8_renewal_fixture(tmp_path)
    source.state = ModelHubSourceStateConfig(status="needs_action", detail_key="models.source.needs_action.oauth_expired")
    async def renewal(bindings):
        if confirmed:
            return {source.id: SignInRequired("invalid_grant", None)}
        raise EngineClientError("Not Found", status_code=404)
    adapter.subscription_sign_in_required = renewal
    await service.read_sources()
    await service.refresh_source(source.id)
    assert store.load().sources[0].state.status == ("needs_action" if confirmed else "standby")


@pytest.mark.asyncio
@pytest.mark.parametrize("same_handle", [True, False])
async def test_sources_read_discards_old_engine_report_across_reauth(tmp_path, same_handle):
    from core.handlers.model_hub.adapter import SignInRequired
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc

    service, _, adapter, source = _v8_renewal_fixture(tmp_path)
    new_ref = source.credential_ref if same_handle else "cred_replaced"
    observed, release = asyncio.Event(), asyncio.Event()

    async def renewal(bindings):
        observed.set()
        await release.wait()
        return {source.id: SignInRequired(provider_code="invalid_grant", occurred_at=None)}
    adapter.subscription_sign_in_required = renewal
    read = asyncio.create_task(dispatch_model_hub_rpc(service, "list_sources", {}))
    try:
        await asyncio.wait_for(observed.wait(), timeout=2)
        flow = (await service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]["flow_id"]
        adapter.flows[flow] = replace(adapter.flows[flow], state="success", credential_ref=new_ref)
        await service.oauth_status(flow)
    finally:
        release.set()
    [row] = await read
    assert row["state"]["status"] == "standby" and row["credential_generation"]
    assert not any(e["reason"] == "credential_expired" for e in service.events.list())


@pytest.mark.asyncio
@pytest.mark.parametrize("disposition", [
    RetainedMaterialDisposition.UNKNOWN,
    RetainedMaterialDisposition.FLOW_SOURCE_REF,
    RetainedMaterialDisposition.ORPHAN_REF,
])
async def test_late_failed_reauth_does_not_disable_the_renewed_source(tmp_path, disposition):
    service, store, adapter, source = _renewal_fixture(tmp_path)
    ack = {"acknowledge_irreversible": True}
    old = (await service.reauth_source(source.id, ack))["flow"]["flow_id"]
    orphan = disposition == RetainedMaterialDisposition.ORPHAN_REF
    retained = "cred_orphan" if orphan else (
        source.credential_ref if disposition == RetainedMaterialDisposition.FLOW_SOURCE_REF else None
    )
    adapter.orphan_cleanup_succeeds = True
    adapter.flows[old] = replace(
        adapter.flows[old], state="failed", retained_material_disposition=disposition, retained_credential_ref=retained,
    )
    # One poll has read A's outcome but hasn't settled it. A retry sees the
    # same failure and starts B, which can renew even behind the same handle.
    polled, resume = asyncio.Event(), asyncio.Event()
    status = adapter.oauth_status

    async def delayed_status(flow_id):
        flow = await status(flow_id)
        if not polled.is_set():
            polled.set()
            await resume.wait()
        return flow

    adapter.oauth_status = delayed_status
    late = asyncio.create_task(service.oauth_status(old))
    await polled.wait()
    async def deliver_old_poll():
        resume.set()
        with pytest.raises(ModelHubError, match="flow_not_found"):
            await late

    try:
        new = (await service.reauth_source(source.id, ack))["flow"]["flow_id"]
        ref = retained if orphan else (
            "cred_renewed" if disposition == RetainedMaterialDisposition.FLOW_SOURCE_REF else source.credential_ref
        )
        adapter.flows[new] = replace(adapter.flows[new], state="success", credential_ref=ref)
        if orphan:
            # B already has A's former handle, but sync hasn't bound it yet.
            await deliver_old_poll()
        await service.oauth_status(new)
        renewed = store.load().sources[0].to_payload()
        assert renewed["state"]["status"] == "standby"
        if not orphan:
            await deliver_old_poll()
    finally:
        resume.set()
        await asyncio.gather(late, return_exceptions=True)
    assert store.load().sources[0].to_payload() == renewed
    assert adapter.orphan_cleanup_calls == ([retained] if orphan else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_first", [False, True])
async def test_cold_catalog_fetch_cannot_hold_up_a_renewal(tmp_path, monkeypatch, fail_first):
    """MH-VIBEY-007: optional startup metadata does not own the renewal lock."""
    from core.handlers.model_hub.service import _cached_models_dev_catalog

    service, store, adapter, source = _renewal_fixture(tmp_path)
    service.models_dev_catalog = _cached_models_dev_catalog
    flow = (await service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]["flow_id"]
    adapter.flows[flow] = replace(adapter.flows[flow], state="success", credential_ref="cred_renewed")
    loop = asyncio.get_running_loop()
    ready, release = asyncio.Event(), threading.Event()
    attempts = 0

    def unavailable_catalog(_previous):
        nonlocal attempts
        attempts += 1
        if not fail_first or attempts > 1:
            loop.call_soon_threadsafe(ready.set)
            release.wait(5)
        raise OSError("catalog unavailable")

    monkeypatch.setattr("vibe.models_dev_catalog._fetch_catalog", unavailable_catalog)
    seed = asyncio.create_task(service.seed_vibey_supply())
    # Renew during a hung fetch, or after a failed prefetch once the seed has
    # either finished (correct) or started a second, hanging fetch (regression).
    seed.add_done_callback(lambda _: ready.set())
    try:
        await asyncio.wait_for(ready.wait(), 2)
        # The descriptions reader used inside supply mutations must not join
        # the foreground loader's cache lock either.
        descriptions = asyncio.to_thread(service._models_dev_descriptions, ["claude-opus-4-6"], ())
        assert await asyncio.wait_for(descriptions, 2) == {}
        await asyncio.wait_for(service.oauth_status(flow), 2)
        assert store.load().sources[0].credential_ref == "cred_renewed"
    finally:
        release.set()
        await seed
    assert attempts == 1


def test_hub_reauth_requires_acknowledgement_then_materializes(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(
            status="error",
            detail_key="models.source.error.unclassified",
        ),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
        credential_ref="cred_hub_old",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)

    for acknowledgement in ({}, {"acknowledge_irreversible": False}):
        with pytest.raises(ModelHubError) as exc_info:
            asyncio.run(service.reauth_source(source.id, acknowledgement))
        assert exc_info.value.code == "reauth_confirmation_required"
        assert adapter.oauth_start_calls == []

    flow = asyncio.run(
        service.reauth_source(
            source.id,
            {"acknowledge_irreversible": True},
        )
    )["flow"]
    assert flow["intent"] == "reauth"
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
            "credential_ref": "cred_hub_new",
        }
    )
    result = asyncio.run(service.oauth_status(flow["flow_id"]))

    assert result["recovered"] is True
    assert result["source"]["credential_ref"] == "cred_hub_new"
    assert result["source"]["state"]["status"] == "standby"
    assert "adopted_by" not in result
    assert adapter.revoked == ["cred_hub_old"]
    assert service.revocations.list() == []


def test_hub_reauth_replaces_pending_flow_unknown_to_restarted_adapter(
    tmp_path,
):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
        credential_ref="cred_hub_old",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    first = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]

    async def restarted_adapter_does_not_know_flow(_flow_id):
        raise RuntimeError("OAuth flow is unknown after restart")

    restarted_adapter = FakeAdapter()
    restarted_adapter.oauth_status = restarted_adapter_does_not_know_flow
    restarted = ModelHubService(
        store=store,
        adapter=restarted_adapter,
        events=BoundedEventLog(tmp_path / "restarted-events.json"),
        native_oauth_adapter=restarted_adapter,
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
    )
    second = asyncio.run(restarted.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]

    assert first["flow_id"] in adapter.flows
    assert second["flow_id"] in restarted_adapter.flows
    replacement_binding = restarted.oauth_flows.binding(second["flow_id"])
    assert replacement_binding is not None
    assert replacement_binding.source_id == source.id
    assert adapter.oauth_start_calls == [(source.id, "anthropic")]
    assert restarted_adapter.oauth_start_calls == [(source.id, "anthropic")]


def test_hub_reauth_refreshes_discovery_when_engine_reuses_credential_ref(
    tmp_path,
):
    service, store, adapter = _service(tmp_path)
    from core.handlers.model_hub.quota import SubscriptionQuotaError

    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(
            status="needs_action",
            detail_key="models.source.needs_action.oauth_expired",
        ),
        models=[
            ModelHubModelConfig(
                id="stale-entitlement",
                provenance="discovered",
            )
        ],
        credential_ref="cred_hub_reused",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    quota_reads = []

    async def subscription_quota(source_id, vendor, credential_ref):
        quota_reads.append(source_id)
        raise SubscriptionQuotaError("auth_expired")

    adapter.subscription_quota = subscription_quota
    assert asyncio.run(service.quota_summary())["sources"][0]["state"] == "auth_expired"

    flow = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
            "credential_ref": "cred_hub_reused",
        }
    )
    result = asyncio.run(service.oauth_status(flow["flow_id"]))
    # The same ref names a new grant: its quota is re-read, not held behind the old failure.
    asyncio.run(service.quota_summary())
    assert quota_reads == [source.id, source.id]

    assert result["recovered"] is True
    assert result["source"]["state"]["status"] == "standby"
    assert {model["id"] for model in result["source"]["models"]} == {
        "claude-opus-4-6",
        "claude-sonnet-4-6",
    }
    assert adapter.revoked == []
    assert service.revocations.list() == []


def test_completed_hub_reauth_blocks_recovery_before_discovery(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(
            status="needs_action",
            detail_key="models.source.needs_action.oauth_expired",
        ),
        models=[ModelHubModelConfig(id="stale-entitlement", provenance="discovered")],
        credential_ref="cred_hub_reused",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    flow = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
            "credential_ref": "cred_hub_reused",
        }
    )
    store.recovery = True

    with pytest.raises(ModelHubError) as error:
        asyncio.run(service.oauth_status(flow["flow_id"]))

    assert error.value.code == "config_recovery"
    assert adapter.secret_lengths == []
    assert store.config.sources[0].models[0].id == "stale-entitlement"


def test_concurrent_completed_hub_reauth_materializes_once(tmp_path):
    async def run_race():
        class BlockingDiscoveryAdapter(FakeAdapter):
            def __init__(self):
                super().__init__()
                self.discovery_calls = 0
                self.discovery_started = asyncio.Event()
                self.release_discovery = asyncio.Event()

            async def discover_models(
                self,
                vendor,
                protocol,
                base_url,
                credential_ref,
                *,
                start_engine=True,
            ):
                self.discovery_calls += 1
                if self.discovery_calls > 1:
                    raise ModelDiscoveryError("duplicate materialization")
                self.discovery_started.set()
                await self.release_discovery.wait()
                return (DiscoveredModel(id="claude-opus-4-6"),)

        store = MemoryStore()
        adapter = BlockingDiscoveryAdapter()
        service = ModelHubService(
            store=store,
            adapter=adapter,
            events=BoundedEventLog(tmp_path / "events.json"),
            native_oauth_adapter=adapter,
            oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
            revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
            now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
        )
        source = ModelHubSourceConfig(
            id="src_huboauth01",
            kind="subscription",
            vendor="anthropic",
            display_name="Hub subscription",
            protocol="anthropic",
            supply_channel="hub",
            billing="monthly",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[
                ModelHubModelConfig(
                    id="claude-opus-4-6",
                    provenance="discovered",
                )
            ],
            credential_ref="cred_hub_reused",
        )
        store.config.sources.append(source)
        _refresh_fixture_routes(store.config)

        flow = (await service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
        adapter.flows[flow["flow_id"]] = OAuthFlowState(
            **{
                **adapter.flows[flow["flow_id"]].__dict__,
                "state": "success",
                "credential_ref": "cred_hub_reused",
            }
        )

        first = asyncio.create_task(service.oauth_status(flow["flow_id"]))
        await adapter.discovery_started.wait()
        second = asyncio.create_task(service.oauth_status(flow["flow_id"]))
        await asyncio.sleep(0)
        adapter.release_discovery.set()
        results = await asyncio.gather(first, second)
        return results, service, store, adapter, flow["flow_id"]

    results, service, store, adapter, flow_id = asyncio.run(run_race())

    assert adapter.discovery_calls == 1
    assert results[0] == results[1]
    assert store.config.sources[0].state.status == "standby"
    binding = service.oauth_flows.binding(flow_id)
    assert binding is not None
    assert binding.completed is True


@pytest.mark.parametrize(
    ("terminal_state", "disposition", "retained_credential_ref"),
    [
        (
            "failed",
            RetainedMaterialDisposition.FLOW_SOURCE_REF,
            "cred_hub_existing",
        ),
        ("failed", RetainedMaterialDisposition.UNKNOWN, None),
        ("cancelled", RetainedMaterialDisposition.UNKNOWN, None),
    ],
)
@pytest.mark.parametrize("entrypoint", ["status", "submit"])
def test_hub_reauth_irreversible_dispositions_fail_closed(
    tmp_path,
    terminal_state,
    disposition,
    retained_credential_ref,
    entrypoint,
):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            ),
            ModelHubModelConfig(
                id="manual-model",
                provenance="manual",
            ),
        ],
        credential_ref="cred_hub_existing",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    quota_reads = []

    async def subscription_quota(source_id, vendor, credential_ref):
        quota_reads.append(source_id)
        return {"plan": None, "windows": []}

    adapter.subscription_quota = subscription_quota
    assert asyncio.run(service.quota_summary())["sources"][0]["state"] == "ok"
    flow = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": terminal_state,
            "error_key": ("models.oauth.binding_failed" if terminal_state == "failed" else None),
            "channel": "hub",
            "retained_material_disposition": disposition,
            "retained_credential_ref": retained_credential_ref,
        }
    )

    if entrypoint == "status":
        result = asyncio.run(service.oauth_status(flow["flow_id"]))
    else:

        async def return_terminal(_flow_id, _value):
            return adapter.flows[flow["flow_id"]]

        adapter.submit_oauth = return_terminal
        result = asyncio.run(
            service.oauth_submit(
                {
                    "flow_id": flow["flow_id"],
                    "value": "oauth-code",
                }
            )
        )

    assert result["flow"]["state"] == terminal_state
    persisted = store.config.sources[0]
    assert persisted.credential_ref == "cred_hub_existing"
    assert [model.id for model in persisted.models] == ["manual-model"]
    assert persisted.state.status == "needs_action"
    assert persisted.state.detail_key == "models.source.needs_action.oauth_expired"
    assert adapter.revoked == []
    assert adapter.orphan_cleanup_calls == []
    assert service.revocations.list() == []
    # The fail-closed grant does not keep its pre-failure quota reading inside the refresh window.
    asyncio.run(service.quota_summary())
    assert quota_reads == [source.id, source.id]


@pytest.mark.parametrize(
    "disposition",
    [RetainedMaterialDisposition.FLOW_SOURCE_REF, RetainedMaterialDisposition.UNKNOWN],
)
def test_hub_reauth_fail_closed_syncs_the_pruned_binding(tmp_path, disposition):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(id="claude-opus-4-6", provenance="discovered"),
            ModelHubModelConfig(id="manual-model", provenance="manual"),
        ],
        credential_ref="cred_hub_existing",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    flow = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "failed",
            "error_key": "models.oauth.binding_failed",
            "channel": "hub",
            "retained_material_disposition": disposition,
            "retained_credential_ref": (
                source.credential_ref if disposition == RetainedMaterialDisposition.FLOW_SOURCE_REF else None
            ),
        }
    )
    service._engine_synced = True
    adapter.synced.clear()

    asyncio.run(service.oauth_status(flow["flow_id"]))

    assert len(adapter.synced) == 1
    synced = {binding.source_id: binding for binding in adapter.synced[0]}
    assert synced[source.id].model_ids == ("manual-model",)


@pytest.mark.parametrize(
    "disposition",
    [
        RetainedMaterialDisposition.NONE,
        RetainedMaterialDisposition.FOREIGN_SOURCE_REF,
    ],
)
def test_failed_hub_reauth_non_owned_material_preserves_prior_state(
    tmp_path,
    disposition,
):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            ),
            ModelHubModelConfig(
                id="manual-model",
                provenance="manual",
            ),
        ],
        credential_ref="cred_hub_existing",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    flow = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "failed",
            "error_key": "models.oauth.binding_failed",
            "channel": "hub",
            "retained_material_disposition": disposition,
            "retained_credential_ref": None,
        }
    )
    before = json.dumps(
        store.config.to_payload(),
        sort_keys=True,
        separators=(",", ":"),
    )

    result = asyncio.run(service.oauth_status(flow["flow_id"]))

    assert result["flow"]["state"] == "failed"
    assert (
        json.dumps(
            store.config.to_payload(),
            sort_keys=True,
            separators=(",", ":"),
        )
        == before
    )
    assert adapter.revoked == []
    assert adapter.orphan_cleanup_calls == []
    assert service.revocations.list() == []


def test_failed_hub_reauth_orphan_is_journaled_and_retried_by_ref(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
        credential_ref="cred_hub_existing",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    flow = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "failed",
            "error_key": "models.oauth.binding_failed",
            "channel": "hub",
            "retained_material_disposition": RetainedMaterialDisposition.ORPHAN_REF,
            "retained_credential_ref": "cred_hub_orphan",
        }
    )
    before = json.dumps(
        store.config.to_payload(),
        sort_keys=True,
        separators=(",", ":"),
    )

    result = asyncio.run(service.oauth_status(flow["flow_id"]))

    assert result["flow"]["state"] == "failed"
    assert (
        json.dumps(
            store.config.to_payload(),
            sort_keys=True,
            separators=(",", ":"),
        )
        == before
    )
    assert adapter.revoked == []
    assert adapter.orphan_cleanup_calls == ["cred_hub_orphan"]
    pending = service.revocations.list()
    assert [(entry.source_id, entry.credential_ref, entry.operation) for entry in pending] == [
        (
            source.id,
            "cred_hub_orphan",
            "cleanup_orphaned_oauth_material",
        )
    ]

    restarted_adapter = FakeAdapter()
    restarted_adapter.orphan_cleanup_succeeds = True
    restarted = ModelHubService(
        store=store,
        adapter=restarted_adapter,
        events=BoundedEventLog(tmp_path / "restarted-events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "restarted-oauth-flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
    )

    asyncio.run(restarted._ensure_engine_synced())

    assert restarted_adapter.orphan_cleanup_calls == ["cred_hub_orphan"]
    assert restarted.revocations.list() == []


def test_failed_hub_create_orphan_is_journaled_before_flow_can_be_forgotten(
    tmp_path,
):
    service, _, adapter = _service(tmp_path)
    flow = asyncio.run(
        service.oauth_start(
            {
                "vendor": "anthropic",
                "channel": "hub",
            }
        )
    )["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "failed",
            "error_key": "models.oauth.binding_failed",
            "channel": "hub",
            "retained_material_disposition": RetainedMaterialDisposition.ORPHAN_REF,
            "retained_credential_ref": "cred_create_orphan",
        }
    )

    result = asyncio.run(service.oauth_status(flow["flow_id"]))

    assert result["flow"]["state"] == "failed"
    assert adapter.orphan_cleanup_calls == ["cred_create_orphan"]
    assert [(entry.source_id, entry.credential_ref, entry.operation) for entry in service.revocations.list()] == [
        (
            flow["source_id"],
            "cred_create_orphan",
            "cleanup_orphaned_oauth_material",
        )
    ]

    asyncio.run(service.oauth_cancel(flow["flow_id"]))

    assert service.oauth_flows.binding(flow["flow_id"]) is None
    assert service.revocations.list()


def test_completed_orphan_cleanup_replay_clears_surviving_service_journal(
    tmp_path,
):
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.state import EngineStateStore

    class Client:
        def management_request(
            self,
            method,
            path,
            *,
            query=None,
            payload=None,
            timeout=None,
        ):
            if (method, path) == ("GET", "/auth-files"):
                return {
                    "files": [{
                        "id": "claude-account",
                        "auth_index": "claude-account",
                        "name": auth_file.name,
                        "provider": "claude",
                    }]
                }
            assert (method, path) == ("DELETE", "/auth-files")
            return {"status": "ok"}

    class Supervisor:
        def __init__(self, client):
            self._client = client

        def client_if_running(self):
            return self._client

        def with_engine_excluded(self, operation):
            return operation(self._client)

    class RuntimeCleanupAdapter(FakeAdapter):
        def __init__(self, runtime_adapter):
            super().__init__()
            self.runtime_adapter = runtime_adapter

        async def cleanup_orphaned_oauth_material(self, credential_ref):
            self.orphan_cleanup_calls.append(credential_ref)
            return await self.runtime_adapter.cleanup_orphaned_oauth_material(credential_ref)

    state = EngineStateStore(tmp_path / "runtime-state")
    state.prepare_instance("install-1")
    auth_file = state.auth_dir / "claude-account.json"
    credential_ref = state.bind_oauth_credential(
        "src_pending01",
        "anthropic",
        auth_file.name,
    )
    state._secure_write_json(
        auth_file,
        {
            "type": "claude",
            "prefix": state.credential_metadata(credential_ref)["prefix"],
        },
    )
    runtime_adapter = CLIProxyEngineAdapter(
        supervisor=Supervisor(Client()),  # type: ignore[arg-type]
        state_store=state,
    )
    journal = CredentialRevocationJournal(tmp_path / "revocations.json")
    journal.add(
        "src_pending01",
        credential_ref,
        operation="cleanup_orphaned_oauth_material",
    )

    assert asyncio.run(runtime_adapter.cleanup_orphaned_oauth_material(credential_ref)) is True
    assert journal.list()

    adapter = RuntimeCleanupAdapter(runtime_adapter)
    service = ModelHubService(
        store=MemoryStore(),
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth-flows.json"),
        revocations=journal,
    )

    asyncio.run(service._ensure_engine_synced())

    assert adapter.orphan_cleanup_calls == [credential_ref]
    assert journal.list() == []


@pytest.mark.parametrize(
    ("disposition", "retained_credential_ref", "expected_revoked"),
    [
        (
            RetainedMaterialDisposition.FLOW_SOURCE_REF,
            "cred_create_flow",
            ["cred_create_flow"],
        ),
        (RetainedMaterialDisposition.NONE, None, []),
        (RetainedMaterialDisposition.FOREIGN_SOURCE_REF, None, []),
        (RetainedMaterialDisposition.UNKNOWN, None, []),
    ],
)
def test_failed_hub_create_consumes_known_ref_without_fabricating_source_state(
    tmp_path,
    disposition,
    retained_credential_ref,
    expected_revoked,
):
    service, store, adapter = _service(tmp_path)
    flow = asyncio.run(
        service.oauth_start(
            {
                "vendor": "anthropic",
                "channel": "hub",
            }
        )
    )["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "failed",
            "error_key": "models.oauth.binding_failed",
            "channel": "hub",
            "retained_material_disposition": disposition,
            "retained_credential_ref": retained_credential_ref,
        }
    )

    result = asyncio.run(service.oauth_status(flow["flow_id"]))

    assert result["flow"]["state"] == "failed"
    assert store.config.sources == []
    assert adapter.revoked == expected_revoked
    assert adapter.orphan_cleanup_calls == []
    assert service.revocations.list() == []


def test_failed_hub_create_keeps_flow_when_ref_cleanup_is_not_durable(tmp_path):
    service, store, adapter = _service(tmp_path)
    flow = asyncio.run(
        service.oauth_start(
            {
                "vendor": "anthropic",
                "channel": "hub",
            }
        )
    )["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "failed",
            "error_key": "models.oauth.binding_failed",
            "channel": "hub",
            "retained_material_disposition": RetainedMaterialDisposition.FLOW_SOURCE_REF,
            "retained_credential_ref": "cred_create_flow",
        }
    )

    def fail_journal_write(*_args, **_kwargs):
        raise OSError("journal is unavailable")

    async def fail_revocation(credential_ref):
        adapter.revoked.append(credential_ref)
        raise RuntimeError("engine is unavailable")

    service.revocations.add = fail_journal_write
    adapter.revoke_credential = fail_revocation

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.oauth_status(flow["flow_id"]))

    assert exc_info.value.code == "engine_down"
    assert store.config.sources == []
    assert adapter.revoked == ["cred_create_flow"]
    assert service.revocations.list() == []
    assert service.oauth_flows.binding(flow["flow_id"]) is not None


def _make_ref_cleanup_non_durable(service, adapter):
    def fail_journal_write(*_args, **_kwargs):
        raise OSError("journal is unavailable")

    async def fail_revocation(credential_ref):
        adapter.revoked.append(credential_ref)
        raise RuntimeError("engine is unavailable")

    service.revocations.add = fail_journal_write
    adapter.revoke_credential = fail_revocation


def test_unbound_hub_start_fails_when_ref_cleanup_is_not_durable(tmp_path):
    service, _, adapter = _service(tmp_path)
    start_oauth = adapter.start_oauth

    async def start_foreign_flow_with_material(source_id, vendor):
        flow = await start_oauth(source_id, vendor)
        return OAuthFlowState(
            **{
                **flow.__dict__,
                "source_id": "src_foreign001",
                "credential_ref": "cred_unbound_flow",
            }
        )

    adapter.start_oauth = start_foreign_flow_with_material
    _make_ref_cleanup_non_durable(service, adapter)

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.oauth_start({"vendor": "anthropic", "channel": "hub"}))

    assert exc_info.value.code == "engine_down"
    assert adapter.revoked == ["cred_unbound_flow"]
    assert service.revocations.list() == []


def test_failed_hub_oauth_source_creation_keeps_flow_when_ref_cleanup_is_not_durable(
    tmp_path,
):
    service, store, adapter = _service(tmp_path)
    flow = asyncio.run(service.oauth_start({"vendor": "anthropic", "channel": "hub"}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
            "credential_ref": "cred_oauth_rollback",
        }
    )
    adapter.fail_sync = True
    _make_ref_cleanup_non_durable(service, adapter)

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            _create_source(
                service,
                {
                    "kind": "subscription",
                    "vendor": "anthropic",
                    "display_name": "Rollback subscription",
                    "supply_channel": "hub",
                    "oauth_flow_ref": flow["flow_id"],
                },
            )
        )

    assert exc_info.value.code == "engine_down"
    assert adapter.revoked == ["cred_oauth_rollback"]
    assert store.config.sources == []
    assert service.revocations.list() == []
    assert service.oauth_flows.channel(flow["flow_id"]) == "hub"


def test_cancelled_hub_oauth_source_creation_fails_when_ref_cleanup_is_not_durable(
    tmp_path,
):
    service, store, adapter = _service(tmp_path)
    flow = asyncio.run(service.oauth_start({"vendor": "anthropic", "channel": "hub"}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
            "credential_ref": "cred_oauth_cancelled",
        }
    )
    _make_ref_cleanup_non_durable(service, adapter)

    async def scenario():
        observing = asyncio.Event()

        async def blocked_observation(*_args, **_kwargs):
            observing.set()
            await asyncio.Event().wait()

        adapter.observe_source = blocked_observation
        task = asyncio.create_task(
            _create_source(
                service,
                {
                    "kind": "subscription",
                    "vendor": "anthropic",
                    "display_name": "Cancelled subscription",
                    "supply_channel": "hub",
                    "oauth_flow_ref": flow["flow_id"],
                },
            )
        )
        await observing.wait()
        task.cancel()
        with pytest.raises(ModelHubError) as exc_info:
            await task
        return exc_info.value

    refusal = asyncio.run(scenario())

    assert (refusal.code, refusal.status) == ("engine_down", 503)
    assert adapter.revoked == ["cred_oauth_cancelled"]
    assert store.config.sources == []
    assert service.revocations.list() == []


def test_orphaned_hub_reauth_fails_when_ref_cleanup_is_not_durable(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id="claude-opus-4-6", provenance="discovered")],
        credential_ref="cred_hub_old",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    flow = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    with pytest.raises(ModelHubError) as delete_refusal:
        asyncio.run(service.delete_source(source.id))
    asyncio.run(
        service.delete_source(
            source.id,
            force=True,
            confirmed_remove_hops=delete_refusal.value.data["would_remove_hops"],
            confirmed_interruptions=delete_refusal.value.data["would_interrupt"],
        )
    )
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
            "credential_ref": "cred_hub_orphan",
        }
    )
    _make_ref_cleanup_non_durable(service, adapter)

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.oauth_status(flow["flow_id"]))

    assert exc_info.value.code == "engine_down"
    assert adapter.revoked[-1] == "cred_hub_orphan"
    assert service.revocations.list() == []


@pytest.mark.parametrize(
    ("terminal_state", "disposition", "retained_credential_ref"),
    [
        (
            "failed",
            RetainedMaterialDisposition.FLOW_SOURCE_REF,
            "cred_hub_existing",
        ),
        ("cancelled", RetainedMaterialDisposition.UNKNOWN, None),
    ],
)
def test_hub_reauth_retry_materializes_pending_flow(
    tmp_path,
    terminal_state,
    disposition,
    retained_credential_ref,
):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            ),
            ModelHubModelConfig(
                id="manual-model",
                provenance="manual",
            ),
        ],
        credential_ref="cred_hub_existing",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    first = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    adapter.flows[first["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[first["flow_id"]].__dict__,
            "state": terminal_state,
            "error_key": ("models.oauth.binding_failed" if terminal_state == "failed" else None),
            "channel": "hub",
            "retained_material_disposition": disposition,
            "retained_credential_ref": retained_credential_ref,
        }
    )

    second = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]

    persisted = store.config.sources[0]
    assert [model.id for model in persisted.models] == ["manual-model"]
    assert persisted.state.status == "needs_action"
    assert persisted.state.detail_key == "models.source.needs_action.oauth_expired"
    assert service.oauth_flows.binding(first["flow_id"]) is None
    replacement = service.oauth_flows.binding(second["flow_id"])
    assert replacement is not None
    assert replacement.recovered is True


@pytest.mark.parametrize("registry_failure", ["missing", "unwritable"])
def test_hub_reauth_returns_terminal_tail_when_registry_completion_fails(
    tmp_path,
    registry_failure,
):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
        credential_ref="cred_hub_reused",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    flow = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
            "credential_ref": "cred_hub_reused",
        }
    )
    original_complete = service.oauth_flows.complete
    completion_calls = 0

    def fail_registry_complete(*args, **kwargs):
        nonlocal completion_calls
        completion_calls += 1
        if registry_failure == "unwritable":
            raise OSError("registry unavailable")
        if completion_calls == 1:
            service.oauth_flows.path.unlink()
        return original_complete(*args, **kwargs)

    service.oauth_flows.complete = fail_registry_complete
    result = asyncio.run(service.oauth_status(flow["flow_id"]))

    assert result["flow"]["state"] == "success"
    assert result["source"]["state"]["status"] == "standby"
    assert result["recovered"] is False
    assert result["interrupted_pairs"] == []
    assert completion_calls == (2 if registry_failure == "missing" else 1)


@pytest.mark.parametrize("failure", ["discovery", "sync"])
def test_failed_same_handle_hub_reauth_requires_user_action(
    tmp_path,
    failure,
):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
        credential_ref="cred_hub_reused",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    flow = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
            "credential_ref": "cred_hub_reused",
        }
    )

    async def fail_discovery(vendor, protocol, base_url, credential_ref, *, start_engine=True):
        raise ModelDiscoveryError("safe discovery failure")

    if failure == "discovery":
        adapter.discover_models = fail_discovery
    else:
        adapter.fail_sync = True
    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.oauth_status(flow["flow_id"]))

    assert exc_info.value.code == ("discovery_failed" if failure == "discovery" else "engine_down")
    persisted = store.config.sources[0]
    assert persisted.credential_ref == "cred_hub_reused"
    # The material behind the reused ref may be the new grant's, so the Source leaves the earlier grant's identity.
    assert persisted.credential_generation is not None and persisted.verification_pending == persisted.credential_generation
    assert persisted.models == []
    assert persisted.state.status == "needs_action"
    assert persisted.state.detail_key == "models.source.needs_action.oauth_expired"
    assert adapter.revoked == []
    assert service.revocations.list() == []
    assert service.oauth_flows.binding(flow["flow_id"]) is None


def test_failed_zero_model_subscription_retains_omission_from_restart_projection(tmp_path):
    class StrictProjectionAdapter(FakeAdapter):
        async def sync_sources(self, bindings):
            assert all(binding.model_ids for binding in bindings)
            await super().sync_sources(bindings)

    service, store, adapter = _service(tmp_path)
    failed = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Failed Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(
            status="needs_action",
            detail_key="models.source.needs_action.oauth_expired",
        ),
        models=[],
        credential_ref="cred_hub_reused",
    )
    healthy = ModelHubSourceConfig(
        id="src_hubhealthy01",
        kind="api_key",
        vendor="anthropic",
        display_name="Healthy Hub source",
        protocol="anthropic",
        supply_channel="hub",
        billing="metered",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
        credential_ref="cred_hub_healthy",
    )
    store.config.sources = [failed, healthy]
    _refresh_fixture_routes(store.config)
    restarted_adapter = StrictProjectionAdapter()
    restarted = ModelHubService(
        store=store,
        adapter=restarted_adapter,
        events=BoundedEventLog(tmp_path / "restarted-events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "restarted-oauth-flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "restarted-revocations.json"),
        now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
    )

    resolved = asyncio.run(
        restarted.resolve(
            backend="claude",
            model_id="claude-opus-4-6",
            request={},
        )
    )

    assert resolved.source_id == healthy.id
    assert [tuple(binding.source_id for binding in batch) for batch in restarted_adapter.synced] == [(healthy.id,)]
    assert adapter.synced == []


def test_restart_reconciles_revocation_without_runnable_supply(tmp_path):
    store = MemoryStore()
    journal_path = tmp_path / "revocations.json"
    journal = CredentialRevocationJournal(journal_path)
    journal.add("src_deleted0001", "cred_pending_old")
    adapter = FakeAdapter()
    restarted = ModelHubService(
        store=store,
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "restarted-events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "restarted-oauth-flows.json"),
        revocations=CredentialRevocationJournal(journal_path),
        now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
    )

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            restarted.resolve(
                backend="claude",
                model_id="claude-opus-4-6",
                request={},
            )
        )

    assert exc_info.value.code == "mapping_target_unavailable"
    assert adapter.synced == [()]
    assert adapter.revoked == ["cred_pending_old"]
    assert restarted.revocations.list() == []


def test_failed_hub_reauth_preserves_prior_source_and_revokes_replacement(
    tmp_path,
):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
        credential_ref="cred_hub_old",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    flow = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
            "credential_ref": "cred_hub_new",
        }
    )
    before = json.dumps(
        store.config.to_payload(),
        sort_keys=True,
        separators=(",", ":"),
    )

    async def fail_discovery(vendor, protocol, base_url, credential_ref, *, start_engine=True):
        raise ModelDiscoveryError("safe discovery failure")

    adapter.discover_models = fail_discovery
    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.oauth_status(flow["flow_id"]))

    assert exc_info.value.code == "discovery_failed"
    assert (
        json.dumps(
            store.config.to_payload(),
            sort_keys=True,
            separators=(",", ":"),
        )
        == before
    )
    assert adapter.revoked == ["cred_hub_new"]
    assert service.oauth_flows.binding(flow["flow_id"]) is None


def test_completed_hub_reauth_revokes_replacement_after_source_disappears(
    tmp_path,
):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
        credential_ref="cred_hub_old",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    flow = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    with pytest.raises(ModelHubError) as delete_refusal:
        asyncio.run(service.delete_source(source.id))
    asyncio.run(
        service.delete_source(
            source.id,
            force=True,
            confirmed_remove_hops=delete_refusal.value.data["would_remove_hops"],
            confirmed_interruptions=delete_refusal.value.data["would_interrupt"],
        )
    )
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
            "credential_ref": "cred_hub_orphan",
        }
    )

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.oauth_status(flow["flow_id"]))

    assert exc_info.value.code == "source_not_found"
    assert adapter.revoked == ["cred_hub_old", "cred_hub_orphan"]
    assert service.revocations.list() == []
    assert service.oauth_flows.binding(flow["flow_id"]) is None
    with pytest.raises(ModelHubError) as repeated:
        asyncio.run(service.oauth_status(flow["flow_id"]))
    assert repeated.value.code == "flow_not_found"


def test_failed_hub_reauth_rolls_back_when_old_journal_cleanup_fails(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            )
        ],
        credential_ref="cred_hub_old",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    flow = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
            "credential_ref": "cred_hub_new",
        }
    )
    before = json.dumps(
        store.config.to_payload(),
        sort_keys=True,
        separators=(",", ":"),
    )
    original_remove = service.revocations.remove

    def fail_old_journal_cleanup(source_id, credential_ref):
        if credential_ref == "cred_hub_old":
            raise OSError("journal cleanup failed")
        return original_remove(source_id, credential_ref)

    service.revocations.remove = fail_old_journal_cleanup
    adapter.fail_sync = True

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.oauth_status(flow["flow_id"]))

    assert exc_info.value.code == "engine_down"
    assert (
        json.dumps(
            store.config.to_payload(),
            sort_keys=True,
            separators=(",", ":"),
        )
        == before
    )
    assert adapter.revoked == ["cred_hub_new"]
    assert service.oauth_flows.binding(flow["flow_id"]) is None


def test_credential_inventory_narrowing_guards_lost_automatic_supply(
    monkeypatch,
    tmp_path,
):
    service, store, adapter = _service(tmp_path)
    provision_count = 0

    async def provision(vendor, protocol, secret, base_url):
        nonlocal provision_count
        provision_count += 1
        adapter.secret_lengths.append(len(secret))
        return f"cred_route_{provision_count}"

    adapter.provision_credential = provision
    created = asyncio.run(
        service.create_source(
            {
                "kind": "api_key",
                "vendor": "anthropic",
                "display_name": "Guarded source",
                "key": "sk-original-route-key",
            }
        )
    )["source"]
    store.requested_model = lambda backend: ("claude-opus-4-6" if backend == "claude" else "")
    service.named_agents_override = lambda backend: ([("claude", "claude-opus-4-6")] if backend == "claude" else [])

    async def discover_narrower(vendor, protocol, base_url, credential_ref, *, start_engine=True):
        return (DiscoveredModel(id="replacement-only-model"),)

    adapter.discover_models = discover_narrower
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    headers = csrf_headers(client, base_url)
    request_body = {"key": "sk-narrower-route-key"}

    before_routes = store.config.agents["claude"].to_payload()["routes"]
    response = client.put(
        f"/api/models/sources/{created['id']}/credential",
        json=request_body,
        headers=headers,
        base_url=base_url,
    )

    assert response.status_code == 409
    refusal = response.get_json()
    assert {gap["model_id"] for gap in refusal["would_interrupt"]} == {
        "claude-opus-4-6", "opus", "opus[1m]", "claude-sonnet-4-6", "sonnet", "sonnet[1m]",
    }
    response = client.put(
        f"/api/models/sources/{created['id']}/credential",
        json={**request_body, "force": True, **{
            key: refusal[key] for key in ("would_remove_hops", "would_interrupt")
        }}, headers=headers, base_url=base_url,
    )
    assert response.status_code == 200
    committed = response.get_json()
    assert committed["removed_hops"] == refusal["would_remove_hops"]
    assert committed["interrupted"] == refusal["would_interrupt"]
    assert committed["source"]["credential_ref"] == "cred_route_3"
    assert store.config.agents["claude"].to_payload()["routes"] == before_routes
    chain = service.agent_chain("claude", "claude-opus-4-6")
    assert chain["current"] is chain["route_origin"] is None
    assert chain["chain"] == []
    assert adapter.revoked == ["cred_test001", "cred_route_2", "cred_route_1"]


def test_failed_hub_oauth_source_creation_revokes_credential(tmp_path):
    service, store, adapter = _service(tmp_path)
    flow = asyncio.run(service.oauth_start({"vendor": "anthropic", "channel": "hub"}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
            "credential_ref": "cred_oauth_rollback",
        }
    )
    adapter.fail_sync = True

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            _create_source(
                service,
                {
                    "kind": "subscription",
                    "vendor": "anthropic",
                    "display_name": "Rollback subscription",
                    "supply_channel": "hub",
                    "oauth_flow_ref": flow["flow_id"],
                },
            )
        )

    assert exc_info.value.code == "engine_down"
    assert exc_info.value.__cause__ is None
    assert adapter.revoked == ["cred_oauth_rollback"]
    assert store.config.sources == []
    assert service.oauth_flows.channel(flow["flow_id"]) is None


def test_completed_hub_oauth_persists_only_a_response_proven_protocol(tmp_path):
    service, store, adapter = _service(tmp_path)
    flow = asyncio.run(service.oauth_start({"vendor": "openai", "channel": "hub"}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
            "credential_ref": "cred_oauth_proven",
        }
    )
    adapter.observation = SourceObservation(
        outcome=ObservationOutcome.OBSERVED,
        reachable=True,
        authenticated=True,
        protocol="openai_chat",
        discovery=ObservationDiscovery.SUCCEEDED,
        models=(DiscoveredModel(id="gpt-5.6-sol"),),
    )

    result = asyncio.run(service.oauth_status(flow["flow_id"]))

    assert result["source"]["protocol"] == "openai_chat"
    assert store.config.sources[0].protocol == "openai_chat"
    assert store.config.sources[0].credential_ref == "cred_oauth_proven"
    assert store.config.sources[0].models[0].reasoning_efforts == ["low", "medium", "high", "xhigh", "max"]
    assert (
        store.config.sources[0].models[0].reasoning_efforts_source
        == "catalog"
    )
    assert adapter.observed_protocol_orders == [MODEL_PROTOCOLS]
    assert adapter.revoked == []


@pytest.mark.asyncio
async def test_settings_and_onboarding_creates_append_even_after_removal(tmp_path):
    """Both UIs use the same create-key and OAuth completion endpoints."""
    service, store, adapter = _service(tmp_path)

    async def sign_in():
        flow = (await service.oauth_start({"vendor": "anthropic", "channel": "hub"}))["flow"]["flow_id"]
        adapter.flows[flow] = replace(adapter.flows[flow], state="success", credential_ref=f"cred_{flow}")
        return (await service.oauth_status(flow))["source"]["id"]

    first = await sign_in()
    key = (await service.create_source({
        "kind": "api_key", "vendor": "anthropic", "key": "fixture-key",
    }))["source"]["id"]
    for backend in ("claude", "opencode", "vibey"):
        assert store.config.effective_source_order(backend) == [first, key]

    with pytest.raises(ModelHubError) as guard:
        await service.delete_source(first)
    await service.delete_source(
        first, force=True, confirmed_remove_hops=guard.value.data["would_remove_hops"],
        confirmed_interruptions=guard.value.data["would_interrupt"],
    )
    again = await sign_in()
    assert again != first
    for backend in ("claude", "opencode", "vibey"):
        assert service.get_agent_sources(backend)["sources"]["order"] == [key, again]
    chain = service.agent_chain("claude", "claude-opus-4-6")
    assert chain["route_origin"] == "automatic"
    assert [hop["source_id"] for hop in chain["chain"]] == [key, again]


@pytest.mark.parametrize("observed", [False, True])
def test_completed_hub_oauth_saves_fixed_protocol_as_unverified(tmp_path, observed):
    service, store, adapter = _service(tmp_path)
    flow = asyncio.run(service.oauth_start({"vendor": "openai", "channel": "hub"}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
            "credential_ref": "cred_oauth_unproven",
        }
    )
    adapter.observation = SourceObservation(
        outcome=ObservationOutcome.OBSERVED if observed else ObservationOutcome.AMBIGUOUS,
        reachable=True,
        authenticated=True,
        protocol="openai_responses" if observed else None,
        discovery=ObservationDiscovery.SUCCEEDED if observed else ObservationDiscovery.NOT_ATTEMPTED,
        models=(),
    )

    result = asyncio.run(service.oauth_status(flow["flow_id"]))
    assert result["source"]["protocol"] == "openai_responses"
    assert result["source"]["verification_pending"]
    assert store.config.sources[0].credential_ref == "cred_oauth_unproven"
    assert adapter.revoked == []
    assert asyncio.run(service.oauth_status(flow["flow_id"]))["source"] == result["source"]


def test_concurrent_completed_hub_oauth_flow_has_single_credential_owner(tmp_path):
    async def run_race():
        class BlockingSyncAdapter(FakeAdapter):
            def __init__(self):
                super().__init__()
                self.sync_started = asyncio.Event()
                self.release_sync = asyncio.Event()
                self.block_next_sync = False

            async def sync_sources(self, bindings):
                self.synced.append(tuple(bindings))
                if self.block_next_sync:
                    self.block_next_sync = False
                    self.sync_started.set()
                    await self.release_sync.wait()

        store = MemoryStore()
        adapter = BlockingSyncAdapter()
        service = ModelHubService(
            store=store,
            adapter=adapter,
            events=BoundedEventLog(tmp_path / "events.json"),
            oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
            revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        )
        flow = (await service.oauth_start({"vendor": "anthropic", "channel": "hub"}))["flow"]
        adapter.flows[flow["flow_id"]] = OAuthFlowState(
            **{
                **adapter.flows[flow["flow_id"]].__dict__,
                "state": "success",
                "credential_ref": "cred_oauth_single_owner",
            }
        )
        payload = {
            "kind": "subscription",
            "vendor": "anthropic",
            "display_name": "Single owner",
            "supply_channel": "hub",
            "oauth_flow_ref": flow["flow_id"],
        }

        adapter.block_next_sync = True
        first = asyncio.create_task(_create_source(service, payload))
        await adapter.sync_started.wait()
        second = asyncio.create_task(_create_source(service, payload))
        await asyncio.sleep(0)
        adapter.release_sync.set()
        return await asyncio.gather(first, second, return_exceptions=True), store, adapter

    results, store, adapter = asyncio.run(run_race())

    assert sum(isinstance(result, dict) for result in results) == 1
    failures = [result for result in results if isinstance(result, ModelHubError)]
    assert len(failures) == 1
    assert failures[0].code == "flow_not_found"
    assert len(store.config.sources) == 1
    assert store.config.sources[0].credential_ref == "cred_oauth_single_owner"
    assert adapter.revoked == []


def test_failed_oauth_cancel_keeps_flow_retryable(tmp_path):
    async def run_cancel_retry():
        service, _, adapter = _service(tmp_path)
        flow = (await service.oauth_start({"vendor": "anthropic", "channel": "native_cli"}))["flow"]
        adapter.fail_cancel = True
        with pytest.raises(ModelHubError) as exc_info:
            await service.oauth_cancel(flow["flow_id"])
        assert exc_info.value.code == "engine_down"
        assert service.oauth_flows.channel(flow["flow_id"]) == "native_cli"

        adapter.fail_cancel = False
        await service.oauth_cancel(flow["flow_id"])
        return service, adapter, flow["flow_id"]

    service, adapter, flow_id = asyncio.run(run_cancel_retry())

    assert service.oauth_flows.channel(flow_id) is None
    assert adapter.cancelled == [flow_id, flow_id]


def test_nonce_oauth_start_replays_cancelled_flow_until_expiry(tmp_path):
    current = [datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc)]
    store = MemoryStore()
    adapter = FakeAdapter()
    service = ModelHubService(
        store=store,
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        native_oauth_adapter=adapter,
        oauth_flows=OAuthFlowRegistry(
            tmp_path / "oauth_flows.json",
            now=lambda: current[0],
        ),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        now=lambda: current[0],
        requested_model_override=store.requested_model,
    )
    request = {
        "vendor": "anthropic",
        "channel": "native_cli",
        "client_nonce": "ofn_01j5w8z7p4n6q2rt",
    }

    first = asyncio.run(service.oauth_start(request))["flow"]
    asyncio.run(service.oauth_cancel(first["flow_id"]))
    retained = asyncio.run(service.oauth_start(request))["flow"]

    assert retained == {
        **first,
        "state": "cancelled",
        "presentation": {
            "auth_url": None,
            "device_code": None,
            "expects": "none",
            "instructions_key": None,
        },
    }
    assert retained["expires_at"] == first["expires_at"]
    assert adapter.oauth_start_calls == [(first["source_id"], "anthropic")]

    current[0] = datetime(2026, 7, 23, 4, 15, tzinfo=timezone.utc)
    fresh = asyncio.run(service.oauth_start(request))["flow"]

    assert fresh["flow_id"] != first["flow_id"]
    assert len(adapter.oauth_start_calls) == 2


def test_nonce_oauth_start_coalesces_provider_failure_then_retries(tmp_path):
    async def run_failure_and_retry():
        service, _, adapter = _service(tmp_path)
        request = {
            "vendor": "anthropic",
            "channel": "native_cli",
            "client_nonce": "ofn_01j5w8z7p4n6q2rt",
        }
        provider_started = asyncio.Event()
        release_provider = asyncio.Event()
        original_start = adapter.start_oauth
        provider_calls = 0

        async def failing_start(source_id, vendor):
            nonlocal provider_calls
            provider_calls += 1
            provider_started.set()
            await release_provider.wait()
            raise RuntimeError("provider start failed")

        adapter.start_oauth = failing_start
        first = asyncio.create_task(service.oauth_start(request))
        await provider_started.wait()
        second = asyncio.create_task(service.oauth_start(dict(request)))
        await asyncio.sleep(0)
        assert second.done() is False
        release_provider.set()
        results = await asyncio.gather(first, second, return_exceptions=True)

        assert all(isinstance(result, ModelHubError) for result in results)
        assert [result.code for result in results] == [
            "engine_down",
            "engine_down",
        ]
        assert provider_calls == 1

        adapter.start_oauth = original_start
        fresh = await service.oauth_start(request)
        return fresh, provider_calls, adapter

    fresh, failed_calls, adapter = asyncio.run(run_failure_and_retry())

    assert fresh["flow"]["client_nonce"] == "ofn_01j5w8z7p4n6q2rt"
    assert failed_calls == 1
    assert len(adapter.oauth_start_calls) == 1


def test_nonce_oauth_start_owner_cancellation_releases_waiter_and_tuple(tmp_path):
    async def run_cancellation_and_retry():
        service, _, adapter = _service(tmp_path)
        request = {
            "vendor": "anthropic",
            "channel": "native_cli",
            "client_nonce": "ofn_01j5w8z7p4n6q2rt",
        }
        provider_started = asyncio.Event()
        original_start = adapter.start_oauth
        provider_calls = 0

        async def blocked_start(source_id, vendor):
            nonlocal provider_calls
            provider_calls += 1
            provider_started.set()
            await asyncio.Event().wait()

        adapter.start_oauth = blocked_start
        owner = asyncio.create_task(service.oauth_start(request))
        await provider_started.wait()
        waiter = asyncio.create_task(service.oauth_start(dict(request)))
        await asyncio.sleep(0)
        owner.cancel()
        results = await asyncio.gather(owner, waiter, return_exceptions=True)

        assert all(isinstance(result, asyncio.CancelledError) for result in results)
        assert provider_calls == 1

        adapter.start_oauth = original_start
        fresh = await service.oauth_start(request)
        return fresh, adapter

    fresh, adapter = asyncio.run(run_cancellation_and_retry())

    assert fresh["flow"]["client_nonce"] == "ofn_01j5w8z7p4n6q2rt"
    assert len(adapter.oauth_start_calls) == 1


@pytest.mark.parametrize("channel", ("native_cli", "hub"))
def test_nonce_oauth_start_retry_arriving_at_the_claim_joins_the_owner(tmp_path, channel):
    """A claimed nonce stays awaitable and releasable from the claim onward.

    The claim is what a concurrent same-tuple retry looks for, and the only
    release is the owner task's own ``finally``. The retry is scheduled the
    instant the owner claims, so any owner await before its task is installed
    lets the retry find a pending claim with no task and fail ``engine_down``.
    """

    async def run_retry_at_claim():
        service, _, adapter = _service(tmp_path)
        request = {
            "vendor": "anthropic",
            "channel": channel,
            "client_nonce": "ofn_01j5w8z7p4n6q2rt",
        }
        claim_nonce = service.oauth_flows.claim_nonce
        retries = []

        def claim_then_retry(*args, **kwargs):
            claim = claim_nonce(*args, **kwargs)
            if claim.owner:
                retries.append(asyncio.create_task(service.oauth_start(dict(request))))
            return claim

        service.oauth_flows.claim_nonce = claim_then_retry
        first = await service.oauth_start(request)
        return first, await retries[0], adapter

    first, retried, adapter = asyncio.run(run_retry_at_claim())

    assert retried == first
    assert len(adapter.oauth_start_calls) == 1


def test_nonce_oauth_start_coalesces_a_retry_while_the_native_slot_read_waits(tmp_path):
    """A retry that waits behind the native-slot lock still joins the owner."""

    async def run_concurrent_start():
        service, _, adapter = _service(tmp_path)
        request = {
            "vendor": "anthropic",
            "channel": "native_cli",
            "client_nonce": "ofn_01j5w8z7p4n6q2rt",
        }
        # Migration holds the same lock the native-slot read needs, which is the
        # wait this test is about.
        await service._mutation_lock.acquire()
        owner = asyncio.create_task(service.oauth_start(request))
        await asyncio.sleep(0)
        retry = asyncio.create_task(service.oauth_start(dict(request)))
        await asyncio.sleep(0)

        assert owner.done() is False
        assert retry.done() is False

        service._mutation_lock.release()
        first, second = await asyncio.gather(owner, retry)
        return first, second, adapter

    first, second, adapter = asyncio.run(run_concurrent_start())

    assert first == second
    assert len(adapter.oauth_start_calls) == 1


def test_native_oauth_start_recovers_the_vendor_after_failure_and_cancel(tmp_path):
    """A login that never reached the CLI leaves nothing behind to unblock."""

    async def run_recovery():
        service, _, adapter = _service(tmp_path)
        original_start = adapter.start_oauth

        async def failing_start(source_id, vendor):
            raise RuntimeError("provider start failed")

        adapter.start_oauth = failing_start
        with pytest.raises(ModelHubError) as failure:
            await service.oauth_start({"vendor": "anthropic", "channel": "native_cli"})
        assert failure.value.code == "engine_down"

        provider_started = asyncio.Event()
        release_provider = asyncio.Event()

        async def blocked_start(source_id, vendor):
            provider_started.set()
            await release_provider.wait()
            return await original_start(source_id, vendor)

        adapter.start_oauth = blocked_start
        pending = asyncio.create_task(service.oauth_start({"vendor": "anthropic", "channel": "native_cli"}))
        await provider_started.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        release_provider.set()
        await asyncio.sleep(0)
        adapter.start_oauth = original_start
        recovered = await service.oauth_start({"vendor": "anthropic", "channel": "native_cli"})
        return recovered, adapter

    recovered, adapter = asyncio.run(run_recovery())

    assert recovered["flow"]["vendor"] == "anthropic"
    assert len(adapter.oauth_start_calls) == 1


def test_cancel_materializes_terminal_successful_hub_reauth(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(
            status="needs_action",
            detail_key="models.source.needs_action.oauth_expired",
        ),
        models=[
            ModelHubModelConfig(
                id="stale-entitlement",
                provenance="discovered",
            )
        ],
        credential_ref="cred_hub_reused",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    flow = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "success",
            "credential_ref": "cred_hub_reused",
        }
    )

    asyncio.run(service.oauth_cancel(flow["flow_id"]))

    persisted = store.config.sources[0]
    assert persisted.state.status == "standby"
    assert {model.id for model in persisted.models} == {
        "claude-opus-4-6",
        "claude-sonnet-4-6",
    }
    binding = service.oauth_flows.binding(flow["flow_id"])
    assert binding is not None
    assert binding.completed is True
    assert adapter.cancelled == []


def test_cancel_materializes_terminal_failed_hub_reauth(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            ),
            ModelHubModelConfig(
                id="manual-model",
                provenance="manual",
            ),
        ],
        credential_ref="cred_hub_reused",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    flow = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "failed",
            "error_key": "models.oauth.binding_failed",
            "channel": "hub",
            "retained_material_disposition": RetainedMaterialDisposition.UNKNOWN,
            "retained_credential_ref": None,
        }
    )

    asyncio.run(service.oauth_cancel(flow["flow_id"]))

    persisted = store.config.sources[0]
    assert [model.id for model in persisted.models] == ["manual-model"]
    assert persisted.state.status == "needs_action"
    assert persisted.state.detail_key == "models.source.needs_action.oauth_expired"
    assert service.oauth_flows.binding(flow["flow_id"]) is None
    assert adapter.cancelled == []


def test_cancel_materializes_post_cancel_unknown_hub_reauth(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = ModelHubSourceConfig(
        id="src_huboauth01",
        kind="subscription",
        vendor="anthropic",
        display_name="Hub subscription",
        protocol="anthropic",
        supply_channel="hub",
        billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[
            ModelHubModelConfig(
                id="claude-opus-4-6",
                provenance="discovered",
            ),
            ModelHubModelConfig(
                id="manual-model",
                provenance="manual",
            ),
        ],
        credential_ref="cred_hub_reused",
    )
    store.config.sources.append(source)
    _refresh_fixture_routes(store.config)
    flow = asyncio.run(service.reauth_source(source.id, {"acknowledge_irreversible": True}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "state": "verifying",
            "channel": "hub",
        }
    )
    adapter.cancel_disposition = RetainedMaterialDisposition.UNKNOWN

    asyncio.run(service.oauth_cancel(flow["flow_id"]))

    persisted = store.config.sources[0]
    assert [model.id for model in persisted.models] == ["manual-model"]
    assert persisted.state.status == "needs_action"
    assert persisted.state.detail_key == "models.source.needs_action.oauth_expired"
    assert service.oauth_flows.binding(flow["flow_id"]) is None
    assert adapter.cancelled == [flow["flow_id"]]


def test_oauth_completion_requires_the_persisted_pending_source_identity(tmp_path):
    service, store, adapter = _service(tmp_path)
    flow = asyncio.run(service.oauth_start({"vendor": "anthropic", "channel": "native_cli"}))["flow"]
    binding = service.oauth_flows.binding(flow["flow_id"])

    assert binding is not None
    assert binding.source_id == flow["source_id"]
    assert binding.vendor == "anthropic"

    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "source_id": "src_wrong0001",
            "state": "success",
        }
    )
    restarted = ModelHubService(
        store=store,
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "restarted-events.json"),
        native_oauth_adapter=adapter,
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
    )

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            restarted.create_source(
                {
                    "kind": "subscription",
                    "vendor": "anthropic",
                    "display_name": "Wrong pending source",
                    "supply_channel": "native_cli",
                    "oauth_flow_ref": flow["flow_id"],
                }
            )
        )

    assert exc_info.value.code == "flow_not_found"
    assert store.config.sources == []


def test_expired_oauth_flow_is_rejected_before_submit(tmp_path):
    service, _, adapter = _service(tmp_path)
    flow = asyncio.run(service.oauth_start({"vendor": "anthropic", "channel": "native_cli"}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "expires_at_iso": "2026-07-23T02:59:00+00:00",
        }
    )

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.oauth_submit({"flow_id": flow["flow_id"], "value": "stale-code"}))

    assert exc_info.value.code == "flow_expired"
    assert adapter.secret_lengths == []
    assert service.oauth_flows.channel(flow["flow_id"]) is None


@pytest.mark.parametrize("error_detail", [None, "token exchange failed with status 401: token_expired"])
def test_failed_oauth_flow_carries_its_reason_only_when_there_is_one(tmp_path, error_detail):
    service, _, adapter = _service(tmp_path)
    flow_id = asyncio.run(service.oauth_start({"vendor": "openai", "channel": "hub"}))["flow"]["flow_id"]
    adapter.flows[flow_id] = OAuthFlowState(
        **{
            **adapter.flows[flow_id].__dict__,
            "state": "failed",
            "error_key": "models.oauth.code_rejected",
            "error_detail": error_detail,
        }
    )

    result = asyncio.run(service.oauth_status(flow_id))

    assert result["flow"]["error_key"] == "models.oauth.code_rejected"
    assert result["flow"].get("error_detail") == error_detail
    assert ("error_detail" in result["flow"]) is (error_detail is not None)
    validator = Draft7Validator(
        {"$ref": ("model-hub/api-response.schema.json#/definitions/OAuthResultResponse")},
        registry=_api_response_registry(),
        format_checker=FormatChecker(),
    )
    assert not list(validator.iter_errors({"ok": True, "contract_version": CONTRACT_VERSION, **result}))


@pytest.mark.parametrize(
    ("reason", "detail"),
    [
        ("no_answer", "modelHub.errors.submission_rejected"),
        ("other_attempt", "modelHub.errors.submission_rejected_other_attempt"),
    ],
)
def test_rejected_oauth_submission_is_non_terminal_and_keeps_the_flow(tmp_path, reason, detail):
    service, _, adapter = _service(tmp_path)
    flow = asyncio.run(service.oauth_start({"vendor": "openai", "channel": "hub"}))["flow"]

    async def reject(_flow_id, _value):
        raise OAuthSubmissionRejectedError(_flow_id, reason)

    adapter.submit_oauth = reject
    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.oauth_submit({"flow_id": flow["flow_id"], "value": "https://chatgpt.com/"}))

    assert exc_info.value.code == "submission_rejected"
    assert exc_info.value.status == 422
    # The detail tells the dialog what to paste instead, in both languages.
    assert exc_info.value.detail == detail
    for language in ("en", "zh"):
        assert i18n_t(detail, language) != detail
    assert service.oauth_flows.channel(flow["flow_id"]) == "hub"
    status = asyncio.run(service.oauth_status(flow["flow_id"]))
    assert status["flow"]["state"] == "awaiting_action"


@pytest.mark.parametrize("suffix", ["+00:00", "Z", ""])
@pytest.mark.parametrize("iso,expired", [("2026-07-23T02:59:00", True), ("2026-07-23T03:01:00", False)])
def test_a_flow_deadline_decides_the_same_way_however_it_was_written(tmp_path, iso, suffix, expired):
    """Seed every shape a provider can write the deadline in.

    The service clock is UTC-aware, so a naive timestamp compared against it
    raises ``TypeError`` instead of answering — turning "is this flow still
    open?" into a 500 on a path whose whole job is to answer it.
    """

    service, _, adapter = _service(tmp_path)
    flow = asyncio.run(service.oauth_start({"vendor": "anthropic", "channel": "native_cli"}))["flow"]
    adapter.flows[flow["flow_id"]] = OAuthFlowState(
        **{
            **adapter.flows[flow["flow_id"]].__dict__,
            "expires_at_iso": f"{iso}{suffix}",
        }
    )

    submit = lambda: asyncio.run(  # noqa: E731
        service.oauth_submit({"flow_id": flow["flow_id"], "value": "code"})
    )
    if expired:
        with pytest.raises(ModelHubError) as exc_info:
            submit()
        assert exc_info.value.code == "flow_expired"
    else:
        submit()
        assert adapter.secret_lengths == [4]


def test_model_hub_mutations_use_existing_origin_and_csrf_guards(monkeypatch, tmp_path):
    service, _, _ = _service(tmp_path)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"

    model_response = client.post("/api/models/migration/scan", base_url=base_url)
    config_response = client.post("/api/config", json={}, base_url=base_url)

    assert model_response.status_code == config_response.status_code == 403
    assert model_response.get_json() == config_response.get_json()
    # Using a reset card is behind the same guards: no CSRF token, or another origin, claims nothing.
    use = "/api/models/sources/src_example1/reset-cards/use"
    other_origin = {**csrf_headers(client, base_url), "Origin": "https://other.invalid"}
    for headers in ({"Origin": base_url}, other_origin):
        rejected = client.post(use, base_url=base_url, headers=headers, json={"kind": "account"})
        assert rejected.status_code == 403
    assert not service.card_fences.directory.exists()


def test_runtime_start_route_requires_csrf_before_starting_engine(monkeypatch, tmp_path):
    service, _, adapter = _service(tmp_path)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"

    rejected = client.post("/api/models/runtime/start", base_url=base_url)

    assert rejected.status_code == 403
    assert adapter.start_calls == 0

    accepted = client.post(
        "/api/models/runtime/start",
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert accepted.status_code == 200
    runtime = accepted.get_json()["runtime"]
    assert adapter.start_calls == 1
    assert runtime["contract_version"] == 23
    _assert_valid("runtime-dependency.schema.json", runtime)


def test_runtime_stop_route_requires_csrf_before_stopping_engine(monkeypatch, tmp_path):
    service, store, adapter = _service(tmp_path)
    for backend in ("claude", "codex", "opencode"):
        store.config.agents[backend].mode = "direct"
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"

    rejected = client.post("/api/models/runtime/stop", base_url=base_url)

    assert rejected.status_code == 403
    assert adapter.stop_runtime_calls == 0

    accepted = client.post(
        "/api/models/runtime/stop",
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )

    assert accepted.status_code == 200
    runtime = accepted.get_json()["runtime"]
    assert adapter.stop_runtime_calls == 1
    assert runtime["status"]["health"] == "not_started"
    _assert_valid("runtime-dependency.schema.json", runtime)


def test_runtime_install_route_is_reachable_and_persists_installing(
    monkeypatch,
    tmp_path,
):
    class InstallingAdapter(FakeAdapter):
        def __init__(self):
            super().__init__()
            self.health = EngineHealth.NOT_INSTALLED

        async def install(self):
            self.install_calls += 1
            self.health = EngineHealth.INSTALLING
            return await self.status()

        async def status(self):
            return EngineStatus(
                health=self.health,
                installed_version=None,
                verified=False,
                listen_host="127.0.0.1",
                listen_port=None,
                last_check_iso=None,
            )

    adapter = InstallingAdapter()
    service = ModelHubService(
        store=MemoryStore(),
        adapter=adapter,
        events=BoundedEventLog(tmp_path / "events.json"),
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
    )
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"

    rejected = client.post("/api/models/runtime/install", base_url=base_url)
    accepted = client.post(
        "/api/models/runtime/install",
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )
    repeated = client.post(
        "/api/models/runtime/install",
        headers=csrf_headers(client, base_url),
        base_url=base_url,
    )
    reloaded = client.get("/api/models/runtime/status", base_url=base_url)

    assert rejected.status_code == 403
    assert accepted.status_code == repeated.status_code == reloaded.status_code == 200
    assert adapter.install_calls == 1
    assert accepted.get_json()["runtime"] == repeated.get_json()["runtime"]
    assert repeated.get_json()["runtime"] == reloaded.get_json()["runtime"]
    assert reloaded.get_json()["runtime"]["status"]["health"] == "installing"


def test_runtime_start_route_requires_remote_session(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    save_config(tmp_path)

    response = app.test_client().post(
        "/api/models/runtime/start",
        base_url="https://alex.avibe.bot",
        environ_base=remote_peer(),
    )

    assert response.status_code == 401
    assert response.get_json()["error"] == "remote_access_login_required"


def test_native_source_configuration_does_not_require_l1_engine(tmp_path):
    store = MemoryStore()
    native = FakeAdapter()
    native.fail_sync = True
    service = ModelHubService(
        store=store,
        adapter=native,
        events=BoundedEventLog(tmp_path / "events.json"),
        native_oauth_adapter=native,
        oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
        revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        now=lambda: datetime(2026, 7, 23, 3, 0, tzinfo=timezone.utc),
    )

    flow = asyncio.run(service.oauth_start({"vendor": "anthropic", "channel": "native_cli"}))["flow"]
    native.flows[flow["flow_id"]] = OAuthFlowState(**{**native.flows[flow["flow_id"]].__dict__, "state": "success"})
    source = asyncio.run(
        _create_source(
            service,
            {
                "kind": "subscription",
                "vendor": "anthropic",
                "display_name": "Claude native",
                "supply_channel": "native_cli",
                "oauth_flow_ref": flow["flow_id"],
            },
        )
    )

    _assert_valid("source.schema.json", source)
    assert source["supply_channel"] == "native_cli"
    assert any(model["id"] == "claude-opus-4-6" for model in source["models"])
    assert {model["origin"] for model in source["models"]} == {"discovered"}
    # Nobody answered for this sign-in yet: the release's own list is a guess and carries no date.
    assert source["last_discovered_at"] is None
    assert {model["discovered_at"] for model in source["models"]} == {None}
    assert store.config.effective_source_order("claude") == [source["id"]]
    resolved = asyncio.run(service.resolve(backend="claude", model_id="claude-opus-4-6", request={}))
    assert resolved.source_id == source["id"]
    assert resolved.supply_channel == "native_cli"
    assert native.synced == []

    store.config.sources[0].state = ModelHubSourceStateConfig(
        status="cooldown",
        retry_at="2026-07-23T03:05:00Z",
    )
    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.refresh_source(source["id"]))

    assert exc_info.value.code == "discovery_failed"
    assert store.config.sources[0].state.status == "cooldown"
    assert store.config.sources[0].state.retry_at == "2026-07-23T03:05:00Z"
    assert native.synced == []


def test_concurrent_source_creates_preserve_both_aggregate_updates(tmp_path):
    async def run_creates():
        class ConcurrentAdapter(FakeAdapter):
            def __init__(self):
                super().__init__()
                self.discover_started = 0
                self.all_discovering = asyncio.Event()

            async def provision_credential(self, vendor, protocol, secret, base_url):
                credential_ref = f"cred_concurrent_{len(self.secret_lengths)}"
                self.secret_lengths.append(len(secret))
                return credential_ref

            async def discover_models(self, vendor, protocol, base_url, credential_ref, *, start_engine=True):
                self.discover_started += 1
                if self.discover_started == 2:
                    self.all_discovering.set()
                await self.all_discovering.wait()
                return (DiscoveredModel(id="claude-opus-4-6"),)

        store = MemoryStore()
        adapter = ConcurrentAdapter()
        service = ModelHubService(
            store=store,
            adapter=adapter,
            events=BoundedEventLog(tmp_path / "events.json"),
            oauth_flows=OAuthFlowRegistry(tmp_path / "oauth_flows.json"),
            revocations=CredentialRevocationJournal(tmp_path / "revocations.json"),
        )
        created = await asyncio.gather(
            _create_source(
                service,
                {
                    "kind": "api_key",
                    "vendor": "anthropic",
                    "display_name": "Concurrent A",
                    "key": "sk-test-concurrent-a",
                },
            ),
            _create_source(
                service,
                {
                    "kind": "api_key",
                    "vendor": "anthropic",
                    "display_name": "Concurrent B",
                    "key": "sk-test-concurrent-b",
                },
            ),
        )
        return created, store.config

    created, config = asyncio.run(run_creates())

    assert {source["display_name"] for source in created} == {"Concurrent A", "Concurrent B"}
    assert {source.display_name for source in config.sources} == {"Concurrent A", "Concurrent B"}
    assert all(
        set(config.effective_source_order(backend)) == {source.id for source in config.sources}
        for backend in ("claude", "codex", "opencode")
    )


@pytest.mark.parametrize(
    "base_url",
    [
        "https://user:password@relay.example/v1",
        "https://relay.example/v1?api_key=sk-test-never-persist-this",
        "https://relay.example/v1?X-Amz-Signature=abcdef123456",
        "https://relay.example/v1?oauth_signature=abcdef123456",
        "https://relay.example/v1?x-authorization=opaque-value",
        "https://relay.example/v1?target=sk-test-never-persist-this",
    ],
)
def test_source_base_url_rejects_embedded_credentials(tmp_path, base_url):
    service, store, adapter = _service(tmp_path)

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            _create_source(
                service,
                {
                    "kind": "api_key",
                    "vendor": "custom",
                    "display_name": "Unsafe relay",
                    "base_url": base_url,
                    "key": "sk-test-transient-only",
                },
            )
        )

    assert exc_info.value.code == "discovery_failed"
    assert store.config.sources == []
    assert adapter.secret_lengths == []


def test_source_patch_rejects_credential_bearing_base_url(tmp_path):
    service, store, _ = _service(tmp_path)
    source = asyncio.run(
        _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": "custom",
                "display_name": "Safe relay",
                "base_url": "https://relay.example/v1?api-version=2026-07-23",
                "key": "sk-test-transient-only",
            },
        )
    )

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            service.patch_source(
                source["id"],
                {"base_url": "https://relay.example/v1?access_token=do-not-store"},
            )
        )

    assert exc_info.value.code == "discovery_failed"
    assert store.config.sources[0].base_url == "https://relay.example/v1?api-version=2026-07-23"


@pytest.mark.parametrize(
    ("field", "case"),
    [(field, case) for field in ("display_names", "base_urls") for case in SOURCE_EDIT_VALIDATION_CASES[field]],
    ids=lambda value: value.get("id", value) if isinstance(value, dict) else value,
)
def test_source_edit_validation_contract_fixture(tmp_path, field, case):
    service, store, _ = _service(tmp_path)
    source = asyncio.run(
        _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": "custom",
                "display_name": "Original source",
                "base_url": "https://relay.example/v1",
                "key": "sk-test-transient-only",
            },
        )
    )
    payload_field = "display_name" if field == "display_names" else "base_url"

    if not case["valid"]:
        with pytest.raises(ModelHubError) as exc_info:
            asyncio.run(service.patch_source(source["id"], {payload_field: case["value"]}))
        assert exc_info.value.code == "discovery_failed"
        return

    updated = asyncio.run(service.patch_source(source["id"], {payload_field: case["value"]}))
    expected = case.get("normalized", case["value"])
    assert updated["source"][payload_field] == expected
    assert getattr(store.config.sources[0], payload_field) == expected


@pytest.mark.parametrize(
    "case",
    SOURCE_EDIT_VALIDATION_CASES["empty_targets"],
    ids=lambda case: case["id"],
)
def test_source_empty_target_contract_fixture(case):
    if case["server_valid"]:
        _validate_source_target(case["vendor"], case["protocol"], None, credential_kind="api_key")
        return

    with pytest.raises(EngineStateError):
        _validate_source_target(case["vendor"], case["protocol"], None, credential_kind="api_key")


def test_an_emptied_endpoint_is_judged_by_the_vendor_alone():
    """Whether an emptied endpoint is admissible cannot depend on the protocol.

    An emptied endpoint asks one question — does this runtime have an upstream to
    reach the vendor over — and the answer is the official URL the shipped catalog
    holds for it. Which protocols that vendor may be added as is the create path's
    proof ladder to decide, and it decided when the Source was saved. A verdict
    that also read the vendor's current protocol pin would revisit that decision on
    every projection, so repinning a vendor between releases would invalidate the
    Sources its own earlier pin admitted.

    Asserted as agreement across each vendor's rows rather than by naming the
    protocols, so a fourth protocol joins the property instead of escaping it.
    """

    by_vendor: dict[str, set[bool]] = {}
    for case in SOURCE_EDIT_VALIDATION_CASES["empty_targets"]:
        by_vendor.setdefault(case["vendor"], set()).add(case["server_valid"])
    assert by_vendor
    assert {vendor: verdicts for vendor, verdicts in by_vendor.items() if len(verdicts) != 1} == {}


def test_source_names_are_admitted_trimmed(tmp_path):
    """MH-SRC-NAME-001: a Source name is stored as it reads, trimmed.

    A blank name on create is no name and takes the vendor's seed, as an omitted
    one does; editing a name to blank is refused (the shared fixture holds the
    edit cases). Neither may store a name the Web UI renders empty.
    """
    service, store, _ = _service(tmp_path)
    seeded = asyncio.run(
        _create_source(service, {"kind": "api_key", "vendor": "anthropic", "display_name": "   ", "key": "sk-test-a"})
    )
    named = asyncio.run(
        _create_source(service, {"kind": "api_key", "vendor": "anthropic", "display_name": " Relay ", "key": "sk-test-b"})
    )

    assert seeded["display_name"] == seeded_source_name("anthropic")
    assert named["display_name"] == "Relay"
    assert [source.display_name for source in store.config.sources] == [seeded_source_name("anthropic"), "Relay"]


def test_source_display_names_reject_credential_material(tmp_path):
    service, store, adapter = _service(tmp_path)
    pasted_key = "sk-test-never-persist-this"

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            _create_source(
                service,
                {
                    "kind": "api_key",
                    "vendor": "anthropic",
                    "display_name": pasted_key,
                    "key": "sk-test-transient-only",
                },
            )
        )
    assert exc_info.value.code == "discovery_failed"
    assert store.config.sources == []
    assert adapter.secret_lengths == []

    source = asyncio.run(
        _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": "anthropic",
                "display_name": "Safe source",
                "key": "sk-test-transient-only",
            },
        )
    )
    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(service.patch_source(source["id"], {"display_name": pasted_key}))
    assert exc_info.value.code == "discovery_failed"
    assert store.config.sources[0].display_name == "Safe source"
    assert pasted_key not in json.dumps(store.config.to_payload())


def test_api_key_is_trimmed_once_and_empty_normalized_values_are_rejected(tmp_path):
    service, store, adapter = _service(tmp_path)
    normalized = "sk-test-trim-me"

    source = asyncio.run(
        _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": "anthropic",
                "display_name": "Trimmed source",
                "key": f" \n{normalized}\t ",
            },
        )
    )

    assert adapter.secret_lengths == [len(normalized), len(normalized)]
    assert source["masked_credential"] == "sk-test…m-me"

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            _create_source(
                service,
                {
                    "kind": "api_key",
                    "vendor": "anthropic",
                    "display_name": "Empty source",
                    "key": " \n\t ",
                },
            )
        )

    assert exc_info.value.code == "discovery_failed"
    assert adapter.secret_lengths == [len(normalized), len(normalized)]
    assert [source.display_name for source in store.config.sources] == ["Trimmed source"]


def test_source_vendor_and_custom_model_ids_reject_credential_material(tmp_path):
    service, store, adapter = _service(tmp_path)
    pasted_key = "sk-model-never-persist-this"

    for payload in (
        {
            "kind": "api_key",
            "vendor": pasted_key,
            "display_name": "Safe source",
            "key": "sk-test-transient-only",
        },
        {
            "kind": "api_key",
            "vendor": "anthropic",
            "display_name": "Safe source",
            "key": "sk-test-transient-only",
            "models": [{"id": pasted_key, "origin": "manual"}],
        },
        {
            "kind": "api_key",
            "vendor": "anthropic",
            "display_name": "Safe source",
            "key": "sk-test-transient-only",
            "models": [
                {
                    "id": "safe-model-id",
                    "display_name": pasted_key,
                    "origin": "manual",
                }
            ],
        },
    ):
        with pytest.raises(ModelHubError) as exc_info:
            asyncio.run(_create_source(service, payload))
        assert exc_info.value.code == "discovery_failed"

    assert store.config.sources == []
    assert adapter.secret_lengths == []

    source = asyncio.run(
        _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": "anthropic",
                "display_name": "Safe source",
                "key": "sk-test-transient-only",
            },
        )
    )
    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            service.add_custom_model(
                source["id"],
                {"model_id": pasted_key, "reasoning_efforts": []},
            )
        )

    assert exc_info.value.code == "mapping_target_unavailable"
    assert pasted_key not in json.dumps(store.config.to_payload())


def test_source_patch_rejects_credential_bearing_discovered_model_id(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = asyncio.run(
        _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": "custom",
                "display_name": "Safe relay",
                "base_url": "https://relay.example/v1",
                "key": "sk-test-transient-only",
            },
        )
    )

    async def credential_bearing_models(vendor, protocol, base_url, credential_ref, *, start_engine=True):
        return (DiscoveredModel(id="sk-model-never-persist-this"),)

    adapter.discover_models = credential_bearing_models
    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            service.patch_source(
                source["id"],
                {"base_url": "https://other-relay.example/v1"},
            )
        )

    assert exc_info.value.code == "discovery_failed"
    assert store.config.sources[0].base_url == "https://relay.example/v1"
    assert "sk-model-never-persist-this" not in json.dumps(store.config.to_payload())


def test_admitted_model_ids_are_stored_in_their_canonical_form(tmp_path):
    """Review 4959575659 finding 11: one notion of "the same model", everywhere.

    A model ID is compared in config, sent upstream, and keys a usage row. If
    admission kept the surrounding whitespace the ledger's canonical key would
    split one model's usage in two, so admission stores what the ledger keys by.
    """

    service, store, adapter = _service(tmp_path)

    async def padded_models(vendor, protocol, base_url, credential_ref, *, start_engine=True):
        return (DiscoveredModel(id="  discovered-model  "),)

    adapter.discover_models = padded_models
    source = asyncio.run(
        _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": "anthropic",
                "display_name": "Padded source",
                "key": "sk-test-transient-only",
            },
        )
    )
    asyncio.run(
        service.add_custom_model(
            source["id"],
            {"model_id": "  manual-model  ", "reasoning_efforts": []},
        )
    )

    assert [model.id for model in store.config.sources[0].models] == [
        "discovered-model",
        "manual-model",
    ]


@pytest.mark.parametrize("length", (200, 201, 256, 257, 264, 265, 266, 4097, 16384, 16385))
def test_new_identity_admission_has_no_length_boundary(length):
    identity = "m" * length
    assert canonical_model_id("  " + identity + "  ") == identity


def test_long_identity_source_lifecycle_preserves_api_binding_and_reload(monkeypatch, tmp_path):
    service, store, adapter = _service(tmp_path)
    head = "模型🧪/e\u0301" * 3000
    discovered = [head + "-one", head + "-two", "é", "e\u0301"]

    async def models(*_args, **_kwargs):
        return tuple(DiscoveredModel(id="  " + identity + "  ") for identity in discovered)

    adapter.discover_models = models
    source = asyncio.run(_create_source(service, {
        "kind": "api_key", "vendor": "custom", "display_name": "Long identities",
        "base_url": "https://relay.example/v1", "key": "sk-test-transient-only",
        "models": [{"id": head + "-inline", "origin": "manual", "reasoning_efforts": []}],
    }))
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    headers = csrf_headers(client, base_url)
    manual = head + "-manual"
    # Exercise encoded path semantics within the HTTP client's generic URL
    # budget. The full inventory/body IDs above deliberately exceed that budget.
    path_identity = "模型🧪/e\u0301" * 600
    folded_literal = usage_ledger_key(discovered[0])
    for identity in (manual, path_identity, folded_literal, " " + manual + " "):
        response = client.post(
            f"/api/models/sources/{source['id']}/models",
            json={"model_id": identity, "reasoning_efforts": []},
            headers=headers, base_url=base_url,
        )
        assert response.status_code == 201
    expected = {*discovered, head + "-inline", manual, path_identity, folded_literal}
    config_ids = [model.id for model in store.config.sources[0].models]
    assert len(config_ids) == len(expected)
    assert set(config_ids) == expected

    response = client.patch(
        f"/api/models/sources/{source['id']}/models/{quote(path_identity, safe='')}",
        json={"reasoning_efforts": ["low"]}, headers=headers, base_url=base_url,
    )
    assert response.status_code == 200
    assert next(model for model in response.get_json()["source"]["models"] if model["id"] == path_identity)[
        "reasoning_efforts"
    ] == ["low"]
    asyncio.run(service.update_model_reasoning_efforts(source["id"], manual, {"reasoning_efforts": ["low"]}))
    asyncio.run(service.refresh_source(source["id"]))
    snapshot = store.config.to_payload()
    asyncio.run(service.refresh_source(source["id"]))
    assert store.config.to_payload() == snapshot
    reloaded = ModelHubConfig.from_payload(json.loads(json.dumps(snapshot, ensure_ascii=False)))
    assert {model.id for model in reloaded.sources[0].models} == expected
    binding = next(binding for binding in adapter.synced[-1] if binding.source_id == source["id"])
    assert set(binding.model_ids) == expected
    assert reloaded.to_payload() == snapshot


@pytest.mark.parametrize(
    "invalid",
    (None, 7, "", " " * 17000, "模型" * 9000 + "\ud800",
     "m" * 17000 + " sk-fabricated-never-persist-this"),
    ids=("none", "number", "empty", "blank", "surrogate-tail", "credential-tail"),
)
def test_new_manual_identity_refusal_is_atomic(tmp_path, invalid):
    service, store, adapter = _service(tmp_path)
    source = asyncio.run(_create_source(service, {
        "kind": "api_key", "vendor": "anthropic", "display_name": "Safe source",
        "key": "sk-test-transient-only",
    }))
    previous = store.config.to_payload()
    syncs = len(adapter.synced)
    with pytest.raises(ModelHubError) as error:
        asyncio.run(service.add_custom_model(source["id"], {"model_id": invalid, "reasoning_efforts": []}))
    assert error.value.code == "mapping_target_unavailable"
    assert store.config.to_payload() == previous
    assert len(adapter.synced) == syncs


@pytest.mark.parametrize("field", ("id", "supported_parameters"))
@pytest.mark.parametrize("tail", ("sk-fabricated-never-persist-this", "\ud800"))
def test_unsaved_inventory_refuses_invalid_material_beyond_old_string_budget(monkeypatch, tmp_path, field, tail):
    from vibe.model_hub_runtime.client import _project_model_inventory

    service, store, adapter = _service(tmp_path)
    invalid = "模型🧪" * 6000 + " " + tail
    model = {"id": "safe-model", "supported_parameters": ["reasoning"]}
    model[field] = invalid if field == "id" else ["reasoning", invalid]
    projected = _project_model_inventory(io.BytesIO(json.dumps({"data": [model]}).encode()))
    assert projected is not None
    adapter.observation = SourceObservation(
        outcome=ObservationOutcome.OBSERVED, reachable=True, authenticated=True,
        protocol="anthropic", discovery=ObservationDiscovery.SUCCEEDED, models=tuple(projected[2]),
    )
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    response = client.post(
        "/api/models/sources/observe",
        json={"vendor": "anthropic", "key": "sk-test-transient-only"},
        headers=csrf_headers(client, base_url), base_url=base_url,
    )
    assert response.status_code == 502
    assert response.get_json()["error"] == "discovery_failed"
    assert store.config.sources == []
    assert adapter.revoked == ["cred_test001"]
    assert tail not in json.dumps(response.get_json(), ensure_ascii=False)
    assert invalid not in json.dumps(store.config.to_payload(), ensure_ascii=False)


def test_unsaved_inventory_publishes_full_id_and_parameter_facts(monkeypatch, tmp_path):
    from vibe.model_hub_runtime.client import _project_model_inventory

    identity, parameter = "模型🧪/e\u0301" * 3000, "unknown-" + "x" * 17000
    projected = _project_model_inventory(io.BytesIO(json.dumps({
        "data": [{"id": identity, "supported_parameters": ["reasoning", parameter]}],
    }).encode()))
    assert projected is not None
    service, store, adapter = _service(tmp_path)
    adapter.observation = SourceObservation(
        outcome=ObservationOutcome.OBSERVED, reachable=True, authenticated=True,
        protocol="anthropic", discovery=ObservationDiscovery.SUCCEEDED, models=tuple(projected[2]),
    )
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    base_url = "http://127.0.0.1:15131"
    response = client.post(
        "/api/models/sources/observe",
        json={"vendor": "anthropic", "key": "sk-test-transient-only"},
        headers=csrf_headers(client, base_url), base_url=base_url,
    )
    assert response.status_code == 200
    observation = response.get_json()["observation"]
    assert observation["models"] == [identity]
    assert observation["model_metadata"] == [{"id": identity, "supported_parameters": ["reasoning", parameter]}]
    assert store.config.sources == []
    assert adapter.revoked == ["cred_test001"]


def test_models_declared_inline_at_source_creation_are_admitted_the_same_way(tmp_path):
    """Review 4960570946: the third admission path obeyed neither half.

    A source may be created with its models inline, so this is the other way a
    client-declared identifier enters config. Spelling is now settled by the
    config validator, which every path goes through. New-admission checks stay
    with the request rather than the validator that loads historical files.
    """

    service, store, _ = _service(tmp_path)

    def creation(models: list[dict]) -> dict:
        return {
            "kind": "api_key",
            "vendor": "custom",
            "display_name": "Inline models",
            "base_url": "https://relay.example/v1",
            "key": "sk-test-transient-only",
            "models": models,
        }

    asyncio.run(
        _create_source(
            service,
            creation([{"id": "  inline-model  ", "origin": "manual", "reasoning_efforts": []}]),
        )
    )

    stored = [model.id for model in store.config.sources[0].models]

    assert "inline-model" in stored
    assert "  inline-model  " not in stored

    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            service.create_source(
                creation(
                    [
                        {
                            "id": "m" * 17000 + "\ud800",
                            "origin": "manual",
                            "reasoning_efforts": [],
                        }
                    ]
                )
            )
        )

    assert exc_info.value.code == "discovery_failed"
    assert len(store.config.sources) == 1


def test_a_persisted_model_id_past_the_bound_still_loads(tmp_path):
    """An older admission limit was never a persisted Source load rule.

    Nothing stops a file written before that limit existed from holding a longer
    identifier, and per the persisted-shape rule that file must still load. It
    keeps its length and gains only the canonical spelling.
    """

    model = ModelHubModelConfig.from_payload(
        {
            "id": "  " + "m" * (256 + 1) + "  ",
            "origin": "manual",
            "reasoning_efforts": [],
        }
    )

    assert model.id == "m" * (256 + 1)


@pytest.mark.parametrize("identity", ("relay-model", "模型🧪/e\u0301" * 3000), ids=("ordinary", "long-unicode"))
def test_source_patch_rejects_one_discovered_model_under_two_spellings(tmp_path, identity):
    """Two spellings of one identity are a failed listing, not two models."""

    service, store, adapter = _service(tmp_path)
    source = asyncio.run(
        _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": "custom",
                "display_name": "Safe relay",
                "base_url": "https://relay.example/v1",
                "key": "sk-test-transient-only",
            },
        )
    )

    async def duplicate_spellings(vendor, protocol, base_url, credential_ref, *, start_engine=True):
        return (
            DiscoveredModel(id=identity),
            DiscoveredModel(id=" " + identity),
        )

    adapter.discover_models = duplicate_spellings
    with pytest.raises(ModelHubError) as exc_info:
        asyncio.run(
            service.patch_source(
                source["id"],
                {"base_url": "https://other-relay.example/v1"},
            )
        )

    assert exc_info.value.code == "discovery_failed"
    assert store.config.sources[0].base_url == "https://relay.example/v1"


def test_base_url_change_preserves_missing_inventory_exact_hops(
    monkeypatch,
    tmp_path,
):
    service, store, adapter = _service(tmp_path)
    source = asyncio.run(
        _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": "anthropic",
                "display_name": "Guarded endpoint",
                "key": "sk-test-transient-only",
            },
        )
    )
    old_credential_ref = source["credential_ref"]
    discovery_refs: list[str] = []

    async def discover_narrower(vendor, protocol, base_url, credential_ref, *, start_engine=True):
        discovery_refs.append(credential_ref)
        return (DiscoveredModel(id="replacement-only-model"),)

    adapter.discover_models = discover_narrower
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: service)
    client = app.test_client()
    origin = "http://127.0.0.1:15131"
    headers = csrf_headers(client, origin)
    replacement_url = "https://other-relay.example/v1"

    # Make the claimed exact route explicit; missing inventory only preserves
    # manual forwarding, not automatic aliases on the same Source.
    store.config.agents["claude"].routes["claude-opus-4-6"] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(source["id"], "claude-opus-4-6"),)
    )
    before_routes = store.config.agents["claude"].to_payload()["routes"]
    response = client.patch(
        f"/api/models/sources/{source['id']}",
        json={"base_url": replacement_url},
        headers=headers,
        base_url=origin,
    )

    assert response.status_code == 409
    refusal = response.get_json()
    response = client.patch(
        f"/api/models/sources/{source['id']}",
        json={"base_url": replacement_url, "force": True, **{
            key: refusal[key] for key in ("would_remove_hops", "would_interrupt")
        }}, headers=headers, base_url=origin,
    )
    assert response.status_code == 200
    committed = response.get_json()
    committed_retarget = adapter.retargeted_credentials[-1]
    assert committed_retarget[:4] == (
        old_credential_ref,
        "anthropic",
        "anthropic",
        replacement_url,
    )
    assert committed["source"]["base_url"] == replacement_url
    assert committed["source"]["credential_ref"] == committed_retarget[4]
    assert discovery_refs == [item[4] for item in adapter.retargeted_credentials]
    assert old_credential_ref in adapter.revoked
    assert committed_retarget[4] not in adapter.revoked
    assert committed["removed_hops"] == refusal["would_remove_hops"]
    # The exact route of Claude Code stays. Vibey had started on that model of the old address by itself.
    assert all(hop["backend"] == "vibey" for hop in committed["removed_hops"] if hop["menu_model"] == "claude-opus-4-6")
    assert committed["interrupted"] == refusal["would_interrupt"]
    assert store.config.sources[0].base_url == replacement_url
    assert store.config.agents["claude"].to_payload()["routes"] == before_routes
    assert service.agent_chain("claude", "claude-opus-4-6")["current"] == {
        "source_id": source["id"], "model_id": "claude-opus-4-6"
    }


def test_base_url_retarget_cancellation_revokes_only_the_uncommitted_ref(
    tmp_path,
):
    class BlockingRetargetAdapter(FakeAdapter):
        def __init__(self):
            super().__init__()
            self.retarget_started = asyncio.Event()
            self.release_retarget = asyncio.Event()

        async def retarget_api_key_credential(
            self,
            credential_ref,
            vendor,
            protocol,
            base_url,
        ):
            self.retarget_started.set()
            await self.release_retarget.wait()
            return await super().retarget_api_key_credential(
                credential_ref,
                vendor,
                protocol,
                base_url,
            )

    async def scenario():
        adapter = BlockingRetargetAdapter()
        service, store, _ = _service(tmp_path, adapter=adapter)
        source = await _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": "custom",
                "display_name": "Retarget cancellation",
                "base_url": "https://old-relay.example/v1",
                "key": "sk-test-transient-only",
            },
        )
        old_ref = source["credential_ref"]
        revoked_before = list(adapter.revoked)
        task = asyncio.create_task(
            service.patch_source(
                source["id"],
                {"base_url": "https://new-relay.example/v1"},
            )
        )
        await adapter.retarget_started.wait()
        task.cancel()
        adapter.release_retarget.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        [persisted] = store.config.sources
        replacement_ref = adapter.retargeted_credentials[0][4]
        assert persisted.credential_ref == old_ref
        assert persisted.base_url == "https://old-relay.example/v1"
        assert adapter.revoked == [*revoked_before, replacement_ref]

    asyncio.run(scenario())


def test_metadata_only_source_patch_does_not_require_engine_sync(tmp_path):
    service, store, adapter = _service(tmp_path)
    source = asyncio.run(
        _create_source(
            service,
            {
                "kind": "api_key",
                "vendor": "anthropic",
                "display_name": "Before rename",
                "key": "sk-test-transient-only",
            },
        )
    )
    sync_count = len(adapter.synced)
    adapter.fail_sync = True

    updated = asyncio.run(service.patch_source(source["id"], {"display_name": "After rename"}))

    assert updated["source"]["display_name"] == "After rename"
    assert updated["removed_hops"] == []
    assert updated["interrupted"] == []
    assert store.config.sources[0].display_name == "After rename"
    assert len(adapter.synced) == sync_count


def test_signed_organization_member_completes_models_page_bootstrap(monkeypatch, tmp_path):
    """Reported settings/models regression: status must precede all page reads."""
    client, base_url = _remote_model_hub_client(tmp_path)
    service = _seed_response_conformance_service(tmp_path)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: _as_ui_client(service))
    for path, key in (
        ("/api/models/runtime/status", "runtime"),
        ("/api/models/sources", "sources"),
        ("/api/models/agents", "agents"),
        ("/api/models/events", "events"),
        ("/api/models/usage", "usage"),
    ):
        response = client.get(path, base_url=base_url, environ_base=remote_peer())
        assert response.status_code == 200, (path, response.get_json())
        assert key in response.get_json()
    # A valid signed session still needs CSRF for writes.
    response = client.post("/api/models/runtime/start", json={}, base_url=base_url, environ_base=remote_peer())
    assert response.status_code == 403


def test_quota_endpoints_serve_hub_subscriptions_and_rate_limit_forced_refresh(monkeypatch, tmp_path):
    """MH-QUOTA-012: GET and forced-refresh routes return only hub subscriptions' parsed windows, per-Source failures, and a cached forced re-read."""

    from core.handlers.model_hub.quota import SubscriptionQuotaError

    service = _seed_response_conformance_service(tmp_path)
    service.store.config.sources.append(
        ModelHubSourceConfig(
            id="src_codexsub01",
            kind="subscription",
            vendor="openai",
            display_name="ChatGPT Pro",
            protocol="openai_responses",
            supply_channel="hub",
            billing="monthly",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[],
            credential_ref="cred_codexsub01",
        )
    )
    calls = []

    async def subscription_quota(source_id, vendor, credential_ref):
        calls.append(source_id)
        if source_id == "src_codexsub01":
            raise SubscriptionQuotaError("auth_expired")
        return {"plan": None, "windows": [{
            "id": "five_hour", "kind": "session", "label": "five_hour", "used_pct": 38.0,
            "window_seconds": 18000, "resets_at": "2026-07-23T05:00:00Z",
        }]}

    service.adapter.subscription_quota = subscription_quota
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: _as_ui_client(service))
    client = app.test_client()
    origin = "http://127.0.0.1:15131"

    response = client.get("/api/models/quota", base_url=origin)
    assert response.status_code == 200
    body = response.get_json()
    _assert_valid("quota-summary.schema.json", body["quota"])
    sources = {source["source_id"]: source for source in body["quota"]["sources"]}
    # API-key Sources have no subscription quota and are absent.
    assert set(sources) == {"src_subscribe01", "src_codexsub01"}
    assert sources["src_subscribe01"]["state"] == "ok"
    assert sources["src_subscribe01"]["windows"][0]["used_pct"] == 38.0
    assert sources["src_codexsub01"]["state"] == "auth_expired"
    assert "cred_" not in json.dumps(body)
    assert sorted(calls) == ["src_codexsub01", "src_subscribe01"]

    # Each subscription carries its API-price value; an unknown plan hides only the payback.
    assert sources["src_subscribe01"]["value"]["plan_key"] is None
    assert sources["src_subscribe01"]["value"]["multiple"] is None
    assert sources["src_subscribe01"]["value"]["period"]["basis"] == "rolling_30d"
    assert body["quota"]["value"]["price_table_date"] == "2026-07-22"
    assert body["quota"]["value"]["period"] is None
    assert "pending" not in body["quota"]

    headers = csrf_headers(client, origin)
    refreshed = client.post("/api/models/quota/refresh", headers=headers, base_url=origin)
    assert refreshed.status_code == 200
    _assert_valid("quota-summary.schema.json", refreshed.get_json()["quota"])
    # Inside the forced-refresh interval the cached snapshot answers.
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_a_config_save_never_holds_the_controller_loop(tmp_path):
    """A save waits on the cross-process config lock and a full config rewrite (#2639); the controller loop runs
    every session's turns and the gateway, so it keeps running while a save is held."""
    import threading

    service, store, _adapter = _service(tmp_path)
    entered, release = threading.Event(), threading.Event()
    released_in_time = []
    save = store.save

    def held_save(config):
        entered.set()
        # Another process holds the config lock until the loop, still free, lets it go.
        released_in_time.append(release.wait(2))
        save(config)

    store.save = held_save
    writing = asyncio.create_task(service.set_hosted_tool("web_search", {"enabled": False}))
    assert await asyncio.to_thread(entered.wait, 5)
    release.set()
    await writing
    assert released_in_time == [True]
    assert store.config.hosted_tools["web_search"].enabled is False


@pytest.mark.asyncio
async def test_a_cancelled_save_holds_the_mutation_lock_until_its_write_lands(tmp_path):
    """The write runs on in its thread after the caller is cancelled; releasing the lock early would let a later
    write start from the older snapshot and be overwritten when this one lands."""
    import threading

    service, store, _adapter = _service(tmp_path)
    entered, release = threading.Event(), threading.Event()
    save = store.save

    def held_save(config):
        entered.set()
        assert release.wait(5)
        save(config)

    store.save = held_save
    writing = asyncio.create_task(service.set_hosted_tool("web_search", {"enabled": False}))
    assert await asyncio.to_thread(entered.wait, 5)
    writing.cancel()
    await asyncio.sleep(0.05)
    assert service._mutation_lock.locked()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await writing
    assert not service._mutation_lock.locked()
    assert store.config.hosted_tools["web_search"].enabled is False
