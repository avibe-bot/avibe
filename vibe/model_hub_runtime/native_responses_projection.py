"""Release-owned eligibility for the optional native Responses transport; never a caller grant."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .client import EngineConnection
    from .state import SourceRecord

# No build has completed release qualification. Version strings and Source input cannot opt in.
QUALIFIED_NATIVE_MANIFESTS: frozenset[str] = frozenset()
# Release evidence of a real upstream WS create on this exact Source projection. A UI probe,
# common vendor/model, or qualification on a different manifest is not transport evidence.
VERIFIED_NATIVE_SOURCES: frozenset[tuple[str, SourceRecord]] = frozenset()


def projected_sources(manifest: str | None, sources) -> frozenset[SourceRecord]:
    if manifest not in QUALIFIED_NATIVE_MANIFESTS:
        return frozenset()
    return frozenset(
        source
        for source in sources
        if (manifest, source) in VERIFIED_NATIVE_SOURCES
        and source.protocol == "openai_responses"
        and source.vendor in {"custom", "openai", "codex"}
        and (not source.allowed_origins or "vibey" in source.allowed_origins)
        and (source.model_ids or source.route_model_ids)
    )


@dataclass(frozen=True, repr=False)
class NativeRoute:
    source: str
    credential_ref: str
    prefix: str
    model: str
    launch: str
    connection: EngineConnection = field(repr=False, compare=False)

    @property
    def routed_model(self) -> str:
        return f"{self.prefix}/{self.model}"
