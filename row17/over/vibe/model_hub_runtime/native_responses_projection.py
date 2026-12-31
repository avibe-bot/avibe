"""Which Sources may try the Responses connection that sends only what is new. A shape proves no WS support."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .client import EngineConnection
    from .state import SourceRecord


def eligible_source(source: SourceRecord) -> bool:
    return (
        source.protocol == "openai_responses"
        and source.vendor in {"custom", "openai", "codex"}
        and (not source.allowed_origins or "vibey" in source.allowed_origins)
        and bool(source.model_ids or source.route_model_ids)
    )


@dataclass(frozen=True, repr=False)
class NativeRoute:
    source: str
    credential_ref: str
    prefix: str
    model: str
    launch: str
    engine_version: str
    connection: EngineConnection = field(repr=False, compare=False)

    @property
    def routed_model(self) -> str:
        return f"{self.prefix}/{self.model}"
