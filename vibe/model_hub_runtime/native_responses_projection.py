"""Instance opt-in to a strict first write; neither the switch nor a Source shape proves WS support."""

from __future__ import annotations

from dataclasses import dataclass, field
import stat
from typing import TYPE_CHECKING

from config.paths import get_state_dir

if TYPE_CHECKING:
    from .client import EngineConnection
    from .state import SourceRecord

def instance_opted_in() -> bool:
    # Same owner-operated instance directory as Claude's disable-message-threads;
    # positive opt-in here. No file contents, caller flag or persisted Source verdict.
    try:
        return stat.S_ISREG((get_state_dir() / "enable-responses-continuation").lstat().st_mode)
    except (OSError, RuntimeError):
        return False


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
