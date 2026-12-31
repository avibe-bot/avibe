"""Tests for the stdlib-only fast CLI entrypoint and warm daemon dispatch."""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
import uvicorn

from core import control_ipc, internal_server
from core.caller_context import CALLER_CONTEXT_ENV_NAMES, CallerContext
from core.handlers.cli_requests import (
    FAST_CLI_VERSION,
    WarmCliStores,
    handle_fast_cli_dispatch,
    is_allowed_fast_cli_argv,
)
from storage.importer import ensure_sqlite_state
from storage.resource_access_service import (
    RESOURCE_USER_CONTEXT_METADATA_KEY,
    metadata_with_resource_user_context,
)
from vibe import _fast_cli, cli
from vibe.authorization import AuthorizationContext

REPO_ROOT = Path(__file__).resolve().parents[1]
_INSTANCE_ID = "inst-fast-cli"


def _pair_instance(*, instance_id: str = _INSTANCE_ID, instance_kind: str = "organization") -> None:
    from config.v2_config import V2Config
    from storage import remote_access_authorization_service as binding

    config = V2Config.default()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.instance_id = instance_id
    cloud.instance_kind = instance_kind
    cloud.instance_secret = "instance-secret"
    config.save()

    ensure_sqlite_state()
    started = binding.begin_instance_binding_transition(
        instance_id=instance_id,
        instance_kind=instance_kind,
    )
    assert binding.complete_instance_binding_transition(
        instance_id=instance_id,
        instance_kind=instance_kind,
        generation=started["generation"],
    )


def _remote_caller_env(role: str, *, session_id: str = "ses_fast_a") -> dict[str, str]:
    context = AuthorizationContext(
        instance_role=role,
        subject=f"{role}-subject",
        email=f"{role}@example.com",
        instance_id=_INSTANCE_ID,
        instance_kind="organization",
        instance_access_source="email",
        organization_id="org-1",
        organization_member_id="org-member",
        organization_role="member",
        is_remote=True,
    )
    snapshot = dict(metadata_with_resource_user_context({}, context)[RESOURCE_USER_CONTEXT_METADATA_KEY])
    return CallerContext(
        session_id=session_id,
        is_remote=True,
        resource_user_context=snapshot,
    ).to_env()


def _seed_state(home: Path) -> dict[str, str]:
    """Populate a realistic local SQLite state with sessions, tasks, watches, and runs."""
    from core.scheduled_tasks import ScheduledTaskStore, TaskExecutionRequest, TaskExecutionStore
    from core.watches import ManagedWatchStore
    from storage.db import get_cached_sqlite_engine
    from storage.models import agent_sessions
    from storage.settings_service import upsert_scope

    _pair_instance()
    now = "2026-12-08T10:00:00Z"
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_fast", now=now)
        for sid, title in (("ses_fast_a", "Session Alpha"), ("ses_fast_b", "Session Beta")):
            conn.execute(
                agent_sessions.insert().values(
                    id=sid,
                    scope_id=scope_id,
                    agent_id=f"agent_{sid}",
                    agent_name="vibey",
                    agent_backend="vibey",
                    agent_variant="default",
                    session_anchor=f"anc_{sid}",
                    native_session_id=f"nat_{sid}",
                    title=title,
                    status="active",
                    visibility="foreground",
                    agent_status="idle",
                    metadata_json="{}",
                    created_at=now,
                    updated_at=now,
                    last_active_at=now,
                )
            )

    task_store = ScheduledTaskStore()
    task_a = task_store.add_task(
        session_key="avibe::channel::ses_fast_a",
        session_id="ses_fast_a",
        name="Alpha task",
        prompt="Check alpha",
        schedule_type="cron",
        cron="0 * * * *",
        timezone_name="UTC",
    )
    task_b = task_store.add_task(
        session_key="avibe::channel::ses_fast_b",
        session_id="ses_fast_b",
        name="Beta task",
        prompt="Check beta",
        schedule_type="cron",
        cron="30 * * * *",
        timezone_name="UTC",
    )

    watch_store = ManagedWatchStore()
    watch_a = watch_store.add_watch(
        name="Alpha watch",
        session_key="avibe::channel::ses_fast_a",
        session_id="ses_fast_a",
        command=["true"],
        shell_command=None,
        prefix=None,
        cwd=str(home),
        mode="once",
        timeout_seconds=60.0,
        lifetime_timeout_seconds=0.0,
        retry_exit_codes=[75],
        retry_delay_seconds=30.0,
        post_to=None,
        deliver_key=None,
        message="Alpha fired",
    )
    watch_b = watch_store.add_watch(
        name="Beta watch",
        session_key="avibe::channel::ses_fast_b",
        session_id="ses_fast_b",
        command=["true"],
        shell_command=None,
        prefix=None,
        cwd=str(home),
        mode="once",
        timeout_seconds=60.0,
        lifetime_timeout_seconds=0.0,
        retry_exit_codes=[75],
        retry_delay_seconds=30.0,
        post_to=None,
        deliver_key=None,
        message="Beta fired",
    )

    exec_store = TaskExecutionStore()
    run_a = exec_store.enqueue(
        TaskExecutionRequest(
            id="run_fast_a",
            request_type="agent_run",
            session_key="avibe::channel::ses_fast_a",
            session_id="ses_fast_a",
            prompt="Run alpha",
            agent_name="vibey",
            agent_backend="vibey",
        )
    )
    run_b = exec_store.enqueue(
        TaskExecutionRequest(
            id="run_fast_b",
            request_type="agent_run",
            session_key="avibe::channel::ses_fast_b",
            session_id="ses_fast_b",
            prompt="Run beta",
            agent_name="vibey",
            agent_backend="vibey",
        )
    )
    return {
        "session_a": "ses_fast_a",
        "session_b": "ses_fast_b",
        "task_a": task_a.id,
        "task_b": task_b.id,
        "watch_a": watch_a.id,
        "watch_b": watch_b.id,
        "run_a": run_a.id,
        "run_b": run_b.id,
    }


class _LiveUdsServer:
    """Real local uvicorn internal_server on an owner-only POSIX Unix domain socket."""

    def __init__(self, socket_path: Path, *, earlier: bool = False, bridge: bool = False):
        self.socket_path = socket_path
        self.controller = MagicMock()
        self.controller.config = SimpleNamespace()
        self.controller.session_turns = None
        self.controller.computer_script_sessions = None
        self.controller.computer_script_interactions = None
        self.controller.computer_js_kernels = None
        self.controller.runtime_work_supervisor = None
        self.controller.cli_control_stores = WarmCliStores(self.controller)
        self._host = control_ipc.PosixUnixSocketHost(socket_path)
        self._bound = self._host.bind()
        if earlier:
            self.app = internal_server.create_app(self.controller)
        else:
            self.app = internal_server.create_app(
                self.controller, instance_id=self._host.instance_id, bearer_token=self._host.bearer_token
            )
            self._host.publish(self._bound)
        self._server = uvicorn.Server(
            uvicorn.Config(
                self.app,
                log_level="critical",
                lifespan="off",
                access_log=False,
                http=internal_server._unix_http_protocol() if bridge else "auto",
            )
        )
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        ready = threading.Event()

        def _run() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)

            async def _serve() -> None:
                task = loop.create_task(self._server.serve(sockets=[self._bound.listener]))
                while not self._server.started:
                    if task.done():
                        task.result()
                    await asyncio.sleep(0.01)
                ready.set()
                await task

            try:
                loop.run_until_complete(_serve())
            finally:
                loop.close()

        self._thread = threading.Thread(target=_run, daemon=True)
        self._thread.start()
        assert ready.wait(timeout=10.0), "live UDS internal_server failed to start"

    def stop(self) -> None:
        self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self.controller.cli_control_stores.close()
        self._host.cleanup(self._bound)


@pytest.fixture
def live_fast_daemon(monkeypatch, tmp_path):
    """Run a real local internal_server on a short POSIX UDS path against seeded tmp_path state."""
    if os.name != "posix" or not hasattr(socket, "AF_UNIX"):
        pytest.skip("POSIX AF_UNIX required")

    home = tmp_path / "avibe-home"
    home.mkdir(parents=True)
    monkeypatch.setenv("AVIBE_HOME", str(home))
    seeded = _seed_state(home)

    with tempfile.TemporaryDirectory(prefix="avibe-fc-") as sock_dir:
        sock_path = Path(sock_dir) / "dispatch.sock"
        monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(sock_path))
        server = _LiveUdsServer(sock_path)
        server.start()
        try:
            yield SimpleNamespace(home=home, socket_path=sock_path, server=server, seeded=seeded)
        finally:
            server.stop()


def _invoke_entry(monkeypatch, capsys, entry, argv: list[str], env_overrides: dict[str, str] | None = None):
    for key in CALLER_CONTEXT_ENV_NAMES:
        monkeypatch.delenv(key, raising=False)
    for key, value in (env_overrides or {}).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "argv", ["vibe", *argv])
    with pytest.raises(SystemExit) as exited:
        entry()
    captured = capsys.readouterr()
    code = exited.value.code if isinstance(exited.value.code, int) else (1 if exited.value.code else 0)
    return code, captured.out, captured.err


def test_supervisor_fast_path_requires_absent_caller_provenance():
    # PERMISSIONS-026: even help requires activation admission for a remote caller.
    script = """
import sys
from vibe._fast_cli import main
try:
    main()
finally:
    print('full_cli', 'vibe.cli' in sys.modules)
"""
    env = {k: v for k, v in os.environ.items() if k not in CALLER_CONTEXT_ENV_NAMES}
    env.pop(_fast_cli._NO_FAST_PATH_ENV, None)
    for markers, full, code in [
        ({}, False, 0),
        ({"AVIBE_CALLER_RESOURCE_CONTEXT": ""}, True, 0),
        ({"AVIBE_CALLER_REMOTE": "1", "AVIBE_CALLER_RESOURCE_CONTEXT": "{"}, True, 1),
        ({_fast_cli._NO_FAST_PATH_ENV: "1"}, True, 0),
    ]:
        result = subprocess.run(
            [sys.executable, "-c", script, "__restart-supervisor", "--help"],
            env={**env, **markers}, capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == code, result.stderr
        assert f"full_cli {full}" in result.stdout
        assert ("usage:" in result.stdout) == (code == 0)


def test_fast_cli_import_is_stdlib_only():
    """Importing vibe._fast_cli must stay stdlib-only and never drag in heavy runtime modules."""
    forbidden = [
        "sqlalchemy",
        "alembic",
        "pydantic",
        "httpx",
        "fastapi",
        "starlette",
        "uvicorn",
        "http.client",
        "vibe.cli",
    ]
    script = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        "import vibe._fast_cli\n"
        "loaded = sorted(sys.modules)\n"
        "print(json.dumps(loaded))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )
    loaded = set(json.loads(proc.stdout))
    leaked = [mod for mod in forbidden if mod in loaded or any(name.startswith(f"{mod}.") for name in loaded)]
    assert leaked == [], f"vibe._fast_cli imported forbidden modules: {leaked}"
    assert _fast_cli._CALLER_CONTEXT_ENV_NAMES == CALLER_CONTEXT_ENV_NAMES


@pytest.mark.parametrize(
    ("argv", "use_caller"),
    [
        (["--help"], False),
        (["-h"], False),
        (["who"], True),
        (["who", "--json"], True),
        (["who", "--all", "--json"], True),
        (["who", "--session-id", "ses_fast_a", "--json"], True),
        (["who", "--session-id", "missing_session"], True),
        (["who", "--all", "--session-id", "ses_fast_a"], True),
        (["watch", "list", "--global"], False),
        (["watch", "list"], True),
        (["watch", "list"], False),
        (["watch", "list", "--limit", "1"], True),
        (["watch", "list", "--bad-flag"], False),
        (["task", "list", "--global"], False),
        (["task", "list"], True),
        (["task", "list", "--include-finished"], True),
        (["task", "list", "--bad-flag"], False),
        (["runs", "list", "--global"], False),
        (["runs", "list", "--limit", "1"], True),
        (["runs", "list"], False),
        (["runs", "list", "--backend", "not_a_backend"], False),
        (["session", "list"], False),
        (["session", "list", "--type", "avibe", "--limit", "5"], False),
        (["session", "list", "--mine"], True),
        (["session", "list", "--mine"], False),
        (["session", "list", "--bad-flag"], False),
    ],
)
def test_fast_dispatch_matches_direct_cli_parity(live_fast_daemon, monkeypatch, capsys, argv, use_caller):
    """Fast daemon dispatch must produce byte-for-byte identical output and exit code to vibe.cli:main."""
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.delenv("TZ", raising=False)
    if argv[:1] == ["who"]:
        fixed_now = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)

        class _FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

        monkeypatch.setattr(cli, "datetime", _FixedDatetime)
    env = {"AVIBE_SESSION_ID": live_fast_daemon.seeded["session_a"]} if use_caller else {}

    expected_code, expected_out, expected_err = _invoke_entry(monkeypatch, capsys, cli.main, argv, env)

    # Guard that fast path actually hits the daemon and does NOT fall back to cli.main.
    monkeypatch.setattr(cli, "main", lambda: pytest.fail(f"fast path unexpectedly fell back for {argv}"))
    actual_code, actual_out, actual_err = _invoke_entry(monkeypatch, capsys, _fast_cli.main, argv, env)

    assert actual_code == expected_code
    assert actual_out == expected_out
    assert actual_err == expected_err


def test_who_bad_flag_falls_back_with_identical_output(live_fast_daemon, monkeypatch, capsys):
    """`vibe who` exit code 2 falls back to the local parser for older-service compatibility, with identical output."""
    monkeypatch.setenv("COLUMNS", "80")
    monkeypatch.delenv("TZ", raising=False)
    argv = ["who", "--bad-flag"]
    expected_code, expected_out, expected_err = _invoke_entry(monkeypatch, capsys, cli.main, argv, {})
    actual_code, actual_out, actual_err = _invoke_entry(monkeypatch, capsys, _fast_cli.main, argv, {})
    assert actual_code == expected_code == 2
    assert actual_out == expected_out
    assert actual_err == expected_err


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["agent", "run", "--message", "hi"],
        ["vault", "list"],
        ["config"],
        ["status"],
        ["who", "set", "hijack"],
        ["who", "--all", "set", "hijack"],
        ["who", "--", "set"],
        ["watch", "add", "--shell", "true"],
        ["task", "remove", "t1"],
        ["runs", "cancel", "r1"],
        ["session", "update", "--title", "x"],
        ["__restart-supervisor"],
    ],
)
async def test_dispatch_endpoint_rejects_non_allowlisted_commands(tmp_path, monkeypatch, argv):
    """POST /internal/cli/dispatch must reject every non-allowlisted command with HTTP 400."""
    home = tmp_path / "fast-home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("AVIBE_HOME", str(home))
    controller = MagicMock()
    controller.config = SimpleNamespace()
    app = internal_server.create_app(controller)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        resp = await client.post(
            "/internal/cli/dispatch",
            json={
                "version": FAST_CLI_VERSION,
                "argv": argv,
                "caller_env": {},
                "avibe_home": str(home),
            },
        )
    assert resp.status_code == 400
    body = resp.json()
    assert body["ok"] is False
    assert body["code"] in {"command_not_allowed", "invalid_request"}


@pytest.mark.asyncio
async def test_dispatch_endpoint_rejects_unknown_caller_env_and_oversized_body(tmp_path, monkeypatch):
    home = tmp_path / "fast-home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("AVIBE_HOME", str(home))
    controller = MagicMock()
    controller.config = SimpleNamespace()
    app = internal_server.create_app(controller)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        bad_env = await client.post(
            "/internal/cli/dispatch",
            json={
                "version": FAST_CLI_VERSION,
                "argv": ["who", "--json"],
                "caller_env": {"PATH": "/evil"},
                "avibe_home": str(home),
            },
        )
        assert bad_env.status_code == 400
        assert bad_env.json()["code"] == "invalid_request"

        oversized = await client.post(
            "/internal/cli/dispatch",
            content=b"{" + b" " * (70 * 1024) + b"}",
            headers={"Content-Type": "application/json"},
        )
        assert oversized.status_code == 413
        assert oversized.json()["code"] == "request_too_large"


@pytest.mark.parametrize(
    "argv",
    [
        ["watch", "list", "--global"],
        ["task", "list", "--global"],
        ["runs", "list", "--global"],
        ["who", "--json"],
        ["who", "--all"],
    ],
)
def test_remote_viewer_denial_returns_forbidden_without_fallback(live_fast_daemon, monkeypatch, capsys, argv):
    """A remote authorization denial from the daemon must stay denied and never fall back."""
    viewer_env = _remote_caller_env("viewer", session_id=live_fast_daemon.seeded["session_a"])
    expected_code, expected_out, expected_err = _invoke_entry(monkeypatch, capsys, cli.main, argv, viewer_env)
    assert expected_code == 1
    assert json.loads(expected_err)["code"] == "instance_access_forbidden"

    monkeypatch.setattr(cli, "main", lambda: pytest.fail("must not fall back after daemon authorization denial"))
    actual_code, actual_out, actual_err = _invoke_entry(monkeypatch, capsys, _fast_cli.main, argv, viewer_env)

    assert actual_code == 1
    assert actual_out == expected_out == ""
    assert actual_err == expected_err


def test_malformed_remote_caller_fails_closed_without_fallback(live_fast_daemon, monkeypatch, capsys):
    """Declared-remote caller with corrupt provenance must fail closed without falling back."""
    bad_remote = {
        "AVIBE_SESSION_ID": live_fast_daemon.seeded["session_a"],
        "AVIBE_CALLER_REMOTE": "1",
        "AVIBE_CALLER_RESOURCE_CONTEXT": "{not-valid-json",
    }
    monkeypatch.setattr(cli, "main", lambda: pytest.fail("must not fall back on failed-closed remote auth"))
    code, out, err = _invoke_entry(monkeypatch, capsys, _fast_cli.main, ["who", "--json"], bad_remote)
    assert code == 1
    assert out == ""
    assert json.loads(err)["code"] == "instance_access_forbidden"


def test_remote_viewer_admitted_on_viewer_commands(live_fast_daemon, monkeypatch, capsys):
    """Remote Viewer stays admitted for a viewer-floor command (session list) with exact parity."""
    fixed_now = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    viewer_env = _remote_caller_env("viewer", session_id=live_fast_daemon.seeded["session_a"])
    for argv in (["session", "list"],):
        monkeypatch.setattr(cli, "datetime", _FixedDatetime)
        expected_code, expected_out, expected_err = _invoke_entry(monkeypatch, capsys, cli.main, argv, viewer_env)
        assert expected_code == 0
        monkeypatch.setattr(cli, "main", lambda: pytest.fail(f"fast path fell back for {argv}"))
        actual_code, actual_out, actual_err = _invoke_entry(monkeypatch, capsys, _fast_cli.main, argv, viewer_env)
        assert (actual_code, actual_out, actual_err) == (expected_code, expected_out, expected_err)
        monkeypatch.undo()
        monkeypatch.setenv("AVIBE_HOME", str(live_fast_daemon.home))
        monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(live_fast_daemon.socket_path))


def test_mismatched_avibe_home_falls_back_to_target_home(live_fast_daemon, monkeypatch, tmp_path, capsys):
    """A caller targeting a different AVIBE_HOME must never read from the wrong instance's daemon."""
    other_home = tmp_path / "other-avibe-home"
    other_home.mkdir()

    # Keep VIBE_INTERNAL_DISPATCH_SOCKET pointing at live_fast_daemon (home A),
    # while overriding AVIBE_HOME to other_home (home B).
    monkeypatch.setenv("AVIBE_HOME", str(other_home))
    # Verify the server itself responds 409 home_mismatch.
    resp = _fast_cli._post_unix_json(
        str(live_fast_daemon.socket_path),
        "/internal/cli/dispatch",
        {
            "version": FAST_CLI_VERSION,
            "argv": ["session", "list"],
            "caller_env": {},
            "avibe_home": os.path.realpath(str(other_home)),
        },
    )
    assert resp is not None
    assert resp[0] == 409
    assert json.loads(resp[1])["code"] == "home_mismatch"

    # End-to-end: fast_cli.main() must fall back to cli.main on other_home (empty sessions),
    # NOT return live_fast_daemon's seeded sessions.
    code, out, err = _invoke_entry(monkeypatch, capsys, _fast_cli.main, ["session", "list"])
    assert code == 0, err
    payload = json.loads(out)
    assert payload["sessions"] == []


def test_missing_or_unsafe_socket_and_opt_out_fall_back_cleanly(live_fast_daemon, monkeypatch, tmp_path, capsys):
    """Missing socket, unsafe socket permissions/symlink, and AVIBE_CLI_NO_FAST_PATH fall back transparently."""
    fallback_calls: list[list[str]] = []

    def fake_full_main():
        fallback_calls.append(list(sys.argv[1:]))
        sys.exit(0)

    monkeypatch.setattr(cli, "main", fake_full_main)

    # 1. Opt-out env var
    monkeypatch.setenv("AVIBE_CLI_NO_FAST_PATH", "1")
    code, _, _ = _invoke_entry(monkeypatch, capsys, _fast_cli.main, ["who", "--json"])
    assert code == 0 and fallback_calls[-1] == ["who", "--json"]
    monkeypatch.delenv("AVIBE_CLI_NO_FAST_PATH")

    # 2. Missing socket
    monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(tmp_path / "missing.sock"))
    code, _, _ = _invoke_entry(monkeypatch, capsys, _fast_cli.main, ["watch", "list", "--global"])
    assert code == 0 and fallback_calls[-1] == ["watch", "list", "--global"]

    # 3. Symlink pointing to the real socket (must be refused by lstat check!)
    link = tmp_path / "link.sock"
    link.symlink_to(live_fast_daemon.socket_path)
    monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(link))
    code, _, _ = _invoke_entry(monkeypatch, capsys, _fast_cli.main, ["runs", "list", "--global"])
    assert code == 0 and fallback_calls[-1] == ["runs", "list", "--global"]

    # 4. Custom TZ on `who` falls back so local clock rendering matches caller TZ
    monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(live_fast_daemon.socket_path))
    monkeypatch.setenv("TZ", "America/New_York")
    code, _, _ = _invoke_entry(monkeypatch, capsys, _fast_cli.main, ["who"])
    assert code == 0 and fallback_calls[-1] == ["who"]
    monkeypatch.delenv("TZ")

    # 5. `who set` never takes the fast path
    code, _, _ = _invoke_entry(monkeypatch, capsys, _fast_cli.main, ["who", "set", "working"])
    assert code == 0 and fallback_calls[-1] == ["who", "set", "working"]


@pytest.mark.asyncio
async def test_concurrent_requests_isolate_caller_env_and_authority(live_fast_daemon):
    """Concurrent fast-dispatch calls must not leak caller_env, authority, or stdio across threads."""
    home = os.path.realpath(str(live_fast_daemon.home))
    viewer_env = _remote_caller_env("viewer", session_id=live_fast_daemon.seeded["session_a"])
    owner_env_a = {"AVIBE_SESSION_ID": live_fast_daemon.seeded["session_a"]}
    owner_env_b = {"AVIBE_SESSION_ID": live_fast_daemon.seeded["session_b"]}

    requests = [
        {
            "version": FAST_CLI_VERSION,
            "argv": ["watch", "list", "--global"],
            "caller_env": viewer_env,
            "avibe_home": home,
        },
        {
            "version": FAST_CLI_VERSION,
            "argv": ["watch", "list"],
            "caller_env": owner_env_a,
            "avibe_home": home,
        },
        {
            "version": FAST_CLI_VERSION,
            "argv": ["watch", "list"],
            "caller_env": owner_env_b,
            "avibe_home": home,
        },
        {
            "version": FAST_CLI_VERSION,
            "argv": ["watch", "list", "--bad-flag"],
            "caller_env": {},
            "avibe_home": home,
        },
    ]

    results = await asyncio.gather(
        *(handle_fast_cli_dispatch(live_fast_daemon.server.controller, req) for req in requests)
    )

    assert results[0][0] == 200 and results[0][1]["exit_code"] == 1
    assert json.loads(results[0][1]["stderr"])["code"] == "instance_access_forbidden"

    assert results[1][0] == 200 and results[1][1]["exit_code"] == 0
    defs_a = json.loads(results[1][1]["stdout"])["definitions"]
    assert [d["id"] for d in defs_a] == [live_fast_daemon.seeded["watch_a"]]

    assert results[2][0] == 200 and results[2][1]["exit_code"] == 0
    defs_b = json.loads(results[2][1]["stdout"])["definitions"]
    assert [d["id"] for d in defs_b] == [live_fast_daemon.seeded["watch_b"]]

    assert results[3][0] == 200 and results[3][1]["exit_code"] == 2
    assert json.loads(results[3][1]["stderr"])["code"] == "invalid_arguments"


def test_install_sh_recognizes_fast_cli_and_legacy_launchers(tmp_path):
    """install.sh is_avibe_launcher must recognize both vibe._fast_cli:main and legacy vibe.cli:main."""
    if os.name != "posix":
        pytest.skip("POSIX bash required")

    for name, import_line in (
        ("vibe_fast", "from vibe._fast_cli import main"),
        ("vibe_legacy", "from vibe.cli import main"),
    ):
        launcher = tmp_path / name
        launcher.write_text(
            f"#!/usr/bin/env python3\nimport sys\n{import_line}\nif __name__ == '__main__':\n    sys.exit(main())\n",
            encoding="utf-8",
        )
        launcher.chmod(0o755)
        proc = subprocess.run(
            [
                "bash",
                "-c",
                f'eval "$(sed -n "/^is_avibe_launcher()/,/^}}/p" "{REPO_ROOT / "install.sh"}")" && is_avibe_launcher "{launcher}"',
            ],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"is_avibe_launcher rejected {name}: {proc.stderr}"


@pytest.mark.skipif(os.name != "posix", reason="Unix socket")
@pytest.mark.asyncio
@pytest.mark.parametrize("earlier_client", [False, True])
async def test_turn_calls_cli_across_listener_renewal(tmp_path, monkeypatch, earlier_client):
    from tests.test_internal_server import MessageContext, _build_controller_double, dispatch_turn

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    seeded = _seed_state(tmp_path)
    sid = seeded["session_a"]
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "dispatch.sock"
        monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(path))
        monkeypatch.setenv("AVIBE_SESSION_ID", sid)
        server = _LiveUdsServer(path, earlier=True)
        server.start()
        seen = []

        async def handler(ctx, text):
            nonlocal server
            # Hold the same client process between calls to the two listeners.
            child = await asyncio.create_subprocess_exec(
                sys.executable,
                "-u",
                "-c",
                "import contextlib, io, json, sys\n"
                "from core import unix_control\n"
                "from vibe._fast_cli import _try_fast_dispatch as run\n"
                "if sys.argv[1] == 'earlier': unix_control.credentials = lambda path: None\n"
                "for _ in range(2):\n"
                "    with contextlib.redirect_stdout(io.StringIO()) as out:\n"
                "        code = run(['watch', 'list'])\n"
                "    assert code == 0\n"
                "    print(json.loads(out.getvalue())['definitions'][0]['id'])\n"
                "    input()\n",
                "earlier" if earlier_client else "current",
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            try:
                for index in range(2):
                    response = await asyncio.wait_for(child.stdout.readline(), 10)
                    seen.append(response.decode().strip())
                    if index == 0:
                        await asyncio.to_thread(server.stop)
                        server = _LiveUdsServer(path, bridge=earlier_client)
                        await asyncio.to_thread(server.start)
                    child.stdin.write(b"\n")
                    await child.stdin.drain()
                assert await asyncio.wait_for(child.wait(), 5) == 0
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
                controller.mark_turn_complete(ctx)

        controller = _build_controller_double(handler=handler)
        try:
            await dispatch_turn(
                controller, MessageContext(user_id="U", channel_id=sid, platform="avibe"), "watch list", on_chunk=None
            )
            assert seen == [seeded["watch_a"]] * 2
        finally:
            await asyncio.to_thread(server.stop)


def test_fast_dispatch_subprocess_end_to_end(live_fast_daemon):
    """Real cold Python subprocess invoking vibe._fast_cli:main matches vibe.cli:main and runs fast."""
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT),
        "AVIBE_HOME": str(live_fast_daemon.home),
        "VIBE_INTERNAL_DISPATCH_SOCKET": str(live_fast_daemon.socket_path),
        "AVIBE_SESSION_ID": live_fast_daemon.seeded["session_a"],
    }
    env.pop("AVIBE_CLI_NO_FAST_PATH", None)
    env.pop("TZ", None)

    fast_cmd = [sys.executable, "-c", "from vibe._fast_cli import main; main()", "watch", "list"]
    direct_cmd = [sys.executable, "-c", "from vibe.cli import main; main()", "watch", "list"]

    # Warm one call to prime daemon caches, then compare.
    warm = subprocess.run(fast_cmd, env=env, capture_output=True, text=True, check=True)
    direct = subprocess.run(direct_cmd, env=env, capture_output=True, text=True, check=True)
    assert warm.stdout == direct.stdout
    assert warm.stderr == direct.stderr

    t0 = time.perf_counter()
    fast_timed = subprocess.run(fast_cmd, env=env, capture_output=True, text=True, check=True)
    fast_ms = (time.perf_counter() - t0) * 1000.0
    assert fast_timed.stdout == direct.stdout
    # Generous upper bound for CI runners while confirming cold subprocess stays fast.
    assert fast_ms < 500.0, f"fast CLI subprocess took {fast_ms:.1f} ms"


def test_vibe_argument_parser_get_formatter_accepts_python315_file_kwarg():
    """Python 3.15 argparse.ArgumentParser.print_help passes file= to _get_formatter."""
    parser = cli.VibeArgumentParser(prog="vibe")
    with cli._capture_parser_io(terminal_columns=90):
        captured = parser._get_formatter(file=sys.stdout)
        assert captured._width == 88

    # Outside capture, passing file= only succeeds when stdlib accepts it (Python 3.15+),
    # and calling with zero args must always work across all Python versions.
    plain = parser._get_formatter()
    assert plain._prog == "vibe"


@pytest.mark.parametrize(
    ("argv", "expected_fields", "expected_fast"),
    [
        (["who", "add", "qa@harbor", "--say", "why"], {"who_command": "add", "address": "qa@harbor", "say": "why"}, False),
        (["who", "remove", "qa@harbor"], {"who_command": "remove", "address": "qa@harbor"}, False),
        (["who", "set", "busy"], {"who_command": "set", "line": "busy"}, False),
        (["who", "product"], {"who_command": None, "address": "product"}, True),
    ],
)
def test_who_subcommands_and_address_parsing_and_fast_path_selectors(
    monkeypatch, argv, expected_fields, expected_fast,
):
    monkeypatch.delenv("TZ", raising=False)
    parsed = cli.build_parser().parse_args(argv)
    got = {
        key: value
        for key, value in vars(parsed).items()
        if key in ("who_command", "address", "say", "line")
    }
    assert got == expected_fields
    assert _fast_cli._is_fast_path_argv(argv) is expected_fast
    assert is_allowed_fast_cli_argv(argv) is expected_fast


@pytest.mark.parametrize("asked_by,terminal,encoding", [("an Agent", False, "utf-8"), ("an Agent", True, "cp1252"), ("a person", False, "cp1252")])
def test_an_agents_command_answers_in_utf8_on_windows(monkeypatch, asked_by, terminal, encoding):
    """Python writes a pipe in the ANSI code page there: the emoji stood on the message, and the command failed at saying so."""

    streams = [io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict") for _ in range(2)]
    for name, stream in zip(("stdout", "stderr"), streams, strict=True):
        stream.isatty = lambda: terminal
        monkeypatch.setattr(sys, name, stream)
    for name in _fast_cli._CALLER_CONTEXT_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    environ = {**os.environ, **({"AVIBE_SESSION_ID": "sesabc1234567"} if asked_by == "an Agent" else {})}
    monkeypatch.setattr(_fast_cli, "os", SimpleNamespace(name="nt", environ=environ))
    monkeypatch.setattr(_fast_cli, "_fast_path_disabled", lambda: True)
    monkeypatch.setattr(sys, "argv", ["vibe", "version"])
    monkeypatch.setattr("vibe.cli.main", lambda: 0)
    assert _fast_cli.main() == 0
    assert [stream.encoding for stream in streams] == [encoding] * 2
