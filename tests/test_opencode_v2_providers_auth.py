"""Focused unit and contract tests for OpenCode 2.x providers, auth, readiness, and picker proof (F5, F7, F8, F9, F10)."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from config.v2_config import V2Config
from modules.agents.native_sessions.opencode import OpenCodeNativeSessionProvider
from modules.agents.opencode import picker_inventory
from modules.agents.opencode.server import generation_records_dir
from modules.agents.opencode.v2_client import (
    PROTOCOL_V2,
    OpenCodeSharedIntegrationError,
    OpenCodeV2ServerClient,
    read_v2_credential_metadata_sync,
    v2_generation_plugin_dir,
)
from vibe import api, internal_client, opencode_config
from vibe.cli_health import cli_version


def _write_v2_credential_db(db_path: Path, rows: list[tuple[str, str, int, str | None, str | None, str]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as con:
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS credential (
                id TEXT PRIMARY KEY,
                integration_id TEXT,
                active INTEGER,
                connector_id TEXT,
                method_id TEXT,
                value TEXT
            )
            """
        )
        con.executemany(
            "INSERT OR REPLACE INTO credential VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )


def _setup_direct_opencode_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, enabled: bool = False) -> Path:
    home = tmp_path / "home"
    avibe_home = tmp_path / "avibe"
    xdg_data = tmp_path / "data"
    xdg_config = home / ".config"
    for d in (home, avibe_home, xdg_data, xdg_config):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AVIBE_HOME", str(avibe_home))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config))
    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    db_path = xdg_data / "opencode" / "opencode.db"
    monkeypatch.setattr(OpenCodeNativeSessionProvider, "default_db_path", classmethod(lambda cls, p=db_path: p))

    cfg = V2Config.default()
    cfg.agents.opencode.enabled = enabled
    cfg.model_hub.agents["opencode"].mode = "direct"
    cfg.save()
    return db_path


# ---------------------------------------------------------------------------
# F10: Scoped V2 credential cleanup & atomic provider auth settings writes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f10_unrelated_and_inactive_v2_credentials_do_not_block_offline_save_or_delete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=False)
    # Real OpenCode 2.0.32 deletes disconnected rows rather than leaving active=0;
    # an active=0 row is only inactive when shadowed by a higher-ranked row for the same integration.
    _write_v2_credential_db(
        db_path,
        [
            ("cred_gh", "github-copilot", 1, "github-copilot", "device", '{"type":"oauth"}'),
            ("cred_gh_old", "github-copilot", 0, "github-copilot", "device", '{"type":"oauth"}'),
        ],
    )
    lease = AsyncMock(return_value=None)
    monkeypatch.setattr(api, "_opencode_lease", lease)
    monkeypatch.setattr(api, "restart_backend", lambda _b: {"ok": True, "apply_on_next_start": True})

    save_res = await api._save_opencode_provider_auth_async(
        "openai", None, "https://relay.example/v1", config_api_key="sk-synth-openai"
    )
    assert save_res == {"ok": True}
    assert lease.await_count == 0
    cfg = opencode_config.load_first_opencode_user_config().config
    assert cfg["provider"]["openai"]["options"]["apiKey"] == "sk-synth-openai"
    assert cfg["provider"]["openai"]["options"]["baseURL"] == "https://relay.example/v1"

    # Omitted base_url keeps existing baseURL; explicit None clears it.
    res_keep = await api._save_opencode_provider_auth_async(
        "openai", None, api._BASE_URL_UNCHANGED, config_api_key="sk-synth-openai-2"
    )
    assert res_keep == {"ok": True}
    cfg = opencode_config.load_first_opencode_user_config().config
    assert cfg["provider"]["openai"]["options"]["apiKey"] == "sk-synth-openai-2"
    assert cfg["provider"]["openai"]["options"]["baseURL"] == "https://relay.example/v1"

    res_clear = await api._save_opencode_provider_auth_async("openai", None, None)
    assert res_clear == {"ok": True}
    cfg = opencode_config.load_first_opencode_user_config().config
    assert cfg["provider"]["openai"]["options"]["apiKey"] == "sk-synth-openai-2"
    assert "baseURL" not in cfg["provider"]["openai"]["options"]

    del_res = await api.delete_opencode_provider_auth_async("openai")
    assert del_res["ok"] is True
    assert lease.await_count == 0
    cfg_after = opencode_config.load_first_opencode_user_config().config
    assert "openai" not in (cfg_after.get("provider") or {})


@pytest.mark.asyncio
async def test_f10_failed_cleanup_and_write_error_preserve_existing_config_and_unrelated_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=False)
    opencode_config.upsert_opencode_provider_auth_settings(
        "anthropic", api_key="sk-keep-anth", base_url="https://anth.example/v1"
    )
    opencode_config.upsert_opencode_provider_auth_settings(
        "openai", api_key="sk-prev-openai", base_url="https://prev.example/v1"
    )
    _write_v2_credential_db(
        db_path,
        [("cred_oa_active", "openai", 1, None, None, '{"type":"key","key":"SYNTH_NATIVE"}')],
    )
    monkeypatch.setattr(api, "_opencode_lease", AsyncMock(return_value=None))
    monkeypatch.setattr(api, "restart_backend", lambda _b: {"ok": True, "apply_on_next_start": True})

    # Active target V2 credential + disabled backend: save fails BEFORE mutating opencode.json.
    save_fail = await api._save_opencode_provider_auth_async(
        "openai", None, "https://new.example/v1", config_api_key="sk-new-openai"
    )
    assert save_fail["ok"] is False
    cfg = opencode_config.load_first_opencode_user_config().config
    assert cfg["provider"]["openai"]["options"] == {
        "apiKey": "sk-prev-openai",
        "baseURL": "https://prev.example/v1",
    }
    assert cfg["provider"]["anthropic"]["options"] == {
        "apiKey": "sk-keep-anth",
        "baseURL": "https://anth.example/v1",
    }

    # Invalid base_url never triggers destructive native cleanup.
    delete_spy = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(api, "_delete_opencode_provider_auth_async", delete_spy)
    bad_url = await api._save_opencode_provider_auth_async(
        "openai", None, "ftp://bad.example", config_api_key="sk-new-openai"
    )
    assert bad_url["ok"] is False
    assert delete_spy.await_count == 0

    # Active target V2 credential + failed cleanup on delete must NOT delete static key.
    monkeypatch.setattr(
        api,
        "_delete_opencode_provider_auth_async",
        AsyncMock(return_value={"ok": False, "message": "OpenCode is disabled in V2Config"}),
    )
    del_fail = await api.delete_opencode_provider_auth_async("openai")
    assert del_fail["ok"] is False
    cfg = opencode_config.load_first_opencode_user_config().config
    assert cfg["provider"]["openai"]["options"]["apiKey"] == "sk-prev-openai"

    # Injected atomic write failure leaves previous openai + unrelated anthropic intact.
    db_path.unlink()
    monkeypatch.setattr(
        opencode_config,
        "_write_opencode_config",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("injected disk full")),
    )
    write_fail = await api._save_opencode_provider_auth_async(
        "openai", None, "https://broken.example/v1", config_api_key="sk-should-not-persist"
    )
    assert write_fail["ok"] is False and "injected disk full" in write_fail["message"]
    cfg = opencode_config.load_first_opencode_user_config().config
    assert cfg["provider"]["openai"]["options"] == {
        "apiKey": "sk-prev-openai",
        "baseURL": "https://prev.example/v1",
    }
    assert cfg["provider"]["anthropic"]["options"] == {
        "apiKey": "sk-keep-anth",
        "baseURL": "https://anth.example/v1",
    }


@pytest.mark.asyncio
async def test_f10_shared_alias_still_checks_target_integration_and_preserves_protection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=True)
    cfg_path = tmp_path / "home" / ".config" / "opencode" / "opencode.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps({"providers": {"openai-alias": {"integrationID": "openai", "settings": {"apiKey": "sk-alias"}}}}),
        encoding="utf-8",
    )
    _write_v2_credential_db(
        db_path,
        [("cred_oa", "openai", 1, None, None, '{"type":"key","key":"SYNTH_SHARED"}')],
    )
    cleanup = AsyncMock(return_value={"ok": False, "shared_integration": True, "message": "shared"})
    monkeypatch.setattr(api, "_delete_opencode_provider_auth_async", cleanup)
    monkeypatch.setattr(api, "restart_backend", lambda _b: {"ok": True})

    res = await api.delete_opencode_provider_auth_async("openai-alias")
    assert res["ok"] is True
    assert cleanup.await_count == 1
    cfg = opencode_config.load_first_opencode_user_config().config
    assert "apiKey" not in cfg.get("providers", {}).get("openai-alias", {}).get("settings", {})


# ---------------------------------------------------------------------------
# F5: OpenCode v2.0.32 CLI version parsing & V2 credential auth classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("opencode v2.0.32\n", "2.0.32"),
        ("v22.18.0\n", None),
        ("1.19.6\n", "1.19.6"),
        ("opencode 1.19.6\n", "1.19.6"),
        ("INFO refreshing catalog\nopencode v2.0.32\n", "2.0.32"),
        ("opencode dev\n", "dev"),
        ("local\n", "local"),
        ("opencode vdev\n", None),
        ("Error: boom 2.0.32\n", None),
    ],
)
def test_f5_cli_version_recognizes_v2_and_preserves_v1(stdout: str, expected: str | None) -> None:
    assert cli_version("opencode", stdout, "") == expected


@pytest.mark.asyncio
async def test_f5_get_backend_connection_distinguishes_v2_api_key_vs_oauth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=True)
    monkeypatch.setattr(
        api,
        "detect_cli_async",
        AsyncMock(return_value={"found": True, "status": "ok", "version": "2.0.32", "path": "opencode"}),
    )
    monkeypatch.setattr(
        internal_client,
        "backend_application",
        AsyncMock(return_value={"status_code": 200, "body": {"ok": True, "state": "applied"}}),
    )

    # Real 2.0.32 /connect/key row: NULL connector_id/method_id + {"type":"key",...}
    _write_v2_credential_db(
        db_path,
        [("cred_key", "openai", 1, None, None, '{"type":"key","key":"NEVER_LEAK_ME"}')],
    )
    meta = read_v2_credential_metadata_sync(db_path=db_path)
    assert meta[0]["auth_type"] == "key"
    assert "NEVER_LEAK_ME" not in json.dumps(meta)

    res_key = await api.get_backend_connection("opencode")
    assert res_key["cli_status"] == "ok"
    assert res_key["auth"] == "api_key"

    # Real 2.0.32 OAuth row: method_id + {"type":"oauth",...}
    db_path.unlink()
    _write_v2_credential_db(
        db_path,
        [("cred_oauth", "github-copilot", 1, "github-copilot", "device", '{"type":"oauth","access":"NEVER_LEAK"}')],
    )
    res_oauth = await api.get_backend_connection("opencode")
    assert res_oauth["auth"] == "subscription"


# ---------------------------------------------------------------------------
# F7, F8 (v2_client), F9: Catalog, Hub filtering, alias resolution, OAuth answer
# ---------------------------------------------------------------------------


async def _start_mock_v2_server(handlers: dict) -> tuple[web.AppRunner, str]:
    app = web.Application()
    for method, path, fn in handlers["routes"]:
        app.router.add_route(method, path, fn)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}"


@pytest.mark.asyncio
async def test_f7_f8_f9_v2_client_catalog_hub_isolation_alias_and_oauth_answer() -> None:
    call_order: list[str] = []
    oauth_bodies: list[dict] = []
    hub_mode = {"on": False}

    async def handle_models(_req):
        call_order.append("/api/model")
        return web.json_response({"data": []})

    async def handle_providers(_req):
        call_order.append("/api/provider")
        if hub_mode["on"]:
            return web.json_response(
                {
                    "data": [
                        {
                            "id": "avibe-openai-responses",
                            "name": "Avibe Hub",
                            "integrationID": "avibe-openai-responses",
                            "activation": "enabled",
                        }
                    ]
                }
            )
        return web.json_response(
            {
                "data": [
                    {
                        "id": "opencode",
                        "name": "OpenCode",
                        "integrationID": "opencode",
                        "activation": "enabled",
                        "settings": {"apiKey": "public", "baseURL": "https://opencode.ai/inference/openai/v1"},
                    }
                ]
            }
        )

    async def handle_integrations(_req):
        return web.json_response(
            {
                "data": [
                    {
                        "id": "openai",
                        "name": "OpenAI",
                        "methods": [{"type": "key"}],
                        "connections": [{"type": "credential", "id": "cred_1", "method": "key"}]
                        if hub_mode["on"]
                        else [],
                    },
                    {"id": "anthropic", "name": "Anthropic", "methods": [{"type": "key"}], "connections": []},
                    {
                        "id": "github-copilot",
                        "name": "GitHub Copilot",
                        "methods": [
                            {"type": "env", "names": ["GITHUB_TOKEN"]},
                            {
                                "id": "device",
                                "type": "oauth",
                                "label": "Login with GitHub Copilot",
                                "form": [{"key": "deploymentType", "required": True, "type": "string"}],
                            },
                        ],
                        "connections": [],
                    },
                ]
            }
        )

    async def handle_config(_req):
        return web.json_response(
            [
                {
                    "type": "document",
                    "info": {
                        "providers": {
                            "openai-alias": {"integrationID": "openai", "settings": {"apiKey": "sk-alias"}}
                        }
                    },
                }
            ]
        )

    async def handle_credentials(_req):
        return web.json_response({"data": [{"id": "cred_1", "integrationID": "openai"}]})

    async def handle_oauth(req):
        body = await req.json()
        oauth_bodies.append(body)
        return web.json_response(
            {"data": {"attemptID": "att_1", "url": "https://github.com/login/device", "mode": "auto"}}
        )

    runner, base_url = await _start_mock_v2_server(
        {
            "routes": [
                ("GET", "/api/model", handle_models),
                ("GET", "/api/provider", handle_providers),
                ("GET", "/api/integration", handle_integrations),
                ("GET", "/api/config", handle_config),
                ("GET", "/api/credential", handle_credentials),
                ("POST", "/api/integration/{iid}/connect/oauth", handle_oauth),
            ]
        }
    )
    client = OpenCodeV2ServerClient(base_url=base_url, auth_secret="synth-secret", generation_id="ocg_test")
    try:
        # F7 + F8: Fresh Direct install surfaces all integrations, warms /api/model first,
        # and does not mark unauthenticated public 'opencode' as connected.
        gp = await client.get_providers()
        assert call_order[:2] == ["/api/model", "/api/provider"]
        ids = {p["id"] for p in gp["all"]}
        assert {"opencode", "openai", "anthropic", "github-copilot"}.issubset(ids)
        assert "opencode" not in gp["connected"]

        # F7 Hub mode: hides avibe-*, retains native integrations + live connections,
        # and preserves alias integrationID resolution for shared credential protection.
        hub_mode["on"] = True
        client._active_model_hub_provider_ids = lambda: ("avibe-openai-responses",)
        gp_hub = await client.get_providers()
        hub_ids = {p["id"] for p in gp_hub["all"]}
        assert "avibe-openai-responses" not in hub_ids
        assert "avibe-openai-responses" not in gp_hub["connected"]
        assert "openai" in hub_ids and "openai" in gp_hub["connected"]

        iid, siblings = await client._resolve_integration_id("openai-alias")
        assert iid == "openai"
        assert set(siblings) == {"openai", "openai-alias"}
        with pytest.raises(OpenCodeSharedIntegrationError):
            await client.remove_provider_auth("openai-alias")

        # F9: Forward declared prompt_answers under V2 "answer" key, filtering undeclared keys.
        oauth_res = await client.start_provider_oauth(
            "github-copilot",
            method=1,
            prompt_answers={"deploymentType": "github.com", "undeclaredExtra": "ignored"},
        )
        assert oauth_res["attemptID"] == "att_1"
        assert oauth_bodies[-1] == {"methodID": "device", "answer": {"deploymentType": "github.com"}}
    finally:
        await client.close_http_session()
        await runner.cleanup()


# ---------------------------------------------------------------------------
# F8: Direct picker proof for V1 & V2 config namespaces without relaxing checks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("disk_config", "server_config"),
    [
        (
            {"provider": {"openai": {"options": {"apiKey": "sk-v1-key"}}}},
            {"providers": {"openai": {"settings": {"apiKey": "sk-v1-key"}}}},
        ),
        (
            {"providers": {"openai": {"settings": {"apiKey": "sk-v2-key"}}}},
            {"providers": {"openai": {"settings": {"apiKey": "sk-v2-key"}}}},
        ),
    ],
)
async def test_f8_picker_inventory_accepts_v1_and_v2_config_namespaces_on_v2_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, disk_config: dict, server_config: dict
) -> None:
    _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=True)
    cwd = (tmp_path / "proj").resolve()
    cwd.mkdir()
    fake_bin = tmp_path / "opencode"
    fake_bin.write_text("#!/bin/sh\necho opencode v2.0.32\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    cfg_path = tmp_path / "home" / ".config" / "opencode" / "opencode.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(disk_config), encoding="utf-8")

    gen_id = "ocg_picker_v2"
    expected_plugin = str(v2_generation_plugin_dir(generation_records_dir(), gen_id))
    proof = picker_inventory.launch_proof(str(fake_bin), dict(os.environ))
    assert proof is not None

    class _FakeV2Server:
        protocol = PROTOCOL_V2
        generation_id = gen_id
        picker_launch_proof = proof

        def has_served_directory(self, directory: str) -> bool:
            return directory == str(cwd)

        async def direct_picker_get(self, endpoint: str, directory: str) -> dict:
            if endpoint == "/path":
                return {"directory": directory}
            if endpoint == "/config":
                return {
                    **server_config,
                    "plugins": [{"package": expected_plugin}],
                    "policies": [{"action": "tool.use", "resource": "skill", "effect": "deny"}],
                }
            raise AssertionError(endpoint)

        async def direct_picker_providers(self, _directory: str) -> list[dict]:
            return [
                {
                    "id": "openai",
                    "models": {"gpt-5": {"id": "gpt-5", "providerID": "openai", "name": "GPT-5"}},
                }
            ]

    @asynccontextmanager
    async def borrow():
        yield _FakeV2Server()

    controller = SimpleNamespace(agent_service=SimpleNamespace(agents={"opencode": SimpleNamespace(borrow_picker_server=borrow)}))
    models = await picker_inventory.discover(controller, str(fake_bin), str(cwd))
    assert [m.id for m in models] == ["openai/gpt-5"]


def test_f8_picker_inventory_still_rejects_ambiguous_mixed_namespaces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=True)
    cwd = (tmp_path / "proj").resolve()
    cwd.mkdir()
    cfg_path = tmp_path / "home" / ".config" / "opencode" / "opencode.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "provider": {"openai": {"options": {"apiKey": "sk-1"}}},
                "providers": {"anthropic": {"settings": {"apiKey": "sk-2"}}},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="ambiguous native provider layers"):
        picker_inventory._scope(str(cwd))


def test_f10_atomic_config_write_preserves_old_file_on_failure_and_keeps_symlink_and_0600(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import config.atomic_io as atomic_io

    _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=False)
    real_target = tmp_path / "dotfiles" / "opencode.json"
    real_target.parent.mkdir(parents=True, exist_ok=True)
    initial_doc = {"provider": {"anthropic": {"options": {"apiKey": "sk-keep"}}}}
    real_target.write_text(json.dumps(initial_doc, indent=2) + "\n", encoding="utf-8")

    link_path = tmp_path / "home" / ".config" / "opencode" / "opencode.json"
    link_path.parent.mkdir(parents=True, exist_ok=True)
    link_path.symlink_to(real_target)

    # Atomic write through symlink updates real target, preserves symlink, and enforces 0600.
    opencode_config.upsert_opencode_provider_auth_settings(
        "openai", api_key="sk-new", base_url="https://relay.example/v1"
    )
    assert link_path.is_symlink()
    assert link_path.resolve() == real_target.resolve()
    assert (real_target.stat().st_mode & 0o777) == 0o600
    saved = json.loads(real_target.read_text(encoding="utf-8"))
    assert saved["provider"]["openai"]["options"] == {
        "apiKey": "sk-new",
        "baseURL": "https://relay.example/v1",
    }
    assert saved["provider"]["anthropic"]["options"]["apiKey"] == "sk-keep"

    # A failure at replace_snapshot leaves the previous file intact with no temp files left behind.
    monkeypatch.setattr(
        atomic_io,
        "replace_snapshot",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("simulated atomic replace failure")),
    )
    with pytest.raises(OSError, match="simulated atomic replace failure"):
        opencode_config.upsert_opencode_provider_auth_settings(
            "openai", api_key="sk-truncated", base_url="https://broken.example/v1"
        )
    after_fail = json.loads(real_target.read_text(encoding="utf-8"))
    assert after_fail == saved
    assert list(real_target.parent.glob("*.tmp")) == []


def test_f8_picker_inventory_attributes_opencode_go_only_when_opencode_api_key_is_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=True)
    cwd = (tmp_path / "proj").resolve()
    cwd.mkdir()

    # Without OPENCODE_API_KEY: only openai is in scope, opencode-go is NOT granted.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-only")
    monkeypatch.delenv("OPENCODE_API_KEY", raising=False)
    scope_without = picker_inventory._scope(str(cwd))
    assert set(scope_without.providers) == {"openai"}

    # With OPENCODE_API_KEY: both opencode and opencode-go are attributed to OPENCODE_API_KEY.
    monkeypatch.setenv("OPENCODE_API_KEY", "sk-opencode-shared")
    scope_with = picker_inventory._scope(str(cwd))
    assert set(scope_with.providers) == {"openai", "opencode", "opencode-go"}
    assert scope_with.providers["opencode"] == scope_with.providers["opencode-go"]


# ---------------------------------------------------------------------------
# V2 URL-only save, stale V1 auth.json isolation, and version selection
# ---------------------------------------------------------------------------


def _setup_auth_save_case(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    cli_version: str | None,
    enabled: bool = False,
    v2_rows: list[tuple[str, str, int, str | None, str | None, str]] = (),
    legacy_auth: dict | None = None,
    server: object | None = None,
) -> tuple[Path, AsyncMock]:
    db_path = _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=enabled)
    cli_payload = (
        {"found": True, "status": "ok", "version": cli_version, "path": "opencode"}
        if cli_version is not None
        else {"found": False, "status": "missing", "version": None, "path": None}
    )
    monkeypatch.setattr(api, "detect_cli_async", AsyncMock(return_value=cli_payload))
    if v2_rows:
        _write_v2_credential_db(db_path, v2_rows)
    if legacy_auth is not None:
        auth_path = opencode_config.get_opencode_auth_path()
        auth_path.parent.mkdir(parents=True, exist_ok=True)
        auth_path.write_text(json.dumps(legacy_auth), encoding="utf-8")
    lease_ret = SimpleNamespace(server=server, release=AsyncMock()) if server is not None else None
    lease = AsyncMock(return_value=lease_ret)
    monkeypatch.setattr(api, "_opencode_lease", lease)
    monkeypatch.setattr(api, "restart_backend", lambda _b: {"ok": True, "apply_on_next_start": True})
    monkeypatch.setattr(api, "_refresh_opencode_provider_catalog_async", AsyncMock(return_value={}))
    return db_path, lease


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "cli_version", "pid", "static_key", "custom", "has_v2", "legacy_key", "expect_ok", "expect_key"),
    [
        ("v2_active_only", "2.0.32", "openai", None, False, True, None, True, None),
        ("v2_active_with_stale_auth", "2.0.32", "openai", None, False, True, "sk-stale-v1", True, None),
        ("v2_custom_with_stale_auth", "2.0.32", "demo-route", None, True, False, "sk-stale-v1", True, None),
        ("unknown_cli_custom_with_stale_auth", None, "demo-route", None, True, False, "sk-stale-v1", True, None),
        ("v2_static_and_active_coexist", "2.0.32", "openai", "sk-static", False, True, None, True, "sk-static"),
        ("v2_unconfigured_only_stale_auth", "2.0.32", "anthropic", None, False, False, "sk-stale-v1", False, None),
        ("unknown_cli_unconfigured_only_stale_auth", None, "anthropic", None, False, False, "sk-stale-v1", False, None),
    ],
)
async def test_v2_url_only_save_preserves_credentials_and_ignores_stale_auth_json(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    case: str,
    cli_version: str | None,
    pid: str,
    static_key: str | None,
    custom: bool,
    has_v2: bool,
    legacy_key: str | None,
    expect_ok: bool,
    expect_key: str | None,
) -> None:
    _ = case
    v2_rows = [("cred_1", pid, 1, None, None, '{"type":"key","key":"SYNTH_V2"}')] if has_v2 else []
    legacy = {pid: {"type": "api", "key": legacy_key}} if legacy_key else None
    _, lease = _setup_auth_save_case(
        monkeypatch, tmp_path, cli_version=cli_version, v2_rows=v2_rows, legacy_auth=legacy
    )
    if custom:
        opencode_config.upsert_opencode_custom_provider(pid, "Demo", "openai-compatible", "https://old.example/v1")
    if static_key:
        opencode_config.upsert_opencode_provider_auth_settings(pid, api_key=static_key, base_url="https://old.example/v1")

    res = await api.save_opencode_provider_auth_async(pid, {"base_url": "https://new.example/v1"})
    assert res["ok"] is expect_ok
    assert lease.await_count == 0
    if not expect_ok:
        assert res["message"] == "api_key is required"
        return
    cfg = opencode_config.load_first_opencode_user_config().config or {}
    opts = cfg["provider"][pid]["options"]
    assert opts["baseURL"] == "https://new.example/v1"
    assert opts.get("apiKey") == expect_key
    assert "sk-stale-v1" not in json.dumps(cfg)


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["custom", "direct", "clear"])
async def test_v2_native_login_blocks_only_paired_destination_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, edit: str
) -> None:
    pid = "relay" if edit == "custom" else "openai"
    server = SimpleNamespace(protocol=PROTOCOL_V2, remove_provider_auth=AsyncMock(return_value=True))
    db_path, lease = _setup_auth_save_case(
        monkeypatch, tmp_path, cli_version="2.0.32", enabled=True, server=server,
        v2_rows=[("login", pid, 1, None, None, '{"type":"key"}')],
    )
    old_url = "https://old.example/v1"
    if edit == "custom":
        opencode_config.upsert_opencode_custom_provider(pid, "Relay", "openai-compatible", old_url)
    path = opencode_config.upsert_opencode_provider_auth_settings(pid, api_key="previous", base_url=old_url)
    if edit == "custom":
        config = V2Config.load()
        config.language = "zh"
        config.save()
    before = path.read_bytes()
    catalog = AsyncMock(return_value={"ok": True, "providers": [{"id": pid, "custom": True}]})
    monkeypatch.setattr(api, "_get_opencode_providers_async", catalog)
    restarts = []
    monkeypatch.setattr(api, "restart_backend", restarts.append)
    payload = {"api_key": "replacement", "base_url": None if edit == "clear" else "https://new.example/v1"}

    if edit == "custom":
        result = await api.save_opencode_custom_provider_async(
            dict(payload, provider_id=pid, name="Relay", adapter="openai-compatible")
        )
    else:
        result = await api.save_opencode_provider_auth_async(pid, payload)

    assert result["ok"] is False
    assert ("退出登录" if edit == "custom" else "Disconnect") in result["message"]
    assert path.read_bytes() == before
    assert restarts == []
    catalog.assert_not_awaited()
    lease.assert_not_awaited()
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT id, active FROM credential").fetchall() == [("login", 1)]


@pytest.mark.asyncio
async def test_v2_cleanup_error_after_commit_preserves_newer_edit(monkeypatch, tmp_path) -> None:
    url = "https://relay.example/v1"

    async def lose_receipt(pid):
        assert await api._read_opencode_config_api_key(pid) == "replacement"
        opencode_config.upsert_opencode_provider_api_key("other", "intervening")
        raise OSError("lost receipt")

    server = SimpleNamespace(protocol=PROTOCOL_V2, remove_provider_auth=lose_receipt)
    _db_path, lease = _setup_auth_save_case(
        monkeypatch, tmp_path, cli_version="2.0.32", enabled=True, server=server,
        v2_rows=[("login", "openai", 1, None, None, '{"type":"key"}')],
    )
    opencode_config.upsert_opencode_provider_auth_settings("openai", api_key="previous", base_url=url)
    result = await api.save_opencode_provider_auth_async("openai", {"api_key": "replacement", "base_url": url})
    assert result["ok"] is False
    assert "saved" in result["message"]
    assert await api._read_opencode_config_api_key("other") == "intervening"
    assert await api._read_opencode_config_api_key("openai") == "replacement"
    lease.return_value.release.assert_awaited_once()


@pytest.mark.asyncio
async def test_v2_explicit_replacement_scopes_cleanup_and_protects_shared_aliases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Stale V1 auth.json alone never triggers V2 daemon cleanup on explicit key replacement.
    db_path, lease = _setup_auth_save_case(
        monkeypatch, tmp_path, cli_version="2.0.32", legacy_auth={"openai": {"type": "api", "key": "sk-stale-v1"}}
    )
    assert (await api.save_opencode_provider_auth_async("openai", {"api_key": "sk-fresh-v2"}))["ok"] is True
    assert lease.await_count == 0

    # The exact login can be replaced in place. A shared integration on a
    # different provider must neither block a paired alias save nor be revoked.
    _write_v2_credential_db(db_path, [("cred_1", "openai", 1, None, None, '{"type":"key","key":"SYNTH_V2"}')])
    remove = AsyncMock(return_value=True)
    srv = SimpleNamespace(protocol=PROTOCOL_V2, remove_provider_auth=remove)
    monkeypatch.setattr(api, "_opencode_lease", AsyncMock(return_value=SimpleNamespace(server=srv, release=AsyncMock())))
    assert (await api.save_opencode_provider_auth_async("openai", {"api_key": "sk-replaced"}))["ok"] is True
    remove.assert_awaited_once_with("openai")

    path = opencode_config.load_first_opencode_user_config().path
    alias = {"integrationID": "openai", "settings": {"baseURL": "https://old.example/v1"}}
    path.write_text(json.dumps({"providers": {"relay": alias}}), encoding="utf-8")
    remove.side_effect = OpenCodeSharedIntegrationError("shared integration")
    result = await api.save_opencode_provider_auth_async(
        "relay", {"api_key": "replacement", "base_url": "https://new.example/v1"}
    )
    assert result["ok"] is True
    remove.assert_awaited_with("relay")
    assert json.loads(path.read_text())["providers"]["relay"]["settings"] == {
        "baseURL": "https://new.example/v1",
        "apiKey": "replacement",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("custom", "legacy_key"),
    [
        (False, "sk-v1-deepseek"),
        (True, None),
        (True, "sk-v1-custom"),
    ],
)
async def test_v1_cli_version_preserves_url_only_repair_and_custom_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, custom: bool, legacy_key: str | None
) -> None:
    pid = "custom-v1" if custom else "deepseek"
    srv = SimpleNamespace(protocol="v1", remove_provider_auth=AsyncMock(return_value=True))
    _setup_auth_save_case(
        monkeypatch,
        tmp_path,
        cli_version="1.19.6",
        enabled=True,
        v2_rows=[("cred_unused", pid, 1, None, None, '{"type":"key","key":"SYNTH_UNUSED"}')],
        legacy_auth={pid: {"type": "api", "key": legacy_key}} if legacy_key else None,
        server=srv,
    )
    if custom:
        opencode_config.upsert_opencode_custom_provider(pid, "Custom V1", "openai-compatible", "https://old.example/v1")

    res = await api.save_opencode_provider_auth_async(pid, {"base_url": "https://api.example/v1"})
    assert res["ok"] is True
    cfg = opencode_config.load_first_opencode_user_config().config or {}
    assert cfg["provider"][pid]["options"]["baseURL"] == "https://api.example/v1"
    if legacy_key is None:
        srv.remove_provider_auth.assert_not_awaited()
        assert "apiKey" not in cfg["provider"][pid]["options"]
    else:
        srv.remove_provider_auth.assert_awaited_once_with(pid)
        assert cfg["provider"][pid]["options"]["apiKey"] == legacy_key


# ---------------------------------------------------------------------------
# Round 2 auth & settings regressions: F2, F3-5B, F3-5C, F7.1
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_f2_cold_direct_warms_integration_and_resolves_declared_alias_safely(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=True)
    cfg_path = tmp_path / "home" / ".config" / "opencode" / "opencode.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "providers": {
                    "openai-alias": {"integrationID": "openai", "settings": {"baseURL": "http://127.0.0.1:9/v1"}},
                    "openai": {"integrationID": "anthropic"},
                    "bogus-alias": {"integrationID": "nonexistent"},
                    "unloaded-alias": {"integrationID": "openai"},
                }
            }
        ),
        encoding="utf-8",
    )

    state = {
        "warmed": False,
        "models_warmed": False,
        "connected": [],
        "providers": [{"id": "openai-alias", "name": "OpenAI Alias"}],
        "creds": [{"id": "c_oa", "integrationID": "openai"}],
        "int_mode": "normal",
    }

    async def handle_model(_req):
        state["models_warmed"] = True
        return web.json_response({"data": []})

    async def handle_provider(_req):
        if state.get("cold_provider") and not state["models_warmed"]:
            return web.json_response({"data": []})
        return web.json_response({"data": list(state["providers"])})

    async def handle_delete_credential(req):
        cid = req.match_info["cid"]
        state["creds"] = [c for c in state["creds"] if c["id"] != cid]
        return web.Response(status=204)

    async def handle_config(_req):
        # Mirror real OpenCode 2.0.32 stripping integrationID from /api/config.
        return web.json_response(
            {
                "data": [
                    {
                        "info": {
                            "providers": {
                                "openai-alias": {"name": "OpenAI Alias"},
                                "openai": {"name": "OpenAI"},
                                "bogus-alias": {"name": "Bogus"},
                            }
                        }
                    }
                ]
            }
        )

    async def handle_integration(_req):
        state["warmed"] = True
        if state["int_mode"] == "empty":
            return web.json_response({"data": []})
        if state["int_mode"] == "error":
            return web.json_response({"error": "down"}, status=500)
        rows = [
            {
                "id": "openai",
                "methods": [{"type": "key"}, {"type": "oauth", "id": "oa", "label": "OAuth"}],
                "connections": [{"type": "credential", "id": "c_oa"}],
            },
            {"id": "anthropic", "methods": [{"type": "key"}, {"type": "env", "names": ["ANTHROPIC_API_KEY"]}]},
            {"id": "openai-alias", "methods": [{"type": "key", "label": "Manually enter API Key"}]},
            {"id": "bogus-alias", "methods": [{"type": "key", "label": "Manually enter API Key"}]},
        ]
        if state["int_mode"] == "reversed":
            rows.reverse()
        return web.json_response({"data": rows})

    async def handle_connect_key(req):
        if not state["warmed"]:
            return web.json_response({"error": "Integration not found"}, status=404)
        state["connected"].append(req.match_info["iid"])
        return web.json_response({"data": {"ok": True}})

    async def handle_credential(_req):
        return web.json_response({"data": state["creds"]})

    runner, base_url = await _start_mock_v2_server(
        {
            "routes": [
                ("GET", "/api/model", handle_model),
                ("GET", "/api/provider", handle_provider),
                ("GET", "/api/config", handle_config),
                ("GET", "/api/integration", handle_integration),
                ("POST", "/api/integration/{iid}/connect/key", handle_connect_key),
                ("GET", "/api/credential", handle_credential),
                ("DELETE", "/api/credential/{cid}", handle_delete_credential),
            ]
        }
    )
    client = OpenCodeV2ServerClient(base_url, request_timeout_seconds=5, auth_secret="test-secret")
    try:
        # Cold Direct set_api_key_auth warms GET /api/integration before POST /connect/key.
        await client.set_api_key_auth("anthropic", "sk-cold")
        assert state["warmed"] is True
        assert state["connected"] == ["anthropic"]

        # Alias inherits canonical OAuth methods regardless of /api/integration order (never overwritten by key-only alias).
        for mode in ("normal", "reversed"):
            state["int_mode"] = mode
            methods = await client.get_provider_auth()
            assert [m["type"] for m in methods["openai-alias"]] == ["key", "oauth"]
        state["int_mode"] = "normal"

        # Non-empty filtered /api/provider omitting canonical "openai" (while canonical "openai"
        # exists in /api/integration) must STILL block deleting openai's shared login via alias.
        iid, siblings = await client._resolve_integration_id("openai-alias")
        assert iid == "openai" and set(siblings) == {"openai-alias", "openai"}
        with pytest.raises(OpenCodeSharedIntegrationError):
            await client.remove_provider_auth("openai-alias")
        assert state["creds"] == [{"id": "c_oa", "integrationID": "openai"}]

        # Cold Direct shared alias: /api/provider initially returns [] until /api/model warms it,
        # then returns both providers and blocks shared-credential removal.
        state["providers"] = [
            {"id": "openai", "name": "OpenAI", "integrationID": "openai"},
            {"id": "openai-alias", "name": "OpenAI Alias"},
        ]
        state["creds"] = [{"id": "c_oa", "integrationID": "openai"}]
        state["cold_provider"] = True
        state["models_warmed"] = False
        with pytest.raises(OpenCodeSharedIntegrationError):
            await client.remove_provider_auth("openai-alias")
        assert state["models_warmed"] is True
        assert state["creds"] == [{"id": "c_oa", "integrationID": "openai"}]
        state["cold_provider"] = False

        # Empty /api/provider even after warm still protects shared canonical credential.
        state["providers"] = []
        with pytest.raises(OpenCodeSharedIntegrationError):
            await client.remove_provider_auth("openai-alias")
        assert state["creds"] == [{"id": "c_oa", "integrationID": "openai"}]
        state["providers"] = [
            {"id": "openai", "name": "OpenAI", "integrationID": "openai"},
            {"id": "openai-alias", "name": "OpenAI Alias"},
        ]

        # Arbitrary overrides are rejected (built-in canonical hijack, unknown target, unloaded entry),
        # including when /api/integration is empty or unavailable.
        for mode in ("normal", "empty", "error"):
            state["int_mode"] = mode
            assert (await client._resolve_integration_id("openai"))[0] == "openai"
        state["int_mode"] = "normal"
        assert (await client._resolve_integration_id("bogus-alias"))[0] == "bogus-alias"
        assert (await client._resolve_integration_id("unloaded-alias"))[0] == "unloaded-alias"
    finally:
        await client.close_http_session()
        await runner.cleanup()


@pytest.mark.parametrize(
    ("stdout", "provider", "expected"),
    [
        ("Hugging Face  Hugging Face                stored\nOpenAI        OpenAI                      stored\n", None, True),
        ("Hugging Face  Hugging Face                stored\nOpenAI        OpenAI                      stored\n", "huggingface", True),
        ("Hugging Face  Hugging Face                stored\nOpenAI        OpenAI                      stored\n", "hugging-face", True),
        ("Hugging Face  Hugging Face                stored\nOpenAI        OpenAI                      stored\n", "Hugging Face", True),
        ("Hugging Face  Hugging Face                stored\nOpenAI        OpenAI                      stored\n", "openai", True),
        ("OpenCode Go   OpenCode Go                 stored\n", "opencode-go", True),
        ("OpenCode Go   OpenCode Go                 stored\n", "opencode", False),
        ("Anthropic     OpenAI                      stored\n", "openai", False),
        ("Anthropic     OpenAI                      stored\n", "anthropic", True),
        ("Hugging Face  Hugging Face                stored\n", "anthropic", False),
        ("No credentials stored\n", None, False),
        ("OpenAI  OpenAI  not stored\n", "openai", False),
        ("", None, False),
        ("● OpenAI (openai) — 1 credential\n", "openai", True),
        ("● OpenAI (openai) — 0 credentials\n", "openai", False),
        ("Credentials: 1 credential\n", None, True),
    ],
)
def test_f2_verify_opencode_auth_list_output_supports_v2_and_preserves_v1(
    stdout: str, provider: str | None, expected: bool
) -> None:
    from core.agent_auth_service import verify_opencode_auth_list_output

    assert verify_opencode_auth_list_output(stdout, provider) is expected


@pytest.mark.asyncio
async def test_f3_5b_offline_url_only_delete_ignores_unrelated_v2_creds_but_keeps_relevant_and_alias_guards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=False)
    _write_v2_credential_db(
        db_path,
        [("cred_ant", "anthropic", 1, None, None, '{"type":"key","key":"SYNTH_ANT"}')],
    )
    opencode_config.upsert_opencode_provider_base_url("openai", "https://api.openai.com/v1")
    lease = AsyncMock(return_value=None)
    monkeypatch.setattr(api, "_opencode_lease", lease)
    monkeypatch.setattr(api, "restart_backend", lambda _b: {"ok": True, "apply_on_next_start": True})

    # Offline static-key provider in user opencode.json succeeds without daemon when DB creds are unrelated.
    opencode_config.upsert_opencode_provider_auth_settings(
        "openai", api_key="sk-offline-openai", base_url="https://api.openai.com/v1"
    )
    res_static = await api.delete_opencode_provider_auth_async("openai")
    assert res_static["ok"] is True
    assert lease.await_count == 0

    # Keyless URL-only provider (even with a reserved ID) must fail closed offline when active V2 creds exist,
    # because a disabled/runtime alias with a reserved ID could still own an active V2 login.
    opencode_config.upsert_opencode_provider_base_url("openai", "https://api.openai.com/v1")
    res_reserved_offline = await api.delete_opencode_provider_auth_async("openai")
    assert res_reserved_offline["ok"] is False
    assert lease.await_count == 1

    # Unconfigured live/project-only alias may own an active V2 credential: must fail closed offline.
    res_alias_offline = await api.delete_opencode_provider_auth_async("project-alias")
    assert res_alias_offline["ok"] is False
    assert lease.await_count == 2

    # Relevant active V2 cred for openai still fails closed when OpenCode is disabled.
    _write_v2_credential_db(
        db_path,
        [("cred_oa", "openai", 1, None, None, '{"type":"key","key":"SYNTH_OA"}')],
    )
    res_relevant = await api.delete_opencode_provider_auth_async("openai")
    assert res_relevant["ok"] is False
    assert lease.await_count == 3

    # Online (enabled=True) with a local baseURL-only stanza still leases the live daemon
    # so runtime aliases resolve for both sole deletion and shared-integration protection.
    cfg = V2Config.load()
    cfg.agents.opencode.enabled = True
    cfg.save()
    opencode_config.upsert_opencode_provider_base_url("relay", "https://relay.example/v1")
    srv_sole = SimpleNamespace(remove_provider_auth=AsyncMock(return_value=True))
    monkeypatch.setattr(api, "_opencode_lease", AsyncMock(return_value=SimpleNamespace(server=srv_sole, release=AsyncMock())))
    res_online_sole = await api.delete_opencode_provider_auth_async("relay")
    assert res_online_sole["ok"] is True
    srv_sole.remove_provider_auth.assert_awaited_once_with("relay")

    srv_shared = SimpleNamespace(remove_provider_auth=AsyncMock(side_effect=OpenCodeSharedIntegrationError("shared")))
    monkeypatch.setattr(api, "_opencode_lease", AsyncMock(return_value=SimpleNamespace(server=srv_shared, release=AsyncMock())))
    res_online_shared = await api.delete_opencode_provider_auth_async("relay")
    assert res_online_shared["ok"] is False
    srv_shared.remove_provider_auth.assert_awaited_once_with("relay")


@pytest.mark.asyncio
async def test_f3_5c_hub_mode_native_provider_probe_returns_direct_required_without_requests(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from core.agent_auth_service import AgentAuthService

    server = SimpleNamespace(
        model_hub_provider_ids=("avibe-openai-chat",),
        ensure_directory_ready=AsyncMock(),
        get_native_available_models=AsyncMock(),
        create_session=AsyncMock(),
    )
    svc = AgentAuthService(controller=SimpleNamespace(config=SimpleNamespace(language="en")))
    for model in (None, "gpt-4o-mini"):
        res = await svc._probe_opencode_provider(server, "openai", model=model, timeout=5.0)
        assert res["ok"] is False
        assert res["error"] == "native_auth_hub_owned"
        assert res["reauth_channel"] == "hub"
        assert "Direct" in res["detail"]
    server.ensure_directory_ready.assert_not_awaited()
    server.get_native_available_models.assert_not_awaited()
    server.create_session.assert_not_awaited()

    # Public test_opencode_provider_async also surfaces localized Direct-required detail in Hub mode.
    _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=True)
    cfg = V2Config.load()
    cfg.model_hub.agents["opencode"].mode = "hub"
    cfg.language = "zh"
    cfg.save()
    pub_res = await api.test_opencode_provider_async("openai")
    assert pub_res["ok"] is False
    assert pub_res["error"] == "native_auth_hub_owned"
    assert pub_res["reauth_channel"] == "hub"
    assert "Direct" in pub_res["detail"] and any("\u4e00" <= ch <= "\u9fff" for ch in pub_res["detail"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cli_version", "config_doc", "expected_allowed"),
    [
        ("2.0.32", {"policies": [{"action": "tool.use", "resource": "*", "effect": "allow"}]}, True),
        ("1.19.6", {"policies": [{"action": "tool.use", "resource": "*", "effect": "allow"}]}, False),
        ("2.0.32", {"policies": [{"action": "*", "resource": "*", "effect": "allow"}]}, False),
        (
            "2.0.32",
            {
                "policies": [
                    {"action": "tool.use", "resource": "*", "effect": "allow"},
                    {"action": "integration.use", "resource": "mcp:*", "effect": "deny"},
                ]
            },
            True,
        ),
        ("2.0.32", {"policies": [{"action": "tool.use", "resource": "read", "effect": "allow"}]}, False),
        (
            "2.0.32",
            {
                "policies": [
                    {"action": "tool.use", "resource": "*", "effect": "allow"},
                    {"action": "tool.use", "resource": "bash", "effect": "ask"},
                ]
            },
            False,
        ),
        ("2.0.32", {"policies": [{"action": "tool.use", "effect": "allow"}]}, False),
        ("2.0.32", {"policies": "allow"}, False),
        ("2.0.32", {"policies": []}, False),
        ("1.19.6", {"permission": "allow"}, True),
        ("2.0.32", {"permission": "allow"}, True),
    ],
)
async def test_f7_1_v2_policies_readiness_and_settings_permission_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cli_version: str, config_doc: dict, expected_allowed: bool
) -> None:
    db_path = _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=True)
    _write_v2_credential_db(db_path, [("cred_1", "openai", 1, None, None, '{"type":"key","key":"SYNTH_V2"}')])
    if cli_version.startswith("1."):
        auth_path = opencode_config.get_opencode_auth_path()
        auth_path.parent.mkdir(parents=True, exist_ok=True)
        auth_path.write_text(json.dumps({"openai": {"type": "api", "key": "sk-v1"}}), encoding="utf-8")
    cfg_path = tmp_path / "home" / ".config" / "opencode" / "opencode.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(config_doc), encoding="utf-8")

    cli_payload = {"found": True, "status": "ok", "version": cli_version, "path": "opencode"}
    detect_cli_sync_calls = 0

    def _fake_detect_cli(*_a, **_kw):
        nonlocal detect_cli_sync_calls
        detect_cli_sync_calls += 1
        return cli_payload

    monkeypatch.setattr(api, "detect_cli", _fake_detect_cli)
    monkeypatch.setattr(api, "detect_cli_async", AsyncMock(return_value=cli_payload))
    monkeypatch.setattr(
        internal_client,
        "backend_application",
        AsyncMock(return_value={"status_code": 200, "body": {"ok": True, "state": "applied"}}),
    )

    conn = await api.get_backend_connection("opencode")
    assert detect_cli_sync_calls == 0
    assert conn["permission_required"] is (not expected_allowed)
    assert conn["ready"] is expected_allowed
    assert conn["entry_eligible"] is expected_allowed

    status = api.opencode_permission_status()
    assert status["ok"] is True
    assert status["permission_allowed"] is expected_allowed


@pytest.mark.parametrize(
    ("cli_version", "initial_doc", "expect_ok", "expect_allowed_after"),
    [
        ("2.0.32", {"policies": []}, True, True),
        (
            "2.0.32",
            {"policies": [{"action": "integration.use", "resource": "mcp:*", "effect": "deny"}]},
            True,
            True,
        ),
        (
            "2.0.32",
            {"policies": [{"action": "tool.use", "resource": "bash", "effect": "ask"}]},
            False,
            False,
        ),
        ("2.0.32", {"policies": "bad"}, False, False),
        ("1.19.6", {"policies": []}, True, True),
    ],
)
def test_f7_1_setup_opencode_permission_round_trips_v2_policies_and_guards_restrictions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cli_version: str,
    initial_doc: dict,
    expect_ok: bool,
    expect_allowed_after: bool,
) -> None:
    _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=True)
    cfg_path = tmp_path / "home" / ".config" / "opencode" / "opencode.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(initial_doc.get("policies"), list) and initial_doc["policies"]:
        items_text = ",\n  ".join(json.dumps(item) for item in initial_doc["policies"])
        raw_jsonc = f'{{\n// keep user comment\n"policies": [\n  // keep inline comment\n  {items_text}\n]\n}}\n'
    else:
        raw_jsonc = "// keep user comment\n" + json.dumps(initial_doc, indent=2) + "\n"
    cfg_path.write_text(raw_jsonc, encoding="utf-8")
    cli_payload = {"found": True, "status": "ok", "version": cli_version, "path": "opencode"}
    monkeypatch.setattr(api, "detect_cli", lambda *_a, **_kw: cli_payload)

    res = api.setup_opencode_permission()
    assert res["ok"] is expect_ok
    updated_text = cfg_path.read_text(encoding="utf-8")
    assert "// keep user comment" in updated_text
    if "// keep inline comment" in raw_jsonc:
        assert "// keep inline comment" in updated_text
    saved = opencode_config.load_first_opencode_user_config().config or {}
    if not expect_ok:
        assert updated_text == raw_jsonc
        cfg = V2Config.load()
        cfg.language = "zh"
        cfg.save()
        res_zh = api.setup_opencode_permission()
        assert res_zh["ok"] is False
        assert "opencode.json" in res_zh["message"]
        assert "policies" in res_zh["message"]
        assert any("\u4e00" <= ch <= "\u9fff" for ch in res_zh["message"])
    elif cli_version.startswith("2."):
        assert {"action": "tool.use", "resource": "*", "effect": "allow"} in saved["policies"]
        for existing in initial_doc["policies"]:
            assert existing in saved["policies"]
    else:
        assert saved["permission"] == "allow"

    status = api.opencode_permission_status()
    assert status["ok"] is True
    assert status["permission_allowed"] is expect_allowed_after


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["corrupt_db", "schema_drift", "over_limit"])
async def test_v2_credential_metadata_strict_fails_closed_for_delete_picker_and_migration(
    monkeypatch, tmp_path: Path, failure_mode: str
) -> None:
    """Contract: SQLite error, schema drift, or >512 rows in opencode.db fails closed on strict reads.
    Regression: release/5489.md #2 — inconclusive DB reads returned [] and reported ok=True / hid credentials.
    Gap: Prior tests only tested healthy opencode.db tables under the 512-row cap.
    """
    from core.handlers.model_hub.migration import _opencode_items
    from modules.agents.opencode.picker_inventory import _profile
    from modules.agents.opencode.v2_client import OpenCodeV2CredentialReadError, read_v2_credential_metadata_sync

    db_path = _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=True)
    home = tmp_path / "home"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if failure_mode == "corrupt_db":
        db_path.write_text("not-a-sqlite-database", encoding="utf-8")
    elif failure_mode == "schema_drift":
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE credential (id TEXT, provider TEXT)")
        conn.commit()
        conn.close()
    else:
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE credential (id TEXT, integration_id TEXT, active INTEGER)")
        conn.executemany(
            "INSERT INTO credential (id, integration_id, active) VALUES (?, ?, 1)",
            [(f"cred_{i:04d}", f"prov_{i:04d}") for i in range(513)],
        )
        conn.commit()
        conn.close()

    with pytest.raises(OpenCodeV2CredentialReadError):
        read_v2_credential_metadata_sync(db_path=db_path, strict=True)

    # Disconnect API must fail closed instead of claiming ok=True.
    delete_res = await api.delete_opencode_provider_auth_async("openai")
    assert delete_res["ok"] is False

    # Picker profile must reject unreadable V2 DB instead of assuming empty V2 credentials.
    with pytest.raises(ValueError, match="unreadable"):
        _profile(
            {
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "XDG_DATA_HOME": str(tmp_path / "data"),
            }
        )

    # Migration discovery must emit a blocked credential item rather than hiding V2 credentials.
    import shutil
    from core.handlers.model_hub.migration_persisted import PersistedInventory
    from core.handlers.model_hub.migration import opencode_auth_path

    mig_db_path = opencode_auth_path(home).parent / "opencode.db"
    mig_db_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(db_path, mig_db_path)
    items = _opencode_items(
        home=home,
        mask_credential=lambda k: k[:2] + "***",
        persisted=PersistedInventory.read(home, ()),
    )
    assert any(
        item.proposed_action == "reauth"
        and item.notes_key == "settings.models.migration.blocked.credential"
        and str(mig_db_path) in item.source_paths
        for item in items
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "provider_error",
        "integration_error_filtered_alias",
        "bad_credential_payload",
        "bad_credential_entry_null",
        "bad_credential_entry_missing_iid",
        "bad_credential_entry_missing_id",
        "bad_credential_entry_non_string_id",
        "empty_credentials_while_db_active",
        "missing_mapping_with_creds",
    ],
)
async def test_v2_remove_provider_auth_fails_closed_on_inconclusive_api_reads(
    monkeypatch, tmp_path: Path, case: str
) -> None:
    """Contract: remove_provider_auth raises OpenCodeV2CredentialReadError on failed /api/provider,
    failed /api/integration with filtered live alias, malformed /api/credential container or entries
    (including non-string fields), empty /api/credential while opencode.db still has an active login,
    or unmapped provider while credentials exist.
    Regression: release/5489.md #2, 5498-live.md items 1 & 4, and comment 7722427073 item 4.
    Gap: Existing tests did not cover non-string credential fields or empty /api/credential with active DB row.
    """
    from modules.agents.opencode.v2_client import OpenCodeV2CredentialReadError, OpenCodeV2ServerClient

    db_path = _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=True)
    if case == "empty_credentials_while_db_active":
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE credential (id TEXT, integration_id TEXT, active INTEGER)")
        conn.execute("INSERT INTO credential (id, integration_id, active) VALUES ('cred_oai', 'openai', 1)")
        conn.commit()
        conn.close()

    client = OpenCodeV2ServerClient("http://127.0.0.1:1", auth_secret="s")

    async def fake_request(method: str, path: str, **_kw):
        if path == "/api/provider":
            if case == "provider_error":
                raise RuntimeError("provider endpoint unavailable")
            if case == "integration_error_filtered_alias":
                return {"data": [{"id": "openai-alias", "integrationID": "openai"}]}
            return {"data": [{"id": "openai", "integrationID": "openai"}]}
        if path == "/api/config":
            return {"data": {"providers": {}}}
        if path == "/api/integration":
            if case == "integration_error_filtered_alias":
                raise RuntimeError("integration registry unavailable")
            return {"data": [{"id": "openai", "methods": [{"type": "env", "names": ["OPENAI_API_KEY"]}]}]}
        if path == "/api/credential":
            if case == "bad_credential_payload":
                return {"data": "malformed"}
            if case == "bad_credential_entry_null":
                return {"data": [None]}
            if case == "bad_credential_entry_missing_iid":
                return {"data": [{"id": "cred_oai"}]}
            if case == "bad_credential_entry_missing_id":
                return {"data": [{"integrationID": "openai"}]}
            if case == "bad_credential_entry_non_string_id":
                return {"data": [{"id": 123, "integrationID": "openai"}]}
            if case == "empty_credentials_while_db_active":
                return {"data": []}
            return {"data": [{"id": "cred_oai", "integrationID": "openai"}]}
        raise AssertionError(f"Unexpected call {method} {path}")

    client._request_json = fake_request  # type: ignore[method-assign]
    target = (
        "mystery-alias"
        if case == "missing_mapping_with_creds"
        else "openai-alias"
        if case == "integration_error_filtered_alias"
        else "openai"
    )
    with pytest.raises(OpenCodeV2CredentialReadError):
        await client.remove_provider_auth(target)


@pytest.mark.asyncio
@pytest.mark.parametrize("subcase", ["url_only_runtime_alias", "custom_delete_online", "project_alias_disabled"])
async def test_r3_runtime_alias_url_save_custom_delete_and_disabled_project_alias(
    monkeypatch, tmp_path: Path, subcase: str
) -> None:
    """Contract: V2 URL-only save resolves runtime-only aliases via live V2 server, custom provider
    delete checks live V2 aliases when online, and project-only aliases fail closed when disabled.
    Regression: release/5489.md #3 & 5498-live.md item 3.
    Gap: Existing tests only tested declared user-config integrationID or local apiKey stanzas.
    """
    db_path = _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=(subcase != "project_alias_disabled"))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE credential (id TEXT, integration_id TEXT, active INTEGER)")
    conn.execute("INSERT INTO credential (id, integration_id, active) VALUES ('cred_oai', 'openai', 1)")
    conn.commit()
    conn.close()
    cfg_path = tmp_path / "home" / ".config" / "opencode" / "opencode.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "providers": {
                    "runtime-alias": {
                        "name": "Runtime Alias",
                        "settings": {"baseURL": "http://127.0.0.1:9/v1"},
                    },
                    "custom-alias": {
                        "name": "Custom Alias",
                        "npm": "@ai-sdk/openai-compatible",
                        "settings": {"baseURL": "http://127.0.0.1:9/v1"},
                        "models": {"m1": {"name": "M1"}},
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(api, "_opencode_cli_major_version_async", AsyncMock(return_value=2))
    monkeypatch.setattr(api, "restart_backend", lambda *_a, **_kw: {"ok": True})
    monkeypatch.setattr(api, "_refresh_opencode_provider_catalog_async", AsyncMock(return_value={"ok": True}))

    if subcase == "url_only_runtime_alias":
        srv = SimpleNamespace(
            protocol=PROTOCOL_V2,
            _resolve_integration_id=AsyncMock(return_value=("openai", ["openai", "runtime-alias"])),
        )
        monkeypatch.setattr(api, "_opencode_lease", AsyncMock(return_value=SimpleNamespace(server=srv, release=AsyncMock())))
        save_res = await api.save_opencode_provider_auth_async("runtime-alias", {"base_url": "http://127.0.0.1:10/v1"})
        assert save_res["ok"] is True
        srv._resolve_integration_id.assert_awaited_once_with("runtime-alias")
    elif subcase == "custom_delete_online":
        srv = SimpleNamespace(protocol=PROTOCOL_V2, remove_provider_auth=AsyncMock(return_value=True))
        monkeypatch.setattr(api, "_opencode_lease", AsyncMock(return_value=SimpleNamespace(server=srv, release=AsyncMock())))
        del_res = await api.delete_opencode_custom_provider_async("custom-alias")
        assert del_res["ok"] is True
        srv.remove_provider_auth.assert_awaited_once_with("custom-alias")
    else:
        proj_dir = tmp_path / "proj"
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "opencode.json").write_text(
            json.dumps({"providers": {"runtime-alias": {"integrationID": "openai"}}}),
            encoding="utf-8",
        )
        cfg = V2Config.load()
        cfg.agents.opencode.enabled = False
        cfg.runtime.default_cwd = str(proj_dir)
        cfg.save()
        monkeypatch.setattr(api, "_opencode_lease", AsyncMock(return_value=None))
        offline_res = await api.delete_opencode_provider_auth_async("runtime-alias")
        assert offline_res["ok"] is False
        assert "disabled" in offline_res["message"].lower()
        assert "V2Config" not in offline_res["message"]


@pytest.mark.asyncio
async def test_r3_key_only_live_canonical_ignores_conflicting_disk_override_and_preserves_true_sole_alias(
    monkeypatch, tmp_path: Path
) -> None:
    """Contract: A proven live canonical mapping P->P (even key-only) ignores a conflicting disk
    integrationID override, while a true independent sole alias pointing to a non-canonical custom
    integration can still disconnect its own credential.
    Regression: 5498-live.md items 1 & 2.
    Gap: Existing tests only covered env/oauth canonical integrations.
    """
    from modules.agents.opencode.v2_client import OpenCodeV2ServerClient

    _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=True)
    cfg_path = tmp_path / "home" / ".config" / "opencode" / "opencode.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "providers": {
                    "key-canon": {"integrationID": "target-t"},
                    "relay-alias": {"integrationID": "relay-pool"},
                }
            }
        ),
        encoding="utf-8",
    )

    deleted: list[str] = []
    client = OpenCodeV2ServerClient("http://127.0.0.1:1", auth_secret="s")

    async def fake_request(method: str, path: str, **_kw):
        if path == "/api/provider":
            return {
                "data": [
                    {"id": "key-canon", "integrationID": "key-canon"},
                    {"id": "relay-alias"},
                ]
            }
        if path == "/api/config":
            return {"data": {"providers": {"key-canon": {}, "relay-alias": {}}}}
        if path == "/api/integration":
            return {
                "data": [
                    {"id": "key-canon", "methods": [{"type": "key"}]},
                    {"id": "target-t", "methods": [{"type": "key"}]},
                    {"id": "relay-pool", "methods": [{"type": "key"}]},
                ]
            }
        if path == "/api/credential":
            return {"data": [{"id": "c_relay", "integrationID": "relay-pool"}]}
        if method == "DELETE" and path.startswith("/api/credential/"):
            deleted.append(path.rsplit("/", 1)[-1])
            return {}
        raise AssertionError(f"Unexpected {method} {path}")

    client._request_json = fake_request  # type: ignore[method-assign]
    # Live canonical P->P ignores conflicting disk integrationID "target-t".
    iid, _ = await client._resolve_integration_id("key-canon")
    assert iid == "key-canon"

    # True independent sole alias (non-canonical custom integration) can delete its own credential.
    assert await client.remove_provider_auth("relay-alias") is True
    assert deleted == ["c_relay"]

    # Connected key-only canonical provider omitted from non-empty /api/provider must still block alias delete.
    async def fake_hidden_key_only(method: str, path: str, **_kw):
        if path == "/api/provider":
            return {"data": [{"id": "key-alias", "integrationID": "key-canon"}]}
        if path == "/api/config":
            return {"data": {"providers": {"key-alias": {}}}}
        if path == "/api/integration":
            return {
                "data": [
                    {"id": "key-canon", "methods": [{"type": "key"}], "connections": [{"id": "c_kc"}]},
                ]
            }
        if path == "/api/credential":
            return {"data": [{"id": "c_kc", "integrationID": "key-canon"}]}
        raise AssertionError(f"Unexpected {method} {path}")

    client._request_json = fake_hidden_key_only  # type: ignore[method-assign]
    with pytest.raises(OpenCodeSharedIntegrationError):
        await client.remove_provider_auth("key-alias")

    # Comment 7722740470 item 2: hidden caller R (disk R->T, visible Q->R, connected key-only R & T)
    # must keep disk R->T and raise OpenCodeSharedIntegrationError instead of deleting R (Q's login).
    cfg_path.write_text(json.dumps({"providers": {"prov-r": {"integrationID": "prov-t"}}}), encoding="utf-8")
    deleted_rt: list[str] = []

    async def fake_hidden_r_to_t(method: str, path: str, **_kw):
        if path == "/api/provider":
            return {"data": [{"id": "prov-q", "integrationID": "prov-r"}]}
        if path == "/api/config":
            return {"data": {"providers": {"prov-r": {}}}}
        if path == "/api/integration":
            return {
                "data": [
                    {"id": "prov-r", "methods": [{"type": "key"}], "connections": [{"id": "c_r"}]},
                    {"id": "prov-t", "methods": [{"type": "key"}], "connections": [{"id": "c_t"}]},
                ]
            }
        if path == "/api/credential":
            return {"data": [{"id": "c_r", "integrationID": "prov-r"}, {"id": "c_t", "integrationID": "prov-t"}]}
        if method == "DELETE":
            deleted_rt.append(path)
            return {}
        raise AssertionError(f"Unexpected {method} {path}")

    client._request_json = fake_hidden_r_to_t  # type: ignore[method-assign]
    with pytest.raises(OpenCodeSharedIntegrationError):
        await client.remove_provider_auth("prov-r")
    assert deleted_rt == []

    # Comment 7722740470 item 3: DELETE 404 or unrelated-only /api/credential while opencode.db still active fails closed.
    from modules.agents.opencode.v2_client import OpenCodeV2CredentialReadError

    db_path = tmp_path / "data" / "opencode" / "opencode.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE credential (id TEXT, integration_id TEXT, active INTEGER)")
    conn.execute("INSERT INTO credential (id, integration_id, active) VALUES ('c_oai', 'openai', 1)")
    conn.commit()
    conn.close()

    async def fake_unrelated_creds(method: str, path: str, **_kw):
        if path == "/api/provider":
            return {"data": [{"id": "openai", "integrationID": "openai"}]}
        if path == "/api/config":
            return {"data": {"providers": {}}}
        if path == "/api/integration":
            return {"data": [{"id": "openai", "methods": [{"type": "env", "names": ["OPENAI_API_KEY"]}]}]}
        if path == "/api/credential":
            return {"data": [{"id": "c_ant", "integrationID": "anthropic"}]}
        raise AssertionError(f"Unexpected {method} {path}")

    client._request_json = fake_unrelated_creds  # type: ignore[method-assign]
    with pytest.raises(OpenCodeV2CredentialReadError):
        await client.remove_provider_auth("openai")

    async def fake_delete_404(method: str, path: str, **kw):
        if path == "/api/provider":
            return {"data": [{"id": "openai", "integrationID": "openai"}]}
        if path == "/api/config":
            return {"data": {"providers": {}}}
        if path == "/api/integration":
            return {"data": [{"id": "openai", "methods": [{"type": "env", "names": ["OPENAI_API_KEY"]}]}]}
        if path == "/api/credential":
            return {"data": [{"id": "c_oai", "integrationID": "openai"}]}
        if method == "DELETE":
            assert kw.get("allow_404") is False
            raise RuntimeError("HTTP 404")
        raise AssertionError(f"Unexpected {method} {path}")

    client._request_json = fake_delete_404  # type: ignore[method-assign]
    with pytest.raises(OpenCodeV2CredentialReadError):
        await client.remove_provider_auth("openai")


@pytest.mark.asyncio
async def test_r3_registered_non_default_project_dot_opencode_alias_blocks_both_deletes(
    monkeypatch, tmp_path: Path
) -> None:
    """Contract: A registered non-default project root (from storage.projects_service) with
    .opencode/opencode.json declaring integrationID prevents both delete_opencode_provider_auth_async
    and delete_opencode_custom_provider_async from reporting success or deleting config while the login stays active.
    Regression: PR #5498 comment 7722740470 item 3 — V2Config has no projects field.
    Gap: Earlier test only checked default_cwd, not a registered non-default project in SQLite.
    """
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.projects_service import create_project
    from vibe.authorization import instance_owner_context

    db_path = _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=True)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE credential (id TEXT, integration_id TEXT, active INTEGER)")
    conn.execute("INSERT INTO credential (id, integration_id, active) VALUES ('c_oai', 'openai', 1)")
    conn.commit()
    conn.close()

    # Register a non-default project in the real SQLite project store with .opencode/opencode.json alias.
    ensure_sqlite_state()
    other_proj = tmp_path / "registered-other-project"
    (other_proj / ".opencode").mkdir(parents=True, exist_ok=True)
    (other_proj / ".opencode" / "opencode.json").write_text(
        json.dumps({"providers": {"custom-proj-alias": {"integrationID": "openai"}}}),
        encoding="utf-8",
    )
    with get_cached_sqlite_engine().begin() as sqla_conn:
        create_project(sqla_conn, str(other_proj), authorization_context=instance_owner_context())

    user_cfg = tmp_path / "home" / ".config" / "opencode" / "opencode.json"
    user_cfg.parent.mkdir(parents=True, exist_ok=True)
    user_cfg.write_text(
        json.dumps(
            {
                "providers": {
                    "custom-proj-alias": {
                        "name": "Custom Proj Alias",
                        "npm": "@ai-sdk/openai-compatible",
                        "settings": {"baseURL": "http://127.0.0.1:9/v1"},
                        "models": {"m1": {"name": "M1"}},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    before_bytes = user_cfg.read_bytes()

    # Even when native removal returns removed=False, both public delete entrypoints must fail closed
    # and preserve user_cfg because the registered project root links custom-proj-alias -> openai.
    srv_false = SimpleNamespace(remove_provider_auth=AsyncMock(return_value=False))
    monkeypatch.setattr(api, "_opencode_lease", AsyncMock(return_value=SimpleNamespace(server=srv_false, release=AsyncMock())))

    res_auth = await api.delete_opencode_provider_auth_async("custom-proj-alias")
    res_custom = await api.delete_opencode_custom_provider_async("custom-proj-alias")
    assert res_auth["ok"] is False
    assert res_custom["ok"] is False
    assert user_cfg.read_bytes() == before_bytes

    # Even when BOTH alias-ID and canonical target have active logins and native DELETE removes only
    # the alias-ID row (returning removed=True), both public deletes must still fail closed and keep
    # user_cfg + the untouched canonical login intact.
    from modules.agents.opencode.v2_client import OpenCodeV2ServerClient

    def _seed_both() -> None:
        c = sqlite3.connect(db_path)
        c.execute("DELETE FROM credential")
        c.executemany(
            "INSERT INTO credential (id, integration_id, active) VALUES (?, ?, 1)",
            [("c_alias", "custom-proj-alias"), ("c_oai", "openai")],
        )
        c.commit()
        c.close()

    def _remaining() -> list[tuple[str, str, int]]:
        c = sqlite3.connect(db_path)
        rows = c.execute("SELECT id, integration_id, active FROM credential ORDER BY id").fetchall()
        c.close()
        return rows

    def _make_live_client() -> OpenCodeV2ServerClient:
        cli = OpenCodeV2ServerClient("http://127.0.0.1:1", auth_secret="s")

        async def _req(method: str, path: str, **_kw):
            if path == "/api/provider":
                return {
                    "data": [
                        {"id": "custom-proj-alias", "integrationID": "custom-proj-alias"},
                        {"id": "openai", "integrationID": "openai"},
                    ]
                }
            if path == "/api/config":
                return {"data": {"providers": {"custom-proj-alias": {}}}}
            if path == "/api/integration":
                return {
                    "data": [
                        {"id": "custom-proj-alias", "methods": [{"type": "key"}]},
                        {"id": "openai", "methods": [{"type": "env", "names": ["OPENAI_API_KEY"]}]},
                    ]
                }
            if path == "/api/credential":
                return {"data": [{"id": r[0], "integrationID": r[1]} for r in _remaining()]}
            if method == "DELETE" and path.startswith("/api/credential/"):
                cid = path.rsplit("/", 1)[-1]
                c = sqlite3.connect(db_path)
                c.execute("DELETE FROM credential WHERE id = ?", (cid,))
                c.commit()
                c.close()
                return {}
            raise AssertionError(f"Unexpected {method} {path}")

        cli._request_json = _req  # type: ignore[method-assign]
        return cli

    monkeypatch.setattr(api, "restart_backend", lambda *_a, **_kw: {"ok": True})
    for fn in (api.delete_opencode_provider_auth_async, api.delete_opencode_custom_provider_async):
        _seed_both()
        user_cfg.write_bytes(before_bytes)
        monkeypatch.setattr(
            api,
            "_opencode_lease",
            AsyncMock(return_value=SimpleNamespace(server=_make_live_client(), release=AsyncMock())),
        )
        res = await fn("custom-proj-alias")
        assert res["ok"] is False
        assert _remaining() == [("c_oai", "openai", 1)]
        assert user_cfg.read_bytes() == before_bytes


@pytest.mark.asyncio
async def test_r4_v2_credential_null_active_upgrade_matches_official_selection_across_consumers(
    monkeypatch, tmp_path: Path
) -> None:
    """Contract: read_v2_credential_metadata_sync mirrors OpenCode 2.0.32 Credential.all/l7()
    (NULL < 0 < 1, tie-broken by time_created, id) so native 1.19.6->2.0.32 upgraded NULL rows
    are active across readiness, destination-conflict refusal, disconnect without auth.json, and picker.
    Regression: Native 1.19.6->2.0.32 upgrade writes active IS NULL; bool(NULL) caused readiness=none,
    leaked old key to new URL on paired save, and reported disconnect ok without deleting the DB row.
    Gap: Prior tests only seeded active=1 or manually updated active=0.
    """
    from modules.agents.opencode.picker_inventory import _profile
    from modules.agents.opencode.v2_client import read_v2_credential_metadata_sync

    db_path = _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=True)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE credential (id TEXT, integration_id TEXT, active INTEGER, time_created INTEGER, value TEXT)"
    )
    key_val = json.dumps({"type": "key", "key": "sk-synth"})
    conn.executemany(
        "INSERT INTO credential (id, integration_id, active, time_created, value) VALUES (?, ?, ?, ?, ?)",
        [
            ("c_null_1", "int_two_nulls", None, 100, key_val),
            ("c_null_2", "int_two_nulls", None, 200, key_val),
            ("c_zn_0", "int_zero_null", 0, 100, key_val),
            ("c_zn_n", "int_zero_null", None, 200, key_val),
            ("c_z_only", "int_all_zero", 0, 100, key_val),
            ("c_10_0", "int_one_zero", 0, 200, key_val),
            ("c_10_1", "int_one_zero", 1, 100, key_val),
            ("c_two_1a", "int_two_ones", 1, 100, key_val),
            ("c_two_1b", "int_two_ones", 1, 200, key_val),
            ("c_empty_iid", "", 1, 100, key_val),
        ],
    )
    conn.commit()
    conn.close()

    rows = {r["id"]: r["active"] for r in read_v2_credential_metadata_sync(db_path=db_path, strict=True)}
    assert rows == {
        "c_null_1": False,
        "c_null_2": True,
        "c_zn_0": True,
        "c_zn_n": False,
        "c_z_only": True,
        "c_10_0": False,
        "c_10_1": True,
        "c_two_1a": False,
        "c_two_1b": True,
        "c_empty_iid": False,
    }

    # Single upgraded NULL row for demo-relay (no auth.json): picker fails closed, paired save refuses,
    # and disconnect invokes the live daemon.
    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM credential")
    conn.execute(
        "INSERT INTO credential (id, integration_id, active, time_created, value) VALUES (?, ?, ?, ?, ?)",
        ("c_upg", "demo-relay", None, 100, key_val),
    )
    conn.commit()
    conn.close()

    user_cfg = tmp_path / "home" / ".config" / "opencode" / "opencode.json"
    user_cfg.parent.mkdir(parents=True, exist_ok=True)
    user_cfg.write_text(
        json.dumps({"provider": {"demo-relay": {"options": {"baseURL": "http://127.0.0.1:9/v1"}}}}),
        encoding="utf-8",
    )
    before_bytes = user_cfg.read_bytes()

    with pytest.raises(ValueError, match="no stable native credential"):
        _profile(
            {
                "HOME": str(tmp_path / "home"),
                "XDG_CONFIG_HOME": str(tmp_path / "home" / ".config"),
                "XDG_DATA_HOME": str(tmp_path / "data"),
            }
        )

    monkeypatch.setattr(api, "_opencode_cli_major_version_async", AsyncMock(return_value=2))
    save_res = await api.save_opencode_provider_auth_async(
        "demo-relay", {"api_key": "sk-new-12345678", "base_url": "http://127.0.0.1:10/v1"}
    )
    assert save_res["ok"] is False
    assert user_cfg.read_bytes() == before_bytes

    async def _delete_and_clear(_pid: str) -> bool:
        c = sqlite3.connect(db_path)
        c.execute("DELETE FROM credential WHERE id = 'c_upg'")
        c.commit()
        c.close()
        return True

    srv = SimpleNamespace(remove_provider_auth=AsyncMock(side_effect=_delete_and_clear))
    monkeypatch.setattr(api, "_opencode_lease", AsyncMock(return_value=SimpleNamespace(server=srv, release=AsyncMock())))
    monkeypatch.setattr(api, "restart_backend", lambda *_a, **_kw: {"ok": True})
    disc_res = await api.delete_opencode_provider_auth_async("demo-relay")
    assert disc_res["ok"] is True
    srv.remove_provider_auth.assert_awaited_once_with("demo-relay")


@pytest.mark.asyncio
async def test_r4_hidden_owner_missing_from_api_config_and_unreadable_project_and_disabled_alias(
    monkeypatch, tmp_path: Path
) -> None:
    """Contract:
    1) Hidden R missing from /api/provider AND /api/config (disk R->T, visible Q->R, connected R & T):
       neither R nor Q can delete cR or cT.
    2) An unreadable project config skips only that file (does not abort remaining project roots),
       and a disabled non-reserved runtime-only alias fails closed instead of reporting ok=True.
    Regression: PR #5498 comment 7723751509 items 1 & 2.
    Gap: Prior tests required R in /api/config, had no corrupt project config before a valid one,
    and allowed skip_if_user_configured on non-reserved disabled aliases.
    """
    from modules.agents.opencode.v2_client import OpenCodeV2ServerClient
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.projects_service import create_project
    from vibe.authorization import instance_owner_context

    db_path = _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=False)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "home" / ".config" / "opencode" / "opencode.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps({"providers": {"prov-r": {"integrationID": "prov-t"}}}), encoding="utf-8")

    deleted: list[str] = []
    client = OpenCodeV2ServerClient("http://127.0.0.1:1", auth_secret="s")

    async def fake_missing_r(method: str, path: str, **_kw):
        if path == "/api/provider":
            return {"data": [{"id": "prov-q", "integrationID": "prov-r"}]}
        if path == "/api/config":
            return {"data": {"providers": {}}}  # R is missing from /api/config too
        if path == "/api/integration":
            return {
                "data": [
                    {"id": "prov-r", "methods": [{"type": "key"}], "connections": [{"id": "c_r"}]},
                    {"id": "prov-t", "methods": [{"type": "key"}], "connections": [{"id": "c_t"}]},
                ]
            }
        if path == "/api/credential":
            return {"data": [{"id": "c_r", "integrationID": "prov-r"}, {"id": "c_t", "integrationID": "prov-t"}]}
        if method == "DELETE":
            deleted.append(path)
            return {}
        raise AssertionError(f"Unexpected {method} {path}")

    client._request_json = fake_missing_r  # type: ignore[method-assign]
    with pytest.raises(OpenCodeSharedIntegrationError):
        await client.remove_provider_auth("prov-r")
    with pytest.raises(OpenCodeSharedIntegrationError):
        await client.remove_provider_auth("prov-q")
    assert deleted == []

    # Item 2: unreadable project config in root A must not abort checking root B;
    # disabled non-reserved runtime-only alias in user config must also fail closed.
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE credential (id TEXT, integration_id TEXT, active INTEGER)")
    conn.execute("INSERT INTO credential (id, integration_id, active) VALUES ('c_oai', 'openai', 1)")
    conn.commit()
    conn.close()

    ensure_sqlite_state()
    bad_proj = tmp_path / "a_bad_proj"
    good_proj = tmp_path / "b_good_proj"
    bad_proj.mkdir(parents=True, exist_ok=True)
    (good_proj / ".opencode").mkdir(parents=True, exist_ok=True)
    (bad_proj / "opencode.json").write_text("{not valid json", encoding="utf-8")
    (good_proj / ".opencode" / "opencode.json").write_text(
        json.dumps({"providers": {"proj-alias": {"integrationID": "openai"}}}),
        encoding="utf-8",
    )
    with get_cached_sqlite_engine().begin() as sqla_conn:
        create_project(sqla_conn, str(bad_proj), authorization_context=instance_owner_context())
        create_project(sqla_conn, str(good_proj), authorization_context=instance_owner_context())

    cfg_path.write_text(
        json.dumps({"providers": {"disabled-relay": {"settings": {"baseURL": "http://127.0.0.1:9/v1"}}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(api, "_opencode_lease", AsyncMock(return_value=None))

    res_proj = await api.delete_opencode_provider_auth_async("proj-alias")
    assert res_proj["ok"] is False
    res_disabled_alias = await api.delete_opencode_provider_auth_async("disabled-relay")
    assert res_disabled_alias["ok"] is False
    assert "disabled" in res_disabled_alias["message"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("custom", [False, True])
@pytest.mark.parametrize("login", [{"type": "api", "key": "other"}, {"type": "oauth"}])
async def test_v1_url_only_conflict_precedes_any_write_or_lease(monkeypatch, tmp_path, custom, login):
    # The ordinary route used to remove this login. The custom route left it
    # in place for native import to send to the new URL after upgrade.
    server = SimpleNamespace(remove_provider_auth=AsyncMock(return_value=True))
    _, lease = _setup_auth_save_case(
        monkeypatch, tmp_path, cli_version="1.19.6", enabled=True, legacy_auth={"relay": login}, server=server,
    )
    old = "https://old.example/v1"
    config = opencode_config.upsert_opencode_custom_provider(
        "relay", "Relay", "openai-compatible", old, api_key="stored",
    )
    auth = opencode_config.get_opencode_auth_path()
    before = config.read_bytes(), auth.read_bytes()
    restart = []
    monkeypatch.setattr(api, "restart_backend", lambda backend: restart.append(backend) or {"ok": True})
    monkeypatch.setattr(api, "_validate_opencode_custom_provider_catalog", AsyncMock(return_value=None))

    async def save(url):
        if custom:
            return await api.save_opencode_custom_provider_async({
                "provider_id": "relay", "name": "Relay", "adapter": "openai-compatible", "base_url": url,
            })
        return await api.save_opencode_provider_auth_async("relay", {"base_url": url})

    refused = await save("https://new.example/v1")
    assert not refused["ok"] and "Disconnect" in refused["message"]
    assert (config.read_bytes(), auth.read_bytes()) == before
    assert not restart
    lease.assert_not_awaited()
    api._validate_opencode_custom_provider_catalog.assert_not_awaited()
    unchanged = await save(old)
    assert unchanged["ok"] and "earlier_sign_in_removed" not in unchanged
    assert auth.read_bytes() == before[1]
    lease.assert_not_awaited()


@pytest.mark.asyncio
async def test_r5_key_replacement_reports_earlier_sign_in_removed_only_when_actually_removed_and_applied(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Contract:
    1) Ordinary and custom OpenCode key replacement report earlier_sign_in_removed=True and a
       localized one-sentence message (en/zh) ONLY when a previous sign-in was actually removed
       AND backend refresh succeeded without deferred apply_on_next_start.
    2) V1 OpenCodeServerManager.remove_provider_auth returns True on 200/204 and False on 404.
    3) False-success cases (remove returned False, shared integration skip, deferred restart,
       failed restart, same-key move, no prior login) never claim removal.
    Regression: PR #5520 comment 7725388590 item 1.
    Gap: Previously _save_opencode_provider_auth_async discarded remove_provider_auth's return
    value and neither public save endpoint reported when an earlier sign-in was removed.
    """
    from contextlib import asynccontextmanager
    from modules.agents.opencode.server import OpenCodeServerClient

    db_path = _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=True)
    opencode_config.upsert_opencode_custom_provider(
        "my-relay", "My Relay", "openai-compatible", "https://relay.example/v1"
    )
    _write_v2_credential_db(
        db_path,
        [
            ("cred_oa", "openai", 1, None, None, '{"type":"oauth"}'),
            ("cred_custom", "my-relay", 1, None, None, '{"type":"oauth"}'),
        ],
    )
    monkeypatch.setattr(api, "_opencode_cli_major_version_async", AsyncMock(return_value=2))
    monkeypatch.setattr(api, "_refresh_opencode_provider_catalog_async", AsyncMock(return_value={"ok": True}))
    monkeypatch.setattr(api, "_validate_opencode_custom_provider_catalog", AsyncMock(return_value=None))

    def _lease_with_remove(return_value=True, side_effect=None):
        srv = SimpleNamespace(remove_provider_auth=AsyncMock(return_value=return_value, side_effect=side_effect))
        return AsyncMock(return_value=SimpleNamespace(server=srv, release=AsyncMock()))

    # Positive ordinary + custom in English and Chinese
    monkeypatch.setattr(api, "restart_backend", lambda _b: {"ok": True, "message": "restarted"})
    for lang, expected_msg in (
        ("en", "API key saved. This provider's earlier sign-in was removed."),
        ("zh", "API Key 已保存，这个供应商之前的登录已移除。"),
    ):
        cfg = V2Config.load()
        cfg.language = lang
        cfg.save()
        monkeypatch.setattr(api, "_opencode_lease", _lease_with_remove(True))
        res_ord = await api.save_opencode_provider_auth_async("openai", {"api_key": "sk-new-ord"})
        assert res_ord["ok"] is True
        assert res_ord.get("earlier_sign_in_removed") is True
        assert res_ord.get("message") == expected_msg

        monkeypatch.setattr(api, "_opencode_lease", _lease_with_remove(True))
        res_cust = await api.save_opencode_custom_provider_async(
            {
                "provider_id": "my-relay",
                "name": "My Relay",
                "adapter": "openai-compatible",
                "base_url": "https://relay.example/v1",
                "api_key": "sk-new-cust",
            }
        )
        assert res_cust["ok"] is True
        assert res_cust.get("earlier_sign_in_removed") is True
        assert res_cust.get("message") == expected_msg

    # Negative: remove_provider_auth returns False (nothing actually removed)
    monkeypatch.setattr(api, "_opencode_lease", _lease_with_remove(False))
    res_noop = await api.save_opencode_provider_auth_async("openai", {"api_key": "sk-new-noop"})
    assert res_noop["ok"] is True
    assert "earlier_sign_in_removed" not in res_noop
    assert "message" not in res_noop

    # Negative: shared integration skip
    monkeypatch.setattr(
        api, "_opencode_lease", _lease_with_remove(side_effect=OpenCodeSharedIntegrationError("shared"))
    )
    res_shared = await api.save_opencode_provider_auth_async("openai", {"api_key": "sk-new-shared"})
    assert res_shared["ok"] is True
    assert "earlier_sign_in_removed" not in res_shared
    assert "message" not in res_shared

    # Negative: deferred restart (apply_on_next_start=True)
    monkeypatch.setattr(
        api, "restart_backend", lambda _b: {"ok": True, "apply_on_next_start": True, "message": "next start"}
    )
    monkeypatch.setattr(api, "_opencode_lease", _lease_with_remove(True))
    res_deferred = await api.save_opencode_provider_auth_async("openai", {"api_key": "sk-new-def"})
    assert res_deferred["ok"] is True
    assert "earlier_sign_in_removed" not in res_deferred
    assert "message" not in res_deferred

    # Negative: failed restart
    monkeypatch.setattr(api, "restart_backend", lambda _b: {"ok": False, "message": "refresh failed"})
    monkeypatch.setattr(api, "_opencode_lease", _lease_with_remove(True))
    res_fail_restart = await api.save_opencode_custom_provider_async(
        {
            "provider_id": "my-relay",
            "name": "My Relay",
            "adapter": "openai-compatible",
            "base_url": "https://relay.example/v1",
            "api_key": "sk-new-fail-r",
        }
    )
    assert res_fail_restart["ok"] is True
    assert "earlier_sign_in_removed" not in res_fail_restart
    assert "message" not in res_fail_restart

    # Negative: URL-only save (no api_key) and no-login provider
    monkeypatch.setattr(api, "restart_backend", lambda _b: {"ok": True, "message": "restarted"})
    monkeypatch.setattr(api, "_opencode_lease", _lease_with_remove(True))
    res_url_only = await api.save_opencode_provider_auth_async("openai", {"base_url": "https://relay2.example/v1"})
    assert res_url_only["ok"] is True
    assert "earlier_sign_in_removed" not in res_url_only
    res_no_login = await api.save_opencode_provider_auth_async("deepseek", {"api_key": "sk-ds"})
    assert res_no_login["ok"] is True
    assert "earlier_sign_in_removed" not in res_no_login

    # Negative: URL-only save on V1 migrating auth.json key into opencode.json must NOT claim sign-in removed.
    auth_path = opencode_config.get_opencode_auth_path()
    auth_path.parent.mkdir(parents=True, exist_ok=True)
    auth_path.write_text(json.dumps({"groq": {"type": "api", "key": "sk-v1-migrated"}}), encoding="utf-8")
    monkeypatch.setattr(api, "_opencode_cli_major_version_async", AsyncMock(return_value=1))
    monkeypatch.setattr(api, "restart_backend", lambda _b: {"ok": True, "message": "restarted"})
    monkeypatch.setattr(api, "_opencode_lease", _lease_with_remove(True))
    res_v1_url_only = await api.save_opencode_provider_auth_async("groq", {"base_url": "https://groq-relay.example/v1"})
    assert res_v1_url_only["ok"] is True
    assert "earlier_sign_in_removed" not in res_v1_url_only
    assert "message" not in res_v1_url_only

    # Negative: V2 URL-only save with unreadable project config + unrelated login must still say api_key is required.
    bad_proj = tmp_path / "corrupt_proj"
    bad_proj.mkdir(parents=True, exist_ok=True)
    (bad_proj / "opencode.json").write_text("{bad json", encoding="utf-8")
    cfg = V2Config.load()
    cfg.runtime.default_cwd = str(bad_proj)
    cfg.save()
    monkeypatch.setattr(api, "_opencode_cli_major_version_async", AsyncMock(return_value=2))
    res_missing_key = await api.save_opencode_provider_auth_async("mistral", {"base_url": "https://mistral.example/v1"})
    assert res_missing_key["ok"] is False
    assert "api_key is required" in str(res_missing_key.get("message") or "")

    # V1 OpenCodeServerManager.remove_provider_auth returns True on 204 and False on 404.
    class _FakeResp:
        def __init__(self, status: int) -> None:
            self.status = status

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def text(self) -> str:
            return ""

    class _FakeSession:
        def __init__(self, status: int) -> None:
            self._status = status

        def delete(self, _url: str):
            return _FakeResp(self._status)

    @asynccontextmanager
    async def _noop_scope():
        yield

    mgr = object.__new__(OpenCodeServerClient)
    mgr.base_url = "http://127.0.0.1:1"
    mgr._request_scope = _noop_scope  # type: ignore[method-assign]
    mgr._get_http_session = AsyncMock(return_value=_FakeSession(204))  # type: ignore[method-assign]
    assert await mgr.remove_provider_auth("openai") is True
    mgr._get_http_session = AsyncMock(return_value=_FakeSession(404))  # type: ignore[method-assign]
    assert await mgr.remove_provider_auth("openai") is False


@pytest.mark.asyncio
async def test_r5_single_side_connected_alias_pair_and_disabled_reserved_alias_protection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Contract:
    1) On OpenCode 2.x with alias pair (disk R->T, visible Q->R), when ONLY ONE of R or T has
       connections populated in /api/integration, disconnecting either R or Q raises
       OpenCodeSharedIntegrationError and deletes nothing.
    2) Disabled aliases with reserved IDs fail closed on delete_opencode_provider_auth_async and
       disabled custom providers fail closed on delete_opencode_custom_provider_async when active V2 creds exist.
    Regression: PR #5520 comment 7725388590 item 3.
    Gap: Prior tests populated connections on BOTH R and T, and skipped V2 check on disabled reserved IDs.
    """
    from modules.agents.opencode.v2_client import OpenCodeV2ServerClient

    db_path = _setup_direct_opencode_env(monkeypatch, tmp_path, enabled=False)
    cfg_path = tmp_path / "home" / ".config" / "opencode" / "opencode.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps({"providers": {"prov-r": {"integrationID": "prov-t"}}}), encoding="utf-8")

    for r_conns, t_conns in (
        ([], [{"id": "c_t"}]),
        ([{"id": "c_r"}], []),
    ):
        deleted: list[str] = []
        client = OpenCodeV2ServerClient("http://127.0.0.1:1", auth_secret="s")

        async def _fake(method: str, path: str, _r=r_conns, _t=t_conns, _del=deleted, **_kw):
            if path == "/api/provider":
                return {"data": [{"id": "prov-q", "integrationID": "prov-r"}]}
            if path == "/api/config":
                return {"data": {"providers": {}}}
            if path == "/api/integration":
                return {
                    "data": [
                        {"id": "prov-r", "methods": [{"type": "key"}], "connections": _r},
                        {"id": "prov-t", "methods": [{"type": "key"}], "connections": _t},
                    ]
                }
            if path == "/api/credential":
                return {"data": [{"id": "c_r", "integrationID": "prov-r"}, {"id": "c_t", "integrationID": "prov-t"}]}
            if method == "DELETE":
                _del.append(path)
                return {}
            raise AssertionError(f"Unexpected {method} {path}")

        client._request_json = _fake  # type: ignore[method-assign]
        with pytest.raises(OpenCodeSharedIntegrationError):
            await client.remove_provider_auth("prov-r")
        with pytest.raises(OpenCodeSharedIntegrationError):
            await client.remove_provider_auth("prov-q")
        assert deleted == []

    # Narrow alias order: stripped Q (no integrationID in /api/provider), disk R->T listed BEFORE Q->R,
    # only T connected -> disconnecting Q must NOT delete R's credential.
    cfg_path.write_text(
        json.dumps(
            {
                "providers": {
                    "prov-r": {"integrationID": "prov-t"},
                    "prov-q": {"integrationID": "prov-r"},
                }
            }
        ),
        encoding="utf-8",
    )
    deleted_order: list[str] = []
    client_order = OpenCodeV2ServerClient("http://127.0.0.1:1", auth_secret="s")

    async def _fake_stripped_order(method: str, path: str, **_kw):
        if path == "/api/provider":
            return {"data": [{"id": "prov-q"}]}
        if path == "/api/config":
            return {"data": {"providers": {"prov-q": {}}}}
        if path == "/api/integration":
            return {
                "data": [
                    {"id": "prov-r", "methods": [{"type": "key"}], "connections": []},
                    {"id": "prov-t", "methods": [{"type": "key"}], "connections": [{"id": "c_t"}]},
                ]
            }
        if path == "/api/credential":
            return {"data": [{"id": "c_r", "integrationID": "prov-r"}, {"id": "c_t", "integrationID": "prov-t"}]}
        if method == "DELETE":
            deleted_order.append(path)
            return {}
        raise AssertionError(f"Unexpected {method} {path}")

    client_order._request_json = _fake_stripped_order  # type: ignore[method-assign]
    with pytest.raises(OpenCodeSharedIntegrationError):
        await client_order.remove_provider_auth("prov-q")
    with pytest.raises(OpenCodeSharedIntegrationError):
        await client_order.remove_provider_auth("prov-r")
    assert deleted_order == []

    # Disabled reserved-ID provider and disabled custom provider both fail closed when active V2 creds exist.
    _write_v2_credential_db(
        db_path,
        [("cred_ant", "anthropic", 1, None, None, '{"type":"key","key":"SYNTH_ANT"}')],
    )
    cfg_path.write_text(
        json.dumps(
            {
                "provider": {
                    "openai": {"options": {"baseURL": "https://relay.example/v1"}},
                    "my-custom": {
                        "name": "My Custom",
                        "npm": "@ai-sdk/openai-compatible",
                        "options": {"baseURL": "https://custom.example/v1"},
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(api, "_opencode_lease", AsyncMock(return_value=None))
    res_reserved = await api.delete_opencode_provider_auth_async("openai")
    res_custom = await api.delete_opencode_custom_provider_async("my-custom")
    assert res_reserved["ok"] is False
    assert res_custom["ok"] is False
