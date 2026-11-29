"""Read-only inputs for Hub offers, derived from the configured Source menu."""
from __future__ import annotations

from dataclasses import dataclass, replace

from config.v2_config import MODEL_HUB_SOURCE_MENU_BACKENDS, ModelHubBackendModelConfig, ModelHubConfig, ModelHubRouteHopConfig

NATIVE_OFFER_BACKENDS = MODEL_HUB_SOURCE_MENU_BACKENDS
OFFER_CANDIDATE_BACKENDS = NATIVE_OFFER_BACKENDS | {"vibey"}


@dataclass
class OfferedModel(ModelHubBackendModelConfig):
    """Present only in a single read snapshot; never serialize as membership."""

    listed_hops: tuple[ModelHubRouteHopConfig, ...] = ()


def listed_supplier_view(config: ModelHubConfig, backend: str) -> ModelHubConfig:
    """Only assigned, usable Hub Sources and the model rows shown as available.

    A row is not evidence of a live inference or a complete upstream listing. Do
    not refresh here, consult a native CLI, or give this projection to a writer.
    """
    indexed = {source.id: source for source in config.sources}
    suppliers = []
    for source_id in config.effective_source_order(backend):
        source = indexed.get(source_id)
        if (source is None or source.supply_channel != "hub" or not source.credential_ref
                or source.state.status in {"needs_action", "error"} or not config.source_eligible_for_backend(source, backend)):
            continue
        listed = [model for model in source.models if not model.retired]
        if listed:
            suppliers.append(replace(source, models=listed))
    return replace(config, sources=suppliers)
