"""Contract tests for the modularized ModelHubService layout.

Protects:
1. Cold standalone imports of ``config_store``, ``service_hosted_tools``,
   ``service_usage_probe``, and ``service`` without circular imports.
2. Re-export identity and ``ModelHubService`` MRO/method parity across mixins.
3. Dynamic ``core.handlers.model_hub.service.<attr>`` monkeypatch seam
   resolution inside extracted mixin methods (never frozen at import time).
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.handlers.model_hub import (
    config_store,
    service as service_module,
    service_hosted_tools,
    service_usage_probe,
)
from core.handlers.model_hub.service import ModelHubService


_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "module_name",
    (
        "core.handlers.model_hub.config_store",
        "core.handlers.model_hub.service_hosted_tools",
        "core.handlers.model_hub.service_usage_probe",
        "core.handlers.model_hub.service",
    ),
)
def test_model_hub_service_modules_import_standalone_without_cycles(module_name: str) -> None:
    env = {**os.environ, "PYTHONPATH": str(_ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run(
        [sys.executable, "-c", f"import {module_name}"],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_service_reexports_match_owning_submodules() -> None:
    config_store_exports = (
        "AttemptObserver",
        "CredentialCleanupUnsettledError",
        "EngineUnavailableError",
        "HandleSettlement",
        "HandleTerminationOrigin",
        "ModelHubConfigStore",
        "ModelHubError",
        "ResolvedInvocation",
        "UnavailableEngineAdapter",
        "V2ModelHubConfigStore",
        "_DiscoveryRetry",
        "_InvocationPlanChanged",
        "_InvocationUnsupported",
        "_RecoveryWindowClosed",
        "_file_identity",
        "turn_refusal",
    )
    for name in config_store_exports:
        assert getattr(service_module, name) is getattr(config_store, name), name

    hosted_exports = (
        "_ExecutorAttempt",
        "_HostedUpstreamCall",
        "_ModelHubHostedToolsMixin",
        "_cost_payload",
        "_executor_failure",
    )
    for name in hosted_exports:
        assert getattr(service_module, name) is getattr(service_hosted_tools, name), name

    usage_probe_exports = (
        "UserTestCall",
        "_ACCOUNT_QUOTA_WINDOWS",
        "_ModelHubUsageAndProbeMixin",
        "_QUOTA_PAUSE_REASONS",
        "_background_discovery_period",
        "_call_usage",
        "_paused_for_quota",
        "_project_opencode_public_models",
        "_quota_used_up",
        "_runtime_payload",
        "ensure_runtime_dependency",
        "load_opencode_public_models",
        "project_opencode_public_model",
        "runtime_dependency_payload",
    )
    for name in usage_probe_exports:
        assert getattr(service_module, name) is getattr(service_usage_probe, name), name


def test_model_hub_service_inherits_mixins_without_method_collisions() -> None:
    assert issubclass(ModelHubService, service_hosted_tools._ModelHubHostedToolsMixin)
    assert issubclass(ModelHubService, service_usage_probe._ModelHubUsageAndProbeMixin)

    hosted_methods = {
        name for name in service_hosted_tools._ModelHubHostedToolsMixin.__dict__ if not name.startswith("__")
    }
    usage_methods = {
        name for name in service_usage_probe._ModelHubUsageAndProbeMixin.__dict__ if not name.startswith("__")
    }
    own_methods = {name for name in ModelHubService.__dict__ if not name.startswith("__")}

    assert hosted_methods.isdisjoint(usage_methods)
    assert hosted_methods.isdisjoint(own_methods)
    assert usage_methods.isdisjoint(own_methods)

    expected_public_methods = (
        "hosted_evidence",
        "hosted_tools_status",
        "set_hosted_tool",
        "clear_hosted_refusals",
        "clear_source_evidence",
        "record_hosted_refusals",
        "record_hosted_success",
        "hosted_call_cost",
        "context_price_steps",
        "clear_service_cooldown",
        "run_hosted_tool",
        "source_filter_hooks",
        "source_filter_status",
        "source_filter_sessions",
        "set_source_filter",
        "generate_image",
        "freeze_turn_hosted_tools",
        "hosted_tools_for_hop",
        "usage_summary",
        "use_reset_card",
        "quota_summary",
        "balance_summary",
        "list_events",
        "held_notice_route",
        "route_waits_for_recovery",
        "held_trial_matches_route",
        "route_eligible_for_held_trial",
        "agent_chain",
        "agent_chains",
        "opencode_public_models",
        "probe_source",
        "probe_agent",
        "note_turn_mode",
        "get_turn_provenance",
        "get_model_provenance",
        "runtime_status",
        "runtime_install",
        "engine_status",
        "engine_operation",
        "runtime_ensure_dependency",
        "runtime_start",
        "runtime_stop",
        "migration_scan",
        "migration_apply",
    )
    for name in expected_public_methods:
        assert hasattr(ModelHubService, name), name


def test_extracted_mixins_resolve_service_monkeypatch_seams_dynamically(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Hosted tools seam: hosted_tool_spec patched on service_module
    seen_specs: list[object] = []

    def fake_hosted_tools_status(config, *, evidence, spec_for, **_kwargs):
        seen_specs.append(spec_for)
        return []

    sentinel_spec = object()
    monkeypatch.setattr(service_module, "hosted_tool_spec", sentinel_spec)
    monkeypatch.setattr(service_module, "hosted_tools_status", fake_hosted_tools_status)

    fake_hosted_self = SimpleNamespace(
        store=SimpleNamespace(load=lambda: object()),
        hosted_evidence=lambda: object(),
        _image_price=lambda *_a, **_k: None,
        search_reenable_trial_pending=lambda _sid: False,
        _search_visible_cooldown=lambda _sid, _svcid: None,
    )
    assert ModelHubService.hosted_tools_status(fake_hosted_self) == {"hosted_tools": []}
    assert seen_specs == [sentinel_spec]

    # 2. Usage/probe seam: get_cached_sqlite_engine patched on service_module
    engine_calls: list[str] = []

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def execute(self, _stmt):
            engine_calls.append("execute")

    class _FakeEngine:
        def begin(self):
            engine_calls.append("begin")
            return _FakeConn()

    monkeypatch.setattr(service_module, "get_cached_sqlite_engine", lambda: _FakeEngine())
    ModelHubService.note_turn_mode("turn_seam_test", "hub")
    assert engine_calls == ["begin", "execute"]

    # 3. Runtime recovery seam: recover_native_migration patched on service_module
    recovered: list[object] = []

    async def fake_recover(svc):
        recovered.append(svc)

    monkeypatch.setattr(service_module, "recover_native_migration", fake_recover)
    fake_runtime_self = SimpleNamespace(
        _runtime_resume_stopped=True,
        migration_blocked_backends=set(),
    )
    asyncio.run(ModelHubService.recover_runtime_intent(fake_runtime_self))
    assert recovered == [fake_runtime_self]
