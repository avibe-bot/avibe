"""Exercise both on-disk readers against one disposable Controller database."""

import json
import secrets
from dataclasses import replace
from types import SimpleNamespace

import pytest

from core import device_channel_release as release
from core.mobile_health_contract import MobileError
from storage import browser_channel_lifecycle as lifecycle, browser_publication as publication, device_registry
from storage.device_channel_registry import settings_writer
from tests.browser_publication_account import Account, BINDING, REPLACEMENT
from tests.fixtures import browser_publication_v1 as old
from tests.test_browser_channel_identity import (
    _ordered_publication, _publish, paired_config, synthetic_custody,  # noqa: F401
)
from vibe import browser_channel_identity as identity, browser_channel_setting as setting, browser_publication_recovery


def _old_start():
    # The v1 Controller allocates prior + 1 and writes its checkpoint before
    # the SQLite commit. Its reader and writer are the frozen release code.
    with settings_writer() as db:
        prior = lifecycle.controller_record(db)
        lifetime = lifecycle.ControllerLifetime(lifecycle.read(db), prior["number"] + 1, secrets.token_hex(16))
        old.start(db, prior, lifetime, existing_key=identity._key_path().exists())
        lifecycle._write_controller(db, lifetime, active=True)
    return lifetime


def _pending(monkeypatch, method):
    owner, first, account = _ordered_publication(monkeypatch)
    _publish(first)
    current = release.start_browser_controller() if method == "POST" else first

    def lost(config, verb, payload):
        result = account.request(config, verb, payload)
        if verb == method:
            raise TimeoutError
        return result

    monkeypatch.setattr(browser_publication_recovery, "request", lost)
    with pytest.raises(MobileError, match="verification_pending"):
        _publish(current, 19112)
    monkeypatch.setattr(browser_publication_recovery, "request", account.request)
    account.calls.clear()
    return owner, current, account


@pytest.mark.parametrize("method", ["PUT", "POST"])
@pytest.mark.parametrize("advance", [False, True])
def test_old_reader_cannot_destroy_or_authorize_pending_publication(paired_config, monkeypatch, method, advance):
    _, current, account = _pending(monkeypatch, method)
    journal = publication._read()
    assert journal.ack.binding_id == BINDING and (journal.put if method == "PUT" else journal.claim)
    evidence = publication._journal_path().read_bytes()
    receipt = identity._key_path().read_bytes()
    checkpoint = old._read()
    assert checkpoint.phase == "blocked" and checkpoint.account_binding == BINDING
    assert checkpoint.number == journal.high
    if advance:
        current = _old_start()
        assert old._read().number == current.number and old._read().account_binding == BINDING
    with pytest.raises(MobileError, match="pairing_required"):
        old.require(current)
    assert publication._journal_path().read_bytes() == evidence and not account.calls
    if advance:
        assert setting.read_settings().blocked == "publication_pairing_required"
        assert release.start_browser_controller() is None
        assert release.start_browser_controller() is None
        assert not release.browser_account_channel_available(generation=current)
        assert publication._journal_path().read_bytes() == evidence and identity._key_path().read_bytes() == receipt
        assert not account.calls
    else:
        observed = account.row
        successor = release.start_browser_controller()
        assert successor.number > journal.high and _publish(successor, 19113).binding_id == BINDING
        assert [verb for verb, _ in account.calls] == ["GET", "GET", "POST", "PUT"]
        assert account.calls[2][1]["expected"] == observed
        assert account.lease_writes[-1]["loopback_port"] == 19113


@pytest.mark.parametrize("file", ["v1", "v2"])
@pytest.mark.parametrize("damage", ["lost", "damaged", "replaced"])
def test_either_file_is_required_even_with_a_live_receipt(paired_config, monkeypatch, file, damage):
    owner, first, account = _ordered_publication(monkeypatch)
    _publish(first)
    path = publication._path() if file == "v1" else publication._journal_path()
    stale = path.read_bytes()
    _publish(first, 19112)
    if damage == "lost":
        path.unlink()
    elif damage == "damaged":
        path.write_bytes(b"invalid")
    else:
        path.write_bytes(stale)
    account.calls.clear()
    files = [publication._path(), publication._journal_path(), identity._key_path()]
    before = [p.read_bytes() if p.exists() else None for p in files]
    assert setting.read_settings().blocked == "publication_pairing_required"
    with pytest.raises(MobileError, match="pairing_required"):
        _publish(first)
    assert release.start_browser_controller() is None
    assert not release.browser_account_channel_available(generation=first)
    assert setting.save_choice(False, owner, expected_decision=first.id).closed
    assert not setting.save_choice(True, owner).enabled
    assert [p.read_bytes() if p.exists() else None for p in files] == before
    assert not account.calls


@pytest.mark.parametrize("cut", ["before_v2", "after_v2", "after_witness"])
def test_migration_crash_never_loses_the_old_binding_or_reuses_a_reservation(paired_config, monkeypatch, cut):
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    monkeypatch.setattr(release, "_browser_account_generation", None)
    owner = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
    first = setting.save_choice(True, owner).transition
    prior = lifecycle.ControllerLifetime(first, 7, "a" * 32)
    with settings_writer() as db:
        lifecycle._write_controller(db, prior, active=True)
    old._write(old.Checkpoint(first.scope, prior.number, prior.incarnation, None, "ready", BINDING))
    device_registry.retire_binding(first.scope[1], epoch=first.scope[2], now=1)
    cloud = paired_config.remote_access.vibe_cloud
    cloud.instance_secret, cloud.session_secret = "replacement-secret", "replacement-session"
    paired_config.save()
    assert setting.save_choice(True, owner).enabled
    release.configure_browser_channel_at_startup()
    account = Account(REPLACEMENT)
    monkeypatch.setattr(browser_publication_recovery, "request", account.request)
    write = publication.write_atomic

    def stop(path, data, **kwargs):
        assert kwargs["require_directory_sync"]
        if path == publication._journal_path() and cut == "before_v2":
            raise OSError("before journal")
        write(path, data, **kwargs)
        if path == publication._journal_path() and cut == "after_v2":
            raise OSError("before witness update")
        if path == publication._path() and cut == "after_witness" and publication._journal_path().exists():
            raise OSError("before SQLite commit")

    with monkeypatch.context() as fault:
        fault.setattr(publication, "write_atomic", stop)
        with pytest.raises(OSError):
            release.start_browser_controller()
    assert old._read().phase == "blocked" and old._read().account_binding == BINDING
    assert not account.calls
    if cut != "before_v2":
        assert json.loads(publication._journal_path().read_bytes())["high"] == 8
    successor = release.start_browser_controller()
    assert successor.number == (8 if cut == "before_v2" else 9)
    assert publication._read().replaced_binding == old._read().account_binding == BINDING
    assert _publish(successor).binding_id == REPLACEMENT
    assert [method for method, _ in account.calls] == ["GET", "PUT", "PUT"]
    assert old._read().account_binding == REPLACEMENT and old._read().phase == "blocked"


@pytest.mark.parametrize("evidence", [None, "key", "marker", "binding"])
def test_first_start_cut_off_before_its_journal_costs_no_new_binding(paired_config, monkeypatch, evidence):
    """Nothing was sent and no key made, so the next start goes on. With any sign that something was, it still does not."""
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    monkeypatch.setattr(release, "_browser_account_generation", None)
    owner = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
    assert setting.save_choice(True, owner).enabled
    release.configure_browser_channel_at_startup()
    account = Account()
    monkeypatch.setattr(browser_publication_recovery, "request", account.request)
    write = publication.write_atomic

    def stop(path, data, **kwargs):
        if path == publication._journal_path():
            raise OSError("lost first journal")
        write(path, data, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(publication, "write_atomic", stop)
        with pytest.raises(OSError):
            release.start_browser_controller()
    assert old._read().phase == "blocked" and not publication._journal_path().exists()
    assert not account.calls and not identity._key_path().exists()
    if evidence is None:
        assert setting.read_settings().blocked is None
        successor = release.start_browser_controller()
        assert successor.number == 2, "the number reserved before the crash is not used again"
        assert _publish(successor).binding_id == BINDING
        assert "POST" not in [method for method, _ in account.calls]
        # From here on the same loss is a real one: the account knows of a publication, and its proof is gone.
        publication._journal_path().unlink()
        account.calls.clear()
    elif evidence == "key":
        identity._key_path().write_text("{}")
    elif evidence == "marker":
        with settings_writer() as db:
            lifecycle._write_meta(db, publication._V2_MARKER, True)
    else:
        publication._write_witness(replace(publication._read(), account_binding=BINDING))
    assert release.start_browser_controller() is None
    assert setting.read_settings().blocked == "publication_pairing_required"
    assert not account.calls


@pytest.mark.parametrize("cut", ["prepared", "witness", "final"])
def test_interrupted_update_retains_intent_without_sending(paired_config, monkeypatch, cut):
    _, first, account = _ordered_publication(monkeypatch)
    _publish(first)
    receipt = identity._key_path().read_bytes()
    account.calls.clear()
    write = publication.write_atomic

    def stop(path, data, **kwargs):
        assert kwargs["require_directory_sync"]
        write(path, data, **kwargs)
        stage = "witness" if path == publication._path() else "prepared" if "prepare" in json.loads(data) else "final"
        if stage == cut:
            raise OSError("interrupted update")

    with monkeypatch.context() as fault:
        fault.setattr(publication, "write_atomic", stop)
        with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
            _publish(first, 19112)
    assert identity._key_path().read_bytes() == receipt and not account.calls
    assert old._read().phase == "blocked" and old._read().account_binding == BINDING
    pending = publication._read(pending=True)
    assert pending.put is not None and pending.ack.binding_id == BINDING
    successor = release.start_browser_controller()
    assert successor.number > first.number
    _publish(successor, 19113)
    assert [method for method, _ in account.calls] == ["GET", "POST", "PUT"]
    assert [body["loopback_port"] for body in account.lease_writes] == [19111, 19113]


def test_damaged_preparation_cannot_borrow_its_predecessor(paired_config, monkeypatch):
    _, first, account = _ordered_publication(monkeypatch)
    _publish(first)
    account.calls.clear()
    write = publication.write_atomic

    def interrupt(path, data, **kwargs):
        write(path, data, **kwargs)
        if path == publication._journal_path():
            raise OSError("before witness update")

    with monkeypatch.context() as fault:
        fault.setattr(publication, "write_atomic", interrupt)
        with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
            _publish(first, 19112)
    path = publication._journal_path()
    prepared = json.loads(path.read_bytes())
    assert prepared["put"] and prepared["prepare"]
    prepared["put"] = None
    path.write_text(json.dumps(prepared))
    assert setting.read_settings().blocked == "publication_pairing_required"
    assert release.start_browser_controller() is None
    assert not account.calls
