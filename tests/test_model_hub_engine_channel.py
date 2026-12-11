"""The signed Model Hub engine channel contract (docs/plans/model-hub-engine-channel.md).

Each table states what an installed Avibe must refuse: bytes no shipped key
signed, a payload outside the strict schema, an index older than or different
from one already accepted, and a selection that moves an engine anywhere but
forward, except on an explicit withdrawal. An index has no expiry: when it was
issued, and how long ago it was accepted, refuse nothing.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from core import model_hub_engine_channel as channel
from core.model_hub_engine_channel import ChannelError, ResolutionAction
from tests.engine_channel_support import (
    KEY_ID,
    LocalVerifier,
    Signer,
    encode,
    envelope_bytes,
    manifest_bytes,
    payload_document,
    release_entry,
    signed,
    tombstone,
)

V63_1 = "model-hub-engine-v8.0.63-1"
V63_2 = "model-hub-engine-v8.0.63-2"
V63_3 = "model-hub-engine-v8.0.63-3"
V70_1 = "model-hub-engine-v8.0.70-1"


@pytest.fixture
def signer() -> Signer:
    return Signer()


def _reason(call) -> str:
    with pytest.raises(ChannelError) as raised:
        call()
    return raised.value.reason


# ----- authentication --------------------------------------------------------


def test_the_signed_digest_is_the_fixed_domain_followed_by_the_exact_payload() -> None:
    # avault's shared vector "domain-separated-payload-digest" (verify_ecdsa_secp256k1_der.json).
    vectors = json.loads(
        (Path(__file__).parent / "fixtures/avault/verify_ecdsa_secp256k1_der.json").read_text(encoding="utf-8")
    )
    (case,) = [item for item in vectors["cases"] if item["name"] == "domain-separated-payload-digest"]
    preimage = case["digest_preimage"]

    assert preimage["domain_utf8"].encode() == channel.SIGNATURE_DOMAIN
    assert channel.channel_digest(preimage["payload_utf8"].encode()) == case["digest_hex"]
    assert vectors["scheme"] == channel.SIGNATURE_SCHEME


def test_an_index_signed_by_a_shipped_key_yields_its_exact_payload_and_manifest_bytes(signer) -> None:
    manifest = manifest_bytes()
    payload = encode(payload_document(7, releases=[release_entry(manifest)]))

    envelope, parsed = channel.authenticate(
        envelope_bytes(signer, payload), roots=signer.roots(), verifier=LocalVerifier()
    )

    assert envelope.payload == payload and parsed.raw == payload
    assert parsed.sequence == 7
    assert parsed.releases[0].manifest_bytes == manifest
    assert parsed.releases[0].asset_release_tag == V63_2


def test_an_avibe_that_ships_no_key_never_reaches_the_verifier(signer) -> None:
    verifier = LocalVerifier()

    assert _reason(lambda: channel.authenticate(signed(signer), roots=channel.TrustRoots(), verifier=verifier)) == (
        "uncommissioned"
    )
    assert verifier.calls == 0


def test_the_key_comes_from_the_shipped_roots_never_from_the_index(signer) -> None:
    """MH-ENGINE-CHANNEL-001: only a key shipped in Avibe can authenticate an index."""

    other = Signer()
    verifier = LocalVerifier()

    # Signed by a key Avibe does not ship, under an id it does not ship.
    assert _reason(
        lambda: channel.authenticate(
            envelope_bytes(other, encode(payload_document()), key_id="attacker-key"),
            roots=signer.roots(),
            verifier=verifier,
        )
    ) == "key_unknown"
    assert verifier.calls == 0
    # Signed by another key, claiming the shipped id: checked against the shipped key.
    assert _reason(
        lambda: channel.authenticate(
            envelope_bytes(other, encode(payload_document())), roots=signer.roots(), verifier=verifier
        )
    ) == "signature_invalid"


def test_an_unverified_payload_is_never_parsed(signer, monkeypatch) -> None:
    parsed = []
    monkeypatch.setattr(channel, "parse_payload", lambda raw: parsed.append(raw))
    forged = channel.encode_envelope(
        key_id=KEY_ID, payload=encode(payload_document()), signature=Signer().sign(channel.channel_digest(b"x"))
    )

    assert _reason(lambda: channel.authenticate(forged, roots=signer.roots(), verifier=LocalVerifier())) == (
        "signature_invalid"
    )
    assert parsed == []


def _envelope_document(signer: Signer) -> dict:
    return json.loads(signed(signer))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(schema_version=2),
        lambda d: d.update(schema_version=True),
        lambda d: d.update(schema_version="1"),
        lambda d: d.update(key_id="Bad Key"),
        lambda d: d.update(key_id=7),
        lambda d: d.update(algorithm="ed25519"),
        lambda d: d.update(public_key="02" + "11" * 32),
        lambda d: d.pop("signature"),
        lambda d: d.update(signature=d["signature"].upper()),
        lambda d: d.update(signature="0x" + d["signature"]),
        lambda d: d.update(signature=d["signature"] + "00" * 80),
        lambda d: d.update(payload=d["payload"].rstrip("=") + "!"),
        lambda d: d.update(payload=d["payload"] + "\n"),
        lambda d: d.update(payload=""),
        lambda d: d.update(payload=base64.urlsafe_b64encode(b"\xfb\xff payload").decode()),
    ],
)
def test_an_envelope_outside_the_strict_shape_is_rejected_before_any_signature_check(signer, mutate) -> None:
    document = _envelope_document(signer)
    mutate(document)
    verifier = LocalVerifier()

    assert _reason(lambda: channel.authenticate(encode(document), roots=signer.roots(), verifier=verifier)) == (
        "envelope_invalid"
    )
    assert verifier.calls == 0


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"[]",
        b"\xff\xfe",
        b'{"schema_version":1,"schema_version":1,"key_id":"k","payload":"eA==","signature":"3006020101020101"}',
        b'{"schema_version":NaN,"key_id":"k","payload":"eA==","signature":"3006020101020101"}',
        b"[" * 100_000,
        b" " * (channel.MAX_ENVELOPE_BYTES + 1),
    ],
)
def test_bytes_that_are_not_one_bounded_json_envelope_are_rejected(signer, raw) -> None:
    assert _reason(lambda: channel.authenticate(raw, roots=signer.roots(), verifier=LocalVerifier())) == (
        "envelope_invalid"
    )


def test_base64_with_a_second_encoding_of_the_same_bytes_is_rejected(signer) -> None:
    # "eB==" decodes to the same byte as the canonical "eA==".
    document = _envelope_document(signer)
    document["payload"] = "eB=="

    assert _reason(lambda: channel.authenticate(encode(document), roots=signer.roots(), verifier=LocalVerifier())) == (
        "envelope_invalid"
    )


# ----- payload ---------------------------------------------------------------


def _payload_reason(document: object) -> str:
    return _reason(lambda: channel.parse_payload(document if isinstance(document, bytes) else encode(document)))


def _mutated_manifest(mutate) -> dict:
    manifest = json.loads(manifest_bytes())
    mutate(manifest)
    return release_entry(json.dumps(manifest).encode())


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(repository="someone/else"),
        lambda d: d.update(channel="beta"),
        lambda d: d.update(sequence=0),
        lambda d: d.update(sequence=-1),
        lambda d: d.update(sequence=1.0),
        lambda d: d.update(sequence=True),
        lambda d: d.update(sequence="1"),
        lambda d: d.update(sequence=2**53),
        lambda d: d.update(issued_at="2026-11-10 06:00:00"),
        lambda d: d.update(issued_at="2026-11-10T06:00:00+00:00"),
        lambda d: d.update(issued_at="2026-02-30T06:00:00Z"),
        lambda d: d.pop("issued_at"),
        # An index carries no expiry, and one that names one is not this contract's.
        lambda d: d.update(expires_at="2026-11-17T06:00:00Z"),
        lambda d: d.update(expires_at=None),
        lambda d: d.update(max_avibe_version="4.0.0"),
        lambda d: d.pop("revoked"),
        lambda d: d.update(releases={}),
        lambda d: d.update(releases=[release_entry(manifest_bytes())] * 2),
        lambda d: d.update(releases=[release_entry(manifest_bytes()), release_entry(manifest_bytes(salt="x"))]),
        lambda d: d.update(
            releases=[release_entry(manifest_bytes(build=n)) for n in range(1, channel.MAX_RELEASES + 2)]
        ),
        lambda d: d["releases"][0].update(min_avibe_version="3.2"),
        lambda d: d["releases"][0].update(min_avibe_version="3.2.6rc1"),
        lambda d: d["releases"][0].update(min_avibe_version="v3.2.6"),
        lambda d: d["releases"][0].update(min_avibe_version="03.2.6"),
        lambda d: d["releases"][0].update(min_avibe_version=3),
        lambda d: d["releases"][0].update(manifest_sha256="0" * 64),
        lambda d: d["releases"][0].update(manifest_sha256=d["releases"][0]["manifest_sha256"].upper()),
        lambda d: d["releases"][0].update(url="https://example.invalid/engine.tar.gz"),
        lambda d: d["releases"][0].pop("min_avibe_version"),
        lambda d: d.update(releases=[_mutated_manifest(lambda m: m["assets"].pop())]),
        lambda d: d.update(releases=[_mutated_manifest(lambda m: m["assets"][0].update(url="https://x.invalid/a"))]),
        lambda d: d.update(releases=[_mutated_manifest(lambda m: m["assets"][0].update(sha256="short"))]),
        lambda d: d.update(releases=[_mutated_manifest(lambda m: m.update(asset_release_tag="latest"))]),
        lambda d: d.update(releases=[release_entry(b"x" * (channel.MAX_MANIFEST_BYTES + 1))]),
        lambda d: d.update(revoked=[tombstone(V63_1, V63_2), tombstone(V63_1, V63_2, "again")]),
        lambda d: d.update(revoked=[tombstone(V63_1, V63_3)]),
        lambda d: d.update(revoked=[tombstone(V63_2, V63_2)]),
        lambda d: d.update(revoked=[tombstone("v8.0.63", V63_2)]),
        lambda d: d.update(revoked=[tombstone(V63_1, V63_2, "")]),
        lambda d: d.update(revoked=[tombstone(V63_1, V63_2, "line one\nline two")]),
        lambda d: d.update(revoked=[tombstone(V63_1, V63_2, "x" * (channel.MAX_REASON_CHARS + 1))]),
        lambda d: d.update(revoked=[{**tombstone(V63_1, V63_2), "delete_assets": True}]),
    ],
)
def test_a_payload_outside_the_strict_schema_is_rejected(mutate) -> None:
    document = copy.deepcopy(payload_document())
    mutate(document)

    assert _payload_reason(document) == "payload_invalid"


def test_a_manifest_that_repeats_a_field_is_rejected_whichever_value_a_reader_would_keep() -> None:
    manifest = manifest_bytes().replace(b'"license": "MIT"', b'"license": "GPL", "license": "MIT"')

    assert _payload_reason(payload_document(releases=[release_entry(manifest)])) == "payload_invalid"


def test_a_payload_carries_withdrawals_whose_fallback_it_also_carries() -> None:
    document = payload_document(
        releases=[release_entry(manifest_bytes(build=1)), release_entry(manifest_bytes(build=2))],
        revoked=[tombstone(V63_2, V63_1)],
    )

    payload = channel.parse_payload(encode(document))

    assert payload.tombstone(V63_2) == channel.Tombstone(V63_2, V63_1, "regression in streaming")
    assert payload.release(V63_1) is not None


# ----- trust roots -----------------------------------------------------------


def test_trust_roots_name_compressed_keys_and_a_sequence_floor(signer) -> None:
    roots = channel.parse_trust_roots(
        encode({"schema_version": 1, "sequence_floor": 40, "roots": [{"key_id": KEY_ID, "public_key": signer.public_key}]})
    )

    assert roots.commissioned and roots.sequence_floor == 40
    assert roots.find(KEY_ID) == channel.TrustRoot(KEY_ID, signer.public_key)
    assert not channel.parse_trust_roots(encode({"schema_version": 1, "sequence_floor": 0, "roots": []})).commissioned


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(schema_version=2),
        lambda d: d.update(sequence_floor=-1),
        lambda d: d.update(algorithm="ed25519"),
        lambda d: d["roots"][0].update(public_key=d["roots"][0]["public_key"].upper()),
        lambda d: d["roots"][0].update(public_key="04" + "11" * 64),
        lambda d: d["roots"][0].update(public_key="11" * 32),
        lambda d: d["roots"][0].update(key_id=""),
        lambda d: d["roots"].append(dict(d["roots"][0])),
        lambda d: d.update(roots=[{"key_id": f"k{n}", "public_key": f"02{n:064x}"} for n in range(5)]),
    ],
)
def test_a_trust_root_document_outside_the_strict_shape_is_refused(signer, mutate) -> None:
    document = {"schema_version": 1, "sequence_floor": 0, "roots": [{"key_id": KEY_ID, "public_key": signer.public_key}]}
    mutate(document)

    with pytest.raises(ValueError):
        channel.parse_trust_roots(encode(document))


# ----- anti-replay state -----------------------------------------------------


def _accept(store: channel.ChannelStateStore, signer: Signer, raw: bytes, *, floor: int = 0) -> bool:
    envelope, payload = channel.authenticate(raw, roots=signer.roots(), verifier=LocalVerifier())
    return store.accept(envelope, payload, floor=floor)


def test_a_newer_index_replaces_the_recorded_one_and_an_identical_one_changes_nothing(tmp_path, signer) -> None:
    store = channel.ChannelStateStore(tmp_path / "channel")
    first, second = signed(signer, 5), signed(signer, 6)

    assert _accept(store, signer, first) is True
    assert _accept(store, signer, first) is False
    assert _accept(store, signer, second) is True

    snapshot = store.cached(roots=signer.roots(), verifier=LocalVerifier())
    assert snapshot.payload.sequence == 6 and snapshot.meets_floor
    assert snapshot.envelope.raw == second


def _history(signer: Signer) -> dict[str, bytes]:
    releases = [release_entry(manifest_bytes(build=1)), release_entry(manifest_bytes(build=2))]
    return {
        "base": signed(signer, 10, releases=releases, revoked=[tombstone(V63_2, V63_1)]),
        "older": signed(signer, 9, releases=releases),
        "same sequence, other bytes": signed(signer, 10, releases=releases),
        "withdrawal dropped": signed(signer, 11, releases=releases),
        "withdrawal reworded": signed(signer, 11, releases=releases, revoked=[tombstone(V63_2, V63_1, "never mind")]),
        "release bytes changed": signed(
            signer, 11,
            releases=[release_entry(manifest_bytes(build=1, salt="x")), release_entry(manifest_bytes(build=2))],
            revoked=[tombstone(V63_2, V63_1)],
        ),
        "release minimum changed": signed(
            signer, 11,
            releases=[release_entry(manifest_bytes(build=1), "3.3.0"), release_entry(manifest_bytes(build=2))],
            revoked=[tombstone(V63_2, V63_1)],
        ),
    }


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("older", "replayed"),
        ("same sequence, other bytes", "equivocation"),
        ("withdrawal dropped", "tombstone_removed"),
        ("withdrawal reworded", "tombstone_removed"),
        ("release bytes changed", "release_mutated"),
        ("release minimum changed", "release_mutated"),
    ],
)
def test_an_index_that_goes_back_or_rewrites_history_is_refused_and_leaves_state_untouched(
    tmp_path, signer, name, reason
) -> None:
    """MH-ENGINE-CHANNEL-002: replay, equivocation and rewritten history are refused without changing state."""

    store = channel.ChannelStateStore(tmp_path / "channel")
    history = _history(signer)
    _accept(store, signer, history["base"])
    before = store.state_path.read_bytes()

    assert _reason(lambda: _accept(store, signer, history[name])) == reason
    assert store.state_path.read_bytes() == before


def test_a_release_that_was_once_listed_keeps_its_identity_after_it_stops_being_listed(tmp_path, signer) -> None:
    store = channel.ChannelStateStore(tmp_path / "channel")
    both = [release_entry(manifest_bytes(build=1)), release_entry(manifest_bytes(build=2))]
    _accept(store, signer, signed(signer, 1, releases=both))
    # Build 1 stops being listed: allowed, and not a withdrawal.
    assert _accept(store, signer, signed(signer, 2, releases=both[1:])) is True

    relisted = [release_entry(manifest_bytes(build=1, salt="x")), both[1]]
    assert _reason(lambda: _accept(store, signer, signed(signer, 3, releases=relisted))) == "release_mutated"


def test_an_index_below_the_shipped_floor_is_not_recorded(tmp_path, signer) -> None:
    store = channel.ChannelStateStore(tmp_path / "channel")

    assert _reason(lambda: _accept(store, signer, signed(signer, 5), floor=6)) == "replayed"
    assert not store.state_path.exists()
    assert _accept(store, signer, signed(signer, 6), floor=6) is True


@pytest.mark.parametrize(
    "issued_at",
    [
        datetime(2001, 1, 1, tzinfo=timezone.utc),
        datetime(2999, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
    ],
    ids=["issued-long-ago", "dated-far-ahead"],
)
def test_an_index_is_accepted_and_keeps_deciding_whenever_it_was_issued(tmp_path, signer, issued_at) -> None:
    """MH-ENGINE-CHANNEL-013: an index does not expire; only a higher sequence replaces it."""

    store = channel.ChannelStateStore(tmp_path / "channel")
    releases = [release_entry(manifest_bytes(build=1)), release_entry(manifest_bytes(build=2))]
    index = signed(signer, 5, releases=releases, issued_at=issued_at)

    # Whatever this machine's clock says, the index is accepted, and accepted again unchanged.
    assert _accept(store, signer, index) is True
    assert _accept(store, signer, index) is False
    snapshot = store.cached(roots=signer.roots(), verifier=LocalVerifier())
    assert snapshot.payload.issued_at == issued_at and snapshot.meets_floor
    # It still selects: what it lists may be adopted and downloaded.
    resolution = _resolve(snapshot.payload)
    assert (resolution.action, resolution.target.asset_release_tag) == (ResolutionAction.ADOPT, V63_2)
    assert resolution.download_authorized is True
    # The date orders nothing. A higher sequence issued earlier replaces it; a lower one issued later does not.
    earlier = datetime(1999, 1, 1, tzinfo=timezone.utc)
    later = datetime(3000, 1, 1, tzinfo=timezone.utc)
    assert _reason(lambda: _accept(store, signer, signed(signer, 4, releases=releases, issued_at=later))) == "replayed"
    assert _accept(store, signer, signed(signer, 6, releases=releases, issued_at=earlier)) is True
    assert store.load().sequence == 6


def test_an_index_recorded_before_a_later_avibe_raised_its_floor_no_longer_meets_it(tmp_path, signer) -> None:
    store = channel.ChannelStateStore(tmp_path / "channel")
    _accept(store, signer, signed(signer, 5))

    at_floor = store.cached(roots=signer.roots(floor=5), verifier=LocalVerifier())
    below_floor = store.cached(roots=signer.roots(floor=100), verifier=LocalVerifier())

    assert at_floor.meets_floor is True
    # Still authenticated and readable, so its withdrawals keep applying.
    assert below_floor.payload.sequence == 5 and below_floor.meets_floor is False


@pytest.mark.parametrize(
    "damage",
    [
        lambda path: path.write_bytes(b"{"),
        lambda path: path.write_bytes(b"[]"),
        lambda path: path.write_text(json.dumps({**json.loads(path.read_text()), "sequence": "5"})),
        lambda path: path.write_text(json.dumps({**json.loads(path.read_text()), "schema_version": 2})),
    ],
)
def test_damaged_state_is_replaced_only_by_an_authenticated_fetch(tmp_path, signer, damage, caplog) -> None:
    """Readable history is enforced; lost history cannot be reconstructed from a single file.

    Previously any damaged record permanently rejected even an authenticated
    fetch. The Simple contract deliberately permits a new local floor instead.
    """
    store = channel.ChannelStateStore(tmp_path / "channel")
    _accept(store, signer, _history(signer)["base"])
    damage(store.state_path)
    damaged = store.state_path.read_bytes()

    assert _reason(lambda: store.cached(roots=signer.roots(), verifier=LocalVerifier())) == "state_unreadable"
    assert store.state_path.read_bytes() == damaged
    # It is older than the lost sequence 10 and omits its withdrawal: both
    # losses are intentional, not a promise that atomic replacement recovers history.
    assert _accept(store, signer, _history(signer)["older"]) is True
    assert store.load().sequence == 9
    assert store.load().revoked == ()
    assert "history" in caplog.text and "withdrawal" in caplog.text


def test_rejected_authenticated_payload_does_not_leave_a_volatile_withdrawal_gate(tmp_path, signer):
    from types import SimpleNamespace
    from vibe.model_hub_runtime.engine_channel import EngineChannel

    releases = [release_entry(manifest_bytes(build=build)) for build in (1, 2)]
    manager = SimpleNamespace(
        runtime_dir=tmp_path, manifest_path=None, manifest_url=None, offline=False,
        bundled_manifest=lambda: SimpleNamespace(payload={"asset_release_tag": V63_1}),
        host_platform=lambda: "linux-amd64",
    )
    engine_channel = EngineChannel(
        manager, roots=signer.roots(), verifier=LocalVerifier(),
        fetch=lambda: signed(signer, 10, releases=releases), avibe_version="3.2.6",
    )
    assert engine_channel.refresh().state == "accepted"
    engine_channel._fetch = lambda: signed(signer, 9, releases=releases, revoked=[tombstone(V63_2, V63_1)])
    status = engine_channel.refresh()
    assert status.state == "rejected" and status.reason == "replayed"
    assert engine_channel.resolve(current=V63_2).action is ResolutionAction.KEEP


@pytest.mark.parametrize("failure", [
    "signature", "schema", "replay", "equivocation", "history", "network", "publication", "inflight_replay", "unchanged",
])
def test_failed_refresh_preserves_prior_unpublished_withdrawals(tmp_path, signer, monkeypatch, failure):
    from types import SimpleNamespace

    from config import atomic_io
    from vibe.model_hub_runtime.engine_channel import EngineChannel

    releases = [release_entry(manifest_bytes(build=build)) for build in (1, 2, 3)]
    manager = SimpleNamespace(
        runtime_dir=tmp_path, manifest_path=None, manifest_url=None, offline=False,
        bundled_manifest=lambda: SimpleNamespace(payload={"asset_release_tag": V63_1}),
        host_platform=lambda: "linux-amd64",
    )
    engine_channel = EngineChannel(
        manager, roots=signer.roots(), verifier=LocalVerifier(),
        fetch=lambda: signed(signer, 10, releases=releases), avibe_version="3.2.6",
    )
    assert engine_channel.refresh().state == "accepted"
    before = engine_channel.store.state_path.read_bytes()
    replace = atomic_io.replace_snapshot

    def fail_publication(*_args):
        raise OSError("test-owned channel publication refused")

    monkeypatch.setattr(atomic_io, "replace_snapshot", fail_publication)
    engine_channel._fetch = lambda: signed(signer, 11, releases=releases, revoked=[tombstone(V63_2, V63_1)])
    assert engine_channel.refresh().reason == "state_unreadable"
    assert engine_channel.resolve(current=V63_2).action is ResolutionAction.BLOCKED

    attempt = signed(signer, 12, releases=releases, revoked=[tombstone(V63_3, V63_1)])
    if failure == "signature":
        attempt = signed(Signer(), 12, releases=releases, revoked=[tombstone(V63_3, V63_1)])
    elif failure == "schema":
        attempt = b"{}"
    elif failure in {"replay", "equivocation", "inflight_replay"}:
        attempt = signed(signer, 10 if failure == "equivocation" else 9, releases=releases, revoked=[tombstone(V63_3, V63_1)])
    elif failure == "unchanged":
        attempt = engine_channel.store.load().envelope
    elif failure == "history":
        attempt = signed(signer, 12, releases=[
            releases[0], release_entry(manifest_bytes(build=2), minimum="3.2.7"), releases[2],
        ], revoked=[tombstone(V63_3, V63_1)])
    engine_channel._fetch = lambda: attempt
    if failure == "network":
        engine_channel._fetch = fail_publication
    if failure == "inflight_replay":
        from concurrent.futures import ThreadPoolExecutor

        entered, proceed = threading.Event(), threading.Event()
        accept = engine_channel.store.accept

        def held_accept(*args, **kwargs):
            entered.set()
            assert proceed.wait(5)
            return accept(*args, **kwargs)

        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as executor:
            patch.setattr(engine_channel.store, "accept", held_accept)
            refresh = executor.submit(engine_channel.refresh)
            try:
                assert entered.wait(5)
                assert engine_channel.resolve(current=V63_2).action is ResolutionAction.BLOCKED
                assert engine_channel.resolve(current=V63_3).action is ResolutionAction.KEEP
                assert not refresh.done()
            finally:
                proceed.set()
            status = refresh.result(timeout=5)
    else:
        status = engine_channel.refresh()
    expected_reason = {
        "signature": "signature_invalid", "schema": "envelope_invalid", "replay": "replayed",
        "equivocation": "equivocation", "history": "release_mutated", "network": "network",
        "publication": "state_unreadable", "inflight_replay": "replayed", "unchanged": None,
    }[failure]
    assert status.reason == expected_reason
    if failure == "unchanged":
        assert status.state == "accepted" and not status.changed
    else:
        assert status.state == ("unavailable" if failure == "network" else "rejected")
    assert engine_channel.store.state_path.read_bytes() == before
    decision = engine_channel.resolve(current=V63_2)
    assert decision.action is ResolutionAction.BLOCKED and decision.reason == "channel_state_write_failed"
    # Failed publication is additive; rejected attempts contribute nothing.
    expected = ResolutionAction.BLOCKED if failure == "publication" else ResolutionAction.KEEP
    assert engine_channel.resolve(current=V63_3).action is expected

    monkeypatch.setattr(atomic_io, "replace_snapshot", replace)
    engine_channel._fetch = lambda: signed(signer, 12, releases=releases, revoked=[
        tombstone(V63_2, V63_1), tombstone(V63_3, V63_1),
    ])
    assert engine_channel.refresh().state == "accepted"
    assert engine_channel.resolve(current=V63_2).action is ResolutionAction.WITHDRAW
    # Successful publication hands authority back to the single file. Its
    # deliberate loss contract remains unchanged; this is not a replay backup.
    engine_channel.store.state_path.unlink()
    engine_channel._fetch = lambda: signed(signer, 1, releases=releases)
    assert engine_channel.refresh().state == "accepted"
    assert engine_channel.resolve(current=V63_2, allow_adoption=False).action is ResolutionAction.KEEP


def test_a_failed_recovery_write_preserves_the_damaged_file(tmp_path, signer, monkeypatch) -> None:
    """The real atomic publisher must preserve damaged bytes if replacement fails."""
    from config import atomic_io

    store = channel.ChannelStateStore(tmp_path / "channel")
    store.directory.mkdir()
    store.state_path.write_bytes(b"{damaged")

    def fail_replace(*_args):
        raise OSError("replacement refused")

    monkeypatch.setattr(atomic_io, "replace_snapshot", fail_replace)
    with pytest.raises(OSError, match="replacement refused"):
        _accept(store, signer, signed(signer, 5))
    assert store.state_path.read_bytes() == b"{damaged"
    assert sorted(path.name for path in store.directory.iterdir()) == [".state.lock", "state.json"]


def test_channel_acceptance_publishes_a_complete_file_before_returning(tmp_path, signer, monkeypatch) -> None:
    """Channel reads see whole old/new documents through the shared atomic writer.

    The generic helper covers overlapping writers. This verifies the channel
    calls it under its acceptance lock, flushes before success, and publishes
    the actual envelope/digest/history rather than a partial projection.
    """
    from config import atomic_io

    store = channel.ChannelStateStore(tmp_path / "channel")
    _accept(store, signer, signed(signer, 4))
    before = store.state_path.read_bytes()
    replace = atomic_io.replace_snapshot
    sync_directory = atomic_io._fsync_directory
    published = []

    def observe_replace(source, destination):
        assert Path(source).parent == store.directory
        assert Path(source) != store.state_path
        assert store.state_path.read_bytes() == before
        # Read through the real loader at both sides of atomic publication.
        assert store.load().sequence == 4
        replace(source, destination)
        assert store.load().sequence == 5
        published.append("replace")

    def observe_directory_sync(directory):
        assert published == ["replace"]
        sync_directory(directory)
        published.append("directory_sync")

    monkeypatch.setattr(atomic_io, "replace_snapshot", observe_replace)
    monkeypatch.setattr(atomic_io, "_fsync_directory", observe_directory_sync)
    assert _accept(store, signer, signed(signer, 5)) is True
    assert published == ["replace", "directory_sync"]
    assert sorted(path.name for path in store.directory.iterdir()) == [".state.lock", "state.json"]


def test_a_recorded_envelope_swapped_on_disk_is_not_served_as_the_accepted_index(tmp_path, signer) -> None:
    store = channel.ChannelStateStore(tmp_path / "channel")
    _accept(store, signer, signed(signer, 5))
    state = json.loads(store.state_path.read_text())
    state["envelope"] = base64.b64encode(signed(signer, 4)).decode()
    store.state_path.write_text(json.dumps(state))

    assert _reason(lambda: store.cached(roots=signer.roots(), verifier=LocalVerifier())) == "state_unreadable"


def test_concurrent_refreshes_never_move_the_recorded_sequence_back(tmp_path, signer) -> None:
    store = channel.ChannelStateStore(tmp_path / "channel")
    indexes = {sequence: signed(signer, sequence) for sequence in range(1, 13)}
    start = threading.Barrier(len(indexes))
    outcomes: list[str] = []

    def refresh(sequence: int) -> None:
        start.wait()
        try:
            _accept(store, signer, indexes[sequence])
            outcomes.append("accepted")
        except ChannelError as exc:
            outcomes.append(exc.reason)

    threads = [threading.Thread(target=refresh, args=(sequence,)) for sequence in indexes]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert store.load().sequence == 12
    assert set(outcomes) <= {"accepted", "replayed"} and outcomes.count("accepted") >= 1


@pytest.mark.reap_processes
def test_acceptance_reloads_history_after_waiting_for_another_process(tmp_path, signer) -> None:
    """The acceptance lock covers re-read/compare/publication across processes.

    Thread-only coverage cannot detect a missing OS lock. A slower process
    must see the newer floor published by the lock holder, not clobber it.
    """
    from storage.lock import MigrationFileLock

    store = channel.ChannelStateStore(tmp_path / "channel")
    _accept(store, signer, signed(signer, 5))
    incoming = tmp_path / "incoming.json"
    incoming.write_bytes(signed(signer, 6))
    ready = tmp_path / "ready"
    script = """
import sys
from pathlib import Path
from core.model_hub_engine_channel import ChannelError, ChannelStateStore, TrustRoot, TrustRoots, authenticate
from tests.engine_channel_support import LocalVerifier
store = ChannelStateStore(Path(sys.argv[1]))
envelope, payload = authenticate(Path(sys.argv[2]).read_bytes(),
    roots=TrustRoots((TrustRoot('test-channel-key', sys.argv[3]),)), verifier=LocalVerifier())
Path(sys.argv[4]).write_text('attempting acceptance')
try:
    store.accept(envelope, payload, floor=0)
except ChannelError as exc:
    print(exc.reason)
else:
    print('accepted')
"""
    child = None
    try:
        with MigrationFileLock(store.lock_path):
            child = subprocess.Popen(
                [sys.executable, "-c", script, str(store.directory), str(incoming), signer.public_key, str(ready)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                cwd=Path(__file__).resolve().parents[1],
            )
            deadline = time.monotonic() + 15
            while not ready.exists():
                if child.poll() is not None or time.monotonic() >= deadline:
                    pytest.fail("accepting process did not become ready")
                time.sleep(0.01)
            # The child has authenticated and is waiting for the real OS lock.
            assert child.poll() is None
            _accept(store, signer, signed(signer, 7))
        stdout, stderr = child.communicate(timeout=15)
        assert child.returncode == 0, stderr
        assert stdout.strip() == "replayed"
        assert store.load().sequence == 7
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            child.communicate(timeout=15)


# ----- selection -------------------------------------------------------------


def _payload(releases: list[tuple[str, int, str]], revoked: list[dict] | None = None) -> channel.ChannelPayload:
    entries = [release_entry(manifest_bytes(version, build), minimum) for version, build, minimum in releases]
    return channel.parse_payload(encode(payload_document(releases=entries, revoked=revoked)))


def _resolve(payload, **overrides):
    arguments = {
        "hold": None,
        "avibe_version": "3.2.6",
        "host_platform": "linux-amd64",
        "bundled": V63_1,
        "current": V63_1,
    }
    return channel.resolve(payload, **{**arguments, **overrides})


LISTED = [("v8.0.63", 1, "3.2.6"), ("v8.0.63", 2, "3.2.6"), ("v8.0.63", 3, "3.2.7"), ("v8.0.70", 1, "3.3.0")]


@pytest.mark.parametrize(
    ("overrides", "action", "target", "reason"),
    [
        # The newest release this Avibe may run, by upstream version then build revision.
        ({}, ResolutionAction.ADOPT, V63_2, "newer_release"),
        ({"avibe_version": "3.2.7"}, ResolutionAction.ADOPT, V63_3, "newer_release"),
        ({"avibe_version": "3.3.0"}, ResolutionAction.ADOPT, V70_1, "newer_release"),
        ({"avibe_version": "3.10.0"}, ResolutionAction.ADOPT, V70_1, "newer_release"),
        # A stable minimum excludes that version's own pre-release.
        ({"avibe_version": "3.2.7rc1"}, ResolutionAction.ADOPT, V63_2, "newer_release"),
        ({"avibe_version": "3.2.6rc2"}, ResolutionAction.KEEP, None, "up_to_date"),
        ({"avibe_version": "3.3.0rc1", "current": V63_3}, ResolutionAction.KEEP, None, "up_to_date"),
        # Builds that name no published release hold no minimum.
        ({"avibe_version": "0.0.0.dev0"}, ResolutionAction.KEEP, None, "avibe_version_unreleased"),
        ({"avibe_version": "3.3.1.dev4+g1a2b3c4"}, ResolutionAction.KEEP, None, "avibe_version_unreleased"),
        ({"avibe_version": "3.3.0+local"}, ResolutionAction.KEEP, None, "avibe_version_unreleased"),
        ({"avibe_version": "not a version"}, ResolutionAction.KEEP, None, "avibe_version_unreleased"),
        # Never backward, never below the bundled engine, never to a failed candidate.
        ({"current": V63_2}, ResolutionAction.KEEP, None, "up_to_date"),
        ({"current": V70_1, "avibe_version": "3.3.0"}, ResolutionAction.KEEP, None, "up_to_date"),
        ({"bundled": V63_3, "current": V63_1}, ResolutionAction.KEEP, None, "up_to_date"),
        ({"quarantined": frozenset({V63_2})}, ResolutionAction.KEEP, None, "up_to_date"),
        ({"avibe_version": "3.2.7", "quarantined": frozenset({V63_3})}, ResolutionAction.ADOPT, V63_2, "newer_release"),
        # Without authority to adopt, nothing is selected, and the reason says which authority is missing.
        ({"hold": channel.HOLD_OFFLINE}, ResolutionAction.KEEP, None, "offline"),
        ({"hold": channel.HOLD_BELOW_FLOOR}, ResolutionAction.KEEP, None, "index_below_floor"),
        ({"allow_adoption": False}, ResolutionAction.KEEP, None, "adoption_disabled"),
        ({"host_platform": "freebsd-amd64"}, ResolutionAction.KEEP, None, "up_to_date"),
        ({"current": "custom-engine"}, ResolutionAction.KEEP, None, "engine_identity_unrecognized"),
        ({"bundled": "custom-engine"}, ResolutionAction.KEEP, None, "engine_identity_unrecognized"),
        ({"bundled": None}, ResolutionAction.KEEP, None, "engine_identity_unrecognized"),
    ],
)
def test_ordinary_selection_only_moves_forward_to_the_newest_release_this_avibe_may_run(
    overrides, action, target, reason
) -> None:
    """MH-ENGINE-CHANNEL-003: selection honors the minimum Avibe, the host, and forward-only movement."""

    resolution = _resolve(_payload(LISTED), **overrides)

    assert (resolution.action, resolution.reason) == (action, reason)
    assert (resolution.target.asset_release_tag if resolution.target else None) == target
    assert resolution.download_authorized is (action is ResolutionAction.ADOPT)


def test_a_release_that_is_no_longer_listed_is_not_a_withdrawal() -> None:
    resolution = _resolve(_payload([("v8.0.63", 1, "3.2.6")]), current=V63_3, bundled=V63_1)

    assert (resolution.action, resolution.reason) == (ResolutionAction.KEEP, "up_to_date")


WITHDRAWN = {"current": V63_2, "bundled": V63_2}


@pytest.mark.parametrize(
    ("revoked", "overrides", "action", "target", "download"),
    [
        # The engine in effect was withdrawn: back to the named fallback, even below the bundled engine.
        ([tombstone(V63_2, V63_1)], WITHDRAWN, ResolutionAction.WITHDRAW, V63_1, True),
        # Neither a hold, switched-off updates, nor a newer eligible release changes that target.
        # A hold only withholds the download: the fallback must already be on the machine.
        ([tombstone(V63_2, V63_1)], {**WITHDRAWN, "hold": channel.HOLD_OFFLINE}, ResolutionAction.WITHDRAW, V63_1, False),
        ([tombstone(V63_2, V63_1)], {**WITHDRAWN, "hold": channel.HOLD_BELOW_FLOOR}, ResolutionAction.WITHDRAW, V63_1, False),
        ([tombstone(V63_2, V63_1)], {**WITHDRAWN, "allow_adoption": False}, ResolutionAction.WITHDRAW, V63_1, True),
        ([tombstone(V63_2, V63_1)], {**WITHDRAWN, "avibe_version": "3.2.7"}, ResolutionAction.WITHDRAW, V63_1, True),
        # An unreadable bundled identity stops adoption, never a withdrawal.
        ([tombstone(V63_2, V63_1)], {**WITHDRAWN, "bundled": "custom-engine"}, ResolutionAction.WITHDRAW, V63_1, True),
        ([tombstone(V63_2, V63_1)], {**WITHDRAWN, "bundled": None}, ResolutionAction.WITHDRAW, V63_1, True),
        # Only the named fallback is used. If it was withdrawn too, nothing is followed or substituted.
        (
            [tombstone(V63_3, V63_2), tombstone(V63_2, V63_1)],
            {"current": V63_3, "avibe_version": "3.2.7"},
            ResolutionAction.BLOCKED,
            None,
            False,
        ),
        ([tombstone(V63_2, V63_1), tombstone(V63_1, V63_2)], WITHDRAWN, ResolutionAction.BLOCKED, None, False),
        # A fallback this machine cannot run blocks, even with an unrelated newer release it could run.
        ([tombstone(V63_1, V63_3)], {"current": V63_1}, ResolutionAction.BLOCKED, None, False),
        ([tombstone(V63_2, V63_1)], {**WITHDRAWN, "quarantined": frozenset({V63_1})}, ResolutionAction.BLOCKED, None, False),
        ([tombstone(V63_2, V63_1)], {**WITHDRAWN, "host_platform": "freebsd-amd64"}, ResolutionAction.BLOCKED, None, False),
        (
            [tombstone(V63_2, V63_1)],
            {**WITHDRAWN, "host_platform": "freebsd-amd64", "hold": channel.HOLD_OFFLINE, "allow_adoption": False},
            ResolutionAction.BLOCKED,
            None,
            False,
        ),
        # A build that names no released Avibe cannot prove any fallback compatible: blocked, not kept.
        ([tombstone(V63_2, V63_1)], {**WITHDRAWN, "avibe_version": "0.0.0.dev0"}, ResolutionAction.BLOCKED, None, False),
        ([tombstone(V63_2, V63_1)], {**WITHDRAWN, "avibe_version": "3.3.1.dev4+g1a2b3c4"}, ResolutionAction.BLOCKED, None, False),
        ([tombstone(V63_2, V63_1)], {**WITHDRAWN, "avibe_version": "3.3.0+local"}, ResolutionAction.BLOCKED, None, False),
        ([tombstone(V63_2, V63_1)], {**WITHDRAWN, "avibe_version": "not a version"}, ResolutionAction.BLOCKED, None, False),
    ],
)
def test_only_an_explicit_withdrawal_moves_an_engine_back_and_only_to_its_named_safe_fallback(
    revoked, overrides, action, target, download
) -> None:
    """MH-ENGINE-CHANNEL-004: a withdrawn engine goes to its named fallback or Model Hub is blocked."""

    resolution = _resolve(_payload(LISTED[:3], revoked), **overrides)

    assert resolution.action is action
    assert (resolution.target.asset_release_tag if resolution.target else None) == target
    assert resolution.download_authorized is download
    assert resolution.tombstone.asset_release_tag == overrides["current"]


def test_a_withdrawn_release_is_never_adopted_and_an_unrelated_withdrawal_changes_nothing() -> None:
    payload = _payload(LISTED[:3], [tombstone(V63_2, V63_1)])

    # Build 2 is the only newer release this Avibe could run, and it was withdrawn.
    assert _resolve(payload, current=V63_1).action is ResolutionAction.KEEP
    # A newer Avibe skips over it to build 3.
    newer = _resolve(payload, current=V63_1, avibe_version="3.2.7")
    assert (newer.action, newer.target.asset_release_tag) == (ResolutionAction.ADOPT, V63_3)
    # An unreleased build with an engine nobody withdrew keeps it.
    unreleased = _resolve(payload, current=V63_1, avibe_version="0.0.0.dev0")
    assert (unreleased.action, unreleased.reason) == (ResolutionAction.KEEP, "avibe_version_unreleased")


# ----- the avault verifier ---------------------------------------------------

posix_only = pytest.mark.skipif(os.name == "nt", reason="the stand-in avault is a POSIX shell script")
REQUEST = {"public_key": "02" + "11" * 32, "digest": "22" * 32, "signature": "3006020101020101"}


def _fake_avault(root: Path, *, version: str = "0.1.10", verify: str = "echo '{\"valid\":true}'; exit 0") -> Path:
    state = root / "state"
    state.mkdir(parents=True, exist_ok=True)
    script = root / "avault"
    script.write_text(
        f"""#!/bin/sh
STATE="{state}"
echo "$*" >> "$STATE/calls"
env | grep '^AVAULT_' >> "$STATE/environment"
case "$1" in
  version) echo "avault {version}"; exit 0 ;;
  verify) cat > "$STATE/request"; {verify} ;;
esac
exit 70
"""
    )
    script.chmod(0o755)
    return script


_SYNTHETIC_AVAULT_VERSIONS: dict[str, str] = {}


@pytest.fixture(autouse=True)
def _register_synthetic_avault_scripts(monkeypatch):
    """Allow synthetic test shell scripts in this file to pass AvaultVerifier's verification boundary."""
    from core.avault_verification import AvaultVerificationError, VerifiedAvaultLaunch

    _SYNTHETIC_AVAULT_VERSIONS.clear()
    real_verify = channel._default_verify_avault_binary

    def _verify_or_synthetic(binary: str) -> VerifiedAvaultLaunch:
        version = _SYNTHETIC_AVAULT_VERSIONS.get(binary)
        if version is not None:
            path = Path(binary)
            if not path.is_file():
                raise AvaultVerificationError("missing synthetic test script")
            return VerifiedAvaultLaunch(
                exec_path=str(path),
                exec_dir=str(path.parent),
                source_path=str(path),
                resolved_source_path=str(path),
                version=version,
                sha256="0" * 64,
                size=path.stat().st_size,
                target="linux-x64",
            )
        return real_verify(binary)

    monkeypatch.setattr(channel, "_default_verify_avault_binary", _verify_or_synthetic)
    yield
    _SYNTHETIC_AVAULT_VERSIONS.clear()


def _verifier(script: Path | None, *, version: str = "0.1.10", **options) -> channel.AvaultVerifier:
    if script is not None:
        _SYNTHETIC_AVAULT_VERSIONS[str(script)] = version
    return channel.AvaultVerifier(lambda: str(script) if script else None, **options)


@posix_only
def test_only_exit_zero_with_a_true_boolean_verifies(tmp_path) -> None:
    """MH-ENGINE-CHANNEL-007: verification runs avault's keyless verify verb and nothing else."""

    script = _fake_avault(tmp_path)

    _verifier(script, environ={**os.environ, "AVAULT_STORE": "file-passphrase", "AVAULT_HOME": "/nowhere"}).verify(
        **REQUEST
    )

    state = tmp_path / "state"
    # Keyless verify only (version is authenticated before launch): no store option, no install, no key verb.
    assert (state / "calls").read_text().splitlines() == ["verify"]
    assert (state / "environment").read_text() == ""
    assert json.loads((state / "request").read_text()) == {"scheme": "ecdsa-secp256k1-der", **REQUEST}


@posix_only
@pytest.mark.parametrize(
    ("verify", "reason"),
    [
        ("echo '{\"valid\":false}'; exit 1", "signature_invalid"),
        ("echo '{\"valid\":false}'; exit 0", "verifier_failed"),
        ("echo '{\"valid\":true}'; exit 1", "verifier_failed"),
        ("echo '{\"valid\":true}'; exit 70", "verifier_failed"),
        ("exit 0", "verifier_failed"),
        ("exit 1", "verifier_failed"),
        ("exit 70", "verifier_failed"),
        ("exit 77", "verifier_failed"),
        ("echo '{\"valid\":\"true\"}'; exit 0", "verifier_failed"),
        ("echo '{\"valid\":1}'; exit 0", "verifier_failed"),
        ("echo '{\"valid\":true,\"valid\":true}'; exit 0", "verifier_failed"),
        ("echo '{\"valid\":true,\"key\":\"x\"}'; exit 0", "verifier_failed"),
        ("echo 'true'; exit 0", "verifier_failed"),
        ("echo 'valid: true'; exit 0", "verifier_failed"),
        ("head -c 100000 /dev/zero; exit 0", "verifier_failed"),
    ],
)
def test_every_other_answer_fails_closed(tmp_path, verify, reason) -> None:
    """MH-ENGINE-CHANNEL-007: any answer but exit 0 with a true boolean is a failed verification."""

    script = _fake_avault(tmp_path, verify=verify)

    assert _reason(lambda: _verifier(script).verify(**REQUEST)) == reason


@posix_only
@pytest.mark.parametrize(
    "verify",
    [
        # Never answers, with its output open and with it closed.
        "exec sleep 30",
        "exec 1>&-; exec sleep 30",
    ],
)
def test_an_avault_that_does_not_finish_in_time_is_stopped_and_fails_closed(tmp_path, verify) -> None:
    script = _fake_avault(tmp_path, verify=verify)
    started = time.monotonic()

    assert _reason(lambda: _verifier(script, timeout=2.0).verify(**REQUEST)) == "verifier_failed"
    assert time.monotonic() - started < 15


@posix_only
@pytest.mark.parametrize(
    ("version", "reason"),
    [
        ("0.1.9", "verifier_too_old"),
        ("0.1.8", "verifier_too_old"),
        ("0.1.10-rc.1", "verifier_too_old"),
        ("unknown", "verifier_too_old"),
        ("", "verifier_too_old"),
    ],
)
def test_an_avault_without_the_verify_verb_is_never_asked_to_verify(tmp_path, version, reason) -> None:
    script = _fake_avault(tmp_path, version=version)

    assert _reason(lambda: _verifier(script, version=version).verify(**REQUEST)) == reason
    assert not (tmp_path / "state" / "calls").exists()


@posix_only
@pytest.mark.parametrize("version", ["0.1.10", "0.1.11", "0.2.0", "1.0.0", "0.2.0-rc.1"])
def test_the_first_release_with_verify_and_every_later_one_is_accepted(tmp_path, version) -> None:
    _verifier(_fake_avault(tmp_path, version=version), version=version).verify(**REQUEST)


def test_a_missing_avault_is_a_failed_verification(tmp_path) -> None:
    def broken() -> str:
        raise RuntimeError("configuration unreadable")

    assert _reason(lambda: _verifier(None).verify(**REQUEST)) == "verifier_unavailable"
    assert _reason(lambda: _verifier(tmp_path / "absent").verify(**REQUEST)) == "verifier_unavailable"
    assert _reason(lambda: channel.AvaultVerifier(broken).verify(**REQUEST)) == "verifier_unavailable"
