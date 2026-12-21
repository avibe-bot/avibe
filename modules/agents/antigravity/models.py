"""Avibe-owned model and reasoning-effort mapping for Antigravity ACP sessions."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from config import paths
from config.credential_fields import valid_generation
from modules.agents.acp import AcpClient, AcpRpcError
from modules.agents.acp.models import (
    _clean_optional,
    _extract_option_choices_ordered,
    resolve_requested_model_and_effort as resolve_requested_model_and_effort,
)

logger = logging.getLogger(__name__)

_PERSONAL_MENU = "antigravity.personal_menu.v1"
_LIVE_MODELS_CACHE_FILENAME = "antigravity_models_cache.json"
_CANONICAL_AUTH_MODES = ("oauth-personal", "oauth-business", "gemini-api-key", "agent-platform")

class AntigravityModelSelectionError(RuntimeError):
    """Raised when Avibe's selected model or reasoning effort cannot be applied."""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "model_selection_failed",
        config_options: tuple[dict[str, Any], ...] | None = None,
        model: str | None = None,
        default_effort: str | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.config_options = config_options
        self.model = model
        self.default_effort = default_effort


@dataclass(frozen=True)
class AppliedModelConfig:
    """Result of applying Avibe's model and dependent effort options to an ACP session."""

    model: str
    effort: str | None
    config_options: tuple[dict[str, Any], ...]
    default_effort: str | None = None


_EFFORT_CATEGORIES = ("thought_level",)
_EFFORT_IDS = ("thought_level", "reasoning_effort")


def _find_config_option(
    config_options: Sequence[Mapping[str, Any]],
    *,
    categories: tuple[str, ...],
    ids: tuple[str, ...],
) -> Mapping[str, Any] | None:
    for opt in config_options:
        if opt.get("category") in categories:
            return opt
    for opt in config_options:
        if opt.get("id") in ids:
            return opt
    return None


def _normalize_config_options(raw: Any) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(dict(item) for item in raw if isinstance(item, Mapping))


def _option_current_value(option: Mapping[str, Any]) -> str | None:
    if "currentValue" in option:
        return _clean_optional(option.get("currentValue"))
    return _clean_optional(option.get("current_value"))


def _option_default_value(option: Mapping[str, Any]) -> str | None:
    for key in ("defaultValue", "default_value"):
        if key in option:
            cleaned = _clean_optional(option.get(key))
            if cleaned is not None:
                return cleaned
    return None


def _valid_option_value(value: str | None, allowed: set[str]) -> str | None:
    cleaned = _clean_optional(value)
    if cleaned is None:
        return None
    if allowed and cleaned not in allowed:
        return None
    return cleaned


def extract_initial_default_effort(
    config_options: Sequence[Mapping[str, Any]],
    *,
    allow_current_value: bool,
) -> tuple[str, str] | None:
    """Return ``(model, effort)`` baseline from initial session ``configOptions`` if safe."""
    model_option = _find_config_option(config_options, categories=("model",), ids=("model",))
    effort_option = _find_config_option(
        config_options,
        categories=_EFFORT_CATEGORIES,
        ids=_EFFORT_IDS,
    )
    if model_option is None or effort_option is None:
        return None
    init_model = _option_current_value(model_option)
    if init_model is None:
        return None
    allowed_efforts = {value for value, _ in _extract_option_choices_ordered(effort_option)}
    init_effort = _valid_option_value(_option_default_value(effort_option), allowed_efforts)
    if init_effort is None and allow_current_value:
        init_effort = _valid_option_value(_option_current_value(effort_option), allowed_efforts)
    if init_effort is None:
        return None
    return init_model, init_effort


def extract_current_model_and_effort(
    config_options: Sequence[Mapping[str, Any]],
) -> tuple[str | None, str | None]:
    """Return ``(model, effort)`` currently reported in ``config_options``."""
    model_option = _find_config_option(config_options, categories=("model",), ids=("model",))
    effort_option = _find_config_option(
        config_options,
        categories=_EFFORT_CATEGORIES,
        ids=_EFFORT_IDS,
    )
    current_model = _option_current_value(model_option) if model_option is not None else None
    current_effort = _option_current_value(effort_option) if effort_option is not None else None
    return current_model, current_effort


def has_model_config_option(config_options: Sequence[Mapping[str, Any]]) -> bool:
    """Return True when ``config_options`` advertises a selectable ``model`` option."""
    model_option = _find_config_option(config_options, categories=("model",), ids=("model",))
    return (
        model_option is not None
        and isinstance(model_option.get("id"), str)
        and bool(model_option["id"].strip())
    )


def validate_model_selection_receipt(
    response: Mapping[str, Any] | None,
    expected_model: str,
    *,
    model_option_id: str | None = None,
) -> tuple[dict[str, Any], ...]:
    """Validate the model in returned ACP config options, when present."""
    if not isinstance(response, Mapping):
        return ()

    updated = _normalize_config_options(response.get("configOptions"))
    option_ids = (model_option_id, "model") if model_option_id else ("model",)
    if updated:
        returned_model_opt = _find_config_option(
            updated,
            categories=("model",),
            ids=option_ids,
        )
        if returned_model_opt is not None:
            confirmed_model = _option_current_value(returned_model_opt)
            if confirmed_model is not None and confirmed_model != expected_model:
                raise AntigravityModelSelectionError(
                    f"Antigravity applied model {confirmed_model!r} instead of requested {expected_model!r}.",
                    reason="model_mismatch",
                    config_options=updated,
                )

    return updated


def _with_option_current_value(
    options: tuple[dict[str, Any], ...],
    *,
    categories: tuple[str, ...],
    ids: tuple[str, ...],
    value: str,
) -> tuple[dict[str, Any], ...]:
    target = _find_config_option(options, categories=categories, ids=ids)
    if target is None:
        return options
    updated_items: list[dict[str, Any]] = []
    for item in options:
        copied = dict(item)
        if item is target:
            key = "current_value" if ("current_value" in copied and "currentValue" not in copied) else "currentValue"
            copied[key] = value
        updated_items.append(copied)
    return tuple(updated_items)


async def _set_model_option(
    client: AcpClient,
    session_id: str,
    model_option_id: str,
    selected_model: str,
    options: tuple[dict[str, Any], ...],
) -> tuple[tuple[dict[str, Any], ...], bool]:
    try:
        resp = await client.session_set_config_option(session_id, model_option_id, selected_model)
    except AcpRpcError as exc:
        raise AntigravityModelSelectionError(
            f"Antigravity rejected model {selected_model!r}: {exc.message}",
            reason="model_rejected",
        ) from exc
    updated = validate_model_selection_receipt(
        resp,
        selected_model,
        model_option_id=model_option_id,
    )
    if not updated:
        return (
            _with_option_current_value(
                options,
                categories=("model",),
                ids=(model_option_id, "model"),
                value=selected_model,
            ),
            False,
        )
    return updated, True


async def _set_effort_option(
    client: AcpClient,
    session_id: str,
    effort_option_id: str,
    target_effort: str,
    selected_model: str,
    options: tuple[dict[str, Any], ...],
    *,
    fallback_config_options: tuple[dict[str, Any], ...] | None = None,
    default_effort: str | None = None,
) -> tuple[dict[str, Any], ...]:
    try:
        resp = await client.session_set_config_option(session_id, effort_option_id, target_effort)
    except AcpRpcError as exc:
        raise AntigravityModelSelectionError(
            f"Antigravity rejected reasoning effort {target_effort!r} for model {selected_model!r}: "
            f"{exc.message}",
            reason="effort_rejected",
            config_options=fallback_config_options,
            model=selected_model,
            default_effort=default_effort,
        ) from exc
    try:
        updated = validate_model_selection_receipt(resp, selected_model)
    except AntigravityModelSelectionError as exc:
        raise AntigravityModelSelectionError(
            str(exc),
            reason=exc.reason,
            config_options=exc.config_options or fallback_config_options,
            model=selected_model,
            default_effort=default_effort,
        ) from exc
    if not updated:
        return _with_option_current_value(
            options,
            categories=_EFFORT_CATEGORIES,
            ids=(effort_option_id, *_EFFORT_IDS),
            value=target_effort,
        )
    returned_effort_opt = _find_config_option(
        updated,
        categories=_EFFORT_CATEGORIES,
        ids=(effort_option_id, *_EFFORT_IDS),
    )
    if returned_effort_opt is not None:
        confirmed_effort = _option_current_value(returned_effort_opt)
        if confirmed_effort is not None and confirmed_effort != target_effort:
            raise AntigravityModelSelectionError(
                f"Antigravity applied reasoning effort {confirmed_effort!r} instead of requested "
                f"{target_effort!r} for model {selected_model!r}.",
                reason="effort_mismatch",
                config_options=updated,
                model=selected_model,
                default_effort=default_effort,
            )
    return updated


async def apply_model_and_effort(
    client: AcpClient,
    session_id: str,
    config_options: Sequence[Mapping[str, Any]],
    *,
    model: str | None,
    effort: str | None,
    current_model: str | None = None,
    current_effort: str | None = None,
    default_effort: str | None = None,
    force_reapply: bool = False,
) -> AppliedModelConfig:
    """Explicitly apply Avibe's model, then dependent ``thought_level``, via ACP.

    Always applies ``model`` before ``thought_level`` because the valid
    ``thought_level`` values depend on the selected model and are returned in
    the updated ``configOptions`` from the model ``session/set_config_option``
    response. When clearing an active effort override (``effort=None`` while
    ``current_effort`` was set), restores the model's native baseline effort
    (or re-applies the model when no baseline is known) so stale overrides never
    persist on the ACP server. Fails explicitly on missing, unsupported, or
    rejected selections and never falls back to the CLI default.
    """
    selected_model = _clean_optional(model)
    if not selected_model:
        raise AntigravityModelSelectionError(
            "No Antigravity model selected; Avibe requires an explicit model and never falls back to the CLI default.",
            reason="model_selection_missing",
        )

    selected_effort = _clean_optional(effort)
    prior_model = _clean_optional(current_model)
    prior_effort = _clean_optional(current_effort)
    options = tuple(dict(item) for item in config_options)

    model_option = _find_config_option(options, categories=("model",), ids=("model",))
    allowed_models = {value for value, _ in _extract_option_choices_ordered(model_option or {})}
    if (
        model_option is None or not isinstance(model_option.get("id"), str) or not model_option["id"].strip()
        or (isinstance(model_option.get("options"), list) and not allowed_models)
    ):
        raise AntigravityModelSelectionError(
            f"Antigravity ACP server did not advertise a selectable 'model' config option for {selected_model!r}.",
            reason="model_option_unavailable",
        )
    if allowed_models and selected_model not in allowed_models:
        raise AntigravityModelSelectionError(
            f"Antigravity model {selected_model!r} is not supported by this session "
            f"(available: {', '.join(sorted(allowed_models))}).",
            reason="model_unsupported",
        )

    model_option_id = str(model_option["id"])
    server_model = _option_current_value(model_option)
    model_needs_apply = force_reapply or prior_model != selected_model or server_model != selected_model
    model_options_refreshed = False

    if model_needs_apply:
        options, model_options_refreshed = await _set_model_option(
            client,
            session_id,
            model_option_id,
            selected_model,
            options,
        )

    latest_options = options if model_options_refreshed else None

    effort_option = _find_config_option(
        options,
        categories=_EFFORT_CATEGORIES,
        ids=_EFFORT_IDS,
    )
    baseline_effort = _clean_optional(default_effort)
    if effort_option is not None:
        allowed_efforts = {value for value, _ in _extract_option_choices_ordered(effort_option)}
        baseline_effort = _valid_option_value(baseline_effort, allowed_efforts)
        advertised_default = _valid_option_value(_option_default_value(effort_option), allowed_efforts)
        advertised_current = _valid_option_value(_option_current_value(effort_option), allowed_efforts)
        if advertised_default is not None:
            baseline_effort = advertised_default
        elif baseline_effort is None and (
            prior_effort is None or (model_options_refreshed and advertised_current != prior_effort)
        ):
            baseline_effort = advertised_current
    else:
        allowed_efforts = set()
        baseline_effort = None

    if effort_option is None or not allowed_efforts:
        selected_effort = None
    elif selected_effort is not None and selected_effort not in allowed_efforts:
        from core.session_route_succession import _nearest_effort

        offered = [value for value, _ in _extract_option_choices_ordered(effort_option)]
        if baseline_effort in offered:
            offered.remove(baseline_effort)
            offered.insert(0, baseline_effort)
        selected_effort = _nearest_effort(selected_effort, offered)

    if selected_effort is not None and effort_option is not None:
        effort_option_id = str(effort_option["id"])
        server_effort = _option_current_value(effort_option)
        # Re-apply effort whenever model changed or effort differs from server/tracked state.
        if model_needs_apply or prior_effort != selected_effort or server_effort != selected_effort:
            options = await _set_effort_option(
                client,
                session_id,
                effort_option_id,
                selected_effort,
                selected_model,
                options,
                fallback_config_options=latest_options,
                default_effort=baseline_effort,
            )
    elif effort_option is not None and isinstance(effort_option.get("id"), str):
        effort_option_id = str(effort_option["id"])
        server_effort = _option_current_value(effort_option)
        reset_target = baseline_effort
        if reset_target is not None and (
            server_effort != reset_target
            or (force_reapply and not model_options_refreshed)
        ):
            options = await _set_effort_option(
                client,
                session_id,
                effort_option_id,
                reset_target,
                selected_model,
                options,
                fallback_config_options=latest_options,
                default_effort=baseline_effort,
            )
        elif prior_effort is not None and reset_target is None:
            if not model_needs_apply:
                options, refreshed = await _set_model_option(
                    client,
                    session_id,
                    model_option_id,
                    selected_model,
                    options,
                )
                if refreshed:
                    model_options_refreshed = True
                    latest_options = options
                effort_option = _find_config_option(
                    options,
                    categories=_EFFORT_CATEGORIES,
                    ids=(effort_option_id, *_EFFORT_IDS),
                )
            if effort_option is not None and isinstance(effort_option.get("id"), str):
                effort_option_id = str(effort_option["id"])
                allowed_efforts = {value for value, _ in _extract_option_choices_ordered(effort_option)}
                server_effort = _option_current_value(effort_option)
                refreshed_default = _valid_option_value(_option_default_value(effort_option), allowed_efforts)
                if refreshed_default is not None:
                    baseline_effort = refreshed_default
                    if server_effort != refreshed_default:
                        options = await _set_effort_option(
                            client,
                            session_id,
                            effort_option_id,
                            refreshed_default,
                            selected_model,
                            options,
                            fallback_config_options=latest_options,
                            default_effort=baseline_effort,
                        )
                elif server_effort == prior_effort and bool(allowed_efforts - {prior_effort}):
                    raise AntigravityModelSelectionError(
                        f"Antigravity kept reasoning effort {server_effort!r} for model {selected_model!r} "
                        "after clearing the override and advertised no default value to restore.",
                        reason="effort_reset_unavailable",
                        config_options=latest_options,
                        model=selected_model,
                        default_effort=baseline_effort,
                    )
                else:
                    baseline_effort = _valid_option_value(server_effort, allowed_efforts)

    return AppliedModelConfig(
        model=selected_model,
        effort=selected_effort,
        config_options=options,
        default_effort=baseline_effort,
    )


def _config_str(config: Any, field_name: str) -> str:
    value = getattr(config, field_name, None)
    return str(value).strip() if value is not None else ""


def _extract_antigravity_config(config: Any) -> Any:
    if config is None:
        return None
    agents = getattr(config, "agents", None)
    if agents is not None and hasattr(agents, "antigravity"):
        return getattr(agents, "antigravity")
    if hasattr(config, "antigravity"):
        return getattr(config, "antigravity")
    return config


def _canonical_auth_mode(antigravity_config: Any) -> str:
    raw = (_config_str(antigravity_config, "auth_mode") or "oauth-personal").lower()
    return raw if raw in _CANONICAL_AUTH_MODES else "oauth-personal"


def _gemini_generation(cfg: Any) -> str | None:
    generation = getattr(cfg, "api_key_generation", None)
    if getattr(cfg, "api_key_ref", None) == "sys.agent.antigravity.default.api_key" and valid_generation(generation):
        return generation
    return None


def _auth_fingerprint(cfg: Any, generation: str | None) -> str:
    payload = {
        "auth_mode": _canonical_auth_mode(cfg),
        "api_key": _config_str(cfg, "api_key"),
        "base_url": _config_str(cfg, "base_url"),
        "gcp_project": _config_str(cfg, "gcp_project"),
        "gcp_location": _config_str(cfg, "gcp_location"),
    }
    if generation:
        # A separate JSON member keeps this namespace disjoint from all legacy
        # plaintext fingerprints, including a key that happens to look like a generation.
        del payload["api_key"]
        payload["api_key_generation"] = generation
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def migrated_inventory_binding(cfg: Any, generation: str) -> str | None:
    """A verified custody-only move is not a change of account or endpoint."""
    if _canonical_auth_mode(cfg) != "gemini-api-key" or not _config_str(cfg, "api_key"):
        return None
    return f"{_auth_fingerprint(cfg, generation)}:{_auth_fingerprint(cfg, None)}"


def auth_config_fingerprint(antigravity_config: Any) -> str:
    """The same non-secret picker authority for the persisted and live session."""
    cfg = _extract_antigravity_config(antigravity_config)
    generation = _gemini_generation(cfg)
    current = _auth_fingerprint(cfg, generation)
    if generation:
        # Keep already observed models and in-flight ACP publishers on the same
        # row. Never follow this migration binding for another generation or URL.
        binding = getattr(cfg, "api_key_inventory_binding", None)
        if isinstance(binding, str):
            bound_scope, _, legacy_scope = binding.partition(":")
            if bound_scope == current and re.fullmatch(r"[0-9a-f]{64}", legacy_scope):
                return legacy_scope
    return current


def observation_scope(config: Any) -> str:
    """Capture before launching ACP. A login generation scopes public hints only."""
    cfg = _extract_antigravity_config(config)
    if _canonical_auth_mode(cfg) == "oauth-personal":
        from modules.agents.antigravity.auth import read_antigravity_auth_generation

        return "personal:" + read_antigravity_auth_generation()
    return auth_config_fingerprint(cfg)


def unavailable_public_models() -> set[str]:
    """Personal OAuth cannot identify an account. Only narrow the public fallback."""
    from config.v2_config import V2Config
    from core.chat_discovery import get_state_meta

    saved = get_state_meta(_PERSONAL_MENU)
    if not saved:
        return set()
    try:
        cfg = V2Config.load(persist_migrations=False).agents.antigravity
    except (ValueError, OSError):
        return set()
    return set(saved["unavailable"]) if saved["scope"] == observation_scope(cfg) else set()


def _record_personal_menu(scope: str, rows: list[dict[str, Any]]) -> None:
    from core.chat_discovery import set_state_meta
    from vibe.backend_model_catalog import backend_model_entries, load_bundled_catalog, load_cached_remote_catalog

    # Never persist a private ID, label or effort under an OAuth generation.
    catalogs = load_bundled_catalog(), load_cached_remote_catalog(schedule_refresh=False)
    public = {item["id"] for catalog in catalogs for item in backend_model_entries("antigravity", catalog)}
    missing = public.difference(row["id"] for row in rows)
    set_state_meta(_PERSONAL_MENU, {"scope": scope, "unavailable": sorted(missing)})


def account_cache_identity(config: Any) -> str | None:
    """Only the explicit Gemini key identifies an account across ACP sessions.

    Personal/business OAuth accounts can change without any config field changing.
    ADC project and location aren't identities either. Live ACP options remain
    valid inside the reporting session regardless of auth mode.
    """
    cfg = _extract_antigravity_config(config)
    if _canonical_auth_mode(cfg) == "gemini-api-key" and (_gemini_generation(cfg) or _config_str(cfg, "api_key")):
        return auth_config_fingerprint(cfg)
    return None


def extract_live_model_catalog_entries(
    session_or_config_options: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Extract live model catalog entries from ACP ``session/new`` or ``configOptions`` payloads."""
    entries_by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def _upsert(
        model_id: str,
        *,
        label: str | None = None,
        reasoning_efforts: Sequence[str] | None = None,
    ) -> None:
        cleaned_id = model_id.strip()
        if not cleaned_id:
            return
        existing = entries_by_id.get(cleaned_id)
        if existing is None:
            existing = {"id": cleaned_id}
            entries_by_id[cleaned_id] = existing
            order.append(cleaned_id)
        if label and label != cleaned_id and (not existing.get("label") or existing["label"] == cleaned_id):
            existing["label"] = label
        if reasoning_efforts is not None:
            existing["reasoning_efforts"] = list(reasoning_efforts)

    config_options: tuple[dict[str, Any], ...] = ()
    current_model: str | None = None

    if isinstance(session_or_config_options, Mapping):
        config_options = _normalize_config_options(session_or_config_options.get("configOptions"))
    elif isinstance(session_or_config_options, Sequence) and not isinstance(
        session_or_config_options, (str, bytes)
    ):
        config_options = tuple(
            dict(item) for item in session_or_config_options if isinstance(item, Mapping)
        )

    model_option = _find_config_option(config_options, categories=("model",), ids=("model",))
    if model_option is not None:
        for val, label in _extract_option_choices_ordered(model_option):
            _upsert(val, label=label)
        opt_current = _option_current_value(model_option)
        if opt_current:
            current_model = opt_current

    effort_option = _find_config_option(
        config_options,
        categories=_EFFORT_CATEGORIES,
        ids=("thought_level",),
    )
    if current_model in entries_by_id:
        efforts = [val for val, _ in _extract_option_choices_ordered(effort_option)] if effort_option else []
        _upsert(current_model, reasoning_efforts=efforts)

    return [entries_by_id[model_id] for model_id in order]


def invalidate_antigravity_live_models() -> None:
    # Released OAuth snapshots had no account identity. Never import them.
    (paths.get_state_dir() / _LIVE_MODELS_CACHE_FILENAME).unlink(missing_ok=True)


def _valid_picker_choices(raw: object) -> bool:
    if not isinstance(raw, list):
        return False
    ids = []
    for group in raw:
        if not isinstance(group, Mapping):
            return False
        choices = group.get("options", [group])
        if not isinstance(choices, list):
            return False
        for choice in choices:
            if not isinstance(choice, Mapping):
                return False
            value = choice.get("value")
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                return False
            ids.append(value)
    return len(ids) == len(set(ids))


def record_antigravity_live_models(config: Any, payload, *, auth_fingerprint: str | None = None) -> None:
    """Publish at the ACP observation, never on a timer that rereads an old file.

    A session response replaces membership atomically (including a confirmed
    empty list); a selection update can enrich known rows but cannot add or
    withdraw one. Personal OAuth can only narrow the public menu. Keep failed
    and malformed observations session-local.
    """
    from storage.lock import MigrationFileLock
    from core.handlers.direct_model_menu import PickerModel, publish_inventory, read_inventory

    complete = isinstance(payload, Mapping)
    identity = account_cache_identity(config)
    personal = _canonical_auth_mode(_extract_antigravity_config(config)) == "oauth-personal"
    if not identity and not (personal and complete):
        return
    scope = auth_fingerprint or observation_scope(config)
    options = payload.get("configOptions") if complete else payload
    if not isinstance(options, (tuple, list)) or not all(isinstance(row, Mapping) for row in options):
        return
    option = _find_config_option(options, categories=("model",), ids=("model",))
    effort = _find_config_option(options, categories=_EFFORT_CATEGORIES, ids=("thought_level",))
    if option is None or not _valid_picker_choices(option.get("options")):
        return
    if effort is not None and not _valid_picker_choices(effort.get("options")):
        return
    entries = extract_live_model_catalog_entries(payload)
    try:
        # ACP connection probes can run in Web as well as controller. Don't
        # let a delta race a replacement and revive a withdrawn model.
        with MigrationFileLock(paths.get_state_dir() / "antigravity-picker.lock", timeout_seconds=2):
            if scope != observation_scope(config):
                return
            if personal:
                _record_personal_menu(scope, entries)
                return
            rows = [PickerModel(**row) for row in entries]
            last = read_inventory("antigravity", identity)
            if not complete and last.observed_at is None:
                return
            previous = {row.id: row for row in last.models}
            updated = {row.id: row for row in rows}
            ids = updated if complete else previous
            merged = []
            for model_id in ids:
                row = updated.get(model_id) or previous[model_id]
                old = previous.get(model_id)
                if old is not None and row.reasoning_efforts is None:
                    row = replace(row, reasoning_efforts=old.reasoning_efforts)
                merged.append(row)
            if complete or tuple(merged) != last.models:
                publish_inventory("antigravity", identity, merged)
    except Exception:
        logger.debug("Antigravity inventory write skipped")


def read_antigravity_live_models(config: Any = None) -> list[dict[str, Any]] | None:
    """None = no proven account/observation; [] = authenticated, complete empty list."""
    from core.handlers.direct_model_menu import read_inventory
    if config is None:
        from config.v2_config import V2Config
        try:
            config = V2Config.load()
        except (FileNotFoundError, ValueError, OSError):
            return None
    snapshot = read_inventory("antigravity", account_cache_identity(config))
    if snapshot.observed_at is None:
        return None
    return [dict(id=row.id, **({"label": row.label} if row.label else {}),
                 **({"reasoning_efforts": list(row.reasoning_efforts)} if row.reasoning_efforts is not None else {}))
            for row in snapshot.models]
