"""Read-only view of the retained Hub inventory for model pickers."""
from __future__ import annotations

from dataclasses import replace
from typing import Mapping

from config.v2_config import ModelHubConfig


RegisteredModels = Mapping[str, frozenset[str]]


def registered_picker_config(config: ModelHubConfig, registered: RegisteredModels | None) -> ModelHubConfig:
    """Narrow registered subscriptions without writing inventory, routes or deletion markers.

    Native CLIs don't use the engine registry; an API key may also route an explicit
    passthrough target that wasn't in its listing. Neither is disproved by absence
    from the registry. Without a positive registration, don't offer a retained
    subscription model as a choice. The projection is never saved or used to
    classify an engine failure.
    """
    if registered is None:
        return config
    sources = []
    changed = False
    for source in config.sources:
        if source.supply_channel == "hub" and source.kind == "subscription":
            ids = registered.get(source.id, frozenset())
            models = [model for model in source.models if model.retired or model.id in ids]
            if len(models) != len(source.models):
                source = replace(source, models=models)
                changed = True
        sources.append(source)
    return replace(config, sources=sources) if changed else config
