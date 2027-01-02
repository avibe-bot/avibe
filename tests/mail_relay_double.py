"""In-process mail relay at the paired HTTPS socket boundary. No plaintext API."""

import base64
import asyncio
import hashlib
import http.client
import io
import json
import math
import os
import re
import threading
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519

from core import mail_html
from core.mail_pins import Peer
from tests.test_mail import NOW
from vibe import mail_custody as custody, remote_access


def uid():
    return str(uuid4())


def key_id(x, a):
    keys = custody.decode_field(x, 32) + custody.decode_field(a, 32)
    return custody.encode_field(hashlib.sha256(b"avibe-mail:key:v1\x00" + keys).digest())


def proof_input(name, x, a):
    return (b"avibe-mail:register:v1\0" + len(name).to_bytes(4, "big") + name.encode("ascii")
            + custody.decode_field(x, 32) + custody.decode_field(a, 32))


def check_keys(x, a):
    raw = custody.decode_field(x, 32)
    if x == a or int.from_bytes(raw, "little") >= 2**255 - 19:
        raise ValueError
    x25519.X25519PrivateKey.from_private_bytes(b"\x08" * 32).exchange(x25519.X25519PublicKey.from_public_bytes(raw))
    return ed25519.Ed25519PublicKey.from_public_bytes(custody.decode_field(a, 32))


class Pipes:
    """Opaque handles for offline fault injection. Interop tests replace this with verified avault."""

    def __init__(self):
        self.calls = Counter()
        self.letters = {}
        self.locked = False
        self.signers = {}

    def __call__(self, path, operation, request):
        self.calls[operation] += 1
        if self.locked:
            raise custody.MailCustodyError(authorization_required=True)
        if operation == "provision":
            signer = ed25519.Ed25519PrivateKey.generate()
            a = custody.encode_field(signer.public_key().public_bytes_raw())
            x = custody.encode_field(x25519.X25519PrivateKey.generate().public_key().public_bytes_raw())
            self.signers[a] = signer
            return dict(request, seal_key=x, sign_key=a, key_id=key_id(x, a), sealed_slot=custody.encode_field(os.urandom(93)))
        slot = request["slot"]
        if operation == "attest":
            a = slot["sign_key"]
            signed = self.signers[a].sign(proof_input(slot["instance_id"], slot["seal_key"], a))
            return {"proof": custody.encode_field(signed)}
        if operation == "seal":
            try:
                check_keys(request["recipient"]["seal_key"], request["recipient"]["sign_key"])
            except ValueError:
                raise custody.MailCustodyError() from None
            sealed = custody.encode_field(os.urandom(4144))
            self.letters[sealed] = (request["recipient"]["key_id"], request["letter_id"], dict(
                status="opened", kind=1, sender_id=slot["instance_id"], sender_seal_key=slot["seal_key"],
                sender_sign_key=slot["sign_key"], sender_key_id=slot["key_id"], content=request["content"]))
            return {"sealed": sealed}
        assert operation == "open"
        letter = request["letter"]
        if letter and letter["sealed"] in self.letters:
            key, letter_id, result = self.letters[letter["sealed"]]
            if key == slot["key_id"] and letter_id == letter["letter_id"]:
                return result
        return {"status": "rejected"}


class Connection:
    def __init__(self, server):
        self.server = server
        self.sock = self
        self.interrupted = threading.Event()

    def shutdown(self, how):
        self.interrupted.set()

    def set_debuglevel(self, level):
        assert level == 0

    def connect(self):
        pass

    def request(self, method, path, data, headers):
        if path.startswith("/api/v1/mail/list?from="):  # Public: whoever asks says nothing about himself.
            assert method == "GET" and not data and headers == {"Host": "backend.test", "Connection": "close"}
            return self._answer(*self.server.key_list(int(path.partition("=")[2])))
        _, api, version, instances, caller, mail, action = path.split("/", 6)
        assert (api, version, instances, mail) == ("api", "v1", "instances", "mail")
        assert headers.pop("X-Avibe-Mail-Client") == "3"
        self.server.word = headers.pop("X-Avibe-Mail-Can", None)
        assert headers.pop("X-Vibe-Device-Secret") == self.server.devices[caller]
        assert headers.pop("Host") == "backend.test" and headers.pop("Connection") == "close"
        if method == "GET":
            assert not data
        else:
            assert headers.pop("Content-Type") == "application/json"
            assert len(data) <= {"friends": 1_572_864, "send": 98_304, "ack": 16_384,
                                 "refuse": 16_384, "notes": 16_384, "outside/send": 4_350_000, "report": 4_350_000, "files/begin": 4096}.get(action.removeprefix("strangers/"), 2048)
        assert not headers
        if action == "key":
            action = method.lower()
        elif action == "friends":
            assert method == "PUT"
        elif action == "own":
            assert method == "GET"
        else:
            assert method == "POST"
        self._answer(*self.server.dispatch(caller, action, json.loads(data) if data else {}))

    def _answer(self, status, body):
        raw = body if isinstance(body, bytes) else json.dumps(body, separators=(",", ":")).encode()
        retry = "" if self.server.retry is None else f"Retry-After: {self.server.retry}\r\n"
        if self.server.chunked:
            framing = "Transfer-Encoding: chunked"
            raw = f"{len(raw):x}\r\n".encode() + raw + b"\r\n0\r\n\r\n"
        else:
            framing = f"Content-Length: {len(raw)}"
        self.data = (f"HTTP/1.1 {status} Test\r\nContent-Type: application/json\r\n{retry}{framing}\r\n\r\n").encode() + raw

    def getresponse(self):
        if self.server.stall and self.interrupted.wait(2):
            self.server.interrupted = True
            raise TimeoutError
        response = http.client.HTTPResponse(SimpleNamespace(makefile=lambda mode: io.BytesIO(self.data)))
        response.begin()
        return response

    def close(self):
        pass


class RelayDouble:
    pull_cap = 64
    listed = list_key = None
    poll_after_seconds = 30
    takes_html = True

    def __init__(self, monkeypatch):
        self.now = NOW
        self.devices = {}
        self.accounts = {}
        self.retired = {}
        self.barred = {}
        self.buckets = {}
        self.note_expiry = {}
        self.retry = 73
        self.chunked = self.stall = self.interrupted = False
        self.global_bytes = 0
        self.registered = {}
        self.keys = {}
        self.state = {}
        self.marks = {}
        self.friends_state = {}
        self.rows = {}
        self.notes = {}
        self.receipts = {}
        self.strangers = {}
        self.reports = {}  # What somebody showed to avibe.bot, by its place. None: nothing can be reported.
        self.lays = False  # Whether the files of an ordinary mail may go up to the store first.
        self.files = self.word = None  # `tests/mail_files_double.py`, and what the caller says that it can do.
        self.pieces = {}  # Of large files, by their place: (whose, place, letter_id).
        self.taking = set()
        self.older = False  # A build that knows nothing of strangers.
        self.deleted = set()
        self.owned = None  # Whose they are: {Avibe: person}. None: a build that cannot say which are his.
        self.outside = None  # Or what it says of ordinary mail: open, closed, taken.
        self.outgoing = None  # Ordinary mail that went out: {letter_id: [whose, call, state, reason, number, change]}. None: not for them.
        self.amazon = []  # What was handed over. Each once.
        self.unsealed, self.scale = {}, 1  # The files of a mail that went up first: {letter_id: [bytes]}. Scale: for a test with small pieces.
        self.said = []  # Its next answers instead of taking it: (status, body), or a state.
        self.early = []  # Its next answers before it looks whether it knows the mail.
        self.changes = 0
        self.ask_until = None
        self.calls = Counter()
        self.losses = {}
        self.override = {}
        self.after = {}
        target = SimpleNamespace(base_url="https://backend.test", requires_proxy=False, host_header="backend.test")
        monkeypatch.setattr(remote_access, "_normalize_pairing_backend_url", lambda origin: (target, None))
        monkeypatch.setattr(remote_access, "_validated_backend_proxy_url", lambda origin: None)
        monkeypatch.setattr(remote_access, "_validated_backend_connections", lambda *args: [Connection(self)])

    def advance(self, seconds=130):
        self.now += timedelta(seconds=seconds)

    def live(self, name):
        return bool(self.registered.get(name)) and self.devices[name] == self.registered[name]

    def key_list(self, start):
        """`listed`: lines and signed heads, as `page` of them each time. None: an avibe.bot without the list."""
        self.calls["list"] += 1
        if "list" in self.override:
            return self.override["list"]
        if self.listed is None:
            return 404, {"error": "not_found"}
        lines, heads, page = self.listed
        if start > len(lines):
            return 409, {"error": "head_conflict"}
        text = custody.encode_field
        end = start + page
        return 200, dict(lines=[text(raw) for raw in lines[start:end]], more=len(lines) > end, heads=[
            dict(n=each.head.n, head=text(each.head.value), time=each.head.time, key=each.key, sig=text(each.sig)) for each in heads if each.head.n <= end or each is heads[-1]])

    def dispatch(self, name, action, body):
        key = action
        if key == "notes" and body["kept"]:
            key = "kept"
        if key == "lookup" and body.get("instance_id") == name:
            key = "self"
        if key != "own" or self.owned is not None:
            self.calls[key] += 1
        loss = self.losses.pop(key, None)
        if isinstance(loss, list):  # One for each call, None for one that goes through.
            loss, rest = loss[0], loss[1:]
            if rest:
                self.losses[key] = rest
        if loss == "silent":  # avibe.bot answers, and has not heard yet what the test knows.
            return 200, dict(outcomes=[], last=body["after"], more=False, stopped=None, ask_until=self.ask_until)
        if loss == "before":
            raise OSError
        if key in self.override:
            return self.override[key]
        result = self.apply(name, action, body)
        if key in self.after:
            self.after.pop(key)()
        if loss == "after":
            raise OSError
        return result

    def charge(self, name, action):
        bucket = "key" if action in ("put", "get", "delete") else action
        limits = {"key": ((12, 12 / 60), (24, 24 / 60)), "lookup": ((30, 1), (120, 4)),
                  "send": ((60, 120 / 3600), (1000, 1000 / 86400)), "replace": ((3, 1 / 86400),)}
        account = self.accounts.get(name, name)
        scopes = ((account, name), (account,))
        changes = {}
        limits["friends"] = limits["key"]
        limits["strangers/piece"] = ((60, 1), (300, 5))
        limits["files/put"] = ((60, 1), (240, 4))
        for scope, (cap, rate) in zip(scopes, limits.get(bucket, ((12, .1), (300, 5)))):
            key = (bucket, scope)
            when, remaining = self.buckets.get(key, (self.now, cap))
            remaining = min(cap, remaining + max(0, (self.now - when).total_seconds()) * rate)
            if remaining < 1:
                self.retry = math.ceil((1 - remaining) / rate)
                return False
            changes[key] = (self.now, remaining - 1)
        self.buckets.update(changes)
        return True

    def note(self, key, reason):
        row = self.rows.pop(key)
        self.notes[key] = row.sender, dict(id=key, letter_id=row.row["letter_id"], reason=reason)
        self.note_expiry[key] = self.now + timedelta(days=7)

    def retire(self, name, *, transfer=False):
        self.registered.pop(name, None)
        if previous := self.keys.pop(name, None):
            self.retired.setdefault(name, set()).update(previous.keys()[:2])
            for key, row in list(self.rows.items()):
                if row.to == name:
                    self.note(key, "key_replaced")
            self.strangers = {key: row for key, row in self.strangers.items() if name not in (row.to, row.sender)}
        if transfer:
            self.barred[name] = self.devices[name]
            self.state[name] = uuid4().hex

    def delete(self, name):
        """Its entry at avibe.bot. What waits for it goes with it, and nobody is told."""
        self.keys.pop(name, None), self.registered.pop(name, None)
        self.rows = {key: row for key, row in self.rows.items() if row.to != name}
        self.deleted.add(name)

    def visible(self, name):
        for key, (owner, item) in list(self.notes.items()):
            if key in self.note_expiry and self.note_expiry[key] <= self.now:
                del self.notes[key]
            elif owner == name:
                yield item
        for key, row in self.rows.items():
            if row.sender == name and row.expires <= self.now < row.expires + timedelta(days=7):
                yield dict(id=key, letter_id=row.row["letter_id"], reason="expired")

    def mail(self, to, sealed, letter_id):
        """What the gateway leaves for one Avibe."""
        key = uid()
        self.strangers[key] = SimpleNamespace(to=to, sender=None, lease=self.now, expires=self.now + timedelta(days=7),
            row=dict(id=key, letter_id=letter_id, key_id=self.keys[to].key_id, sealed=sealed, outside=True))
        return key

    def becomes(self, letter_id, state, reason=None, number=True):
        """Amazon's word about a mail."""
        self.changes += 1
        row = self.outgoing[letter_id]
        row[2:4], row[5] = [state, reason], self.changes
        if number:
            row[4] = f"<{len(self.outgoing):04}-{letter_id[:8]}@ap-southeast-1.amazonses.com>"

    def ordinary(self, name, action, body):
        """Rules of avibe-backend's lib/mail/outgoing. Its row comes before every limit, and before Amazon."""
        if self.outgoing is None:
            return 404, {"error": "not_found"}
        if action == "outcomes":
            assert body.keys() == {"after"}
            rows = sorted((row for row in self.outgoing.values() if row[0] == name and row[5] > body["after"]), key=lambda row: row[5])[:100]
            return 200, dict(outcomes=[dict(letter_id=row[1]["letter_id"], state=row[2], reason=row[3], message_id=row[4], change=row[5]) for row in rows],
                             last=self.changes, more=len(rows) == 100, stopped=None, ask_until=self.ask_until, **(dict(lays=True) if self.lays and self.word == "files" else {}))
        assert body.keys() - {"html"} == {"letter_id", "key_id", "name", "label", "display", "to", "subject", "text", "files", "in_reply_to", "references"}
        if self.early:
            return self.early.pop(0)
        laid = bool(body["files"]) and "sha256" in body["files"][0]
        assert all(file.keys() == ({"name", "type", "size", "sha256"} if laid else {"name", "type", "data"}) for file in body["files"])
        assert not laid or self.lays and 3_000_000 < sum(file["size"] for file in body["files"]) * self.scale <= 25_000_000
        if laid and body["letter_id"] not in self.outgoing:
            if (found := self.files.opened(name, body["letter_id"], body["files"])) is None:
                return 409, {"error": "files_missing"}
            self.unsealed[body["letter_id"]] = found
        shown = self.unsealed.get(body["letter_id"]) if laid else [base64.b64decode(file["data"]) for file in body["files"]]
        if "html" in body and (not self.takes_html or not mail_html.check(body["html"], [mail_html.Shown(file["name"], mail_html.picture(data[:12]) is not None) for file, data in zip(body["files"], shown)])):
            return 400, {"error": "invalid_request"}  # The whole call, before a row is written. An avibe.bot from before 12-30 takes none.
        if body["key_id"] != self.keys[name].key_id or not self.live(name):
            return 409, {"error": "state_changed"}
        if row := self.outgoing.get(body["letter_id"]):
            return (200, dict(state=row[2], reason=row[3], message_id=row[4])) if row[1] == body else (409, {"error": "different_letter"})
        said = self.said.pop(0) if self.said else "sent"
        if not isinstance(said, str):
            return said
        self.outgoing[body["letter_id"]] = [name, body, "sending", None, None, 0]
        self.amazon.append(body)
        self.becomes(body["letter_id"], said, number=said not in ("sending", "uncertain", "refused"))
        row = self.outgoing[body["letter_id"]]
        return 200, dict(state=row[2], reason=row[3], message_id=row[4])

    def stranger(self, name, action, body):
        """Rules of avibe-backend's lib/mail/strangers.ts. The row never names who wrote it."""
        if self.older:
            return 404, {"error": "not_found"}
        if action == "lookup":
            return self.apply_lookup(body)
        if name not in self.keys or body["key_id"] != self.keys[name].key_id or (action != "ack" and not self.live(name)):
            return 409, {"error": "state_changed"}
        if action == "piece":
            assert body.keys() == {"key_id", "place", "letter_id"}
            sealed = self.pieces.get((name, body["place"], body["letter_id"]))
            return (200, dict(letter_id=body["letter_id"], key_id=body["key_id"], sealed=sealed)) if sealed else (404, {"error": "gone"})
        if action == "pieces/done":
            assert body.keys() == {"key_id", "place", "letter_ids"} and 0 < len(body["letter_ids"]) <= 64
            for letter_id in body["letter_ids"]:
                self.pieces.pop((name, body["place"], letter_id), None)
            return 200, {"done": True}
        if action == "send":
            assert body.keys() == {"key_id", "recipient_id", "recipient_key_id", "letter_id", "sealed"}
            to = body["recipient_id"]
            if not self.live(to) or to not in self.taking:
                return 404, {"error": "no_mailbox"}
            if self.keys[to].key_id != body["recipient_key_id"]:
                return 409, {"error": "key_changed"}
            if any((r.to, r.row["letter_id"]) == (to, body["letter_id"]) for r in self.strangers.values()):
                return 200, {"accepted": True}
            if sum(r.to == to for r in self.strangers.values()) >= 100:
                return 409, {"error": "mailbox_full"}
            key = uid()
            self.strangers[key] = SimpleNamespace(to=to, sender=name, lease=self.now, expires=self.now + timedelta(days=14),
                row=dict(id=key, letter_id=body["letter_id"], key_id=body["recipient_key_id"], sealed=body["sealed"]))
            return 200, {"accepted": True}
        if action == "pull":
            assert {"key_id"} <= body.keys() <= {"key_id", "outside"}
            if "outside" in body and self.outside is None:
                return 400, {"error": "invalid_request"}  # A build that knows no ordinary mail.
            word = (self.outside if body["outside"] else "closed") if "outside" in body else None
            self.taking.add(name)
            letters = []
            for row in self.strangers.values():
                if row.row.get("outside") and word != "open":
                    continue
                if row.to == name and row.row["key_id"] == body["key_id"] and row.lease <= self.now < row.expires:
                    row.row = dict(row.row, lease_token=uid())
                    row.lease = self.now + timedelta(seconds=120)
                    letters.append(row.row)
            return 200, dict(letters=self._beside(name, letters[:64]), poll_after_seconds=300, **({"outside": word} if word else {}))
        assert action == "ack" and 0 < len(body["rows"]) <= 64
        results = []
        for item in body["rows"]:
            assert item.keys() == {"id", "lease_token"}
            row = self.strangers.get(item["id"])
            if row and row.to == name and row.row.get("lease_token") != item["lease_token"]:
                results.append(dict(id=item["id"], status=409, error="lease_expired"))
                continue
            if row and row.to == name:
                del self.strangers[item["id"]]
            results.append(dict(id=item["id"], status=200))
        return (409 if all(r["status"] == 409 for r in results) else 200), {"results": results}

    def _beside(self, name, letters):
        return [self.files.beside(name, letter) for letter in letters] if self.files else letters

    def apply_lookup(self, body):
        for other, peer in self.keys.items():
            if body in ({"label": peer.label}, {"instance_id": other}) and self.live(other):
                return 200, asdict(peer) | ({"can": ["files"]} if self.word == "files" and self.files and self.files.takes(other) else {})
        return 404, {"error": "no_mailbox"}

    def apply(self, name, action, body):
        if self.barred.get(name) == self.devices[name]:
            return 409, {"error": "rebind_required"}
        if not self.charge(name, action):
            return 429, {"error": "rate_limited"}

        def record():
            listed = {} if self.list_key is None or action != "get" else dict(list_key=custody.encode_field(self.list_key))
            return dict(**listed, key_id=self.keys[name].key_id if name in self.keys else None,
                        on=bool(self.registered.get(name)), state=self.state.get(name, "none"))

        if action == "get":
            return 200, record()
        if action.startswith("files/"):
            return self.files.call(name, action.partition("/")[2], dict(body)) if self.files else (404, {"error": "not_found"})
        if action in ("send", "strangers/send") and self.files and body.get("recipient_id") in self.keys:
            if refused := self.files.sends(name, body):
                return refused
        if action.startswith("strangers/"):
            return self.stranger(name, action.partition("/")[2], body)
        if action.startswith("outside/"):
            return self.ordinary(name, action.partition("/")[2], body)
        if action in ("put", "delete"):
            if action == "put":
                x, a = body["seal_key"], body["sign_key"]
                try:
                    check_keys(x, a).verify(custody.decode_field(body["proof"], 64), proof_input(name, x, a))
                except (ValueError, InvalidSignature):
                    return 400, {"error": "invalid_request"}
                old = self.keys.get(name)
                peer = Peer(name, old.label if old else name.lower(), x, a, key_id(x, a))
                if old == peer and self.live(name):
                    return 200, record()
            if body["state"] != record()["state"]:
                return 409, dict(error="state_changed", **record())
            if action == "put":
                if {x, a} & self.retired.get(name, set()):
                    return 409, {"error": "new_key_required"}
                if old and old != peer:
                    if {x, a}.intersection(old.keys()[:2]):
                        return 409, {"error": "new_key_required"}
                    if not self.charge(name, "replace"):
                        return 429, {"error": "rate_limited"}
                    self.retire(name)
                self.keys[name] = peer
                self.registered[name] = self.devices[name]
            else:
                self.registered.pop(name, None)
            self.state[name] = uuid4().hex
            return 200, record()
        if action == "friends":
            assert self.live(name)
            state = self.friends_state.get(name, "none")
            if body["state"] != state:
                return 409, dict(error="state_changed", state=state)
            current = self.marks.get(name, set())

            def marks(field):
                values = {(row["instance_id"], row["key_id"]) for row in body[field]}
                assert len(values) == len(body[field]) <= 5000 and all(i != name for i, _ in values)
                return values

            if "all" in body:
                assert set(body) == {"state", "all"}
                wanted = marks("all")
                return 200, dict(state=state, unknown=[dict(instance_id=i, key_id=k) for i, k in wanted - current],
                                 unsent=[dict(instance_id=i, key_id=k) for i, k in current - wanted])
            assert set(body) == {"state", "add", "remove"}
            add, remove = marks("add"), marks("remove")
            assert not (add & remove)
            updated = (current - remove) | add
            gone = {i for i, _ in current} - {i for i, _ in updated}
            for key, row in list(self.rows.items()):
                if (row.to == name and row.sender in gone) or (row.sender == name and row.to in gone):
                    del self.rows[key]
            self.marks[name] = updated
            self.friends_state[name] = uuid4().hex
            return 200, dict(state=self.friends_state[name])
        if action == "own":  # Rules of avibe-backend's lib/mail/own.ts.
            if self.owned is None:
                return 404, {"error": "not_found"}
            return 200, {"avibes": sorted(other for other in self.keys if other != name and self.live(other) and self.owned.get(other) == self.owned[name])}
        if action == "gone":  # Rules of avibe-backend's lib/mail/gone.ts.
            assert body.keys() == {"avibes"} and 0 < len(body["avibes"]) <= 64
            return 200, {"gone": sorted(set(body["avibes"]) & self.deleted)}
        if action == "lookup":
            return self.apply_lookup(body)
        if action == "report":  # Rules of avibe-backend's lib/mail/report.ts.
            if self.reports is None:
                return 503, {"error": "unavailable"}
            assert body.keys() == {"letter_id", "received_at", "from", "subject", "text"} and re.fullmatch("[0-7][0-9A-HJKMNP-TV-Z]{25}", body["letter_id"])
            assert body["from"].keys() in ({"instance_id", "name"}, {"address"}) and datetime.fromisoformat(body["received_at"]).tzinfo
            self.reports.setdefault((name, body["from"].get("instance_id", "mail"), body["letter_id"]), body)
            return 200, {"reported": True}
        if action == "notes":
            assert len(body["kept"]) <= 192
            for key in body["kept"]:
                if key in self.receipts and self.receipts[key][0] == name:
                    del self.receipts[key]
                if key in self.notes and self.notes[key][0] == name:
                    del self.notes[key]
                if key in self.rows and self.rows[key].sender == name and self.rows[key].expires <= self.now:
                    del self.rows[key]
            receipts = [item for owner, item, expires in self.receipts.values() if owner == name and expires > self.now]
            files = {"files": self.files.unfetched(name, body["kept"])} if self.files and self.word == "files" else {}
            return 200, {"notes": list(self.visible(name))[:64], "receipts": receipts[:64], **files}
        if (name not in self.keys or body["key_id"] != self.keys[name].key_id
                or (action in ("send", "pull") and not self.live(name))):
            return 409, {"error": "state_changed"}
        if action == "send":
            to = body["recipient_id"]
            request = body.get("request", False)
            assert "request" not in body or request is True
            if not self.live(to) or (not request and (name, body["key_id"]) not in self.marks.get(to, set())):
                return 404, {"error": "no_mailbox"}
            if self.keys[to].key_id != body["recipient_key_id"]:
                return 409, {"error": "key_changed"}
            if len(list(self.visible(name))) >= 500:
                return 409, {"error": "notes_waiting"}
            size = len(body["sealed"]) * 3 // 4
            assert size in (4144, 16432, 65584) and custody.decode_field(body["sealed"], size)
            if self.global_bytes + sum(r.size for r in self.rows.values()) + size > 1024**3:
                return 503, {"error": "unavailable"}
            account = self.accounts.get(name, name)
            waiting = [r for r in self.rows.values() if r.to == to and r.expires > self.now]
            mine = [r for r in self.rows.values() if r.account == account and r.expires > self.now]
            if len(mine) >= 1000 or sum(r.size for r in mine) + size > 16 * 1024**2:
                self.retry = 3600
                return 429, {"error": "rate_limited"}
            for group, cap, mib in ((waiting, 500, 16), ([r for r in waiting if r.account == account], 100, 4)):
                if len(group) >= cap or sum(r.size for r in group) + size > mib * 1024**2:
                    return 409, {"error": "mailbox_full"}
            if request:
                assert size == 4144
                if any(r.sender == name and r.row["request"] for r in waiting):
                    return 200, {"accepted": True}
            key = uid()
            source = (dict(same_owner=account == self.accounts.get(to, to)) if request else
                      dict(sender=dict(instance_id=name, key_id=body["key_id"])))
            self.rows[key] = SimpleNamespace(sender=name, to=to, lease=self.now, next=self.now, delay=120, size=size,
                account=account, expires=self.now + timedelta(days=14),
                row=dict(id=key, letter_id=body["letter_id"], key_id=body["recipient_key_id"], sealed=body["sealed"],
                         request=request, **source))
            return 200, {"accepted": True}
        if action == "pull":
            state = self.friends_state.get(name, "none")
            if body["friends_state"] != state:
                return 409, dict(error="friends_changed", friends_state=state)
            letters = []
            for row in self.rows.values():
                left = (row.expires - self.now).total_seconds()
                if (row.to != name or row.row["key_id"] != body["key_id"] or row.lease > self.now
                        or left <= 120 or (row.next > self.now and left > 600)):
                    continue
                item = dict(row.row, lease_token=uid())
                if len(letters) >= self.pull_cap or len(json.dumps(letters + [item])) + 38 > 1_572_864:
                    break
                row.row = item
                row.lease = self.now + timedelta(seconds=120)
                row.next = self.now + timedelta(seconds=row.delay)
                row.delay = min(21600, row.delay * 2)
                letters.append(item)
            return 200, dict(letters=self._beside(name, letters), friends_state=state, poll_after_seconds=self.poll_after_seconds)
        assert action in ("ack", "refuse") and 0 < len(body["rows"]) <= 64
        results = []
        for item in body["rows"]:
            assert item.keys() == {"id", "lease_token", "reason" if action == "refuse" else "receipt"}
            key = item["id"]
            row = self.rows.get(key)
            if row and row.to == name:
                if (item["lease_token"] != row.row.get("lease_token") or self.now >= row.expires
                        or (action == "refuse" and self.now >= row.lease)):
                    results.append(dict(id=key, status=409, error="lease_expired"))
                    continue
                if action == "refuse":
                    self.note(key, item["reason"])
                else:
                    if item["receipt"] is not None:
                        custody.decode_field(item["receipt"], 32)
                        receipt = dict(id=key, letter_id=row.row["letter_id"], receipt=item["receipt"])
                        self.receipts[key] = row.sender, receipt, self.now + timedelta(days=21)
                    del self.rows[key]
            results.append(dict(id=key, status=200))
        return (409 if all(r["status"] == 409 for r in results) else 200), {"results": results}


async def run_sync(operation):
    """As narrow as `RuntimeWorkSupervisor.run_sync`: one call, and nothing with it. A wider stand-in hid that no card was ever noted as shown."""
    return await asyncio.to_thread(operation)


def stopped(engine, *keys) -> None:
    """The rows that stop letters on this computer: ``letters.preview``, ``letters.strangers``, ``letters.outside``. Exactly these, no others."""
    from storage.models import state_meta

    names = ("letters.preview", "letters.strangers", "letters.outside")
    assert set(keys) <= set(names)
    with engine.begin() as conn:
        conn.execute(state_meta.delete().where(state_meta.c.key.in_(names)))
        for key in keys:
            conn.execute(state_meta.insert().values(key=key, value_json="false", updated_at="t"))
