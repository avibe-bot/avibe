from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import stat
import traceback
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import paths
from config.v2_config import (
    ModelHubModelConfig,
    ModelHubRouteConfig,
    ModelHubRouteHopConfig,
    ModelHubSourceConfig,
    ModelHubSourceStateConfig,
)
from core.handlers.model_hub.oauth import OAuthFlowState
from vibe import api, system_secrets
from vibe.model_hub_runtime.state import EngineCredentialStorageError, EngineStateError, EngineStateStore


@pytest.fixture
def custody(monkeypatch, tmp_path):
    """Keep the metadata, transaction, and filesystem real. Fake only the Rust custody boundary."""
    monkeypatch.setenv("AVAULT_HOME", str(tmp_path / "avault"))
    monkeypatch.setenv("AVAULT_STORE", "file")
    values = {}

    def seal(key, plaintext):
        token = secrets.token_hex(16)
        values[key, token] = plaintext
        return {"domain": "system", "key": key, "ciphertext": token}

    def unseal(key, envelope):
        return values[key, envelope["ciphertext"]]

    monkeypatch.setattr(system_secrets, "live_sealing_enabled", lambda: True)
    monkeypatch.setattr(api, "avault_supports_system_secrets", lambda: True)
    monkeypatch.setattr(api, "avault_system_seal", seal)
    monkeypatch.setattr(api, "avault_system_unseal", unseal)
    # Production skips the resident socket when it does not serve the matching binary/store.
    monkeypatch.setattr(api, "_avault_agent_manager", lambda: SimpleNamespace(
        ensure_running=lambda: None, serves_current_binary=lambda: False,
    ))
    return EngineStateStore(tmp_path / "engine")


def _record(store, ref):
    return store.root / "credentials" / f"{ref}.json"


def _envelopes():
    return paths.get_state_dir() / "vault" / "system" / "model_hub.source"


@pytest.mark.parametrize("scheme", [None, "bearer"])
def test_api_key_custody_and_exact_revocation(custody, monkeypatch, scheme):
    value = "fixture-κλειδί-12345"
    origin = "https://relay.example.test"
    ref = custody.store_api_key(value, vendor="custom", protocol="anthropic", base_url=origin, auth_scheme=scheme)
    metadata = json.loads(_record(custody, ref).read_text())
    key = f"sys.model_hub.source.{ref}.api_key"
    assert metadata["system_secret_key"] == key
    generation = metadata["system_secret_generation"]
    assert len(bytes.fromhex(generation)) == 16
    envelope = _envelopes() / f"{ref}.api_key.{generation}.envelope.json"
    assert "value" not in metadata and json.loads(envelope.read_text())["key"] == key
    assert all(value not in p.read_text() for p in (_record(custody, ref), envelope))
    if os.name != "nt":
        assert stat.S_IMODE(envelope.stat().st_mode) == 0o600
        assert stat.S_IMODE(envelope.parent.stat().st_mode) == 0o700
    assert custody.read_api_key(ref).encode() == value.encode()
    assert custody.credential_auth_scheme(ref) == scheme
    with monkeypatch.context() as patch:
        patch.setattr(system_secrets, "_unseal", lambda _: pytest.fail("passive binding check decrypted"))
        assert custody.has_current_source_credential(ref, source_id="src_fixture123", kind="api_key",
                                                   vendor="custom", protocol="anthropic", base_url=origin)
    assert custody.probe_redactions(SimpleNamespace(credential_ref=ref, prefix="fixture"))[0] == value
    other = custody.store_api_key("fixture-untouched")
    if scheme:
        _record(custody, ref).unlink()  # A replay can still clean the exact orphan after a crash.
        custody.revoke_api_key_credential(ref)
    else:
        custody.revoke_credential(ref)
    assert not envelope.exists() and not _record(custody, ref).exists()
    assert custody.read_api_key(other) == "fixture-untouched"


def test_render_batches_only_non_search_sealed_keys(custody, monkeypatch, tmp_path):
    from tests.test_model_hub_runtime import _binding
    from vibe.model_hub_runtime.config import render_engine_config
    from vibe.model_hub_runtime.state import RuntimeSecrets

    origin = "https://api.example.test/v1"
    first, second = [custody.store_api_key(v, base_url=origin) for v in ("fixture-one", "fixture-two")]
    search = custody.store_api_key("fixture-search-only", vendor="tavily", protocol="search")
    projected = custody.sync_sources([
        _binding(first), _binding(second, source_id="src_provider02"),
        _binding(search, source_id="src_search001", vendor="tavily", protocol="search", base_url=None),
    ])
    batches = []
    unseal = system_secrets._unseal

    def capture(items):
        batches.append([item["key"] for item in items])
        return unseal(items)

    monkeypatch.setattr(system_secrets, "_unseal", capture)
    rendered = render_engine_config(tmp_path / "config.yaml", host="127.0.0.1", port=11223,
                                    auth_dir=custody.auth_dir, runtime_secrets=RuntimeSecrets("test-m", "test-g"),
                                    sources=iter(projected), state_store=custody)
    assert "fixture-one" in rendered and "fixture-two" in rendered and "fixture-search-only" not in rendered
    assert batches == [[f"sys.model_hub.source.{ref}.api_key" for ref in (first, second)]]


@pytest.mark.parametrize("damage", ["missing", "wrong_record_key", "wrong_generation", "wrong_envelope", "locked"])
def test_sealed_read_failure_is_closed_and_sanitized(custody, monkeypatch, damage):
    value = "fixture-never-log-this"
    ref = custody.store_api_key(value)
    path = _record(custody, ref)
    record = json.loads(path.read_text())
    [env] = _envelopes().iterdir()
    if damage == "missing":
        env.unlink()
    elif damage == "wrong_record_key":
        record["system_secret_key"] = "sys.agent.codex.default.api_key"
        path.write_text(json.dumps(record))
    elif damage == "wrong_generation":
        record["system_secret_generation"] = "../../fixture"
        path.write_text(json.dumps(record))
    elif damage == "wrong_envelope":
        doc = json.loads(env.read_text())
        doc["key"] = "sys.agent.codex.default.api_key"
        env.write_text(json.dumps(doc))
    else:
        def locked(_items):
            raise RuntimeError(value)
        monkeypatch.setattr(system_secrets, "_unseal", locked)
    with pytest.raises(EngineStateError) as error:
        custody.read_api_key(ref)
    assert value not in str(error.value) and error.value.__cause__ is None


def test_migration_defers_then_commits_verified_envelope_only_once(custody, monkeypatch):
    value = "fixture-migration-secret"
    with monkeypatch.context() as patch:
        patch.setattr(system_secrets, "live_sealing_enabled", lambda: False)
        ref = custody.store_api_key(value)
        path = _record(custody, ref)
        original = path.read_bytes()
        assert custody.read_api_key(ref) == value and json.loads(original)["value"] == value
        assert custody.migrate_plaintext_api_keys() == 1
    with monkeypatch.context() as patch:
        patch.setattr(api, "avault_system_unseal", lambda *_: b"wrong")
        assert custody.migrate_plaintext_api_keys() == 1
        assert path.read_bytes() == original and not _envelopes().exists()
        with pytest.raises(EngineStateError, match="unable to seal"):
            custody.store_api_key("different-fixture")
        assert list(path.parent.iterdir()) == [path]
    assert custody.migrate_plaintext_api_keys() == 0
    assert "value" not in json.loads(path.read_bytes()) and custody.read_api_key(ref) == value
    [envelope] = _envelopes().iterdir()
    before = envelope.read_bytes(), path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(api, "avault_system_seal", lambda *_: pytest.fail("idempotent scan sealed"))
        assert custody.migrate_plaintext_api_keys() == 0
    assert before == (envelope.read_bytes(), path.read_bytes())
    assert not list(custody.root.rglob("*.bak")) and not list(path.parent.glob(".*.tmp"))


@pytest.mark.parametrize("migrate", [True, False])
def test_metadata_commit_failure_never_leaves_an_envelope(custody, monkeypatch, migrate):
    def fail(*_args, **_kw):
        raise OSError("fixture commit failed")

    if migrate:
        with monkeypatch.context() as patch:
            patch.setattr(system_secrets, "live_sealing_enabled", lambda: False)
            ref = custody.store_api_key("fixture-legacy")
        write_json = custody._secure_write_json
        monkeypatch.setattr(custody, "_secure_write_json", lambda path, record: (
            fail() if path == _record(custody, ref) else write_json(path, record)
        ))
        assert custody.migrate_plaintext_api_keys() == 1
        assert custody.read_api_key(ref) == "fixture-legacy"
    else:
        monkeypatch.setattr(custody, "_write_reserved_json", fail)
        with pytest.raises(OSError):
            custody.store_api_key("fixture-only")
        assert not list((custody.root / "credentials").iterdir())
    assert not list(_envelopes().iterdir())


def test_migration_does_not_resurrect_credential_revoked_during_seal(custody, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(system_secrets, "live_sealing_enabled", lambda: False)
        ref = custody.store_api_key("fixture-legacy")
    seal = api.avault_system_seal

    def revoke_then_seal(key, value):
        if key.startswith("sys.model_hub."):
            EngineStateStore(custody.root).revoke_api_key_credential(ref)
        return seal(key, value)

    monkeypatch.setattr(api, "avault_system_seal", revoke_then_seal)
    assert custody.migrate_plaintext_api_keys() == 0
    assert not _record(custody, ref).exists() and not list(_envelopes().glob("*.json"))


@pytest.mark.reap_processes
def test_confirmed_stop_scrubs_config_then_restart_renders_with_fresh_secrets(tmp_path, monkeypatch):
    from tests.test_model_hub_runtime import _binding, _fixture_supervisor

    monkeypatch.setattr(system_secrets, "live_sealing_enabled", lambda: False)
    supervisor, store = _fixture_supervisor(tmp_path)
    ref = store.store_api_key("fixture-active-provider", base_url="https://api.example.test/v1")
    store.sync_sources([_binding(ref)])
    instance = store.root / "instances" / "install-1"
    instance.mkdir(mode=0o700, parents=True)
    identity = {"server_id": "2b6c5147-13fd-434b-889e-0787a6555598"}
    store._secure_write_json(instance / "runtime-secrets.json", {**identity, "management_key": "old-m", "gateway_token": "old-g"})
    config = instance / "config.yaml"
    try:
        first = supervisor.ensure_running()
        assert "fixture-active-provider" in config.read_text()
        assert json.loads((instance / "runtime-secrets.json").read_text()) == identity
        supervisor.stop()
        assert not config.exists()
        second = supervisor.ensure_running()
        assert second.management_key != first.management_key and second.gateway_token != first.gateway_token
        assert "fixture-active-provider" in config.read_text() and second.gateway_token in config.read_text()
    finally:
        supervisor.stop()


@pytest.mark.skipif(
    os.getenv("AVIBE_TEST_ALLOW_SYSTEM_CREDENTIALS") != "1"
    or not os.getenv("AVIBE_TEST_AVAULT_SYSTEM_SECRET_BINARY"),
    reason="requires AVIBE_TEST_ALLOW_SYSTEM_CREDENTIALS=1 and an explicit avault test binary",
)
@pytest.mark.reap_processes
def test_real_file_store_custody_through_model_hub(tmp_path, monkeypatch):
    import tempfile
    from vibe.avault_agent import AvaultAgentManager

    binary = Path(os.environ["AVIBE_TEST_AVAULT_SYSTEM_SECRET_BINARY"])
    assert binary.is_absolute() and binary.is_file()
    for name in ("HOME", "AVAULT_HOME", "AVIBE_HOME"):
        home = tmp_path / name
        home.mkdir(mode=0o700)
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("AVAULT_STORE", "file")
    monkeypatch.setattr(api, "_resolve_avault_cli_path", lambda: str(binary))
    monkeypatch.setattr(api, "_avault_store_args", lambda: ["--store", "file"])
    # Phase 1 commit 348ba335 implements the verbs but still reports 0.1.14.
    # Exercise that exact executable without changing the production floor or Darwin gate.
    monkeypatch.setattr(api, "AVAULT_SYSTEM_SECRETS_MIN_VERSION", "0.1.14")
    monkeypatch.setattr(system_secrets, "live_sealing_enabled", api.avault_supports_system_secrets)
    store = EngineStateStore(tmp_path / "engine")
    value = "fixture-密钥\x00\n"
    ref = store.store_api_key(value)
    assert "value" not in json.loads(_record(store, ref).read_text())
    # Short test-only socket directory also works under Darwin's sun_path limit.
    with tempfile.TemporaryDirectory(dir="/tmp" if os.name != "nt" else tmp_path) as run:
        manager = AvaultAgentManager(socket_path=Path(run) / "s", binary_resolver=lambda: str(binary),
                                     store_args=lambda: ["--store", "file"])
        monkeypatch.setattr(api, "_avault_agent_manager", lambda: manager)
        try:
            if os.name != "nt":
                monkeypatch.setattr(api, "avault_system_unseal", lambda *_: pytest.fail("resident read fell back to CLI"))
            assert store.read_api_key(ref) == value
        finally:
            manager.reset()
    store.revoke_api_key_credential(ref)
    assert not list(_envelopes().iterdir())

def _storage_adapter(custody):
    from tests.test_model_hub_api import FakeAdapter

    class Adapter(FakeAdapter):
        async def provision_transient_credential(self, vendor, secret, base_url):
            return await asyncio.to_thread(
                custody.store_api_key, secret, vendor=vendor, protocol="openai_chat", base_url=base_url,
            )

        async def provision_credential(self, vendor, protocol, secret, base_url, **kwargs):
            return await asyncio.to_thread(
                custody.store_api_key, secret, vendor=vendor, protocol=protocol, base_url=base_url, **kwargs,
            )

        async def credential_auth_scheme(self, credential_ref):
            return await asyncio.to_thread(custody.credential_auth_scheme, credential_ref)

        async def revoke_credential(self, credential_ref):
            await asyncio.to_thread(custody.revoke_credential, credential_ref)

        async def sync_sources(self, bindings):
            self.synced.append(tuple(bindings))
            refs = []
            for binding in bindings:
                try:
                    metadata = await asyncio.to_thread(
                        custody.credential_metadata_if_present, binding.credential_ref,
                    )
                except EngineStateError:
                    refs.append(binding.credential_ref)
                    continue
                if metadata and metadata.get("kind") == "api_key":
                    refs.append(binding.credential_ref)
            if refs:
                await asyncio.to_thread(custody.read_api_keys, refs)

    return Adapter()


def _source_payload(key):
    return {
        "kind": "api_key",
        "vendor": "custom",
        "display_name": "Relay",
        "base_url": "https://relay.example/v1",
        "key": key,
    }


@pytest.mark.parametrize(
    ("platform", "detail"),
    [
        ("darwin", "modelHub.errors.credential_storage_keychain"),
        ("linux", "modelHub.errors.credential_storage_unavailable"),
    ],
)
def test_create_source_reports_unstorable_key_without_adding_a_source(
    custody, monkeypatch, tmp_path, caplog, platform, detail,
):
    from core.handlers.model_hub.service import ModelHubError
    from tests.test_model_hub_api import _service
    from vibe.model_hub_runtime import state as state_module

    service, store, _adapter = _service(tmp_path / "service", _storage_adapter(custody))
    monkeypatch.setattr(state_module.sys, "platform", platform)

    def fail_seal(*_args, **_kwargs):
        raise api.AvaultError("system credential operation failed")

    monkeypatch.setattr(api, "avault_system_seal", fail_seal)
    secret = "sk-fixture-unstorable"
    with caplog.at_level(logging.WARNING, logger="vibe.model_hub_runtime.state"):
        with pytest.raises(ModelHubError) as error:
            asyncio.run(service.create_source(_source_payload(secret)))

    assert (error.value.code, error.value.status, error.value.detail) == (
        "credential_storage_unavailable", 503, detail,
    )
    assert store.config.sources == []
    assert not list((custody.root / "credentials").glob("*"))
    assert secret not in caplog.text
    assert "system credential operation failed" in caplog.text
    assert "reason=" in caplog.text


@pytest.mark.parametrize(
    ("raised", "code", "detail"),
    [
        (
            api.AvaultAuthorizationRequiredBeforeHandoffError,
            "avault_authorization_required",
            "modelHub.errors.avault_authorization_required",
        ),
        (
            api.AvaultOutsideGuiSessionBeforeHandoffError,
            "outside_gui_session",
            "modelHub.errors.outside_gui_session",
        ),
        (
            api.AvaultStaleLoginSessionBeforeHandoffError,
            "stale_login_session",
            "modelHub.errors.stale_login_session",
        ),
    ],
)
def test_create_source_keeps_existing_avault_authorization_or_session_refusal(
    custody, monkeypatch, tmp_path, raised, code, detail,
):
    from core.handlers.model_hub.service import ModelHubError
    from tests.test_model_hub_api import _service

    service, store, _adapter = _service(tmp_path / "service", _storage_adapter(custody))

    def refuse(*_args, **_kwargs):
        raise raised("fixture refusal")

    monkeypatch.setattr(api, "avault_system_seal", refuse)
    with pytest.raises(ModelHubError) as error:
        asyncio.run(service.create_source(_source_payload("sk-fixture-refused")))

    assert (error.value.code, error.value.status, error.value.detail) == (code, 503, detail)
    assert store.config.sources == []
    assert not list((custody.root / "credentials").glob("*"))


def test_credential_storage_log_never_echoes_a_non_avault_exception_text(
    custody, monkeypatch, caplog,
):
    import base64

    secret = "sk-fixture-log-secret-99"
    encoded = base64.urlsafe_b64encode(secret.encode()).decode()

    def fail_seal(*_args, **_kwargs):
        raise RuntimeError(f"unseal payload rejected: {encoded}")

    monkeypatch.setattr(api, "avault_system_seal", fail_seal)
    with caplog.at_level(logging.WARNING, logger="vibe.model_hub_runtime.state"):
        with pytest.raises(EngineCredentialStorageError) as error:
            custody.store_api_key(secret)

    assert error.value.reason == "credential_storage_unavailable"
    assert encoded not in caplog.text
    assert secret not in caplog.text
    assert "RuntimeError code=avault_unavailable" in caplog.text


@pytest.mark.parametrize(
    "failure",
    [
        api.AvaultError("invalid system credential envelope"),
        api.AvaultSystemEnvelopeError("key_mismatch"),
        api.AvaultPreHandoffError("avault is required for system credentials"),
    ],
)
def test_avault_wrong_answer_or_missing_helper_is_not_called_a_keychain_refusal(
    custody, monkeypatch, failure,
):
    from vibe.model_hub_runtime import state as state_module

    monkeypatch.setattr(state_module.sys, "platform", "darwin")

    def fail_seal(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(api, "avault_system_seal", fail_seal)
    with pytest.raises(EngineCredentialStorageError) as error:
        custody.store_api_key("sk-fixture-wrong-answer")
    assert error.value.reason == "credential_storage_unavailable"


def test_replace_credential_with_unstorable_key_keeps_the_old_key_working(
    custody, monkeypatch, tmp_path,
):
    from core.handlers.model_hub.service import ModelHubError
    from tests.test_model_hub_api import _service
    from vibe.model_hub_runtime import state as state_module

    service, store, adapter = _service(tmp_path / "service", _storage_adapter(custody))
    monkeypatch.setattr(state_module.sys, "platform", "darwin")
    old_key, new_key = "sk-fixture-old-working", "sk-fixture-new-unstorable"

    async def scenario():
        source = (await service.create_source(_source_payload(old_key)))["source"]
        old_ref = source["credential_ref"]
        assert custody.read_api_key(old_ref) == old_key
        before = store.config.to_payload()
        credentials_before = sorted((custody.root / "credentials").glob("*"))
        envelopes_before = sorted(_envelopes().glob("*"))

        def fail_seal(*_args, **_kwargs):
            raise api.AvaultError("system credential operation failed")

        monkeypatch.setattr(api, "avault_system_seal", fail_seal)
        with pytest.raises(ModelHubError) as error:
            await service.replace_credential(source["id"], {"key": new_key})

        assert (error.value.code, error.value.status, error.value.detail) == (
            "credential_storage_unavailable", 503, "modelHub.errors.credential_storage_keychain",
        )
        assert store.config.to_payload() == before
        assert [each.credential_ref for each in store.config.sources] == [old_ref]
        assert custody.read_api_key(old_ref) == old_key
        assert adapter.revoked == []
        assert sorted((custody.root / "credentials").glob("*")) == credentials_before
        assert sorted(_envelopes().glob("*")) == envelopes_before

    asyncio.run(scenario())

@pytest.mark.parametrize(
    "code",
    ["avault_unavailable", "keychain_authorization_required", "corrupt_envelope"],
)
def test_read_api_key_reports_custody_read_failure_with_real_cause(
    custody, monkeypatch, caplog, code,
):
    secret = "sk-fixture-unreadable-secret"
    ref = custody.store_api_key(secret)

    def fail_unseal(items):
        return [{"key": item["key"], "ok": False, "code": code} for item in items]

    monkeypatch.setattr(system_secrets, "_unseal", fail_unseal)
    with caplog.at_level(logging.WARNING, logger="vibe.model_hub_runtime.state"):
        with pytest.raises(EngineCredentialStorageError) as error:
            custody.read_api_key(ref)

    assert error.value.reason == "credential_unreadable"
    assert f"cred={ref}" in caplog.text
    assert f"code={code}" in caplog.text and "error=AvaultResult" in caplog.text
    assert secret not in caplog.text


def test_missing_or_damaged_envelope_is_unreadable_credential_without_path_in_log(
    custody, monkeypatch, caplog,
):
    missing_ref = custody.store_api_key("sk-fixture-missing-envelope")
    [missing_envelope] = _envelopes().glob("*")
    missing_envelope.unlink()
    with caplog.at_level(logging.WARNING, logger="vibe.model_hub_runtime.state"):
        with pytest.raises(EngineCredentialStorageError) as error:
            custody.read_api_key(missing_ref)
    assert error.value.reason == "credential_unreadable"
    assert f"cred={missing_ref}" in caplog.text
    assert "code=credential_missing" in caplog.text
    assert "sk-fixture-missing-envelope" not in caplog.text
    assert str(missing_envelope) not in caplog.text
    assert str(missing_envelope) not in "".join(traceback.format_exception(error.value))
    from vibe.logging_config import RedactingFormatter

    rendered = "\n".join(
        RedactingFormatter().format(record)
        for record in caplog.records
        if record.name == "vibe.model_hub_runtime.state"
    )
    assert f"cred={missing_ref}" in rendered
    assert "error=EngineStateError" in rendered
    assert "code=credential_missing" in rendered
    assert str(missing_envelope) not in rendered

    damaged_ref = custody.store_api_key("sk-fixture-damaged-envelope")
    [damaged_envelope] = _envelopes().glob("*")
    damaged_envelope.write_text("{not-json")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="vibe.model_hub_runtime.state"):
        with pytest.raises(EngineCredentialStorageError) as damaged:
            custody.read_api_key(damaged_ref)
    assert damaged.value.reason == "credential_unreadable"
    assert f"cred={damaged_ref}" in caplog.text
    assert "code=credential_damaged" in caplog.text
    assert "error=JSONDecodeError" in caplog.text
    assert "sk-fixture-damaged-envelope" not in caplog.text
    assert str(damaged_envelope) not in caplog.text
    assert str(damaged_envelope) not in "".join(traceback.format_exception(damaged.value))

    permission_ref = custody.store_api_key("sk-fixture-permission-envelope")
    permission_record = _record(custody, permission_ref)
    original_lstat = Path.lstat

    def deny_metadata(self):
        if self == permission_record:
            raise PermissionError(13, "Permission denied", str(self))
        return original_lstat(self)

    monkeypatch.setattr(Path, "lstat", deny_metadata)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="vibe.model_hub_runtime.state"):
        with pytest.raises(EngineCredentialStorageError) as denied:
            custody.read_api_key(permission_ref)
    assert denied.value.reason == "credential_unreadable"
    assert f"cred={permission_ref}" in caplog.text
    assert "code=credential_damaged" in caplog.text
    assert "error=PermissionError" in caplog.text
    assert "sk-fixture-permission-envelope" not in caplog.text
    assert str(permission_record) not in caplog.text


async def _create_damaged_anthropic_source(service, store, custody):
    source = (
        await service.create_source(
            {
                "kind": "api_key",
                "vendor": "anthropic",
                "display_name": "Damaged",
                "key": "sk-fixture-damaged-source",
            }
        )
    )["source"]
    agent = store.config.agents["claude"]
    agent.sources.order = [source["id"]]
    route_model = "claude-opus-4-6"
    source_row = next(item for item in store.config.sources if item.id == source["id"])
    source_row.models = [ModelHubModelConfig(id=route_model, provenance="discovered")]
    agent.routes[route_model] = ModelHubRouteConfig(
        hops=(ModelHubRouteHopConfig(source["id"], route_model),)
    )
    return source


def test_adding_a_source_names_an_unreadable_stored_key(custody, monkeypatch, tmp_path, caplog):
    from core.handlers.model_hub.service import ModelHubError
    from tests.test_model_hub_api import _service

    service, store, _adapter = _service(tmp_path / "service", _storage_adapter(custody))

    async def scenario():
        damaged = await _create_damaged_anthropic_source(service, store, custody)
        before = [source.id for source in store.config.sources]
        for envelope in _envelopes().glob(f"{damaged['credential_ref']}.*"):
            envelope.unlink()
        with caplog.at_level(logging.WARNING, logger="vibe.model_hub_runtime.state"):
            with pytest.raises(ModelHubError) as error:
                await service.create_source(_source_payload("sk-fixture-new-key"))
        assert (error.value.code, error.value.status, error.value.detail) == (
            "credential_storage_unavailable", 503, "modelHub.errors.credential_storage_unreadable",
        )
        assert [source.id for source in store.config.sources] == before
        assert "could not be read" in caplog.text and "credential_missing" in caplog.text
        assert "sk-fixture-damaged-source" not in caplog.text

    asyncio.run(scenario())


def test_model_call_names_an_unreadable_stored_key(custody, monkeypatch, tmp_path, caplog):
    from core.handlers.model_hub.service import ModelHubError
    from tests.test_model_hub_api import _service

    service, store, _adapter = _service(tmp_path / "service", _storage_adapter(custody))

    async def scenario():
        await _create_damaged_anthropic_source(service, store, custody)
        service._engine_synced = False

        def fail_unseal_items(items):
            return [{"key": item["key"], "ok": False, "code": "avault_unavailable"} for item in items]

        monkeypatch.setattr(system_secrets, "_unseal", fail_unseal_items)
        with caplog.at_level(logging.WARNING, logger="vibe.model_hub_runtime.state"):
            with pytest.raises(ModelHubError) as error:
                await service.resolve(
                    backend="claude",
                    model_id="claude-opus-4-6",
                    request={"protocol": "anthropic", "messages": [{"role": "user", "content": "hi"}]},
                )
        assert (error.value.code, error.value.status, error.value.detail) == (
            "credential_storage_unavailable", 503, "modelHub.errors.credential_storage_unreadable",
        )
        assert "could not be read" in caplog.text and "avault_unavailable" in caplog.text
        assert "sk-fixture-damaged-source" not in caplog.text

    asyncio.run(scenario())


def test_subscription_sign_in_names_an_unreadable_stored_key(custody, monkeypatch, tmp_path, caplog):
    from core.handlers.model_hub.service import ModelHubError
    from tests.test_model_hub_api import _service

    service, store, adapter = _service(tmp_path / "service", _storage_adapter(custody))

    async def scenario():
        await _create_damaged_anthropic_source(service, store, custody)
        started = await service.oauth_start({"vendor": "anthropic", "channel": "hub"})
        flow_id = started["flow"]["flow_id"]
        adapter.flows[flow_id] = OAuthFlowState(
            **{
                **adapter.flows[flow_id].__dict__,
                "state": "success",
                "credential_ref": "cred_oauth_new",
            }
        )

        def fail_unseal_items(items):
            return [{"key": item["key"], "ok": False, "code": "avault_unavailable"} for item in items]

        monkeypatch.setattr(system_secrets, "_unseal", fail_unseal_items)
        with caplog.at_level(logging.WARNING, logger="vibe.model_hub_runtime.state"):
            with pytest.raises(ModelHubError) as error:
                await service.oauth_status(flow_id)
        assert (error.value.code, error.value.status, error.value.detail) == (
            "credential_storage_unavailable", 503, "modelHub.errors.credential_storage_unreadable",
        )
        assert [source.kind for source in store.config.sources] == ["api_key"]
        assert "could not be read" in caplog.text and "avault_unavailable" in caplog.text

    asyncio.run(scenario())


def test_replacing_a_key_repairs_a_damaged_credential_without_deleting_the_source(
    custody, monkeypatch, tmp_path,
):
    from tests.test_model_hub_api import _service

    service, store, adapter = _service(tmp_path / "service", _storage_adapter(custody))

    async def scenario():
        source = await _create_damaged_anthropic_source(service, store, custody)
        old_ref = source["credential_ref"]
        for envelope in _envelopes().glob(f"{old_ref}.*"):
            envelope.unlink()

        result = await service.replace_credential(source["id"], {"key": "sk-fixture-repaired-key"})
        repaired = result["source"]
        assert repaired["id"] == source["id"]
        assert repaired["credential_ref"] != old_ref
        assert custody.read_api_key(repaired["credential_ref"]) == "sk-fixture-repaired-key"
        assert [row.id for row in store.config.sources] == [source["id"]]

    asyncio.run(scenario())


def test_local_failure_reported_as_engine_down_logs_class_and_code_without_content(
    caplog, tmp_path,
):
    from core.handlers.model_hub.service import ModelHubError
    from tests.test_model_hub_api import FakeAdapter, _service

    service, _store, _adapter = _service(tmp_path / "service", FakeAdapter())

    async def fail_os():
        raise OSError(13, "/private/secret-path/key-material")

    async def fail_state():
        raise EngineStateError("credential permissions are unsafe")

    async def fail_runtime():
        raise RuntimeError("value sk-secret-should-not-be-logged /private/path")

    with caplog.at_level(logging.WARNING, logger="core.handlers.model_hub.service"):
        with pytest.raises(ModelHubError) as os_error:
            asyncio.run(service._engine_call(fail_os()))
        with pytest.raises(ModelHubError) as state_error:
            asyncio.run(service._engine_call(fail_state()))
        with pytest.raises(ModelHubError) as runtime_error:
            asyncio.run(service._engine_call(fail_runtime()))

    assert all(error.value.code == "engine_down" for error in (os_error, state_error, runtime_error))
    assert "class=PermissionError code=[Errno 13] Permission denied" in caplog.text
    assert "class=EngineStateError code=credential_permissions_are_unsafe" in caplog.text
    assert "class=RuntimeError code=unclassified" in caplog.text
    assert "/private/secret-path" not in caplog.text
    assert "sk-secret-should-not-be-logged" not in caplog.text

def test_signing_in_again_replaces_a_damaged_subscription_without_deleting_source(
    custody, tmp_path,
):
    from tests.test_model_hub_api import _refresh_fixture_routes, _service

    adapter = _storage_adapter(custody)

    async def sync_custody(bindings):
        adapter.synced.append(tuple(bindings))
        await asyncio.to_thread(custody.sync_sources, bindings)

    adapter.sync_sources = sync_custody
    service, store, _adapter = _service(tmp_path / "service", adapter)

    async def scenario():
        source_id = "src_huboauth01"
        old_ref = custody.bind_oauth_credential(source_id, "anthropic", "old-account.json")
        source = ModelHubSourceConfig(
            id=source_id,
            kind="subscription",
            vendor="anthropic",
            display_name="Hub subscription",
            protocol="anthropic",
            supply_channel="hub",
            billing="monthly",
            state=ModelHubSourceStateConfig(status="standby"),
            models=[ModelHubModelConfig(id="claude-opus-4-6", provenance="discovered")],
            credential_ref=old_ref,
        )
        store.config.sources.append(source)
        _refresh_fixture_routes(store.config)
        # The stored subscription credential is damaged (its record cannot be read).
        (custody.root / "credentials" / f"{old_ref}.json").unlink()

        replacement_ref = custody.bind_oauth_credential(
            source_id, "anthropic", "new-account.json",
        )
        flow_id = (
            await service.reauth_source(source_id, {"acknowledge_irreversible": True})
        )["flow"]["flow_id"]
        adapter.flows[flow_id] = OAuthFlowState(
            **{
                **adapter.flows[flow_id].__dict__,
                "state": "success",
                "credential_ref": replacement_ref,
            }
        )
        result = await service.oauth_status(flow_id)
        assert result["source"]["id"] == source_id
        assert [item.id for item in store.config.sources] == [source_id]
        [repaired] = store.config.sources
        assert repaired.credential_ref == replacement_ref != old_ref
        assert (custody.root / "credentials" / f"{replacement_ref}.json").exists()
        assert (custody.root / "credentials" / f"{old_ref}.json").exists() is False

    asyncio.run(scenario())


def test_local_oauth_failure_reports_engine_down_and_logs_class_and_code_without_content(
    caplog, tmp_path,
):
    from core.handlers.model_hub.service import ModelHubError
    from tests.test_model_hub_api import FakeAdapter, _service

    service, _store, _adapter = _service(tmp_path / "service", FakeAdapter())

    async def fail_runtime():
        raise RuntimeError("value sk-oauth-secret-should-not-be-logged /private/path")

    with caplog.at_level(logging.WARNING, logger="core.handlers.model_hub.service"):
        with pytest.raises(ModelHubError) as error:
            asyncio.run(service._oauth_call(fail_runtime()))

    assert error.value.code == "engine_down"
    assert "Model Hub OAuth operation failed locally and is reported as engine_down" in caplog.text
    assert "class=RuntimeError code=unclassified" in caplog.text
    assert "sk-oauth-secret-should-not-be-logged" not in caplog.text
    assert "/private/path" not in caplog.text

@pytest.mark.parametrize(
    ("damage", "code"),
    [("missing", "credential_missing"), ("corrupt", "credential_damaged")],
)
def test_sync_sources_keeps_a_source_with_missing_or_damaged_metadata_and_logs_why(
    custody, caplog, damage, code,
):
    from tests.test_model_hub_runtime import _binding

    secret = "sk-fixture-sync-metadata"
    ref = custody.store_api_key(
        secret, vendor="custom", protocol="openai_chat", base_url="https://api.example.test/v1",
    )
    metadata_path = _record(custody, ref)
    if damage == "missing":
        metadata_path.unlink()
    else:
        metadata_path.write_text("{not-json")

    with caplog.at_level(logging.WARNING, logger="vibe.model_hub_runtime.state"):
        custody.sync_sources([_binding(ref)])

    assert f"cred={ref}" in caplog.text
    assert f"code={code}" in caplog.text
    assert secret not in caplog.text
    assert str(metadata_path) not in caplog.text
    assert [(source.credential_ref, source.model_ids) for source in custody.list_sources()] == [(ref, ("model-a",))]


def test_observe_source_reports_missing_metadata_as_unreadable_credential(
    custody, tmp_path, caplog,
):
    from tests.test_model_hub_runtime import _binding, _fixture_supervisor
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter

    supervisor, store = _fixture_supervisor(tmp_path / "real")
    secret = "sk-fixture-observe"
    ref = store.store_api_key(
        secret, vendor="custom", protocol="openai_chat", base_url="https://api.example.test/v1",
    )
    store.sync_sources([_binding(ref)])
    metadata_path = _record(store, ref)
    metadata_path.unlink()
    adapter = CLIProxyEngineAdapter(supervisor=supervisor, state_store=store)
    try:
        with caplog.at_level(logging.WARNING, logger="vibe.model_hub_runtime.state"):
            with pytest.raises(EngineCredentialStorageError) as error:
                asyncio.run(adapter.observe_source(
                    "custom", "https://api.example.test/v1", ref, ("openai_chat",),
                ))
        assert error.value.reason == "credential_unreadable"
        assert f"cred={ref}" in caplog.text
        assert "code=credential_missing" in caplog.text
        assert secret not in caplog.text
        assert str(metadata_path) not in caplog.text
        assert supervisor._process is None
    finally:
        supervisor.stop()


@pytest.mark.reap_processes
def test_real_stopped_supervisor_lazy_start_keeps_unreadable_credential_error(
    custody, monkeypatch, tmp_path, caplog,
):
    from tests.test_model_hub_runtime import _binding, _fixture_supervisor
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter

    supervisor, store = _fixture_supervisor(tmp_path / "real")
    secret = "sk-fixture-lazy-start"
    ref = store.store_api_key(
        secret, vendor="custom", protocol="openai_chat", base_url="https://api.example.test/v1",
    )
    store.sync_sources([_binding(ref)])
    metadata_path = _record(store, ref)
    monkeypatch.setattr(system_secrets, "_unseal", lambda items: [
        {"key": item["key"], "ok": False, "code": "avault_unavailable"} for item in items
    ])
    adapter = CLIProxyEngineAdapter(supervisor=supervisor, state_store=store)
    try:
        with caplog.at_level(logging.WARNING, logger="vibe.model_hub_runtime.state"):
            with pytest.raises(EngineCredentialStorageError) as error:
                asyncio.run(adapter.gateway_token())
        assert error.value.reason == "credential_unreadable"
        assert f"cred={ref}" in caplog.text
        assert "code=avault_unavailable" in caplog.text
        assert supervisor._process is None
        assert secret not in caplog.text
        assert str(metadata_path) not in caplog.text
    finally:
        supervisor.stop()


def test_lifecycle_lazy_start_does_not_wrap_credential_read_failure_as_engine_unavailable(
    tmp_path,
):
    from tests.test_model_hub_runtime import _fixture_supervisor
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.supervisor import EngineUnavailableError

    supervisor, store = _fixture_supervisor(tmp_path / "real")
    adapter = CLIProxyEngineAdapter(supervisor=supervisor, state_store=store)
    failure = EngineCredentialStorageError("credential_unreadable", "credential is unavailable")

    class Lifecycle:
        starting = False

        def __init__(self, error):
            self.error = error

        def ensure_running(self):
            raise self.error

    supervisor.lifecycle = Lifecycle(failure)
    with pytest.raises(EngineCredentialStorageError) as raised:
        asyncio.run(adapter.gateway_token())
    assert raised.value is failure

    supervisor.lifecycle = Lifecycle(RuntimeError("unexpected start failure"))
    with pytest.raises(EngineUnavailableError):
        asyncio.run(adapter.gateway_token())


@pytest.mark.reap_processes
def test_running_engine_reload_keeps_previous_projection_when_key_is_unreadable(
    custody, monkeypatch, tmp_path, caplog,
):
    from tests.test_model_hub_runtime import _binding, _fixture_supervisor, _key_routes
    from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
    from vibe.model_hub_runtime.client import EngineClient

    supervisor, store = _fixture_supervisor(tmp_path / "real")
    old_secret = "old-secret"
    old_ref = store.store_api_key(
        old_secret, vendor="custom", protocol="openai_chat", base_url="https://api.example.test/v1",
    )
    store.sync_sources([_binding(old_ref)])
    connection = supervisor.ensure_running()
    process = supervisor._process
    adapter = CLIProxyEngineAdapter(supervisor=supervisor, state_store=store)
    try:
        prefix = store.get_source("src_fixture123").prefix
        replacement_ref = store.store_api_key(
            "new-secret", vendor="custom", protocol="openai_chat",
            base_url="https://api.example.test/v1",
        )
        previous = store.list_sources()
        monkeypatch.setattr(system_secrets, "_unseal", lambda items: [
            {"key": item["key"], "ok": False, "code": "avault_unavailable"} for item in items
        ])
        with caplog.at_level(logging.WARNING, logger="vibe.model_hub_runtime.state"):
            with pytest.raises(EngineCredentialStorageError) as error:
                asyncio.run(adapter.sync_sources([
                    _binding(old_ref),
                    _binding(replacement_ref, source_id="src_second123", model_ids=("model-b",)),
                ]))
        assert error.value.reason == "credential_unreadable"
        assert f"cred={old_ref}" in caplog.text
        assert "code=avault_unavailable" in caplog.text
        assert store.list_sources() == previous
        assert supervisor._process is process
        assert EngineClient(connection).list_model_ids() == _key_routes(prefix, "model-a")
        assert old_secret not in caplog.text
    finally:
        supervisor.stop()

def test_unsafe_credential_permissions_and_invalid_refs_stay_refusals(custody):
    from tests.test_model_hub_runtime import _binding

    ref = custody.store_api_key(
        "sk-fixture-unsafe-permissions",
        vendor="custom",
        protocol="openai_chat",
        base_url="https://api.example.test/v1",
    )
    with pytest.raises(EngineStateError, match=r"^invalid credential reference$"):
        custody.read_api_key("not-a-credential-ref")
    if os.name != "nt":
        _record(custody, ref).chmod(0o644)
        with pytest.raises(EngineStateError, match=r"^credential permissions are unsafe$"):
            custody.read_api_key(ref)
        with pytest.raises(EngineStateError, match=r"^credential permissions are unsafe$"):
            custody.sync_sources([_binding(ref)])
