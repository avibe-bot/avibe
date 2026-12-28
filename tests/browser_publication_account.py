"""Disposable model of the paired account endpoint, with controllable delivery."""

import base64
import hashlib
import json
from copy import deepcopy

from vibe.remote_access import BackendRequestError

BINDING = "1f379dc2-9eb0-4564-8320-dc26d50116f3"
REPLACEMENT = "2f379dc2-9eb0-4564-8320-dc26d50116f3"


def fingerprint(fields):
    raw = hashlib.sha256(json.dumps(fields, separators=(",", ":"), ensure_ascii=False).encode()).digest()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


class Account:
    def __init__(self, binding=BINDING):
        self.binding = binding
        self.row = None
        self.calls = []
        self.lease_writes = []

    def request(self, _config, method, payload=None):
        self.calls.append((method, deepcopy(payload)))
        return self.apply(method, payload)

    def apply(self, method, data):
        if method == "GET":
            return {"registration": deepcopy(self.row)}
        if method == "POST":
            expected = data["expected"]
            before = expected["publication"]
            generation = data["controller_generation"]
            assert generation > before["controller_generation"]
            mark = {"controller_generation": generation, "publish_sequence": 1, "fingerprint": fingerprint([
                "browser-publication-claim-v1", expected["binding_id"], expected["public_key"], expected["key_version"],
                before["controller_generation"], before["publish_sequence"], before["fingerprint"], generation,
                data["claim_id"],
            ])}
            result = {**expected, "publication": mark}
            if self.row not in (expected, result):
                raise BackendRequestError(409, {"error": "publication_observation_changed"})
            self.row = result
            return {"registration": deepcopy(self.row)}
        assert method == "PUT"
        mark = {name: data[name] for name in ("controller_generation", "publish_sequence")}
        mark["fingerprint"] = fingerprint([
            data["public_key"], data["key_version"], data.get("loopback_port"),
            [[x["host"], x["port"]] for x in data["lan_candidates"]] if "lan_candidates" in data else None,
        ])
        result = {"binding_id": self.binding, "public_key": data["public_key"], "key_version": data["key_version"],
                  "publication": mark}
        if self.row:
            assert self.row["public_key"] == data["public_key"]
            before = self.row["publication"]
            old_pair = before["controller_generation"], before["publish_sequence"]
            new_pair = mark["controller_generation"], mark["publish_sequence"]
            if new_pair < old_pair or (new_pair == old_pair and mark != before):
                raise BackendRequestError(409, {"error": "stale_publication"})
            if mark == before:
                return {"binding_id": self.binding, "key_version": data["key_version"]}
        self.row = result
        if "loopback_port" in data or "lan_candidates" in data:
            self.lease_writes.append(deepcopy(data))
        return {"binding_id": self.binding, "key_version": data["key_version"]}
