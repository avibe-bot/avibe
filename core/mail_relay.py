"""Synchronous client of the paired backend's sealed mail relay. No redirects or diagnostics."""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import socket
import ssl
import threading
import time
from concurrent.futures import CancelledError, Future, InvalidStateError, TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Callable, Literal

from core import mail
from core.mail_pins import Peer
from vibe import mail_custody as custody

PULL_BYTES = 1_572_864
BATCH = 64
_DEADLINE = 20
_PULL_DEADLINE = 100
_FILES_DEADLINE = 120  # Three megabytes going up, and Amazon's answer.
_CONNECTING = threading.BoundedSemaphore(1)
_PLACE = re.compile(r"[0-9a-f]{32}")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
Refusal = Literal["refused", "unreadable"]
#: Why avibe.bot did not hand an ordinary mail to Amazon. Each of them: it is not there.
UNSENT = frozenset({"files_missing", "files_unreadable", "kind_refused", "label_changed", "not_yours", "stopped", "too_many_avibes", "different_letter", "not_offered",
                    "day_full", "address_full", "rate_limited", "all_full", "again"})


class Failure(str, Enum):
    INVALID = "invalid_request"
    UNAUTHORIZED = "invalid_device_secret"
    FORBIDDEN = "forbidden"
    ABSENT = "not_found"
    NO_MAILBOX = "no_mailbox"
    METHOD = "method_not_allowed"
    REBIND = "rebind_required"
    STATE = "state_changed"
    FRIENDS = "friends_changed"
    REPLACE = "new_key_required"
    KEY = "key_changed"
    FULL = "mailbox_full"
    NOTES = "notes_waiting"
    FILES_FULL = "files_full"
    FILES_MISSING = "files_missing"
    MEDIA = "unsupported_media_type"
    LIMIT = "rate_limited"
    UNAVAILABLE = "unavailable"
    NETWORK = "unreachable"
    PROTOCOL = "malformed"
    GONE = "gone"

    @property
    def uncertain_after_write(self) -> bool:
        # Before the write hook no transport failure can have sent a letter.
        # After it, only a definitive negative reply rules out acceptance.
        return self in (Failure.NETWORK, Failure.UNAVAILABLE, Failure.PROTOCOL)


@dataclass(frozen=True)
class Record:
    key_id: str | None
    on: bool
    state: str
    list_key: bytes | None = field(default=None, repr=False)


class Unsent(Exception):
    """A clear no to one ordinary mail, with avibe.bot's own word."""

    def __init__(self, word: str, *, why: str | None = None, retry_after: int = 0):
        super().__init__(word)
        self.word, self.why, self.retry_after = word, why, retry_after


@dataclass(frozen=True)
class Outcome:
    letter_id: str
    state: str
    reason: str | None
    message_id: str | None
    change: int = 0


#: Why avibe.bot takes no files for a letter, or not now. Each of them: nothing more of it is there than before.
NO_FILES = {404: frozenset({"no_mailbox", "gone"}), 429: frozenset({"day_full"}), 409: frozenset({
    "takes_no_files", "key_changed", "files_too_large", "account_full", "too_many_letters", "receiver_full", "store_full", "other_files", "state_changed",
    "places_gone", "files_missing"})}


class NoFiles(Exception):
    """A clear no to the files of one letter, with avibe.bot's own word. ``missing``: which piece of which file, both from 0."""

    def __init__(self, word: str, *, retry_after: int = 0, missing: tuple[tuple[int, int], ...] = ()):
        super().__init__(word)
        self.word, self.retry_after, self.missing = word, retry_after, missing


class RelayError(Exception):
    def __init__(self, code: Failure, *, retry_after: int = 0, record: Record | None = None, friends_state: str | None = None, why: str = ""):
        super().__init__(code.value)
        self.code = code
        self.retry_after = retry_after
        self.record = record
        self.friends_state = friends_state
        self.why = why  # Why avibe.bot was not even reached, for the log: one of a few words, never an address or what somebody else said.


@dataclass(frozen=True, order=True)
class Mark:
    instance_id: str
    key_id: str


@dataclass(frozen=True)
class Lying:
    """The files that avibe.bot has for a letter: how long each is as it lies there, in the letter's order, and until when they can be fetched."""

    lengths: tuple[int, ...]
    until: str


@dataclass(frozen=True)
class Row:
    id: str
    lease_token: str
    key_id: str
    letter: dict[str, str] | None = field(repr=False)
    request: bool
    sender: Mark | None
    same_owner: bool | None
    files: Lying | None = None


@dataclass(frozen=True)
class Stranger:
    """Who wrote it is known only from the sealed letter, never from the relay."""

    id: str
    lease_token: str
    key_id: str
    letter: dict[str, str] | None = field(repr=False)
    outside: bool = False
    files: Lying | None = None


@dataclass(frozen=True)
class Pull:
    letters: tuple[Row, ...]
    poll_after_seconds: int


@dataclass(frozen=True)
class KeyPage:
    lines: tuple[bytes, ...] = field(repr=False)
    heads: tuple
    more: bool


@dataclass(frozen=True)
class Receipt:
    id: str
    lease_token: str
    reason: Refusal | None
    receipt: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Returned:
    id: str
    letter_id: str
    receipt: str = field(repr=False)


@dataclass(frozen=True)
class Unfetched:
    """Files of a letter of ours, by their place in it, that lay at avibe.bot for seven days and were fetched by nobody. That somebody did is never told."""

    id: str
    letter_id: str
    files: tuple[int, ...]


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
    # The key that names stand under in the public list comes along where avibe.bot has that list.
    listed = "list_key" in obj if isinstance(obj, dict) and not changed else False
    _exact(obj, "key_id", "on", "state", *(["error"] if changed else []), *(["list_key"] if listed else []))
    key, on, state = obj["key_id"], obj["on"], obj["state"]
    _require(type(on) is bool and type(state) is str and (not on or key is not None))
    _require((state == "none" and key is None) or re.fullmatch("[0-9a-f]{32}", state))
    if key is not None:
        try:
            custody.decode_field(key, 32)
        except ValueError:
            raise RelayError(Failure.PROTOCOL) from None
    try:
        return Record(key, on, state, custody.decode_field(obj["list_key"], 32) if listed else None)
    except ValueError:
        raise RelayError(Failure.PROTOCOL) from None


def _friends_state(value: object) -> str:
    _require(type(value) is str and (value == "none" or re.fullmatch("[0-9a-f]{32}", value)))
    return value


def _mark(value: object) -> Mark:
    _exact(value, "instance_id", "key_id")
    try:
        custody.validate_instance_id(value["instance_id"])
        custody.decode_field(value["key_id"], 32)
    except ValueError:
        raise RelayError(Failure.PROTOCOL) from None
    return Mark(**value)


def _marks(values) -> set[Mark]:
    _require(type(values) is list and len(values) <= 5000)
    result = {_mark(value) for value in values}
    _require(len(result) == len(values))
    return result


def _lying(value) -> Lying:
    _exact(value, "lengths", "until")
    lengths, until = value["lengths"], value["until"]
    _require(isinstance(lengths, list) and 0 < len(lengths) <= 100 and all(type(each) is int and 0 < each < 1 << 40 for each in lengths))
    _require(isinstance(until, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", until))
    try:  # Never longer than it can be: a clock that is wrong there must not keep them waiting for ever.
        ends = min(datetime.fromisoformat(until[:19] + "+00:00"), mail._now() + timedelta(days=8))
    except ValueError:
        raise RelayError(Failure.PROTOCOL) from None
    return Lying(tuple(lengths), ends.isoformat())


def _with_files(value, can: bool) -> Lying | None:
    """Only who says that it can take files is told of them. What is said of them is taken away here, so that the rest is looked at as before."""
    if not can or not isinstance(value, _Object) or "files" not in value:
        return None
    _require("files" not in value.repeated)
    return _lying(value.pop("files"))


def _row(value, key_id: str, can: bool = False) -> Row:
    files = _with_files(value, can)
    _require(isinstance(value, _Object) and type(value.get("request")) is bool)
    request = value["request"]
    outer = {"id", "lease_token", "key_id", "request", "same_owner" if request else "sender"}
    inner = {"letter_id", "sealed"}
    _require(outer <= value.keys() <= outer | inner and value.repeated <= inner)
    _require(value["key_id"] == key_id and (not request or type(value["same_owner"]) is bool))
    letter = None if value.repeated else custody.filter_untrusted_letter({k: value.get(k) for k in inner})
    return Row(_uuid(value["id"]), _uuid(value["lease_token"]), key_id, letter, request,
               None if request else _mark(value["sender"]), value.get("same_owner"), files)


def _stranger(value, key_id: str, outside: bool, can: bool = False) -> Stranger:
    files = _with_files(value, can)
    outer, inner = {"id", "lease_token", "key_id"}, {"letter_id", "sealed"}
    _require(isinstance(value, _Object))
    mail = "outside" in value
    if mail:  # Ordinary mail. It comes only to whoever asked for it.
        _require(outside and value["outside"] is True)
        outer = outer | {"outside"}
    _require(outer <= value.keys() <= outer | inner and value.repeated <= inner)
    _require(value["key_id"] == key_id)
    letter = None if value.repeated else custody.filter_untrusted_letter({k: value.get(k) for k in inner})
    _require(not (mail and files))  # Those of ordinary mail are named in the letter that our gateway has sealed.
    return Stranger(_uuid(value["id"]), _uuid(value["lease_token"]), key_id, letter, mail, files)


def _batch(obj, key):
    values = obj[key]
    _require(type(values) is list and len(values) <= BATCH)
    return values


def _why(value) -> str | None:
    _require(value is None or isinstance(value, str) and re.fullmatch(r"[A-Za-z_]{1,40}", value))
    return value


def _said(obj, letter_id: str, change: int = 0) -> Outcome:
    """What became of one ordinary mail. A state of a later avibe.bot is none this version can act on."""
    from core.mail_sending import STATES

    message_id = obj["message_id"]
    _require(obj["state"] in STATES and (message_id is None or isinstance(message_id, str) and re.fullmatch(r"<[\x21-\x7e]{1,253}>", message_id)))
    return Outcome(letter_id, obj["state"], _why(obj["reason"]), message_id, change)


def _missing(obj) -> tuple[tuple[int, int], ...]:
    pieces = obj.get("missing")
    _require(isinstance(pieces, list) and 0 < len(pieces) <= 1000 and all(
        isinstance(each, list) and len(each) == 2 and all(type(n) is int and 0 <= n < 1000 for n in each) for each in pieces))
    return tuple((file, piece) for file, piece in pieces)


def _error(status, obj, action, retry):
    if action == "outside/send" and status in (409, 429) and obj.get("error") in UNSENT and not obj.repeated:
        return Unsent(obj["error"], why=_why(obj.get("reason")), retry_after=retry)
    if action.startswith("files/") and isinstance(obj, _Object) and not obj.repeated and obj.get("error") in NO_FILES.get(status, ()):
        return NoFiles(obj["error"], retry_after=retry, missing=_missing(obj) if obj["error"] == "files_missing" else ())
    # A pre-relay backend can return an HTML 404. Only an exact negative
    # directory answer may ever cause a refusal or a permanent send failure.
    if status == 404:
        if action.removeprefix("strangers/") in ("send", "lookup") and obj == {"error": "no_mailbox"} and not obj.repeated:
            return RelayError(Failure.NO_MAILBOX)
        if action == "strangers/piece" and obj == {"error": "gone"} and not obj.repeated:
            return RelayError(Failure.GONE)
        return RelayError(Failure.ABSENT)
    known = {400: [Failure.INVALID], 401: [Failure.UNAUTHORIZED], 403: [Failure.FORBIDDEN],
             405: [Failure.METHOD], 415: [Failure.MEDIA], 429: [Failure.LIMIT], 503: [Failure.UNAVAILABLE]}
    if status == 409:
        if action == "friends" and obj.get("error") == "state_changed":
            _exact(obj, "error", "state")
            return RelayError(Failure.STATE, friends_state=_friends_state(obj["state"]))
        if action == "pull" and obj.get("error") == "friends_changed":
            _exact(obj, "error", "friends_state")
            return RelayError(Failure.FRIENDS, friends_state=_friends_state(obj["friends_state"]))
    conflicts = [Failure.REBIND]
    action = action.removeprefix("strangers/").removeprefix("outside/")
    if action in ("put", "delete", "pull", "send", "ack", "refuse"):
        conflicts.append(Failure.STATE)
    if action == "put":
        conflicts.append(Failure.REPLACE)
    if action == "send":
        conflicts.extend((Failure.KEY, Failure.FULL, Failure.NOTES, Failure.FILES_FULL, Failure.FILES_MISSING))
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


class RelayStop(threading.Event):
    """One service generation; the serialized lane owns at most one live call."""

    def __init__(self):
        super().__init__()
        self._guard = threading.Lock()
        self._abort = None

    def on_stop(self, abort) -> None:
        with self._guard:
            if not self.is_set() or abort is None:
                self._abort = abort
                return
        abort()  # Stop raced registration of the next wait.

    def set(self) -> None:
        with self._guard:
            super().set()
            abort, self._abort = self._abort, None
        if abort:
            abort()


def _connect(origin: str, deadline: float, handoff: Future, slots, dial=None) -> None:
    # getaddrinfo and a proxy's CONNECT header loop have no total timeout.
    # Bound even stuck resolvers to their own slots. They never receive the device
    # secret, a request, or a callback that could dispatch after cancellation.
    try:
        if handoff.cancelled():
            return
        conn, host = (dial or _dial)(origin, deadline, handoff)
    except Exception as exc:
        conn, why = None, exc.why if isinstance(exc, RelayError) else _why_not(exc)
    finally:
        slots.release()
    try:
        if conn is None:
            handoff.set_exception(RelayError(Failure.NETWORK, why=why))
        else:
            handoff.set_result((conn, host))
    except InvalidStateError:  # Timeout already cancelled the handoff.
        if conn is not None:
            conn.close()


def _why_not(exc: BaseException | None) -> str:
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "the certificate is not avibe.bot's"
    if str(exc) in ("unsupported_https_proxy_scheme", "socks_proxy_unavailable"):
        return str(exc)
    return "no answer in time" if exc is None or isinstance(exc, TimeoutError) else type(exc).__name__


def _dial(origin: str, deadline: float, handoff: Future):
    from vibe import remote_access

    target, refused = remote_access._normalize_pairing_backend_url(origin)
    proxy = remote_access._validated_backend_proxy_url(origin)
    if not target or target.base_url != origin or (target.requires_proxy and not proxy):
        raise RelayError(Failure.NETWORK, why=refused or "pairing_backend_proxy_required")
    return _reach(target, proxy, deadline, handoff)


def _reach(target, proxy, deadline: float, handoff: Future):
    from vibe import remote_access

    last = None
    for conn in remote_access._validated_backend_connections(target, 5.0, proxy):
        if handoff.cancelled() or time.monotonic() >= deadline:
            conn.close()
            break
        conn.set_debuglevel(0)
        handoff.add_done_callback(lambda future, c=conn: _interrupt(c.sock) if future.cancelled() and c.sock else None)
        try:
            conn.connect()
        except (OSError, http.client.HTTPException) as exc:
            conn.close()
            last = exc
            continue  # No request bytes sent yet.
        return conn, target.host_header
    raise RelayError(Failure.NETWORK, why=_why_not(last))


def _connection(origin: str, deadline: float, stop: RelayStop, *, slots=_CONNECTING, dial=None):
    if stop.is_set() or not slots.acquire(blocking=False):
        raise RelayError(Failure.NETWORK)
    handoff = Future()
    stop.on_stop(handoff.cancel)
    try:
        threading.Thread(target=_connect, args=(origin, deadline, handoff, slots, dial), daemon=True).start()
    except RuntimeError:
        slots.release()
        raise RelayError(Failure.NETWORK) from None
    try:
        return handoff.result(timeout=max(0, deadline - time.monotonic()))
    except CancelledError:
        raise RelayError(Failure.NETWORK) from None
    except FutureTimeoutError:
        if not handoff.cancel():
            handoff.result()[0].close()
        raise RelayError(Failure.NETWORK, why=_why_not(None)) from None


def _interrupt(sock) -> None:
    # HTTPResponse can own the last reference to a connection-close socket.
    # close() alone does not interrupt a header or chunk-line read on its file.
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def sign_in_keys(origin: str, stop: RelayStop, check: Callable[[], bool]) -> list:
    """Public sign-in key set over the paired HTTPS transport; no device credentials."""
    deadline = time.monotonic() + 5
    conn, host = _connection(origin, deadline, stop)
    try:
        stop.on_stop(lambda sock=conn.sock: _interrupt(sock))
        _require(check() and not stop.is_set() and time.monotonic() < deadline)
        watchdog = threading.Timer(deadline - time.monotonic(), _interrupt, args=(conn.sock,))
        watchdog.daemon = True
        watchdog.start()
        try:
            conn.request("GET", "/oauth/jwks.json", headers={"Host": host, "Connection": "close"})
            with conn.getresponse() as response:
                _require(response.status == 200)
                obj = _read(response, 65_536, deadline)
        finally:
            watchdog.cancel()
    finally:
        stop.on_stop(None)
        conn.close()
    keys = obj.get("keys")
    _require(isinstance(keys, list) and all(isinstance(key, _Object) and not key.repeated for key in keys))
    return keys


class Relay:
    """One admitted service step. Fence again after DNS/TLS and before sending any credential."""

    def __init__(self, credentials: tuple[str, str, str], check: Callable[[], None], *, limits=None, stop=None,
                 dial_slots=_CONNECTING, takes_files: bool = False):
        origin, instance, secret = credentials
        self.takes_files = takes_files  # What this Avibe can do, said with each call. Only who says it hears it of others.
        self.origin = custody.validate_backend_origin(origin)
        self.dial_slots = dial_slots
        self.instance_id = custody.validate_instance_id(instance)
        self.prefix = f"/api/v1/instances/{self.instance_id}/mail/"
        _require(re.fullmatch(r"[\x21-\x2b\x2d-\x7e]{1,512}", secret))
        self.secret = secret
        self.check = check
        self.stop = stop if stop is not None else RelayStop()
        self.deadline: float | None = None
        self.limits: dict[str, float] = {} if limits is None else limits

    def available(self, bucket: str) -> bool:
        return not 0 < self.limits.get(bucket, 0) - mail._now().timestamp() <= 3600

    def _call(self, action: str, payload=None, *, before_write=None):
        bucket = "key" if action in ("get", "put", "delete") else action
        if action == "send" and payload.get("request") is True:
            bucket = "request"
        if not self.available(bucket):
            raise RelayError(Failure.LIMIT)
        try:
            return self._request(action, payload, before_write)
        except RelayError as exc:
            if exc.code == Failure.LIMIT:
                self.limits[bucket] = mail._now().timestamp() + (exc.retry_after or 30)
            raise
        finally:
            self.stop.on_stop(None)

    def _request(self, action: str, payload, before_write):
        method = action.upper() if action in ("get", "put", "delete") else "GET" if action == "own" else "POST"
        path = self.prefix + ("key" if action in ("get", "put", "delete") else action)
        if action == "list":  # Public. Who asks for it is nobody's business, so no secret goes along.
            method, path, payload = "GET", f"/api/v1/mail/list?from={payload}", None
        if action == "friends":
            method = "PUT"
        data = None if payload is None else json.dumps(payload, separators=(",", ":")).encode("ascii")
        cap = {"friends": PULL_BYTES, "send": 98_304, "outside/send": 4_340_000, "report": 4_340_000, "files/begin": 4096, "notes": 16_384, "ack": 16_384, "gone": 16_384,
               "refuse": 16_384}.get(
            action.removeprefix("strangers/"), 2048)
        _require(not data or len(data) <= cap)
        deadline = time.monotonic() + (_PULL_DEADLINE if action.endswith("pull") else _FILES_DEADLINE if action == "outside/send" else _DEADLINE)
        if self.deadline is not None:
            deadline = min(deadline, self.deadline)
        self.check()
        conn, host = _connection(self.origin, deadline, self.stop, slots=self.dial_slots)
        try:
            # Keep the socket even after getresponse() detaches it from conn.
            self.stop.on_stop(lambda sock=conn.sock: _interrupt(sock))
            self.check()  # Not a network failure: preserve identity and admission errors.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RelayError(Failure.NETWORK)
            headers = {"Host": host, "Connection": "close"}
            if action != "list":
                headers |= {"X-Vibe-Device-Secret": self.secret, "X-Avibe-Mail-Client": "3"}
                if self.takes_files:
                    headers["X-Avibe-Mail-Can"] = "files"
            if data is not None:
                headers["Content-Type"] = "application/json"
            watchdog = threading.Timer(remaining, _interrupt, args=(conn.sock,))
            watchdog.daemon = True
            watchdog.start()
            try:
                if before_write:
                    before_write(deadline)
            except BaseException:
                watchdog.cancel()
                raise  # Preserve local fence failures, even if they subclass RuntimeError.
            try:
                conn.request(method, path, data, headers)
                with conn.getresponse() as response:
                    status = response.status
                    try:
                        # NOTES carries up to two full, independently capped batches.
                        limit = {"pull": PULL_BYTES, "friends": PULL_BYTES, "piece": PULL_BYTES, "list": PULL_BYTES, "notes": 32_768, "outside/outcomes": 65_536}.get(
                            action.removeprefix("strangers/"), 16_384)
                        obj = _read(response, limit, deadline)
                    except (RelayError, OSError, http.client.HTTPException):
                        if status == 404:
                            raise RelayError(Failure.ABSENT) from None
                        raise
                    if time.monotonic() >= deadline:
                        raise RelayError(Failure.NETWORK)
                    if status == 200 or (status == 409 and action in ("ack", "refuse", "strangers/ack") and "results" in obj):
                        return status, obj
                    delay = response.getheader("Retry-After", "")
                    retry = min(int(delay.lstrip("0")[:5] or "0"), 3600) if re.fullmatch("[0-9]+", delay) else 0
                    raise _error(status, obj, action, retry)
            except (ValueError, OSError, RuntimeError, http.client.HTTPException):
                raise RelayError(Failure.NETWORK) from None
            finally:
                watchdog.cancel()
        finally:
            conn.close()

    def get(self) -> Record:
        return _record(self._call("get")[1])

    def key_list(self, start: int) -> KeyPage:
        """The lines of the public list after this one, and what was signed about them."""
        from core.mail_key_file import Signed
        from core.mail_key_list import Head

        _, obj = self._call("list", start)
        _exact(obj, "lines", "heads", "more")
        lines, heads = obj["lines"], obj["heads"]
        _require(type(obj["more"]) is bool and type(lines) is list and type(heads) is list and len(lines) <= 2048 and len(heads) <= 4096)
        signed = []
        try:
            for each in heads:
                _exact(each, "n", "head", "time", "key", "sig")
                _require(all(type(each[k]) is int and 0 <= each[k] < 1 << 53 for k in ("n", "time", "key")))
                signed.append(Signed(Head(each["n"], custody.decode_field(each["head"], 32), each["time"]), each["key"], custody.decode_field(each["sig"], 64)))
            return KeyPage(tuple(custody.decode_field(line, len(line) * 3 // 4) for line in lines), tuple(signed), obj["more"])
        except (ValueError, TypeError):
            raise RelayError(Failure.PROTOCOL) from None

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
        return self.lookup_entry(label=label, instance_id=instance_id)[0]

    def lookup_entry(self, *, label: str | None = None, instance_id: str | None = None,
                     action: str = "lookup") -> tuple[Peer, bool | None]:
        return self._directory(action, label, instance_id)[:2]

    def lookup_files(self, *, label: str | None = None, instance_id: str | None = None, stranger: bool = False) -> tuple[Peer, bool]:
        """The entry, and whether that Avibe can take files. An older avibe.bot says nothing of it, and then it cannot."""
        peer, _, can = self._directory("strangers/lookup" if stranger else "lookup", label, instance_id)
        return peer, can

    def _directory(self, action: str, label: str | None, instance_id: str | None) -> tuple[Peer, bool | None, bool]:
        _require((label is None) != (instance_id is None))
        selector = {"label": label} if label is not None else {"instance_id": instance_id}
        _, obj = self._call(action, selector)
        _require(isinstance(obj, _Object))
        claim, can = None, []
        if self.takes_files and "can" in obj:
            _require("can" not in obj.repeated)
            can = obj.pop("can")
            _require(isinstance(can, list) and len(can) <= 16 and all(type(word) is str for word in can))
        if "same_owner" in obj:
            _require(type(obj["same_owner"]) is bool)
            _exact(obj, "instance_id", "label", "seal_key", "sign_key", "key_id", "same_owner")
            claim = obj.pop("same_owner")
        else:
            _exact(obj, "instance_id", "label", "seal_key", "sign_key", "key_id")
        _require(selector.items() <= obj.items() and type(obj["label"]) is str and _LABEL.fullmatch(obj["label"]))
        _require(obj["label"] != "local" and obj["instance_id"] != "local")
        try:
            custody.validate_instance_id(obj["instance_id"])
            x, a, key = (custody.decode_field(obj[name], 32) for name in ("seal_key", "sign_key", "key_id"))
        except ValueError:
            raise RelayError(Failure.PROTOCOL) from None
        _require(x != a and hashlib.sha256(b"avibe-mail:key:v1\0" + x + a).digest() == key)
        return Peer(**obj), claim, "files" in can

    def begin_files(self, key_id: str, peer: Peer | None, letter_id: str, lengths: list[int]) -> list[str]:
        """A place for each file of a letter that has not gone yet, by its length as it will lie there. The same call has the same answer. No `peer`: an ordinary
        mail, whose files our mail server opens."""
        from vibe.mail_pieces import GATEWAY

        to = dict(instance_id=peer.instance_id, key_id=peer.key_id) if peer else dict(gateway=GATEWAY[1])
        _, obj = self._call("files/begin", dict(key_id=key_id, to=to, letter_id=letter_id, files=lengths))
        _exact(obj, "places")
        places = obj["places"]
        _require(isinstance(places, list) and len(places) == len(set(map(str, places))) == len(lengths)
                 and all(type(each) is str and _PLACE.fullmatch(each) for each in places))
        return places

    def put_files(self, key_id: str, place: str, pieces: list[int]) -> dict[int, str | None]:
        """An address for each of at most four pieces, or None: it lies there, whole. An address is a secret for ten minutes."""
        _, obj = self._call("files/put", dict(key_id=key_id, place=place, pieces=pieces))
        _exact(obj, "pieces")
        _require(isinstance(obj["pieces"], list) and len(obj["pieces"]) == len(pieces))
        found: dict[int, str | None] = {}
        for each, piece in zip(obj["pieces"], pieces):
            there = isinstance(each, dict) and "there" in each
            _exact(each, "piece", "there" if there else "url")
            _require(type(each["piece"]) is int and each["piece"] == piece and (each["there"] is True if there else type(each["url"]) is str))
            found[piece] = None if there else each["url"]
        return found

    def whole_files(self, key_id: str, letter_id: str) -> None:
        """Every piece lies there, by the store's own list. Only then the letter may go. `NoFiles.missing`: what does not."""
        _, obj = self._call("files/whole", dict(key_id=key_id, letter_id=letter_id))
        _exact(obj, "whole")
        _require(obj["whole"] is True)

    def drop_files(self, key_id: str, letter_id: str) -> None:
        """They are not wanted there any more. Whether somebody has begun to fetch them is not told."""
        _, obj = self._call("files/drop", dict(key_id=key_id, letter_id=letter_id))
        _exact(obj, "dropped")
        _require(obj["dropped"] is True)

    def get_files(self, key_id: str, sender_id: str, letter_id: str, file: int, pieces: list[int]) -> dict[int, str]:
        """An address for each of at most four pieces of a file that somebody sent us. `NoFiles("gone")`: nobody has them any more."""
        _, obj = self._call("files/get", dict(key_id=key_id, letter_id=letter_id, file=file, pieces=pieces, **{"from": sender_id}))
        _exact(obj, "pieces")
        _require(isinstance(obj["pieces"], list) and len(obj["pieces"]) == len(pieces))
        for each, piece in zip(obj["pieces"], pieces):
            _exact(each, "piece", "url")
            _require(type(each["piece"]) is int and each["piece"] == piece and type(each["url"]) is str)
        return {each["piece"]: each["url"] for each in obj["pieces"]}

    def done_files(self, key_id: str, sender_id: str, letter_id: str, file: int) -> None:
        """This file is here, whole and looked at. It can be said twice."""
        _, obj = self._call("files/done", dict(key_id=key_id, letter_id=letter_id, file=file, **{"from": sender_id}))
        _exact(obj, "done")
        _require(obj["done"] is True)

    def own(self) -> set[str]:
        """The other Avibes of the same person that have letters on. Their numbers: a key comes by the look-up alone."""
        _, obj = self._call("own")
        _exact(obj, "avibes")
        ids = obj["avibes"]
        _require(isinstance(ids, list) and all(type(each) is str for each in ids) and len(ids) == len(set(ids)))
        try:
            return {custody.validate_instance_id(each) for each in ids}
        except ValueError:
            raise RelayError(Failure.PROTOCOL) from None

    def gone(self, ids: list[str]) -> set[str]:
        """Which of these Avibes are deleted at avibe.bot. Of a closed mailbox or a lost friendship it says nothing here either."""
        _, obj = self._call("gone", dict(avibes=ids))
        _exact(obj, "gone")
        gone = obj["gone"]
        _require(isinstance(gone, list) and all(type(each) is str for each in gone) and len(gone) == len(set(gone)) and set(gone) <= set(ids))
        return set(gone)

    def lookup_stranger(self, *, label: str | None = None, instance_id: str | None = None) -> Peer:
        """On a budget of its own: checking strangers must not use up what writing to friends needs."""
        return self.lookup_entry(label=label, instance_id=instance_id, action="strangers/lookup")[0]

    def compare_friends(self, state: str, marks: set[Mark]) -> tuple[set[Mark], set[Mark]]:
        _, obj = self._call("friends", dict(state=state, all=[vars(m) for m in sorted(marks)]))
        _exact(obj, "state", "unknown", "unsent")
        _require(_friends_state(obj["state"]) == state)
        add, remove = _marks(obj["unknown"]), _marks(obj["unsent"])
        _require(add <= marks and not remove.intersection(marks) and all(m.instance_id != self.instance_id for m in remove))
        return add, remove

    def change_friends(self, state: str, add: set[Mark], remove: set[Mark], *, before_write) -> str:
        _, obj = self._call("friends", dict(state=state, add=[vars(m) for m in sorted(add)],
                                           remove=[vars(m) for m in sorted(remove)]), before_write=before_write)
        _exact(obj, "state")
        updated = _friends_state(obj["state"])
        _require(updated not in (state, "none"))
        return updated

    def pull(self, key_id: str, friends_state: str = "none") -> Pull:
        _, obj = self._call("pull", {"key_id": key_id, "friends_state": friends_state})
        _exact(obj, "letters", "friends_state", "poll_after_seconds")
        _require(_friends_state(obj["friends_state"]) == friends_state)
        delay = obj["poll_after_seconds"]
        _require(type(delay) is int and 10 <= delay <= 3600)
        rows = tuple(_row(value, key_id, self.takes_files) for value in _batch(obj, "letters"))
        _require(len(rows) == len({row.id for row in rows}) == len({row.lease_token for row in rows}))
        return Pull(rows, delay)

    def send(self, key_id: str, peer: Peer, letter_id: str, sealed: str, *, before_write=None, request: bool = False,
             stranger: bool = False) -> None:
        payload = dict(key_id=key_id, recipient_id=peer.instance_id, recipient_key_id=peer.key_id,
                       letter_id=letter_id, sealed=sealed)
        if request:
            custody.decode_field(sealed, 4144)
            payload["request"] = True
        _, obj = self._call("strangers/send" if stranger else "send", payload, before_write=before_write)
        _exact(obj, "accepted")
        _require(obj["accepted"] is True)

    def pull_strangers(self, key_id: str, outside: bool | None = None) -> tuple[tuple[Stranger, ...], int, str | None]:
        """Asking is what lets strangers write here, and with `outside` ordinary mail as well.

        The last value is the relay's word on that: `open`, `closed`, or `taken` if the
        ordinary mail of this name belongs to somebody who had it before."""
        _, obj = self._call("strangers/pull", {"key_id": key_id} | ({} if outside is None else {"outside": outside}))
        _exact(obj, "letters", "poll_after_seconds", *(() if outside is None else ("outside",)))
        state = obj.get("outside")
        _require(state in ((None,) if outside is None else ("open", "closed", "taken")))
        delay = obj["poll_after_seconds"]
        _require(type(delay) is int and 10 <= delay <= 3600)
        rows = tuple(_stranger(value, key_id, state == "open", self.takes_files) for value in _batch(obj, "letters"))
        _require(len(rows) == len({row.id for row in rows}))
        return rows, delay, state

    def piece(self, key_id: str, place: str, letter_id: str) -> dict:
        """One sealed piece of a large file. `Failure.GONE`: it lies there no longer."""
        _, obj = self._call("strangers/piece", dict(key_id=key_id, place=place, letter_id=letter_id))
        _exact(obj, "letter_id", "key_id", "sealed")
        letter = custody.filter_untrusted_letter({k: obj[k] for k in ("letter_id", "sealed")})
        _require(obj["key_id"] == key_id and letter is not None and letter["letter_id"] == letter_id)
        return letter

    def drop_pieces(self, key_id: str, place: str, letter_ids: list[str]) -> None:
        _require(1 <= len(letter_ids) <= BATCH)
        self._call("strangers/pieces/done", dict(key_id=key_id, place=place, letter_ids=letter_ids))

    def report(self, letter: dict) -> None:
        """A stranger's letter that he shows to avibe.bot. Whatever fails may have arrived; the same letter again is the same report."""
        _, obj = self._call("report", letter)
        _exact(obj, "reported")
        _require(obj["reported"] is True)

    def send_outside(self, key_id: str, call: dict, *, before_write) -> Outcome:
        """One ordinary mail, for Amazon. `Unsent`: a clear no. Everything else that goes wrong after `before_write` may have reached it;
        the same number again is answered from avibe.bot's own note and never sent twice."""
        _, obj = self._call("outside/send", dict(call, key_id=key_id), before_write=before_write)
        _exact(obj, "state", "reason", "message_id")
        return _said(obj, call["letter_id"])

    def outside_outcomes(self, after: int) -> tuple[list[Outcome], int, bool, str | None, bool]:
        """What changed since that number; the last number there is; whether there is more; until when his user is asked; whether larger files may go up to the
        store first. Only who says that it can do that hears of it, and an older avibe.bot says nothing."""
        _, obj = self._call("outside/outcomes", {"after": after})
        lays = isinstance(obj, _Object) and self.takes_files and "lays" in obj and "lays" not in obj.repeated and obj.pop("lays") is True
        _exact(obj, "outcomes", "last", "more", "stopped", "ask_until")
        _require(type(obj["last"]) is int and 0 <= obj["last"] < 2**53 and type(obj["more"]) is bool and isinstance(obj["outcomes"], list) and len(obj["outcomes"]) <= 100)
        found = []
        for item in obj["outcomes"]:
            _exact(item, "letter_id", "state", "reason", "message_id", "change")
            _require(type(item["change"]) is int and after < item["change"] <= obj["last"])
            found.append(_said(item, _uuid(item["letter_id"]), item["change"]))
        until = obj["ask_until"]
        _require(until is None or isinstance(until, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z", until))
        if until:
            try:  # Never longer than it can be: a word that is wrong must not close the way for good.
                until = min(datetime.fromisoformat(until[:19] + "+00:00"), mail._now() + timedelta(days=31)).isoformat()
            except ValueError:
                raise RelayError(Failure.PROTOCOL) from None
        _why(obj["stopped"])  # Each mail hears of a stop itself.
        return found, obj["last"], obj["more"], until, lays

    def ack_strangers(self, key_id: str, rows: list[Stranger]) -> None:
        """A row handed out again in the meantime comes back, and its decision is on record."""
        _require(1 <= len(rows) <= BATCH)
        _, obj = self._call("strangers/ack", dict(key_id=key_id, rows=[dict(id=r.id, lease_token=r.lease_token) for r in rows]))
        _exact(obj, "results")
        _require([r.get("id") for r in _batch(obj, "results")] == [r.id for r in rows])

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
            else:
                item["receipt"] = row.receipt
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

    def notes(self, kept: list[str]) -> list[Note | Returned | Unfetched]:
        _, obj = self._call("notes", {"kept": kept})
        _exact(obj, "notes", "receipts", *(("files",) if isinstance(obj, dict) and "files" in obj else ()))  # Those only for who has said that it takes files.
        notes: list[Note | Returned | Unfetched] = []
        seen = set(kept)
        for item in _batch(obj, "receipts"):
            _exact(item, "id", "letter_id", "receipt")
            row_id = _uuid(item["id"])
            _require(row_id not in seen and isinstance(item["receipt"], str))
            seen.add(row_id)
            notes.append(Returned(row_id, _uuid(item["letter_id"]), item["receipt"]))
        for item in _batch(obj, "notes"):
            _exact(item, "id", "letter_id", "reason")
            row_id = _uuid(item["id"])
            # Collection can include pre-upgrade notes alongside current refusals.
            _require(row_id not in seen and isinstance(item["reason"], str) and item["reason"] in mail.RELAY_NOTES)
            seen.add(row_id)
            notes.append(Note(row_id, _uuid(item["letter_id"]), item["reason"]))
        for item in _batch(obj, "files") if "files" in obj else ():
            _exact(item, "id", "letter_id", "files")
            row_id, ns = _uuid(item["id"]), item["files"]
            _require(row_id not in seen and type(ns) is list and 0 < len(ns) <= 100 and all(type(n) is int and 0 <= n < 100 for n in ns) and len(set(ns)) == len(ns))
            seen.add(row_id)
            notes.append(Unfetched(row_id, _uuid(item["letter_id"]), tuple(ns)))
        return notes
