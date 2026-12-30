"""Settle one proven account publication before advertising current endpoints."""

from __future__ import annotations

import secrets
from dataclasses import asdict, replace

from core.browser_publication_contract import Attempt, Claim, Registration, observation, registration_binding, sequence
from core.mobile_health_contract import MobileError
from storage.browser_publication import PAIRING_REQUIRED, VERIFICATION_PENDING, Journal
from vibe import browser_account_transport
from vibe import remote_access


def request(config, method, payload=None):
    """Use the verified paired-device transport, with exact, bounded response framing."""
    response = browser_account_transport.request(
        config,
        method,
        "browser-channel-key",
        payload,
        timeout=5.0,
    )
    data = response.payload
    if response.status == 409 and isinstance(data, dict) and data.keys() == {"error"}:
        raise remote_access.BackendRequestError(409, data)
    if response.status == 200:
        return data
    raise ValueError("Browser publication could not be verified")


def verify(journal: Journal, *, key, version, endpoints, next_sequence, send, commit, reissue=False) -> Registration:
    """Use only durable local evidence to classify an authenticated observation."""
    def pending():
        raise MobileError(VERIFICATION_PENDING, 503)

    def write(*, winner_proven=False, **changes):
        nonlocal journal
        updated = replace(journal, **changes)
        commit(journal, updated, winner_proven=winner_proven)
        journal = updated

    def conflict():
        write(conflict=True)
        raise MobileError(PAIRING_REQUIRED, 503)

    def acknowledge(value, *, clear_put, clear_claim):
        # A write may fail after rename. Always strictly sync the exact ack
        # before a separate replacement can forget the intent that proves it.
        write(ack=value, winner_proven=True)
        if clear_put or clear_claim:
            write(put=None if clear_put else journal.put, claim=None if clear_claim else journal.claim,
                  winner_proven=True)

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
