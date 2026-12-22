"""In-process mail relay at the paired HTTPS socket boundary. No plaintext API."""

import hashlib
import http.client
import io
import json
import os
from collections import Counter
from dataclasses import asdict
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

from core.mail_pins import Peer
from tests.test_mail import NOW
from vibe import mail_custody as custody, remote_access


def uid():
    return str(uuid4())


def key_id(x, a):
    keys = custody.decode_field(x, 32) + custody.decode_field(a, 32)
    return custody.encode_field(hashlib.sha256(b"avibe-mail:key:v1\x00" + keys).digest())


class Pipes:
    """Opaque handles for offline fault injection. Interop tests replace this with verified avault."""

    def __init__(self):
        self.calls = Counter()
        self.letters = {}
        self.locked = False

    def __call__(self, path, operation, request):
        self.calls[operation] += 1
        if self.locked:
            raise custody.MailCustodyError(authorization_required=True)
        if operation == "provision":
            x, a = (custody.encode_field(os.urandom(32)) for _ in range(2))
            return dict(request, seal_key=x, sign_key=a, key_id=key_id(x, a), sealed_slot=custody.encode_field(os.urandom(93)))
        if operation == "attest":
            return {"proof": custody.encode_field(bytes(64))}
        slot = request["slot"]
        if operation == "seal":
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

    def set_debuglevel(self, level):
        assert level == 0

    def connect(self):
        pass

    def request(self, method, path, data, headers):
        _, api, version, instances, caller, mail, action = path.split("/")
        assert (api, version, instances, mail) == ("api", "v1", "instances", "mail")
        assert headers.pop("X-Vibe-Device-Secret") == self.server.devices[caller]
        assert headers.pop("Host") == "backend.test" and headers.pop("Connection") == "close"
        if method == "GET":
            assert not data
        else:
            assert headers.pop("Content-Type") == "application/json"
            assert len(data) <= {"send": 98_304, "ack": 16_384, "refuse": 16_384, "notes": 16_384}.get(action, 2048)
        assert not headers
        if action == "key":
            action = method.lower()
        else:
            assert method == "POST"
        status, body = self.server.dispatch(caller, action, json.loads(data) if data else {})
        raw = body if isinstance(body, bytes) else json.dumps(body, separators=(",", ":")).encode()
        self.data = (f"HTTP/1.1 {status} Test\r\nContent-Type: application/json\r\nRetry-After: 73\r\n"
                     f"Content-Length: {len(raw)}\r\n\r\n").encode() + raw

    def getresponse(self):
        response = http.client.HTTPResponse(SimpleNamespace(makefile=lambda mode: io.BytesIO(self.data)))
        response.begin()
        return response

    def close(self):
        pass


class RelayDouble:
    def __init__(self, monkeypatch):
        self.now = NOW
        self.devices = {}
        self.registered = {}
        self.keys = {}
        self.state = {}
        self.rows = {}
        self.notes = {}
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

    def dispatch(self, name, action, body):
        key = action
        if key == "notes" and body["kept"]:
            key = "kept"
        if key == "lookup" and body.get("instance_id") == name:
            key = "self"
        self.calls[key] += 1
        loss = self.losses.pop(key, None)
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

    def apply(self, name, action, body):
        def record():
            return dict(key_id=self.keys[name].key_id if name in self.keys else None,
                        on=bool(self.registered.get(name)), state=self.state.get(name, "none"))

        if action == "get":
            return 200, record()
        if action in ("put", "delete"):
            if body["state"] != record()["state"]:
                return 409, dict(error="state_changed", **record())
            if action == "put":
                custody.decode_field(body["proof"], 64)
                x, a = body["seal_key"], body["sign_key"]
                peer = Peer(name, name.lower(), x, a, key_id(x, a))
                if self.keys.get(name) == peer and self.live(name):
                    return 200, record()
                self.keys[name] = peer
                self.registered[name] = self.devices[name]
            else:
                self.registered.pop(name, None)
            self.state[name] = uuid4().hex
            return 200, record()
        if action == "lookup":
            for other, peer in self.keys.items():
                if body in ({"label": peer.label}, {"instance_id": other}) and self.live(other):
                    return 200, asdict(peer)
            return 404, {"error": "no_mailbox"}
        if action == "notes":
            assert len(body["kept"]) <= 64
            for key in body["kept"]:
                if key in self.notes and self.notes[key][0] == name:
                    del self.notes[key]
            return 200, {"notes": [item for owner, item in self.notes.values() if owner == name][:64]}
        if not self.live(name) or body["key_id"] != self.keys[name].key_id:
            return 409, {"error": "state_changed"}
        if action == "send":
            to = body["recipient_id"]
            if not self.live(to):
                return 404, {"error": "no_mailbox"}
            if self.keys[to].key_id != body["recipient_key_id"]:
                return 409, {"error": "key_changed"}
            if sum(owner == name for owner, _ in self.notes.values()) >= 500:
                return 409, {"error": "notes_waiting"}
            size = len(body["sealed"]) * 3 // 4
            assert size in (4144, 16432, 65584) and custody.decode_field(body["sealed"], size)
            waiting = [r for r in self.rows.values() if r.to == to]
            for group, cap, mib in ((waiting, 500, 16), ([r for r in waiting if r.sender == name], 100, 4)):
                if len(group) >= cap or sum(r.size for r in group) + size > mib * 1024**2:
                    return 409, {"error": "mailbox_full"}
            key = uid()
            self.rows[key] = SimpleNamespace(sender=name, to=to, lease=self.now, next=self.now, delay=120, size=size,
                row=dict(id=key, letter_id=body["letter_id"], key_id=body["recipient_key_id"], sealed=body["sealed"]))
            return 200, {"accepted": True}
        if action == "pull":
            letters = []
            for row in self.rows.values():
                if row.to != name or row.next > self.now or row.row["key_id"] != body["key_id"]:
                    continue
                item = dict(row.row, lease_token=uid())
                if len(letters) >= 64 or len(json.dumps(letters + [item])) + 38 > 1_572_864:
                    break
                row.row = item
                row.lease = self.now + timedelta(seconds=120)
                row.next = self.now + timedelta(seconds=row.delay)
                row.delay = min(21600, row.delay * 2)
                letters.append(item)
            return 200, dict(letters=letters, poll_after_seconds=30)
        assert action in ("ack", "refuse") and 0 < len(body["rows"]) <= 64
        results = []
        for item in body["rows"]:
            key = item["id"]
            row = self.rows.get(key)
            if row and row.to == name:
                if item["lease_token"] != row.row["lease_token"] or (action == "refuse" and self.now >= row.lease):
                    results.append(dict(id=key, status=409, error="lease_expired"))
                    continue
                del self.rows[key]
                if action == "refuse":
                    self.notes[key] = (row.sender, dict(id=key, letter_id=row.row["letter_id"], reason=item["reason"]))
            results.append(dict(id=key, status=200))
        return (409 if all(r["status"] == 409 for r in results) else 200), {"results": results}
