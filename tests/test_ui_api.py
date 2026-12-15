import asyncio
import json
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import modules.agents.opencode.client_manager as opencode_client_manager
from tests._fast_sqlite_fixture import memoize_migration_policy
from tests.opencode_generation_fakes import lease_via
from tests.opencode_generation_fakes import ui_lease
from config.v2_config import (
    AgentsConfig,
    CodexConfig,
    ModelHubBackendModelConfig,
    PlatformsConfig,
    RuntimeConfig,
    SlackConfig,
    UiConfig,
    V2Config,
)
from config import paths
from config.v2_settings import LEGACY_ROUTING_ALIASES, ChannelSettings, SettingsStore
from core.vibe_agents import VibeAgentStore
from core import chat_discovery
from core.services import scope_settings
from modules.agents.catalog import AGENT_BACKENDS
from vibe import api, backend_model_catalog, cli_paths
from vibe.opencode_config import parse_jsonc_object


@pytest.fixture(scope="module", autouse=True)
def _memoize_migration_policy():
    with memoize_migration_policy():
        yield


@pytest.fixture
def healthy_cli_observation(monkeypatch):
    """Command-selection tests assume a usable fake CLI, not a real supervisor.

    Filesystem/probe/read-back failure contracts are exercised with real owned
    children in test_cli_health, test_cli_repair and test_cli_detection_api.
    """
    def observe(binary, backend=None):
        path = binary if api.os.path.isabs(binary) else api.resolve_cli_path(binary)
        return api.CliHealth(bool(path), path, "ok" if path else "missing", "1.0.0" if path else None).payload()
    monkeypatch.setattr(api, "detect_cli", observe)


class _PopenFromRun:
    def __init__(self, cmd, *args, **kwargs):
        result = api.subprocess.run(cmd, **kwargs)
        self.args = cmd
        self.returncode = result.returncode
        self._stdout = result.stdout
        self._stderr = result.stderr

    def communicate(self, timeout=None):
        return self._stdout, self._stderr


def test_opencode_options_release_their_controller_lease(monkeypatch):
    import config.v2_compat as v2_compat
    import modules.agents.opencode as opencode_module

    class _FakeManager:
        def __init__(self):
            self.closed = 0
            self.closed_loop = None

        async def get_available_agents(self, directory):
            return [{"name": "build", "mode": "primary", "hidden": False}]

        async def get_available_models(self, directory):
            return {
                "providers": [
                    {
                        "id": "openai",
                        "models": {
                            "gpt-5": {},
                        },
                    }
                ]
            }

        async def get_providers(self):
            return {"all": [{"id": "openai", "name": "OpenAI"}], "connected": ["openai"]}

        async def get_default_config(self, directory):
            return {"model": "openai/gpt-5"}

        async def close_http_session(self, *, loop=None):
            self.closed += 1
            self.closed_loop = loop

    fake_manager = _FakeManager()

    class _FakeServerManager:
        @staticmethod
        async def get_instance(**kwargs):
            return fake_manager

    monkeypatch.setattr(api, "_OPENCODE_OPTIONS_CACHE", {})
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: object()))
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda config: SimpleNamespace(
            opencode=SimpleNamespace(
                binary="opencode",
                port=4096,
                request_timeout_seconds=10,
            )
        ),
    )
    monkeypatch.setattr(opencode_client_manager, "lease_opencode_server", lease_via(_FakeServerManager.get_instance))
    monkeypatch.setattr(
        opencode_module,
        "build_reasoning_effort_options",
        lambda models, model_key: [{"value": "__default__"}],
    )

    result = asyncio.run(api.opencode_options_async("~/workspace"))

    assert result["ok"] is True
    assert result["data"]["defaults"] == {"model": "openai/gpt-5"}
    # The UI process leases the controller's generation and gives it back.
    assert [lease.released for lease in opencode_client_manager.lease_opencode_server.leases] == [True]


def test_opencode_options_treats_disabled_model_hub_as_direct(monkeypatch):
    import config.v2_compat as v2_compat
    import modules.agents.opencode as opencode_module

    captured_kwargs = {}

    class _FakeManager:
        async def get_available_agents(self, directory):
            return []

        async def get_available_models(self, directory):
            return {"providers": []}

        async def get_providers(self):
            return {"all": [], "connected": []}

        async def get_default_config(self, directory):
            return {}

        async def close_http_session(self, *, loop=None):
            pass

    class _FakeServerManager:
        @staticmethod
        async def get_instance(**kwargs):
            captured_kwargs.update(kwargs)
            return _FakeManager()

    v2_config = V2Config(
        mode="self_host",
        version="v2",
        slack=SlackConfig(),
        agents=AgentsConfig(),
        runtime=RuntimeConfig(
            default_cwd=".",
            resource_governance={
                "mode": "enabled",
                "agent_group_name": "ui-agents",
            },
        ),
    )
    v2_config.model_hub.agents["opencode"].mode = "hub"
    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "0")
    monkeypatch.setattr(api, "_OPENCODE_OPTIONS_CACHE", {})
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: v2_config))
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda config: SimpleNamespace(
            opencode=SimpleNamespace(
                binary="opencode",
                port=4096,
                request_timeout_seconds=10,
            )
        ),
    )
    monkeypatch.setattr(opencode_client_manager, "lease_opencode_server", lease_via(_FakeServerManager.get_instance))
    monkeypatch.setattr(
        opencode_module,
        "build_reasoning_effort_options",
        lambda models, model_key: [{"value": "__default__"}],
    )

    result = asyncio.run(api.opencode_options_async("~/workspace"))

    assert result["ok"] is True
    assert len(opencode_client_manager.lease_opencode_server.leases) == 1


def test_opencode_options_in_hub_mode_returns_projection_without_server(monkeypatch):
    import config.v2_compat as v2_compat

    class _ForbiddenServerManager:
        @staticmethod
        async def get_instance(**kwargs):
            raise AssertionError("Hub options must not acquire the OpenCode server")

    v2_config = V2Config(
        mode="self_host",
        version="v2",
        slack=SlackConfig(),
        agents=AgentsConfig(),
        runtime=RuntimeConfig(default_cwd="."),
    )
    v2_config.model_hub.agents["opencode"].mode = "hub"
    v2_config.model_hub.agents["opencode"].models = [
        ModelHubBackendModelConfig(
            id="deepseek-v3.2",
            display_name="DeepSeek V3.2",
            supports_reasoning=True,
            reasoning_efforts=["high"],
            native_protocol="openai_responses",
        ),
        ModelHubBackendModelConfig(
            id="claude-opus-5",
            display_name="Claude Opus 5",
            supports_reasoning=True,
            reasoning_efforts=["max"],
            native_protocol="anthropic",
        ),
    ]
    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    monkeypatch.setattr(api, "_OPENCODE_OPTIONS_CACHE", {})
    load_config = Mock(return_value=v2_config)
    monkeypatch.setattr(api.V2Config, "load", staticmethod(load_config))
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda config: SimpleNamespace(
            opencode=SimpleNamespace(
                binary="opencode",
                port=4096,
                request_timeout_seconds=10,
            )
        ),
    )
    monkeypatch.setattr(
        opencode_client_manager,
        "lease_opencode_server",
        lease_via(_ForbiddenServerManager.get_instance),
    )

    result = asyncio.run(api.opencode_options_async("~/workspace"))

    assert result["ok"] is True
    load_config.assert_called_once_with()
    assert result["data"]["agents"] == []
    assert result["data"]["defaults"] == {}
    assert result["data"]["source"] == "model hub projection (persisted)"
    assert result["data"]["live"] is False
    assert api._OPENCODE_OPTIONS_CACHE == {}
    providers = {
        provider["id"]: provider
        for provider in result["data"]["models"]["providers"]
    }
    assert set(providers) == {"avibe-openai", "avibe-anthropic"}
    assert set(providers["avibe-openai"]["models"]) == {"deepseek-v3.2"}
    assert set(providers["avibe-anthropic"]["models"]) == {"claude-opus-5"}
    assert "native_protocol" not in providers["avibe-openai"]["models"]["deepseek-v3.2"]
    assert result["data"]["reasoning_options"] == {
        "deepseek-v3.2": [
            {"value": "__default__", "label": "(Default)"},
            {"value": "high", "label": "High"},
        ],
        "claude-opus-5": [
            {"value": "__default__", "label": "(Default)"},
            {"value": "max", "label": "Max"},
        ],
    }


def test_opencode_empty_hub_projection_does_not_poison_direct_cache(monkeypatch):
    import config.v2_compat as v2_compat

    class _FakeManager:
        async def get_available_agents(self, directory):
            return [{"name": "build"}]

        async def get_available_models(self, directory, *, model_hub_models=None):
            return {"providers": []}

        async def get_providers(self):
            return {"all": [], "connected": []}

        async def get_default_config(self, directory):
            return {}

        async def close_http_session(self, *, loop=None):
            return None

    manager = _FakeManager()

    class _FakeServerManager:
        @staticmethod
        async def get_instance(**kwargs):
            return manager

    v2_config = V2Config(
        mode="self_host",
        version="v2",
        slack=SlackConfig(),
        agents=AgentsConfig(),
        runtime=RuntimeConfig(default_cwd="."),
    )
    v2_config.model_hub.agents["opencode"].mode = "hub"
    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    monkeypatch.setattr(api, "_OPENCODE_OPTIONS_CACHE", {})
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: v2_config))
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda config: SimpleNamespace(
            opencode=SimpleNamespace(
                binary="opencode",
                port=4096,
                request_timeout_seconds=10,
            )
        ),
    )
    monkeypatch.setattr(opencode_client_manager, "lease_opencode_server", lease_via(_FakeServerManager.get_instance))
    monkeypatch.setattr(api, "_read_opencode_user_config", AsyncMock(return_value=SimpleNamespace(providers={})))

    hub_result = asyncio.run(
        api.opencode_options_async("/tmp/workspace", model_hub_models={})
    )
    v2_config.model_hub.agents["opencode"].mode = "direct"
    direct_result = asyncio.run(
        api.opencode_options_async("/tmp/workspace", model_hub_models={})
    )

    assert hub_result["data"]["agents"] == []
    assert direct_result["data"]["agents"] == [{"name": "build"}]
    assert len(opencode_client_manager.lease_opencode_server.leases) == 1
    assert api._OPENCODE_OPTIONS_CACHE["/tmp/workspace"]["mode"] == "direct"


def test_opencode_options_cache_tracks_current_model_hub_projection(monkeypatch):
    import config.v2_compat as v2_compat
    import modules.agents.opencode as opencode_module

    projections = []

    class _FakeManager:
        async def get_available_agents(self, directory):
            return []

        async def get_available_models(self, directory, *, model_hub_models=None):
            projections.append(model_hub_models)
            return {"providers": []}

        async def get_providers(self):
            return {"all": [], "connected": []}

        async def get_default_config(self, directory):
            return {}

        async def close_http_session(self, *, loop=None):
            pass

    manager = _FakeManager()

    class _FakeServerManager:
        @staticmethod
        async def get_instance(**kwargs):
            return manager

    monkeypatch.setattr(api, "_OPENCODE_OPTIONS_CACHE", {})
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: object()))
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda config: SimpleNamespace(
            opencode=SimpleNamespace(
                binary="opencode",
                port=4096,
                request_timeout_seconds=10,
            )
        ),
    )
    monkeypatch.setattr(opencode_client_manager, "lease_opencode_server", lease_via(_FakeServerManager.get_instance))
    monkeypatch.setattr(
        opencode_module,
        "build_reasoning_effort_options",
        lambda models, model_key: [],
    )
    first = {"custom/first": {"id": "custom/first"}}
    second = {"custom/second": {"id": "custom/second"}}

    asyncio.run(
        api.opencode_options_async(
            "/tmp/workspace",
            model_hub_models=first,
        )
    )
    cached = asyncio.run(
        api.opencode_options_async(
            "/tmp/workspace",
            model_hub_models=first,
        )
    )
    asyncio.run(
        api.opencode_options_async(
            "/tmp/workspace",
            model_hub_models=second,
        )
    )

    assert cached["cached"] is True
    assert projections == [first, second]


def test_opencode_options_does_not_fall_back_across_model_hub_projections(
    monkeypatch,
):
    import config.v2_compat as v2_compat

    class _FakeServerManager:
        @staticmethod
        async def get_instance(**kwargs):
            # The controller has no generation to lease.
            raise RuntimeError("daemon unavailable")

    stale_projection = {"custom/old": {"id": "custom/old"}}
    current_projection = {"custom/new": {"id": "custom/new"}}
    monkeypatch.setattr(
        api,
        "_OPENCODE_OPTIONS_CACHE",
        {
            "/tmp/workspace": {
                "data": {"models": {"providers": []}},
                "updated_at": time.monotonic(),
                "model_hub_projection": json.dumps(
                    stale_projection,
                    ensure_ascii=True,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            }
        },
    )
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: object()))
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda config: SimpleNamespace(
            opencode=SimpleNamespace(
                binary="opencode",
                port=4096,
                request_timeout_seconds=10,
            )
        ),
    )
    monkeypatch.setattr(opencode_client_manager, "lease_opencode_server", lease_via(_FakeServerManager.get_instance))

    result = asyncio.run(
        api.opencode_options_async(
            "/tmp/workspace",
            model_hub_models=current_projection,
        )
    )

    assert result == {"ok": False, "error": "daemon unavailable"}


def test_sync_opencode_options_delegates_snapshot_loading(monkeypatch):
    calls = []

    async def options(cwd):
        calls.append(cwd)
        return {"ok": True, "data": {"models": {"providers": []}}}

    monkeypatch.setattr(api, "opencode_options_async", options)

    result = api.opencode_options("/tmp/workspace")

    assert result["ok"] is True
    assert calls == ["/tmp/workspace"]


def test_opencode_provider_settings_report_no_controller_generation(monkeypatch):
    # The controller had no generation to lease, for example while the Hub
    # engine is down; the UI process never launches one itself.
    monkeypatch.setattr(api, "_opencode_lease", AsyncMock(return_value=None))

    result = asyncio.run(api.get_opencode_providers_async())

    assert result["ok"] is False
    api._opencode_lease.assert_awaited_once()


def test_opencode_options_filters_unconfigured_provider_models(monkeypatch, tmp_path):
    import config.v2_compat as v2_compat
    import modules.agents.opencode as opencode_module

    class _FakeManager:
        async def get_available_agents(self, directory):
            return []

        async def get_available_models(self, directory):
            return {
                "providers": [
                    {"id": "openai", "models": {"gpt-5": {}}},
                    {"id": "poe", "models": {"claude-opus-4": {}}},
                    {"id": "alibaba-cn", "models": {"qwen-max": {}}},
                    {
                        "id": "custom",
                        "models": {
                            "first-model": {
                                "vibe_remote": {"model_hub_projected": True}
                            },
                            "native-model": {},
                        },
                    },
                ],
                "default": {
                    "openai": "gpt-5",
                    "poe": "claude-opus-4",
                    "alibaba-cn": "qwen-max",
                },
            }

        async def get_providers(self):
            return {
                "all": [
                    {"id": "openai", "name": "OpenAI"},
                    {"id": "poe", "name": "Poe"},
                    {"id": "alibaba-cn", "name": "Alibaba (China)"},
                ],
                "connected": ["openai", "poe", "alibaba-cn"],
            }

        async def get_default_config(self, directory):
            return {}

        async def close_http_session(self, *, loop=None):
            pass

    class _FakeServerManager:
        @staticmethod
        async def get_instance(**kwargs):
            return _FakeManager()

    auth_path = tmp_path / ".local" / "share" / "opencode" / "auth.json"
    auth_path.parent.mkdir(parents=True)
    auth_path.write_text(json.dumps({"openai": {"type": "api", "key": "sk-test"}}))

    monkeypatch.setattr(api, "_OPENCODE_OPTIONS_CACHE", {})
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: object()))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda config: SimpleNamespace(
            opencode=SimpleNamespace(
                binary="opencode",
                port=4096,
                request_timeout_seconds=10,
            )
        ),
    )
    monkeypatch.setattr(opencode_client_manager, "lease_opencode_server", lease_via(_FakeServerManager.get_instance))
    monkeypatch.setattr(
        opencode_module,
        "build_reasoning_effort_options",
        lambda models, model_key: [{"value": "__default__"}],
    )

    result = asyncio.run(api.opencode_options_async("/tmp/workspace"))

    providers = result["data"]["models"]["providers"]
    assert [p["id"] for p in providers] == ["openai", "custom"]
    custom = next(provider for provider in providers if provider["id"] == "custom")
    assert set(custom["models"]) == {"first-model"}
    assert result["data"]["models"]["default"] == {}


@pytest.mark.parametrize("v2_first", [None, False, True], ids=["legacy", "mixed", "mixed-reversed"])
def test_opencode_options_keeps_legacy_config_api_key_provider(monkeypatch, tmp_path, v2_first):
    # A concurrent config replacement must not combine the first document's
    # grant with a later model list. Static single-layer fixtures missed this.
    from pathlib import Path
    import config.v2_compat as v2_compat
    import modules.agents.opencode as opencode_module

    class _FakeManager:
        async def get_available_agents(self, directory):
            return []

        async def get_available_models(self, directory):
            return {
                "providers": [
                    {"id": "poe", "models": {"claude-opus-4": {}}},
                    {"id": "alibaba-cn", "models": {"qwen-max": {}}},
                ],
                "default": {
                    "poe": "claude-opus-4",
                    "alibaba-cn": "qwen-max",
                },
            }

        async def get_providers(self):
            return {
                "all": [
                    {"id": "poe", "name": "Poe"},
                    {"id": "alibaba-cn", "name": "Alibaba (China)"},
                ],
                "connected": ["poe", "alibaba-cn"],
            }

        async def get_default_config(self, directory):
            return {}

        async def close_http_session(self, *, loop=None):
            pass

    class _FakeServerManager:
        @staticmethod
        async def get_instance(**kwargs):
            return _FakeManager()

    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True)
    layers = {
        "provider": {"poe": {"options": {"apiKey": "sk-poe"}, "models": {"local": {"name": "V1"}}}},
        "providers": {"poe": {"models": {"local": {"name": "V2"}}}},
    }
    if v2_first is None:
        del layers["providers"]
    elif v2_first:
        layers = dict(reversed(layers.items()))
    config_path.write_text(json.dumps(layers), encoding="utf-8")
    read_text = Path.read_text

    def replace_after_read(path, *args, **kwargs):
        content = read_text(path, *args, **kwargs)
        if path == config_path:
            path.write_text("{}", encoding="utf-8")
        return content

    monkeypatch.setattr(Path, "read_text", replace_after_read)
    monkeypatch.setattr(api, "_OPENCODE_OPTIONS_CACHE", {})
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: object()))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda config: SimpleNamespace(
            opencode=SimpleNamespace(
                binary="opencode",
                port=4096,
                request_timeout_seconds=10,
            )
        ),
    )
    monkeypatch.setattr(opencode_client_manager, "lease_opencode_server", lease_via(_FakeServerManager.get_instance))
    monkeypatch.setattr(
        opencode_module,
        "build_reasoning_effort_options",
        lambda models, model_key: [{"value": "__default__"}],
    )

    result = asyncio.run(api.opencode_options_async("/tmp/workspace"))

    providers = result["data"]["models"]["providers"]
    assert [p["id"] for p in providers] == ["poe"]
    assert providers[0]["models"]["local"]["name"] == ("V1" if v2_first is None else "V2")
    assert result["data"]["models"]["default"] == {}


def test_opencode_options_does_not_readd_unconfigured_user_model_provider(
    monkeypatch, tmp_path
):
    import config.v2_compat as v2_compat
    import modules.agents.opencode as opencode_module

    class _FakeManager:
        async def get_available_agents(self, directory):
            return []

        async def get_available_models(self, directory):
            return {
                "providers": [
                    {"id": "openai", "models": {"gpt-5": {}}},
                ],
                "default": {"openai": "gpt-5"},
            }

        async def get_providers(self):
            return {
                "all": [
                    {"id": "openai", "name": "OpenAI"},
                    {"id": "deepseek", "name": "DeepSeek"},
                ],
                "connected": ["openai", "deepseek"],
            }

        async def get_default_config(self, directory):
            return {}

        async def close_http_session(self, *, loop=None):
            pass

    class _FakeServerManager:
        @staticmethod
        async def get_instance(**kwargs):
            return _FakeManager()

    auth_path = tmp_path / ".local" / "share" / "opencode" / "auth.json"
    auth_path.parent.mkdir(parents=True)
    auth_path.write_text(json.dumps({"openai": {"type": "api", "key": "sk-test"}}))
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps(
            {
                "provider": {
                    "deepseek": {
                        "models": {
                            "manual-deepseek-chat": {
                                "name": "manual-deepseek-chat",
                                "variants": {"high": {"reasoningEffort": "high"}},
                            }
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(api, "_OPENCODE_OPTIONS_CACHE", {})
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: object()))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda config: SimpleNamespace(
            opencode=SimpleNamespace(
                binary="opencode",
                port=4096,
                request_timeout_seconds=10,
            )
        ),
    )
    monkeypatch.setattr(opencode_client_manager, "lease_opencode_server", lease_via(_FakeServerManager.get_instance))
    monkeypatch.setattr(
        opencode_module,
        "build_reasoning_effort_options",
        lambda models, model_key: [{"value": "__default__"}],
    )

    result = asyncio.run(api.opencode_options_async("/tmp/workspace"))

    providers = result["data"]["models"]["providers"]
    assert [p["id"] for p in providers] == ["openai"]


def test_opencode_options_filters_catalog_provider_with_only_stale_user_model(
    monkeypatch, tmp_path
):
    import config.v2_compat as v2_compat
    import modules.agents.opencode as opencode_module

    class _FakeManager:
        async def get_available_agents(self, directory):
            return []

        async def get_available_models(self, directory):
            return {
                "providers": [
                    {"id": "openai", "models": {"gpt-5": {}}},
                    {"id": "zai", "models": {"glm-5.2": {}}},
                ],
                "default": {
                    "openai": "gpt-5",
                    "zai": "glm-5.2",
                },
            }

        async def get_providers(self):
            return {
                "all": [
                    {"id": "openai", "name": "OpenAI"},
                    {"id": "zai", "name": "Z.AI"},
                ],
                "connected": ["openai", "zai"],
            }

        async def get_default_config(self, directory):
            return {}

        async def close_http_session(self, *, loop=None):
            pass

    class _FakeServerManager:
        @staticmethod
        async def get_instance(**kwargs):
            return _FakeManager()

    auth_path = tmp_path / ".local" / "share" / "opencode" / "auth.json"
    auth_path.parent.mkdir(parents=True)
    auth_path.write_text(json.dumps({"openai": {"type": "api", "key": "sk-test"}}))
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps(
            {
                "provider": {
                    "zai": {
                        "options": {"baseURL": "https://relay.example"},
                        "models": {
                            "glm-5.2": {
                                "id": "glm-5.2",
                                "name": "glm-5.2",
                                "vibe_remote": {"user_model": True},
                            }
                        },
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(api, "_OPENCODE_OPTIONS_CACHE", {})
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: object()))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda config: SimpleNamespace(
            opencode=SimpleNamespace(
                binary="opencode",
                port=4096,
                request_timeout_seconds=10,
            )
        ),
    )
    monkeypatch.setattr(opencode_client_manager, "lease_opencode_server", lease_via(_FakeServerManager.get_instance))
    monkeypatch.setattr(
        opencode_module,
        "build_reasoning_effort_options",
        lambda models, model_key: [{"value": "__default__"}],
    )

    result = asyncio.run(api.opencode_options_async("/tmp/workspace"))

    assert result["ok"] is True
    providers = result["data"]["models"]["providers"]
    assert [p["id"] for p in providers] == ["openai"]
    assert result["data"]["models"]["default"] == {}


def test_opencode_options_preserves_models_when_provider_catalog_fails(
    monkeypatch, tmp_path
):
    import config.v2_compat as v2_compat
    import modules.agents.opencode as opencode_module

    class _FakeManager:
        async def get_available_agents(self, directory):
            return []

        async def get_available_models(self, directory):
            return {
                "providers": [
                    {"id": "ollama", "models": {"llama3.1": {}}},
                ],
                "default": {"ollama": "llama3.1"},
            }

        async def get_providers(self):
            raise RuntimeError("provider endpoint unavailable")

        async def get_default_config(self, directory):
            return {}

        async def close_http_session(self, *, loop=None):
            pass

    class _FakeServerManager:
        @staticmethod
        async def get_instance(**kwargs):
            return _FakeManager()

    monkeypatch.setattr(api, "_OPENCODE_OPTIONS_CACHE", {})
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: object()))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda config: SimpleNamespace(
            opencode=SimpleNamespace(
                binary="opencode",
                port=4096,
                request_timeout_seconds=10,
            )
        ),
    )
    monkeypatch.setattr(opencode_client_manager, "lease_opencode_server", lease_via(_FakeServerManager.get_instance))
    monkeypatch.setattr(
        opencode_module,
        "build_reasoning_effort_options",
        lambda models, model_key: [{"value": "__default__"}],
    )

    result = asyncio.run(api.opencode_options_async("/tmp/workspace"))

    providers = result["data"]["models"]["providers"]
    assert [p["id"] for p in providers] == ["ollama"]
    assert providers[0]["models"] == {"llama3.1": {}}


def test_opencode_options_overlays_user_configured_models(monkeypatch, tmp_path):
    import config.v2_compat as v2_compat

    class _FakeManager:
        async def get_available_agents(self, directory):
            return []

        async def get_available_models(self, directory):
            return {
                "providers": [
                    {"id": "deepseek", "models": {"deepseek-chat": {}}},
                ],
                "default": {"deepseek": "deepseek-chat"},
            }

        async def get_providers(self):
            return {
                "all": [{"id": "deepseek", "name": "DeepSeek"}],
                "connected": ["deepseek"],
            }

        async def get_default_config(self, directory):
            return {}

        async def close_http_session(self, *, loop=None):
            pass

    class _FakeServerManager:
        @staticmethod
        async def get_instance(**kwargs):
            return _FakeManager()

    auth_path = tmp_path / ".local" / "share" / "opencode" / "auth.json"
    auth_path.parent.mkdir(parents=True)
    auth_path.write_text(json.dumps({"deepseek": {"type": "api", "key": "sk-test"}}))
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps(
            {
                "provider": {
                    "deepseek": {
                        "models": {
                            "manual-regression-model": {
                                "name": "manual-regression-model",
                                "variants": {
                                    "low": {"effort": "low"},
                                    "high": {"effort": "high"},
                                },
                            }
                        }
                    }
                }
            }
        )
    )

    monkeypatch.setattr(api, "_OPENCODE_OPTIONS_CACHE", {})
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: object()))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda config: SimpleNamespace(
            opencode=SimpleNamespace(
                binary="opencode",
                port=4096,
                request_timeout_seconds=10,
            )
        ),
    )
    monkeypatch.setattr(opencode_client_manager, "lease_opencode_server", lease_via(_FakeServerManager.get_instance))

    result = asyncio.run(api.opencode_options_async("/tmp/workspace"))

    provider = result["data"]["models"]["providers"][0]
    assert provider["id"] == "deepseek"
    assert sorted(provider["models"]) == ["deepseek-chat", "manual-regression-model"]
    reasoning_values = [
        entry["value"]
        for entry in result["data"]["reasoning_options"]["deepseek/manual-regression-model"]
    ]
    assert reasoning_values == ["__default__", "low", "high"]


def test_opencode_options_includes_custom_provider_models(monkeypatch, tmp_path):
    import config.v2_compat as v2_compat

    class _FakeManager:
        async def get_available_agents(self, directory):
            return []

        async def get_available_models(self, directory):
            return {
                "providers": [
                    {"id": "openai", "models": {"gpt-5": {}}},
                ],
                "default": {"openai": "gpt-5"},
            }

        async def get_providers(self):
            return {
                "all": [{"id": "openai", "name": "OpenAI"}],
                "connected": ["openai"],
            }

        async def get_default_config(self, directory):
            return {}

        async def close_http_session(self, *, loop=None):
            pass

    class _FakeServerManager:
        @staticmethod
        async def get_instance(**kwargs):
            return _FakeManager()

    auth_path = tmp_path / ".local" / "share" / "opencode" / "auth.json"
    auth_path.parent.mkdir(parents=True)
    auth_path.write_text(
        json.dumps(
            {
                "openai": {"type": "api", "key": "sk-openai"},
                "my-relay": {"type": "api", "key": "sk-relay"},
            }
        )
    )
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps(
            {
                "provider": {
                    "my-relay": {
                        "name": "My Relay",
                        "npm": "@ai-sdk/openai-compatible",
                        "options": {"baseURL": "https://relay.example/v1"},
                        "vibe_remote": {
                            "custom": True,
                            "adapter": "openai-compatible",
                        },
                        "models": {
                            "relay-chat": {
                                "name": "relay-chat",
                                "variants": {"high": {"effort": "high"}},
                            }
                        },
                    }
                }
            }
        )
    )

    monkeypatch.setattr(api, "_OPENCODE_OPTIONS_CACHE", {})
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: object()))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda config: SimpleNamespace(
            opencode=SimpleNamespace(
                binary="opencode",
                port=4096,
                request_timeout_seconds=10,
            )
        ),
    )
    monkeypatch.setattr(opencode_client_manager, "lease_opencode_server", lease_via(_FakeServerManager.get_instance))

    result = asyncio.run(api.opencode_options_async("/tmp/workspace"))

    providers = result["data"]["models"]["providers"]
    ids = [provider["id"] for provider in providers]
    assert ids == ["openai", "my-relay"]
    relay = next(provider for provider in providers if provider["id"] == "my-relay")
    assert sorted(relay["models"]) == ["relay-chat"]
    reasoning_values = [
        entry["value"]
        for entry in result["data"]["reasoning_options"]["my-relay/relay-chat"]
    ]
    assert reasoning_values == ["__default__", "high"]


def test_opencode_options_includes_keyless_custom_provider_models(monkeypatch, tmp_path):
    import config.v2_compat as v2_compat

    class _FakeManager:
        async def get_available_agents(self, directory):
            return []

        async def get_available_models(self, directory):
            return {
                "providers": [
                    {"id": "openai", "models": {"gpt-5": {}}},
                ],
                "default": {"openai": "gpt-5"},
            }

        async def get_providers(self):
            return {
                "all": [{"id": "openai", "name": "OpenAI"}],
                "connected": ["openai"],
            }

        async def get_default_config(self, directory):
            return {}

        async def close_http_session(self, *, loop=None):
            pass

    class _FakeServerManager:
        @staticmethod
        async def get_instance(**kwargs):
            return _FakeManager()

    auth_path = tmp_path / ".local" / "share" / "opencode" / "auth.json"
    auth_path.parent.mkdir(parents=True)
    auth_path.write_text(json.dumps({"openai": {"type": "api", "key": "sk-openai"}}))
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps(
            {
                "provider": {
                    "llama.cpp": {
                        "name": "llama.cpp",
                        "npm": "@ai-sdk/openai-compatible",
                        "options": {"baseURL": "http://127.0.0.1:8080/v1"},
                        "vibe_remote": {
                            "custom": True,
                            "adapter": "openai-compatible",
                        },
                        "models": {
                            "local-model": {
                                "name": "local-model",
                                "vibe_remote": {"user_model": True},
                            }
                        },
                    }
                }
            }
        )
    )

    monkeypatch.setattr(api, "_OPENCODE_OPTIONS_CACHE", {})
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: object()))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda config: SimpleNamespace(
            opencode=SimpleNamespace(
                binary="opencode",
                port=4096,
                request_timeout_seconds=10,
            )
        ),
    )
    monkeypatch.setattr(opencode_client_manager, "lease_opencode_server", lease_via(_FakeServerManager.get_instance))

    result = asyncio.run(api.opencode_options_async("/tmp/workspace"))

    providers = result["data"]["models"]["providers"]
    ids = [provider["id"] for provider in providers]
    assert ids == ["openai", "llama.cpp"]
    assert result["data"]["models"]["default"] == {}
    local = next(provider for provider in providers if provider["id"] == "llama.cpp")
    assert local["models"] == {"local-model": {"name": "local-model", "vibe_remote": {"user_model": True}}}


@pytest.mark.parametrize("shape", ["v1", "v2"])
def test_opencode_options_allowlists_public_menu_fields_and_strips_credentials(
    monkeypatch, tmp_path, shape
):
    """Contract: /api/opencode/options positive-selects public menu fields and strips V1/V2 config credentials.

    Regression: Forwarding raw OpenCode config/provider/agent payloads exposed options.apiKey,
    providers.*.settings.apiKey, headers, and MCP env secrets in live and cached menu responses.
    Gap: Existing opencode_options tests returned minimal stubs without provider options/settings or raw config.
    """
    import config.v2_compat as v2_compat

    secrets = (
        "fixture-provider-key",
        "fixture-header-tok",
        "fixture-variant-tok",
        "fixture-mcp-tok",
        "fixture-agent-secret",
    )

    class _FakeManager:
        async def get_available_agents(self, directory):
            return [
                {
                    "name": "build",
                    "display_name": "Build",
                    "mode": "primary",
                    "hidden": False,
                    "description": "Default agent",
                    "options": {"apiKey": "fixture-agent-secret"},
                    "prompt": "fixture-agent-secret",
                }
            ]

        async def get_available_models(self, directory):
            if shape == "v1":
                provider_entry = {
                    "id": "openai",
                    "name": "OpenAI",
                    "npm": "@ai-sdk/openai",
                    "options": {
                        "apiKey": "fixture-provider-key",
                        "headers": {"Authorization": "Bearer fixture-header-tok"},
                    },
                    "models": {
                        "gpt-5": {
                            "id": "gpt-5",
                            "name": "GPT-5",
                            "headers": {"x-api-key": "fixture-header-tok"},
                            "variants": {
                                "high": {
                                    "reasoningEffort": "high",
                                    "headers": {"Authorization": "Bearer fixture-variant-tok"},
                                }
                            },
                            "capabilities": {"reasoning": True, "secret_blob": "fixture-header-tok"},
                        }
                    },
                }
            else:
                provider_entry = {
                    "id": "openai",
                    "name": "OpenAI",
                    "settings": {"apiKey": "fixture-provider-key", "baseURL": "http://127.0.0.1:9999/v1"},
                    "headers": {"Authorization": "Bearer fixture-header-tok"},
                    "body": {"token": "fixture-header-tok"},
                    "models": {
                        "gpt-5": {
                            "id": "gpt-5",
                            "name": "GPT-5",
                            "settings": {"apiKey": "fixture-provider-key"},
                            "variants": [
                                {"id": "high", "headers": {"x-api-key": "fixture-variant-tok"}}
                            ],
                            "capabilities": {"reasoning": True},
                        }
                    },
                }
            return {"providers": [provider_entry], "default": {"openai": "gpt-5"}}

        async def get_providers(self):
            if shape == "v2":
                return {
                    "all": [{"id": "openai", "name": "OpenAI", "integrationID": "openai"}],
                    "connected": ["openai"],
                    "connections": {"openai": {"connected": True, "auth_type": "api"}},
                }
            return {"all": [{"id": "openai", "name": "OpenAI"}], "connected": ["openai"]}

        async def get_default_config(self, directory):
            if shape == "v1":
                return {
                    "model": "openai/gpt-5",
                    "small_model": "openai/gpt-5-mini",
                    "default_agent": "build",
                    "agent": {"build": {"prompt": "fixture-agent-secret"}},
                    "provider": {
                        "openai": {
                            "options": {
                                "apiKey": "fixture-provider-key",
                                "headers": {"Authorization": "Bearer fixture-header-tok"},
                            }
                        }
                    },
                    "mcp": {"srv": {"environment": {"TOKEN": "fixture-mcp-tok"}}},
                }
            return {
                "model": "openai/gpt-5",
                "small_model": "openai/gpt-5-mini",
                "default_agent": "build",
                "providers": {
                    "openai": {
                        "settings": {"apiKey": "fixture-provider-key"},
                        "headers": {"Authorization": "Bearer fixture-header-tok"},
                    }
                },
                "mcp": {"srv": {"headers": {"Authorization": "Bearer fixture-mcp-tok"}}},
            }

        async def close_http_session(self, *, loop=None):
            pass

    class _FakeServerManager:
        @staticmethod
        async def get_instance(**kwargs):
            return _FakeManager()

    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True)
    if shape == "v1":
        config_doc = {
            "provider": {
                "openai": {
                    "options": {"apiKey": "fixture-provider-key"},
                    "models": {
                        "custom-user-model": {
                            "name": "Custom Label",
                            "headers": {"x-api-key": "fixture-header-tok"},
                            "variants": {"ultra": {"headers": {"Authorization": "Bearer fixture-variant-tok"}}},
                            "vibe_remote": {"user_model": True, "extra_secret": "fixture-header-tok"},
                        }
                    },
                }
            }
        }
    else:
        config_doc = {
            "providers": {
                "openai": {
                    "settings": {"apiKey": "fixture-provider-key"},
                    "models": {
                        "custom-user-model": {
                            "modelID": "custom-user-model",
                            "name": "Custom Label",
                            "headers": {"x-api-key": "fixture-header-tok"},
                            "variants": [{"id": "ultra", "headers": {"x-api-key": "fixture-variant-tok"}}],
                            "vibe_remote": {"user_model": True, "extra_secret": "fixture-header-tok"},
                        }
                    },
                }
            }
        }
    config_path.write_text(json.dumps(config_doc))

    monkeypatch.setattr(api, "_OPENCODE_OPTIONS_CACHE", {})
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: object()))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(
        v2_compat,
        "to_app_config",
        lambda config: SimpleNamespace(
            opencode=SimpleNamespace(binary="opencode", port=4096, request_timeout_seconds=10)
        ),
    )
    monkeypatch.setattr(opencode_client_manager, "lease_opencode_server", lease_via(_FakeServerManager.get_instance))

    live = asyncio.run(api.opencode_options_async("/tmp/workspace"))
    cached = asyncio.run(api.opencode_options_async("/tmp/workspace"))

    assert live["ok"] is True
    assert cached["ok"] is True and cached.get("cached") is True
    for payload in (live, cached, api._OPENCODE_OPTIONS_CACHE["/tmp/workspace"]["data"]):
        serialized = json.dumps(payload)
        for secret in secrets:
            assert secret not in serialized

    assert live["data"]["agents"] == [
        {
            "name": "build",
            "display_name": "Build",
            "mode": "primary",
            "hidden": False,
            "description": "Default agent",
        }
    ]
    assert live["data"]["defaults"] == {
        "model": "openai/gpt-5",
        "small_model": "openai/gpt-5-mini",
        "default_agent": "build",
    }
    provider = live["data"]["models"]["providers"][0]
    assert set(provider) == {"id", "name", "models"}
    assert provider["models"]["gpt-5"] == {
        "id": "gpt-5",
        "name": "GPT-5",
        "variants": {"high": {}},
        "capabilities": {"reasoning": True},
    }
    assert provider["models"]["custom-user-model"]["name"] == "Custom Label"
    assert provider["models"]["custom-user-model"]["variants"] == {"ultra": {}}
    assert provider["models"]["custom-user-model"]["vibe_remote"] == {"user_model": True}
    assert [e["value"] for e in live["data"]["reasoning_options"]["openai/gpt-5"]] == ["__default__", "high"]
    assert [e["value"] for e in live["data"]["reasoning_options"]["openai/custom-user-model"]] == [
        "__default__",
        "ultra",
    ]


def test_opencode_provider_catalog_uses_native_models_for_provider_probes(
    monkeypatch, tmp_path
):
    class _FakeServer:
        async def get_providers(self):
            return {
                "all": [{"id": "openai", "name": "OpenAI"}],
                "connected": ["openai"],
            }

        async def get_provider_auth(self):
            return {}

        async def get_available_models(self, directory):
            raise AssertionError("provider probes must not use the projected catalog")

        async def get_native_available_models(self, directory):
            return {
                "providers": [{"id": "openai", "models": {"gpt-5": {}}}],
                "default": {"openai": "gpt-5"},
            }

        async def close_http_session(self, *, loop=None):
            pass

    async def _fake_get_server():
        return _FakeServer()

    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps(
            {
                "provider": {
                    "openai": {
                        "models": {
                            "gpt-5": {
                                "options": {"textVerbosity": "low"},
                                "variants": {"high": {"reasoningEffort": "high"}},
                            }
                        }
                    }
                }
            }
        )
    )

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(api, "_opencode_lease", ui_lease(_fake_get_server))

    result = asyncio.run(api.get_opencode_providers_async())

    entry = result["providers"][0]["model_entries"][0]
    assert result["providers"][0]["models"] == ["gpt-5"]
    assert entry["id"] == "gpt-5"
    assert entry["reasoning_efforts"] == ["high"]
    assert entry["user_managed"] is False


@pytest.mark.parametrize(
    ("available_models", "runtime_model"),
    [
        ({"gpt-5.3-chat-latest": {}, "gpt-5.4": {}}, None),
        ({"gpt-5.3-chat-latest": {}}, None),
        (
            {"gpt-5.3-chat-latest": {}, "gpt-5.4": {}, "gpt-5.4-runtime": {}},
            "openai/gpt-5.4-runtime",
        ),
    ],
)
def test_opencode_provider_catalog_ignores_native_default_models(
    monkeypatch,
    tmp_path,
    available_models,
    runtime_model,
):
    class _FakeServer:
        async def get_providers(self):
            return {
                "all": [{"id": "openai", "name": "OpenAI"}],
                "connected": ["openai"],
            }

        async def get_provider_auth(self):
            return {}

        async def get_available_models(self, directory):
            return {
                "providers": [
                    {
                        "id": "openai",
                        "models": available_models,
                    }
                ],
                "default": {"openai": "gpt-5.3-chat-latest"},
            }

        get_native_available_models = get_available_models

        async def close_http_session(self, *, loop=None):
            pass

        def get_default_agent_from_config(self):
            return "build"

        def get_agent_model_from_config(self, agent_name):
            raise AssertionError(f"Native model {runtime_model} must not be read")

    async def _fake_get_server():
        return _FakeServer()

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(api, "_opencode_lease", ui_lease(_fake_get_server))
    monkeypatch.setattr(
        api,
        "load_config",
        lambda: SimpleNamespace(
            agents=SimpleNamespace(
                opencode=SimpleNamespace(
                    default_provider="openai",
                )
            )
        ),
    )

    result = asyncio.run(api.get_opencode_providers_async())

    provider = next(provider for provider in result["providers"] if provider["id"] == "openai")
    assert "default_model" not in provider
    assert set(provider["models"]) == set(available_models)


def test_opencode_provider_catalog_marks_keyless_custom_provider_configured(
    monkeypatch, tmp_path
):
    class _FakeServer:
        async def get_providers(self):
            return {
                "all": [{"id": "openai", "name": "OpenAI"}],
                "connected": ["openai"],
            }

        async def get_provider_auth(self):
            return {}

        async def get_available_models(self, directory):
            return {
                "providers": [{"id": "openai", "models": {"gpt-5": {}}}],
                "default": {"openai": "gpt-5"},
            }

        get_native_available_models = get_available_models

        async def close_http_session(self, *, loop=None):
            pass

    async def _fake_get_server():
        return _FakeServer()

    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps(
            {
                "provider": {
                    "llama.cpp": {
                        "name": "llama.cpp",
                        "npm": "@ai-sdk/openai-compatible",
                        "options": {"baseURL": "http://127.0.0.1:8080/v1"},
                        "vibe_remote": {
                            "custom": True,
                            "adapter": "openai-compatible",
                        },
                        "models": {
                            "local-model": {
                                "name": "local-model",
                                "vibe_remote": {"user_model": True},
                            }
                        },
                    }
                }
            }
        )
    )

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(api, "_opencode_lease", ui_lease(_fake_get_server))

    result = asyncio.run(api.get_opencode_providers_async())

    provider = next(provider for provider in result["providers"] if provider["id"] == "llama.cpp")
    assert provider["configured"] is True
    assert provider["has_auth"] is False
    assert provider["custom"] is True


def test_opencode_provider_catalog_keeps_custom_provider_without_vibe_meta(
    monkeypatch, tmp_path
):
    class _FakeServer:
        async def get_providers(self):
            return {
                "all": [{"id": "openai", "name": "OpenAI"}],
                "connected": ["openai"],
            }

        async def get_provider_auth(self):
            return {}

        async def get_available_models(self, directory):
            return {
                "providers": [{"id": "openai", "models": {"gpt-5": {}}}],
                "default": {"openai": "gpt-5"},
            }

        get_native_available_models = get_available_models

        async def close_http_session(self, *, loop=None):
            pass

    async def _fake_get_server():
        return _FakeServer()

    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps(
            {
                "provider": {
                    "gptg": {
                        "name": "Gptg",
                        "npm": "@ai-sdk/openai-compatible",
                        "options": {
                            "baseURL": "https://relay.example/v1",
                            "apiKey": "sk-relay",
                        },
                        "models": {},
                    }
                }
            }
        )
    )

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(api, "_opencode_lease", ui_lease(_fake_get_server))

    result = asyncio.run(api.get_opencode_providers_async())

    provider = next(provider for provider in result["providers"] if provider["id"] == "gptg")
    assert provider["name"] == "Gptg"
    assert provider["configured"] is True
    assert provider["has_auth"] is True
    assert provider["custom"] is True
    assert provider["adapter"] == "openai-compatible"
    assert provider["api_key_masked"] == "••••••elay"


def test_normalize_scope_routing_prefers_canonical_claude_overrides() -> None:
    result = scope_settings.normalize_scope_routing(
        {
            "agent_backend": "claude",
            "model": "claude-opus-4-8",
            "reasoning_effort": "high",
            "claude_model": "claude-opus-4-8",
            "claude_reasoning_effort": "max",
        }
    )

    assert result["model"] == "claude-opus-4-8"
    assert result["reasoning_effort"] == "high"
    assert not LEGACY_ROUTING_ALIASES & set(result)


def test_normalize_scope_routing_prefers_canonical_over_round_trip_aliases() -> None:
    result = scope_settings.normalize_scope_routing(
        {
            "agent_name": "claude",
            "model": "claude-sonnet-4-6",
            "reasoning_effort": "high",
            "claude_model": "claude-opus-4-8",
            "claude_reasoning_effort": "max",
        }
    )

    assert result["model"] == "claude-sonnet-4-6"
    assert result["reasoning_effort"] == "high"
    assert not LEGACY_ROUTING_ALIASES & set(result)


def test_normalize_scope_routing_lifts_aliases_for_builtin_agent_name() -> None:
    result = scope_settings.normalize_scope_routing(
        {
            "agent_name": "claude",
            "claude_model": "claude-opus-4-8",
            "claude_reasoning_effort": "max",
        }
    )

    assert result["model"] == "claude-opus-4-8"
    assert result["reasoning_effort"] == "max"
    assert not LEGACY_ROUTING_ALIASES & set(result)


def test_normalize_scope_routing_preserves_explicit_canonical_clears() -> None:
    result = scope_settings.normalize_scope_routing(
        {
            "agent_name": "claude",
            "model": None,
            "reasoning_effort": None,
            "claude_model": "claude-opus-4-8",
            "claude_reasoning_effort": "max",
        }
    )

    assert result["model"] is None
    assert result["reasoning_effort"] is None
    assert not LEGACY_ROUTING_ALIASES & set(result)


@pytest.mark.parametrize(
    "routing",
    [
        # A deprecated backend key is not an Agent the alias could apply to.
        {"agent_backend": "claude", "claude_model": "claude-opus-4-8", "claude_reasoning_effort": "max"},
        # Inheriting the default Agent: no backend owns the alias.
        {"claude_model": "claude-opus-4-8", "claude_reasoning_effort": "max"},
        # Another backend's alias.
        {"agent_name": "codex", "claude_model": "claude-opus-4-8", "claude_reasoning_effort": "max"},
    ],
)
def test_normalize_scope_routing_drops_aliases_the_route_cannot_apply(routing: dict) -> None:
    result = scope_settings.normalize_scope_routing(routing)

    assert result["model"] is None
    assert result["reasoning_effort"] is None
    assert not LEGACY_ROUTING_ALIASES & set(result)


@pytest.mark.parametrize("surface", ["channel", "user", "thread", "im"])
@pytest.mark.parametrize("inherit_model", [False, True])
@pytest.mark.parametrize(
    ("efforts", "supports_reasoning", "requested", "expected"),
    [
        (["low", "medium", "none", "自定义"], True, "none", "none"),
        (["low", "medium", "none", "自定义"], True, "medium", "medium"),
        (["low", "medium", "none", "自定义"], True, "自定义", "自定义"),
        (["low", "medium", "none"], True, None, None),
        (["low", "medium"], True, "none", None),
        ([], True, "none", None),
        (["none"], False, "none", None),
    ],
)
def test_routing_save_roundtrips_exact_hub_model_effort(
    monkeypatch, surface, inherit_model, efforts, supports_reasoning, requested, expected,
):
    config = V2Config.default()
    config.model_hub.agents["claude"].mode = "hub"
    config.model_hub.agents["claude"].models = [
        ModelHubBackendModelConfig(
            id="中文模型", reasoning_efforts=efforts, supports_reasoning=supports_reasoning,
        ),
        ModelHubBackendModelConfig(id="other-model", reasoning_efforts=["none"]),
    ]
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: config))
    monkeypatch.setattr(backend_model_catalog, "catalog_reasoning_efforts_for_model", lambda *_args: ["low", "medium"])
    SettingsStore.reset_instance()
    agent_store = VibeAgentStore()
    try:
        agent_store.create(name="routing-claude", backend="claude", model="中文模型")
        route = {
            "agent_name": "routing-claude",
            "model": None if inherit_model else "中文模型",
            "reasoning_effort": requested,
        }
        if surface == "channel":
            api.save_settings({"platform": "telegram", "channels": {"-1001": {"routing": route}}})
        elif surface == "im":
            # The IM routing form saves through the same write as the Web pages.
            from types import SimpleNamespace
            from unittest.mock import AsyncMock, patch

            from core.handlers.settings_handler import SettingsHandler
            from modules.settings_manager import SettingsManager

            api.save_settings({"platform": "telegram", "channels": {"-1001": {"enabled": True}}})
            agent = agent_store.get("routing-claude")
            handler = SettingsHandler(SimpleNamespace(
                config=SimpleNamespace(platform="telegram", language="en"),
                im_client=SimpleNamespace(send_message=AsyncMock()),
                settings_manager=SettingsManager(platform="telegram"),
                vibe_agent_store=agent_store,
                _get_settings_key=lambda _context: "-1001",
                _get_lang=lambda: "en",
            ))
            with patch.object(handler, "_routing_update_needs_new_session_hint", return_value=False):
                asyncio.run(handler.handle_routing_update(
                    user_id="42", channel_id="-1001", agent_id=agent.id, model=route["model"],
                    reasoning_effort=requested, platform="telegram",
                ))
            assert handler.controller.im_client.send_message.await_args.args[1].startswith("✅")
        elif surface == "user":
            api.save_users({"platform": "telegram", "users": {"U123": {"routing": route}}})
        else:
            api.save_thread_settings({
                "platform": "telegram", "channel_id": "-1001", "thread_id": "42",
                "settings": {"routing": route},
            })
        # Read through a new store: successful API responses alone are not
        # evidence that the requested value survived persistence.
        SettingsStore.reset_instance()
        if surface == "user":
            saved = api.get_users("telegram")["users"]["U123"]["routing"]
        else:
            settings = api.get_settings("telegram")
            saved = (
                settings["channels"]["-1001"]["routing"]
                if surface in {"channel", "im"}
                else settings["threads"]["-1001"]["42"]["routing"]
            )
        assert saved["reasoning_effort"] == expected
        assert saved["model"] == route["model"]
        assert saved["agent_name"] == "routing-claude"
    finally:
        SettingsStore.reset_instance()
        agent_store.close()


@pytest.mark.parametrize("mode", ["direct", "disabled", "hub-missing-model", "hub-empty-catalog"])
@pytest.mark.parametrize("efforts", [None, ["low", "medium"], ["low", "medium", "none", "自定义"]])
@pytest.mark.parametrize("requested", [None, "none", "medium", "自定义"])
def test_routing_normalization_retains_native_fallback_without_cross_model_leaks(
    monkeypatch, mode, efforts, requested,
):
    config = V2Config.default()
    agent_catalog = config.model_hub.agents["claude"]
    agent_catalog.mode = "direct" if mode == "direct" else "hub"
    agent_catalog.models = (
        [] if mode == "hub-empty-catalog" else [
            ModelHubBackendModelConfig(id="other-model", reasoning_efforts=["none", "自定义"]),
        ]
    )
    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "0" if mode == "disabled" else "1")
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: config))
    monkeypatch.setattr(backend_model_catalog, "catalog_reasoning_efforts_for_model", lambda *_args: efforts)
    result = scope_settings.normalize_scope_routing({
        "agent_name": "claude", "model": "native-model", "reasoning_effort": requested,
    })
    allowed = (
        efforts if mode in {"direct", "disabled"} and efforts is not None
        else ["low", "medium", "high"]
    )
    expected = requested if requested in allowed else None
    assert result["reasoning_effort"] == expected
    assert result["model"] == "native-model"


def test_sync_start_oauth_web_keeps_background_tasks_on_persistent_loop(monkeypatch):
    from core.agent_auth_service import WebAuthFlow

    async def _start_web_setup(backend, *, force_reset=True, provider_id=None):
        async def _mark_completed():
            await asyncio.sleep(0.01)
            flow.state = "success"

        task = asyncio.create_task(_mark_completed())
        flow.waiter_task = task
        return flow

    flow = WebAuthFlow(
        flow_id="flow-sync",
        backend="codex",
        state="awaiting_code",
        url="https://auth.openai.com/codex/device",
        device_code="ABCD-EFGH",
        awaiting_code=False,
        provider=None,
        error=None,
        waiter_task=None,
    )
    service = SimpleNamespace(start_web_setup=AsyncMock(side_effect=_start_web_setup))
    monkeypatch.setattr(api, "_oauth_service", service)
    monkeypatch.setattr(api, "_oauth_loop", None)
    monkeypatch.setattr(api, "_oauth_loop_thread", None)

    result = api.start_oauth_web("codex")

    assert result["ok"] is True
    assert result["flow_id"] == "flow-sync"
    assert flow.waiter_task is not None
    deadline = time.time() + 1
    while flow.state != "success" and time.time() < deadline:
        time.sleep(0.01)
    assert flow.state == "success"
    assert flow.waiter_task.done()


def test_start_oauth_web_blocks_recovery_before_service_mutation(monkeypatch):
    fake_config = SimpleNamespace(load_warnings=("recovery required",), language="zh")
    service_calls = []
    monkeypatch.setattr(api, "load_config", lambda: fake_config)
    monkeypatch.setattr(api, "_get_oauth_service", lambda: service_calls.append(True))

    result = asyncio.run(api.start_oauth_web_async("codex"))

    assert result["ok"] is False
    assert result["error"] == "config_recovery"
    assert "配置加载时发生了恢复" in result["message"]
    assert service_calls == []


@pytest.mark.parametrize(
    "language,detail",
    [
        ("zh", "Codex 已有一个登录正在进行中，请先在发起它的地方完成或取消。"),
        ("en", "A Codex sign-in is already in progress. Finish or cancel it where it was started."),
    ],
)
def test_start_oauth_web_localizes_native_login_conflict(monkeypatch, language, detail):
    from core.agent_auth_service import BackendLoginInProgressError

    service = SimpleNamespace(
        start_web_setup=AsyncMock(
            side_effect=BackendLoginInProgressError("openai", "codex")
        )
    )
    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(language=language))
    monkeypatch.setattr(api, "_get_oauth_service", lambda: service)

    result = asyncio.run(api.start_oauth_web_async("codex"))

    assert result == {
        "ok": False,
        "error": "native_login_in_progress",
        "detail": detail,
    }


def test_submit_oauth_web_code_rechecks_recovery_before_service_mutation(monkeypatch):
    fake_config = SimpleNamespace(load_warnings=("recovery required",), language="zh")
    service_calls = []
    monkeypatch.setattr(api, "load_config", lambda: fake_config)
    monkeypatch.setattr(api, "_get_oauth_service", lambda: service_calls.append(True))

    result = asyncio.run(api.submit_oauth_web_code_async("flow-1", "code-1"))

    assert result["ok"] is False
    assert result["error"] == "config_recovery"
    assert "配置加载时发生了恢复" in result["message"]
    assert service_calls == []


def test_remove_backend_auth_blocks_recovery_before_service_mutation(monkeypatch):
    fake_config = SimpleNamespace(load_warnings=("recovery required",), language="zh")
    service_calls = []
    monkeypatch.setattr(api, "load_config", lambda: fake_config)
    monkeypatch.setattr(api, "_get_oauth_service", lambda: service_calls.append(True))

    result = asyncio.run(api.remove_backend_auth_async("codex"))

    assert result["ok"] is False
    assert result["error"] == "config_recovery"
    assert "配置加载时发生了恢复" in result["message"]
    assert service_calls == []


def test_remove_claude_oauth_credentials_blocks_recovery_before_service_mutation(monkeypatch):
    fake_config = SimpleNamespace(load_warnings=("recovery required",), language="zh")
    service_calls = []
    monkeypatch.setattr(api, "load_config", lambda: fake_config)
    monkeypatch.setattr(api, "_get_oauth_service", lambda: service_calls.append(True))

    result = asyncio.run(api.remove_claude_oauth_credentials_async())

    assert result["ok"] is False
    assert result["error"] == "config_recovery"
    assert "配置加载时发生了恢复" in result["message"]
    assert service_calls == []


def test_detect_cli_prefers_claude_local(monkeypatch, tmp_path):
    claude_path = tmp_path / ".claude" / "local" / "claude"
    claude_path.parent.mkdir(parents=True, exist_ok=True)
    claude_path.write_text("#!/bin/sh\n")
    claude_path.chmod(0o755)

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    result = api.detect_cli("claude")
    assert result["found"] is True
    assert result["path"] == str(claude_path)


def test_detect_cli_finds_opencode_installed_outside_path(monkeypatch, tmp_path):
    opencode_path = tmp_path / ".opencode" / "bin" / "opencode"
    opencode_path.parent.mkdir(parents=True, exist_ok=True)
    opencode_path.write_text("#!/bin/sh\n")
    opencode_path.chmod(0o755)

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.shutil, "which", lambda binary: None)

    result = api.detect_cli("opencode")

    assert result["found"] is True
    assert result["path"] == str(opencode_path)


def test_detect_cli_supports_explicit_path(monkeypatch, tmp_path):
    binary_path = tmp_path / "bin" / "custom-opencode"
    binary_path.parent.mkdir(parents=True, exist_ok=True)
    binary_path.write_text("#!/bin/sh\n")
    binary_path.chmod(0o755)

    monkeypatch.setattr(api.shutil, "which", lambda binary: None)

    result = api.detect_cli(str(binary_path))

    assert result["found"] is True
    assert result["path"] == str(binary_path)


def test_resolve_cli_path_stops_before_npm_after_common_path_match(monkeypatch, tmp_path):
    codex_path = tmp_path / ".local" / "bin" / "codex"
    codex_path.parent.mkdir(parents=True)
    codex_path.write_text("#!/bin/sh\n")
    codex_path.chmod(0o755)

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.shutil, "which", lambda _binary: None)
    monkeypatch.setattr(
        api,
        "_npm_global_binary_candidates",
        lambda _binary: pytest.fail("npm discovery must not run after a direct match"),
    )

    assert api.resolve_cli_path("codex") == str(codex_path)


def test_resolve_cli_path_fast_probe_never_queries_npm(monkeypatch, tmp_path):
    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.shutil, "which", lambda _binary: None)
    monkeypatch.setattr(
        api,
        "_npm_global_binary_candidates",
        lambda _binary: pytest.fail("fast presence probes must not query npm"),
    )

    assert api.resolve_cli_path("missing-cli", include_npm_global=False) is None


@pytest.fixture
def only_tmp_binaries(monkeypatch, tmp_path):
    """Make CLI discovery hermetic: only executables under ``tmp_path`` count as
    installed, so the runner's real ``/usr/local/bin/{npm,codex}`` (or a dev box's
    homebrew/nvm binaries) can't leak into detection. ``cli_paths``
    scans hardcoded common bin dirs (``/usr/local/bin``, ``/opt/homebrew/bin``)
    that these tests cannot otherwise neutralize; without this they pass locally
    but fail on a CI runner that has a real npm installed."""
    real_is_exec = cli_paths._is_executable_file

    def is_fixture_executable(path):
        return str(path).startswith(str(tmp_path)) and real_is_exec(path)

    monkeypatch.setattr(api, "_is_executable_file", is_fixture_executable)
    monkeypatch.setattr(cli_paths, "_is_executable_file", is_fixture_executable)


def test_detect_cli_finds_npm_in_nvm(monkeypatch, tmp_path, only_tmp_binaries):
    npm_path = tmp_path / ".nvm" / "versions" / "node" / "v22.18.0" / "bin" / "npm"
    npm_path.parent.mkdir(parents=True, exist_ok=True)
    npm_path.write_text("#!/bin/sh\n")
    npm_path.chmod(0o755)

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.shutil, "which", lambda binary: None)

    result = api.detect_cli("npm")

    assert result["found"] is True
    assert result["path"] == str(npm_path)


def test_detect_cli_skips_non_version_entries_in_nvm(monkeypatch, tmp_path, only_tmp_binaries):
    # Real-world nvm dir on macOS can contain a .DS_Store file (Finder/iCloud)
    # and a "system" alias dir, alongside real vX.Y.Z version directories.
    # Mixed-type sort keys used to crash with TypeError; this regression test
    # locks in that we filter and sort robustly.
    nvm_node = tmp_path / ".nvm" / "versions" / "node"
    nvm_node.mkdir(parents=True, exist_ok=True)
    (nvm_node / ".DS_Store").write_bytes(b"\x00\x01")
    (nvm_node / "system").mkdir()
    (nvm_node / "v18.20.0" / "bin").mkdir(parents=True)
    older_npm = nvm_node / "v18.20.0" / "bin" / "npm"
    older_npm.write_text("#!/bin/sh\n")
    older_npm.chmod(0o755)
    newer_npm = nvm_node / "v22.18.0" / "bin" / "npm"
    newer_npm.parent.mkdir(parents=True)
    newer_npm.write_text("#!/bin/sh\n")
    newer_npm.chmod(0o755)

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.shutil, "which", lambda binary: None)

    result = api.detect_cli("npm")

    assert result["found"] is True
    # Newer version must win over older one after filtering out junk entries.
    assert result["path"] == str(newer_npm)


def test_detect_cli_prefers_released_over_prerelease_in_nvm(monkeypatch, tmp_path, only_tmp_binaries):
    # When both a released and a pre-release of the same major.minor.patch exist,
    # the released version must win. Locks in the released > prerelease ranking
    # in _nvm_version_sort_key (released maps to is_released=True).
    nvm_node = tmp_path / ".nvm" / "versions" / "node"
    nvm_node.mkdir(parents=True, exist_ok=True)
    rc_npm = nvm_node / "v22.0.0-rc.1" / "bin" / "npm"
    rc_npm.parent.mkdir(parents=True)
    rc_npm.write_text("#!/bin/sh\n")
    rc_npm.chmod(0o755)
    released_npm = nvm_node / "v22.0.0" / "bin" / "npm"
    released_npm.parent.mkdir(parents=True)
    released_npm.write_text("#!/bin/sh\n")
    released_npm.chmod(0o755)

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.shutil, "which", lambda binary: None)

    result = api.detect_cli("npm")

    assert result["found"] is True
    assert result["path"] == str(released_npm)


def test_detect_cli_sorts_prerelease_numerically_in_nvm(monkeypatch, tmp_path, only_tmp_binaries):
    # "-rc.10" > "-rc.2" numerically, but lexicographic string comparison
    # would put "-rc.10" before "-rc.2" (because "1" < "2"). Locks in that
    # suffix tokens are split and the numeric segment compares as int.
    nvm_node = tmp_path / ".nvm" / "versions" / "node"
    nvm_node.mkdir(parents=True, exist_ok=True)
    rc2 = nvm_node / "v22.0.0-rc.2" / "bin" / "npm"
    rc2.parent.mkdir(parents=True)
    rc2.write_text("#!/bin/sh\n")
    rc2.chmod(0o755)
    rc10 = nvm_node / "v22.0.0-rc.10" / "bin" / "npm"
    rc10.parent.mkdir(parents=True)
    rc10.write_text("#!/bin/sh\n")
    rc10.chmod(0o755)

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.shutil, "which", lambda binary: None)

    result = api.detect_cli("npm")

    assert result["found"] is True
    # rc.10 must beat rc.2 even though "10" < "2" lexicographically.
    assert result["path"] == str(rc10)


def test_detect_cli_finds_codex_in_npm_global_prefix(monkeypatch, tmp_path, only_tmp_binaries):
    npm_path = tmp_path / "tools" / "npm"
    npm_path.parent.mkdir(parents=True, exist_ok=True)
    npm_path.write_text("#!/bin/sh\n")
    npm_path.chmod(0o755)

    codex_path = tmp_path / ".npm-global" / "bin" / "codex"
    codex_path.parent.mkdir(parents=True, exist_ok=True)
    codex_path.write_text("#!/bin/sh\n")
    codex_path.chmod(0o755)

    class CompletedProcess:
        returncode = 0
        stdout = f"{tmp_path / '.npm-global'}\n"
        stderr = ""

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.shutil, "which", lambda binary: str(npm_path) if binary == "npm" else None)
    monkeypatch.setattr(api.subprocess, "run", lambda *args, **kwargs: CompletedProcess())

    result = api.detect_cli("codex")

    assert result["found"] is True
    assert result["path"] == str(codex_path)


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_agent_blocks_private_desktop_codex_self_update(monkeypatch, tmp_path):
    runtime_root = tmp_path / "runtime" / "3.1.0" / ("a" * 16)
    codex_path = runtime_root / "tools" / "bin" / "codex"
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ROOT", str(runtime_root))
    monkeypatch.setattr(api, "resolve_cli_path", lambda _binary: str(codex_path))
    monkeypatch.setattr(
        api.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("desktop-managed Codex must not self-update"),
    )

    result = api.install_agent("codex")

    assert result == {
        "ok": False,
        "code": "desktop_managed_backend",
        "message": (
            "This Codex backend belongs to an older Avibe desktop Runtime and cannot be updated in place. "
            "Reopen the current desktop app to install it privately."
        ),
        "output": None,
        "path": str(codex_path),
    }


def test_backend_runtime_skips_latest_probe_for_private_desktop_codex(monkeypatch, tmp_path):
    runtime_root = tmp_path / "runtime" / "3.1.0" / ("a" * 16)
    codex_path = runtime_root / "tools" / "bin" / "codex"
    config = SimpleNamespace(
        agents=SimpleNamespace(
            codex=SimpleNamespace(enabled=True, cli_path=str(codex_path))
        )
    )
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ROOT", str(runtime_root))
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: config))
    monkeypatch.setattr(api, "resolve_cli_path", lambda _binary: str(codex_path))
    monkeypatch.setattr(api, "detect_cli_async", AsyncMock(return_value=api.CliHealth(True, str(codex_path), "ok", "1.2.3").payload()))
    monkeypatch.setattr(
        api,
        "_cached_latest",
        lambda _name: pytest.fail("desktop-managed Codex must not query npm for updates"),
    )
    monkeypatch.setattr(api, "_codex_process_status", lambda _path: "stopped")

    result = api.get_backend_runtime("codex")

    assert result["current_version"] == "1.2.3"
    assert result["latest_version"] is None
    assert result["has_update"] is False
    assert result["managed_by"] == "desktop"


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_agent_upgrades_exact_configured_external_path(monkeypatch, tmp_path):
    external = tmp_path / "custom" / "claude"
    external.parent.mkdir()
    external.write_text("#!/bin/sh\n", encoding="utf-8")
    external.chmod(0o755)
    config = SimpleNamespace(
        agents=SimpleNamespace(claude=SimpleNamespace(cli_path=str(external)))
    )
    resolved: list[str] = []
    commands: list[list[str]] = []

    def fake_resolve(value):
        resolved.append(value)
        return str(external) if value == str(external) else None

    def fake_run(command, **_kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "updated", "")

    monkeypatch.setattr(api, "load_config", lambda: config)
    monkeypatch.setattr(api, "resolve_cli_path", fake_resolve)
    monkeypatch.setattr(api, "desktop_backend_toolchain", lambda: object())
    monkeypatch.setattr(api, "is_desktop_backend_path", lambda _path: False)
    monkeypatch.setattr(api.subprocess, "run", fake_run)
    monkeypatch.setattr(api.subprocess, "Popen", _PopenFromRun)
    monkeypatch.setattr(api, "_persist_agent_cli_path", lambda *_args, **_kwargs: str(external))
    monkeypatch.setattr(
        api,
        "install_desktop_backend",
        lambda *_args, **_kwargs: pytest.fail("valid external CLI must win"),
    )

    result = api.install_agent("claude")

    assert result["ok"] is True
    assert result["path"] == str(external)
    assert commands == [[str(external), "update"]]
    assert resolved == [str(external)]  # post-upgrade uses the bound path, not rediscovery


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_agent_uses_private_desktop_installer_when_external_is_missing(monkeypatch, tmp_path):
    installed = tmp_path / "backends" / "codex" / "releases" / "new" / "codex"
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")

    config = api.V2Config.default()
    config.agents.codex.cli_path = "codex"
    config.save()
    read_back: list[tuple[str, str]] = []

    def fake_install(name, *, activate):
        assert name == "codex"
        assert activate(str(installed)) is None
        return SimpleNamespace(path=str(installed), version="1.2.3", output="installed")

    monkeypatch.setattr(api, "resolve_cli_path", lambda value: None)
    monkeypatch.setattr(api, "desktop_backend_toolchain", lambda: object())
    monkeypatch.setattr(api, "install_desktop_backend", fake_install)
    def verified(binary, backend):
        read_back.append((binary, backend))
        return api.CliHealth(True, binary, "ok", "1.2.3").payload()
    monkeypatch.setattr(api, "detect_cli", verified)
    monkeypatch.setattr(
        api.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("system installer must not run"),
    )

    result = api.install_agent("codex")

    assert result["ok"] is True
    assert result["managed_by"] == "desktop"
    assert result["path"] == str(installed)
    assert result["message"] == "Codex installed successfully."
    assert api.V2Config.load().agents.codex.cli_path == str(installed)
    assert read_back == [(str(installed), "codex")]


def test_desktop_backend_install_localizes_structured_failure(monkeypatch):
    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(language="zh"))

    def fail_install(*_args, **_kwargs):
        raise api.DesktopBackendError(
            "Desktop backend install failed (exit code 1)",
            code="npm_install_failed",
            output="npm failed",
        )

    monkeypatch.setattr(api, "install_desktop_backend", fail_install)

    result = api._run_desktop_backend_install("claude", lambda output: output)

    assert result == {
        "ok": False,
        "code": "npm_install_failed",
        "message": "无法安装 Claude Code。",
        "hint": None,
        "hint_params": {},
        "output": "npm failed",
    }


@pytest.mark.parametrize("backend", ["claude", "codex", "opencode"])
def test_desktop_runtime_does_not_fall_back_to_global_installer(monkeypatch, backend):
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(language="en"))
    monkeypatch.setattr(api, "resolve_cli_path", lambda _value: None)
    monkeypatch.setattr(
        api,
        "install_desktop_backend",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            api.DesktopBackendError(
                "private toolchain unavailable",
                code="desktop_toolchain_unavailable",
            )
        ),
    )
    monkeypatch.setattr(
        api.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("desktop Runtime must not run a global installer"),
    )

    result = api.install_agent(backend)

    assert result["ok"] is False
    assert result["code"] == "desktop_toolchain_unavailable"
    assert result["message"] == "The desktop backend installer is unavailable."


@pytest.mark.parametrize("backend", ["claude", "codex", "opencode"])
@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_agent_updates_existing_private_backend(monkeypatch, tmp_path, backend):
    existing = tmp_path / "backends" / backend / "releases" / "old" / backend
    config = SimpleNamespace(
        agents=SimpleNamespace(**{backend: SimpleNamespace(cli_path=str(existing))})
    )
    calls: list[str] = []

    monkeypatch.setattr(api, "load_config", lambda: config)
    monkeypatch.setattr(api, "resolve_cli_path", lambda value: str(existing))
    monkeypatch.setattr(api, "is_desktop_backend_path", lambda path: path == str(existing))
    monkeypatch.setattr(
        api,
        "_run_desktop_backend_install",
        lambda name, _truncate: calls.append(name) or {"ok": True, "path": "managed"},
    )

    result = api.install_agent(backend)

    assert result["ok"] is True
    assert calls == [backend]


@pytest.mark.parametrize("backend", ["claude", "codex", "opencode"])
@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_agent_never_upgrades_an_external_cli_for_a_missing_private_backend(
    monkeypatch, tmp_path, backend
):
    """A deleted private backend must not hand the upgrade to the user's own CLI.

    The configured path still names the backend this Runtime installed; only the
    executable is gone. ``resolve_cli_path`` then falls back to the bare name on
    PATH and finds whatever the user has installed themselves. Deciding
    ownership from that result alone ran ``claude update`` / the Codex npm
    upgrade / ``opencode upgrade`` against a binary this Runtime does not own --
    the one thing an app-private backend promises never to touch -- and the
    fail-closed guard further down was never reached, because something had
    resolved.
    """

    missing = tmp_path / "backends" / backend / "releases" / "old" / backend
    external = tmp_path / "usr" / "local" / "bin" / backend
    config = SimpleNamespace(
        agents=SimpleNamespace(**{backend: SimpleNamespace(cli_path=str(missing))})
    )
    managed: list[str] = []

    def never_runs(*args, **kwargs):
        raise AssertionError(f"the user's own {backend} was invoked: {args} {kwargs}")

    monkeypatch.setattr(api, "load_config", lambda: config)
    # Exactly what discovery does once the configured executable is gone.
    monkeypatch.setattr(api, "resolve_cli_path", lambda _value: str(external))
    monkeypatch.setattr(api, "is_desktop_backend_path", lambda path: path == str(missing))
    monkeypatch.setattr(api, "is_private_desktop_runtime_path", lambda _path: False)
    monkeypatch.setattr(api, "_run_install_command", never_runs)
    monkeypatch.setattr(api.subprocess, "run", never_runs)
    monkeypatch.setattr(api.subprocess, "Popen", never_runs)
    monkeypatch.setattr(
        api,
        "_run_desktop_backend_install",
        lambda name, _truncate: managed.append(name) or {"ok": True, "path": "managed"},
    )

    result = api.install_agent(backend)

    assert result["ok"] is True
    assert managed == [backend], "the missing private backend was not reinstalled privately"


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_agent_blocks_a_missing_private_runtime_codex_without_reaching_the_external_one(
    monkeypatch, tmp_path
):
    """Same hole, one branch over: the older Runtime's Codex tree.

    Nothing installs it back here -- that Runtime is gone -- so the honest answer
    names the path it refused, not the external binary discovery substituted.
    """

    runtime_root = tmp_path / "runtime" / "3.1.0" / ("a" * 16)
    missing = runtime_root / "tools" / "bin" / "codex"
    external = tmp_path / "usr" / "local" / "bin" / "codex"
    config = SimpleNamespace(agents=SimpleNamespace(codex=SimpleNamespace(cli_path=str(missing))))

    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ROOT", str(runtime_root))
    monkeypatch.setattr(api, "load_config", lambda: config)
    monkeypatch.setattr(api, "resolve_cli_path", lambda _value: str(external))
    monkeypatch.setattr(api, "is_desktop_backend_path", lambda _path: False)
    monkeypatch.setattr(api, "desktop_backend_toolchain", lambda: None)
    monkeypatch.setattr(
        api.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("a desktop-managed Codex must not self-update"),
    )

    result = api.install_agent("codex")

    assert result["ok"] is False
    assert result["code"] == "desktop_managed_backend"
    assert result["path"] == str(missing)


@pytest.mark.parametrize("backend", ["claude", "codex", "opencode"])
def test_backend_runtime_checks_updates_for_private_backend(monkeypatch, tmp_path, backend):
    managed = tmp_path / "backends" / backend / "releases" / "one" / backend
    config = SimpleNamespace(
        agents=SimpleNamespace(
            **{backend: SimpleNamespace(enabled=True, cli_path=str(managed))}
        )
    )
    monkeypatch.setattr(api.V2Config, "load", staticmethod(lambda: config))
    monkeypatch.setattr(api, "resolve_cli_path", lambda _value: str(managed))
    monkeypatch.setattr(api, "is_desktop_backend_path", lambda path: path == str(managed))
    monkeypatch.setattr(api, "is_private_desktop_runtime_path", lambda _path: False)
    monkeypatch.setattr(api, "detect_cli_async", AsyncMock(return_value=api.CliHealth(True, str(managed), "ok", "1.0.0").payload()))
    monkeypatch.setattr(api, "_cached_latest", lambda _name: "1.1.0")
    monkeypatch.setattr(api, "_opencode_process_status", lambda: "stopped")
    monkeypatch.setattr(api, "_codex_process_status", lambda _path: "stopped")

    result = api.get_backend_runtime(backend)

    assert result["managed_by"] == "desktop"
    assert result["latest_version"] == "1.1.0"
    assert result["has_update"] is True


def test_resolve_cli_paths_queries_npm_prefix_once_for_a_backend_batch(
    monkeypatch,
    tmp_path,
    only_tmp_binaries,
):
    npm_path = tmp_path / "tools" / "npm"
    npm_path.parent.mkdir(parents=True, exist_ok=True)
    npm_path.write_text("#!/bin/sh\n")
    npm_path.chmod(0o755)
    inactive_npm = (
        tmp_path
        / ".nvm"
        / "versions"
        / "node"
        / "v18.20.0"
        / "bin"
        / "npm"
    )
    inactive_npm.parent.mkdir(parents=True, exist_ok=True)
    inactive_npm.write_text("#!/bin/sh\n")
    inactive_npm.chmod(0o755)

    prefix_path = tmp_path / ".npm-global"
    expected = {}
    for binary in ("claude", "codex", "opencode"):
        path = prefix_path / "bin" / binary
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
        expected[binary] = str(path)

    calls = []

    class CompletedProcess:
        returncode = 0
        stdout = f"{prefix_path}\n"
        stderr = ""

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return CompletedProcess()

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        api.shutil,
        "which",
        lambda binary: str(npm_path) if binary == "npm" else None,
    )
    monkeypatch.setattr(api.subprocess, "run", fake_run)

    assert api.resolve_cli_paths(list(expected)) == expected
    assert calls == [[str(npm_path), "config", "get", "prefix"]]


def test_resolve_cli_paths_finds_backend_in_inactive_nvm_version_without_npm_query(
    monkeypatch,
    tmp_path,
    only_tmp_binaries,
):
    active_npm = (
        tmp_path
        / ".nvm"
        / "versions"
        / "node"
        / "v22.18.0"
        / "bin"
        / "npm"
    )
    active_npm.parent.mkdir(parents=True, exist_ok=True)
    active_npm.write_text("#!/bin/sh\n")
    active_npm.chmod(0o755)
    inactive_codex = (
        tmp_path
        / ".nvm"
        / "versions"
        / "node"
        / "v18.20.0"
        / "bin"
        / "codex"
    )
    inactive_codex.parent.mkdir(parents=True, exist_ok=True)
    inactive_codex.write_text("#!/bin/sh\n")
    inactive_codex.chmod(0o755)

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(
        api.shutil,
        "which",
        lambda binary: str(active_npm) if binary == "npm" else None,
    )
    monkeypatch.setattr(
        api.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail(
            "an NVM bin match must not require npm prefix discovery"
        ),
    )

    assert api.resolve_cli_paths(["codex"]) == {"codex": str(inactive_codex)}


def test_resolve_cli_paths_preserves_completed_paths_when_other_probes_fail(
    monkeypatch,
):
    def resolve(binary, *, include_npm_global):
        assert include_npm_global is False
        if binary == "codex":
            raise OSError("NVM inventory changed during discovery")
        return f"/resolved/{binary}" if binary == "claude" else None

    def fail_prefix_probe():
        raise OSError("npm disappeared")

    monkeypatch.setattr(api, "resolve_cli_path", resolve)
    monkeypatch.setattr(api, "_npm_global_prefixes", fail_prefix_probe)

    assert api.resolve_cli_paths(["claude", "codex", "opencode"]) == {
        "claude": "/resolved/claude",
        "codex": None,
        "opencode": None,
    }


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_agent_returns_resolved_path(monkeypatch):
    class CompletedProcess:
        returncode = 0
        stdout = "installed"
        stderr = ""

    monkeypatch.setattr(
        api.shutil,
        "which",
        lambda binary: f"/usr/bin/{binary}" if binary in {"curl", "bash"} else None,
    )
    monkeypatch.setattr(api.subprocess, "run", lambda *args, **kwargs: CompletedProcess())
    monkeypatch.setattr(api.subprocess, "Popen", _PopenFromRun)
    monkeypatch.setattr(api, "resolve_cli_path", lambda binary: "/Users/test/.opencode/bin/opencode")

    result = api.install_agent("opencode")

    assert result["ok"] is True
    assert result["path"] == "/Users/test/.opencode/bin/opencode"


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_agent_refuses_a_second_concurrent_install_of_one_backend(monkeypatch):
    # Settings installs in the UI process and auto-update in the controller;
    # both reach the CLI only through ``install_agent``.
    started = threading.Event()
    release = threading.Event()
    commands: list[list[str]] = []

    def fake_run(command, **_kwargs):
        commands.append(command)
        started.set()
        assert release.wait(5)
        return subprocess.CompletedProcess(command, 0, "installed", "")

    monkeypatch.setattr(
        api.shutil,
        "which",
        lambda binary: f"/usr/bin/{binary}" if binary in {"curl", "bash"} else None,
    )
    monkeypatch.setattr(api.subprocess, "run", fake_run)
    monkeypatch.setattr(api.subprocess, "Popen", _PopenFromRun)
    monkeypatch.setattr(api, "resolve_cli_path", lambda binary: "/Users/test/.opencode/bin/opencode")

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(api.install_agent, "opencode")
        assert started.wait(5)
        ran_before = len(commands)
        second = api.install_agent("opencode")
        ran_after = len(commands)
        release.set()
        assert first.result(timeout=5)["ok"] is True

    assert second["ok"] is False
    assert second["code"] == "install_locked"
    assert ran_after == ran_before
    # The finished install leaves the backend installable again.
    assert api.install_agent("opencode")["ok"] is True


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_codex_fresh_install_uses_resolved_npm(monkeypatch, tmp_path):
    # Fresh-install path: codex is not yet on disk, but npm is resolvable.
    # install_agent must shell out to `npm install -g @openai/codex` and
    # use a user-owned npm prefix so backend lifecycle installs do not write
    # into system-owned global node directories.
    calls = []

    class CompletedProcess:
        returncode = 0
        stdout = "installed"
        stderr = ""

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("env", {})))
        return CompletedProcess()

    # Discovery is consulted before installation only. The command declares
    # its user-prefix target; an unrelated Node prefix cannot certify it.
    codex_resolve = iter([None, None])

    def fake_resolve(binary):
        if binary == "npm":
            return "/Users/test/.nvm/versions/node/v22.18.0/bin/npm"
        if binary == "codex":
            return next(codex_resolve)
        return None

    monkeypatch.setattr(api.subprocess, "run", fake_run)
    monkeypatch.setattr(api.subprocess, "Popen", _PopenFromRun)
    monkeypatch.setattr(api, "resolve_cli_path", fake_resolve)
    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.install_agent("codex")

    assert result["ok"] is True
    assert len(calls) == 1
    assert calls[0][0] == ["/Users/test/.nvm/versions/node/v22.18.0/bin/npm", "install", "-g", "@openai/codex"]
    assert calls[0][1]["NPM_CONFIG_PREFIX"] == str(api.Path.home() / ".local")
    assert calls[0][1]["PATH"].split(api.os.pathsep)[0] == str(api.Path.home() / ".local" / "bin")
    assert result["path"] == str(tmp_path / ".local" / "bin" / "codex")


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_codex_npm_install_runs_npm_upgrade(monkeypatch, tmp_path):
    # Npm-owned Codex installs should upgrade through npm, not through a
    # different installer and not by blindly invoking the CLI self-updater. The
    # upgrade must stay in the npm prefix that owns the existing package.
    calls = []
    npm_path = tmp_path / ".nvm" / "versions" / "node" / "v22.18.0" / "bin" / "npm"
    npm_path.parent.mkdir(parents=True)
    npm_path.write_text("#!/bin/sh\n")
    npm_path.chmod(0o755)
    codex_path = npm_path.parent.parent / "lib" / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    codex_path.parent.mkdir(parents=True)
    codex_path.write_text("#!/usr/bin/env node\n")
    codex_path.chmod(0o755)

    class CompletedProcess:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("env", {})))
        if cmd == [str(npm_path), "config", "get", "prefix"]:
            return CompletedProcess(stdout=f"{npm_path.parent.parent}\n")
        if cmd == [str(npm_path), "install", "-g", "@openai/codex"]:
            # The declared launcher and configured package entry are aliases
            # of the same installed artifact, so retain the selected path.
            (npm_path.parent / "codex").symlink_to(codex_path)
            return CompletedProcess(stdout="updated")
        raise AssertionError(f"unexpected command: {cmd}")

    def fake_resolve(binary):
        if binary == "npm":
            return str(npm_path)
        if binary == "codex":
            return str(codex_path)
        return None

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.subprocess, "run", fake_run)
    monkeypatch.setattr(api.subprocess, "Popen", _PopenFromRun)
    monkeypatch.setattr(api, "resolve_cli_path", fake_resolve)
    monkeypatch.setattr(api.shutil, "which", lambda binary: None)

    result = api.install_agent("codex")

    assert result["ok"] is True
    update_calls = [c for c in calls if c[0] == [str(npm_path), "install", "-g", "@openai/codex"]]
    assert len(update_calls) == 1
    assert update_calls[0][1]["NPM_CONFIG_PREFIX"] == str(npm_path.parent.parent)
    assert update_calls[0][1]["PATH"].split(api.os.pathsep)[0] == str(npm_path.parent)
    assert result["path"] == str(codex_path)


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_codex_homebrew_install_runs_brew_upgrade(monkeypatch, tmp_path):
    prefix = tmp_path / "homebrew"
    brew_path = prefix / "bin" / "brew"
    brew_path.parent.mkdir(parents=True)
    brew_path.write_text("#!/bin/sh\n")
    brew_path.chmod(0o755)
    target = prefix / "Caskroom" / "codex" / "1.2.3" / "libexec" / "codex"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n")
    target.chmod(0o755)
    codex_path = prefix / "bin" / "codex"
    codex_path.symlink_to(target)
    calls = []

    class CompletedProcess:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("env", {})))
        if cmd == [str(brew_path), "--prefix"]:
            return CompletedProcess(stdout=f"{prefix}\n")
        if cmd == [str(brew_path), "info", "--cask", "--json=v2", "--installed", "codex"]:
            return CompletedProcess(stdout=json.dumps({"casks": [{"token": "codex", "installed": "1.2.3"}]}))
        if cmd == [str(brew_path), "upgrade", "--cask", "codex"]:
            return CompletedProcess(stdout="upgraded")
        raise AssertionError(f"unexpected command: {cmd}")

    def fake_resolve(binary):
        if binary == "brew":
            return str(brew_path)
        if binary == "codex":
            return str(codex_path)
        return None

    monkeypatch.setattr(api.subprocess, "run", fake_run)
    monkeypatch.setattr(api.subprocess, "Popen", _PopenFromRun)
    monkeypatch.setattr(api, "resolve_cli_path", fake_resolve)
    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.shutil, "which", lambda binary: None)

    result = api.install_agent("codex")

    assert result["ok"] is True
    assert result["path"] == str(codex_path)
    assert [str(brew_path), "upgrade", "--cask", "codex"] in [call[0] for call in calls]


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_codex_prefers_homebrew_when_npm_shares_prefix(monkeypatch, tmp_path):
    prefix = tmp_path / "homebrew"
    brew_path = prefix / "bin" / "brew"
    npm_path = prefix / "bin" / "npm"
    codex_path = prefix / "bin" / "codex"
    for path in (brew_path, npm_path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
    target = prefix / "Caskroom" / "codex" / "1.2.3" / "libexec" / "codex"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("#!/bin/sh\n")
    target.chmod(0o755)
    codex_path.symlink_to(target)
    calls = []

    class CompletedProcess:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("env", {})))
        if cmd == [str(brew_path), "--prefix"]:
            return CompletedProcess(stdout=f"{prefix}\n")
        if cmd == [str(brew_path), "info", "--cask", "--json=v2", "--installed", "codex"]:
            return CompletedProcess(stdout=json.dumps({"casks": [{"token": "codex", "installed": "1.2.3"}]}))
        if cmd == [str(npm_path), "config", "get", "prefix"]:
            return CompletedProcess(stdout=f"{prefix}\n")
        if cmd == [str(brew_path), "upgrade", "--cask", "codex"]:
            return CompletedProcess(stdout="upgraded")
        raise AssertionError(f"unexpected command: {cmd}")

    def fake_resolve(binary):
        if binary == "brew":
            return str(brew_path)
        if binary == "npm":
            return str(npm_path)
        if binary == "codex":
            return str(codex_path)
        return None

    monkeypatch.setattr(api.subprocess, "run", fake_run)
    monkeypatch.setattr(api.subprocess, "Popen", _PopenFromRun)
    monkeypatch.setattr(api, "resolve_cli_path", fake_resolve)
    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.shutil, "which", lambda binary: None)

    result = api.install_agent("codex")

    assert result["ok"] is True
    assert result["path"] == str(codex_path)
    commands = [call[0] for call in calls]
    assert [str(brew_path), "upgrade", "--cask", "codex"] in commands
    assert [str(npm_path), "install", "-g", "@openai/codex"] not in commands


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_codex_unknown_install_falls_back_to_cli_update(monkeypatch, tmp_path, only_tmp_binaries):
    codex_path = tmp_path / "bin" / "codex"
    codex_path.parent.mkdir(parents=True)
    codex_path.write_text("#!/bin/sh\n")
    codex_path.chmod(0o755)
    calls = []

    class CompletedProcess:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("env", {})))
        if cmd == [str(codex_path), "--help"]:
            return CompletedProcess(stdout="Commands:\n  update          Update Codex to the latest version\n")
        if cmd == [str(codex_path), "update"]:
            return CompletedProcess(stdout="updated")
        raise AssertionError(f"unexpected command: {cmd}")

    def fake_resolve(binary):
        if binary == "codex":
            return str(codex_path)
        return None

    monkeypatch.setattr(api.subprocess, "run", fake_run)
    monkeypatch.setattr(api.subprocess, "Popen", _PopenFromRun)
    monkeypatch.setattr(api, "resolve_cli_path", fake_resolve)
    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.shutil, "which", lambda binary: None)

    result = api.install_agent("codex")

    assert result["ok"] is True
    assert [call[0] for call in calls] == [[str(codex_path), "--help"], [str(codex_path), "update"]]
    assert result["path"] == str(codex_path)


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_codex_unknown_install_without_update_command_fails(monkeypatch, tmp_path):
    codex_path = tmp_path / "bin" / "codex"
    codex_path.parent.mkdir(parents=True)
    codex_path.write_text("#!/bin/sh\n")
    codex_path.chmod(0o755)

    class CompletedProcess:
        returncode = 0
        stdout = "Commands:\n  exec            Run Codex non-interactively\n"
        stderr = ""

    def fake_run(cmd, **kwargs):
        if cmd == [str(codex_path), "--help"]:
            return CompletedProcess()
        raise AssertionError(f"unexpected command: {cmd}")

    def fake_resolve(binary):
        if binary == "codex":
            return str(codex_path)
        return None

    monkeypatch.setattr(api.subprocess, "run", fake_run)
    monkeypatch.setattr(api.subprocess, "Popen", _PopenFromRun)
    monkeypatch.setattr(api, "resolve_cli_path", fake_resolve)
    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.shutil, "which", lambda binary: None)

    result = api.install_agent("codex")

    assert result["ok"] is False
    assert "does not expose an update command" in result["message"]


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_codex_npm_install_without_npm_fails(monkeypatch, tmp_path):
    codex_path = tmp_path / "lib" / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    codex_path.parent.mkdir(parents=True)
    codex_path.write_text("#!/usr/bin/env node\n")
    codex_path.chmod(0o755)

    def fake_resolve(binary):
        if binary == "codex":
            return str(codex_path)
        return None

    monkeypatch.setattr(api, "resolve_cli_path", fake_resolve)

    result = api.install_agent("codex")

    assert result["ok"] is False
    assert "npm was not found" in result["message"]


def test_discord_list_channels_rejects_empty_guild_id(monkeypatch):
    monkeypatch.setattr(
        chat_discovery,
        "channels_response",
        lambda *args, **kwargs: pytest.fail("channels_response should not be called without guild_id"),
    )

    result = api.discord_list_channels("token", "")

    assert result["ok"] is False
    assert result["channels"] == []
    assert result["error"] == "Discord guild_id is required"


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_codex_detects_existing_install_via_npm_prefix_and_upgrades_with_npm(monkeypatch, tmp_path, only_tmp_binaries):
    # Codex already installed under the npm global prefix; resolve_cli_path
    # must discover it (via `npm config get prefix`) and install_agent must
    # still upgrade by rerunning npm install -g @openai/codex in that same
    # prefix instead of moving it to ~/.local.
    npm_path = tmp_path / "node" / "bin" / "npm"
    npm_path.parent.mkdir(parents=True, exist_ok=True)
    npm_path.write_text("#!/bin/sh\n")
    npm_path.chmod(0o755)

    prefix_path = tmp_path / ".npm-global"
    codex_path = prefix_path / "bin" / "codex"
    codex_path.parent.mkdir(parents=True, exist_ok=True)
    codex_path.write_text("#!/bin/sh\n")
    codex_path.chmod(0o755)
    calls = []

    class CompletedProcess:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("env", {})))
        if cmd == [str(npm_path), "config", "get", "prefix"]:
            return CompletedProcess(stdout=f"{prefix_path}\n")
        if cmd == [str(npm_path), "install", "-g", "@openai/codex"]:
            return CompletedProcess(stdout="updated")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.shutil, "which", lambda binary: str(npm_path) if binary == "npm" else None)
    monkeypatch.setattr(api.subprocess, "run", fake_run)
    monkeypatch.setattr(api.subprocess, "Popen", _PopenFromRun)

    result = api.install_agent("codex")

    assert result["ok"] is True
    assert result["path"] == str(codex_path)
    update_calls = [c for c in calls if c[0] == [str(npm_path), "install", "-g", "@openai/codex"]]
    assert len(update_calls) == 1
    assert update_calls[0][1]["NPM_CONFIG_PREFIX"] == str(prefix_path)
    assert update_calls[0][1]["PATH"].split(api.os.pathsep)[0] == str(prefix_path / "bin")


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_codex_symlinked_npm_install_upgrades_in_real_prefix(monkeypatch, tmp_path, only_tmp_binaries):
    # Regression coverage for the Incus layout: ~/.local/bin/codex is a shim to
    # ~/.npm-global/bin/codex. Running npm with prefix ~/.local tries to replace
    # the shim and fails with EEXIST, so upgrades must follow the real package.
    npm_path = tmp_path / "node" / "bin" / "npm"
    npm_path.parent.mkdir(parents=True, exist_ok=True)
    npm_path.write_text("#!/bin/sh\n")
    npm_path.chmod(0o755)

    prefix_path = tmp_path / ".npm-global"
    package_bin = prefix_path / "lib" / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    package_bin.parent.mkdir(parents=True, exist_ok=True)
    package_bin.write_text("#!/usr/bin/env node\n")
    package_bin.chmod(0o755)
    npm_bin = prefix_path / "bin" / "codex"
    npm_bin.parent.mkdir(parents=True, exist_ok=True)
    npm_bin.symlink_to(package_bin)

    local_bin = tmp_path / ".local" / "bin" / "codex"
    local_bin.parent.mkdir(parents=True, exist_ok=True)
    local_bin.symlink_to(npm_bin)
    calls = []

    class CompletedProcess:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("env", {})))
        if cmd == [str(npm_path), "config", "get", "prefix"]:
            return CompletedProcess(stdout=f"{prefix_path}\n")
        if cmd == [str(npm_path), "install", "-g", "@openai/codex"]:
            return CompletedProcess(stdout="updated")
        raise AssertionError(f"unexpected command: {cmd}")

    def fake_resolve(binary):
        if binary == "npm":
            return str(npm_path)
        if binary == "codex":
            return str(local_bin)
        return None

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.shutil, "which", lambda binary: None)
    monkeypatch.setattr(api.subprocess, "run", fake_run)
    monkeypatch.setattr(api.subprocess, "Popen", _PopenFromRun)
    monkeypatch.setattr(api, "resolve_cli_path", fake_resolve)

    result = api.install_agent("codex")

    assert result["ok"] is True
    assert result["path"] == str(local_bin)
    update_calls = [c for c in calls if c[0] == [str(npm_path), "install", "-g", "@openai/codex"]]
    assert len(update_calls) == 1
    assert update_calls[0][1]["NPM_CONFIG_PREFIX"] == str(prefix_path)
    assert update_calls[0][1]["PATH"].split(api.os.pathsep)[0] == str(prefix_path / "bin")


@pytest.mark.usefixtures("healthy_cli_observation")
def test_install_codex_project_local_node_modules_does_not_become_prefix(
    monkeypatch,
    tmp_path,
    only_tmp_binaries,
):
    npm_path = tmp_path / "node" / "bin" / "npm"
    npm_path.parent.mkdir(parents=True, exist_ok=True)
    npm_path.write_text("#!/bin/sh\n")
    npm_path.chmod(0o755)

    project_path = tmp_path / "project"
    codex_path = project_path / "lib" / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    codex_path.parent.mkdir(parents=True, exist_ok=True)
    codex_path.write_text("#!/usr/bin/env node\n")
    codex_path.chmod(0o755)
    global_prefix = tmp_path / ".npm-global"
    calls = []

    class CompletedProcess:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("env", {})))
        if cmd == [str(npm_path), "config", "get", "prefix"]:
            return CompletedProcess(stdout=f"{global_prefix}\n")
        if cmd == [str(npm_path), "install", "-g", "@openai/codex"]:
            return CompletedProcess(stdout="updated")
        raise AssertionError(f"unexpected command: {cmd}")

    def fake_resolve(binary):
        if binary == "npm":
            return str(npm_path)
        if binary == "codex":
            return str(codex_path)
        return None

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.shutil, "which", lambda binary: None)
    monkeypatch.setattr(api.subprocess, "run", fake_run)
    monkeypatch.setattr(api.subprocess, "Popen", _PopenFromRun)
    monkeypatch.setattr(api, "resolve_cli_path", fake_resolve)

    result = api.install_agent("codex")

    assert result["ok"] is True
    update_calls = [c for c in calls if c[0] == [str(npm_path), "install", "-g", "@openai/codex"]]
    assert len(update_calls) == 1
    assert update_calls[0][1].get("NPM_CONFIG_PREFIX") != str(project_path)
    assert update_calls[0][1]["NPM_CONFIG_PREFIX"] == str(tmp_path / ".local")
    assert update_calls[0][1]["PATH"].split(api.os.pathsep)[0] == str(tmp_path / ".local" / "bin")


def test_claude_models_merge_catalog_and_settings(monkeypatch, tmp_path):
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(
        json.dumps(
            {
                "model": "opus[1m]",
                "env": {
                    "ANTHROPIC_MODEL": "claude-sonnet-4-6",
                    "ANTHROPIC_SMALL_FAST_MODEL": "claude-haiku-4-5-20251001",
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(backend_model_catalog.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(backend_model_catalog, "load_cached_remote_catalog", lambda **kwargs: {})

    result = api.claude_models(schedule_refresh=False)

    assert result["ok"] is True
    assert result["models"][:5] == [
        "claude-fable-5-2", "claude-fable-5-1", "claude-fable-5", "claude-opus-5-5", "claude-opus-5",
    ]
    assert "fable" in result["models"]
    assert "opus" in result["models"]
    assert "sonnet" in result["models"]
    assert "haiku" in result["models"]
    assert "opus[1m]" in result["models"]
    assert "claude-haiku-4-5-20251001" in result["models"]
    assert result["models"].count("claude-sonnet-4-6") == 1
    assert result["model_labels"]["claude-opus-5"] == "claude-opus-5 [1M]"
    assert result["model_labels"]["claude-opus-4-6"] == "claude-opus-4-6 [1M]"
    assert result["model_labels"]["claude-sonnet-4-6"] == "claude-sonnet-4-6 [1M]"
    assert result["model_labels"]["opus"] == "opus [1M]"
    assert result["model_labels"]["sonnet"] == "sonnet [1M]"
    assert result["model_labels"]["opus[1m]"] == "opus[1m] [1M]"
    assert "claude-opus-4-5" not in result["model_labels"]
    assert [item["value"] for item in result["reasoning_options"]["opus"]] == [
        "__default__",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    ]


def test_codex_models_merges_cli_cache_and_filters_hidden_models(monkeypatch, tmp_path):
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "models_cache.json").write_text(
        json.dumps(
            {
                "models": [
                    {"slug": "gpt-5.1", "visibility": "hide", "priority": 9},
                    {"slug": "gpt-5.3-codex-spark", "visibility": "list", "priority": 6},
                    {"slug": "gpt-5.4-mini", "visibility": "list", "priority": 3},
                    {"slug": "gpt-5.4", "visibility": "list", "priority": 1},
                    {"slug": "gpt-5.1-codex-mini", "visibility": "list", "priority": 19},
                ]
            }
        ),
        encoding="utf-8",
    )
    (codex_dir / "config.toml").write_text(
        '\n'.join(
            [
                'model = "gpt-5.1"',
                "[notice.model_migrations]",
                '"gpt-5.2" = "gpt-5.4"',
            ]
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setattr(backend_model_catalog, "load_cached_remote_catalog", lambda **kwargs: {})

    result = api.codex_models(schedule_refresh=False)

    assert result["ok"] is True
    assert result["models"][:10] == [
        "gpt-6.2-sol",
        "gpt-6.2-astra",
        "gpt-6-astra",
        "gpt-6.1-sol",
        "gpt-6-sol",
        "gpt-6-luna",
        "gpt-6.1-terra",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
    ]
    assert result["models"].index("gpt-5.4") < result["models"].index("gpt-5.4-mini")
    assert "gpt-5.3-codex-spark" in result["models"]
    # Retired ids stay out even when a local CLI cache still lists them.
    assert "gpt-5.1-codex-mini" not in result["models"]
    assert "gpt-5.1" not in result["models"]
    assert "gpt-5.2" not in result["models"]
    assert result["models"].count("gpt-5.4") == 1


def test_codex_models_falls_back_when_cli_cache_missing(monkeypatch, tmp_path):
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "config.toml").write_text(
        '\n'.join(
            [
                'model = "custom-codex-model"',
                "[notice.model_migrations]",
                '"legacy-codex" = "gpt-5.4"',
            ]
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setattr(backend_model_catalog, "load_cached_remote_catalog", lambda **kwargs: {})

    result = api.codex_models(schedule_refresh=False)

    assert result["ok"] is True
    assert result["models"][:10] == [
        "gpt-6.2-sol",
        "gpt-6.2-astra",
        "gpt-6-astra",
        "gpt-6.1-sol",
        "gpt-6-sol",
        "gpt-6-luna",
        "gpt-6.1-terra",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
    ]
    assert "custom-codex-model" not in result["models"]
    assert "legacy-codex" not in result["models"]
    assert "gpt-5.3-codex-spark" in result["models"]
    assert "gpt-5.1-codex-max" not in result["models"]


def test_codex_models_includes_static_reasoning(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setattr(backend_model_catalog, "load_cached_remote_catalog", lambda **kwargs: {})
    result = api.codex_models(schedule_refresh=False)
    assert result["ok"] is True
    expected = ["__default__", "minimal", "low", "medium", "high", "xhigh"]
    # static set, surfaced under the default "" key and per-model
    assert [o["value"] for o in result["reasoning_options"][""]] == expected
    assert [o["value"] for o in result["reasoning_options"]["gpt-5.3-codex-spark"]] == expected


def test_agent_model_options_claude_strips_default_and_marks_default(monkeypatch):
    monkeypatch.setattr(
        api,
        "claude_models",
        lambda: {
            "ok": True,
            "models": ["claude-opus-4-8", "claude-sonnet-4-6"],
            "model_labels": {"claude-opus-4-8": "claude-opus-4-8 [1M]"},
            "reasoning_options": {
                "claude-opus-4-8": [
                    {"value": "__default__", "label": "(Default)"},
                    {"value": "low", "label": "Low"},
                    {"value": "max", "label": "Max"},
                ],
                "claude-sonnet-4-6": [
                    {"value": "__default__", "label": "(Default)"},
                    {"value": "high", "label": "High"},
                ],
            },
        },
    )
    result = api.agent_model_options("claude")

    assert result["ok"] is True
    assert result["backend"] == "claude"
    assert result["live"] is False
    by_value = {m["value"]: m for m in result["models"]}
    # the UI "__default__" sentinel is stripped from the CLI-facing list
    assert by_value["claude-opus-4-8"]["reasoning_efforts"] == ["low", "max"]
    assert by_value["claude-opus-4-8"]["label"] == "claude-opus-4-8 [1M]"
    assert by_value["claude-sonnet-4-6"]["label"] == "claude-sonnet-4-6"
    assert "default" not in by_value["claude-opus-4-8"]
    assert "default" not in by_value["claude-sonnet-4-6"]


def test_agent_model_options_unknown_backend():
    result = api.agent_model_options("bogus")
    assert result["ok"] is False
    assert "bogus" in result.get("error", "")


def test_agent_model_options_opencode_overlay_and_provider_filter(monkeypatch):
    import vibe.opencode_config as opencode_config

    fake_opencode = {
        "ok": True,
        "data": {
            "models": {
                "providers": [
                    {"id": "anthropic", "name": "Anthropic", "models": {"claude-x": {}}},
                    {
                        "id": "deepseek",
                        "name": "DeepSeek",
                        "models": {"deepseek-chat": {"vibe_remote": {"user_model": True}}},
                    },
                    {
                        "id": "avibe-openai",
                        "name": "Avibe · OpenAI",
                        "models": {
                            "gpt-5": {
                                "vibe_remote": {"model_hub_projected": True},
                            }
                        },
                    },
                ],
                "default": {"anthropic": "claude-x"},
            },
            "reasoning_options": {
                "anthropic/claude-x": [{"value": "__default__"}, {"value": "low"}, {"value": "high"}],
                "deepseek/deepseek-chat": [{"value": "low"}],
                "gpt-5": [{"value": "high"}],
            },
        },
    }
    monkeypatch.setattr(api, "opencode_options", lambda cwd: fake_opencode)
    monkeypatch.setattr(opencode_config, "read_opencode_custom_providers", lambda **kw: {"deepseek": {}})

    result = api.agent_model_options("opencode")

    assert result["ok"] is True
    assert result["live"] is True
    providers = {p["id"]: p for p in result["providers"]}
    assert providers["deepseek"]["custom"] is True
    assert providers["anthropic"]["custom"] is False
    assert "avibe-openai" not in providers
    by_value = {m["value"]: m for m in result["models"]}
    # custom-provider models + reasoning + source annotation flow through unchanged
    assert by_value["anthropic/claude-x"]["reasoning_efforts"] == ["low", "high"]
    assert all("default" not in model for model in result["models"])
    assert by_value["anthropic/claude-x"]["source"] == "catalog"
    assert by_value["deepseek/deepseek-chat"]["source"] == "user"
    assert by_value["gpt-5"] == {
        "value": "gpt-5",
        "source": "catalog",
        "reasoning_efforts": ["high"],
    }

    filtered = api.agent_model_options("opencode", provider="deepseek")
    assert [p["id"] for p in filtered["providers"]] == ["deepseek"]
    assert all(m["provider"] == "deepseek" for m in filtered["models"])


def test_agent_model_options_preserves_hub_projection_provenance(monkeypatch):
    import vibe.opencode_config as opencode_config

    monkeypatch.setattr(
        api,
        "opencode_options",
        lambda cwd: {
            "ok": True,
            "data": {
                "models": {
                    "providers": [
                        {
                            "id": "avibe-openai",
                            "models": {
                                "deepseek-v3.2": {
                                    "vibe_remote": {"model_hub_projected": True}
                                }
                            },
                        }
                    ],
                    "default": {},
                },
                "reasoning_options": {},
                "source": "model hub projection (persisted)",
                "live": False,
            },
        },
    )
    monkeypatch.setattr(
        opencode_config,
        "read_opencode_custom_providers",
        lambda **kwargs: {},
    )

    result = api.agent_model_options("opencode")

    assert result["source"] == "model hub projection (persisted)"
    assert result["live"] is False
    assert [model["value"] for model in result["models"]] == ["deepseek-v3.2"]


def test_codex_agents_merges_global_and_project(monkeypatch, tmp_path):
    global_agent_dir = tmp_path / ".codex" / "agents"
    global_agent_dir.mkdir(parents=True)
    (global_agent_dir / "reviewer.toml").write_text(
        '\n'.join(
            [
                'name = "reviewer"',
                'description = "Global reviewer"',
                'developer_instructions = "Review carefully."',
                'model = "gpt-5.4-mini"',
                'model_reasoning_effort = "medium"',
            ]
        ),
        encoding="utf-8",
    )

    project_root = tmp_path / "repo"
    project_agent_dir = project_root / ".codex" / "agents"
    project_agent_dir.mkdir(parents=True)
    (project_agent_dir / "reviewer.toml").write_text(
        '\n'.join(
            [
                'name = "reviewer"',
                'description = "Project reviewer"',
                'developer_instructions = "Focus on local changes."',
                'model = "gpt-5.4"',
                'model_reasoning_effort = "high"',
            ]
        ),
        encoding="utf-8",
    )
    (project_agent_dir / "triage.toml").write_text(
        '\n'.join(
            [
                'name = "triage"',
                'description = "Project triage"',
                'developer_instructions = "Classify issues first."',
            ]
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.codex_agents(str(project_root))

    assert result["ok"] is True
    assert [agent["id"] for agent in result["agents"]] == ["reviewer", "triage"]
    assert result["agents"][0]["source"] == "project"
    assert result["agents"][0]["description"] == "Project reviewer"
    assert result["agents"][0]["path"] == str(project_agent_dir / "reviewer.toml")
def test_setup_opencode_permission_preserves_existing_json_fields(monkeypatch, tmp_path):
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps(
            {
                "model": "openai/gpt-5",
                "agent": {"build": {"model": "anthropic/claude-sonnet-4-5"}},
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.setup_opencode_permission()
    updated = parse_jsonc_object(config_path.read_text(encoding="utf-8"))

    assert result["ok"] is True
    assert result["config_path"] == str(config_path)
    assert updated == {
        "model": "openai/gpt-5",
        "agent": {"build": {"model": "anthropic/claude-sonnet-4-5"}},
        "permission": "allow",
    }


def test_opencode_permission_status_reports_allow_when_set(monkeypatch, tmp_path):
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps({"model": "openai/gpt-5", "permission": "allow"}), encoding="utf-8"
    )

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.opencode_permission_status()

    assert result == {"ok": True, "permission_allowed": True, "config_path": str(config_path)}


def test_opencode_permission_status_reports_not_allowed_when_unset(monkeypatch, tmp_path):
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({"permission": "prompt"}), encoding="utf-8")

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.opencode_permission_status()

    assert result["ok"] is True
    assert result["permission_allowed"] is False
    assert result["config_path"] == str(config_path)


def test_opencode_permission_status_is_read_only_when_no_config(monkeypatch, tmp_path):
    # The setup wizard polls this before any opencode.json exists: it must report
    # "not allowed" without creating the file (a read, unlike the write-side
    # setup_opencode_permission).
    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.opencode_permission_status()

    assert result["ok"] is True
    assert result["permission_allowed"] is False
    assert not (tmp_path / ".config" / "opencode" / "opencode.json").exists()


def test_opencode_permission_status_reports_allow_for_global_object(monkeypatch, tmp_path):
    # OpenCode's object form ``{"permission": {"*": "allow"}}`` is an allow-all
    # config and must register as allowed — otherwise the wizard gate blocks and
    # the callout nags users who already have a working config to overwrite it.
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({"permission": {"*": "allow"}}), encoding="utf-8")

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.opencode_permission_status()

    assert result["ok"] is True
    assert result["permission_allowed"] is True


def test_opencode_permission_status_object_with_tool_override_is_not_allowed(monkeypatch, tmp_path):
    # An object permission that narrows a tool to ask/deny still prompts on that
    # tool (OpenCode resolves the last matching rule), which Vibe Remote can't
    # answer — so it must NOT count as granted, keeping the write-allow button.
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps({"permission": {"*": "allow", "bash": "ask"}}), encoding="utf-8"
    )

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.opencode_permission_status()

    assert result["ok"] is True
    assert result["permission_allowed"] is False


def test_opencode_permission_status_nested_allow_object_is_granted(monkeypatch, tmp_path):
    # A granular all-allow tree (nested rule objects) avoids every approval
    # prompt, so it must register as granted — don't nag users to overwrite a
    # config that already works.
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps({"permission": {"*": "allow", "bash": {"*": "allow"}}}), encoding="utf-8"
    )

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.opencode_permission_status()

    assert result["ok"] is True
    assert result["permission_allowed"] is True


def test_opencode_permission_status_returns_unknown_for_invalid_config(monkeypatch, tmp_path):
    # A malformed existing config can't be auto-fixed (setup refuses to overwrite
    # invalid files), so status reports unknown (ok: False) and the wizard gate
    # fails open rather than trapping the user behind an unsatisfiable Continue.
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("{ not valid json", encoding="utf-8")

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.opencode_permission_status()

    assert result["ok"] is False
    assert result["permission_allowed"] is False
    assert result["config_path"] == str(config_path)


def test_setup_opencode_permission_accepts_jsonc_config(monkeypatch, tmp_path):
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        """{
  // Global defaults should be preserved.
  "model": "openai/gpt-5",
  "agent": {
    "build": {
      "model": "anthropic/claude-sonnet-4-5",
    },
  },
}
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.setup_opencode_permission()
    updated_text = config_path.read_text(encoding="utf-8")
    updated = parse_jsonc_object(updated_text)

    assert result["ok"] is True
    assert result["config_path"] == str(config_path)
    assert "// Global defaults should be preserved." in updated_text
    assert '"permission": "allow",' in updated_text
    assert '"model": "anthropic/claude-sonnet-4-5",' in updated_text
    assert updated == {
        "model": "openai/gpt-5",
        "agent": {"build": {"model": "anthropic/claude-sonnet-4-5"}},
        "permission": "allow",
    }


def test_setup_opencode_permission_preserves_existing_permission_node(monkeypatch, tmp_path):
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    original = json.dumps(
        {
            "model": "openai/gpt-5",
            "permission": "allow",
        },
        indent=2,
    ) + "\n"
    config_path.write_text(original, encoding="utf-8")

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.setup_opencode_permission()

    assert result == {
        "ok": True,
        "message": "Permission already set",
        "config_path": str(config_path),
    }
    assert config_path.read_text(encoding="utf-8") == original


def test_setup_opencode_permission_does_not_overwrite_invalid_existing_config(monkeypatch, tmp_path):
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    original = '{\n  "model": "openai/gpt-5",\n'
    config_path.write_text(original, encoding="utf-8")

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.setup_opencode_permission()

    assert result["ok"] is False
    assert result["config_path"] == str(config_path)
    assert "could not be parsed" in result["message"]
    assert "File left unchanged." in result["message"]
    assert config_path.read_text(encoding="utf-8") == original


def test_setup_opencode_permission_preserves_comments_when_updating_existing_permission(monkeypatch, tmp_path):
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        """{
  "model": "openai/gpt-5",
  "permission": /* keep this block comment */ "prompt", // keep this inline comment
}
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.setup_opencode_permission()
    updated_text = config_path.read_text(encoding="utf-8")

    assert result["ok"] is True
    assert result["config_path"] == str(config_path)
    assert '/* keep this block comment */ "allow", // keep this inline comment' in updated_text
    assert parse_jsonc_object(updated_text) == {
        "model": "openai/gpt-5",
        "permission": "allow",
    }


def test_setup_opencode_permission_handles_multiline_object_with_inline_closing_brace(monkeypatch, tmp_path):
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        """{
  "model": "openai/gpt-5"}""",
        encoding="utf-8",
    )

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.setup_opencode_permission()
    updated_text = config_path.read_text(encoding="utf-8")

    assert result["ok"] is True
    assert result["config_path"] == str(config_path)
    assert updated_text == """{
  "model": "openai/gpt-5",
  "permission": "allow"
}"""
    assert parse_jsonc_object(updated_text) == {
        "model": "openai/gpt-5",
        "permission": "allow",
    }


def test_setup_opencode_permission_updates_last_duplicate_permission_entry(monkeypatch, tmp_path):
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        """{
  "permission": "prompt",
  "model": "openai/gpt-5",
  "permission": "deny"
}
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.setup_opencode_permission()
    updated_text = config_path.read_text(encoding="utf-8")

    assert result["ok"] is True
    assert result["config_path"] == str(config_path)
    assert updated_text == """{
  "permission": "prompt",
  "model": "openai/gpt-5",
  "permission": "allow"
}
"""
    assert parse_jsonc_object(updated_text) == {
        "permission": "allow",
        "model": "openai/gpt-5",
    }


def test_setup_opencode_permission_preserves_leading_bom_when_inserting_multiline_property(
    monkeypatch, tmp_path
):
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        "\ufeff{\n  \"model\": \"openai/gpt-5\"\n}\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.setup_opencode_permission()
    updated_text = config_path.read_text(encoding="utf-8")

    assert result["ok"] is True
    assert result["config_path"] == str(config_path)
    assert updated_text.startswith("\ufeff{\n")
    assert updated_text.count("\ufeff") == 1
    assert parse_jsonc_object(updated_text) == {
        "model": "openai/gpt-5",
        "permission": "allow",
    }


def test_setup_opencode_permission_skips_comment_only_file_and_uses_next_valid_path(monkeypatch, tmp_path):
    xdg_path = tmp_path / ".config" / "opencode" / "opencode.json"
    legacy_path = tmp_path / ".opencode" / "opencode.json"
    xdg_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    xdg_path.write_text("// placeholder only\n", encoding="utf-8")
    legacy_path.write_text(
        """{
  "model": "openai/gpt-5",
}
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)

    result = api.setup_opencode_permission()
    updated = parse_jsonc_object(legacy_path.read_text(encoding="utf-8"))

    assert result["ok"] is True
    assert result["config_path"] == str(legacy_path)
    assert xdg_path.read_text(encoding="utf-8") == "// placeholder only\n"
    assert updated == {
        "model": "openai/gpt-5",
        "permission": "allow",
    }


def test_setup_opencode_permission_returns_error_when_existing_config_update_fails(monkeypatch, tmp_path):
    config_path = tmp_path / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('{"model": "openai/gpt-5"}\n', encoding="utf-8")

    original_write_text = api.Path.write_text

    def failing_write_text(self, data, encoding=None, errors=None, newline=None):
        if self == config_path:
            raise OSError("read-only file system")
        return original_write_text(self, data, encoding=encoding, errors=errors, newline=newline)

    monkeypatch.setattr(api.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(api.Path, "write_text", failing_write_text)

    result = api.setup_opencode_permission()

    assert result == {
        "ok": False,
        "message": "read-only file system",
        "config_path": str(config_path),
    }
    assert json.loads(config_path.read_text(encoding="utf-8")) == {"model": "openai/gpt-5"}


def test_parse_jsonc_object_preserves_comment_markers_inside_strings():
    parsed = parse_jsonc_object(
        """{
  "line": "https://example.com // keep",
  "block": "value /* keep */ text"
}"""
    )

    assert parsed == {
        "line": "https://example.com // keep",
        "block": "value /* keep */ text",
    }


def test_parse_jsonc_object_accepts_inline_block_comments_before_values():
    parsed = parse_jsonc_object(
        """{
  "model": /* keep this comment */ "openai/gpt-5",
  "agent": {
    "build": /* another comment */ {
      "reasoningEffort": "high",
    },
  },
}"""
    )

    assert parsed == {
        "model": "openai/gpt-5",
        "agent": {
            "build": {
                "reasoningEffort": "high",
            }
        },
    }


def test_parse_jsonc_object_rejects_invalid_jsonc():
    with pytest.raises(json.JSONDecodeError):
        parse_jsonc_object(
            """{
  "model": "openai/gpt-5",
  "agent": {
    "build":
  }
}"""
        )


def test_telegram_auth_test_returns_response(monkeypatch):
    async def fake_get_me(bot_token: str, proxy_url: str | None = None):
        assert bot_token == "123456:test-token"
        assert proxy_url is None
        return {"id": 1, "username": "vibe_remote_bot"}

    monkeypatch.setattr(api, "_telegram_get_me", fake_get_me)
    monkeypatch.setattr("vibe.proxy.resolve_proxy", lambda proxy_url: proxy_url)

    result = api.telegram_auth_test("123456:test-token")

    assert result["ok"] is True
    assert result["response"]["username"] == "vibe_remote_bot"


def test_telegram_auth_test_uses_stored_token_when_request_omits_secret(monkeypatch):
    async def fake_get_me(bot_token: str, proxy_url: str | None = None):
        assert bot_token == "123456:stored-token"
        assert proxy_url is None
        return {"id": 1, "username": "stored_bot"}

    monkeypatch.setattr(api, "_telegram_get_me", fake_get_me)
    monkeypatch.setattr(api, "_stored_platform_secret", lambda platform, field: "123456:stored-token")
    monkeypatch.setattr("vibe.proxy.resolve_proxy", lambda proxy_url: proxy_url)

    result = api.telegram_auth_test("")

    assert result["ok"] is True
    assert result["response"]["username"] == "stored_bot"


def test_telegram_list_chats_returns_discovered_groups(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    chat_discovery.remember_chat("telegram", "-1001", name="Core Group", native_type="supergroup")
    chat_discovery.remember_chat("telegram", "42", name="Alex", native_type="private", is_private=True)

    result = api.telegram_list_chats()

    assert result["ok"] is True
    assert [chat["id"] for chat in result["channels"]] == ["-1001"]
    assert result["summary"]["visible_count"] == 1
    assert result["summary"]["hidden_private_count"] == 1


def test_telegram_topic_settings_api_and_discovery_payload(tmp_path, monkeypatch):
    # Scenario: TELEGRAM-TOPIC-001
    """TELEGRAM-TOPIC-001: A topic override controls mention, bound-only, agent, and message-type settings."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".avibe"))
    SettingsStore.reset_instance()
    agent_store = VibeAgentStore()
    try:
        agent_store.create(name="reviewer", backend="codex")
        store = SettingsStore.get_instance()
        store.update_channel("-1001", ChannelSettings(enabled=True, require_mention=True), platform="telegram")
        chat_discovery.remember_chat(
            "telegram", "-1001", name="Engineering", native_type="supergroup", supports_threads=True
        )
        chat_discovery.remember_thread(
            "telegram", "-1001", "42", name="Releases", native_type="forum_topic"
        )

        saved = api.save_thread_settings(
            {
                "platform": "telegram",
                "channel_id": "-1001",
                "thread_id": "42",
                "settings": {
                    "enabled": True,
                    "require_mention": False,
                    "require_bind": True,
                    "show_message_types": ["assistant", "toolcall"],
                    "routing": {"agent_name": "reviewer", "model": "gpt-5.4"},
                },
            }
        )
        settings = api.get_settings("telegram")
        chats = api.telegram_list_chats()

        assert saved["ok"] is True
        assert settings["threads"]["-1001"]["42"]["require_mention"] is False
        assert settings["threads"]["-1001"]["42"]["require_bind"] is True
        assert settings["threads"]["-1001"]["42"]["expected_agent_name"] == "reviewer"
        group = next(channel for channel in chats["channels"] if channel["id"] == "-1001")
        assert group["topics"][0]["name"] == "Releases"
        assert group["topics"][0]["configured"] is True

        deleted = api.delete_thread_settings("telegram", "-1001", "42")
        assert deleted["removed"] is True
        assert api.get_settings("telegram")["threads"] == {}
    finally:
        SettingsStore.reset_instance()
        agent_store.close()


def test_telegram_topic_settings_materialize_inherited_mention_default(tmp_path, monkeypatch):
    # Scenario: TELEGRAM-TOPIC-001
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".avibe"))
    monkeypatch.setattr(api, "_stored_platform_config", lambda _platform: SimpleNamespace(require_mention=False))
    SettingsStore.reset_instance()
    try:
        store = SettingsStore.get_instance()
        store.update_channel("-1001", ChannelSettings(enabled=True, require_mention=None), platform="telegram")

        saved = api.save_thread_settings(
            {
                "platform": "telegram",
                "channel_id": "-1001",
                "thread_id": "42",
                "settings": {
                    "enabled": True,
                    "require_mention": None,
                },
            }
        )

        assert saved["ok"] is True
        assert saved["settings"]["require_mention"] is False
        # The API commits through a private store; consumers refresh by revision.
        assert store.maybe_reload() is True
        assert store.find_thread("-1001", "42", platform="telegram").require_mention is False
    finally:
        SettingsStore.reset_instance()


def test_configured_agent_list_and_detail_share_label_without_command(tmp_path, monkeypatch):
    from storage import configured_assistants as registry
    from storage.db import get_cached_sqlite_engine
    from storage.models import agents

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    api.get_vibe_agents()  # Initialize the built-ins; the configured route isn't the default.
    reviewer = api.create_vibe_agent({"name": "reviewer", "backend": "codex"})["agent"]
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        route = registry.create(conn, name="First", verified=registry.CheckedCommand("private-fixture-command", False, []))
        # Seed an existing named binding; this change doesn't open a new creation surface.
        conn.execute(agents.update().where(agents.c.id == reviewer["id"]).values(backend=route))
        registry.change(conn, route, name="Renamed", enabled=False)
    listed = {row["name"]: row for row in api.get_vibe_agents(include_disabled=True)["agents"]}
    for name, expected in ((route, "Renamed"), ("reviewer", "reviewer")):
        for row in (listed[name], api.get_vibe_agent(name)["agent"]):
            assert (row["name"], row["backend"]) == (name, route)
            assert (row["display_name"], row["backend_display_name"]) == (expected, "Renamed")
            assert "private-fixture-command" not in repr(row)
    assert listed[route]["enabled"] is False


def test_vibe_agent_api_crud_and_settings_catalog(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))

    created = api.create_vibe_agent(
        {
            "name": "reviewer",
            "backend": "codex",
            "description": "Review releases",
            "model": "gpt-5.4",
            "reasoning_effort": "high",
            "system_prompt": "Review carefully.",
        }
    )
    default_result = api.set_default_vibe_agent("reviewer")
    listed = api.get_vibe_agents()
    settings = api.get_settings("slack")
    updated = api.update_vibe_agent("reviewer", {"model": "gpt-5.5"})

    assert created["ok"] is True
    assert default_result["default_agent_name"] == "reviewer"
    assert "reviewer" in [agent["name"] for agent in listed["agents"]]
    assert settings["agent_catalog"]["default_agent_name"] == "reviewer"
    assert any(agent["backend"] == "codex" for agent in settings["agent_catalog"]["agents"])
    assert updated["agent"]["model"] == "gpt-5.5"


def test_vibe_agent_api_delete_archives_and_hides_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    api.create_vibe_agent({"name": "reviewer", "backend": "codex"})
    api.create_vibe_agent({"name": "zz-fallback", "backend": "codex"})

    removed = api.remove_vibe_agent("reviewer")

    assert removed["ok"] is True
    assert removed["removed_agent"] == "reviewer"
    assert removed["archived_agent"]["name"].startswith("_reviewer-")
    assert removed["archived_agent"]["display_name"] == "reviewer"
    assert removed["archived_agent"]["archived"] is True
    assert "reviewer" not in [agent["name"] for agent in api.get_vibe_agents(include_disabled=True)["agents"]]
    archived = api.get_vibe_agents(include_disabled=True, include_archived=True)["agents"]
    assert removed["archived_agent"]["name"] in [agent["name"] for agent in archived]


def test_vibe_agent_api_localizes_archive_refusal(tmp_path, monkeypatch, sqlite_db_factory):
    db_path = sqlite_db_factory(tmp_path / "state" / "vibe.sqlite")
    store = VibeAgentStore(db_path)
    store.create(name="only-agent", backend="codex")
    store.set_default_agent_name("only-agent")
    monkeypatch.setattr(api, "VibeAgentStore", lambda: store)
    monkeypatch.setattr(
        api.V2Config,
        "load",
        staticmethod(lambda: type("Config", (), {"language": "zh"})()),
    )

    result = api.remove_vibe_agent("only-agent")

    assert result["ok"] is False
    assert result["code"] == "agent_no_default_replacement"
    assert result["message"] == "没有其他已启用 Agent 时，无法归档默认 Agent `only-agent`。"


def test_vibe_agent_api_localizes_invalid_reference_metadata_on_rename(monkeypatch):
    class RefusingStore:
        def rename(self, _name, _new_name, *, user_context=None):
            raise api.AgentReferenceRewriteError()

        def close(self):
            return None

    monkeypatch.setattr(api, "VibeAgentStore", RefusingStore)
    monkeypatch.setattr(
        api.V2Config,
        "load",
        staticmethod(lambda: type("Config", (), {"language": "zh"})()),
    )

    result = api.update_vibe_agent("worker", {"name": "renamed-worker"})

    assert result == {
        "ok": False,
        "code": "agent_reference_metadata_invalid",
        "message": "任务或监控包含无效元数据，Avibe 无法更新 Agent 引用。",
        "hint": "请修复或删除元数据异常的任务或监控，然后重试。",
    }


def test_vibe_agent_api_localizes_archived_edit_refusal(tmp_path, monkeypatch, sqlite_db_factory):
    db_path = sqlite_db_factory(tmp_path / "state" / "vibe.sqlite")
    store = VibeAgentStore(db_path)
    store.create(name="archive-fallback", backend="codex")
    store.create(name="worker", backend="codex")
    archived = store.archive("worker")
    assert archived is not None
    monkeypatch.setattr(api, "VibeAgentStore", lambda: store)
    monkeypatch.setattr(
        api.V2Config,
        "load",
        staticmethod(lambda: type("Config", (), {"language": "zh"})()),
    )

    result = api.update_vibe_agent(archived.archived_name, {"description": "changed"})

    assert result == {
        "ok": False,
        "code": "agent_archived_read_only",
        "message": f"Agent `{archived.archived_name}` 已归档，无法编辑。",
        "hint": "已归档 Agent 为只读状态，仅供现有持久引用继续使用。",
    }


def test_vibe_agent_api_localizes_reserved_create_and_rename_names(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    monkeypatch.setattr(
        api.V2Config,
        "load",
        staticmethod(lambda: type("Config", (), {"language": "zh"})()),
    )

    create_result = api.create_vibe_agent({"name": "_hidden", "backend": "codex"})
    api.create_vibe_agent({"name": "worker", "backend": "codex"})
    rename_result = api.update_vibe_agent("worker", {"name": "review/team"})

    assert create_result == {
        "ok": False,
        "code": "agent_name_reserved",
        "message": "Agent 名称不能以下划线 `_` 开头；该命名空间由 Avibe 保留。",
        "hint": "请选择不以下划线 `_` 开头的 Agent 名称。",
    }
    assert rename_result["ok"] is False
    assert rename_result["code"] == "agent_name_path_separator"
    assert rename_result["message"] == "Agent 名称不能包含 `/` 或 `\\`。"


def test_vibe_agent_catalog_ensures_builtin_defaults_for_enabled_backends(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    config = V2Config.default()
    config.agents.opencode.enabled = config.agents.claude.enabled = True
    config.save()

    listed = api.get_vibe_agents()
    names = {agent["name"] for agent in listed["agents"]}

    assert {"opencode", "claude"}.issubset(names)
    assert api.remove_vibe_agent("opencode")["code"] == "agent_builtin"


def test_builtin_default_agent_enabled_state_follows_backend_config(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents(["opencode", "claude"])
        assert store.require("opencode").enabled is True
        assert store.require("claude").enabled is True

        store.ensure_builtin_default_agents(["opencode"])

        assert store.require("opencode").enabled is True
        assert store.require("claude").enabled is False
        # The built-in backend has no config entry and is always enabled.
        assert store.require("vibey").enabled is True
        assert "claude" not in [agent.name for agent in store.list_agents(include_disabled=False)]
        assert "claude" in [agent.name for agent in store.list_agents(include_disabled=True)]
    finally:
        store.close()


def test_enabled_agent_backends_treat_missing_enabled_field_as_schema_default():
    @dataclass
    class LegacyCodexConfig:
        cli_path: str = "codex"

    config = V2Config(
        mode="self_host",
        version="v2",
        slack=SlackConfig(bot_token="xoxb-test", app_token="xapp-test"),
        platforms=PlatformsConfig(enabled=["slack"], primary="slack"),
        runtime=RuntimeConfig(default_cwd="/tmp/work"),
        agents=AgentsConfig(codex=LegacyCodexConfig()),  # type: ignore[arg-type]
        ui=UiConfig(),
    )
    config.agents.opencode.enabled = False
    config.agents.claude.enabled = False

    assert api._enabled_agent_backends_from_config(config) == ["codex"]


def test_enabled_agent_backends_respect_explicit_disabled_backend():
    config = V2Config(
        mode="self_host",
        version="v2",
        slack=SlackConfig(bot_token="xoxb-test", app_token="xapp-test"),
        platforms=PlatformsConfig(enabled=["slack"], primary="slack"),
        runtime=RuntimeConfig(default_cwd="/tmp/work"),
        agents=AgentsConfig(codex=CodexConfig(enabled=False)),
        ui=UiConfig(),
    )
    config.agents.opencode.enabled = False
    config.agents.claude.enabled = False

    assert api._enabled_agent_backends_from_config(config) == []


def test_user_can_disable_builtin_default_agent_without_catalog_reenabling_it(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents(["opencode"])
        store.set_enabled("opencode", False)

        assert "opencode" not in [agent["name"] for agent in api.get_vibe_agents()["agents"]]
        assert store.require("opencode").enabled is False
    finally:
        store.close()


def test_disabled_agent_cannot_be_set_as_default(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    store = VibeAgentStore()
    try:
        store.create(name="reviewer", backend="codex", enabled=False)
        with pytest.raises(ValueError, match="disabled"):
            store.set_default_agent_name("reviewer")
    finally:
        store.close()


def test_vibe_agent_api_rejects_non_boolean_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))

    with pytest.raises(ValueError, match="Agent enabled must be a JSON boolean"):
        api.create_vibe_agent({"name": "reviewer", "backend": "codex", "enabled": "false"})

    api.create_vibe_agent({"name": "reviewer", "backend": "codex"})
    with pytest.raises(ValueError, match="Agent enabled must be a JSON boolean"):
        api.update_vibe_agent("reviewer", {"enabled": "false"})

    assert api.update_vibe_agent("reviewer", {"enabled": False})["agent"]["enabled"] is False


@pytest.mark.parametrize(
    ("hub_enabled", "backends", "users_vibey", "expected"),
    [
        (True, list(AGENT_BACKENDS), False, "vibey"),
        (True, ["claude"], False, "vibey"),
        (True, [], False, "vibey"),
        # A user's own Agent keeps the name; the built-in Agent is the default under its own.
        (True, ["claude"], True, "vibey-2"),
        # Model Hub switched off on the instance: the built-in Agent can never run, so the
        # replacement rank applies, and it is chosen only when it is the only enabled Agent.
        (False, list(AGENT_BACKENDS), False, "opencode"),
        (False, ["claude"], False, "claude"),
        (False, [], False, "vibey"),
    ],
)
def test_a_new_installs_first_default_is_the_built_in_vibey_agent(
    tmp_path, monkeypatch, hub_enabled, backends, users_vibey, expected
):
    """With no default recorded yet, the sync records the built-in Agent wherever the instance can run it."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1" if hub_enabled else "0")
    store = VibeAgentStore()
    try:
        if users_vibey:
            store.create(name="vibey", backend="claude")
        store.ensure_builtin_default_agents(backends)
        assert store.get_default_agent_name() == expected
    finally:
        store.close()


@pytest.mark.parametrize(
    ("recorded", "disable", "expected"),
    [
        ("claude", False, "claude"),
        ("reviewer", False, "reviewer"),
        # A recorded default that can no longer be used is replaced by the rank, not by the built-in Agent.
        ("reviewer", True, "opencode"),
    ],
)
def test_a_recorded_default_survives_the_sync_while_it_can_be_used(tmp_path, monkeypatch, recorded, disable, expected):
    """An install that recorded a default keeps it: the first-default rule never moves an existing choice."""
    from vibe.authorization import instance_owner_context

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents(["opencode", "claude"])
        store.create(name="reviewer", backend="codex")
        store.set_default_agent_name(recorded, user_context=instance_owner_context())
        if disable:
            store.set_enabled(recorded, False)
        store.ensure_builtin_default_agents(["opencode", "claude"])
        assert store.get_default_agent_name() == expected
    finally:
        store.close()


def test_a_replacement_default_is_not_the_built_in_vibey_agent(tmp_path, monkeypatch):
    """With the recorded default disabled, new chats fall back to an enabled native Agent before the built-in one."""
    from core.vibe_agents import resolve_effective_default_agent
    from vibe.authorization import instance_owner_context

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents(["opencode", "claude"])
        store.set_default_agent_name("opencode", user_context=instance_owner_context())
        store.set_enabled("opencode", False)
        with store.engine.connect() as conn:
            assert resolve_effective_default_agent(conn).name == "claude"
        store.set_enabled("claude", False)
        with store.engine.connect() as conn:
            assert resolve_effective_default_agent(conn).name == "vibey"
    finally:
        store.close()


@pytest.mark.parametrize("explicit_default", [True, False])
def test_archiving_the_default_never_hands_new_chats_to_the_built_in_agent(tmp_path, monkeypatch, explicit_default):
    """The replacement for an archived default, chosen or implicit, ranks the built-in backend last."""
    from core.vibe_agents import BUILTIN_DEFAULT_AGENT_METADATA

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    store = VibeAgentStore()
    try:
        store.create(
            name="vibey", backend="vibey", source="builtin",
            metadata={**BUILTIN_DEFAULT_AGENT_METADATA, "backend": "vibey"},
        )
        store.create(name="omega", backend="claude")
        store.create(name="zeta", backend="opencode")
        if explicit_default:
            store.set_default_agent_name("omega")
        # Archiving the default (explicit, or implicit when none was chosen) needs a replacement;
        # with no other Claude Agent, it is the first non-built-in one.
        assert api.remove_vibe_agent("omega")["ok"] is True
        assert store.get_default_agent_name() == "zeta"
    finally:
        store.close()


def test_the_built_in_vibey_agent_cannot_be_disabled_and_stays_editable(tmp_path, monkeypatch):
    """Turning it off would turn off the backend; its model, prompt and metadata stay editable."""
    from core.vibe_agents import AgentAlwaysEnabledError

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents([])
        refused = api.update_vibe_agent("vibey", {"enabled": False})
        assert refused["ok"] is False and refused["code"] == "agent_always_enabled"
        # Dropping the built-in markers first is no way around it.
        assert api.update_vibe_agent("vibey", {"metadata": {}})["ok"] is True
        with pytest.raises(AgentAlwaysEnabledError):
            store.set_enabled("vibey", False)
        updated = api.update_vibe_agent("vibey", {"model": "team-model", "system_prompt": "Be brief."})
        assert updated["agent"]["model"] == "team-model"
        assert store.require("vibey").enabled is True
        # Any other Avibe Agent is an ordinary Agent.
        store.create(name="helper", backend="vibey")
        assert api.update_vibe_agent("helper", {"enabled": False})["agent"]["enabled"] is False
    finally:
        store.close()


def test_api_builtin_default_agents_ignore_legacy_config_default_backend(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    config = V2Config(
        mode="self_host",
        version="v2",
        slack=SlackConfig(bot_token="xoxb-test", app_token="xapp-test"),
        platforms=PlatformsConfig(enabled=["slack"], primary="slack"),
        runtime=RuntimeConfig(default_cwd="/tmp/work"),
        agents=AgentsConfig(default_backend="codex"),
        ui=UiConfig(),
    )

    api._ensure_builtin_default_agents(config)
    store = VibeAgentStore()
    try:
        # The legacy field names no default: a new install starts with the built-in Agent, not Codex.
        assert store.get_default_agent_name() == "vibey"
    finally:
        store.close()


@pytest.mark.parametrize("enabled", [False, True])
def test_callers_cannot_forge_or_strip_built_in_markers(tmp_path, monkeypatch, enabled):
    """The markers are the catalog's: forging them on an Agent must not make it an undeletable,
    always-on pseudo-built-in, not even in the same write that disables it."""
    from core.vibe_agents import is_always_enabled_agent, is_builtin_default_agent

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    forged = {"builtin": True, "builtin_default": True, "lock_delete": True, "backend_enabled": True, "note": "kept"}
    created = api.create_vibe_agent({"name": "helper", "backend": "vibey", "metadata": forged})
    assert created["agent"]["metadata"] == {"note": "kept"}

    updated = api.update_vibe_agent("helper", {"metadata": forged, "enabled": enabled})
    assert updated["ok"] is True and updated["agent"]["enabled"] is enabled
    assert updated["agent"]["metadata"] == {"note": "kept"}
    store = VibeAgentStore()
    try:
        helper = store.require("helper")
        assert not is_builtin_default_agent(helper) and not is_always_enabled_agent(helper)
        # It renames like any Agent; deleting it is never refused as a built-in.
        assert store.rename("helper", "helper-renamed").name == "helper-renamed"
        assert api.remove_vibe_agent("helper-renamed").get("code") != "agent_builtin"
    finally:
        store.close()


def test_builtin_default_agent_does_not_reuse_conflicting_user_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    store = VibeAgentStore()
    try:
        store.create(name="opencode", backend="codex")
        with pytest.raises(ValueError, match="already exists with backend"):
            store.ensure_builtin_default_agent(backend="opencode")
    finally:
        store.close()


def test_builtin_default_agent_does_not_lock_existing_user_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    store = VibeAgentStore()
    try:
        created = store.create(name="opencode", backend="opencode")
        store.create(name="zz-fallback", backend="opencode")
        ensured = store.ensure_builtin_default_agent(backend="opencode")

        assert ensured.id == created.id
        assert ensured.source == "user"
        assert ensured.metadata == {}
        assert api.remove_vibe_agent("opencode")["ok"] is True
    finally:
        store.close()


def test_vibe_agent_import_reports_unreadable_file_as_client_error(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    missing_file = tmp_path / "missing-agent.md"

    with pytest.raises(ValueError, match="Unable to read or parse agent import file"):
        api.import_vibe_agents({"file": str(missing_file), "backend": "codex"})


def test_vibe_agent_import_rejects_non_markdown_direct_file(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    secret_file = tmp_path / "config.json"
    secret_file.write_text('{"token":"secret"}', encoding="utf-8")

    with pytest.raises(ValueError, match=r"Markdown \(\.md\) file"):
        api.import_vibe_agents({"file": str(secret_file), "backend": "codex"})


def test_vibe_agent_import_rejects_markdown_without_agent_frontmatter(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    notes_file = tmp_path / "private-notes.md"
    notes_file.write_text("# Private notes\n\nnon-agent content\n", encoding="utf-8")

    with pytest.raises(ValueError, match="frontmatter with a name field"):
        api.import_vibe_agents({"file": str(notes_file), "backend": "codex"})


def test_vibe_agent_import_allows_uppercase_markdown_extension(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    agent_file = tmp_path / "Reviewer.MD"
    agent_file.write_text("---\nname: reviewer\n---\nReview carefully.\n", encoding="utf-8")

    result = api.import_vibe_agents({"file": str(agent_file), "backend": "codex"})

    assert result["ok"] is True
    assert result["imported"][0]["name"] == "reviewer"


def test_vibe_agent_import_skips_invalid_global_agent_file(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    valid_file = tmp_path / "valid.md"
    invalid_file = tmp_path / "invalid.md"
    valid_file.write_text("---\nname: reviewer\n---\nReview carefully.\n", encoding="utf-8")
    invalid_file.write_text("---\nname: [broken\n---\n", encoding="utf-8")
    monkeypatch.setattr(
        api,
        "iter_global_agent_files",
        lambda source: [(invalid_file, "codex"), (valid_file, "codex")],
    )

    result = api.import_vibe_agents({"from": "codex", "all": True})

    assert result["ok"] is True
    assert [agent["name"] for agent in result["imported"]] == ["reviewer"]
    assert result["skipped"][0]["source_ref"] == str(invalid_file)
    assert result["skipped"][0]["reason"] == "invalid"
    assert "Unable to read or parse agent import file" in result["skipped"][0]["error"]


def test_vibe_agent_api_rejects_backend_update(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    api.create_vibe_agent({"name": "worker", "backend": "codex"})

    with pytest.raises(ValueError, match="backend is immutable"):
        api.update_vibe_agent("worker", {"backend": "claude"})
