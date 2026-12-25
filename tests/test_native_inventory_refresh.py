"""The writer's contract spans the CLI/SDK reply and PR1's durable store.

Store-only tests cannot catch importing the wrong CLI catalog, treating a failed
probe as [], restoring a deleted row on upgrade, or relabeling one account's reply.
"""

import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config.v2_config import V2Config
from core.handlers.direct_inventory_identity import NativeScope, inventory_identity
from core.handlers.direct_model_menu import read_inventory, read_menu, set_removed
from core.native_inventory_refresh import NativeInventoryRefresh
from modules.agents.direct_inventory import discover

REPO = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_codex_upgrade_failure_and_account_cutover(tmp_path, monkeypatch):
    avibe = tmp_path / "avibe"
    home = tmp_path / "codex"
    home.mkdir()
    monkeypatch.setenv("AVIBE_HOME", str(avibe))
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    (home / "config.toml").write_text('cli_auth_credentials_store = "file"')
    auth = home / "auth.json"
    auth.write_text(json.dumps({"OPENAI_API_KEY": "test-account-A"}))
    binary = tmp_path / "codex-cli"
    config = V2Config.default()
    config.agents.codex.enabled = True
    config.agents.codex.cli_path = str(binary)
    config.model_hub.agents["codex"].mode = "direct"
    config.save()
    worker = NativeInventoryRefresh(SimpleNamespace(agent_service=SimpleNamespace(is_backend_ready=lambda _: True)))
    calls = tmp_path / "calls"

    def release(rows, *, broken=False):
        rows = [dict({"priority": i, "supported_in_api": True}, **row) for i, row in enumerate(rows)]
        command = f"print({json.dumps({'models': rows})!r})" if not broken else 'print("{truncated")'
        binary.write_text(
            f'#!{sys.executable}\nimport sys\nassert sys.argv[1:] == ["debug", "models"]\n'
            f'with open({str(calls)!r},"a") as f: f.write("1")\n{command}\n'
        )
        binary.chmod(0o700)

    old = {"slug": "old", "visibility": "list", "priority": -1}
    # A closed native-auth lease must prevent starting a subprocess, even for
    # the boot scan of a freshly installed executable.
    from core.backend_restart import NativeCredentialLease

    release([old])
    with NativeCredentialLease(("codex",)):
        await worker._refresh(config, "codex", None)
    assert not calls.exists()
    worker = NativeInventoryRefresh(worker.controller)
    identity = inventory_identity("codex", config)
    assert identity
    await worker._refresh(config, "codex", None)
    assert [r.id for r in read_menu("codex", identity).models] == ["old"]
    set_removed("codex", "old", True)
    new = [{"slug": slug, "visibility": "list"} for slug in ("gpt-6.2-sol", "gpt-6.2-astra")]
    release(
        [
            old,
            {"slug": "hidden", "visibility": "hide"},
            {"slug": "subscription-only", "visibility": "list", "supported_in_api": False},
            *new,
        ]
    )
    await worker._refresh(config, "codex", None)
    before = read_inventory("codex", identity)
    assert [r.id for r in read_menu("codex", identity).models] == ["gpt-6.2-sol", "gpt-6.2-astra"]
    # Upgrading can withdraw old models and add new ones in the same reply.
    replacement = {"slug": "gpt-6.3-astra", "visibility": "list", "supported_reasoning_levels": [{"effort": "persistent"}]}
    release([replacement])
    await worker._refresh(config, "codex", None)
    current = read_inventory("codex", identity)
    assert [(row.id, row.reasoning_efforts) for row in current.models] == [("gpt-6.3-astra", ("persistent",))]
    # An API-key list with no eligible rows is a failed read, not a withdrawal.
    release([{**replacement, "supported_in_api": False}])
    await worker._refresh(config, "codex", None)
    assert read_inventory("codex", identity) == current
    assert worker.attempts["codex", None].failures == 1
    release([], broken=True)
    await worker._refresh(config, "codex", None)
    await worker._refresh(config, "codex", None)
    assert calls.read_text() == "11111"  # backoff; a reader did not spawn anything
    assert read_inventory("codex", identity) == current
    auth.write_text(json.dumps({"OPENAI_API_KEY": "test-account-B"}))
    other = inventory_identity("codex", config)
    assert other and other != identity and read_inventory("codex", other).observed_at is None
    monkeypatch.setenv("CODEX_API_KEY", "test-override-C")
    assert inventory_identity("codex", config) not in (None, identity, other)
    auth.unlink()
    third = inventory_identity("codex", config)
    assert third and third not in (identity, other)


@pytest.mark.asyncio
async def test_codex_custom_provider_follows_local_cli_without_login(tmp_path, monkeypatch):
    from vibe import api

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    (tmp_path / "config.toml").write_text(
        'model_provider="custom"\n[model_providers.custom]\nwire_api="responses"\n'
        'base_url="https://example.invalid"\nhttp_headers={Tenant="relay"}\n'
    )
    calls = tmp_path / "calls"
    binary = tmp_path / "codex-cli"
    rows = [
        {
            "slug": "gpt-6.3-astra", "visibility": "list", "priority": 1, "supported_in_api": True,
            "supported_reasoning_levels": [{"effort": "high"}, {"effort": "persistent"}],
        },
        {"slug": "relay-only", "visibility": "list", "priority": 2, "supported_in_api": False},
    ]
    binary.write_text(
        f'#!{sys.executable}\nimport sys\nassert sys.argv[1:] == ["debug", "models"]\n'
        f'with open({str(calls)!r}, "a") as f: f.write("1")\n'
        f'print({json.dumps({"models": rows})!r})\n'
    )
    binary.chmod(0o700)
    config = V2Config.default()
    config.agents.codex.enabled = True
    config.agents.codex.cli_path = str(binary)
    config.model_hub.agents["codex"].mode = "direct"
    config.save()
    worker = NativeInventoryRefresh(SimpleNamespace(agent_service=SimpleNamespace(is_backend_ready=lambda _: True)))
    assert "relay-only" not in api.codex_models(schedule_refresh=False)["models"]
    assert not calls.exists()
    await worker._refresh(config, "codex", None)
    menu = api.codex_models(schedule_refresh=False)
    assert menu["models"] == ["gpt-6.3-astra", "relay-only"]
    assert [e["value"] for e in menu["reasoning_options"]["gpt-6.3-astra"]] == ["__default__", "high", "persistent"]
    monkeypatch.setenv("CODEX_PROFILE", "other")
    assert "relay-only" not in api.codex_models(schedule_refresh=False)["models"]
    config.model_hub.agents["codex"].mode = "hub"
    await worker._refresh(config, "codex", None)
    assert calls.read_text() == "1"


@pytest.mark.asyncio
async def test_stalled_probe_does_not_block_menu_or_relabel_its_reply(tmp_path, monkeypatch):
    from core import native_inventory_refresh as refresh
    from core.handlers.direct_model_menu import PickerModel, publish_inventory

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    config = V2Config.default()
    config.model_hub.agents["codex"].mode = "direct"
    config.save()
    key = "A"
    monkeypatch.setattr(
        refresh, "_source", lambda *_: refresh._Source(NativeScope(key, key, "api"), "codex", (1,), ".")
    )
    started, finish = asyncio.Event(), asyncio.Event()

    async def blocked(*_):
        started.set()
        await finish.wait()
        return [PickerModel("not-B")]

    monkeypatch.setattr(refresh, "discover", blocked)
    publish_inventory("codex", key, [PickerModel("last-good")])
    worker = NativeInventoryRefresh(SimpleNamespace(agent_service=SimpleNamespace(is_backend_ready=lambda _: True)))
    task = asyncio.create_task(worker._refresh(config, "codex", None))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert [r.id for r in read_menu("codex", key).models] == ["last-good"]
        key = "B"
        assert read_menu("codex", key).observed_at is None
    finally:
        finish.set()
        await task
    assert read_inventory("codex", "B").observed_at is None
    key = "A"  # A rejected commit was not a successful observation of A.
    monkeypatch.setattr(refresh, "discover", AsyncMock(return_value=[PickerModel("last-good"), PickerModel("new-A")]))
    await worker._refresh(config, "codex", None)
    assert [r.id for r in read_inventory("codex", "A").models] == ["last-good", "new-A"]


@pytest.mark.asyncio
async def test_claude_preserves_aliases_even_when_they_resolve_to_one_id(monkeypatch, tmp_path):
    import claude_agent_sdk

    monkeypatch.setenv("HOME", str(tmp_path))

    class Client:
        def __init__(self, *, options):
            assert options.cli_path == "/fixture/claude" and options.strict_mcp_config

        async def connect(self):
            pass

        async def get_server_info(self):
            return {
                "account": {"apiProvider": "firstParty", "apiKeySource": "ANTHROPIC_API_KEY"},
                "models": [
                    {
                        "value": value,
                        "displayName": value,
                        "resolvedModel": "claude-new",
                        "supportedEffortLevels": ["high"],
                    }
                    for value in ("default", "opus")
                ],
            }

    monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", Client)
    settings = SimpleNamespace(cli_path="/fixture/claude")
    controller = SimpleNamespace(agent_auth_service=SimpleNamespace(_disconnect_claude_probe_client=AsyncMock()))
    rows = await discover(
        "claude", settings, settings.cli_path, str(tmp_path), NativeScope("key", "key", "api"), controller
    )
    controller.agent_auth_service._disconnect_claude_probe_client.assert_awaited_once()
    assert [(r.id, r.resolved_model, r.reasoning_efforts) for r in rows] == [
        ("default", "claude-new", ("high",)),
        ("opus", "claude-new", ("high",)),
    ]


@pytest.mark.asyncio
async def test_a_source_is_listed_once_its_sign_in_lets_go_of_the_credential(tmp_path, monkeypatch):
    from core import native_inventory_refresh as refresh
    from core.backend_restart import NativeCredentialLease, NativeMigrationBlockedError
    from core.handlers.direct_model_menu import PickerModel
    from tests.test_model_hub_resolution import _source

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    config = V2Config.default()
    config.model_hub.agents["claude"].mode = "hub"
    config.model_hub.sources = [_source("src_native0001", kind="subscription", channel="native_cli", credential_ref=None)]
    config.save()
    monkeypatch.setattr(refresh, "_binary", lambda *_: "/fixture/claude")
    monkeypatch.setattr(refresh, "discover", AsyncMock(return_value=[
        PickerModel("default", resolved_model="claude-new[1m]", reasoning_efforts=("high",)),
        PickerModel("new", resolved_model="claude-new", reasoning_efforts=("high",)),
        PickerModel("future"),
    ]))
    controller = SimpleNamespace(agent_service=SimpleNamespace(wait_backend_ready=AsyncMock()))
    with NativeCredentialLease(("claude",)):
        asking = asyncio.create_task(refresh.ask_source_cli(controller, "claude", "src_native0001"))
        await asyncio.sleep(0.1)
        refresh.discover.assert_not_awaited()
    assert await asking == {"claude-new": ("high",), "future": None}
    with NativeCredentialLease(("claude",)):  # The question gave the credential back.
        pass
    with pytest.raises(NativeMigrationBlockedError):  # A Source that is gone asks nobody.
        await refresh.ask_source_cli(controller, "claude", "src_deleted001")
    refresh.discover.assert_awaited_once()


@pytest.mark.asyncio
async def test_codex_names_are_taken_as_listed(tmp_path, monkeypatch):
    from core import native_inventory_refresh as refresh
    from core.handlers.direct_model_menu import PickerModel

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    V2Config.default().save()
    monkeypatch.setattr(refresh, "_binary", lambda *_: "/fixture/codex")
    monkeypatch.setattr(refresh, "discover", AsyncMock(return_value=[PickerModel("default"), PickerModel("new[1m]")]))
    monkeypatch.setattr(refresh.NativeCredentialLease, "assert_auth_custody", lambda *_, **__: None)
    controller = SimpleNamespace(agent_service=SimpleNamespace(wait_backend_ready=AsyncMock()))
    assert await refresh.ask_source_cli(controller, "codex", "src_native0001") == {"default": None, "new[1m]": None}


@pytest.mark.asyncio
async def test_a_setting_is_saved_while_a_cli_is_only_asked_for_its_models(tmp_path, monkeypatch):
    """Whoever needs the credential goes first, from any process. Only a real sign-in is reported as one."""
    from core import native_inventory_refresh as refresh
    from core.backend_restart import NativeCredentialLease, NativeMigrationBlockedError
    from vibe import api

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe"))
    config = V2Config.default()
    config.model_hub.agents["claude"].mode = "direct"
    config.save()
    scope = NativeScope("A", "A", "api")
    monkeypatch.setattr(refresh, "_source", lambda *_: refresh._Source(scope, "claude", (1,), "."))
    asked, ended = [], []

    async def listing(*_):
        asked.append(True)
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.2)  # A CLI takes a moment to end, and the credential is its until then.
            ended.append(True)

    monkeypatch.setattr(refresh, "discover", listing)
    worker = NativeInventoryRefresh(SimpleNamespace(agent_service=SimpleNamespace(is_backend_ready=lambda _: True)))

    async def ask():
        task = asyncio.create_task(worker._refresh(config, "claude", None))
        while len(asked) == len(ended):
            await asyncio.sleep(0.01)
        return task

    task = await ask()
    await asyncio.to_thread(api._assert_direct_claude_custody)  # A status read neither ends it nor calls it a sign-in.
    assert not task.done() and not ended

    save = (
        "from vibe.api import _native_auth_write as w\n"
        "print(w('claude', authentication=False)(lambda: 'saved')())"
    )
    other = await asyncio.create_subprocess_exec(
        sys.executable, "-c", save, stdout=asyncio.subprocess.PIPE, cwd=str(REPO))
    out, _ = await asyncio.wait_for(other.communicate(), timeout=60)
    assert out.decode().strip().endswith("saved") and ended == [True]
    await asyncio.wait_for(task, timeout=5)
    assert ("claude", None) not in worker.attempts  # Not a failed answer: the next poll asks again.

    task = await ask()
    assert await api._native_auth_write("claude", authentication=False)(AsyncMock(return_value="saved"))() == "saved"
    await asyncio.wait_for(task, timeout=5)

    with NativeCredentialLease(("claude",)):
        started = asyncio.get_running_loop().time()
        with pytest.raises(NativeMigrationBlockedError, match="native_auth_in_progress"):
            await NativeCredentialLease(("claude",)).claim()
        assert asyncio.get_running_loop().time() - started < 2
