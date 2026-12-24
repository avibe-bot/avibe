"""Issue #5722 retirement and registration recovery across the persisted boundaries."""

import asyncio
from copy import deepcopy
import json

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from config.v2_config import V2Config, config_file_lock
from core import device_channel_release
from core.handlers import browser_channel
from core.mobile_health_contract import MobileError
from storage import device_registry
from storage.db import get_cached_sqlite_engine
from tests.test_binding_reset import paired_reset_base as paired_reset_base
from tests.browser_noise_peer import NoiseInitiator
from tests.test_browser_channel_identity import (
    _activate_snapshot_hold, _connect_http, _NoiseClient, _snapshot_call,
    account_socket as account_socket, link_assertion as link_assertion,
    paired_config as paired_config, synthetic_custody as synthetic_custody,
)
from tests.test_pairing_recovery import pairing_host as pairing_host
from vibe import api, binding_admission as gate, binding_reset as reset, browser_channel_identity as identity, remote_access
from vibe import browser_channel_custody as custody
from vibe import ui_browser_account_channel as transport_module
from vibe import connection_settings

_BINDING = "remote_access.retired_registry.v1:"
_EPOCH = "remote_access.retired_epoch.v1:"


def _retired(key):
    with get_cached_sqlite_engine().connect() as db:
        return db.exec_driver_sql("SELECT key FROM state_meta WHERE key = ?", (key,)).scalar() is not None


def _binding(config):
    return _BINDING + remote_access.device_binding(config)


def _epoch(config):
    return _EPOCH + identity.pairing_epoch(config)


def _publisher(monkeypatch, reply=None):
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    monkeypatch.setattr(remote_access, "_device_json_request", reply or (lambda *args, **kwargs: {
        "binding_id": "cloud-binding", "key_version": 1,
    }))


def _closed(call, *args):
    with pytest.raises(MobileError, match="instance_eligibility_unavailable"):
        call(*args)


def _refuse_helper(monkeypatch):
    monkeypatch.setattr(custody, "provision", lambda *args: pytest.fail("Retired pairing reached provisioning"))
    monkeypatch.setattr(custody, "respond", lambda *args: pytest.fail("Retired pairing reached handshake"))


def _start_pair():
    assert remote_access.pair("key_A", "https://backend.test")["ok"]
    return V2Config.load()


def test_T1_committed_retirement_excludes_old_receipt_before_replay(pairing_host, synthetic_custody, monkeypatch):
    prior = _start_pair()
    _publisher(monkeypatch)
    old = identity.register_browser_identity()
    transport = transport_module._HttpTransport(old, "https://fixture.test")
    peer = NoiseInitiator(custody.decode_field(old.public_key, 32))
    asyncio.run(transport.accept(peer.write_handshake()))
    with monkeypatch.context() as patch:
        def interrupted(*args, **kwargs):
            assert _retired(_binding(prior))
            raise OSError("fixture interruption before config publication")

        patch.setattr(connection_settings.journal, "for_binding_cutover", interrupted)
        assert remote_access.pair("key_B", "https://backend.test")["error"] == "pairing_save_failed_after_redeem"
    assert V2Config.load().remote_access.vibe_cloud.instance_id == prior.remote_access.vibe_cloud.instance_id
    with monkeypatch.context() as patch:
        _refuse_helper(patch)
        _closed(identity.load_registered_browser_identity)
        _closed(identity.register_browser_identity)
        _closed(identity.require_current_registration, old)
        _closed(old._respond, bytes(48))
        assert not identity.registration_allows(prior, old.binding_id, old.receipt_id)
        with pytest.raises(transport_module.InvalidBrowserTransport):
            asyncio.run(transport.require_live())
        assert transport.closed and transport.downlink.statistics().current_buffer_used == 0
    assert remote_access.pair("", "")["ok"]
    assert identity.register_browser_identity().public_key != old.public_key


def test_T2_failure_after_epoch_insert_rolls_back_the_entire_fence(pairing_host, synthetic_custody, monkeypatch):
    prior = _start_pair()
    _publisher(monkeypatch)
    old = identity.register_browser_identity()
    rollback_key = _epoch(prior)
    engine = get_cached_sqlite_engine()

    def fail_after_insert(conn, cursor, sql, parameters, context, many):
        if "INSERT" in sql and rollback_key in parameters:
            raise OSError("fixture failure after writing epoch in the transaction")

    event.listen(engine, "after_cursor_execute", fail_after_insert)
    try:
        assert remote_access.pair("key_B", "https://backend.test").get("error") == "pairing_save_failed_after_redeem"
    finally:
        event.remove(engine, "after_cursor_execute", fail_after_insert)
    assert not _retired(_binding(prior)) and not _retired(rollback_key)
    assert identity.pairing_epoch(V2Config.load()) == identity.pairing_epoch(prior)
    assert identity.load_registered_browser_identity().receipt_id == old.receipt_id


def _old_reset(config, phase):
    with gate.admitted("reset"), config_file_lock():
        record = reset._seal(config)
        device_registry.retire_binding(record["registry"], now=1)
        if phase == "artifacts":
            cleared = V2Config.load()
            cleared.remote_access.vibe_cloud = reset._blank(cleared.remote_access.vibe_cloud)
            cleared.save()
        reset._save({**record, "phase": phase})


def _assert_restore_is_closed(config):
    config.save()
    _closed(identity.register_browser_identity)


@pytest.mark.parametrize("damaged", [False, True])
def test_T3_old_clear_journal_fences_renamed_source_even_without_a_usable_slot(paired_reset_base, monkeypatch, damaged):
    config, _, _ = paired_reset_base
    config.remote_access.vibe_cloud.enabled = True
    config.save()
    if damaged:
        path = identity._key_path()
        path.write_bytes(b"damaged fixture")
        path.chmod(0o600)
    _old_reset(config, "artifacts")
    assert reset.resume() == {"state": "unpaired"}
    assert _retired(_binding(config)) and not _retired(_epoch(config))
    _publisher(monkeypatch)
    _refuse_helper(monkeypatch)
    _assert_restore_is_closed(config)
    config.remote_access.vibe_cloud.public_url = "https://before-rename.avibe.bot"
    _assert_restore_is_closed(config)
    config.remote_access.vibe_cloud.enabled = False
    _assert_restore_is_closed(config)
    assert not identity._key_path().exists()


def test_T4_old_clear_phase_backfills_epoch_before_publishing_unpaired_config(paired_reset_base, monkeypatch):
    config, _, _ = paired_reset_base
    _old_reset(config, "clear")
    assert not _retired(_epoch(config))
    assert reset.resume() == {"state": "unpaired"}
    assert _retired(_epoch(config))
    config.remote_access.vibe_cloud.enabled = True
    config.remote_access.vibe_cloud.session_secret = "fixture formerly rotated session"
    assert not _retired(_binding(config))
    _publisher(monkeypatch)
    _refuse_helper(monkeypatch)
    _assert_restore_is_closed(config)


@pytest.mark.parametrize("phase", ["retire", "clear"])
def test_T4_reset_stays_at_its_current_phase_when_the_fence_fails(paired_reset_base, monkeypatch, phase):
    config, _, _ = paired_reset_base
    if phase == "clear":
        _old_reset(config, "clear")
    else:
        with gate.admitted("reset"), config_file_lock():
            reset._seal(config)
    original = device_registry.retire_binding

    def fail_epoch(binding, *, now, **kwargs):
        if kwargs.get("epoch") == identity.pairing_epoch(config):
            raise OSError("fixture retirement unavailable")
        return original(binding, now=now, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(device_registry, "retire_binding", fail_epoch)
        with pytest.raises(OSError, match="fixture retirement unavailable"):
            reset.resume()
    assert reset._read()["phase"] == phase
    assert identity.pairing_epoch(V2Config.load()) == identity.pairing_epoch(config)
    assert not _retired(_epoch(config))
    assert reset.resume() == {"state": "unpaired"}
    assert _retired(_epoch(config))


@pytest.mark.parametrize("slot", [b"damaged fixture", b'{"private_key":"synthetic legacy only"}'])
def test_T5_reset_discards_opaque_slot_and_fences_same_epoch_variations(paired_reset_base, monkeypatch, slot):
    config, _, _ = paired_reset_base
    path = identity._key_path()
    path.write_bytes(slot)
    path.chmod(0o600)
    with gate.admitted("reset"), config_file_lock():
        reset._seal(config)
    assert reset.resume() == {"state": "unpaired"}
    assert not path.exists()
    _publisher(monkeypatch)
    _refuse_helper(monkeypatch)
    for changes in ({"public_url": "https://renamed.avibe.bot"}, {"session_secret": "fixture prior session"},
                    {"instance_kind": "organization"}):
        variant = deepcopy(config)
        variant.remote_access.vibe_cloud.enabled = True
        for key, value in changes.items():
            setattr(variant.remote_access.vibe_cloud, key, value)
        _assert_restore_is_closed(variant)


def test_T6_same_epoch_pairing_and_nondestructive_changes_stay_eligible(pairing_host, synthetic_custody, monkeypatch):
    config = _start_pair()
    _publisher(monkeypatch)
    public = identity.register_browser_identity().public_key
    epoch_key = _epoch(config)
    config.remote_access.vibe_cloud.enabled = False
    config.remote_access.vibe_cloud.session_secret = "fixture off rotation"
    config.save()
    _closed(identity.register_browser_identity)
    config.remote_access.vibe_cloud.enabled = True
    config.remote_access.vibe_cloud.public_url = "https://renamed.avibe.bot"
    config.remote_access.vibe_cloud.instance_kind = "organization"
    config.save()
    assert identity.register_browser_identity().public_key == public
    # Redeem a different code for the same device secret and issuer identity.
    assert remote_access.pair("key_same_epoch", "https://backend.test/")["ok"]
    current = V2Config.load()
    assert _epoch(current) == epoch_key and not _retired(epoch_key) and not _retired(_binding(current))
    assert identity.register_browser_identity().public_key == public


@pytest.mark.parametrize("denial", ["invalid_credential", "ineligible"])
def test_T6_hosted_denial_reopens_same_receipt_without_retirement(paired_reset_base, synthetic_custody, monkeypatch, denial):
    from vibe import binding_unbind

    config, _, _ = paired_reset_base
    config.remote_access.vibe_cloud.enabled = True
    config.save()
    _publisher(monkeypatch)
    prior = identity.register_browser_identity()
    with gate.admitted("reset"), config_file_lock():
        record = reset._seal(config)
        reset._save({**record, "schema": 2, "operation": "5b81d74b-ad22-42b3-9c20-f3eb2c2d11b9",
                     "phase": denial, "accepted": False, "was_requested": False, "root": binding_unbind.root_stamp()})
    _closed(identity.load_registered_browser_identity)
    assert reset.resume()["reason_code"] == denial
    assert not _retired(_binding(config)) and not _retired(_epoch(config))
    assert identity.register_browser_identity().receipt_id == prior.receipt_id


@pytest.mark.parametrize("blocked", ["hosted", "off"])
@pytest.mark.parametrize("reason", ["pairing_changed", "key_version_conflict"])
def test_T7_409_revokes_the_original_receipt_during_temporary_block(account_socket, monkeypatch, blocked, reason):
    state = account_socket
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        caller, hold_id = _activate_snapshot_hold(state, client)
        connection, = state.service._by_device.values()
        ticket = state.client.portal.call(state.service.issue_admission_ticket, connection.admission)
        old = identity.load_registered_browser_identity()
        configured = V2Config.load()

        def answer(*args, **kwargs):
            if blocked == "hosted":
                gate.reset_intent_path().write_text(json.dumps({"phase": "cloud"}))
            else:
                config = deepcopy(configured)
                config.remote_access.vibe_cloud.enabled = False
                config.save()
            raise remote_access.BackendRequestError(409, {"error": reason})

        with monkeypatch.context() as patch:
            _publisher(patch, answer)
            _closed(identity.register_browser_identity)
        gate.reset_intent_path().unlink(missing_ok=True)
        configured.save()
        _closed(identity.load_registered_browser_identity)
        renewed = identity.register_browser_identity()
        assert renewed.static_key == old.static_key and renewed.receipt_id != old.receipt_id
        with pytest.raises(MobileError):
            state.client.portal.call(state.service.attach, ticket)
        with pytest.raises(MobileError):
            state.client.portal.call(_snapshot_call, state, caller, hold_id)


@pytest.mark.parametrize("replace", [False, True])
def test_T8_409_does_not_clear_a_replaced_or_deleted_slot(paired_config, monkeypatch, replace):
    _publisher(monkeypatch)
    identity.register_browser_identity()
    before = identity._read_key()["active"]
    after = {**before, "binding_id": "replacement"} if replace else None

    def answer(*args, **kwargs):
        if replace:
            identity._write_key(after)
        else:
            identity._key_path().unlink()
        raise remote_access.BackendRequestError(409, {"error": "pairing_changed"})

    _publisher(monkeypatch, answer)
    _closed(identity.register_browser_identity)
    assert identity._read_key() == ({"active": after} if replace else None)


def test_T9_success_with_different_binding_during_block_clears_only_old_receipt(paired_config, monkeypatch):
    _publisher(monkeypatch)
    old = identity.register_browser_identity()

    def answer(*args, **kwargs):
        gate.reset_intent_path().write_text(json.dumps({"phase": "cloud"}))
        return {"binding_id": "changed", "key_version": 1}

    _publisher(monkeypatch, answer)
    _closed(identity.register_browser_identity)
    gate.reset_intent_path().unlink()
    _closed(identity.load_registered_browser_identity)
    _publisher(monkeypatch, lambda *args, **kwargs: {"binding_id": "changed", "key_version": 1})
    renewed = identity.register_browser_identity()
    assert renewed.binding_id == "changed" and renewed.static_key == old.static_key and renewed.receipt_id != old.receipt_id


def test_T10_failed_clear_retries_a_409_without_installing_a_receipt(paired_config, monkeypatch):
    _publisher(monkeypatch)
    old = identity.register_browser_identity()
    before = identity._key_path().read_bytes()

    def refuse(*args, **kwargs):
        raise remote_access.BackendRequestError(409, {"error": "pairing_changed"})

    _publisher(monkeypatch, refuse)
    with monkeypatch.context() as patch:
        def unwritable(*args, **kwargs):
            raise OSError("fixture disk unavailable")

        patch.setattr(identity, "write_atomic", unwritable)
        _closed(identity.register_browser_identity)
        assert identity._key_path().read_bytes() == before
        assert identity.load_registered_browser_identity().receipt_id == old.receipt_id
        _publisher(patch, lambda *args, **kwargs: {"binding_id": "changed", "key_version": 1})
        _closed(identity.register_browser_identity)
        assert identity._key_path().read_bytes() == before
    _closed(identity.register_browser_identity)
    _closed(identity.load_registered_browser_identity)


@pytest.mark.parametrize("failure", ["busy", "missing-table"])
def test_T11_retirement_query_failure_denies_every_browser_entry(paired_config, monkeypatch, failure):
    _publisher(monkeypatch)
    old = identity.register_browser_identity()
    engine = get_cached_sqlite_engine(read_only=True, binding_read=True)

    def fail_lookup(conn, cursor, sql, parameters, context, many):
        if "state_meta" in sql:
            raise OperationalError(sql, None, RuntimeError("fixture retirement index inaccessible"))

    if failure == "missing-table":
        with get_cached_sqlite_engine().begin() as db:
            db.exec_driver_sql("DROP TABLE state_meta")
    else:
        event.listen(engine, "before_cursor_execute", fail_lookup)
    try:
        _refuse_helper(monkeypatch)
        _closed(identity.load_registered_browser_identity)
        _closed(identity.register_browser_identity)
        _closed(identity.require_current_registration, old)
        _closed(old._respond, bytes(48))
        assert not identity.registration_allows(paired_config, old.binding_id, old.receipt_id)
    finally:
        if failure == "busy":
            event.remove(engine, "before_cursor_execute", fail_lookup)


def test_browser_scope_queries_both_retirement_keys_by_primary_key(paired_config):
    engine = get_cached_sqlite_engine(read_only=True, binding_read=True)
    queries = []

    def explain(conn, cursor, sql, parameters, context, many):
        if sql.startswith("SELECT") and "FROM state_meta" in sql:
            plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters).all()
            queries.append((parameters, [row[3] for row in plan]))

    event.listen(engine, "before_cursor_execute", explain)
    try:
        assert identity._scope(paired_config)[0] == identity.pairing_epoch(paired_config)
    finally:
        event.remove(engine, "before_cursor_execute", explain)
    (parameters, plan), = queries
    assert {_binding(paired_config), _epoch(paired_config)} <= set(parameters)
    assert len(plan) == 1 and "SEARCH state_meta USING" in plan[0] and "(key=?)" in plan[0]


def test_T12_replay_backfills_epoch_when_old_fence_already_exists(pairing_host, monkeypatch):
    prior = _start_pair()
    original = device_registry.retire_binding
    with monkeypatch.context() as patch:
        def old_writer(binding, *, now, **kwargs):
            original(binding, now=now)
            raise OSError("fixture pre-A2 interruption after registry fence")

        patch.setattr(device_registry, "retire_binding", old_writer)
        assert remote_access.pair("key_B", "https://backend.test")["error"] == "pairing_save_failed_after_redeem"
    assert _retired(_binding(prior)) and not _retired(_epoch(prior))
    assert remote_access.pair("", "")["ok"]
    assert _retired(_epoch(prior))


def test_T13_idle_ready_stream_detaches_without_a_new_post(account_socket, monkeypatch):
    monkeypatch.setattr(browser_channel, "ACCOUNT_RECHECK_LEAD", 0)
    state = account_socket
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        _activate_snapshot_hold(state, client)
        connection, = state.service._by_device.values()
        reads_before = state.authorization_reads
        device_registry.retire_binding(connection.admission.owner.binding, now=1)
        with pytest.raises(EOFError):
            client.receive(timeout=4)
        state.client.portal.call(asyncio.wait_for, connection.closed.wait(), 4)
        assert connection.id not in state.service._connections
        assert state.authorization_reads == reads_before


def test_pairing_retirement_ends_account_grants_even_while_browser_access_is_off(account_socket, monkeypatch):
    from sqlalchemy import select

    from storage.device_channel_registry import settings_writer
    from storage.models import browser_handover_successors

    state = account_socket
    with _connect_http(state) as stream:
        client = _NoiseClient(stream, state.key)
        _, hold_id = _activate_snapshot_hold(state, client)
        connection, = state.service._by_device.values()
    with settings_writer() as db:
        db.execute(browser_handover_successors.insert().values(
            hold_id=hold_id, definition_id="fixture-successor", reference="{}",
        ))
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", False)
    assert not device_channel_release.browser_account_channel_available()
    device_registry.retire_binding(connection.admission.owner.binding, now=1)
    assert browser_channel._read_grant(hold_id=hold_id)["ended_reason"] == "device_removed"
    with settings_writer() as db:
        assert db.scalar(select(browser_handover_successors.c.hold_id).where(
            browser_handover_successors.c.hold_id == hold_id,
        )) is None
