"""Synchronous client of the paired backend's sealed mail relay. No redirects or diagnostics."""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Literal

from core.mail_pins import Peer
from vibe import mail_custody as custody, remote_access

PULL_BYTES = 1_572_864
BATCH = 64
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
Refusal = Literal["no_such_bot", "unreadable", "unverified_sender"]


class Failure(str, Enum):
    INVALID = "invalid_request"
    UNAUTHORIZED = "invalid_device_secret"
    FORBIDDEN = "forbidden"
    ABSENT = "not_found"
    NO_MAILBOX = "no_mailbox"
    METHOD = "method_not_allowed"
    REBIND = "rebind_required"
    STATE = "state_changed"
    REPLACE = "new_key_required"
    KEY = "key_changed"
    FULL = "mailbox_full"
    NOTES = "notes_waiting"
    MEDIA = "unsupported_media_type"
    LIMIT = "rate_limited"
    UNAVAILABLE = "unavailable"
    NETWORK = "unreachable"
    PROTOCOL = "malformed"


@dataclass(frozen=True)
class Record:
    key_id: str | None
    on: bool
    state: str


class RelayError(Exception):
    def __init__(self, code: Failure, *, retry_after: int = 0, record: Record | None = None):
        super().__init__(code.value)
        self.code = code
        self.retry_after = retry_after
        self.record = record


@dataclass(frozen=True)
class Row:
    id: str
    lease_token: str
    key_id: str
    letter: dict[str, str] | None = field(repr=False)


@dataclass(frozen=True)
class Pull:
    letters: tuple[Row, ...]
    poll_after_seconds: int


@dataclass(frozen=True)
class Receipt:
    id: str
    lease_token: str
    reason: Refusal | None


@dataclass(frozen=True)
class Note:
    id: str
    letter_id: str
    reason: Literal[Refusal, "key_replaced", "expired"]


class _Object(dict):
    """A repeated *letter* field becomes null after attribution. Other repeats abort."""

    def __init__(self, pairs):
        super().__init__()
        self.repeated = set()
        for key, value in pairs:
            if key in self:
                self.repeated.add(key)
            self[key] = value


def _require(condition) -> None:
    if not condition:
        raise RelayError(Failure.PROTOCOL)


def _exact(obj, *keys) -> None:
    _require(isinstance(obj, _Object) and not obj.repeated and obj.keys() == set(keys))


def _uuid(value) -> str:
    try:
        return custody.validate_letter_id(value)
    except ValueError:
        raise RelayError(Failure.PROTOCOL) from None


def _record(obj, *, changed=False) -> Record:
    _exact(obj, "key_id", "on", "state", *(["error"] if changed else []))
    key, on, state = obj["key_id"], obj["on"], obj["state"]
    _require(type(on) is bool and type(state) is str and (not on or key is not None))
    _require((state == "none" and key is None) or re.fullmatch("[0-9a-f]{32}", state))
    if key is not None:
        try:
            custody.decode_field(key, 32)
        except ValueError:
            raise RelayError(Failure.PROTOCOL) from None
    return Record(key, on, state)


def _row(value, key_id: str) -> Row:
    outer = {"id", "lease_token", "key_id"}
    inner = {"letter_id", "sealed"}
    _require(isinstance(value, _Object) and outer <= value.keys() <= outer | inner and value.repeated <= inner)
    _require(value["key_id"] == key_id)
    letter = None if value.repeated else custody.filter_untrusted_letter({k: value.get(k) for k in inner})
    return Row(_uuid(value["id"]), _uuid(value["lease_token"]), key_id, letter)


def _batch(obj, key):
    values = obj[key]
    _require(type(values) is list and len(values) <= BATCH)
    return values


def _error(status, obj, action, retry):
    # A pre-relay backend can return an HTML 404. Only an exact negative
    # directory answer may ever cause a refusal or a permanent send failure.
    if status == 404:
        if action in ("send", "lookup") and obj == {"error": "no_mailbox"} and not obj.repeated:
            return RelayError(Failure.NO_MAILBOX)
        return RelayError(Failure.ABSENT)
    known = {400: [Failure.INVALID], 401: [Failure.UNAUTHORIZED], 403: [Failure.FORBIDDEN],
             405: [Failure.METHOD], 415: [Failure.MEDIA], 429: [Failure.LIMIT], 503: [Failure.UNAVAILABLE]}
    conflicts = [Failure.REBIND]
    if action in ("put", "delete", "pull", "send", "ack", "refuse"):
        conflicts.append(Failure.STATE)
    if action == "put":
        conflicts.append(Failure.REPLACE)
    if action == "send":
        conflicts.extend((Failure.KEY, Failure.FULL, Failure.NOTES))
    for code in conflicts if status == 409 else known.get(status, ()):
        if obj.get("error") != code.value:
            continue
        if code == Failure.STATE and action in ("put", "delete"):
            return RelayError(code, record=_record(obj, changed=True))
        _exact(obj, "error")
        return RelayError(code, retry_after=retry if code == Failure.LIMIT else 0)
    return RelayError(Failure.PROTOCOL)


def _read(response: http.client.HTTPResponse, cap: int, deadline: float) -> _Object:
    size = response.getheader("Content-Length")
    transfer = response.getheader("Transfer-Encoding")
    _require(not response.getheader("Content-Encoding"))
    _require(transfer is None or (transfer.lower() == "chunked" and size is None))
    if size is not None:
        _require(re.fullmatch(r"[0-9]{1,10}", size) and int(size) <= cap)
    data = bytearray()
    while len(data) <= cap:
        _require(time.monotonic() < deadline)
        chunk = response.read1(min(16_384, cap + 1 - len(data)))
        if not chunk:
            break
        data.extend(chunk)
    _require(len(data) <= cap and (size is None or len(data) == int(size)))
    _require(response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() == "application/json")
    try:
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=_Object, parse_constant=int)
    except (ValueError, RecursionError):
        raise RelayError(Failure.PROTOCOL) from None
    _require(isinstance(obj, _Object) and not obj.repeated)
    return obj


class Relay:
    """One admitted service step. Fence again after DNS/TLS and before sending any credential."""

    def __init__(self, credentials: tuple[str, str, str], check: Callable[[], None]):
        origin, instance, secret = credentials
        self.origin = custody.validate_backend_origin(origin)
        self.prefix = f"/api/v1/instances/{custody.validate_instance_id(instance)}/mail/"
        _require(re.fullmatch(r"[\x21-\x2b\x2d-\x7e]{1,512}", secret))
        self.secret = secret
        self.check = check

    def _call(self, action: str, payload=None):
        method = action.upper() if action in ("get", "put", "delete") else "POST"
        path = self.prefix + ("key" if method != "POST" else action)
        data = None if payload is None else json.dumps(payload, separators=(",", ":")).encode("ascii")
        cap = {"send": 98_304, "notes": 16_384, "ack": 16_384, "refuse": 16_384}.get(action, 2048)
        _require(not data or len(data) <= cap)
        self.check()
        try:
            target, _ = remote_access._normalize_pairing_backend_url(self.origin)
            proxy = remote_access._validated_backend_proxy_url(self.origin)
            if not target or target.base_url != self.origin or (target.requires_proxy and not proxy):
                raise RelayError(Failure.NETWORK)
            headers = {"Host": target.host_header, "X-Vibe-Device-Secret": self.secret, "Connection": "close"}
            if data is not None:
                headers["Content-Type"] = "application/json"
            deadline = time.monotonic() + 8
            for conn in remote_access._validated_backend_connections(target, 5.0, proxy):
                try:
                    conn.set_debuglevel(0)
                    try:
                        conn.connect()
                    except (OSError, http.client.HTTPException):
                        if time.monotonic() < deadline:
                            continue  # No request bytes sent yet.
                        raise
                    self.check()
                    _require(time.monotonic() < deadline)
                    conn.request(method, path, data, headers)
                    with conn.getresponse() as response:
                        status = response.status
                        try:
                            obj = _read(response, PULL_BYTES if action == "pull" else 16_384, deadline)
                        except (RelayError, OSError, http.client.HTTPException):
                            if status == 404:
                                raise RelayError(Failure.ABSENT) from None
                            raise
                        if status == 200 or (status == 409 and action in ("ack", "refuse") and "results" in obj):
                            return status, obj
                        delay = response.getheader("Retry-After", "")
                        retry = int(delay) if re.fullmatch("[0-9]{1,6}", delay) else 0
                        raise _error(status, obj, action, retry)
                finally:
                    conn.close()
        except (ValueError, OSError, RuntimeError, http.client.HTTPException):
            pass
        raise RelayError(Failure.NETWORK) from None

    def get(self) -> Record:
        return _record(self._call("get")[1])

    def put(self, state: str, slot: custody.MailSlot, proof: str) -> Record:
        result = _record(self._call("put", dict(state=state, seal_key=slot.seal_key, sign_key=slot.sign_key,
                                                proof=proof))[1])
        _require(result.on and result.key_id == slot.key_id)
        return result

    def delete(self, state: str) -> Record:
        result = _record(self._call("delete", {"state": state})[1])
        _require(not result.on and result.state != state)
        return result

    def lookup(self, *, label: str | None = None, instance_id: str | None = None) -> Peer:
        _require((label is None) != (instance_id is None))
        selector = {"label": label} if label is not None else {"instance_id": instance_id}
        _, obj = self._call("lookup", selector)
        _exact(obj, "instance_id", "label", "seal_key", "sign_key", "key_id")
        _require(selector.items() <= obj.items() and type(obj["label"]) is str and _LABEL.fullmatch(obj["label"]))
        _require(obj["label"] != "local" and obj["instance_id"] != "local")
        try:
            custody.validate_instance_id(obj["instance_id"])
            x, a, key = (custody.decode_field(obj[name], 32) for name in ("seal_key", "sign_key", "key_id"))
        except ValueError:
            raise RelayError(Failure.PROTOCOL) from None
        _require(x != a and hashlib.sha256(b"avibe-mail:key:v1\0" + x + a).digest() == key)
        return Peer(**obj)

    def pull(self, key_id: str) -> Pull:
        _, obj = self._call("pull", {"key_id": key_id})
        _exact(obj, "letters", "poll_after_seconds")
        delay = obj["poll_after_seconds"]
        _require(type(delay) is int and 10 <= delay <= 3600)
        rows = tuple(_row(value, key_id) for value in _batch(obj, "letters"))
        _require(len(rows) == len({row.id for row in rows}) == len({row.lease_token for row in rows}))
        return Pull(rows, delay)

    def send(self, key_id: str, peer: Peer, letter_id: str, sealed: str) -> None:
        _, obj = self._call("send", dict(key_id=key_id, recipient_id=peer.instance_id, recipient_key_id=peer.key_id,
                                         letter_id=letter_id, sealed=sealed))
        _exact(obj, "accepted")
        _require(obj["accepted"] is True)

    def settle(self, key_id: str, batch: list[Receipt]) -> set[str]:
        """Return the stale row IDs. Never rebind one result to a different lease."""
        _require(1 <= len(batch) <= BATCH and len(batch) == len({row.id for row in batch}))
        refuse = batch[0].reason is not None
        rows = []
        for row in batch:
            _require((row.reason is not None) == refuse)
            item = dict(id=row.id, lease_token=row.lease_token)
            if refuse:
                item["reason"] = row.reason
            rows.append(item)
        status, obj = self._call("refuse" if refuse else "ack", dict(key_id=key_id, rows=rows))
        _exact(obj, "results")
        values = _batch(obj, "results")
        _require(len(values) == len(rows))
        stale = set()
        for request, result in zip(rows, values):
            _require(isinstance(result, _Object) and not result.repeated and type(result.get("status")) is int)
            if result == dict(id=request["id"], status=409, error="lease_expired"):
                stale.add(request["id"])
            else:
                _require(result == dict(id=request["id"], status=200))
        _require((status == 409) == (len(stale) == len(rows)))
        return stale

    def notes(self, kept: list[str]) -> list[Note]:
        _, obj = self._call("notes", {"kept": kept})
        _exact(obj, "notes")
        notes = []
        seen = set(kept)
        for item in _batch(obj, "notes"):
            _exact(item, "id", "letter_id", "reason")
            row_id = _uuid(item["id"])
            _require(row_id not in seen and item["reason"] in (
                "no_such_bot", "unverified_sender", "unreadable", "expired", "key_replaced"))
            seen.add(row_id)
            notes.append(Note(row_id, _uuid(item["letter_id"]), item["reason"]))
        return notes
