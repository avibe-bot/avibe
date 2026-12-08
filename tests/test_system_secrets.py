"""Contract tests for config credential identity and passive, secret-free reads."""

import json

import pytest

from config.credential_fields import BY_KEY, mask_secret_value, validate_system_key
from config.v2_config import V2Config
from vibe import api


# Literal on-disk names from the custody wire contract, not derived from the implementation.
FIELDS = {
    "slack": (
        "im.slack",
        {"bot_token": "xoxb-fixture-slack", "app_token": "xapp-fixture-slack", "signing_secret": "fixture-signing"},
    ),
    "discord": ("im.discord", {"bot_token": "fixture-discord"}),
    "telegram": ("im.telegram", {"bot_token": "123:fixture-telegram", "webhook_secret_token": "fixture-webhook"}),
    "lark": ("im.lark", {"app_secret": "fixture-lark"}),
    "wechat": ("im.wechat", {"bot_token": "fixture-wechat"}),
    "gateway": ("gateway.relay", {"workspace_token": "fixture-workspace", "client_secret": "fixture-client"}),
    "agents.claude": ("agent.claude", {"api_key": "fixture-claude"}),
    "agents.codex": ("agent.codex", {"api_key": "fixture-codex"}),
    "agents.antigravity": ("agent.antigravity", {"api_key": "fixture-antigravity"}),
    "remote_access.vibe_cloud": (
        "remote.vibe_cloud",
        {"instance_secret": "fixture-instance", "tunnel_token": "fixture-tunnel", "session_secret": "fixture-session"},
    ),
}
GEN = "12" * 16


def section(doc, path):
    for part in path.split("."):
        doc = doc.setdefault(part, {})
    return doc


@pytest.mark.parametrize("shape", ["legacy", "refs", "mixed"])
def test_persisted_shapes_and_passive_projection(tmp_path, monkeypatch, shape):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))

    # A passive request must not even resolve a binary path or connect to a socket.
    def unexpected(*args, **kwargs):
        pytest.fail("passive config read reached custody")

    monkeypatch.setattr(api, "_resolve_avault_cli_path", unexpected)
    monkeypatch.setattr(api, "_avault_agent_client", unexpected)
    payload = {
        "mode": "self_host",
        "runtime": {"default_cwd": str(tmp_path)},
        "agents": {},
        "language": "en",
        "platforms": {"enabled": ["slack", "discord", "telegram", "lark", "wechat"], "primary": "slack"},
        "lark": {"app_id": "fixture-app"},
        "remote_access": {"vibe_cloud": {"enabled": True, "instance_id": "fixture-id"}},
    }
    expected = []
    for name, (group, values) in FIELDS.items():
        owner = section(payload, name)
        for field, value in values.items():
            ref = f"sys.{group}.default.{field}"
            sealed = shape == "refs" or (shape == "mixed" and len(expected) % 2 == 0)
            owner[field] = "" if sealed else value
            if sealed:
                owner.update({field + "_ref": ref, field + "_generation": GEN, field + "_masked": "****" + value[-4:]})
            expected.append((name, field, ref, value, sealed))
    assert set(BY_KEY) == {ref for _, _, ref, _, _ in expected}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    config = V2Config.load(path)
    assert not config.load_warnings
    assert config.remote_access.vibe_cloud.is_runtime_paired()
    assert set(config.configured_platforms()) == set(payload["platforms"]["enabled"])
    assert not config.setup_state()["missing_credentials"]
    projection = api.config_to_payload(config)
    config.save(path)
    disk = json.loads(path.read_text(encoding="utf-8"))
    for name, field, ref, value, sealed in expected:
        raw, public = section(disk, name), section(projection, name)
        assert raw[field] == ("" if sealed else value)
        assert raw.get(field + "_ref") == (ref if sealed else None)
        assert raw.get(field + "_generation") == (GEN if sealed else None)
        assert public["has_" + field]
        assert not public.get(field)
        assert public[field + "_masked"].endswith("****" + value[-4:])
        assert field + "_ref" not in public and field + "_generation" not in public


@pytest.mark.parametrize(
    "key",
    [
        "",
        "im.slack.default.bot_token",
        "sys.im.Slack.default.bot_token",
        "sys.im.x./.field",
        "sys.im..default.field",
        "sys.im.x.default.extra.field",
        "sys." + "a" * 65 + ".p.i.f",
        "sys." + ".".join(["a" * 64] * 4),
    ],
)
def test_invalid_names(key):
    with pytest.raises(ValueError, match="invalid system credential key"):
        validate_system_key(key)


def test_short_values_do_not_escape_mask():
    assert mask_secret_value("short") == "****"
    assert mask_secret_value("xoxb-1234") == "****1234"
    assert mask_secret_value("xoxb-testing-1234") == "xoxb-****1234"
    assert mask_secret_value(None) is None


@pytest.mark.skipif(
    not __import__("os").environ.get("AVIBE_TEST_AVAULT_SYSTEM_SECRET_BINARY"),
    reason="requires an explicit avault system-secret binary",
)
def test_real_system_custody(tmp_path, monkeypatch):
    import os
    import subprocess
    import tempfile
    from pathlib import Path
    from vibe.avault_agent import AvaultAgentManager

    binary = Path(os.environ["AVIBE_TEST_AVAULT_SYSTEM_SECRET_BINARY"])
    assert binary.is_absolute() and binary.is_file()
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    for variable in ("HOME", "AVIBE_HOME", "AVAULT_HOME"):
        monkeypatch.setenv(variable, str(home))
    monkeypatch.setenv("AVAULT_STORE", "file")
    key = "sys.im.slack.default.bot_token"
    value = b"xoxb-fixture-only\x00\xff"

    def cli(*words, stdin):
        return subprocess.run([str(binary), "--store", "file", *words], input=stdin, capture_output=True, timeout=10)

    sealed = cli("system", "seal", "--key", key, stdin=value)
    assert sealed.returncode == 0
    envelope = json.loads(sealed.stdout)
    assert cli("system", "unseal", "--key", key, stdin=sealed.stdout).stdout == value
    user = cli("seal", "--name", "FIXTURE", stdin=b"user-fixture")
    assert user.returncode == 0
    wrong = cli("system", "unseal", "--key", key, stdin=user.stdout)
    assert wrong.returncode != 0 and not wrong.stdout
    if os.name == "nt":
        return
    # Darwin's Unix socket pathname limit is shorter than pytest's tmp_path.
    with tempfile.TemporaryDirectory(prefix="sys-", dir="/tmp") as run:
        manager = AvaultAgentManager(
            socket_path=Path(run) / "s", binary_resolver=lambda: str(binary), store_args=lambda: ["--store", "file"]
        )
        try:
            client = manager.client()
            other = "sys.agent.codex.default.api_key"
            second = client.system_seal(key=other, plaintext_bytes=b"fixture-only")
            opened = client.system_unseal(
                items=[
                    {"key": key, "envelope": envelope},
                    {"key": key, "envelope": json.loads(user.stdout)},
                    {"key": other, "envelope": second},
                ]
            )
            assert opened[0]["plaintext_bytes"] == value
            assert not opened[1]["ok"] and opened[1]["code"] == "corrupt_envelope"
            assert opened[2]["plaintext_bytes"] == b"fixture-only"
        finally:
            manager.reset()


SLACK = "sys.im.slack.default.bot_token"
DISCORD = "sys.im.discord.default.bot_token"
CLAUDE = "sys.agent.claude.default.api_key"


@pytest.fixture
def custody(tmp_path, monkeypatch):
    """Offline fake at the Rust boundary only. Envelope paths and config IO are real."""
    import uuid
    from config import paths
    from vibe import system_secrets as system

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(system, "live_sealing_enabled", lambda: True)
    monkeypatch.setattr(api, "avault_supports_system_secrets", lambda: True)
    values, calls = {}, []

    def seal(key, value):
        token = uuid.uuid4().hex
        values[key, token] = value
        return {"key": key, "domain": "system", "id": token}

    def unseal(key, env):
        try:
            return values[key, env.get("id")]
        except KeyError:
            raise api.AvaultError("invalid envelope") from None

    def batch(*, items):
        calls.append([i["key"] for i in items])
        result = []
        for i in items:
            try:
                result.append(dict(key=i["key"], ok=True, plaintext_bytes=unseal(i["key"], i["envelope"])))
            except api.AvaultError:
                result.append(dict(key=i["key"], ok=False, code="corrupt_envelope"))
        return result

    from types import SimpleNamespace

    manager = SimpleNamespace(
        ensure_running=lambda: None,
        serves_current_binary=lambda: True,
        client=lambda: SimpleNamespace(system_unseal=batch),
    )
    monkeypatch.setattr(api, "_avault_agent_manager", lambda: manager)
    monkeypatch.setattr(api, "avault_system_seal", seal)
    monkeypatch.setattr(api, "avault_system_unseal", unseal)
    config = V2Config.default()
    from config.v2_config import DiscordConfig

    config.discord = DiscordConfig()
    config.save(paths.get_config_path())
    return system.SystemSecretStore(), calls


def test_live_im_and_backend_write_only_verified_envelopes(custody):
    import stat
    from sqlalchemy import select
    from storage.db import get_cached_sqlite_engine
    from storage.models import vault_secrets
    from vibe import system_secrets as system

    store, calls = custody
    expected = {SLACK: "xoxb-first-fixture", DISCORD: "discord-first-fixture", CLAUDE: "legacy-claude-fixture"}
    api.save_config({"slack": {"bot_token": expected[SLACK]}, "discord": {"bot_token": expected[DISCORD]}})
    # Claude native auth has its own owner. Existing V2Config credentials can
    # use the store without creating a new writer for Claude's native settings.
    store.put_and_commit({CLAUDE: expected[CLAUDE]})
    config = V2Config.load(store.config_path)
    text = store.config_path.read_text()
    for key, value in expected.items():
        item = BY_KEY[key]
        owner = item.owner(config)
        assert value not in text and not getattr(owner, item.field)
        assert getattr(owner, item.field + "_ref") == key
        path = store.path(key, getattr(owner, item.field + "_generation"))
        assert value not in path.read_text()
        if __import__("os").name != "nt":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert system.resolve_config_secrets(config).values == expected
    assert not system.resolve_config_secrets(config).errors
    assert calls[0] == list(expected)
    assert api.get_vault_secrets()["secrets"] == []
    with get_cached_sqlite_engine().connect() as conn:
        assert conn.execute(select(vault_secrets.c.name)).all() == []
    runtime = system.runtime_config(config)
    assert runtime.slack.bot_token == expected[SLACK]
    with pytest.raises(ValueError, match="must not be saved"):
        runtime.save(store.config_path)


def test_enabled_discord_rejects_explicit_clear_of_stored_token(custody):
    store, _ = custody
    api.save_config({"platforms": {"enabled": ["discord"], "primary": "discord"}, "discord": {"bot_token": "discord-fixture"}})
    original = V2Config.load(store.config_path).discord
    path = store.path(DISCORD, original.bot_token_generation)
    envelope = path.read_bytes()
    api.save_config({"discord": {"bot_token": "", "has_bot_token": True}})
    assert V2Config.load(store.config_path).discord.bot_token_generation == original.bot_token_generation
    before = store.config_path.read_bytes()
    with pytest.raises(ValueError, match=r"discord\.bot_token.*must be provided"):
        api.save_config({"discord": {"bot_token": ""}})
    assert store.config_path.read_bytes() == before and path.read_bytes() == envelope
    api.save_config({"platforms": {"enabled": [], "primary": "avibe"}, "discord": {"bot_token": ""}})
    assert not path.exists() and not V2Config.load(store.config_path).discord.bot_token_ref


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["renew", "cutover-service", "cutover-agent"])
async def test_backend_refresh_opens_only_its_credential_off_loop(custody, monkeypatch, route):
    import threading
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from core.agent_auth_service import AgentAuthService
    from vibe.system_secrets import SystemSecretStore

    store, calls = custody
    store.put_and_commit({CLAUDE: "claude-refresh-fixture", DISCORD: "discord-refresh-fixture"})
    agent = SimpleNamespace(renew_runtime=AsyncMock(), refresh_runtime_config=AsyncMock())
    agents = SimpleNamespace(agents={"claude": agent})
    if route == "cutover-service":
        agents.refresh_runtime_config = AsyncMock(return_value=True)
    service = AgentAuthService(SimpleNamespace(config=SimpleNamespace(), agent_service=agents))
    loop_thread = threading.get_ident()
    resolve = SystemSecretStore.resolve

    def worker_resolve(*args, **kwargs):
        assert threading.get_ident() != loop_thread, "custody read on the controller loop"
        return resolve(*args, **kwargs)

    monkeypatch.setattr(SystemSecretStore, "resolve", worker_resolve)
    if route == "renew":
        await service.renew_backend_runtime("claude")
        refreshed = agent.renew_runtime.await_args.args[0]
    else:
        await service._apply_backend_runtime_refresh("claude")
        refreshed = (agents.refresh_runtime_config if route == "cutover-service" else agent.refresh_runtime_config).await_args.args[-1]
    assert refreshed.api_key == "claude-refresh-fixture" and calls == [[CLAUDE]]


@pytest.mark.asyncio
async def test_antigravity_status_probes_sealed_key_without_changing_stored_presence(custody, tmp_path, monkeypatch):
    import threading
    from config.v2_config import update_config_fields
    from core.agent_auth_service import AgentAuthService
    from tests.helpers.antigravity_harness import FakeAgyAuthFixture
    from vibe.system_secrets import SystemSecretStore

    store, calls = custody
    fake = FakeAgyAuthFixture(tmp_path)
    value = "AIza-fixture-key-9999"
    key = "sys.agent.antigravity.default.api_key"
    fake.set_config({"expected_api_key": value})
    fake.set_state(authenticated=False)

    def select_gemini(cfg):
        cfg.agents.antigravity.auth_mode = "gemini-api-key"
        cfg.agents.antigravity.cli_path = str(fake.binary)

    update_config_fields(select_gemini)
    store.put_and_commit({key: value, DISCORD: "discord-status-fixture"})
    before = store.config_path.read_bytes()
    cfg = V2Config.load(store.config_path)
    monkeypatch.setattr(api, "load_config", lambda: cfg)
    resolve = SystemSecretStore.resolve
    loop_thread = threading.get_ident()

    def worker_resolve(*args, **kwargs):
        assert threading.get_ident() != loop_thread, "custody read on the Web event loop"
        return resolve(*args, **kwargs)

    monkeypatch.setattr(SystemSecretStore, "resolve", worker_resolve)
    status = await api.get_antigravity_auth_async()
    assert status["authenticated"] and status["credentials_present"] and status["has_api_key"]
    assert fake.rpc_methods() == ["initialize", "authenticate", "session/list"]
    assert calls == [[key]] and status["api_key_masked"] == cfg.agents.antigravity.api_key_masked
    assert status["api_key_length"] == len(value)
    assert value not in json.dumps(status) and not cfg.agents.antigravity.api_key

    # The explicit Settings connection test uses the same snapshot-bound credential.
    service = AgentAuthService(api._WebControllerStub())
    checked = await service._test_web_auth_owned("antigravity", model="gemini-4-neon")
    assert checked["authenticated"] and checked["inference_verified"]
    assert calls == [[key], [key]] and not cfg.agents.antigravity.api_key

    store.path(key, cfg.agents.antigravity.api_key_generation).unlink()
    fake.clear_logs()
    unavailable = await api.get_antigravity_auth_async()
    assert unavailable["has_api_key"] and unavailable["credentials_present"]
    assert not unavailable["authenticated"] and unavailable["active_auth_mode"] == "none"
    assert unavailable["error"] == "credential_unavailable" and unavailable["auth_mode_uncertain"]
    assert unavailable["api_key_masked"] == status["api_key_masked"]
    assert not fake.rpc_methods() and store.config_path.read_bytes() == before


def test_detached_reader_rotation_unpair_and_missing_current(custody):
    store, _ = custody
    store.put_and_commit({SLACK: "xoxb-before-fixture"})
    detached = V2Config.load(store.config_path)
    original = store.path(SLACK, detached.slack.bot_token_generation)
    store.put_and_commit({SLACK: "xoxb-after-fixture"})
    assert original.is_file()
    assert store.resolve(detached).values == {SLACK: "xoxb-before-fixture"}
    # Expired reader once the old generation is collected.
    assert store.gc_unreferenced_envelopes(grace_seconds=0) == 1
    assert store.resolve(detached).values == {SLACK: "xoxb-after-fixture"}
    current = V2Config.load(store.config_path)
    store.path(SLACK, current.slack.bot_token_generation).unlink()
    assert store.resolve(detached).errors == {SLACK: "envelope_missing"}
    store.delete_and_commit([SLACK])
    result = store.resolve(detached)
    assert not result.values and not result.errors


def test_seal_paused_before_publication_gc_and_stale_guard(custody, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from vibe import system_secrets as system
    from config.v2_config import update_config_fields

    store, _ = custody
    before = "xoxb-before-fixture"
    update_config_fields(lambda cfg: setattr(cfg.slack, "bot_token", before))
    sealed, resume = Event(), Event()
    original = system._verify

    def pause(key, value):
        result = original(key, value)
        sealed.set()
        assert resume.wait(5)
        return result

    monkeypatch.setattr(system, "_verify", pause)
    with ThreadPoolExecutor(max_workers=1) as exe:
        job = exe.submit(store.put_and_commit, {SLACK: before}, expected_plaintext={SLACK: before})
        try:
            assert sealed.wait(5)
            assert store.gc_unreferenced_envelopes(0) == 0
            assert not list(store.root.glob("*/*.envelope.json"))
            update_config_fields(lambda cfg: setattr(cfg.slack, "bot_token", "xoxb-live-fixture"))
        finally:
            resume.set()
        assert job.result() == set()
    assert not list(store.root.glob("*/*.envelope.json"))
    assert V2Config.load(store.config_path).slack.bot_token == "xoxb-live-fixture"


def test_commit_failure_does_not_undo_rotation(custody, monkeypatch):
    store, _ = custody
    store.put_and_commit({SLACK: "xoxb-before-fixture"})
    files = set(store.root.glob("*/*.envelope.json"))
    before = store.config_path.read_bytes()
    with monkeypatch.context() as patch:

        def fail(*args):
            raise OSError("no space")

        patch.setattr(V2Config, "_write_locked", fail)
        with pytest.raises(OSError):
            store.put_and_commit({SLACK: "xoxb-lost-fixture", DISCORD: "discord-lost-fixture"})
        assert set(store.root.glob("*/*.envelope.json")) == files
        assert store.config_path.read_bytes() == before
    store.put_and_commit({SLACK: "xoxb-current-fixture"})
    assert store.resolve(V2Config.load(store.config_path)).values == {SLACK: "xoxb-current-fixture"}


def test_batch_item_and_frame_errors(custody, monkeypatch):
    from vibe.avault_agent import AvaultAgentAuthorizationRequiredError

    store, calls = custody
    store.put_and_commit({SLACK: "xoxb-valid-fixture", DISCORD: "discord-bad-fixture"})
    config = V2Config.load(store.config_path)
    path = store.path(DISCORD, config.discord.bot_token_generation)
    doc = json.loads(path.read_text())
    doc["envelope"]["id"] = "not-present"
    path.write_text(json.dumps(doc))
    result = store.resolve(config)
    assert calls == [[SLACK, DISCORD]]
    assert result.values == {SLACK: "xoxb-valid-fixture"}
    assert result.errors == {DISCORD: "corrupt_envelope"}
    assert result.elapsed_ms >= 0

    def denied():
        raise AvaultAgentAuthorizationRequiredError("approval needed")

    monkeypatch.setattr(api._avault_agent_manager(), "ensure_running", denied)
    result = store.resolve(config)
    assert not result.values and set(result.errors.values()) == {"keychain_authorization_required"}
    assert len(result.errors) == 2


@pytest.mark.parametrize("name", ["instance_secret", "session_secret", "tunnel_token"])
def test_remote_ref_is_not_unbound_or_authority(tmp_path, monkeypatch, name):
    from config import paths
    from vibe.network_position import BindingState, binding_state

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = V2Config.default()
    cloud = config.remote_access.vibe_cloud
    setattr(cloud, name + "_ref", "sys.remote.vibe_cloud.default." + name)
    setattr(cloud, name + "_generation", GEN)
    config.save()
    assert binding_state(config) is BindingState.UNAVAILABLE
    assert binding_state(V2Config.read_network(paths.get_config_path())) is BindingState.UNAVAILABLE
