"""Authority of an admitted input, independent of its transcript or routing author."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
import json
from typing import Any, Mapping


RESOURCE_KEY = "resource_user_context"
_SCHEMA = "authority_schema"
_ORIGIN = "authority_origin"
_ABSENT = object()


class Origin(str, Enum):
    LOCAL = "local"
    REPRESENTED = "represented"
    REFUSED = "refused"


@dataclass(frozen=True)
class DeliveryAuthority:
    origin: Origin
    # Canonical JSON gives value equality (including bool vs int) and prevents a
    # downstream metadata writer from mutating another consumer's decision.
    _claims: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.origin, Origin) or (self.origin is Origin.REPRESENTED) != (self._claims is not None):
            raise ValueError("invalid authority result")

    @staticmethod
    def from_claims(value: object = _ABSENT) -> DeliveryAuthority:
        if value is _ABSENT:
            return LOCAL
        if not isinstance(value, dict) or not isinstance(value.get("sub"), str) or not value["sub"].strip():
            return REFUSED
        return DeliveryAuthority(Origin.REPRESENTED, json.dumps(value, sort_keys=True, separators=(",", ":")))

    @staticmethod
    def from_metadata(metadata: object) -> DeliveryAuthority:
        if not isinstance(metadata, dict):
            return REFUSED
        return DeliveryAuthority.from_claims(metadata.get(RESOURCE_KEY, _ABSENT))

    @property
    def represented(self) -> bool:
        """Both refused and known remote callers must pass remote access gates."""
        return self.origin is not Origin.LOCAL

    @property
    def snapshot(self) -> dict[str, Any] | None:
        if self.origin is Origin.REPRESENTED:
            return json.loads(self._claims)
        return {} if self.origin is Origin.REFUSED else None

    def permits_opencode_start(self) -> bool:
        """The native Task tool can spawn an unbound child; only owners may start."""
        if self.origin is Origin.LOCAL:
            return True
        if self.origin is not Origin.REPRESENTED:
            return False
        from storage.resource_access_service import ResourceAccessError, resource_user_context_from_metadata

        try:
            context = resource_user_context_from_metadata({RESOURCE_KEY: self.snapshot})
        except (ResourceAccessError, OSError):
            return False
        return bool(context and context.is_instance_owner)

    def encode_run_pin(self, run_id: str) -> str:
        return json.dumps({"run": run_id, "snapshot": self.snapshot, **self.receipt()}, separators=(",", ":"))

    @staticmethod
    def decode_run_pin(raw: object, run_id: str) -> DeliveryAuthority:
        evidence = stored_object(raw)
        if evidence is None or evidence.get("run") != run_id or "snapshot" not in evidence:
            return REFUSED
        actor = LOCAL if evidence["snapshot"] is None else DeliveryAuthority.from_claims(evidence["snapshot"])
        return actor.checked_against([evidence], required=True)

    def write_metadata(self, target: dict[str, Any]) -> None:
        target.pop(RESOURCE_KEY, None)
        if self.represented:
            target[RESOURCE_KEY] = self.snapshot

    def dispatch_metadata(self, metadata: object) -> dict[str, Any]:
        """Apply this admission to a dispatch copy, never to an editable definition."""
        result = dict(metadata) if isinstance(metadata, dict) else {}
        self.write_metadata(result)
        return result

    def agree(self, other: DeliveryAuthority) -> DeliveryAuthority:
        """No copy or reconciliation grants authority either observation refused."""
        return self if self == other else REFUSED

    def receipt(self) -> dict[str, Any]:
        digest = hashlib.sha256((self._claims or self.origin.value).encode()).hexdigest()
        return {_SCHEMA: 1, _ORIGIN: self.origin.value, "authority_sha256": digest}

    def checked_against(self, events: object, *, required: bool = False) -> DeliveryAuthority:
        if not isinstance(events, list) or not events or any(not isinstance(e, dict) for e in events):
            return REFUSED
        marked = [e for e in events if any(k in e for k in (_SCHEMA, _ORIGIN, "authority_sha256"))]
        if not marked:
            return REFUSED if required else self
        if (len(marked) != 1 or marked[0] is not events[0] or type(marked[0].get(_SCHEMA)) is not int
                or any(marked[0].get(key) != expected for key, expected in self.receipt().items())):
            return REFUSED
        return self


LOCAL = DeliveryAuthority(Origin.LOCAL)
REFUSED = DeliveryAuthority(Origin.REFUSED)


def scheduler_input(record: Mapping[str, Any]) -> bool:
    """Only scheduler captures have an authoritative nested definition snapshot."""
    return (
        record.get("source") == "harness" and record.get("author") == "harness"
        and record.get("type") in ("harness", "assistant")
        and record.get("author_name") not in ("show_intent", "show_annotation")
        and not str(record.get("native_message_id") or "").startswith("show:")
    )


def stored_object(raw: object) -> dict[str, Any] | None:
    """Decode without converting a present unreadable value into an empty object."""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def metadata_object(metadata: object) -> dict[str, Any]:
    """Keep a present malformed envelope at the anonymous floor when copying it."""
    return metadata if isinstance(metadata, dict) else {RESOURCE_KEY: REFUSED.snapshot}


def authority_metadata(raw: object) -> dict[str, Any]:
    """Project a required stored metadata object without erasing a decoding refusal."""
    return metadata_object(stored_object(raw))


def record_authority(record: Mapping[str, Any]) -> DeliveryAuthority:
    """Read an immutable Message or unaccepted Message candidate, never a routing overlay."""
    metadata = stored_object(record.get("metadata_json"))
    if metadata is None or not record.get("platform"):
        return REFUSED
    harness = record.get("author") == "harness" and record.get("source") == "harness"
    synthetic = harness and record.get("type") in ("harness", "assistant", "annotation")
    if not synthetic and record.get("platform") != "avibe":
        return LOCAL  # Ordinary IM sender IDs and metadata are not Workbench credentials.
    author = record.get("author_id")
    if not author and not synthetic and "message_kind" not in record:
        author = metadata.get("_memory_user_id")  # Released before explicit author IDs.
    top = metadata.get(RESOURCE_KEY, _ABSENT)
    actor = DeliveryAuthority.from_claims(top)
    if scheduler_input(record):
        nested = metadata
        for key in ("scheduled_provenance", "platform_specific", "message_metadata"):
            if key not in nested:
                break
            nested = nested[key]
            if not isinstance(nested, dict):
                return REFUSED
        else:
            if RESOURCE_KEY in nested:
                captured = DeliveryAuthority.from_metadata(nested)
                actor = captured if top is _ABSENT else actor.agree(captured)
    if not synthetic and (actor.represented or isinstance(author, str) and author.startswith("remote:")):
        if actor.origin is not Origin.REPRESENTED or author != f"remote:{actor.snapshot['sub']}":
            return REFUSED
    return actor
