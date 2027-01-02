"""Hosted-tool facts and the Tools read (``vibey-hosted-tools.md`` §3).

Nothing here probes or guesses. A search tool is ``assumed`` on a hop when the
overlay offers it there (``runs_on``) and no current refusal exists; Vibey then
decides what each request declares. Search tools that are not native run
through the executor chain, the Sources whose vendor offers the tool, each on
its vendor's lightweight model. ``image_generate`` names its model, chosen from
the image models the user's Sources make available. A ``custom`` Source names no
vendor: each model it serves takes the priors of the vendor that claims it
(``prior_vendor``), so a compatible relay runs what that vendor's own key would.

Every function is pure over a config snapshot and a ``HostedEvidence`` reader,
so it is safe off the loop and decides the same way wherever it is asked.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Final, Literal, Mapping, Optional
from urllib.parse import urlsplit

from config.v2_config import (
    KEYLESS_EXA_SOURCE_ID,
    WEB_FETCH_ACTIVE,
    model_hub_builtin_sources,
    model_hub_builtin_source,
    model_hub_builtin_search_sources,
    is_builtin_search_source_id,
    MODEL_HUB_HOSTED_TOOLS,
    MODEL_HUB_SEARCH_TOOLS,
    ModelHubConfig,
    ModelHubHostedToolConfig,
    ModelHubImageModelChoice,
    ModelHubExecutorSettings,
    ModelHubSearchServiceSettings,
    ModelHubSourceConfig,
    hosted_tool_setting,
    is_model_hub_model_id,
    is_model_hub_source_id,
    model_hub_executor_order,
    model_hub_search_service,
)
from vibe.backend_model_catalog import (
    IMAGE_PROTOCOLS,
    HostedToolSpec,
    ImageModelSpec,
    bundled_provider_vendors,
    antigravity_search_model,
    hosted_tool_spec,
    image_key_route,
    listed_image_spec,
    provider_image_models,
    provider_overlay_entry,
    search_model_rows,
    source_executor_models,
    source_image_models,
)

from core.model_hub_engine_manifest import EngineManifestError, release_revision

from .capability_evidence import (
    HOSTED_TOOL_ASPECTS,
    CapabilityEvidenceStore,
    EvidenceFeature,
    EvidenceRecord,
    identity_digest,
    utc_text,
    wire_stamp,
)
from .hosted_turn import ExecutorSlot, TurnHostedTools
from .pricing import model_price

if TYPE_CHECKING:
    from .source_filter_rewrite import RewriteRunner

SpecLookup = Callable[[str, str, str, str], Optional[HostedToolSpec]]
# The engine release when the engine manifest cannot be read. It names no release, so a refusal learned under it
# never matches a real one.
UNKNOWN_ENGINE_RELEASE = "unknown-engine"
NATIVE_REPLAY_PROTOCOLS: frozenset[str] = frozenset({"anthropic", "openai_responses", "google"})

IMAGE_TOOL: Final = "image_generate"
IMAGE_CALL: Final = EvidenceFeature.hosted(IMAGE_TOOL, "call")

# S2b-2 activates the read and chain together; release with S6 disclosure. Not a user toggle.
SEARCH_SERVICES_ACTIVE: Final = True

Assumption = Literal["assumed", "unsupported"]


def credential_eligible(source: ModelHubSourceConfig) -> bool:
    """Hub-connected subscriptions and API keys may run hosted tools; native CLI credentials may not."""

    return source.supply_channel == "hub"


def _serves(source: ModelHubSourceConfig, model_id: str) -> bool:
    """Whether a hub Source serves this model by its admission rule.

    An API-key Source serves any model it does not list as a retired tombstone; a subscription only its listed
    models.
    """

    listed = next((model for model in source.models if model.id == model_id), None)
    return not listed.retired if listed is not None else source.kind == "api_key"


def _antigravity(source: ModelHubSourceConfig) -> bool:
    return source.vendor == "gemini" and source.kind == "subscription"


def _search_eligible(source: ModelHubSourceConfig) -> bool:
    # The xAI subscription executor hides X search traces. Keep both search functions on their
    # existing proxy paths; switching the wire must not make the plan a search executor either.
    return credential_eligible(source) and not (source.kind == "subscription" and source.vendor == "xai")


def runs_on(source: ModelHubSourceConfig, model_id: str, tool: str, *, spec_for: SpecLookup) -> Optional[HostedToolSpec]:
    """The declaration a search ``tool`` runs with natively on this (Source, model), or None where it cannot.

    One rule for every place that asks: a hop's facts, an executor candidate,
    and admission. The Source is connected to the hub (Vibey speaks each
    Source's own protocol, so its path is untranslated), it serves the model,
    and the overlay declares the tool for it.
    """

    if not _search_eligible(source):
        return None
    # A Gemini subscription supports Google Search alone, never alongside the agent's functions.
    if _antigravity(source) or not _serves(source, model_id):
        return None
    return spec_for(source.vendor, source.protocol, model_id, tool)


def _executor_runs_on(source: ModelHubSourceConfig, model_id: str, tool: str, *, spec_for: SpecLookup) -> Optional[HostedToolSpec]:
    """Both callers already require an active listed row; do not rescan the inventory."""

    if not _search_eligible(source) or (_antigravity(source) and not antigravity_search_model(model_id)):
        return None
    return spec_for(source.vendor, source.protocol, model_id, tool)


@dataclass(frozen=True)
class HostedEvidence:
    """A reader over the evidence store that applies the current wire stamp. Take one per resolution."""

    store: CapabilityEvidenceStore
    engine: str
    avibe: str
    # Identities of Sources that refused to search apart (``_forgets_its_search``). In memory: a restart tries again.
    searches_itself: frozenset[str] = frozenset()

    def wire_for(self, source: ModelHubSourceConfig, model_id: str) -> str:
        return wire_stamp(engine=self.engine, avibe=self.avibe, source=source, model_id=model_id)

    def refusal(self, source: ModelHubSourceConfig, model_id: str, feature: EvidenceFeature) -> Optional[EvidenceRecord]:
        return self.store.refusal(source, model_id, feature, wire=self.wire_for(source, model_id))

    def unsupported(self, source: ModelHubSourceConfig, model_id: str, feature: EvidenceFeature) -> bool:
        return self.refusal(source, model_id, feature) is not None


# The engine release that stops injecting AGY built-in function declarations into a search-only request.
_ANTIGRAVITY_SEARCH_EXECUTOR_REVISION: Final = (8, 1, 28, 3)


def _engine_supports_antigravity_search_executor(engine: str | None) -> bool:
    if not engine:
        return False
    try:
        return release_revision(engine) >= _ANTIGRAVITY_SEARCH_EXECUTOR_REVISION
    except EngineManifestError:
        return False


def _executor_on_engine(source: ModelHubSourceConfig, evidence: HostedEvidence) -> bool:
    """Whether the running engine can serve this Source executor without a wasted upstream rejection.

    Before engine ``v8.1.28-3`` the AGY content profile adds built-in function declarations to a search-only
    request, so an Antigravity source executor would always be rejected as mixed tools; do not offer it as one.
    """

    return not _antigravity(source) or _engine_supports_antigravity_search_executor(evidence.engine)


# A provider's dated snapshot of a model id, as `claude-haiku-4-5-20251001` is of `claude-haiku-4-5`.
_DATED_SNAPSHOT: Final = re.compile(r"-\d{4}-?\d{2}-?\d{2}$")


@dataclass(frozen=True)
class HostedToolFacts:
    """What priors and evidence say about one search tool on one hop (§3.4).

    ``declaration`` and ``include`` are set exactly when ``native`` is ``assumed``. ``refused`` says the tool runs on
    the hop but the hop's (Source, model) refused a call, the one ``unsupported`` a proxied call falls back from.
    """

    native: Assumption
    replay: Assumption
    declaration: Optional[Mapping[str, Any]] = None
    include: tuple[str, ...] = ()
    refused: bool = False


def hosted_tool_facts(
    source: ModelHubSourceConfig, model_id: str, tool: str, *, evidence: HostedEvidence, spec_for: SpecLookup
) -> HostedToolFacts:
    spec = runs_on(source, model_id, tool, spec_for=spec_for)
    if spec is None:
        return HostedToolFacts(native="unsupported", replay="unsupported")
    if evidence.unsupported(source, model_id, EvidenceFeature.hosted(tool, "call")):
        return HostedToolFacts(native="unsupported", replay="unsupported", refused=True)
    replay: Assumption = (
        "assumed"
        if "replay" in HOSTED_TOOL_ASPECTS[tool]
        and source.protocol in NATIVE_REPLAY_PROTOCOLS
        and not evidence.unsupported(source, model_id, EvidenceFeature.hosted(tool, "replay"))
        else "unsupported"
    )
    return HostedToolFacts(native="assumed", replay=replay, declaration=spec.declaration, include=tuple(spec.include))


def enabled_tools(config: ModelHubConfig) -> tuple[str, ...]:
    """The tools a turn would declare now, in catalog order: every tool the user has not turned off."""

    return tuple(tool for tool in MODEL_HUB_HOSTED_TOOLS
                 if (tool != "web_fetch" or WEB_FETCH_ACTIVE) and hosted_tool_setting(config, tool).enabled)


def _vibey_order(config: ModelHubConfig) -> list[ModelHubSourceConfig]:
    """Every Source, Vibey's Source order first."""

    by_id = {source.id: source for source in config.sources}
    ordered = [by_id[source_id] for source_id in config.agents["vibey"].sources.order if source_id in by_id]
    return ordered + [source for source in config.sources if source not in ordered]


@dataclass(frozen=True)
class ExecutorCandidate:
    """A Source that can run a proxied search: its vendor's lightweight model and the declaration it runs with."""

    source: ModelHubSourceConfig
    model_id: str
    declaration: Mapping[str, Any]
    include: tuple[str, ...]
    price: Any = None
    kind: str = "model"
    settings: Mapping[str, Any] | None = None


def executor_candidates(
    config: ModelHubConfig, tool: str, *, evidence: HostedEvidence, spec_for: SpecLookup
) -> tuple[ExecutorCandidate, ...]:
    """The executor chain for a search tool, in effective order (§6).

    Sources whose vendor offers the tool natively on the executor model they
    list (``listed_executor_model``), with no current refusal for that pair:
    the user's ``executor_order`` first, then Vibey's Source order.
    """

    if tool == "web_fetch":
        from .fetch_readers import fetch_candidates
        return fetch_candidates(config) if WEB_FETCH_ACTIVE else ()
    if tool not in MODEL_HUB_SEARCH_TOOLS:
        return ()
    candidates: dict[str, ExecutorCandidate] = {}
    for source in _vibey_order(config):
        model_id = listed_executor_model(source, tool, spec_for=spec_for, evidence=evidence)
        candidate = executor_candidate(source, model_id, tool, evidence=evidence, spec_for=spec_for) if model_id else None
        if candidate is not None:
            candidates[source.id] = candidate
    setting = hosted_tool_setting(config, tool)
    if tool == "web_search" and SEARCH_SERVICES_ACTIVE:
        return _search_chain(config, setting, candidates)
    order = setting.executor_order or ()
    first = [candidates[source_id] for source_id in order if source_id in candidates]
    return tuple(first + [candidate for source_id, candidate in candidates.items() if source_id not in order])


def _search_chain(
    config: ModelHubConfig, setting: ModelHubHostedToolConfig, models: Mapping[str, ExecutorCandidate],
) -> tuple[ExecutorCandidate, ...]:
    """One role per Source; stale/unnamed service roles precede the first model, without a config write.

    A role the user turned off, a service's or a model executor's, follows every other at the end, never tried. A
    model executor turned off is placed as if on, then moved to the end, so the others keep their places.
    """

    services: dict[str, ExecutorCandidate] = {}
    remaining = {
        source_id: replace(candidate, settings={"enabled": source_id not in setting.executors})
        for source_id, candidate in models.items()
    }
    disabled: list[ExecutorCandidate] = []
    ordered = _vibey_order(config)
    builtins = [source for source in model_hub_builtin_search_sources()
                if (service := model_hub_search_service(source)) is not None
                and (service["default_in_chain"] or source.id in setting.services)]
    ordered.extend(builtins)
    by_id = {source.id: source for source in ordered}
    first = [by_id[sid] for sid in (setting.service_order or ()) if sid in by_id and by_id[sid].protocol == "search"]
    # Tool-only search Sources keep their saved/source order first. Official
    # model Sources that auto-enroll a search API (currently DeepSeek) follow,
    # then the built-in keyless Exa, and only then model executors. Do not use
    # protocol alone here: DeepSeek is an OpenAI-compatible model Source whose
    # search service still belongs before keyless Exa in the automatic chain.
    tool_services = [
        source for source in ordered
        if source.protocol == "search" and not is_builtin_search_source_id(source.id)
    ]
    auto_model_services = [
        source for source in ordered
        if source.protocol != "search"
        and not is_builtin_search_source_id(source.id)
        and model_hub_search_service(source) is not None
    ]
    model_sources = [
        source for source in ordered
        if not is_builtin_search_source_id(source.id)
        and model_hub_search_service(source) is None
    ]
    sources = first + [source for source in tool_services if source not in first]
    sources += auto_model_services
    sources += [source for source in builtins if source not in first]
    sources += model_sources
    for source in sources:
        service = model_hub_search_service(source)
        settings = search_service_settings(setting, source)
        if service is None or settings is None:
            continue
        candidate = ExecutorCandidate(source, service["service_id"], {}, (), kind="service", settings=settings)
        if settings["enabled"]:
            services[source.id] = candidate
            remaining.pop(source.id, None)
        elif source.id not in remaining:
            disabled.append(candidate)
    automatic = {**services, **remaining}
    kinds = setting.executor_order_kinds or {}
    named = [
        automatic[sid] for sid in (setting.executor_order or ())
        if sid in automatic and automatic[sid].kind == kinds.get(sid, "model")
    ]
    named_ids = {candidate.source.id for candidate in named}
    additions = [c for sid, c in services.items() if sid not in named_ids]
    # A last_in_chain service the order does not name follows every other service, wherever the user put those.
    last = [c for c in additions if model_hub_search_service(c.source).get("last_in_chain")]
    position = next((i for i, c in enumerate(named) if c.kind == "model"), len(named))
    chain = named[:position] + [c for c in additions if c not in last] + named[position:]
    behind = max((i for i, c in enumerate(chain, 1) if c.kind == "service"), default=0)
    chain = (chain[:behind] + last + chain[behind:]
             + [c for sid, c in remaining.items() if sid not in named_ids] + disabled)
    off = [candidate for candidate in chain if candidate.kind == "model" and not candidate.settings["enabled"]]
    return tuple([candidate for candidate in chain if candidate not in off] + off)


_LIGHT_FAMILIES: Final = (
    re.compile(r"^(?:claude-haiku|gpt-.*-luna|gemini-(?:.*-)?flash-lite|grok-.*-non-reasoning)(?:-|$)"),
    re.compile(r"^(?:gpt-.*-mini|gemini-(?:.*-)?flash|grok-.*-fast)(?:-|$)"),
    re.compile(r"^(?:grok-.*-mini|gpt-.*-nano)(?:-|$)"),
)


def _executor_order(source: ModelHubSourceConfig, hints: tuple[str, ...]) -> list[str]:
    """Hints, then light tiers, then lowest standard cost (equal input and output token counts)."""
    rows = search_model_rows()
    ranked = []
    for model in source.models:
        if model.retired or (source.kind == "subscription" and model.provenance != "discovered"):
            continue
        bare = model.id.removeprefix("models/")
        base = _DATED_SNAPSHOT.sub("", bare)
        hint = next((i for i, entry in enumerate(hints) if bare == entry or base == entry), None)
        released = ""
        if hint is not None:
            rank = (0, hint, bare != hints[hint])
        elif model.provenance == "discovered":
            leaf = bare.rsplit("/", 1)[-1]
            tier = next((i for i, pattern in enumerate(_LIGHT_FAMILIES) if pattern.match(leaf)), None)
            if tier is not None:
                rank = (1, tier)
            else:
                claims = rows.get(bare, {})
                row = claims.get(source.vendor)
                if source.vendor == "custom" and len(claims) == 1:
                    row = next(iter(claims.values()))
                price = model_price(row.cost) if row else None
                released = row.release_date if row else ""
                rank = (2, price.input + price.output if price else float("inf"))
        else:
            continue
        # A snapshot date isn't a minor version. Prefer the rolling ID at the same
        # version, then newest snapshot. Avoid converting arbitrary IDs to ints.
        digits = (n.lstrip("0") or "0" for n in re.findall(r"[0-9]+", base))
        version = tuple((len(n), n) for n in digits)
        snapshot = bare[len(base):].replace("-", "")
        ranked.append((rank, released, version, not snapshot, snapshot, model.id))
    ranked.sort(key=lambda item: item[1:], reverse=True)
    ranked.sort(key=lambda item: item[0])
    return [item[-1] for item in ranked]


def listed_executor_model(
    source: ModelHubSourceConfig, tool: str, *, spec_for: SpecLookup, evidence: HostedEvidence | None = None,
) -> Optional[str]:
    """Select an active listed model, never an unlisted API-key passthrough (§6).

    An executor-enabled overlay supplies hints, not an allowlist. Each tool
    independently skips models without its declaration on the executor wire.
    """
    hints = source_executor_models(source.vendor, source.protocol)
    if not hints or not credential_eligible(source):
        return None
    for model_id in _executor_order(source, hints):
        if _executor_runs_on(source, model_id, tool, spec_for=spec_for) is None:
            continue
        if evidence is not None and evidence.unsupported(source, model_id, EvidenceFeature.hosted(tool, "call")):
            continue
        return model_id
    return None


def refused_executors(
    config: ModelHubConfig, tool: str, *, evidence: HostedEvidence, spec_for: SpecLookup,
    frozen: tuple[ExecutorSlot, ...] = (),
) -> tuple[ModelHubSourceConfig, ...]:
    """The Sources that would run ``tool`` as executors but for a current refusal of it, in Vibey's Source order.

    What sets a call with no executor apart from one with no Source to run it: these Sources exist and their
    upstream refused the tool, so the fix is clearing that refusal, not adding a key.
    """

    refused = []
    slots = {slot.source_id: slot for slot in frozen if slot.kind == "model"}
    for source in _vibey_order(config):
        # A newly eligible sibling cannot replace the model frozen for this turn.
        slot = slots.get(source.id)
        if slot is not None:
            if slot.identity != identity_digest(source):
                continue
            model_id = slot.model_id
        else:
            model_id = listed_executor_model(source, tool, spec_for=spec_for)
        if (
            model_id is not None
            and _executor_on_engine(source, evidence)
            and evidence.unsupported(source, model_id, EvidenceFeature.hosted(tool, "call"))
            and (slot is not None or listed_executor_model(source, tool, spec_for=spec_for, evidence=evidence) is None)
        ):
            refused.append(source)
    return tuple(refused)


def executor_candidate(
    source: ModelHubSourceConfig, model_id: str, tool: str, *, evidence: HostedEvidence, spec_for: SpecLookup
) -> Optional[ExecutorCandidate]:
    """This (Source, model) as an executor of ``tool``, or None: listed, running the tool, and not refused it.

    The one rule for building a chain and for admitting a turn's frozen slot
    again, so a slot stays good while its model is still listed and runnable,
    even after the Source lists a model its vendor prefers.
    """

    if not any(model.id == model_id and not model.retired and (
        source.kind == "api_key" or model.provenance == "discovered"
    ) for model in source.models):
        return None
    if not _executor_on_engine(source, evidence):
        return None
    spec = _executor_runs_on(source, model_id, tool, spec_for=spec_for)
    if spec is None or evidence.unsupported(source, model_id, EvidenceFeature.hosted(tool, "call")):
        return None
    return ExecutorCandidate(source, model_id, spec.declaration, tuple(spec.include), spec.price)


def executor_vendors(tool: str) -> tuple[str, ...]:
    """The vendors whose Sources can run a proxied search ``tool``: one of their executor models' families declares it."""

    vendors = []
    for vendor, entry in bundled_provider_vendors().items():
        families = (provider_overlay_entry(vendor, model_id) for model_id in entry.executor_models)
        if any(family is not None and any(tool in specs for specs in family.hosted_tools.values()) for family in families):
            vendors.append(vendor)
    return tuple(sorted(vendors))


@dataclass(frozen=True)
class ImageChoice:
    """One image model ``image_generate`` may name, on the Source that serves it, under that Source's identity."""

    source_id: str
    model_id: str
    description: str
    params: tuple[str, ...]
    size_forms: tuple[str, ...]
    spec: ImageModelSpec
    identity: str = ""


@dataclass(frozen=True)
class ImageChoices:
    """The image models available now: the default first, the rest sorted by id. Empty when none is."""

    models: tuple[ImageChoice, ...]
    default: Optional[ImageChoice]
    saved_default: Optional[ModelHubImageModelChoice] = None
    saved_default_available: bool = False


def retained_image_model_ids(source: ModelHubSourceConfig, evidence: CapabilityEvidenceStore) -> tuple[str, ...]:
    """Restore previously implicit catalog images that succeeded on this exact key binding."""

    if (
        source.kind != "api_key"
        or not source.credential_ref
        or not credential_eligible(source)
        or not image_key_route(source.vendor, source.protocol)
    ):
        return ()
    catalog = provider_image_models(source.vendor)
    if not catalog:
        return ()
    listed = {model.id for model in source.models}  # A retired row is also an explicit inventory decision.
    identity = identity_digest(source)
    retained = []
    for spec in catalog:
        if spec.id in listed or source.kind not in spec.kinds:
            continue
        success = evidence.get(source.id, spec.id, IMAGE_CALL, "verified")
        if success is None or success.source_identity != identity or success.mode != "direct":
            continue
        # A refusal on this identity outweighs history for a model the source still does not list.
        # A release change alone supplies no new inventory evidence for it.
        refusal = evidence.get(source.id, spec.id, IMAGE_CALL, "unsupported")
        if refusal is None or refusal.source_identity != identity:
            retained.append(spec.id)
    return tuple(retained)


def image_models_of(
    source: ModelHubSourceConfig, *, retained_ids: tuple[str, ...] = (),
) -> tuple[ImageModelSpec, ...]:
    """Discover image capabilities once per inventory on the resolution worker."""

    if not credential_eligible(source) or source.protocol not in IMAGE_PROTOCOLS:
        return ()
    # OAuth inventory comes directly from CPA; a manual name cannot add a native route.
    listed = tuple(model.id for model in source.models if not model.retired
                   and (source.kind == "api_key" or model.provenance == "discovered"))
    specs = source_image_models(source.vendor, source.protocol, (*listed, *retained_ids))
    if source.kind == "subscription" and source.vendor == "gemini":
        # Only Antigravity, not an OpenAI-compatible Gemini key, has this native edit route.
        specs = tuple(replace(spec, params=("images", "n", "size")) for spec in specs)
    return tuple(spec for spec in specs if source.kind in spec.kinds)


def _image_aliases(config: ModelHubConfig, evidence: HostedEvidence) -> tuple[tuple[str, str, frozenset[str]], ...]:
    """Freeze API-key inventory without adding chat or unclassified IDs to any prompt."""

    aliases = []
    for source in _vibey_order(config):
        if source.kind != "api_key" or not credential_eligible(source) or not image_key_route(source.vendor, source.protocol):
            continue
        # Check the cheap key first: computing a wire stamp for every chat ID
        # would scan large Source inventories once per model.
        ids = frozenset(
            m.id for m in source.models if not m.retired and not (
                evidence.store.get(source.id, m.id, IMAGE_CALL, "unsupported")
                and evidence.unsupported(source, m.id, IMAGE_CALL)
            )
        )
        aliases.append((source.id, identity_digest(source), ids))
    return tuple(aliases)


@dataclass(frozen=True)
class ImageInventory:
    """One standalone RPC's advertised models (default first) and explicit-only aliases."""

    models: tuple[ImageChoice, ...]
    aliases: tuple[tuple[str, str, frozenset[str]], ...]


def live_image_inventory(config: ModelHubConfig, *, evidence: HostedEvidence) -> ImageInventory | None:
    if not hosted_tool_setting(config, IMAGE_TOOL).enabled:
        return None
    return ImageInventory(image_choices(config, evidence=evidence).models, _image_aliases(config, evidence))


def image_for_call(inventory: ImageInventory, model_id: str) -> ImageChoice | None:
    if not model_id:
        return inventory.models[0] if inventory.models else None
    for choice in inventory.models:
        if choice.model_id == model_id:
            return choice
    for source_id, identity, ids in inventory.aliases:
        if model_id in ids:
            spec = listed_image_spec(model_id)
            return ImageChoice(source_id, model_id, spec.description, spec.params, spec.size_forms, spec, identity)
    return None


def image_choices(config: ModelHubConfig, *, evidence: HostedEvidence) -> ImageChoices:
    """The ``image_generate`` choices (§7.2): each available image model once, the default first.

    A pair with a current refusal is not available. An id two Sources offer is
    served by the first in Vibey's order, unless the saved default names the
    other. The default is the saved one if available, else the same model id on
    another Source, else the first available model in catalog order.
    """

    saved = hosted_tool_setting(config, IMAGE_TOOL).default_image
    available: list[ImageChoice] = []
    for source in _vibey_order(config):
        retained_ids = retained_image_model_ids(source, evidence.store) if config.enabled else ()
        for spec in image_models_of(source, retained_ids=retained_ids):
            if evidence.unsupported(source, spec.id, IMAGE_CALL):
                continue
            available.append(ImageChoice(
                source.id, spec.id, spec.description, spec.params, spec.size_forms, spec, identity_digest(source),
            ))
    if not available:
        return ImageChoices((), None, saved, False)
    saved_choice = next(
        (
            choice for choice in available
            if saved is not None and (choice.source_id, choice.model_id) == (saved.source_id, saved.model_id)
        ),
        None,
    )
    by_id: dict[str, ImageChoice] = {}
    for choice in available:
        by_id.setdefault(choice.model_id, choice)
    if saved_choice is not None:
        by_id[saved_choice.model_id] = saved_choice
    default = saved_choice or (by_id.get(saved.model_id) if saved is not None else None) or by_id[available[0].model_id]
    rest = sorted((choice for model_id, choice in by_id.items() if model_id != default.model_id), key=lambda c: c.model_id)
    return ImageChoices((default, *rest), default, saved, saved_choice is not None)


def admitted_image(config: ModelHubConfig, choice: ImageChoice, *, evidence: HostedEvidence) -> ModelHubSourceConfig | None:
    """The Source a frozen choice runs on, if this snapshot still admits it (§7.4): None otherwise.

    The same Source under the same identity, still serving the model on a verified credential kind, with no
    current refusal of the pair.
    """

    source = next((item for item in config.sources if item.id == choice.source_id), None)
    if (
        source is None
        or identity_digest(source) != choice.identity
        or not credential_eligible(source)
        or source.kind not in choice.spec.kinds
        or evidence.unsupported(source, choice.model_id, IMAGE_CALL)
    ):
        return None
    listed = any(m.id == choice.model_id and not m.retired and (
        source.kind == "api_key" or m.provenance == "discovered"
    ) for m in source.models)
    if listed or (config.enabled and choice.model_id in retained_image_model_ids(source, evidence.store)):
        return source
    return None


def _model_uses_own_source_google_search(model_id: str | None) -> bool:
    """Whether this turn's model takes its Antigravity Source's own Google Search first.

    Product scope (2026-12-17): every model an Antigravity subscription Source serves (Gemini and Claude alike).
    Narrowing this to ``gemini-*`` is this one condition.
    """

    return bool(model_id and model_id.strip())


def _forgets_its_search(
    source: ModelHubSourceConfig, model_id: str, *, evidence: HostedEvidence, spec_for: SpecLookup,
) -> bool:
    """Whether a chat is better off when this Source searches apart.

    OpenAI returns the pages' addresses and no content, so only the answer that searched sees what it found. The model
    then takes back what it has just said rightly, or searches again, as soon as it goes on working; and an agent goes
    on after each search, for it speaks by a tool. A Source that refuses to search apart keeps its own.

    A relay of Gemini may serve ``googleSearch`` alone and drop it without a word beside functions, which every chat
    has. Nothing refuses, so nothing is learned, and the model tells people that it cannot search.
    """

    if evidence.searches_itself and identity_digest(source) in evidence.searches_itself:
        return False
    spec = runs_on(source, model_id, "web_search", spec_for=spec_for)
    return spec is not None and (not spec.results_in_history or (source.protocol == "google" and _at_no_vendors_own(source)))


def _at_no_vendors_own(source: ModelHubSourceConfig) -> bool:
    """Whether the Source's host belongs to no vendor. Google's own address stays Google's when somebody enters it."""

    from vibe.model_hub_runtime.api_key_vendors import official_api_key_hosts

    return bool(source.base_url) and (urlsplit(source.base_url).hostname or "").lower() not in official_api_key_hosts()


def _own_source_executor(
    config: ModelHubConfig, candidates: tuple[ExecutorCandidate, ...], source_id: str | None, primary_model_id: str | None,
    *, evidence: HostedEvidence, spec_for: SpecLookup,
) -> Optional[ExecutorCandidate]:
    """The turn's own Source as its search executor, where its model cannot search itself or would forget what it found."""

    if source_id is None or not primary_model_id or not _model_uses_own_source_google_search(primary_model_id):
        return None
    listed = next((item for item in candidates if item.source.id == source_id and item.kind == "model"), None)
    source = listed.source if listed is not None else next((item for item in config.sources if item.id == source_id), None)
    # Turned off as a searcher, it is not asked, whether or not it lists one of the light models that make a candidate.
    if source is None or source_id in hosted_tool_setting(config, "web_search").executors:
        return None
    if _antigravity(source):
        return listed
    if not _forgets_its_search(source, primary_model_id, evidence=evidence, spec_for=spec_for):
        return None
    # It searches with the model that would have searched. The light one brought an older version home as the newest in
    # three of six searches, this one in none, and the chat can only repeat what it is given.
    own = executor_candidate(source, primary_model_id, "web_search", evidence=evidence, spec_for=spec_for)
    return listed if own is None else replace(own, settings={"enabled": True})


def freeze_turn_tools(
    config: ModelHubConfig, *, evidence: HostedEvidence, spec_for: SpecLookup, source_filter: bool = False,
    rewrite: RewriteRunner | None = None, primary_source_id: str | None = None,
    primary_model_id: str | None = None,
) -> TurnHostedTools:
    """Freeze only Vibey's search and fetch tools. Image inventory belongs to standalone calls."""

    tools = frozenset(enabled_tools(config)) - {IMAGE_TOOL}
    search = hosted_tool_setting(config, "web_search")
    filter_web = source_filter if rewrite is None else "web_search" in rewrite.config.tools
    prefer_native = False if filter_web else search.prefer_native if SEARCH_SERVICES_ACTIVE else None
    executors: dict[str, tuple[ExecutorSlot, ...]] = {}
    for tool in tools:
        candidates = executor_candidates(config, tool, evidence=evidence, spec_for=spec_for)
        preferred = (
            _own_source_executor(config, candidates, primary_source_id, primary_model_id, evidence=evidence, spec_for=spec_for)
            if tool == "web_search" and prefer_native
            else None
        )
        if preferred is not None:
            candidates = (preferred, *(
                candidate for candidate in candidates
                if (candidate.source.id, candidate.kind) != (preferred.source.id, preferred.kind)
            ))
        executors[tool] = tuple(
            ExecutorSlot(
                candidate.source.id, candidate.model_id, identity_digest(candidate.source),
                kind=candidate.kind,
                results=candidate.settings.get("results") if candidate.settings else None,
                enabled=candidate.settings["enabled"] if candidate.settings else True,
                label=candidate.source.display_name[:64] if SEARCH_SERVICES_ACTIVE and tool == "web_search" else "",
                preferred=candidate is preferred,
            )
            for candidate in candidates
        )
    return TurnHostedTools(
        tools, executors,
        # Never disable native web search just because a different tool was selected.
        prefer_native=prefer_native,
        source_filter=source_filter or rewrite is not None, rewrite=rewrite,
    )


def hop_hosted_tools(
    turn: TurnHostedTools,
    source: ModelHubSourceConfig,
    model_id: str,
    *,
    evidence: HostedEvidence,
    spec_for: SpecLookup,
) -> dict[str, dict[str, Any]]:
    """``HopResolution.hosted_tools`` for one hop of a turn (C-6 item 7)."""

    entries: dict[str, dict[str, Any]] = {}
    # Searched apart, what was found stays in the conversation. With nothing to search with, its own is better than none.
    apart = turn.prefer_native is False or (
        any(slot.enabled for slot in turn.executors.get("web_search", ()))
        and _forgets_its_search(source, model_id, evidence=evidence, spec_for=spec_for)
    )
    for tool in sorted(turn.tools):
        facts = (
            HostedToolFacts(native="unsupported", replay="unsupported")
            if (tool == "web_search" and apart)
            or (tool == "x_search" and turn.rewrite is not None and tool in turn.rewrite.config.tools)
            else hosted_tool_facts(source, model_id, tool, evidence=evidence, spec_for=spec_for)
        )
        entry: dict[str, Any] = {"native": facts.native, "replay": facts.replay}
        if facts.native == "assumed":
            entry["declaration"] = dict(facts.declaration or {})
            entry["include"] = list(facts.include)
            if tool == "web_search" and evidence.searches_itself and identity_digest(source) in evidence.searches_itself:
                entry["searches_itself"] = True
        if facts.refused:
            entry["refused"] = True
        entries[tool] = entry
    return entries


def search_service_settings(
    setting: ModelHubHostedToolConfig, source: ModelHubSourceConfig
) -> dict[str, Any] | None:
    """Effective per-Source settings, including catalog defaults and obsolete-value clamping."""

    service = model_hub_search_service(source)
    if service is None:
        return None
    return setting.services.get(source.id, ModelHubSearchServiceSettings()).effective(service)


def search_executor_kind(source: ModelHubSourceConfig, setting: ModelHubHostedToolConfig) -> str:
    """The role an order save records, not a chain/placement decision (S2 owns those)."""

    settings = search_service_settings(setting, source)
    if settings is None:
        return "model"
    if settings["enabled"] or not listed_executor_model(source, "web_search", spec_for=hosted_tool_spec):
        return "service"
    # Opting a model Source out of its search API preserves its existing model executor, if any.
    return "model"


# --- The Tools read (§3.3) ---------------------------------------------------------------------------------------


def _service_candidate_payload(
    source: ModelHubSourceConfig, setting: ModelHubHostedToolConfig, *, trial_pending: bool,
    cooldown_until: str | None,
) -> dict[str, Any]:
    service = model_hub_search_service(source)
    assert service is not None
    return {
        "kind": "service",
        "source_id": source.id,
        "model_id": service["service_id"],
        # A model Source may have monthly model billing; its separate search API is still priced per search.
        "billing": "metered",
        "relay": False,
        "price": {**service["price"], "extra": [dict(part) for part in service["price"]["extra"]]},
        "settings": search_service_settings(setting, source),
        "state": source.state.to_payload(),
        "trial_pending": trial_pending,
        "cooldown_until": cooldown_until,
    }


def _service_vendors(config: ModelHubConfig) -> list[dict[str, Any]]:
    from vibe.model_hub_runtime.api_key_vendors import api_key_vendor_catalog

    vendors: list[dict[str, Any]] = []
    builtins = model_hub_builtin_search_sources()
    for vendor in api_key_vendor_catalog():
        service = vendor.search
        if service is None or (vendor.built_in and not any(source.vendor == vendor.id for source in builtins)):
            continue
        source_ids = [
            source.id for source in config.sources
            if source.vendor == vendor.id and model_hub_search_service(source) is not None
        ]
        if vendor.built_in:
            source_ids.extend(source.id for source in builtins if source.vendor == vendor.id and source.id not in source_ids)
        vendors.append({
            "id": vendor.id,
            "name": vendor.label,
            "price": {**service["price"], "extra": [dict(part) for part in service["price"]["extra"]]},
            "free_tier": "Free; IP rate-limited" if vendor.built_in else None,
            **({"endpoint": service["endpoint"]} if vendor.built_in else {}),
            **({"privacy": dict(service["privacy"])} if isinstance(service.get("privacy"), Mapping) else {}),
            "facts": {
                "tool_only": service["tool_only"],
                "auto_enroll": bool(service.get("auto_enroll")),
                "free_check": service["free_check"] is not None,
                **({"built_in": True, "requires_setup": False,
                    "default_enabled": service["default_enabled"]} if vendor.built_in else {}),
            },
            "results_max": service["limits"]["results_max"],
            "source_ids": source_ids,
        })
    return vendors


def _price_payload(price: Any) -> dict[str, Any] | None:
    """An overlay list price; None when no list price is known, never zero."""

    if price is None:
        return None
    return {
        "unit": price.unit,
        "usd_per_1k": price.usd_per_1k,
        "extra": [{"unit": part.unit, "usd_per_1k": part.usd_per_1k} for part in price.extra],
        "as_of": price.as_of.isoformat(),
        "url": price.url,
    }


def is_relay(source: ModelHubSourceConfig) -> bool:
    """Whether an API-key Source talks to an endpoint other than its vendor's own, whose bill Avibe cannot know."""

    from vibe.model_hub_runtime.api_key_vendors import is_official_api_key_endpoint

    if source.kind != "api_key" or not source.base_url:
        return False
    return not is_official_api_key_endpoint(source.vendor, source.base_url)


def _status(
    config: ModelHubConfig, tool: str, evidence: HostedEvidence
) -> dict[str, Any]:
    """The status lines' data: the latest success, the current refusals, and the per-pair successes."""

    live = {source.id: source for source in config.sources}
    live.update({source.id: source for source in model_hub_builtin_sources()})
    refused: list[dict[str, Any]] = []
    successes: list[tuple[datetime, str, str, Optional[str]]] = []
    for record in evidence.store.records():
        source = live.get(record.source_id)
        if (
            record.feature.kind != "hosted_tool"
            or record.feature.name != tool
            or source is None
            or record.source_identity != identity_digest(source)
        ):
            continue
        if record.status == "unsupported":
            if record.wire != evidence.wire_for(source, record.model_id):
                continue
            refused.append(
                {
                    "source_id": record.source_id,
                    "model_id": record.model_id,
                    "aspect": record.feature.aspect,
                    "at": utc_text(record.observed_at),
                    "reason": record.detail,
                }
            )
        else:
            successes.append((record.observed_at, record.source_id, record.model_id, record.mode))
    # Memory holds every success at once, so the newest identity-valid one is the latest.
    newest = max(successes, key=lambda item: item[0], default=None)
    verified = [
        {"source_id": source_id, "model_id": model_id, "mode": mode, "at": utc_text(at)}
        for at, source_id, model_id, mode in successes
    ]
    return {
        "latest_ok": (
            {"source_id": newest[1], "model_id": newest[2], "mode": newest[3], "at": utc_text(newest[0])}
            if newest is not None
            else None
        ),
        "refused": sorted(refused, key=lambda item: (item["at"], item["source_id"], item["model_id"])),
        "verified": sorted(verified, key=lambda item: (item["source_id"], item["model_id"])),
    }


def hosted_tools_status(
    config: ModelHubConfig,
    *,
    evidence: HostedEvidence,
    spec_for: SpecLookup,
    image_price: Callable[[ModelHubSourceConfig, ImageModelSpec], Optional[dict[str, Any]]],
    search_trial_pending: Callable[[str], bool] = lambda _source_id: False,
    search_cooldown_until: Callable[[str, str], str | None] = lambda _sid, _service: None,
) -> dict[str, Any]:
    """What Models → Tools reads (``hosted-tools-status.schema.json``): settings, saved and effective, and status."""

    sources = {source.id: source for source in config.sources}
    tools: list[dict[str, Any]] = []
    for tool in MODEL_HUB_HOSTED_TOOLS:
        if tool == "web_fetch":
            if WEB_FETCH_ACTIVE:
                from .fetch_readers import fetch_status
                tools.append(fetch_status(config, status=_status(config, tool, evidence), cooldown_until=search_cooldown_until))
            continue
        setting = hosted_tool_setting(config, tool)
        entry: dict[str, Any] = {"name": tool, "enabled": setting.enabled, "status": _status(config, tool, evidence)}
        if tool in MODEL_HUB_SEARCH_TOOLS:
            chain = executor_candidates(config, tool, evidence=evidence, spec_for=spec_for)
            entry["executor_order"] = list(setting.executor_order) if setting.executor_order is not None else None
            entry["effective_order"] = [candidate.source.id for candidate in chain]
            entry["executor_candidates"] = [
                {
                    "kind": "model",
                    "source_id": candidate.source.id,
                    "model_id": candidate.model_id,
                    "billing": candidate.source.billing,
                    "relay": is_relay(candidate.source),
                    "price": _price_payload(candidate.price),
                    # The web-search switch (§6); X search keeps none.
                    **({"settings": dict(candidate.settings)} if candidate.settings is not None else {}),
                }
                if candidate.kind == "model" else _service_candidate_payload(
                    candidate.source, setting,
                    trial_pending=search_trial_pending(candidate.source.id),
                    cooldown_until=search_cooldown_until(candidate.source.id, candidate.model_id),
                )
                for candidate in chain
            ]
            if tool == "web_search":
                entry["prefer_native"] = setting.prefer_native
                entry["services"] = {
                    source_id: saved.clamped(service).to_payload()
                    for source_id, saved in setting.services.items()
                    if (
                        source_id in sources
                        and (service := model_hub_search_service(sources[source_id])) is not None
                    ) or (
                        is_builtin_search_source_id(source_id)
                        and (service := model_hub_search_service(model_hub_builtin_source(source_id))) is not None
                    )
                }
                entry["service_order"] = [
                    source_id for source_id in (setting.service_order or ())
                    if source_id in sources or is_builtin_search_source_id(source_id)
                ]
                if SEARCH_SERVICES_ACTIVE:
                    entry["service_vendors"] = _service_vendors(config)
        else:
            choices = image_choices(config, evidence=evidence)
            saved = choices.saved_default
            entry["default_model"] = (
                {**saved.to_payload(), "available": choices.saved_default_available} if saved is not None else None
            )
            entry["effective_default"] = (
                {"source_id": choices.default.source_id, "model_id": choices.default.model_id}
                if choices.default is not None
                else None
            )
            entry["models"] = [
                {
                    "source_id": choice.source_id,
                    "source_name": sources[choice.source_id].display_name,
                    "model_id": choice.model_id,
                    "description": choice.description,
                    "params": sorted(choice.params),
                    "size_forms": sorted(choice.size_forms),
                    "billing": sources[choice.source_id].billing,
                    "price": image_price(sources[choice.source_id], choice.spec),
                }
                for choice in choices.models
            ]
            # A catalog fact, not the user's Sources: the vendors a key could add an image model from.
            entry["image_offered_by"] = sorted(
                vendor for vendor in bundled_provider_vendors() if provider_image_models(vendor) or vendor == "xai"
            )
        tools.append(entry)
    return {"tools": tools}


class HostedToolSettingRefused(ValueError):
    """A Tools-tab write the API refuses, with its machine error and HTTP status."""

    def __init__(self, code: str, status: int):
        super().__init__(code)
        self.code = code
        self.status = status


def apply_hosted_tool_put(config: ModelHubConfig, tool: str, payload: object) -> ModelHubHostedToolConfig:
    """One ``PUT /api/models/hosted-tools/<tool>`` body applied to the saved setting, field by field.

    An absent field is unchanged; ``null`` resets ``executor_order`` to automatic
    or ``default_model`` to the default. Values are saved as given, never
    resolved: an order naming a Source that is gone, or a default that is not
    available now, stays saved and reads as such.
    """

    if tool not in MODEL_HUB_HOSTED_TOOLS:
        raise HostedToolSettingRefused("hosted_tool_not_found", 404)
    allowed = {"enabled"} | ({"executor_order"} if tool in (*MODEL_HUB_SEARCH_TOOLS, "web_fetch") else {"default_model"})
    if tool == "web_fetch":
        allowed.add("services")
    if tool == "web_search":
        allowed |= {"prefer_native", "services", "executors"}
    if not isinstance(payload, dict) or not payload or set(payload) - allowed:
        raise HostedToolSettingRefused("invalid_parameter", 400)
    changes: dict[str, Any] = {}
    try:
        if "enabled" in payload:
            # Only the saved choices reset with null; a switch is a boolean.
            if not isinstance(payload["enabled"], bool):
                raise ValueError("enabled must be a boolean")
            changes["enabled"] = payload["enabled"]
        if "prefer_native" in payload:
            if not isinstance(payload["prefer_native"], bool):
                raise ValueError("prefer_native must be a boolean")
            changes["prefer_native"] = payload["prefer_native"]
        if "services" in payload:
            if tool == "web_fetch":
                from .fetch_readers import patch_fetch_services
                changes["services"] = patch_fetch_services(config, payload["services"])
            else:
                changes["services"] = _patch_search_services(config, payload["services"])
        if "executors" in payload:
            changes["executors"] = _patch_executors(config, payload["executors"])
        if "executor_order" in payload:
            order = payload["executor_order"]
            changes["executor_order"] = None if order is None else model_hub_executor_order(order, tool=tool)
        if "default_model" in payload:
            default = payload["default_model"]
            changes["default_image"] = None if default is None else ModelHubImageModelChoice.from_payload(default, tool=tool)
    except ValueError:
        raise HostedToolSettingRefused("invalid_parameter", 400) from None
    setting = replace(hosted_tool_setting(config, tool), **changes)
    if tool == "web_fetch" and "executor_order" in payload:
        from .fetch_readers import fetch_order_roles
        setting = fetch_order_roles(config, setting)
    if tool == "web_search" and "executor_order" in payload:
        live = {source.id: source for source in config.sources}
        live.update({source.id: source for source in model_hub_builtin_search_sources()})
        setting = replace(setting, executor_order_kinds=(
            {source_id: search_executor_kind(live[source_id], setting)
             for source_id in setting.executor_order if source_id in live}
            if setting.executor_order is not None else None
        ))
    return setting


def _patch_search_services(config: ModelHubConfig, payload: object) -> dict[str, ModelHubSearchServiceSettings]:
    if not isinstance(payload, dict):
        raise ValueError("services must be a Source-keyed patch")
    saved = dict(hosted_tool_setting(config, "web_search").services)
    live = {source.id: source for source in config.sources}
    for source_id, patch in payload.items():
        if not is_model_hub_source_id(source_id):
            raise ValueError("services keys must be Source ids")
        if patch is None:
            saved.pop(source_id, None)
            continue
        source = live.get(source_id) or (model_hub_builtin_source(source_id) if is_builtin_search_source_id(source_id) else None)
        service = model_hub_search_service(source) if source is not None else None
        if service is None or not isinstance(patch, dict) or set(patch) - {"results", "enabled"}:
            raise ValueError("services must name a search-capable Source and known fields")
        merged = saved.get(source_id, ModelHubSearchServiceSettings()).clamped(service).to_payload()
        for key, value in patch.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        parsed = ModelHubSearchServiceSettings.from_payload(merged)
        if parsed.results is not None and parsed.results > service["limits"]["results_max"]:
            raise ValueError("results exceeds the catalog maximum")
        if parsed.to_payload():
            saved[source_id] = parsed
        else:
            saved.pop(source_id, None)
    return saved


def _patch_executors(config: ModelHubConfig, payload: object) -> dict[str, ModelHubExecutorSettings]:
    """A Source-keyed patch of model executors' web-search switches: ``{"enabled": bool}``, or null for the default.

    Only a Source that lists a web-search executor model takes a switch; on is the default, so only an opt-out is
    saved.
    """

    if not isinstance(payload, dict):
        raise ValueError("executors must be a Source-keyed patch")
    saved = dict(hosted_tool_setting(config, "web_search").executors)
    live = {source.id: source for source in config.sources}
    for source_id, patch in payload.items():
        if not is_model_hub_source_id(source_id):
            raise ValueError("executors keys must be Source ids")
        if patch is None:
            saved.pop(source_id, None)
            continue
        source = live.get(source_id)
        if (
            source is None or not isinstance(patch, dict) or set(patch) != {"enabled"}
            or listed_executor_model(source, "web_search", spec_for=hosted_tool_spec) is None
        ):
            raise ValueError("executors must name a web-search executor Source and its switch")
        if ModelHubExecutorSettings.from_payload(patch).enabled:
            saved.pop(source_id, None)
        else:
            saved[source_id] = ModelHubExecutorSettings(enabled=False)
    return saved


def clear_request(tool: str, payload: object) -> Callable[[EvidenceRecord], bool]:
    """One ``POST /api/models/hosted-tools/<tool>/clear`` body read as the refusals it clears.

    Each field is optional and, when present, a Source id or a canonical model id; ``model_id`` needs
    ``source_id``. Nothing is nullable: a malformed body is refused, never widened into a broader clear.
    """

    if tool not in MODEL_HUB_HOSTED_TOOLS:
        raise HostedToolSettingRefused("hosted_tool_not_found", 404)
    if (
        not isinstance(payload, dict)
        or set(payload) - {"source_id", "model_id"}
        or ("source_id" in payload and not is_model_hub_source_id(payload["source_id"]))
        or ("model_id" in payload and ("source_id" not in payload or not is_model_hub_model_id(payload["model_id"])))
    ):
        raise HostedToolSettingRefused("invalid_parameter", 400)
    return clear_matcher(tool, payload.get("source_id"), payload.get("model_id"))


def clear_matcher(
    tool: str, source_id: Optional[str] = None, model_id: Optional[str] = None
) -> Callable[[EvidenceRecord], bool]:
    """Which refusals one Tools clear removes: the tool's, on one Source (one model) or on every Source."""

    def matches(record: EvidenceRecord) -> bool:
        return (
            record.feature.kind == "hosted_tool"
            and record.feature.name == tool
            and (source_id is None or record.source_id == source_id)
            and (model_id is None or record.model_id == model_id)
        )

    return matches
