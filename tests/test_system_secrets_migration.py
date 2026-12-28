"""Post-confirmation, platform-local config credential lifecycle (no live custody)."""

import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from config.credential_fields import BY_KEY
from config.v2_config import V2Config, update_config_fields
from tests.test_system_secrets import DISCORD, FIELDS, SLACK, custody, section  # noqa: F401 -- shared custody fixture
from vibe import api, runtime, system_secrets as secrets


@pytest.fixture
def owner(custody, monkeypatch):
    # Use the real readiness record under a temporary instance lock. Never run
    # the service, supervisor, binary installer, or a platform SDK.
    runtime.acquire_service_instance_lock()
    monkeypatch.setattr(secrets, "sys", SimpleNamespace(platform="linux"))
    try:
        yield custody[0]
    finally:
        runtime.release_service_instance_lock()


def test_migration_waits_for_supervisor_then_collects_only_retired_generations(owner, monkeypatch):
    from vibe import restart_supervisor

    store = owner
    raw = json.loads(store.config_path.read_text())
    expected = {}
    for name, (group, values) in FIELDS.items():
        if group == "remote.vibe_cloud":
            continue
        if name in raw and raw[name] is None:
            raw[name] = {}
        section(raw, name).update(values)
        expected.update({f"sys.{group}.default.{k}": v for k, v in values.items()})
    raw["lark"]["app_id"] = "fixture-app"
    raw["remote_access"]["vibe_cloud"]["session_secret"] = "unmigrated-cloud-fixture"
    store.config_path.write_text(json.dumps(raw))
    before = store.config_path.read_bytes()
    seal = Mock(wraps=api.avault_system_seal)
    monkeypatch.setattr(api, "avault_system_seal", seal)
    # A started controller and a confirmed restart are separate observations.
    assert not secrets.maintain_config_credentials()
    runtime.mark_service_instance_started()
    job = {"job_id": "upgrade-fixture", "trigger": "upgrade", "state": "running", "ok": None}
    for state, ok in (("scheduled", None), ("running", None), ("failed", False)):
        restart_supervisor._write_status({**job, "state": state, "ok": ok})
        assert not secrets.maintain_config_credentials()
    assert store.config_path.read_bytes() == before and not seal.called
    restart_supervisor._write_status({**job, "state": "succeeded", "ok": True, "new_pid": os.getpid()})
    assert secrets.maintain_config_credentials()
    disk = store.config_path.read_text()
    assert all(v not in disk for v in expected.values())
    assert "unmigrated-cloud-fixture" in disk
    assert not list(store.config_path.parent.glob("*.bak*"))
    config = V2Config.load(store.config_path)
    assert store.resolve(config).values == expected
    assert seal.call_count == 1 + len(expected)
    retired = store.path(SLACK, config.slack.bot_token_generation)
    store.put_and_commit({SLACK: "xoxb-next-fixture"})
    seal.reset_mock()
    monkeypatch.setattr(api, "avault_supports_system_secrets", lambda: pytest.fail("empty preflight reached custody"))
    assert secrets.maintain_config_credentials() and retired.exists()
    os.utime(retired, (1, 1))
    assert secrets.maintain_config_credentials() and not retired.exists() and not seal.called
    for item in BY_KEY.values():
        gen = getattr(item.owner(V2Config.load()), item.field + "_generation", None)
        if gen:
            assert store.path(item.key, gen).is_file()


@pytest.mark.parametrize("mode", ["mac-headless", "unavailable", "probe-failed", "repaired", "unpinned", "bad-config"])
def test_deferred_plaintext_is_silent_and_untouched(owner, monkeypatch, caplog, mode):
    from logging import INFO

    runtime.mark_service_instance_started()
    update_config_fields(lambda cfg: setattr(cfg.slack, "bot_token", "xoxb-deferred-fixture"))
    if mode == "bad-config":
        owner.config_path.write_bytes(b'{"secret":"xoxb-deferred-fixture"')
    before = owner.config_path.read_bytes()
    supported = Mock(side_effect=([False, True] if mode == "repaired" else None), return_value=mode == "probe-failed")
    repair = Mock()
    monkeypatch.setattr(api, "avault_supports_system_secrets", supported)
    monkeypatch.setattr(api, "ensure_avault_installed", repair)
    monkeypatch.setattr(api, "AVAULT_VERSION", "0.1.14" if mode == "unpinned" else "0.1.15")
    if mode == "mac-headless":
        monkeypatch.setattr(secrets, "sys", SimpleNamespace(platform="darwin"))
        monkeypatch.setattr(api, "macos_login_session_state", lambda: "no_gui_session")
    if mode == "probe-failed":
        monkeypatch.setattr(api, "avault_system_unseal", lambda *a: b"wrong-value")
    with caplog.at_level(INFO):
        assert secrets.maintain_config_credentials()
    assert repair.call_count == int(mode in {"unavailable", "repaired"})
    assert supported.call_count == {"mac-headless": 0, "bad-config": 0, "repaired": 2, "unavailable": 2}.get(mode, 1)
    assert "xoxb-deferred-fixture" not in caplog.text
    assert not list(owner.config_path.parent.glob("*.bak*"))
    if mode == "repaired":
        assert V2Config.load().slack.bot_token_ref == SLACK
    else:
        assert owner.config_path.read_bytes() == before and not owner.root.exists()
        if mode != "mac-headless":
            assert "plaintext_deferred" in caplog.text
        if mode != "bad-config":
            assert secrets.controller_config(V2Config.load()).system_credentials.summary() == {
                "state": "ok", "affected_platforms": []}


@pytest.mark.parametrize(
    ("session_state", "expected"),
    [
        ("healthy", True),
        ("no_gui_session", False),
        ("outside_gui_session", False),
        ("stale_login_session", False),
        ("unknown", False),
    ],
)
def test_macos_automatic_sealing_requires_healthy_aqua_session(owner, monkeypatch, session_state, expected):
    runtime.mark_service_instance_started()
    update_config_fields(lambda cfg: setattr(cfg.slack, "bot_token", "xoxb-macos-aqua-fixture"))
    monkeypatch.setattr(secrets, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(api, "macos_login_session_state", lambda: session_state)
    assert secrets._automatic_sealing_allowed() is expected
    assert secrets.maintain_config_credentials() is True
    loaded = V2Config.load()
    if expected:
        assert loaded.slack.bot_token == ""
        assert loaded.slack.bot_token_ref == SLACK
    else:
        assert loaded.slack.bot_token == "xoxb-macos-aqua-fixture"
        assert loaded.slack.bot_token_ref is None


def test_migration_skips_a_field_edited_after_preflight(owner, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    runtime.mark_service_instance_started()
    update_config_fields(lambda cfg: setattr(cfg.slack, "bot_token", "xoxb-old-fixture"))
    sealed, resume = Event(), Event()
    verify = secrets._verify

    def pause(key, value):
        result = verify(key, value)
        if key == SLACK:
            sealed.set()
            assert resume.wait(5)
        return result

    monkeypatch.setattr(secrets, "_verify", pause)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(secrets.maintain_config_credentials)
        try:
            assert sealed.wait(5)
            update_config_fields(lambda cfg: setattr(cfg.slack, "bot_token", "xoxb-replacement-fixture"))
        finally:
            resume.set()
        assert future.result()
    assert V2Config.load().slack.bot_token == "xoxb-replacement-fixture" and not owner.root.exists()


def test_sealed_gemini_account_menu_uses_the_generation_actually_opened(custody, monkeypatch):
    from config.v2_compat import to_app_config
    from modules.agents.antigravity.models import (
        account_cache_identity, auth_config_fingerprint, read_antigravity_live_models, record_antigravity_live_models,
    )

    store, _ = custody
    key = "sys.agent.antigravity.default.api_key"

    def enable(cfg):
        cfg.agents.antigravity.enabled = True
        cfg.agents.antigravity.auth_mode = "gemini-api-key"

    update_config_fields(enable)
    store.put_and_commit({key: "fixture-gemini-1"})
    first = V2Config.load()
    for index in (1, 2):
        if index == 2:
            store.put_and_commit({key: "fixture-gemini-2"})
            assert read_antigravity_live_models() is None
            store.gc_unreferenced_envelopes(0)  # Detached reader follows the new generation.
        config = to_app_config(secrets.runtime_config(first)).antigravity
        assert config.api_key == f"fixture-gemini-{index}"
        model = f"fixture-account-{index}-exclusive"
        record_antigravity_live_models(config, {"configOptions": [{"id": "model", "options": [{"value": model}]}]},
                                      auth_fingerprint=auth_config_fingerprint(config))
        with monkeypatch.context() as patch:
            patch.setattr(secrets.SystemSecretStore, "resolve", lambda *a, **kw: pytest.fail("custody in passive read"))
            assert account_cache_identity(config) == api._direct_menu_scope("antigravity").identity
            assert read_antigravity_live_models() == [{"id": model}]
            assert api.antigravity_models(schedule_refresh=False)["models"] == [model]
            assert [r["value"] for r in api.agent_model_options("antigravity", cached_only=True)["models"]] == [model]
    assert read_antigravity_live_models(first) == [{"id": "fixture-account-1-exclusive"}]


def test_migrating_a_running_gemini_backend_keeps_its_account_authority(owner):
    from config.v2_compat import to_app_config
    from modules.agents.antigravity.models import account_cache_identity, read_antigravity_live_models, record_antigravity_live_models

    def setup(cfg):
        cfg.agents.antigravity.enabled = True
        cfg.agents.antigravity.auth_mode = "gemini-api-key"
        cfg.agents.antigravity.api_key = "fixture-already-running"

    update_config_fields(setup)
    running = to_app_config(V2Config.load()).antigravity
    legacy = account_cache_identity(running)

    def publish(row, cfg=running):
        record_antigravity_live_models(cfg, {"configOptions": [{"id": "model", "options": [{"value": row}]}]},
                                       auth_fingerprint=legacy)

    publish("before-migration")
    runtime.mark_service_instance_started()
    assert secrets.maintain_config_credentials()
    saved = V2Config.load()
    assert saved.agents.antigravity.api_key_generation and not saved.agents.antigravity.api_key
    assert read_antigravity_live_models() == [{"id": "before-migration"}]
    publish("late-acp-observation")
    assert read_antigravity_live_models() == [{"id": "late-acp-observation"}]
    resolved = secrets.controller_config(saved).antigravity
    assert resolved.api_key_generation == saved.agents.antigravity.api_key_generation
    publish("after-reload", resolved)
    assert api.antigravity_models(schedule_refresh=False)["models"] == ["after-reload"]
    binding = saved.agents.antigravity.api_key_inventory_binding
    assert binding not in json.dumps(api.config_to_payload(saved))
    api.save_config({"agents": {"antigravity": {"api_key_inventory_binding": "forged"}}})
    assert V2Config.load().agents.antigravity.api_key_inventory_binding == binding
    # A changed endpoint cannot select the old account even before key rotation.
    update_config_fields(lambda cfg: setattr(cfg.agents.antigravity, "base_url", "https://example.invalid"))
    assert read_antigravity_live_models() is None
    update_config_fields(lambda cfg: setattr(cfg.agents.antigravity, "base_url", None))
    assert read_antigravity_live_models() == [{"id": "after-reload"}]
    owner.put_and_commit({"sys.agent.antigravity.default.api_key": "fixture-rotated"})
    publish("obsolete")
    assert read_antigravity_live_models() is None
    assert not V2Config.load().agents.antigravity.api_key_inventory_binding


def test_only_consumed_im_credentials_can_pause_an_enabled_transport(custody):
    from config.v2_config import TelegramConfig

    store, calls = custody
    def setup(cfg):
        cfg.slack.bot_token = "xoxb-working"
        cfg.telegram = TelegramConfig(bot_token="123:working")
        cfg.platforms.enabled = ["slack", "telegram"]

    update_config_fields(setup)
    unused = {"sys.im.slack.default.signing_secret": "fixture-signature",
              "sys.im.telegram.default.webhook_secret_token": "fixture-webhook", DISCORD: "fixture-disabled"}
    store.put_and_commit(unused)
    config = V2Config.load()
    for key in unused:
        item = BY_KEY[key]
        store.path(key, getattr(item.owner(config), item.field + "_generation")).unlink()
    runtime_cfg = secrets.controller_config(config)
    assert runtime_cfg.enabled_platforms() == ["slack", "telegram"]
    assert runtime_cfg.system_credentials.summary() == {"state": "ok", "affected_platforms": []} and not calls
    # An explicitly configured socket token is consumed even though Slack
    # setup also supports bot-token-only installs.
    key = "sys.im.slack.default.app_token"
    store.put_and_commit({key: "xapp-damaged"})
    config = V2Config.load()
    store.path(key, config.slack.app_token_generation).unlink()
    runtime_cfg = secrets.controller_config(config)
    assert runtime_cfg.enabled_platforms() == ["telegram"]
    assert runtime_cfg.system_credentials.summary() == {"state": "needs_reentry", "affected_platforms": ["slack"]}


@pytest.mark.asyncio
async def test_platform_fault_isolation_health_and_cross_process_authorization_recovery(custody, monkeypatch):
    from core import internal_server
    from tests.test_controller_platform_reconcile import _controller, _Descriptor
    from vibe import avault_authorization, internal_client, ui_server
    from vibe.avault_agent import AvaultAgentAuthorizationRequiredError

    store, _ = custody

    def setup(cfg):
        cfg.platforms.enabled = ["slack", "discord"]
        cfg.platforms.primary = "slack"
        cfg.discord.bot_token = "fixture-discord-untouched"

    update_config_fields(setup)
    store.put_and_commit({SLACK: "xoxb-approval-fixture"})
    saved = V2Config.load()
    before = store.config_path.read_bytes()
    path = store.path(SLACK, saved.slack.bot_token_generation)
    envelope = path.read_bytes()
    path.write_bytes(b"{}")
    controller = _controller(secrets.controller_config(saved))
    assert controller.enabled_platforms == ["discord"] and controller.primary_platform == "discord"
    assert set(controller.im_clients) == {"discord", "avibe"}
    discord, web = controller.im_clients["discord"], controller.im_clients["avibe"]
    monkeypatch.setattr("core.controller.get_platform_descriptor", _Descriptor)
    internal = internal_server.create_app(controller)

    async def health_identity():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=internal), base_url="http://test") as client:
            return (await client.get("/internal/health")).json()

    monkeypatch.setattr(internal_client, "health_identity", health_identity)

    async def assert_health(state, affected):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_server.app), base_url="http://localhost") as client:
            response = await client.get("/api/health")
        assert response.status_code == 200
        health = response.json()['system_credentials']
        assert health == {'state': state, 'affected_platforms': affected, 'outside_gui_session': [],
                          'platform_state': state, 'platform_affected': affected,
                          'remote_access': 'ok', 'remote_access_storage': 'plain', 'remote_access_since': None,
                          'desktop_managed': False}

    await assert_health("needs_reentry", ["slack"])
    path.write_bytes(envelope)
    with monkeypatch.context() as patch:
        # The service and UI/CLI share only the authorization record, not an event loop.
        def denied():
            raise AvaultAgentAuthorizationRequiredError("approval fixture")

        patch.setattr(api._avault_agent_manager(), "ensure_running", denied)
        patch.setattr(api, "macos_login_session_state", lambda: "healthy")
        # On Windows the system store uses its one-shot transport.
        def denied_cli(*a):
            raise api._avault_authorization_required()

        patch.setattr(api, "avault_system_unseal", denied_cli)
        await controller.reconcile_platforms()
        assert avault_authorization.authorization_required()
        await assert_health("needs_mac_approval", ["slack"])
        await controller._recover_platform_credentials()
        assert "slack" not in controller.im_clients
    avault_authorization.clear_authorization_required()
    await controller._recover_platform_credentials()
    await assert_health("ok", [])
    assert controller.im_clients["slack"].config.bot_token == "xoxb-approval-fixture"
    assert controller.im_clients["discord"] is discord and controller.im_clients["avibe"] is web
    assert before == store.config_path.read_bytes()


def test_maintain_config_credentials_migrates_model_hub_after_readiness(owner, monkeypatch):
    from config import paths
    from vibe.model_hub_runtime.state import EngineStateStore

    _ = owner
    model_hub_root = paths.get_runtime_dir() / "model-hub" / "state"
    engine_store = EngineStateStore(model_hub_root)
    with monkeypatch.context() as patch:
        patch.setattr(secrets, "live_sealing_enabled", lambda: False)
        ref = engine_store.store_api_key("sk-fixture-model-hub-secret", vendor="openai", protocol="openai_chat")
    raw_before = (model_hub_root / "credentials" / f"{ref}.json").read_text(encoding="utf-8")
    assert "sk-fixture-model-hub-secret" in raw_before

    assert secrets.maintain_config_credentials() is False
    assert "sk-fixture-model-hub-secret" in (model_hub_root / "credentials" / f"{ref}.json").read_text(encoding="utf-8")

    runtime.mark_service_instance_started()
    assert secrets.maintain_config_credentials() is True
    raw_after = (model_hub_root / "credentials" / f"{ref}.json").read_text(encoding="utf-8")
    assert "sk-fixture-model-hub-secret" not in raw_after
    assert engine_store.read_api_key(ref) == "sk-fixture-model-hub-secret"
