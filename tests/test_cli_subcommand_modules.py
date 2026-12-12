"""Contract tests for the extracted ``vibe.cli_{show,task,watch,data_runs}`` modules.

Protects four invariants across the four extracted subcommand domains:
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
)

EXTRACTED_COMMANDS: dict[str, tuple[str, ...]] = {
    "vibe.cli_show": (
        "cmd_show",
        "cmd_show_list",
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
