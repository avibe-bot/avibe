"""Actual signed admissions and Store owner ordering, without a listener."""
import pytest

from tests.test_device_pairing_v2 import Device, fingerprint_of, plugin  # noqa: F401


def signed(store, board):
    counter, signature = board.sign("ws", board.public)
    admitted = store.admit(fingerprint=board.fingerprint, public_key=board.public,
                           counter=counter, signature=signature)
    assert admitted["counter"] == counter
    return admitted


def test_signed_counter_not_completion_order_selects_current_owner(tmp_path):
    from avibe_device.continuity import verified_revision
    from avibe_device.v2 import BindingGate, PairingError, Store

    store = Store(tmp_path)
    board = Device(fingerprint_of(tmp_path))
    store.redeem(board.claim(store, {})["code"], "main")
    older, newer = signed(store, board), signed(store, board)
    first, second = BindingGate(store, older), BindingGate(store, newer)
    with store._locked():
        revision = verified_revision(store.path, store._read())
    second.activate("newer-epoch")
    with pytest.raises(PairingError, match="unauthorized"):
        first.activate("late-older-epoch")
    assert second.active(second.generation)
    # Admission of a higher counter is not a successful hello/managed open.
    failed = signed(store, board)
    assert failed["counter"] > newer["counter"]
    assert second.active(second.generation)
    newest = BindingGate(store, signed(store, board))
    with store._locked():
        store._activate_locked(newest.admitted, "managed-epoch")
        assert verified_revision(store.path, store._read()) == revision
    newest.adopt("managed-epoch")
    assert newest.active(newest.generation) and not second.active(second.generation)
    with pytest.raises(PairingError, match="binding_changed"):
        second.adopt("newer-epoch")


def test_retarget_revokes_active_epoch_and_unfinished_authenticated_candidates(tmp_path):
    from avibe_device.v2 import BindingGate, PairingError, Store

    store = Store(tmp_path)
    board = Device(fingerprint_of(tmp_path))
    store.redeem(board.claim(store, {})["code"], "main")
    owner = BindingGate(store, signed(store, board))
    owner.activate("active")
    candidate = BindingGate(store, signed(store, board))
    store.set_bot("main", running=False)
    assert owner.active(owner.generation)
    store.set_bot("other", running=False)
    assert not owner.active(owner.generation)
    store.set_bot("main", running=False)
    assert not owner.active(owner.generation)
    with pytest.raises(PairingError, match="unauthorized"):
        candidate.activate("stale-after-aba")
    current = BindingGate(store, signed(store, board))
    current.activate("current")
    assert current.active(current.generation)
    store.unpair(current.binding_id)
    assert not current.active(current.generation)
    another = Device(board.fingerprint)
    store.redeem(another.claim(store, {})["code"], "main")
    replacement = BindingGate(store, signed(store, another))
    replacement.activate("paired-again")
    assert replacement.active(replacement.generation)
    assert not current.active(current.generation)


def test_unsupported_witness_links_do_not_break_signed_connection_ownership(tmp_path, monkeypatch):
    import os
    from avibe_device.continuity import verified_revision
    from avibe_device.v2 import BindingGate, Store

    store = Store(tmp_path)
    board = Device(fingerprint_of(tmp_path))
    store.redeem(board.claim(store, {})["code"], "main")
    def unsupported(*args):
        raise OSError("fixture: hard links unsupported")
    monkeypatch.setattr(os, "link", unsupported)
    gate = BindingGate(store, signed(store, board))
    gate.activate("voice-only")
    assert gate.active(gate.generation)
    signed(store, board)  # Abandoned candidate must not disturb it.
    assert gate.active(gate.generation)
    with store._locked():
        assert verified_revision(store.path, store._read()) is None
