"""Wire IDs are selections; labels are presentation only."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from modules.agents.acp.client import AcpClient
from modules.agents.base import AgentRequest


def _clean_optional(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def resolve_requested_model_and_effort(
    request: AgentRequest,
) -> tuple[str | None, str | None]:
    """Resolve the explicit Avibe-owned ``(model, effort)`` for one ACP Turn.

    Never reads or falls back to any backend-native CLI default.
    """
    subagent_model = _clean_optional(request.subagent_model)
    if subagent_model:
        model: str | None = subagent_model
    elif request.vibe_agent_model_explicit:
        model = _clean_optional(request.vibe_agent_model)
    else:
        model = _clean_optional(request.vibe_agent_model) or _clean_optional(request.vibe_agent_inherited_model)

    subagent_effort = _clean_optional(request.subagent_reasoning_effort)
    if subagent_effort:
        effort: str | None = subagent_effort
    elif request.vibe_agent_reasoning_effort_explicit:
        effort = _clean_optional(request.vibe_agent_reasoning_effort)
    else:
        effort = _clean_optional(request.vibe_agent_reasoning_effort) or _clean_optional(
            request.vibe_agent_inherited_reasoning_effort
        )

    return model, effort


def _extract_option_choices_ordered(option: Mapping[str, Any]) -> list[tuple[str, str | None]]:
    """Read the flat or grouped select choices defined by ACP config options."""
    choices: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    raw = option.get("options")
    if not isinstance(raw, list):
        return choices
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        grouped = entry.get("options", [entry])
        if not isinstance(grouped, list):
            continue
        for choice in grouped:
            if not isinstance(choice, Mapping):
                continue
            value = choice.get("value")
            if not isinstance(value, str) or not value or value in seen:
                continue
            seen.add(value)
            name = choice.get("name")
            choices.append((value, name.strip() if isinstance(name, str) and name.strip() else None))
    return choices


def _select(payload: Mapping[str, Any], category: str) -> Mapping[str, Any]:
    options = payload.get("configOptions")
    if isinstance(options, list):
        for option in options:
            if (
                isinstance(option, Mapping)
                and option.get("type") == "select"
                and option.get("category") == category
                and isinstance(option.get("id"), str)
                and option["id"]
            ):
                return option
    return {}


def _legacy(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    models = payload.get("models")
    return models if isinstance(models, Mapping) else {}


def parse_model_catalog(session_payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Picker rows; dependent efforts are known only for the peer's current model."""
    model = _select(session_payload, "model")
    choices = dict(_extract_option_choices_ordered(model))
    current = model.get("currentValue")
    if not choices:
        legacy = _legacy(session_payload)
        current = legacy.get("currentModelId")
        rows = legacy.get("availableModels")
        for row in rows if isinstance(rows, list) else ():
            if isinstance(row, Mapping) and isinstance(value := row.get("modelId"), str) and value.strip():
                label = row.get("name")
                choices.setdefault(value, label if isinstance(label, str) else None)
    efforts = [v for v, _ in _extract_option_choices_ordered(_select(session_payload, "thought_level"))]
    return [
        {"id": v, "label": label or v, **({"reasoning_efforts": efforts} if current == v else {})}
        for v, label in choices.items()
        if v.strip()
    ]


class SelectionError(ValueError):
    """The requested setting is not supported or its receipt did not confirm it."""


def verify_selection(payload: Mapping[str, Any], *, model: str | None, effort: str | None) -> None:
    """Recheck observed configuration at the prompt write boundary after asynchronous prep."""
    rows = parse_model_catalog(payload)
    if rows and model is None:
        raise SelectionError("model_selection_missing")
    if model is not None:
        modern = _select(payload, "model")
        current = (
            modern.get("currentValue")
            if _extract_option_choices_ordered(modern)
            else _legacy(payload).get("currentModelId")
        )
        if current != model or not any(row["id"] == model for row in rows):
            raise SelectionError("model_mismatch")
    if effort is not None:
        option = _select(payload, "thought_level")
        if effort != option.get("currentValue") or effort not in dict(_extract_option_choices_ordered(option)):
            raise SelectionError("thought_level_mismatch")


async def apply_selection(
    client: AcpClient, sid: str, payload: dict[str, Any], *, model: str | None, effort: str | None
) -> None:
    async def apply(category: str, value: str) -> None:
        option = _select(payload, category)
        if value not in dict(_extract_option_choices_ordered(option)):
            raise SelectionError(f"{category}_unavailable")
        if option.get("currentValue") != value:
            receipt = await client.session_set_config_option(sid, option["id"], value)
            payload["configOptions"] = receipt.get("configOptions")
            if _select(payload, category).get("currentValue") != value:
                raise SelectionError(f"{category}_mismatch")

    rows = parse_model_catalog(payload)
    if model is None and rows:
        raise SelectionError("model_selection_missing")
    modern = bool(_extract_option_choices_ordered(_select(payload, "model")))
    if model is not None:
        if model not in {r["id"] for r in rows}:
            raise SelectionError("model_unavailable")
        if modern:
            await apply("model", model)
        elif _legacy(payload).get("currentModelId") != model:
            # Legacy set_model returns an empty acknowledgement, not configOptions.
            await client.session_set_model(sid, model)
            payload["models"] = {**_legacy(payload), "currentModelId": model}
    if effort is not None:
        await apply("thought_level", effort)
        if modern and model is not None and _select(payload, "model").get("currentValue") != model:
            raise SelectionError("model_mismatch")
