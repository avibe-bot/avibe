"""Contract tests for the extracted ``vibe.cli_*`` subcommand modules.

Protects four invariants across all extracted subcommand domains:
1. Standalone importability with zero circular imports and lazy startup of ``vibe.cli``.
2. Backwards-compatible ``vibe.cli`` re-exports and exact callable/coroutine parity
   for every extracted ``cmd_*`` handler, ``_SERVICE_COMMANDS`` target, and helper seam.
3. Full ``build_parser()`` and ``--help`` construction across all extracted domains.
4. Dynamic monkeypatch seam preservation on ``vibe.cli`` across module boundaries.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from vibe import cli


EXTRACTED_MODULES = (
    "vibe.cli_show",
    "vibe.cli_task",
    "vibe.cli_watch",
    "vibe.cli_data_runs",
    "vibe.cli_agent",
    "vibe.cli_models",
    "vibe.cli_bot_project",
    "vibe.cli_session",
)

EXTRACTED_COMMANDS: dict[str, tuple[str, ...]] = {
    "vibe.cli_show": (
        "cmd_show",
        "cmd_show_list",
        "cmd_show_new",
        "cmd_show_path",
        "cmd_show_status",
        "cmd_show_update",
        "cmd_show_mark",
        "cmd_show_reply",
        "cmd_show_marks",
        "cmd_show_unmark",
        "cmd_show_event",
        "cmd_show_annotate",
    ),
    "vibe.cli_task": (
        "cmd_task_add",
        "cmd_task_list",
        "cmd_task_show",
        "cmd_task_set_enabled",
        "cmd_task_remove",
        "cmd_task_update",
        "cmd_task_run",
    ),
    "vibe.cli_watch": (
        "cmd_watch_add",
        "cmd_watch_list",
        "cmd_watch_show",
        "cmd_watch_set_enabled",
        "cmd_watch_update",
        "cmd_watch_remove",
    ),
    "vibe.cli_data_runs": (
        "cmd_data_retention",
        "cmd_data_slim",
        "cmd_data_skill_usage",
        "cmd_data_query",
        "cmd_data_cache",
        "cmd_runs_list",
        "cmd_runs_show",
        "cmd_runs_cancel",
    ),
    "vibe.cli_agent": (
        "cmd_agent_list",
        "cmd_agent_show",
        "cmd_agent_default",
        "cmd_agent_models",
        "cmd_agent_create",
        "cmd_agent_update",
        "cmd_agent_set_enabled",
        "cmd_agent_remove",
        "cmd_agent_import",
        "cmd_agent_run",
    ),
    "vibe.cli_models": ("cmd_models_list", "cmd_models_image", "cmd_models_read"),
    "vibe.cli_bot_project": (
        "cmd_bot_list",
        "cmd_bot_show",
        "cmd_bot_create",
        "cmd_bot_set",
        "cmd_bot_update",
        "cmd_bot_remove",
        "cmd_project_list",
        "cmd_project_show",
        "cmd_project_create",
        "cmd_project_update",
        "cmd_model_requests_list",
        "cmd_model_requests_show",
        "cmd_model_requests_export",
    ),
    "vibe.cli_session": (
        "cmd_session_list",
        "cmd_session_get",
        "cmd_session_send_now",
        "cmd_session_queue_list",
        "cmd_session_queue_remove",
        "cmd_session_models",
        "cmd_session_update",
    ),
}

EXTRACTED_HELPER_SEAMS: dict[str, tuple[str, ...]] = {
    "vibe.cli_show": (
        "_prewarm_show_page_session_best_effort",
        "_local_show_events_targets",
        "_local_show_events_url",
        "_reserve_dispatching_show_event",
        "_post_show_event_to_live_ui",
        "_resolve_show_event_after_ambiguous_live_timeout",
        "_post_show_mark_to_live_ui",
    ),
    "vibe.cli_task": (
        "_task_add",
        "_task_list_payload",
        "_task_set_enabled",
        "_task_remove",
        "_task_update",
        "_task_run",
    ),
    "vibe.cli_watch": (
        "_watch_recovery_entry_count",
        "_default_watch_startup_timeout_seconds",
        "_wait_for_watch_startup",
        "_watch_add",
        "_watch_list_payload",
        "_watch_set_enabled",
        "_watch_update",
        "_watch_remove",
    ),
    "vibe.cli_data_runs": (
        "_runs_list_payload",
        "_live_session_runtime_for_run",
        "_runs_cancel",
        "_print_data_retention_human",
    ),
    "vibe.cli_agent": (
        "_agent_models_current",
        "_catalog_mismatches",
        "_agent_value_warning_fields",
        "_new_session_model_overrides",
        "_validate_run_session_policy",
        "_resolve_run_cwd",
        "_reserve_forked_cli_session",
        "_enqueue_agent_run",
        "_wait_for_run_result",
    ),
    "vibe.cli_session": (
        "_session_row",
        "_session_list_payload",
        "_session_send_now",
        "_session_queue_remove",
        "_remote_hub_agent_reader",
        "_route_menu",
        "_with_removed_entries",
        "_menu_entry",
        "_check_session_route",
        "_session_update",
    ),
}

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_fresh_python(code: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{existing}" if existing else str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_cli_import_is_lazy_and_standalone_modules_have_no_circular_imports():
    """Importing ``vibe.cli`` does not eagerly load extracted subcommand modules,
    and each extracted module imports standalone without circular-import errors."""
    probe = _run_fresh_python(
        "import json, sys, vibe.cli; "
        f"mods = {list(EXTRACTED_MODULES)!r}; "
        "print(json.dumps([m for m in mods if m in sys.modules]))"
    )
    assert probe.returncode == 0, probe.stderr
    assert json.loads(probe.stdout.strip()) == []

    for mod_name in EXTRACTED_MODULES:
        standalone = _run_fresh_python(
            f"import importlib, sys; importlib.import_module({mod_name!r}); "
            "assert 'vibe.cli' not in sys.modules"
        )
        assert standalone.returncode == 0, f"{mod_name} failed standalone import: {standalone.stderr}"


@pytest.mark.parametrize(
    ("module_name", "symbol_names"),
    [
        *EXTRACTED_COMMANDS.items(),
        *EXTRACTED_HELPER_SEAMS.items(),
    ],
)
def test_vibe_cli_reexports_and_coroutine_parity(module_name: str, symbol_names: tuple[str, ...]):
    """Every extracted command and helper seam remains callable on ``vibe.cli``
    with matching parameter names and coroutine-function kind."""
    module = importlib.import_module(module_name)
    for name in symbol_names:
        cli_attr = getattr(cli, name)
        mod_attr = getattr(module, name)
        assert callable(cli_attr), f"vibe.cli.{name} must remain callable"
        assert callable(mod_attr), f"{module_name}.{name} must be callable"
        assert inspect.iscoroutinefunction(cli_attr) is inspect.iscoroutinefunction(mod_attr), name
        cli_params = list(inspect.signature(cli_attr).parameters)
        mod_params = list(inspect.signature(mod_attr).parameters)
        assert cli_params == mod_params, f"Signature mismatch for {name}: {cli_params} != {mod_params}"


@pytest.mark.parametrize(
    "argv",
    [
        ["show", "--help"],
        ["show", "list", "--help"],
        ["show", "path", "--help"],
        ["show", "status", "--help"],
        ["show", "update", "--help"],
        ["show", "mark", "--help"],
        ["show", "reply", "--help"],
        ["show", "marks", "--help"],
        ["show", "unmark", "--help"],
        ["show", "event", "--help"],
        ["show", "annotate", "--help"],
        ["task", "--help"],
        ["task", "add", "--help"],
        ["task", "list", "--help"],
        ["task", "show", "--help"],
        ["task", "pause", "--help"],
        ["task", "resume", "--help"],
        ["task", "remove", "--help"],
        ["task", "update", "--help"],
        ["task", "run", "--help"],
        ["watch", "--help"],
        ["watch", "add", "--help"],
        ["watch", "list", "--help"],
        ["watch", "show", "--help"],
        ["watch", "pause", "--help"],
        ["watch", "resume", "--help"],
        ["watch", "update", "--help"],
        ["watch", "remove", "--help"],
        ["data", "--help"],
        ["data", "retention", "--help"],
        ["data", "slim", "--help"],
        ["data", "skill-usage", "--help"],
        ["data", "query", "--help"],
        ["data", "cache", "--help"],
        ["runs", "--help"],
        ["runs", "list", "--help"],
        ["runs", "show", "--help"],
        ["runs", "cancel", "--help"],
        ["agent", "--help"],
        ["agent", "list", "--help"],
        ["agent", "show", "--help"],
        ["agent", "default", "--help"],
        ["agent", "models", "--help"],
        ["agent", "create", "--help"],
        ["agent", "update", "--help"],
        ["agent", "enable", "--help"],
        ["agent", "disable", "--help"],
        ["agent", "remove", "--help"],
        ["agent", "import", "--help"],
        ["agent", "run", "--help"],
        ["bot", "--help"],
        ["bot", "list", "--help"],
        ["bot", "show", "--help"],
        ["bot", "create", "--help"],
        ["bot", "set", "--help"],
        ["bot", "update", "--help"],
        ["bot", "remove", "--help"],
        ["project", "--help"],
        ["project", "list", "--help"],
        ["project", "show", "--help"],
        ["project", "create", "--help"],
        ["project", "update", "--help"],
        ["models", "--help"],
        ["models", "list", "--help"],
        ["models", "image", "--help"],
        ["models", "sources", "--help"],
        ["models", "routes", "--help"],
        ["models", "tools", "--help"],
        ["models", "quota", "--help"],
        ["models", "usage", "--help"],
        ["models", "status", "--help"],
        ["model-requests", "--help"],
        ["model-requests", "list", "--help"],
        ["model-requests", "show", "--help"],
        ["model-requests", "export", "--help"],
        ["session", "--help"],
        ["session", "list", "--help"],
        ["session", "get", "--help"],
        ["session", "queue", "--help"],
        ["session", "queue", "list", "--help"],
        ["session", "queue", "remove", "--help"],
        ["session", "send-now", "--help"],
        ["session", "update", "--help"],
        ["session", "models", "--help"],
    ],
)
def test_extracted_subcommand_help_renders(argv: list[str], capsys):
    parser = cli.build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(argv)
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "usage:" in captured.out


def test_monkeypatch_seams_preserved_across_extracted_modules(monkeypatch):
    """Patching helpers or command handlers on ``vibe.cli`` still intercepts calls
    executing inside the extracted ``vibe.cli_*`` modules."""
    # 1. cmd_show -> cli.cmd_show_list dispatch seam
    seen: list[str] = []
    monkeypatch.setattr(cli, "cmd_show_list", lambda args: (seen.append("show_list"), 7)[1])
    assert cli.cmd_show(SimpleNamespace(show_command="list")) == 7
    assert seen == ["show_list"]

    # 2. cmd_task_add / cmd_watch_add / cmd_runs_cancel -> cli._control_command seam
    ops: list[str] = []
    monkeypatch.setattr(cli, "_control_command", lambda op, args: (ops.append(op), 0)[1])
    assert cli.cmd_task_add(SimpleNamespace()) == 0
    assert cli.cmd_watch_add(SimpleNamespace()) == 0
    assert cli.cmd_runs_cancel(SimpleNamespace()) == 0
    assert ops == ["task.add", "watch.add", "runs.cancel"]

    # 3. _SERVICE_COMMANDS dynamic lookup on vibe.cli
    service_hits: list[str] = []
    monkeypatch.setattr(cli, "_task_add", lambda args, inv: (service_hits.append("task.add"), {"ok": True})[1])
    monkeypatch.setattr(cli, "_watch_add", lambda args, inv: (service_hits.append("watch.add"), {"ok": True})[1])
    monkeypatch.setattr(cli, "_runs_cancel", lambda args, inv: (service_hits.append("runs.cancel"), {"ok": True})[1])
    dummy_inv = cli._ServiceInvocation(caller_env={}, cwd="", stores=None)
    assert cli._SERVICE_COMMANDS["task.add"](SimpleNamespace(), dummy_inv) == {"ok": True}
    assert cli._SERVICE_COMMANDS["watch.add"](SimpleNamespace(), dummy_inv) == {"ok": True}
    assert cli._SERVICE_COMMANDS["runs.cancel"](SimpleNamespace(), dummy_inv) == {"ok": True}
    assert service_hits == ["task.add", "watch.add", "runs.cancel"]

    # 4. cli_show internal seam: _post_show_event_to_live_ui -> cli._local_show_events_url
    monkeypatch.setattr(cli, "_local_show_events_url", lambda session_id: None)
    assert cli._post_show_event_to_live_ui("ses_demo", {"type": "ping"}) is None

    # 5. cli_watch internal seam: _default_watch_startup_timeout_seconds reads cli constant
    monkeypatch.setattr(cli, "WATCH_STARTUP_JITTER_BUFFER_SECONDS", 42.0)
    timeout = cli._default_watch_startup_timeout_seconds(stable_running_seconds=1.0, recovery_entry_count=0)
    assert timeout >= 43.0

    # 6. cli_data_runs internal seam: cmd_runs_show -> cli._live_session_runtime_for_run
    fake_run = {"id": "run_1", "status": "running", "run_type": "agent_run"}
    fake_store = SimpleNamespace(get_run=lambda run_id: fake_run if run_id == "run_1" else None)
    captured_payloads: list[dict] = []
    monkeypatch.setattr(cli, "_resolve_caller_run_id", lambda args, **kw: ("run_1", None))
    monkeypatch.setattr(cli, "_task_request_store", lambda **kw: fake_store)
    monkeypatch.setattr(cli, "_cli_run_result_payload", lambda store, run, **kw: dict(run))
    monkeypatch.setattr(cli, "_live_session_runtime_for_run", lambda run: {"owner": "patched"})
    monkeypatch.setattr(cli, "_print_cli_payload", lambda kind, **fields: captured_payloads.append({"kind": kind, **fields}))
    assert cli.cmd_runs_show(SimpleNamespace(run_id="run_1", brief=False)) == 0
    assert captured_payloads[0]["run"]["session_runtime"] == {"owner": "patched"}

    # 7. Async seam preserved for _wait_for_watch_startup
    async def _fake_wait(*args, **kwargs):
        return ("ok", None)

    monkeypatch.setattr(cli, "_wait_for_watch_startup", _fake_wait)
    assert asyncio.run(cli._wait_for_watch_startup(None, None, "w_1")) == ("ok", None)


def test_monkeypatch_seams_preserved_for_agent_bot_project_and_session(monkeypatch, tmp_path):
    """Patching helpers on ``vibe.cli`` intercepts live execution inside
    ``vibe.cli_agent``, ``vibe.cli_bot_project``, and ``vibe.cli_session``."""
    # 1. cli_agent: cmd_agent_list -> cli._agent_store / cli._agent_payload / cli._print_cli_payload
    agent_payloads: list[dict] = []
    fake_agent = SimpleNamespace(name="demo", backend="claude", enabled=True, model="m1", reasoning_effort=None)
    monkeypatch.setattr(cli, "_agent_store", lambda *, read_only=False: SimpleNamespace(list_agents=lambda **kw: [fake_agent]))
    monkeypatch.setattr(cli, "_agent_payload", lambda agent, *, brief=False: {"name": agent.name, "brief": brief})
    monkeypatch.setattr(cli, "_print_cli_payload", lambda kind, **fields: agent_payloads.append({"kind": kind, **fields}))
    assert cli.cmd_agent_list(SimpleNamespace(backend=None, disabled=False, include_disabled=False, page=1, limit=20)) == 0
    assert agent_payloads[-1]["kind"] == "agents"
    assert agent_payloads[-1]["agents"] == [{"name": "demo", "brief": True}]

    # 2. cli_agent internal seam: _agent_value_warning_fields -> cli._catalog_mismatches
    monkeypatch.setattr(cli, "_catalog_mismatches", lambda backend, model, effort: (["patched mismatch"], False))
    warnings = cli._agent_value_warning_fields(fake_agent)
    assert warnings["warnings"] == ["patched mismatch"]

    # 3. cli_agent async seam: _wait_for_run_result -> cli.time / cli._cli_run_result_payload
    recorded_sync_acks: list[str] = []
    fake_run_store = SimpleNamespace(
        get_run=lambda run_id: {"id": run_id, "status": "succeeded"},
        record_sync_return=lambda run_id: recorded_sync_acks.append(run_id),
    )
    monkeypatch.setattr(cli, "_cli_run_result_payload", lambda store, run, **kw: {"id": run["id"], "via": "patched"})
    result = asyncio.run(cli._wait_for_run_result(fake_run_store, "run_42", wait_timeout=5.0))
    assert result == {"id": "run_42", "via": "patched"}
    assert recorded_sync_acks == ["run_42"]

    # 4. cli_bot_project: cmd_model_requests_list -> cli.paths / cli._print_cli_payload
    artifacts_dir = tmp_path / "model_requests"
    artifacts_dir.mkdir()
    monkeypatch.setattr(cli.paths, "get_model_request_artifacts_dir", lambda: artifacts_dir)
    assert cli.cmd_model_requests_list(SimpleNamespace(session_id=None, state=None, page=1, limit=20)) == 0
    assert agent_payloads[-1]["kind"] == "model_requests"
    assert agent_payloads[-1]["directory"] == str(artifacts_dir)

    # 5. cli_bot_project: cmd_bot_update error path -> cli._print_task_error
    bot_errors: list[Exception] = []
    monkeypatch.setattr(cli, "_print_task_error", lambda exc, **kw: bot_errors.append(exc))
    assert cli.cmd_bot_update(SimpleNamespace(handle="main", name=None, emoji=None, hue=None, clear_avatar=False)) == 1
    assert getattr(bot_errors[-1], "code", None) == "no_bot_changes"

    # 6. cli_bot_project: cmd_project_list -> cli._projects_cli_engine seam
    engine_calls: list[bool] = []

    class _BoomEngine:
        def connect(self):
            raise RuntimeError("patched_project_engine")

    monkeypatch.setattr(cli, "_projects_cli_engine", lambda *, read_only=False: (engine_calls.append(read_only), _BoomEngine())[1])
    assert cli.cmd_project_list(SimpleNamespace(page=1, limit=20)) == 1
    assert engine_calls == [True]
    assert "patched_project_engine" in str(bot_errors[-1])

    # 7. cli_session: cmd_session_{send_now,queue_remove,update} -> cli._control_command seam
    session_ops: list[str] = []
    monkeypatch.setattr(cli, "_control_command", lambda op, args: (session_ops.append(op), 0)[1])
    assert cli.cmd_session_send_now(SimpleNamespace()) == 0
    assert cli.cmd_session_queue_remove(SimpleNamespace()) == 0
    assert cli.cmd_session_update(SimpleNamespace()) == 0
    assert session_ops == ["session.send-now", "session.queue.remove", "session.update"]

    # 8. cli_session: _SERVICE_COMMANDS dynamic lookup on vibe.cli
    service_hits: list[str] = []
    monkeypatch.setattr(cli, "_session_update", lambda args, inv: (service_hits.append("session.update"), {"ok": True})[1])
    monkeypatch.setattr(cli, "_session_send_now", lambda args, inv: (service_hits.append("session.send-now"), {"ok": True})[1])
    monkeypatch.setattr(cli, "_session_queue_remove", lambda args, inv: (service_hits.append("session.queue.remove"), {"ok": True})[1])
    dummy_inv = cli._ServiceInvocation(caller_env={}, cwd="", stores=None)
    assert cli._SERVICE_COMMANDS["session.update"](SimpleNamespace(), dummy_inv) == {"ok": True}
    assert cli._SERVICE_COMMANDS["session.send-now"](SimpleNamespace(), dummy_inv) == {"ok": True}
    assert cli._SERVICE_COMMANDS["session.queue.remove"](SimpleNamespace(), dummy_inv) == {"ok": True}
    assert service_hits == ["session.update", "session.send-now", "session.queue.remove"]

    # 9. cli_session internal seams: _menu_entry -> cli._with_removed_entries & _check_session_route -> cli._menu_entry
    monkeypatch.setattr(cli, "_with_removed_entries", lambda menu: [{"value": "retired-m", "reasoning_efforts": ["high"]}])
    assert cli._menu_entry({"models": []}, "retired-m") == {"value": "retired-m", "reasoning_efforts": ["high"]}

    monkeypatch.setattr(cli, "_menu_entry", lambda menu, model: {"value": model, "reasoning_efforts": ["low"], "fast": True})
    writes, notes = cli._check_session_route(
        {"models": [], "authoritative": True},
        backend="vibey",
        current={"model": None, "reasoning_effort": None, "speed": "standard"},
        model="custom-m",
        reasoning_effort="low",
        speed="fast",
        menu_command="vibe session models",
        help_command="vibe session update --help",
    )
    assert writes == {"model": "custom-m", "reasoning_effort": "low", "speed": "fast"}
    assert notes == []
