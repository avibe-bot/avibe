"""Model routing for Vibey over Model Hub hop resolution (C-2, C-6).

Model Hub answers "how should the ``vibey`` backend call model M now" with a
``HopResolution`` (``ModelHubRuntimeRouter.resolve_hop``). ``selection_from_hop``
turns it into the loop's ``ModelEndpoint`` and ``ModelCapabilities`` and keeps
unknown capabilities ``None``; the loop applies the conservative defaults.
Transport is the provider adapter registered for the endpoint's protocol.

A ``google`` hop is called natively, at the gateway's ``/v1beta`` Gemini
surface (``vibey-gemini-native.md``). The served origin comes from
``x-avibe-served-hop`` on every protocol.

Each enabled hosted tool's route rides on the endpoint as Model Hub resolved it
(``hosted_tools``): an adapter declares a tool natively exactly where its mode
is ``native``, and pins that request to the hop's Source
(``vibey-hosted-tools.md`` §3.5, §4.1). The agent never decides nativity.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any, Awaitable, Callable, Mapping, Optional

from core.agent_core.agent.models import ModelSelection
from core.agent_core.ai.provider import (
    HostedToolRoute,
    ModelCapabilities,
    ModelEndpoint,
    ProviderAdapter,
)
from core.agent_core.messages import HOSTED_TOOLS, PROTOCOLS, ProtocolName

logger = logging.getLogger(__name__)

SelectionResolver = Callable[[], Awaitable[ModelSelection]]
ProviderFactory = Callable[[ProtocolName], ProviderAdapter]


class HopResolutionError(ValueError):
    """Model Hub returned a hop the agent cannot call."""


def _optional(value: Any, kind: type, what: str) -> Any:
    if value is None:
        return None
    if not isinstance(value, kind) or (isinstance(value, bool) and kind is not bool):
        raise HopResolutionError(f"hop capability {what} must be {kind.__name__} or null")
    return value


#: The facts of one search tool's ``hosted_tools`` entry, exactly (hop-resolution.schema.json): the declaration and
#: include values are present exactly when the tool is assumed to run natively.
_FACTS = ("assumed", "unsupported")
_SEARCH_KEYS = {"assumed": {"native", "replay", "declaration", "include"}, "unsupported": {"native", "replay"}}
#: A key an ``unsupported`` entry may carry: the hop's own Source refused the tool (C-6 ``refused``).
_REFUSED_KEY = "refused"


def _hosted_routes(raw: Any) -> dict[str, HostedToolRoute]:
    """Read the turn's search and fetch routes from ``HopResolution.hosted_tools``."""
    if not isinstance(raw, Mapping):
        raise HopResolutionError("hop has no hosted_tools")
    routes: dict[str, HostedToolRoute] = {}
    for tool, entry in raw.items():
        try:
            routes[tool] = _hosted_route(tool, entry)
        except (TypeError, ValueError, KeyError) as error:
            # Every malformed entry fails here, whatever the parse raised on it.
            raise HopResolutionError(f"hop hosted tool {tool!r} is invalid: {error}") from None
    return routes


def _hosted_route(tool: Any, entry: Any) -> HostedToolRoute:
    """One search tool's facts, exactly as the hop schema allows them: declared natively exactly when ``native`` is
    ``assumed`` (§3.4, §4.1)."""
    if tool == "web_fetch":
        if entry != {"native": "unsupported", "replay": "unsupported"}:
            raise ValueError("web_fetch is function-only, with no native replay")
        return HostedToolRoute(mode="proxy", replay=False)
    if tool not in HOSTED_TOOLS or not isinstance(entry, Mapping):
        raise ValueError("not a search tool entry")
    native, replay = entry.get("native"), entry.get("replay")
    if native not in _FACTS or replay not in _FACTS:
        raise ValueError("native and replay are each assumed or unsupported")
    refused = _REFUSED_KEY in entry
    if refused and (native != "unsupported" or entry[_REFUSED_KEY] is not True):
        raise ValueError("refused is true, and only on an unsupported entry")
    if set(entry) - {_REFUSED_KEY} != _SEARCH_KEYS[native]:
        raise ValueError(f"a {native} entry has exactly {', '.join(sorted(_SEARCH_KEYS[native]))}")
    include = entry.get("include", [])
    if not isinstance(include, list):
        raise ValueError("include must be a list")
    return HostedToolRoute(
        mode="native" if native == "assumed" else "proxy",
        replay=replay == "assumed",
        declaration=entry.get("declaration"),
        include=tuple(include),
        refused=refused,
    )


def selection_from_hop(hop: Mapping[str, Any]) -> ModelSelection:
    """Build the loop's selection from one ``HopResolution`` (hop-resolution.schema.json)."""
    if hop.get("backend") != "vibey":
        raise HopResolutionError(f"hop resolved for backend {hop.get('backend')!r}, not vibey")
    protocol = hop.get("protocol")
    if protocol not in PROTOCOLS:
        raise HopResolutionError(f"hop protocol {protocol!r} is not supported")
    for name in ("base_url", "token", "runtime_model", "provider", "source_id", "source_identity"):
        if not isinstance(hop.get(name), str) or not hop[name]:
            raise HopResolutionError(f"hop has no {name}")
    headers = hop.get("request_headers")
    if not isinstance(headers, Mapping) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in headers.items()
    ):
        raise HopResolutionError("hop request_headers must map strings to strings")
    hosted_tools = _hosted_routes(hop.get("hosted_tools"))
    raw = hop.get("capabilities")
    if not isinstance(raw, Mapping):
        raise HopResolutionError("hop has no capabilities")
    efforts = raw.get("reasoning_efforts") or []
    if not isinstance(efforts, (list, tuple)) or not all(isinstance(item, str) for item in efforts):
        raise HopResolutionError("hop capability reasoning_efforts must be a list of strings")
    steps = raw.get("context_price_steps") or []
    if not isinstance(steps, (list, tuple)) or not all(
        isinstance(size, int) and not isinstance(size, bool) and size > 0 for size in steps
    ):
        raise HopResolutionError("hop capability context_price_steps must be a list of positive integers")
    google_subscription = hop.get("google_subscription") is True and protocol == "google" and hop["provider"] == "gemini"
    aliases = {}
    if google_subscription and efforts:
        from core.session_route_succession import _EFFORT_ORDER, _nearest_effort

        # Native levels are validated strictly; a carried selection may belong to the previous hop.
        aliases = {value: _nearest_effort(value, list(efforts)) for value in _EFFORT_ORDER if value not in efforts}
    capabilities = ModelCapabilities(
        context_window=_optional(raw.get("context_window"), int, "context_window"),
        input_limit=_optional(raw.get("input_limit"), int, "input_limit"),
        max_output_tokens=_optional(raw.get("max_output_tokens"), int, "max_output_tokens"),
        supports_tools=_optional(raw.get("supports_tools"), bool, "supports_tools"),
        supports_images=_optional(raw.get("supports_images"), bool, "supports_images"),
        supports_reasoning=_optional(raw.get("supports_reasoning"), bool, "supports_reasoning"),
        reasoning_efforts=tuple(efforts),
        effort_aliases=aliases,
        context_price_steps=tuple(sorted(steps)),
    )
    base_url = hop["base_url"]
    raw_cache_ttl = hop.get("cache_ttl")
    if raw_cache_ttl is not None and (
        not isinstance(raw_cache_ttl, str)
        or raw_cache_ttl not in {"5m", "30m", "1h", "12h"}
    ):
        raise HopResolutionError("hop cache_ttl is invalid")
    cache_ttl = raw_cache_ttl
    raw_cache_ttl_wire = hop.get("cache_ttl_wire", False)
    if not isinstance(raw_cache_ttl_wire, bool):
        raise HopResolutionError("hop cache_ttl_wire is invalid")
    cache_ttl_wire = raw_cache_ttl_wire
    if cache_ttl_wire and cache_ttl not in {"30m", "12h"}:
        raise HopResolutionError("hop cache_ttl_wire requires 30m or 12h")
    raw_developer_instructions_wire = hop.get("developer_instructions_wire", False)
    if not isinstance(raw_developer_instructions_wire, bool):
        raise HopResolutionError("hop developer_instructions_wire is invalid")
    developer_instructions_wire = raw_developer_instructions_wire
    reasoning = hop.get("responses_reasoning")
    if reasoning is not None and (protocol != "openai_responses" or reasoning not in ("part", "parts")):
        raise HopResolutionError("hop responses_reasoning is invalid")
    endpoint = ModelEndpoint(
        protocol=protocol,
        base_url=base_url,
        model_id=hop["runtime_model"],
        token=hop["token"],
        request_headers=dict(headers),
        provider=hop["provider"],
        cache_ttl=cache_ttl,
        cache_ttl_wire=cache_ttl_wire,
        developer_instructions_wire=developer_instructions_wire,
        responses_reasoning=reasoning,
        source_id=hop["source_id"],
        source_identity=hop["source_identity"],
        via_hub=True,
        google_subscription=google_subscription,
        native_responses_grant=(hop.get("native_responses_grant") if protocol == "openai_responses"
                                and isinstance(hop.get("native_responses_grant"), str) else None),
        hosted_tools=hosted_tools,
    )
    return ModelSelection(endpoint=endpoint, capabilities=capabilities)


class HubModelRouter:
    """``ModelRouter`` for one run: a fresh hop for every model attempt (C-6 item 3).

    ``first`` is the selection the adapter already resolved during preflight; the
    loop's first request reuses it. Every later request resolves again: the next
    one after a tool batch, and one that answers a retryable error or a refusal
    (``vibey-hosted-tools.md`` §3.5). A later resolution may name another model,
    since the adapter follows its Session; the Turn's tool list stays ``preflight``'s.
    """

    def __init__(
        self,
        resolve: SelectionResolver,
        providers: ProviderFactory,
        *,
        first: Optional[ModelSelection] = None,
        activate_first: SelectionResolver | None = None,
    ) -> None:
        self._activate_first = activate_first
        self._resolve = resolve
        self._providers = providers
        self._first = first
        #: The route preflight resolved; the Turn's tool list is fixed from it.
        self.preflight = first
        #: The hop the Turn runs on now, its latest resolution. The gateway answers the Turn's requests only on that
        #: hop's credential (C-6 item 3), so the Turn's hosted calls go out on it too.
        self.current = first
        self.prefix_declarations: tuple[tuple[str, ...], Mapping[str, Any]] | None = None
        self._adapters: dict[str, ProviderAdapter] = {}

    async def resolve(self) -> ModelSelection:
        if self._first is not None:
            selection, self._first = self._first, None
            activate, self._activate_first = self._activate_first, None
            if activate is not None:
                selection = await activate()
        else:
            selection = await self._resolve()
        selection = self.prompt_route(selection)
        self.current = selection
        return selection

    def prompt_route(self, selection: ModelSelection) -> ModelSelection:
        """Only the saved route's declarations are cached; fallbacks and live refusals remain authoritative."""
        from modules.agents.vibey.prompt_snapshot import frozen_hosted, route_identity

        if self.prefix_declarations is not None:
            route, hosted = self.prefix_declarations
            if route_identity(selection.endpoint) == route:
                selection = replace(selection, endpoint=replace(selection.endpoint, hosted_tools=frozen_hosted(selection.endpoint, hosted)))
        return selection

    def provider_for(self, protocol: ProtocolName) -> ProviderAdapter:
        adapter = self._adapters.get(protocol)
        if adapter is None:
            adapter = self._adapters[protocol] = self._providers(protocol)
        return adapter

    async def aclose(self) -> None:
        """Close every adapter, best effort: run cleanup never changes the Turn's outcome."""
        adapters, self._adapters = list(self._adapters.items()), {}
        for protocol, adapter in adapters:
            close = getattr(adapter, "aclose", None)
            if close is None:
                continue
            try:
                await close()
            except Exception:
                logger.warning("Vibey could not close its %s provider adapter", protocol, exc_info=True)


def checkpoint_lane(gateway, providers: ProviderFactory):
    """One pool per gateway, not one per adapter or backend generation."""
    from core.agent_core.agent.background import CheckpointLane

    if gateway is None:
        return None
    if gateway.checkpoint_lane is not None:
        return gateway.checkpoint_lane

    @asynccontextmanager
    async def open_route(route, selected: ModelSelection):
        async with gateway.checkpoint_endpoint(route) as (base, token, headers):
            suffix = "v1beta" if selected.endpoint.protocol == "google" else "v1"
            private = replace(selected, endpoint=replace(selected.endpoint, base_url=f"{base}/{suffix}", token=token,
                                                         request_headers=headers))

            async def resolve() -> ModelSelection:
                return private

            router = HubModelRouter(resolve, providers)
            try:
                yield router
            finally:
                await router.aclose()

    def freeze(session_id: str, selected: ModelSelection):
        # Copy routing facts before the foreground Turn ends, not its transport authority.
        endpoint = selected.endpoint
        route = gateway.correlation.prepared_gateway_route(backend="vibey", token=endpoint.token)
        if (not route or not route.primary_origin or not route.primary_identity
                or route.primary_identity != endpoint.source_identity or route.source_id != endpoint.source_id
                or gateway.correlation.credential_scope("vibey", endpoint.token) != f"vibey:{session_id}"):
            raise HopResolutionError("No matching checkpoint route")
        return open_route(route, replace(selected, endpoint=replace(
            endpoint, token="", request_headers={}, native_responses_grant=None, native_responses_refusal=None,
        )))

    gateway.checkpoint_lane = CheckpointLane(freeze)
    return gateway.checkpoint_lane


def registry_providers(*, media_loader: Any, client: Any = None) -> ProviderFactory:
    """Provider adapters from the ``ai`` registry, speaking to the Model Hub gateway.

    In gateway mode each adapter reads the served origin from ``x-avibe-served-hop``
    with the engine's own resolver, the one owner of that C-6 rule.
    """

    def create(protocol: ProtocolName) -> ProviderAdapter:
        from core.agent_core.ai.registry import create_adapter

        return create_adapter(protocol, client=client, media_loader=media_loader, gateway=True)

    return create
