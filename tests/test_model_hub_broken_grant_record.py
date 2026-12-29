"""Signing in to a subscription while some stored credential record has broken contents."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from config.v2_config import ModelHubModelConfig, ModelHubSourceConfig, ModelHubSourceStateConfig
from core.handlers.model_hub.oauth import OAuthFlowState
from core.handlers.model_hub.service import ModelHubError
from tests.test_model_hub_runtime import _binding
from tests.test_model_hub_system_secrets import _record, _storage_adapter, custody  # noqa: F401
from tests.test_model_hub_unreadable_credential import ADDED, DAMAGED, GOOD, hub  # noqa: F401
from vibe.model_hub_runtime.client import EngineClient
from vibe.model_hub_runtime.state import EngineCredentialStorageError, EngineStateError


def test_a_broken_record_does_not_stop_another_subscription_from_signing_in(custody):  # noqa: F811
    broken = custody.bind_oauth_credential(DAMAGED, "anthropic", "claude-broken.json")
    other = custody.bind_oauth_credential(GOOD, "openai", "codex-other.json")
    custody.write_oauth_auth_file("claude-fresh.json", {"type": "claude"})
    _record(custody, broken).write_text("{not-json")

    assert custody.oauth_credential_ref("codex-other.json") == other
    assert custody.bind_oauth_credential(GOOD, "openai", "codex-other.json") == other
    fresh = custody.bind_oauth_credential(ADDED, "anthropic", "claude-fresh.json")
    assert custody.credential_metadata(fresh)["source_id"] == ADDED
    assert _record(custody, broken).read_text() == "{not-json"


@pytest.mark.parametrize("damage", ["{not-json", "{}", None], ids=["broken", "hollow", "missing"])
@pytest.mark.parametrize("address", ["owner", "stranger", None], ids=["owner", "stranger", "no_file"])
def test_a_grant_whose_record_is_broken_is_not_given_to_another_source(custody, address, damage):  # noqa: F811
    """The record that named the owner is gone. The address inside the file may still name it; if not, nobody guesses."""
    broken = custody.bind_oauth_credential(DAMAGED, "anthropic", "claude-account.json")
    custody.sync_sources([_binding(
        broken, source_id=DAMAGED, vendor="anthropic", protocol="anthropic", base_url=None,
        allowed_origins=("claude",),
    )])
    prefix = custody.get_source(DAMAGED).prefix
    if address:
        custody.write_oauth_auth_file(
            "claude-account.json", {"type": "claude", "prefix": prefix if address == "owner" else "avibe-gone"},
        )
    _record(custody, broken).write_text(damage) if damage else _record(custody, broken).unlink()

    refusal = "already bound to another source" if address == "owner" else "owner is not known"
    with pytest.raises(EngineStateError, match=refusal):
        custody.bind_oauth_credential(GOOD, "anthropic", "claude-account.json")
    if address == "owner":
        again = custody.bind_oauth_credential(DAMAGED, "anthropic", "claude-account.json")
        assert again != broken and custody.credential_metadata(again)["prefix"] == prefix


def test_a_record_that_cannot_be_read_just_now_still_stops_a_sign_in(custody, monkeypatch):  # noqa: F811
    busy = custody.bind_oauth_credential(DAMAGED, "anthropic", "claude-busy.json")
    custody.write_oauth_auth_file("claude-fresh.json", {"type": "claude"})
    read_text = Path.read_text

    def refuse(path, *args, **kwargs):
        if path == _record(custody, busy):
            raise PermissionError(13, "busy")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", refuse)
    with pytest.raises(EngineStateError, match="invalid engine state file"):
        custody.bind_oauth_credential(GOOD, "anthropic", "claude-fresh.json")


def _subscription(ref):
    return ModelHubSourceConfig(
        id=DAMAGED, kind="subscription", vendor="anthropic", display_name="Hub subscription",
        protocol="anthropic", supply_channel="hub", billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id="claude-opus-4-6", provenance="discovered")], credential_ref=ref,
    )


async def _sign_in_again(custody, service, adapter):  # noqa: F811
    flow_id = (await service.reauth_source(DAMAGED, {"acknowledge_irreversible": True}))["flow"]["flow_id"]
    custody.write_oauth_auth_file("new-account.json", {"type": "claude"})
    replacement = custody.bind_oauth_credential(DAMAGED, "anthropic", "new-account.json")
    adapter.flows[flow_id] = OAuthFlowState(
        **{**adapter.flows[flow_id].__dict__, "state": "success", "credential_ref": replacement}
    )
    return flow_id, replacement


@pytest.mark.parametrize("saved", [True, False], ids=["saved", "cannot_be_saved"])
def test_signing_in_again_retires_a_broken_record_only_once_its_replacement_is_saved(
    custody, tmp_path, saved,  # noqa: F811
):
    from tests.test_model_hub_api import _refresh_fixture_routes, _service

    adapter = _storage_adapter(custody)
    refused = set()

    async def sync_custody(bindings):
        if refused & {binding.credential_ref for binding in bindings}:
            raise EngineCredentialStorageError("credential_storage_unavailable")
        await asyncio.to_thread(custody.sync_sources, bindings)

    adapter.sync_sources = sync_custody
    service, store, _adapter = _service(tmp_path / "service", adapter)

    async def scenario():
        broken = custody.bind_oauth_credential(DAMAGED, "anthropic", "old-account.json")
        store.config.sources.append(_subscription(broken))
        _refresh_fixture_routes(store.config)
        _record(custody, broken).write_text("{not-json")

        flow_id, replacement = await _sign_in_again(custody, service, adapter)
        if saved:
            await service.oauth_status(flow_id)
            assert [source.credential_ref for source in store.config.sources] == [replacement]
            assert not _record(custody, broken).exists()
        else:
            refused.add(replacement)
            with pytest.raises(ModelHubError):
                await service.oauth_status(flow_id)
            assert [source.credential_ref for source in store.config.sources] == [broken]
            assert _record(custody, broken).read_text() == "{not-json"
            assert not _record(custody, replacement).exists()
            custody.write_oauth_auth_file("codex-other.json", {"type": "codex"})
            other = custody.bind_oauth_credential(GOOD, "openai", "codex-other.json")
            assert json.loads(_record(custody, other).read_text())["source_id"] == GOOD
        assert service.revocations.list() == []

    asyncio.run(scenario())


@pytest.mark.reap_processes
def test_a_sign_in_over_a_broken_record_is_applied_while_the_engine_still_lists_the_old_grant(hub, monkeypatch):  # noqa: F811
    supervisor, store, adapter = hub

    def binding(ref):
        return _binding(
            ref, source_id=DAMAGED, vendor="anthropic", protocol="anthropic", base_url=None, allowed_origins=("claude",),
        )

    broken = store.bind_oauth_credential(DAMAGED, "anthropic", "claude-account.json")
    store.sync_sources([binding(broken)])
    prefix = store.get_source(DAMAGED).prefix
    store.write_oauth_auth_file("claude-account.json", {"type": "claude", "prefix": prefix})
    supervisor.ensure_running()
    listed = EngineClient.list_model_names
    monkeypatch.setattr(
        EngineClient, "list_model_names", lambda self, **kw: {**listed(self, **kw), f"{prefix}/model-a": "model-a"},
    )
    monkeypatch.setattr("vibe.model_hub_runtime.supervisor.MODEL_HUB_CONFIG_RELOAD_TIMEOUT_SECONDS", 1.0)
    _record(store, broken).write_text("{not-json")
    again = store.bind_oauth_credential(DAMAGED, "anthropic", "claude-account.json")

    asyncio.run(adapter.sync_sources([binding(again)]))
    assert store.get_source(DAMAGED).credential_ref == again
    # Taking either record back leaves the grant file the other one still needs.
    asyncio.run(adapter.revoke_credential(broken))
    assert not _record(store, broken).exists() and (store.auth_dir / "claude-account.json").exists()


def _inventory(*names):
    return [SimpleNamespace(name=name, identity=name) for name in names]


@pytest.mark.parametrize("damage", ["{not-json", "{}"], ids=["broken", "hollow"])
def test_an_account_whose_record_is_broken_still_counts_as_taken(hub, damage):  # noqa: F811
    _supervisor, store, adapter = hub
    broken = store.bind_oauth_credential(DAMAGED, "anthropic", "claude-account.json")
    store.sync_sources([_binding(
        broken, source_id=DAMAGED, vendor="anthropic", protocol="anthropic", base_url=None, allowed_origins=("claude",),
    )])
    store.write_oauth_auth_file("claude-account.json", {"type": "claude", "prefix": store.get_source(DAMAGED).prefix})
    store.write_oauth_auth_file("claude-new.json", {"type": "claude"})
    _record(store, broken).write_text(damage)
    records = _inventory("claude-account.json", "claude-new.json")

    def foreign(source_id, *existing):
        flow = SimpleNamespace(
            source_id=source_id, vendor="anthropic", before_auth_fingerprints=dict.fromkeys(existing, "seen"),
        )
        return adapter._foreign_bound_identities(records, flow)

    assert foreign(GOOD, "claude-account.json") == {"claude-account.json"}
    assert foreign(DAMAGED, "claude-account.json") == set()
    # A file that was there before this sign-in and names nobody may be the broken record's: it counts as taken.
    assert foreign(GOOD, "claude-account.json", "claude-new.json") == {"claude-account.json", "claude-new.json"}
    assert foreign(DAMAGED, "claude-account.json", "claude-new.json") == set()


@pytest.mark.parametrize("take_back", ["revoke_credential", "cleanup_orphaned_oauth_material"])
def test_giving_up_a_sign_in_over_a_broken_record_keeps_the_grant_file(hub, take_back):  # noqa: F811
    supervisor, store, adapter = hub
    broken = store.bind_oauth_credential(DAMAGED, "anthropic", "claude-account.json")
    store.sync_sources([_binding(
        broken, source_id=DAMAGED, vendor="anthropic", protocol="anthropic", base_url=None, allowed_origins=("claude",),
    )])
    store.write_oauth_auth_file("claude-account.json", {"type": "claude", "prefix": store.get_source(DAMAGED).prefix})
    whole = _record(store, broken).read_bytes()
    _record(store, broken).write_text("{not-json")
    replacement = store.bind_oauth_credential(DAMAGED, "anthropic", "claude-account.json")

    asyncio.run(getattr(adapter, take_back)(replacement))
    assert not _record(store, replacement).exists() and (store.auth_dir / "claude-account.json").exists()
    _record(store, broken).write_bytes(whole)
    assert store.oauth_credential_ref("claude-account.json") == broken


def test_a_broken_record_of_a_subscription_without_models_still_guards_its_grant(hub, caplog):  # noqa: F811
    """Without an offered model the Source is saved but not projected, so its address names nobody here."""
    _supervisor, store, adapter = hub
    broken = store.bind_oauth_credential(DAMAGED, "anthropic", "claude-account.json")
    prefix = store.credential_metadata(broken)["prefix"]
    store.sync_sources([])
    store.write_oauth_auth_file("claude-account.json", {"type": "claude", "prefix": prefix})
    store.write_oauth_auth_file("claude-new.json", {"type": "claude"})
    _record(store, broken).write_text("{not-json")
    flow = SimpleNamespace(
        source_id=GOOD, vendor="anthropic", before_auth_fingerprints={"claude-account.json": "seen"},
    )

    # Only the account nobody can name is taken; the log says which record it is about.
    with caplog.at_level(logging.WARNING, logger="vibe.model_hub_runtime.adapter"):
        taken = adapter._foreign_bound_identities(_inventory("claude-account.json", "claude-new.json"), flow)
    assert taken == {"claude-account.json"}
    assert broken in caplog.text and "claude-account.json" not in caplog.text
    with pytest.raises(EngineStateError, match="owner is not known"):
        store.bind_oauth_credential(GOOD, "anthropic", "claude-account.json")
    # The broken record names nothing that would stop a new account's own file.
    assert store.credential_metadata(store.bind_oauth_credential(GOOD, "anthropic", "claude-new.json"))["source_id"] == GOOD


def test_a_broken_api_key_record_says_nothing_about_a_grant(custody):  # noqa: F811
    key = custody.store_api_key("fixture-key", base_url="https://api.example.test/v1")
    custody.sync_sources([_binding(key, source_id=DAMAGED)])
    _record(custody, key).write_text("{not-json")
    custody.write_oauth_auth_file("claude-left-over.json", {"type": "claude", "prefix": "avibe-gone"})
    assert custody.bind_oauth_credential(GOOD, "anthropic", "claude-left-over.json")
