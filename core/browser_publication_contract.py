"""Wire and journal values for the account's browser publication watermark."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from uuid import UUID

MAX_SEQUENCE = (1 << 53) - 1
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def sequence(value: object) -> int:
    if type(value) is not int or not 1 <= value <= MAX_SEQUENCE:
        raise ValueError("Invalid publication sequence")
    return value


def token(value: object) -> str:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise ValueError("Invalid publication token")
    if _encode(base64.urlsafe_b64decode(value + "=")) != value:
        raise ValueError("Noncanonical publication token")
    return value


def public_key(value: object) -> str:
    value = token(value)
    raw = base64.urlsafe_b64decode(value + "=")
    if not 0 < int.from_bytes(raw, "little") < (1 << 255) - 19:
        raise ValueError("Invalid publication key encoding")
    return value


def binding_id(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 256:
        raise ValueError("Invalid publication binding")
    return value


def registration_binding(value: object) -> str:
    value = binding_id(value)
    if str(UUID(value)) != value:
        raise ValueError("Noncanonical publication binding")
    return value


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _fingerprint(fields: list) -> str:
    return _encode(hashlib.sha256(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()).digest())


def _strict(value: object, keys: set[str]) -> dict:
    if not isinstance(value, dict) or value.keys() != keys:
        raise ValueError("Invalid publication document")
    return value


@dataclass(frozen=True)
class Watermark:
    controller_generation: int
    publish_sequence: int
    fingerprint: str

    @classmethod
    def read(cls, value: object) -> Watermark:
        obj = _strict(value, {"controller_generation", "publish_sequence", "fingerprint"})
        return cls(sequence(obj["controller_generation"]), sequence(obj["publish_sequence"]), token(obj["fingerprint"]))

    @property
    def pair(self) -> tuple[int, int]:
        return self.controller_generation, self.publish_sequence


@dataclass(frozen=True)
class Registration:
    binding_id: str
    public_key: str
    key_version: int
    publication: Watermark | None

    @classmethod
    def read(cls, value: object) -> Registration:
        obj = _strict(value, {"binding_id", "public_key", "key_version", "publication"})
        publication = None if obj["publication"] is None else Watermark.read(obj["publication"])
        return cls(registration_binding(obj["binding_id"]), public_key(obj["public_key"]), sequence(obj["key_version"]), publication)


def observation(reply: object) -> Registration | None:
    obj = _strict(reply, {"registration"})
    return None if obj["registration"] is None else Registration.read(obj["registration"])


@dataclass(frozen=True)
class Attempt:
    """A specific PUT, without retaining addresses from its payload."""

    binding_id: str | None
    public_key: str
    key_version: int
    publication: Watermark

    @classmethod
    def from_put(cls, binding: str | None, payload: dict) -> Attempt:
        candidates = payload.get("lan_candidates")
        fields = [
            payload["public_key"], payload["key_version"], payload.get("loopback_port"),
            None if candidates is None else [[item["host"], item["port"]] for item in candidates],
        ]
        return cls(binding, public_key(fields[0]), sequence(fields[1]), Watermark(
            sequence(payload["controller_generation"]), sequence(payload["publish_sequence"]), _fingerprint(fields),
        ))

    @classmethod
    def read(cls, value: object) -> Attempt:
        obj = _strict(value, {"binding_id", "public_key", "key_version", "publication"})
        return cls(None if obj["binding_id"] is None else registration_binding(obj["binding_id"]),
                   public_key(obj["public_key"]), sequence(obj["key_version"]), Watermark.read(obj["publication"]))

    def matches(self, registration: Registration) -> bool:
        return (self.binding_id in (None, registration.binding_id)
                and (self.public_key, self.key_version, self.publication)
                == (registration.public_key, registration.key_version, registration.publication))

    def first_payload(self) -> dict:
        """Only an identity-only first PUT can be resumed, with identical bytes."""
        generation, number = self.publication.pair
        payload = {
            "public_key": self.public_key, "key_version": self.key_version,
            "controller_generation": generation, "publish_sequence": number,
        }
        if self.binding_id is not None or number != 1 or self != self.from_put(None, payload):
            raise ValueError("Cannot reconstruct an endpoint publication")
        return payload


@dataclass(frozen=True)
class Claim:
    expected: Registration
    controller_generation: int
    claim_id: str

    @classmethod
    def read(cls, value: object) -> Claim:
        obj = _strict(value, {"expected", "controller_generation", "claim_id"})
        expected = Registration.read(obj["expected"])
        generation = sequence(obj["controller_generation"])
        if expected.publication is None or generation <= expected.publication.controller_generation:
            raise ValueError("Invalid publication claim predecessor")
        return cls(expected, generation, token(obj["claim_id"]))

    def result(self) -> Registration:
        expected = self.expected
        previous = expected.publication
        if previous is None:
            raise ValueError("Missing publication claim predecessor")
        fingerprint = _fingerprint([
            "browser-publication-claim-v1", expected.binding_id, expected.public_key, expected.key_version,
            previous.controller_generation, previous.publish_sequence, previous.fingerprint,
            self.controller_generation, self.claim_id,
        ])
        return Registration(expected.binding_id, expected.public_key, expected.key_version,
                            Watermark(self.controller_generation, 1, fingerprint))
