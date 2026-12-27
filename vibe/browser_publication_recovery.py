"""Settle one proven account publication before advertising current endpoints."""

from __future__ import annotations

import http.client
import json
import re
import secrets
from dataclasses import asdict, replace
from urllib.parse import quote, urlsplit

from core.browser_publication_contract import Attempt, Claim, Registration, observation, registration_binding, sequence
from core.mobile_health_contract import MobileError
from storage.browser_publication import PAIRING_REQUIRED, VERIFICATION_PENDING, Journal
from vibe import browser_channel_custody as custody
from vibe import remote_access

_MAX_REPLY = 4096


def _read_reply(response):
    lengths = response.headers.get_all("Content-Length", [])
    encodings = response.headers.get_all("Transfer-Encoding", [])
    length = None
    if encodings:
        if lengths or len(encodings) != 1 or encodings[0].strip().lower() != "chunked" or not response.chunked:
            raise ValueError("Invalid browser publication transfer encoding")
    elif lengths:
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0].strip()):
            raise ValueError("Invalid browser publication content length")
        length = int(lengths[0])
        if length > _MAX_REPLY:
            raise ValueError("Browser publication reply exceeds its size limit")
    else:
        raise ValueError("Missing browser publication response framing")
    raw = response.read(_MAX_REPLY + 1)
    if len(raw) > _MAX_REPLY or (length is not None and len(raw) != length):
        raise ValueError("Incomplete or oversized browser publication reply")
    return custody.parse_document(raw)


def request(config, method, payload=None):
    """Use the verified paired-device transport, with exact, bounded response framing."""
    creds = config.remote_access.vibe_cloud.runtime_credentials()
    if not creds:
        raise ValueError("Missing browser device credentials")
    base, instance, secret = creds
    target, _ = remote_access._normalize_pairing_backend_url(base)
    if target is None or instance in {".", ".."}:
        raise ValueError("Invalid browser account issuer")
    proxy = remote_access._validated_backend_proxy_url(target.base_url)
    if target.requires_proxy and not proxy:
        raise ValueError("Browser account issuer unavailable")
    path = urlsplit(target.base_url).path.rstrip("/") + "/api/v1/instances/" + quote(instance, safe="") + "/browser-channel-key"
    headers = {"Host": target.host_header, "Accept": "application/json", "Cache-Control": "no-cache, no-store",
               "X-Vibe-Device-Secret": secret}
    body = None
    if payload is not None:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        headers["Content-Type"] = "application/json"
    for connection in remote_access._validated_backend_connections(target, 5, proxy):
        try:
            try:
                connection.connect()
            except (OSError, http.client.HTTPException):
                continue
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            if response.status not in (200, 409):
                break
            if (response.getheader("Content-Type") or "").split(";", 1)[0].strip().lower() != "application/json":
                break
            if (response.getheader("Age") or "0").strip() != "0":
                break
            data = _read_reply(response)
            if response.status == 409 and isinstance(data, dict) and data.keys() == {"error"}:
                raise remote_access.BackendRequestError(409, data)
            if response.status == 200:
                return data
            break
        finally:
            connection.close()
    raise ValueError("Browser publication could not be verified")


def verify(journal: Journal, *, key, version, endpoints, next_sequence, send, commit, reissue=False) -> Registration:
    """Use only durable local evidence to classify an authenticated observation."""
    def pending():
        raise MobileError(VERIFICATION_PENDING, 503)

    def write(**changes):
        nonlocal journal
        updated = replace(journal, **changes)
        commit(journal, updated)
        journal = updated

    def conflict():
        write(conflict=True)
        raise MobileError(PAIRING_REQUIRED, 503)

    def acknowledge(value, *, clear_put, clear_claim):
        # A write may fail after rename. Always strictly sync the exact ack
        # before a separate replacement can forget the intent that proves it.
        write(ack=value)
        if clear_put or clear_claim:
            write(put=None if clear_put else journal.put, claim=None if clear_claim else journal.claim)

    def matches(value, attempt):
        return (value is not None and attempt is not None and value.binding_id != journal.replaced_binding
                and attempt.matches(value))

    def put_attempt(intent, payload):
        # A visible rename is not evidence that an earlier directory sync
        # succeeded. Reconfirm even when resending an existing frozen intent.
        write(put=intent)
        try:
            reply = send("PUT", payload)
            if not isinstance(reply, dict) or reply.keys() != {"binding_id", "key_version"}:
                pending()
            returned = Registration(registration_binding(reply["binding_id"]), intent.public_key,
                                    sequence(reply["key_version"]), intent.publication)
        except remote_access.BackendRequestError:
            pending()  # Only a readback can prove which write won.
        if not matches(returned, intent):
            pending()
        acknowledge(returned, clear_put=True, clear_claim=False)
        return returned

    def claim_attempt(claim):
        write(claim=claim)
        try:
            returned = observation(send("POST", asdict(claim)))
        except remote_access.BackendRequestError as error:
            if error.payload == {"error": "publication_observation_changed"}:
                return  # Re-read a bounded number of times; never adopt new proof.
            pending()
        if returned != claim.result():
            pending()
        acknowledge(returned, clear_put=journal.put is not None, clear_claim=True)

    def endpoint_payload(sequence_number):
        return {"public_key": key, "key_version": version, "controller_generation": number,
                "publish_sequence": sequence_number, **endpoints}

    def still_current_endpoint(value, attempt):
        return (attempt is not None and attempt.binding_id is not None
                and value.publication.controller_generation == number
                and attempt == Attempt.from_put(value.binding_id, endpoint_payload(value.publication.publish_sequence)))

    for evidence in (journal.ack, journal.put):
        if evidence is not None and (evidence.public_key, evidence.key_version) != (key, version):
            raise MobileError(PAIRING_REQUIRED, 503)  # Local custody loss cannot be repaired from GET.

    # A bounded loop can settle a predecessor, reserve and claim a new
    # generation, and read again after a race. Repeated ambiguity stays pending.
    for step in range(6):
        ack = journal.ack
        put = journal.put
        claim = journal.claim
        number = journal.high
        if (ack is not None and ack.publication.controller_generation == number and put is None and claim is None):
            if not endpoints:
                # Only a cached acknowledgment needs a fresh proof. Later
                # iterations already observed or confirmed this registration.
                if reissue and step == 0:
                    try:
                        if observation(send("GET", None)) != ack:
                            conflict()
                    except remote_access.BackendRequestError:
                        pending()
                return ack
            payload = endpoint_payload(max(next_sequence, ack.publication.publish_sequence + 1))
            return put_attempt(Attempt.from_put(ack.binding_id, payload), payload)

        try:
            current = observation(send("GET", None))
        except remote_access.BackendRequestError:
            pending()
        if ack is not None and (matches(ack, put) or (claim is not None and ack == claim.result())):
            # A previous process confirmed the winner and stopped before clearing
            # its intents. Older observations cannot undo that durable decision.
            if current != ack:
                conflict()
            settled_endpoint = matches(ack, put) and still_current_endpoint(ack, put)
            acknowledge(ack, clear_put=put is not None, clear_claim=claim is not None)
            if settled_endpoint:
                return ack
            continue
        if ack is None and current is None:
            if put is None:
                payload = {"public_key": key, "key_version": version,
                           "controller_generation": number, "publish_sequence": 1}
                put = Attempt.from_put(None, payload)
            put_attempt(put, put.first_payload())
            continue
        if claim is not None:
            if current == claim.result():
                acknowledge(current, clear_put=put is not None, clear_claim=True)
                continue
            if current == claim.expected:
                claim_attempt(claim)
                continue
            if not matches(current, put):
                conflict()
            # Only the exact known Y can now make an outstanding K(X) impossible.
            acknowledge(current, clear_put=True, clear_claim=True)
            continue
        if matches(current, put):
            settled_endpoint = still_current_endpoint(current, put)
            acknowledge(current, clear_put=True, clear_claim=False)
            if settled_endpoint:
                return current
            continue
        if current is None or current != ack:
            conflict()
        if current.publication.controller_generation == number:
            payload = endpoint_payload(put.publication.publish_sequence)
            if put == Attempt.from_put(current.binding_id, payload):
                return put_attempt(put, payload)
            # The same elected Controller owns the journal, but its endpoints
            # changed. Keep the unknown PUT and fence it with a fresh publication
            # generation. IPC admission and its SQLite incarnation do not change.
            number = sequence(number + 1)
            write(high=number)
        fresh = Claim(current, number, secrets.token_urlsafe(32))
        claim_attempt(fresh)
    pending()
