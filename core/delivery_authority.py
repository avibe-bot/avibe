"""The principal of an admitted input, distinct from its transcript and routing author."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Mapping


RESOURCE_KEY = "resource_user_context"
_SCHEMA = "authority_schema"
_ORIGIN = "authority_origin"


@dataclass(frozen=True)
class DeliveryAuthority:
    # None is the local compatibility path. An empty mapping is anonymous remote.
    snapshot: dict[str, Any] | None

    @property
    def represented(self) -> bool:
        return self.snapshot is not None

    def receipt(self) -> dict[str, Any]:
        return {_SCHEMA: 1, _ORIGIN: "represented" if self.represented else "local"}

    def checked_against(self, events: object) -> DeliveryAuthority:
        if not isinstance(events, list) or any(not isinstance(e, dict) for e in events):
            return DeliveryAuthority({})
        marked = [e for e in events if _SCHEMA in e or _ORIGIN in e]
        if not marked:  # Released v1 histories have no origin receipt.
            return self
        if (
            len(marked) != 1
            or marked[0] is not events[0]
            or type(marked[0].get(_SCHEMA)) is not int
            or marked[0][_SCHEMA] != 1
            or marked[0].get(_ORIGIN) != self.receipt()[_ORIGIN]
        ):
            return DeliveryAuthority({})
        return self


def scheduler_input(record: Mapping[str, Any]) -> bool:
    """A scheduler's captured spec is host data. Show and retry are also Harness authors."""
    return (
        record.get("source") == "harness"
        and record.get("author") == "harness"
        and record.get("type") in ("harness", "assistant")
        and record.get("author_name") not in ("show_intent", "show_annotation")
        and not str(record.get("native_message_id") or "").startswith("show:")
    )


def record_authority(record: Mapping[str, Any]) -> DeliveryAuthority:
    """Read an immutable Message or unaccepted Message candidate, never request payload metadata."""
    try:
        metadata = json.loads(record.get("metadata_json") or "{}")
    except (TypeError, ValueError):
        return DeliveryAuthority({})
    if not isinstance(metadata, dict) or not record.get("platform"):
        return DeliveryAuthority({})
    harness = record.get("author") == "harness" and record.get("source") == "harness"
    synthetic = harness and record.get("type") in ("harness", "assistant", "annotation")
    if not synthetic and record.get("platform") != "avibe":
        return DeliveryAuthority(None)  # IM sender IDs/metadata are not Workbench credentials.
    author = record.get("author_id")
    if not author and not synthetic and "message_kind" not in record:
        author = metadata.get("_memory_user_id")  # Released before explicit author IDs.
    remote_author = not synthetic and isinstance(author, str) and author.startswith("remote:")
    sources = [metadata]
    if scheduler_input(record):
        provenance = metadata.get("scheduled_provenance")
        spec = provenance.get("platform_specific") if isinstance(provenance, dict) else None
        nested = spec.get("message_metadata") if isinstance(spec, dict) else None
        if isinstance(nested, dict):
            sources.append(nested)
    claims = [source[RESOURCE_KEY] for source in sources if RESOURCE_KEY in source]
    if not claims:
        return DeliveryAuthority({} if remote_author else None)
    snapshot = claims[0]
    if (
        not isinstance(snapshot, dict)
        or not isinstance(snapshot.get("sub"), str)
        or not snapshot["sub"].strip()
        or any(json.dumps(other, sort_keys=True) != json.dumps(snapshot, sort_keys=True) for other in claims[1:])
        or (not synthetic and author != f"remote:{snapshot['sub']}")
    ):
        return DeliveryAuthority({})
    return DeliveryAuthority(snapshot)
