"""The first native authority read after a successful local API-key import; no engine or provider I/O."""

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from config import paths
from core.handlers.model_hub.native_gateway import NativeGateway
from core.handlers.model_hub.service import ModelHubError, V2ModelHubConfigStore
from core.services.settings import default_config
from tests.scenarios.model_hub.test_model_hub_migration_scenarios import _service, _write
from tests.test_model_hub_persisted_inventory import home  # noqa: F401 - guards process/keychain boundaries


@pytest.fixture
def import_case(home, tmp_path):
    _write(home / ".codex/auth.json", json.dumps({"OPENAI_API_KEY": "fixture-only"}))
    _write(home / ".codex/config.toml", 'model_provider="Fixture"\n[model_providers.Fixture]\n'
           'base_url="https://fixture.invalid/v1"\nwire_api="responses"\n')
    paths.ensure_data_dirs()
    default_config().save()
    service, _, adapter = _service(tmp_path, migration_home=home)
    service.store = V2ModelHubConfigStore()
    gateway = NativeGateway(SimpleNamespace(service=service))
    assert gateway._read_authority_config() is service.store.load()
    [item] = service.migration_scan()["items"]
    return service, adapter, gateway, item


@pytest.mark.parametrize("boundary", ["clean", "unrelated", "other_operation", "incomplete", "io_failure", "binding_changed"])
def test_copy_only_import_retires_only_its_committed_rollback_reservation(import_case, monkeypatch, boundary):
    service, adapter, gateway, item = import_case
    complete = service.migration_journal.complete

    def observed_complete(record):
        # The exposed handoff still has both its rollback record and live Source. Never remove it on intent alone.
        ref, = record["credentials"]
        assert any((e.source_id, e.credential_ref) == (ref["source_id"], ref["credential_ref"])
                   for e in service.revocations.list())
        if boundary == "unrelated":
            service.revocations.add(ref["source_id"], "other-ref")
            service.revocations.add("other-source", ref["credential_ref"])
        if boundary == "other_operation":
            service.revocations.remove(ref["source_id"], ref["credential_ref"])
            service.revocations.add(ref["source_id"], ref["credential_ref"], operation="revoke_api_key_credential")
        if boundary == "incomplete":
            raise OSError("fixture receipt not committed")
        complete(record)
        if boundary == "clean":
            owner = threading.get_ident()
            load, retire = service.store.load, service.revocations.retire_import_reservations
            config_readers = []

            def observe_read():
                config_readers.append(threading.get_ident())
                return load()

            def observe_retirement(pairs, **kwargs):
                worker = threading.get_ident()
                assert worker != owner, "journal retirement ran on the controller loop"
                assert config_readers == [worker], "the fresh binding read belongs to the same worker"
                assert service._mutation_lock.locked()
                return retire(pairs, **kwargs)

            monkeypatch.setattr(service.store, "load", observe_read)
            monkeypatch.setattr(service.revocations, "retire_import_reservations", observe_retirement)
        if boundary == "binding_changed":
            # A later config no longer owns this grant. Leave cleanup to canonical demand recovery.
            def rotate(config):
                config.sources[0].credential_ref = "cred_replacement"
                return True
            service.store.mutate(rotate)
        if boundary == "io_failure":
            def unavailable(_, **kwargs):
                raise OSError("fixture journal write unavailable")
            monkeypatch.setattr(service.revocations, "_write", unavailable)

    monkeypatch.setattr(service.migration_journal, "complete", observed_complete)

    if boundary == "incomplete":
        with pytest.raises(ModelHubError):
            asyncio.run(service.migration_apply([item["id"]], clean_api_keys=False))
    else:
        assert asyncio.run(service.migration_apply([item["id"]], clean_api_keys=False))["applied"] == 1
    source, = service.store.load().sources
    original = adapter.provisioned[0][2]
    expected = {(source.id, original)}
    if boundary == "clean":
        expected = set()
    elif boundary == "unrelated":
        expected = {(source.id, "other-ref"), ("other-source", original)}
    assert {(e.source_id, e.credential_ref) for e in service.revocations.list()} == expected
    assert not adapter.revoked
    if boundary == "clean":
        assert gateway._read_authority_config() is service.store.load()
    else:
        assert gateway._read_authority_config().value == "revocation_pending"


@pytest.mark.asyncio
async def test_cancel_during_retirement_keeps_durable_reservation(import_case, monkeypatch):
    from core.handlers.model_hub import state_file

    service, _, gateway, item = import_case
    loop = asyncio.get_running_loop()
    staged, release = asyncio.Event(), threading.Event()
    complete = service.migration_journal.complete
    write = state_file.write_atomic

    def after_receipt(record):
        complete(record)

        def pause_journal(path, data, *, before_replace=None):
            assert path == service.revocations.path

            def paused():
                loop.call_soon_threadsafe(staged.set)
                assert release.wait(5), "controller loop blocked during retirement"
                if before_replace is not None:
                    before_replace()

            write(path, data, before_replace=paused)

        monkeypatch.setattr(state_file, "write_atomic", pause_journal)

    monkeypatch.setattr(service.migration_journal, "complete", after_receipt)
    call = asyncio.create_task(service.migration_apply([item["id"]], clean_api_keys=False))
    try:
        await asyncio.wait_for(staged.wait(), 5)
        # Cancel the owner itself; merely disconnecting the RPC intentionally doesn't cancel a takeover.
        owner = service._migration_task
        owner.cancel()
        await asyncio.sleep(0)
        assert service._mutation_lock.locked() and not owner.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await call
    source, = service.store.load().sources
    pending, = service.revocations.list()
    assert (pending.source_id, pending.credential_ref, pending.operation) == (source.id, source.credential_ref, "revoke_credential")
    assert gateway._read_authority_config().value == "revocation_pending"
    assert not service._mutation_lock.locked() and "codex" not in service.migration_blocked_backends
