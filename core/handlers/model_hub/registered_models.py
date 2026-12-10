"""Read-only view of the retained Hub inventory for model pickers."""
from __future__ import annotations

from dataclasses import replace
from typing import Mapping

from config.v2_config import ModelHubConfig

from .families import registration_ids

RegisteredModels = Mapping[str, frozenset[str]]


def registered_picker_config(config: ModelHubConfig, registered: RegisteredModels | None) -> ModelHubConfig:
    """Narrow offered models without writing inventory, routes or deletion markers.

    Native CLIs don't use the engine registry. An API key may still route an
    explicit passthrough target: that is a routing decision, not evidence that
    the Source lists it. Removing a row here leaves manual routes intact.
    The projection is never saved or used to classify an engine failure.
    """
    sources = []
    changed = False
    for source in config.sources:
        ids = registration_ids(source)
        if registered is not None and source.id in registered:
            live = registered[source.id]
            ids = live if ids is None else live.intersection(ids)
        if source.supply_channel == "hub" and source.protocol != "search" and ids is not None:
            models = [model for model in source.models if model.provenance == "manual" or model.retired or model.id in ids]
            if len(models) != len(source.models):
                source = replace(source, models=models)
                changed = True
        sources.append(source)
    return replace(config, sources=sources) if changed else config
