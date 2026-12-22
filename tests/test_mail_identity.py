"""Live pairing, registration races and private storage for the mail consumer."""

import json
import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from config.v2_config import V2Config
from core import private_fs
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from tests.test_pairing_recovery import pairing_host as pairing_host
from tests.test_private_fs import restore_windows_inheritance, widen
from tests.ui_server_test_helpers import _save_config
from vibe import binding_admission, mail_custody as custody, mail_identity as identity


def _slot(origin, instance, index):
    key = custody.encode_field(bytes([index]) * 32)
    return custody.MailSlot(origin, instance, key, key, key, custody.encode_field(bytes([index]) * 93))


@pytest.fixture
def synthetic_slots(monkeypatch, tmp_path):
    generated = []

    def provision(path, *, backend_origin, instance_id):
        slot = _slot(backend_origin, instance_id, len(generated) + 1)
        generated.append(slot)
        return slot

    monkeypatch.setattr(custody, "provision", provision)
    monkeypatch.setattr(custody, "prepare_verified_avault_launch", lambda **kw: pytest.fail("unexpected helper"))
    try:
        yield generated
    finally:
        restore_windows_inheritance(tmp_path)


@pytest.fixture
def paired(tmp_path, monkeypatch, synthetic_slots):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path, paired=True)
    ensure_sqlite_state()
    assert identity.mail_key_path() == tmp_path / "state/mail-key.json"
    return config, synthetic_slots


def _installed():
    return identity.install_candidate(identity.create_candidate())


@pytest.mark.parametrize("state", ["current", "candidate", "both", "cleared"])
def test_real_pair_to_different_instance_requires_consent_only_for_nonempty_slots(pairing_host, synthetic_slots, state):
    from vibe import remote_access

    assert remote_access.pair("key_A", "https://backend.test")["ok"]
    stale_config = V2Config.load()
    old = identity.create_candidate() if state == "candidate" else _installed()
    if state == "both":
        old = identity.create_candidate()
    assert old.scope.instance_id == "inst_A"
    if state == "cleared":
        identity.clear_current(old)
    path = identity.mail_key_path()
    before = path.read_bytes()
    assert remote_access.pair("key_B", "https://backend.test")["ok"]
    live_config = V2Config.load()
    if state == "cleared":
        live = identity.read_snapshot()
        with pytest.raises(identity.MailStateConflictError):
            identity.retire_foreign_slot()
        assert path.read_bytes() == before
    else:
        expected_slot = old.current or old.candidate
        assert expected_slot is not None
        for action in (identity.read_snapshot, identity.create_candidate):
            with pytest.raises(identity.MailForeignSlotError) as exc:
                action()
            err = exc.value
            assert (err.backend_origin, err.instance_id, err.key_id) == (
                "https://backend.test", "inst_A", expected_slot.key_id,
            )
            for secret_or_meta in (err.backend_origin, err.instance_id, err.key_id, expected_slot.sealed_slot):
                assert secret_or_meta not in str(err) and secret_or_meta not in repr(err)
        with pytest.raises(identity.MailStateConflictError):
            identity.clear_current(old)
        with pytest.raises(identity.MailStateConflictError):
            identity.retire_foreign_slot(config=stale_config)
        assert path.read_bytes() == before and len(synthetic_slots) == (2 if state == "both" else 1)
        live = identity.retire_foreign_slot(config=live_config)
        assert live == identity.read_snapshot()
        assert json.loads(path.read_bytes())["instance_id"] == "inst_B"
    assert live.scope.instance_id == "inst_B" and live.current is live.candidate is None
    pending = identity.create_candidate()
    assert pending.candidate.instance_id == "inst_B" and pending.current is None
    with pytest.raises(identity.MailStateConflictError):
        identity.retire_foreign_slot()
    assert identity.read_snapshot() == pending


def test_candidate_lifecycle_never_persists_proof_or_replaces_on_unresolved_outcome(paired, monkeypatch):
    config, generated = paired
    path = identity.mail_key_path()
    with get_cached_sqlite_engine().connect() as db:
        empty = identity.read_snapshot(config=config, db=db)
    assert empty.current is empty.candidate is None and not path.exists()
    pending = identity.create_candidate(config=config)
    assert pending.current is None and pending.candidate == generated[0]
    assert pending == identity.read_snapshot() and pending.revision != empty.revision
    stored = path.read_bytes()
    assert stored.isascii() and len(stored) <= 16_384
    assert json.loads(stored) == {"schema": 1, "backend_origin": "https://backend.test", "instance_id": "inst_123",
                                  "current": None, "candidate": generated[0].to_wire()}
    assert private_fs.is_private(path, path.lstat().st_mode)
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert pending.scope.pairing_epoch not in repr(pending) and generated[0].sealed_slot not in repr(pending)
    with pytest.raises(identity.MailCandidateExistsError):
        identity.create_candidate()
    assert len(generated) == 1
    calls = []

    def attest(helper, slot):
        calls.append(slot)
        assert slot.to_wire() in json.loads(path.read_bytes()).values()
        return custody.encode_field(bytes([61]) * 64)

    monkeypatch.setattr(custody, "attest", attest)
    for _ in range(2):
        proof = identity.attest_snapshot(pending)
        assert proof.encode() not in path.read_bytes() == stored
    active = identity.install_candidate(pending)
    assert active.current == generated[0] and active.candidate is None
    assert identity.attest_snapshot(active, target="current") == proof
    assert calls == [generated[0]] * 3 and b'"proof"' not in path.read_bytes()
    rotating = identity.create_candidate()
    assert rotating.current == generated[0] and rotating.candidate == generated[1]
    with pytest.raises(identity.MailStateConflictError):
        identity.clear_current(rotating)
    restored = identity.drop_candidate(rotating)
    assert restored == identity.read_snapshot() == active
    cleared = identity.clear_current(restored)
    assert cleared == identity.read_snapshot() and cleared.current is cleared.candidate is None
    assert json.loads(path.read_bytes())["current"] is None


def test_two_creators_serialize_without_blocking_pairing_reads(paired, monkeypatch):
    _, generated = paired
    original = custody.provision
    entered, release = threading.Event(), threading.Event()

    def pause(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(custody, "provision", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(identity.create_candidate)
        assert entered.wait(5)
        try:
            assert identity.read_snapshot().candidate is None
            second = pool.submit(identity.create_candidate)
        finally:
            release.set()
        assert first.result(timeout=5).candidate is not None
        with pytest.raises(identity.MailCandidateExistsError):
            second.result(timeout=5)
    assert len(generated) == 1


def test_compare_and_swap_checks_revision_and_both_slots(paired):
    active = _installed()
    pending = identity.create_candidate()
    path = identity.mail_key_path()
    before = path.read_bytes()
    for stale in (replace(pending, revision="0" * 64), replace(pending, current=None),
                  replace(pending, candidate=active.current)):
        with pytest.raises(identity.MailStateConflictError):
            identity.install_candidate(stale)
    with pytest.raises(identity.MailStateConflictError):
        identity.clear_current(active)
    assert path.read_bytes() == before
    replacement = identity.install_candidate(pending)
    committed = path.read_bytes()
    for action in (identity.drop_candidate, identity.install_candidate, identity.attest_snapshot):
        with pytest.raises(identity.MailStateConflictError):
            action(pending)
    with pytest.raises(identity.MailStateConflictError):
        identity.clear_current(active)
    assert path.read_bytes() == committed and identity.read_snapshot() == replacement


@pytest.mark.parametrize("field", ["instance_secret", "session_secret"])
def test_repair_fences_old_users_but_preserves_slot(paired, field):
    config, _ = paired
    active = _installed()
    before = identity.mail_key_path().read_bytes()
    fresh = V2Config.load()
    setattr(fresh.remote_access.vibe_cloud, field, "synthetic-replacement")
    fresh.save()
    with pytest.raises(identity.MailStateConflictError):
        identity.read_snapshot(config=config)
    with pytest.raises(identity.MailStateConflictError):
        identity.clear_current(active)
    with pytest.raises(identity.MailStateConflictError):
        identity.open_letter(active, addressed_key_id=active.current.key_id, letter=None, config=config)
    after = identity.read_snapshot()
    assert after.current == active.current and after.revision != active.revision
    assert after.scope != active.scope and identity.mail_key_path().read_bytes() == before


@pytest.mark.parametrize("field,value", [("instance_id", "another"), ("backend_url", "https://another.test"),
                                         ("backend_url", "https://backend.test/not-root"), ("instance_id", "bad.id"),
                                         ("backend_url", "https://BACKEND.test"), ("backend_url", "https://backend.test:443"),
                                         ("instance_secret", ""), ("enabled", False)])
def test_live_identity_change_or_missing_credentials_cannot_replace_existing_file(paired, field, value):
    config, generated = paired
    _installed()
    before = identity.mail_key_path().read_bytes()
    setattr(config.remote_access.vibe_cloud, field, value)
    config.save()
    with pytest.raises(identity.MailIdentityUnavailableError):
        identity.create_candidate()
    assert identity.mail_key_path().read_bytes() == before and len(generated) == 1


def test_retirement_and_reset_refuse_admission_before_provision(paired):
    _, generated = paired
    snapshot = identity.read_snapshot()
    marker = binding_admission.reset_intent_path()
    marker.touch()
    with pytest.raises(identity.MailIdentityUnavailableError):
        identity.create_candidate()
    marker.unlink()
    from storage import device_registry

    device_registry.retire_binding(snapshot.scope.device_binding, epoch=snapshot.scope.pairing_epoch, now=1)
    with pytest.raises(identity.MailIdentityUnavailableError):
        identity.create_candidate()
    assert not generated and not identity.mail_key_path().exists()


def _symlink(link, target, *, directory=False):
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege unavailable")
        raise


def test_symlink_lock_is_not_opened_or_truncated(paired, tmp_path):
    _, generated = paired
    target = tmp_path / "unrelated"
    target.write_bytes(b"untouched")
    _symlink(identity.mail_key_path().with_suffix(".lock"), target)
    with pytest.raises(identity.MailIdentityUnavailableError):
        identity.create_candidate()
    assert target.read_bytes() == b"untouched" and not generated


@pytest.mark.parametrize("change", ["epoch", "file"])
def test_provision_rechecks_pairing_and_disk_before_publication(paired, monkeypatch, change):
    config, _ = paired
    active = _installed()
    old = identity.mail_key_path().read_bytes()
    original = custody.provision

    def race(*args, **kwargs):
        if change == "epoch":
            config.remote_access.vibe_cloud.instance_secret = "changed"
            config.save()
        else:
            identity.clear_current(active)
        return original(*args, **kwargs)

    monkeypatch.setattr(custody, "provision", race)
    with pytest.raises(identity.MailStateConflictError):
        identity.create_candidate()
    assert identity.read_snapshot().candidate is None
    assert (identity.mail_key_path().read_bytes() == old) == (change == "epoch")


def test_attest_and_seal_discard_an_inflight_result_on_slot_change(paired, monkeypatch):
    active = _installed()
    pending = identity.create_candidate()

    def attest(helper, slot):
        assert slot == pending.candidate
        identity.drop_candidate(pending)
        return "do-not-release"

    monkeypatch.setattr(custody, "attest", attest)
    with pytest.raises(identity.MailStateConflictError):
        identity.attest_snapshot(pending)

    def seal(helper, *, slot, **kwargs):
        assert slot == active.current
        identity.clear_current(active)
        return "do-not-release"

    monkeypatch.setattr(custody, "seal", seal)
    key = active.current.seal_key
    with pytest.raises(identity.MailStateConflictError):
        identity.seal_letter(active, recipient=custody.MailRecipient("receiver", key, key, key),
                             letter_id="aabbccdd-1234-4e56-9a87-0123456789ab", content=b"synthetic")


def test_identity_requires_one_explicit_letter_before_invoking_custody(paired, monkeypatch):
    active = _installed()
    calls = []

    def open_letter(*args, **kwargs):
        calls.append(kwargs)
        return custody.MailOpenRejected()

    monkeypatch.setattr(custody, "open_letter", open_letter)
    for arguments in ({}, {"letter": None, "raw_letter_json": "null"}, {"raw_letter_json": bytearray()},
                      {"raw_letter_json": memoryview(b"{}")}, {"raw_letter_json": {}}):
        with pytest.raises(TypeError):
            identity.open_letter(active, addressed_key_id=active.current.key_id, **arguments)
    assert not calls
    assert identity.open_letter(active, addressed_key_id=active.current.key_id, letter=None) == custody.MailOpenRejected()
    assert calls[0]["letter"] is None


@pytest.mark.parametrize("change", ["rotate", "reset", "epoch"])
def test_open_only_current_and_withhold_both_content_and_disposition_on_change(paired, monkeypatch, change):
    config, _ = paired
    _installed()
    pending = identity.create_candidate()
    calls = []

    def open_letter(helper, *, slot, **kwargs):
        calls.append(slot)
        if change == "rotate":
            identity.install_candidate(pending)
            return custody.MailOpenRejected()
        if change == "reset":
            binding_admission.reset_intent_path().touch()
        else:
            config.remote_access.vibe_cloud.instance_secret = "changed"
            config.save()
        return custody.MailOpenOpened(1, "sender", slot.seal_key, slot.sign_key, slot.key_id, b"do not release")

    monkeypatch.setattr(custody, "open_letter", open_letter)
    for key in (pending.candidate.key_id, None):
        with pytest.raises(custody.MailAddressingMismatchError):
            identity.open_letter(pending, addressed_key_id=key, letter=None)
    assert not calls
    with pytest.raises(identity.MailStateConflictError):
        identity.open_letter(pending, addressed_key_id=pending.current.key_id, letter=None)
    assert calls == [pending.current]


@pytest.mark.parametrize("damage", ["corrupt", "large", "duplicate", "missing", "proof", "slot_proof", "loose",
                                    "symlink", "hardlink", "duplicate_id", "bad_schema", "bad_slot", "other_origin",
                                    "other_id", "file_origin", "file_id", "foreign_bad_slot", "foreign_invalid_origin"])
def test_invalid_snapshots_are_never_treated_as_uninitialized(paired, damage):
    _, generated = paired
    active = _installed()
    path = identity.mail_key_path()
    data = json.loads(path.read_bytes())
    if damage == "loose":
        widen(path)
    elif damage == "symlink":
        moved = path.rename(path.with_suffix(".old"))
        _symlink(path, moved)
    elif damage == "hardlink":
        os.link(path, path.with_suffix(".link"))
    elif damage == "large":
        path.write_bytes(path.read_bytes().ljust(16_385))
    elif damage == "corrupt":
        path.write_bytes(b"{")
    elif damage == "duplicate":
        path.write_bytes(path.read_bytes().replace(b'{"schema":1', b'{"schema":1,"schema":1'))
    else:
        if damage == "missing":
            del data["candidate"]
        elif damage == "proof":
            data["proof"] = "never persisted"
        elif damage == "slot_proof":
            data["current"]["proof"] = "never persisted"
        elif damage == "duplicate_id":
            data["candidate"] = data["current"]
        elif damage == "bad_schema":
            data["schema"] = True
        elif damage == "bad_slot":
            data["current"]["sealed_slot"] = active.current.sealed_slot[:-1]
        elif damage == "other_origin":
            data["current"]["backend_origin"] = "https://other.test"
        elif damage == "other_id":
            data["current"]["instance_id"] = "other"
        elif damage == "file_origin":
            data["backend_origin"] = "https://other.test"
        elif damage == "file_id":
            data["instance_id"] = "other"
        elif damage == "foreign_bad_slot":
            data["instance_id"] = data["current"]["instance_id"] = "other"
            data["current"]["sealed_slot"] = "invalid"
        elif damage == "foreign_invalid_origin":
            data.update(backend_origin="https://BAD.test", current=None)
        path.write_text(json.dumps(data))
    before = path.read_bytes()
    for operation in (identity.read_snapshot, identity.create_candidate, identity.retire_foreign_slot):
        with pytest.raises(identity.MailIdentityUnavailableError) as exc:
            operation()
        assert type(exc.value) is identity.MailIdentityUnavailableError
    assert path.read_bytes() == before and len(generated) == 1


def test_symlinked_state_directory_is_not_a_mail_store(paired, tmp_path, monkeypatch):
    _installed()
    link = tmp_path / "redirected-state"
    _symlink(link, identity.mail_key_path().parent, directory=True)
    monkeypatch.setattr(identity, "get_state_dir", lambda: link)
    for operation in (identity.read_snapshot, identity.create_candidate, identity.retire_foreign_slot):
        with pytest.raises(identity.MailIdentityUnavailableError):
            operation()


def test_inode_swap_between_lstat_and_open_is_rejected(paired, monkeypatch):
    _installed()
    path = identity.mail_key_path()
    replacement = path.rename(path.with_suffix(".other"))
    _installed()
    private = identity._private

    def swap(target, info, fd=None):
        ok = private(target, info, fd)
        if fd is None:
            replacement.replace(path)
        return ok

    monkeypatch.setattr(identity, "_private", swap)
    with pytest.raises(identity.MailIdentityUnavailableError):
        identity.read_snapshot()
    assert not replacement.exists()


@pytest.mark.parametrize("foreign", [False, True])
def test_publication_rechecks_exact_bytes_after_staging(paired, monkeypatch, foreign):
    config, _ = paired
    active = _installed()
    if foreign:
        config.remote_access.vibe_cloud.instance_id = "new-instance"
        config.save()
    path = identity.mail_key_path()
    changed = path.read_bytes() + b" "  # equivalent decoded state, different snapshot
    fsync = os.fsync

    def race(fd):
        fsync(fd)
        if list(path.parent.glob(".mail-key.json.*.tmp")):
            path.write_bytes(changed)

    monkeypatch.setattr(os, "fsync", race)
    with pytest.raises(identity.MailStateConflictError):
        if foreign:
            identity.retire_foreign_slot()
        else:
            identity.clear_current(active)
    assert path.read_bytes() == changed
    assert not list(path.parent.glob(".mail-key.json.*.tmp"))
