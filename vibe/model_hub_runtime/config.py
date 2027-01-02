from __future__ import annotations

from pathlib import Path
from typing import Any, Final, Iterable
from urllib.parse import urlsplit

import yaml
from packaging.version import InvalidVersion, Version

from config.atomic_io import write_atomic
from core.agent_core.ai.claude_thinking import uses_adaptive_thinking
from config.v2_config import normalize_model_hub_base_url
from vibe.model_hub_runtime.api_key_vendors import (
    anthropic_api_root,
    google_api_base_url,
    is_opencode_go_endpoint,
    official_api_key_base_url,
    official_api_key_hosts,
    openai_compatible_endpoint,
    responses_reasoning_shape,
    validate_api_key_auth_scheme,
)
from vibe.backend_model_catalog import image_key_route, native_google_image
from vibe.model_hub_runtime.native_responses_projection import eligible_source
from vibe.model_hub_runtime.state import EngineStateError, EngineStateStore, RuntimeSecrets, SourceRecord

# The engine rotates main.log at 10 MB and deletes the oldest rotated files beyond this total.
ENGINE_LOGS_MAX_TOTAL_MB = 20
# CLIProxyAPI v8.1.20 added server.kv-store tuning for its local bbolt cache (<auth-dir>/kv.db).
# Periodic sync + 0.5 TTL refresh threshold avoids per-read fsync write amplification on APFS/SSD.
ENGINE_KV_STORE_MIN_VERSION = "8.1.20"
ENGINE_KV_STORE_SYNC_MODE = "periodic"
ENGINE_KV_STORE_SYNC_INTERVAL = "5s"
ENGINE_KV_STORE_TTL_REFRESH_THRESHOLD = 0.5


def write_engine_config(
    path: Path,
    *,
    host: str,
    port: int,
    auth_dir: Path,
    runtime_secrets: RuntimeSecrets,
    sources: Iterable[SourceRecord],
    state_store: EngineStateStore,
    generation: str = "0",
    engine_version: str | None = None,
    native_responses: bool = False,
    antigravity_content_profile: bool = True,
    left_out: set[str] | None = None,
) -> None:
    _secure_write_text(
        path,
        render_engine_config(
            path,
            host=host,
            port=port,
            auth_dir=auth_dir,
            runtime_secrets=runtime_secrets,
            sources=sources,
            state_store=state_store,
            generation=generation,
            engine_version=engine_version,
            native_responses=native_responses,
            antigravity_content_profile=antigravity_content_profile,
            left_out=left_out,
        ),
    )


def render_engine_config(
    path: Path,
    *,
    host: str,
    port: int,
    auth_dir: Path,
    runtime_secrets: RuntimeSecrets,
    sources: Iterable[SourceRecord],
    state_store: EngineStateStore,
    generation: str = "0",
    engine_version: str | None = None,
    native_responses: bool = False,
    antigravity_content_profile: bool = True,
    left_out: set[str] | None = None,
) -> str:
    """Render the engine YAML that ``path`` holds, for a start or a hot reload.

    ``generation`` marks every configured model's display name, so a reload is
    observable as applied even when it leaves the routed model IDs unchanged.
    """
    if host != "127.0.0.1":
        raise EngineStateError("model hub engine must bind to 127.0.0.1")
    payload: dict[str, Any] = {
        "host": host,
        "port": port,
        "tls": {"enable": False, "cert": "", "key": ""},
        "remote-management": {
            "allow-remote": False,
            "secret-key": runtime_secrets.management_key,
            "disable-control-panel": True,
            "disable-auto-update-panel": True,
        },
        "auth-dir": str(auth_dir),
        "api-keys": [runtime_secrets.gateway_token],
        "debug": False,
        "pprof": {"enable": False, "addr": "127.0.0.1:0"},
        "plugins": {"enabled": False, "dir": str(path.parent / "plugins"), "configs": {}},
        # Commercial mode also skips the engine's request logging, so nothing it writes carries a body.
        "commercial-mode": True,
        # The engine's own log goes to a rotating logs/main.log in its instance directory instead of
        # nowhere, bounded in total, so an engine-side stream failure can be diagnosed afterwards.
        "logging-to-file": True,
        "logs-max-total-size-mb": ENGINE_LOGS_MAX_TOTAL_MB,
        "request-log": False,
        "usage-statistics-enabled": False,
        "redis-usage-queue-retention-seconds": 60,
        "proxy-url": "",
        "force-model-prefix": True,
        # Upstream response headers reach Avibe, which is how an upstream's Retry-After on an
        # error arrives at all (#2666). They stop at Avibe: the gateway builds every response
        # it sends from its own headers, and reads only ENGINE_RESPONSE_HEADER_ALLOW_LIST.
        "passthrough-headers": True,
        "request-retry": 0,
        "max-retry-credentials": 1,
        "max-retry-interval": 0,
        "disable-cooling": True,
        "disable-claude-cloak-mode": True,
        # Forward exactly the tools a client declares: never add the hosted image
        # tool, never strip one. Vibey declares it only when the user enabled it;
        # Codex CLI drops a hosted image call it did not ask for (vibey-hosted-tools.md §7.1).
        "disable-image-generation": "passthrough",
        "save-cooldown-status": False,
        "transient-error-cooldown-seconds": -1,
        "quota-exceeded": {
            "switch-project": False,
            "switch-preview-model": False,
            "antigravity-credits": False,
        },
        "routing": {"strategy": "fill-first", "session-affinity": False},
        "ws-auth": True,
    }
    # A server section triggers a layout migration on the previous engine pin.
    try:
        parsed_engine_version = Version(engine_version or "")
    except InvalidVersion:
        parsed_engine_version = None
    supports_server_id = parsed_engine_version is not None and parsed_engine_version >= Version("8.1.2")
    if supports_server_id:
        server_payload: dict[str, Any] = {"server-id": runtime_secrets.server_id}
        if parsed_engine_version is not None and parsed_engine_version >= Version(ENGINE_KV_STORE_MIN_VERSION):
            server_payload["kv-store"] = {
                "sync-mode": ENGINE_KV_STORE_SYNC_MODE,
                "sync-interval": ENGINE_KV_STORE_SYNC_INTERVAL,
                "ttl-refresh-threshold": ENGINE_KV_STORE_TTL_REFRESH_THRESHOLD,
            }
        payload["server"] = server_payload
    if antigravity_content_profile:
        payload["oauth"] = {
            "auth-dir": str(auth_dir),
            "providers": {
                "antigravity": {
                    "client-profile": "cli",
                    "content-profile": "agy",
                    "agy-builtin-tools": "client",
                    "agy-tool-catalog": "compact",
                }
            }
        }
    sources = tuple(source for source in sources if source.protocol != "search")
    keys = state_store.read_api_keys([source.credential_ref for source in sources], left_out=left_out)
    for source in sources:
        if source.credential_ref in keys:  # OAuth grants are watched auth files, not YAML values.
            _append_source(payload, source, state_store, generation, api_key=keys[source.credential_ref],
                           native=native_responses and eligible_source(source))
            _append_images(payload, source, generation, keys[source.credential_ref])
    return yaml.safe_dump(payload, sort_keys=False, default_flow_style=False)


# How CLIProxyAPI's own catalog registers a Claude model that takes a token budget (registry/models/models.json).
_CLAUDE_BUDGET_THINKING: Final = {"min": 1024, "max": 128000, "zero-allowed": True}


def _thinking_support(source: SourceRecord, model: str, reasoning_efforts: tuple[str, ...]) -> dict[str, Any]:
    """The thinking a model is registered with in the engine, by the kind it takes upstream.

    CLIProxyAPI reads ``levels`` as adaptive thinking on its Claude path: a budget
    request to such a model goes up as ``adaptive`` with an effort, which Claude 4.5
    and older refuse. So a Claude model on the Anthropic protocol that takes a token
    budget registers a budget range, as the engine's own catalog does; every other
    model keeps its levels, strongest first (#2737).
    """

    if source.protocol == "anthropic" and "claude" in model.lower() and not uses_adaptive_thinking(model):
        return dict(_CLAUDE_BUDGET_THINKING)
    return {"levels": list(reversed(reasoning_efforts))}


def goes_compressed(source: SourceRecord, store: EngineStateStore) -> bool:
    """Large requests to an address that is no vendor's own go compressed (gzip), and as they are where it takes none.

    The engine finds that out by itself (CLIProxyAPI, helps/custom_address_gzip.go). One from before v8.1.37-6 passes
    over the field. An address that answers without having read anything it cannot find out: Avibe sees that by the
    tokens the answer reports (``CLIProxyEngineAdapter._notice_nothing_was_read``).
    """

    host = (urlsplit(source.base_url or "").hostname or "").lower()
    return bool(host) and host not in official_api_key_hosts() and source.base_url not in store.plain_addresses


def _custom_address(source: SourceRecord, store: EngineStateStore) -> dict[str, bool]:
    return {"gzip-requests": True} if goes_compressed(source, store) else {}


def _append_source(
    payload: dict[str, Any],
    source: SourceRecord,
    store: EngineStateStore,
    generation: str = "0",
    *,
    native: bool = False,
    api_key: str | None = None,
) -> None:
    if source.protocol == "search":
        # Tool-only Sources are owned by Model Hub's search adapter, never by
        # CLIProxyAPI. They must not cause a provider or model registration.
        return
    credential = store.credential_metadata(source.credential_ref)
    if credential["kind"] == "oauth":
        # OAuth credentials are engine auth files, not YAML credential values.
        return
    if api_key is None:
        api_key = store.read_api_key(source.credential_ref)
    try:
        validate_api_key_auth_scheme(
            source.vendor, source.protocol, source.base_url, api_key, credential.get("auth_scheme"),
        )
    except ValueError:
        raise EngineStateError("unsupported API key authentication scheme") from None
    reasoning_by_model = dict(source.model_reasoning_efforts)
    # CLIProxyAPI reads input modalities only on openai-compatibility models,
    # matching an entry by name, then alias. For one declared text-only it
    # replaces tool-result images with a marker; any other list, or none,
    # keeps images, so text-only is the only declaration worth writing.
    # Its name match is looser than a routed ID (see _engine_model_name) and
    # takes the first entry that matches, so models it cannot tell apart are
    # declared text-only together or not at all.
    routed = registered_model_ids(source)
    marked = set(source.text_only_model_ids) if source.protocol == "openai_chat" else set()
    unmarked_names = {_engine_model_name(model) for model in routed if model not in marked}
    text_only = {model for model in marked if _engine_model_name(model) not in unmarked_names}
    models = []
    for model in routed:
        entry: dict[str, Any] = {
            "name": model,
            "alias": model,
            "display-name": reload_display_name(model, generation),
        }
        reasoning_efforts = reasoning_by_model.get(model, ())
        if reasoning_efforts:
            entry["thinking"] = _thinking_support(source, model, reasoning_efforts)
        if model in text_only:
            entry["input-modalities"] = ["text"]
        models.append(entry)
    if source.protocol == "google":
        base_url = source.base_url or official_api_key_base_url(source.vendor)
        if not base_url:
            raise EngineStateError("Google source requires a base URL")
        root = google_api_base_url(base_url)
        # CPA (MIT), internal/config/config_types.go: GeminiKey/GeminiModel,
        # pinned c404af96. The executor, not Avibe, owns protocol conversion.
        entry = {
            "api-key": api_key,
            "prefix": source.prefix,
            "base-url": root,
            **_custom_address(source, store),
        }
        if models:
            # Discovery stores bare ids. Guard legacy/manual names too: the executor adds the collection to the path.
            entry["models"] = [{**model, "name": model["name"].removeprefix("models/")} for model in models]
        else:
            # CPA substitutes its native Gemini catalog for an empty models list.
            entry["excluded-models"] = ["*"]
        payload.setdefault("gemini-api-key", []).append(entry)
        return
    if source.protocol == "anthropic":
        base_url = source.base_url
        if not base_url:
            base_url = official_api_key_base_url(source.vendor)
        if not base_url:
            raise EngineStateError("Anthropic-compatible source requires a base URL")
        entry: dict[str, Any] = {
            "api-key": api_key,
            "prefix": source.prefix,
            # The executor appends /v1/messages itself; a saved ``…/v1`` root
            # would otherwise reach ``…/v1/v1/messages``.
            "base-url": anthropic_api_root(base_url),
            "cloak": {"mode": "never"},
            "rebuild-mid-system-message": False,
            **_custom_address(source, store),
        }
        if models:
            entry["models"] = models
        else:
            # Keep the credential for discovery, not the built-in Claude catalog:
            # otherwise a just-removed route can stay registered through reload.
            entry["excluded-models"] = ["*"]
        payload.setdefault("claude-api-key", []).append(entry)
        return
    if source.protocol == "openai_responses":
        base_url = source.base_url
        if not base_url:
            base_url = official_api_key_base_url(source.vendor)
        if not base_url:
            raise EngineStateError("Responses API source requires a base URL")
        entry = {"api-key": api_key, "prefix": source.prefix, "base-url": base_url, **_custom_address(source, store)}
        if native and credential["kind"] == "api_key":
            # The same registration; no second principal/alias. Ordinary HTTP still selects CPA's HTTP executor.
            entry["websockets"] = True
        if models and (source.vendor == "xai" or responses_reasoning_shape(source.vendor, base_url)):
            # CPA (MIT) v8.0.23, internal/runtime/executor/openai_responses_signature.go: a replayed
            # reasoning item keeps an encrypted_content without OpenAI's Fernet envelope, and its id,
            # only for an is-compat model. xAI's ciphertext has no envelope, so without the flag the
            # engine strips both and xAI loses its reasoning on every replay. The flag also replays
            # reasoning content as xAI returned it and drops Codex multi-agent fields xAI never takes.
            models = [{**model, "is-compat": True} for model in models]
        if models:
            entry["models"] = models
        payload.setdefault("codex-api-key", []).append(entry)
        return
    if source.protocol == "openai_chat":
        base_url = source.base_url
        if not base_url:
            base_url = official_api_key_base_url(source.vendor)
        if not base_url:
            raise EngineStateError("OpenAI-compatible source requires a base URL")
        entry = {
            "name": source.prefix,
            "prefix": source.prefix,
            "base-url": openai_compatible_endpoint(base_url),
            "api-key-entries": [{"api-key": api_key}],
            "models": models,
            **_custom_address(source, store),
        }
        if is_opencode_go_endpoint(base_url):
            # Go requires a stable conversation ID for routing/cache affinity.
            # CPA copies this per-call header and omits it when the caller sent none.
            entry["headers"] = {"x-opencode-session": "$X-Session-Id"}
        payload.setdefault("openai-compatibility", []).append(entry)
        return
    raise EngineStateError("unsupported source protocol")


def _append_images(payload: dict[str, Any], source: SourceRecord, generation: str, api_key: str) -> None:
    # CPA d2eeed23 only accepts arbitrary model IDs via a flagged compatibility
    # entry. Never flag a chat row or shadow it with a second provider: the
    # image-only prefix is private to this key, including on Responses relays.
    images = image_model_ids(source)
    if not images:
        return
    base = source.base_url or official_api_key_base_url(source.vendor)
    if not base:
        raise EngineStateError("Image source requires a base URL")
    root = (f"{google_api_base_url(base)}/v1beta/openai" if source.protocol == "google"
            else openai_compatible_endpoint(base))
    payload.setdefault("openai-compatibility", []).append({
        "name": image_prefix(source), "prefix": image_prefix(source), "base-url": root,
        "api-key-entries": [{"api-key": api_key}],
        "models": [
            {"name": model.removeprefix("models/") if source.protocol == "google" else model,
             "alias": model, "display-name": reload_display_name(model, generation), "image": True}
            for model in images
        ],
    })


def registered_model_ids(source: SourceRecord) -> tuple[str, ...]:
    """The model ids an API-key Source registers in the rendered YAML, each routed as ``prefix/model``."""
    native_images = tuple(model for model in source.retained_image_model_ids if native_google_image(source.protocol, model))
    return tuple(dict.fromkeys((*source.model_ids, *source.route_model_ids, *native_images)))


def expected_model_names(
    sources: Iterable[SourceRecord],
    store: EngineStateStore,
    generation: str,
) -> dict[str, str]:
    """Routed ID to display name the rendered YAML registers; OAuth models come from auth files."""
    expected: dict[str, str] = {}
    for source in sources:
        metadata = store.credential_metadata_if_present(source.credential_ref)
        if metadata is None or metadata.get("kind") != "api_key":
            continue
        for model in registered_model_ids(source):
            expected[f"{source.prefix}/{model}"] = reload_display_name(model, generation)
        for model in image_model_ids(source):
            expected[f"{image_prefix(source)}/{model}"] = reload_display_name(model, generation)
    return expected


def image_prefix(source: SourceRecord) -> str:
    return f"{source.prefix}-images"


def image_model_ids(source: SourceRecord) -> tuple[str, ...]:
    """Only IDs needing a compatibility alias. Gemini already has its native Google route."""

    if not image_key_route(source.vendor, source.protocol):
        return ()
    candidates = tuple(dict.fromkeys((*source.model_ids, *source.retained_image_model_ids)))
    return tuple(model for model in candidates if not native_google_image(source.protocol, model))


def _engine_model_name(model: str) -> str:
    """The name CLIProxyAPI compares when it looks up a model's input modalities.

    It trims the name, drops a trailing ``(...)`` thinking suffix, trims again,
    and compares case-insensitively.
    """
    name = model.strip()
    suffix = name.rfind("(")
    if suffix != -1 and name.endswith(")"):
        name = name[:suffix]
    return name.strip().casefold()


def reload_display_name(model: str, generation: str) -> str:
    return f"{model} #{generation}"


def _secure_write_text(path: Path, text: str) -> None:
    # The file is 0600 by ``write_atomic``; the directory is this function's own
    # concern, because the config it holds names an upstream API key.
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    write_atomic(path, text)
