from __future__ import annotations

import json
import os
import secrets
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import paths
from vibe import api, system_secrets
from vibe.model_hub_runtime.state import EngineStateError, EngineStateStore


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
