"""Snapshot test for ``vibe agent run --json`` output schema.

The accept payload is one ``run`` object: what Avibe resolved for the caller
(the Run id, its Session, scope and visibility). ``no_reply`` exposes the reply
policy when set; failure-only callback routes remain internal.

This test pins the **keys** in the ``agent_run`` envelope. Values like
run ids and session ids are non-deterministic so we check key presence /
types instead of exact strings.
"""

from __future__ import annotations

import config.v2_config
import core.scheduled_tasks
import core.vibe_agents


import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import vibe.cli as cli

pytestmark = pytest.mark.usefixtures("in_process_cli_control")


def _parse_agent_run(argv: list[str]):
    parser = cli.build_parser()
    return parser.parse_args(["agent", "run", *argv])


@pytest.fixture(autouse=True)
def _clear_caller_env(monkeypatch):
    for key in (
        "AVIBE_SESSION_ID",
        "AVIBE_RUN_ID",
        "AVIBE_CALLER_SOURCE",
        "AVIBE_CALLER_BACKEND",
        "AVIBE_NATIVE_SESSION_ID",
    ):
        monkeypatch.delenv(key, raising=False)


_EXPECTED_KEYS = {"schema_version", "ok", "kind", "run"}

_EXPECTED_RUN_KEYS_QUEUED = {
    "id",
    "status",
    "run_type",
    "agent_name",
    "session_id",
    "visibility",
}


def test_agent_run_default_async_envelope_schema(tmp_path: Path, capsys) -> None:
    """Locks the top-level keys + nested ``run`` keys for the default async path
    (the synchronous path adds the resolved result fields after
    ``_wait_for_run_result``, so they're tested via existing wait-flow
    coverage).
    """

    db_path = tmp_path / "state" / "vibe.sqlite"
    agent_store = core.vibe_agents.VibeAgentStore(db_path)
    agent_store.create(name="worker", backend="codex")
    request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
    args = _parse_agent_run(["--agent", "worker", "--no-callback", "--message", "hi"])

    with (
        patch("vibe.cli._agent_store", return_value=agent_store),
        patch("vibe.cli._task_request_store", return_value=request_store),
        patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        patch("vibe.cli._primary_platform", return_value="slack"),
    ):
        result = cli.cmd_agent_run(args)

    assert result == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out or captured.err)
    # Envelope shape — these are the public keys that downstream tooling
    # parses; any rename / drop is a breaking change.
    assert set(payload.keys()) == _EXPECTED_KEYS, (
        f"agent_run envelope keys drifted: {set(payload.keys()) ^ _EXPECTED_KEYS}"
    )
    assert payload["schema_version"] == 1
    assert payload["ok"] is True
    assert payload["kind"] == "agent_run"

    run = payload["run"]
    assert set(run.keys()) == _EXPECTED_RUN_KEYS_QUEUED, (
        f"run sub-payload keys drifted: {set(run.keys()) ^ _EXPECTED_RUN_KEYS_QUEUED}"
    )
    assert run["status"] == "queued"
    assert run["run_type"] == "agent_run"
    assert run["agent_name"] == "worker"
    stored = request_store.get_run(run["id"])
    assert stored is not None and stored["source_kind"] == "cli"


def test_agent_run_close_after_is_persisted_for_new_session(
    tmp_path: Path,
    capsys,
) -> None:
    db_path = tmp_path / "state" / "vibe.sqlite"
    agent_store = core.vibe_agents.VibeAgentStore(db_path)
    agent_store.create(name="worker", backend="codex")
    request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
    args = _parse_agent_run(
        ["--agent", "worker", "--close-after", "--no-callback", "--message", "hi"]
    )

    with (
        patch("vibe.cli._agent_store", return_value=agent_store),
        patch("vibe.cli._task_request_store", return_value=request_store),
        patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        patch("vibe.cli._primary_platform", return_value="slack"),
    ):
        result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    stored = request_store.get_run(payload["run"]["id"])
    assert stored is not None
    assert stored["metadata"]["close_after"] is True


def test_agent_run_close_after_rejects_existing_session() -> None:
    args = _parse_agent_run(
        ["--agent", "worker", "--session-id", "ses_existing", "--close-after", "--message", "hi"]
    )

    with pytest.raises(cli.TaskCliError) as exc_info:
        cli._validate_run_session_policy(args, help_command="vibe agent run --help")

    # The flag is validated after the target is resolved in cmd_agent_run; the
    # parser still exposes it as a normal boolean for callers that inspect args.
    assert args.close_after is True


def test_agent_run_releases_reserved_session_when_guarded_enqueue_loses(
    tmp_path: Path,
    capsys,
) -> None:
    from sqlalchemy import func, select

    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import agent_runs, agent_sessions

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        agent_store.create(name="fallback", backend="codex")
        agent_store.set_default_agent_name("fallback")
        request_store = core.scheduled_tasks.TaskExecutionStore()
        original_enqueue = request_store.enqueue_agent_run
        args = _parse_agent_run(
            ["--agent", "worker", "--no-callback", "--message", "hi"]
        )

        def _archive_before_guarded_enqueue(**kwargs):
            archived = agent_store.archive("worker")
            assert archived is not None
            return original_enqueue(**kwargs)

        try:
            with (
                patch("vibe.cli._agent_store", return_value=agent_store),
                patch("vibe.cli._task_request_store", return_value=request_store),
                patch.object(
                    request_store,
                    "enqueue_agent_run",
                    side_effect=_archive_before_guarded_enqueue,
                ),
                patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
                patch("vibe.cli._primary_platform", return_value="slack"),
            ):
                result = cli.cmd_agent_run(args)

            engine = create_sqlite_engine(db_path)
            try:
                with engine.connect() as conn:
                    session_count = conn.execute(
                        select(func.count()).select_from(agent_sessions)
                    ).scalar_one()
                    run_count = conn.execute(
                        select(func.count()).select_from(agent_runs)
                    ).scalar_one()
            finally:
                engine.dispose()
        finally:
            if request_store.sqlite_backend is not None:
                request_store.sqlite_backend.close()
            agent_store.close()

    assert result == 1
    payload = json.loads(capsys.readouterr().err)
    assert "archived, disabled, renamed, or replaced" in payload["error"]
    assert session_count == 0
    assert run_count == 0


def test_agent_run_explicit_async_flag_remains_compatible(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "state" / "vibe.sqlite"
    agent_store = core.vibe_agents.VibeAgentStore(db_path)
    agent_store.create(name="worker", backend="codex")
    request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
    args = _parse_agent_run(["--agent", "worker", "--no-callback", "--message", "hi"])

    with (
        patch("vibe.cli._agent_store", return_value=agent_store),
        patch("vibe.cli._task_request_store", return_value=request_store),
        patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        patch("vibe.cli._primary_platform", return_value="slack"),
    ):
        result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run"]["status"] == "queued"


def test_agent_run_async_accepts_but_ignores_callback_session_id(tmp_path: Path, capsys) -> None:
    from core.services import sessions as sessions_service
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import scope_settings
    from storage.settings_service import upsert_scope

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        engine = create_sqlite_engine(db_path)
        with engine.begin() as conn:
            scope_id = upsert_scope(
                conn,
                platform="avibe",
                scope_type="project",
                native_id="proj_callback",
                now="2026-06-10T00:00:00Z",
            )
            conn.execute(
                scope_settings.insert().values(
                    scope_id=scope_id,
                    enabled=1,
                    role=None,
                    workdir=str(tmp_path),
                    agent_name=None,
                    agent_backend=None,
                    agent_variant=None,
                    model=None,
                    reasoning_effort=None,
                    require_mention=None,
                    settings_version=1,
                    settings_json="{}",
                    created_at="2026-06-10T00:00:00Z",
                    updated_at="2026-06-10T00:00:00Z",
                )
            )
            callback_session = sessions_service.create_session(
                conn,
                scope_id=scope_id,
                agent_backend="codex",
                agent_name="worker",
            )
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(
            [
                "--agent",
                "worker",
                "--callback-session-id",
                callback_session["id"],
                "--message",
                "hi",
            ]
        )

        with (
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
            patch("vibe.cli._primary_platform", return_value="slack"),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert len(captured.err.splitlines()) == 1 and "deprecated" in captured.err
    assert "callback_session_id" not in payload["run"]
    stored = request_store.get_run(payload["run"]["id"])
    assert stored is not None
    assert stored["callback_session_id"] is None
    assert stored["callback_status"] is None


def test_agent_run_outside_an_agent_shell_needs_no_callback_policy(tmp_path: Path, capsys) -> None:
    """bots.md D4 (2026-11-03): no run gets a callback unless it asks, so a terminal needs no callback flag."""
    from storage.importer import ensure_sqlite_state

    db_path = tmp_path / "state" / "vibe.sqlite"
    with patch.dict("os.environ", {"AVIBE_HOME": str(tmp_path)}):
        ensure_sqlite_state()
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(["--agent", "worker", "--message", "hi"])

        with (
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
            patch("vibe.cli._primary_platform", return_value="slack"),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert "callback_session_id" not in payload["run"]
    stored = request_store.get_run(payload["run"]["id"])
    assert (stored["callback_session_id"], stored["callback_status"]) == (None, None)


def test_agent_run_callback_returns_to_the_caller_from_env(tmp_path: Path, capsys) -> None:
    from core.services import sessions as sessions_service
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import scope_settings
    from storage.settings_service import upsert_scope

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        engine = create_sqlite_engine(db_path)
        with engine.begin() as conn:
            scope_id = upsert_scope(
                conn,
                platform="avibe",
                scope_type="project",
                native_id="proj_caller",
                now="2026-06-10T00:00:00Z",
            )
            conn.execute(
                scope_settings.insert().values(
                    scope_id=scope_id,
                    enabled=1,
                    role=None,
                    workdir=str(tmp_path),
                    agent_name=None,
                    agent_backend=None,
                    agent_variant=None,
                    model=None,
                    reasoning_effort=None,
                    require_mention=None,
                    settings_version=1,
                    settings_json="{}",
                    created_at="2026-06-10T00:00:00Z",
                    updated_at="2026-06-10T00:00:00Z",
                )
            )
            caller_session = sessions_service.create_session(
                conn,
                scope_id=scope_id,
                agent_backend="codex",
                agent_name="caller",
            )
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(["--agent", "worker", "--callback", "--message", "hi"])

        with (
            patch.dict(
                "os.environ",
                {
                    "AVIBE_SESSION_ID": caller_session["id"],
                    "AVIBE_RUN_ID": "run-parent",
                    "AVIBE_CALLER_SOURCE": "agent_run",
                    "AVIBE_CALLER_BACKEND": "codex",
                    "AVIBE_NATIVE_SESSION_ID": "thread-caller",
                },
            ),
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
            patch("vibe.cli._primary_platform", return_value="slack"),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert "callback_session_id" not in payload["run"]
    # The old flag promises no final callback; only the internal failure route remains.
    assert "callback_notice" not in payload
    stored = request_store.get_run(payload["run"]["id"])
    assert stored is not None
    assert stored["callback_session_id"] == caller_session["id"]
    assert stored["metadata"]["callback_mode"] == "failure"
    assert stored["source_kind"] == "agent"
    assert stored["source_actor"] == caller_session["id"]
    assert stored["parent_run_id"] == "run-parent"
    assert stored["metadata"]["caller_context"]["session_id"] == caller_session["id"]


def test_agent_run_existing_session_defaults_to_p1_steer(
    tmp_path: Path,
    capsys,
) -> None:
    from core.services import sessions as sessions_service
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import scope_settings
    from storage.settings_service import upsert_scope

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        engine = create_sqlite_engine(db_path)
        with engine.begin() as conn:
            scope_id = upsert_scope(
                conn,
                platform="avibe",
                scope_type="project",
                native_id="proj_send_now",
                now="2026-07-30T00:00:00Z",
            )
            conn.execute(
                scope_settings.insert().values(
                    scope_id=scope_id,
                    enabled=1,
                    role=None,
                    workdir=str(tmp_path),
                    agent_name=None,
                    agent_backend=None,
                    agent_variant=None,
                    model=None,
                    reasoning_effort=None,
                    require_mention=None,
                    settings_version=1,
                    settings_json="{}",
                    created_at="2026-07-30T00:00:00Z",
                    updated_at="2026-07-30T00:00:00Z",
                )
            )
            session_id = sessions_service.create_session(
                conn,
                scope_id=scope_id,
                agent_backend="codex",
                agent_name="worker",
                model="gpt-5.2", reasoning_effort="low",
            )["id"]
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex", model="gpt-5.1", reasoning_effort="high")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(
            [
                "--session-id",
                session_id,
                "--no-callback",
                "--message",
                "apply this correction",
            ]
        )

        with (
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    stored = request_store.get_run(payload["run"]["id"])
    assert stored is not None
    assert stored["session_id"] == session_id
    assert (stored["model"], stored["reasoning_effort"]) == (None, None)
    assert stored["metadata"]["delivery_intent"] == "steer"


def test_agent_run_queue_persists_explicit_p3_intent(
    tmp_path: Path,
    capsys,
) -> None:
    from core.services import sessions as sessions_service
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import scope_settings
    from storage.settings_service import upsert_scope

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        engine = create_sqlite_engine(db_path)
        with engine.begin() as conn:
            scope_id = upsert_scope(
                conn,
                platform="avibe",
                scope_type="project",
                native_id="proj_queue",
                now="2026-08-02T00:00:00Z",
            )
            conn.execute(
                scope_settings.insert().values(
                    scope_id=scope_id,
                    enabled=1,
                    role=None,
                    workdir=str(tmp_path),
                    agent_name=None,
                    agent_backend=None,
                    agent_variant=None,
                    model=None,
                    reasoning_effort=None,
                    require_mention=None,
                    settings_version=1,
                    settings_json="{}",
                    created_at="2026-08-02T00:00:00Z",
                    updated_at="2026-08-02T00:00:00Z",
                )
            )
            session_id = sessions_service.create_session(
                conn,
                scope_id=scope_id,
                agent_backend="codex",
                agent_name="worker",
            )["id"]
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(
            [
                "--session-id",
                session_id,
                "--queue",
                "--no-callback",
                "--message",
                "finish current work first",
            ]
        )

        with (
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    stored = request_store.get_run(payload["run"]["id"])
    assert stored is not None
    assert stored["metadata"]["delivery_intent"] == "queue"


def test_agent_run_steers_an_im_backed_session_by_default(
    tmp_path: Path,
    capsys,
) -> None:
    from core.services import sessions as sessions_service
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import scope_settings
    from storage.settings_service import upsert_scope

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state(primary_platform="slack")
        db_path = state_home / "state" / "vibe.sqlite"
        engine = create_sqlite_engine(db_path)
        with engine.begin() as conn:
            scope_id = upsert_scope(
                conn,
                platform="slack",
                scope_type="channel",
                native_id="C_SEND_NOW",
                now="2026-07-30T00:00:00Z",
            )
            conn.execute(
                scope_settings.insert().values(
                    scope_id=scope_id,
                    enabled=1,
                    role=None,
                    workdir=str(tmp_path),
                    agent_name=None,
                    agent_backend=None,
                    agent_variant=None,
                    model=None,
                    reasoning_effort=None,
                    require_mention=None,
                    settings_version=1,
                    settings_json="{}",
                    created_at="2026-07-30T00:00:00Z",
                    updated_at="2026-07-30T00:00:00Z",
                )
            )
            session = sessions_service.create_session(
                conn,
                scope_id=scope_id,
                agent_backend="codex",
                agent_name="worker",
            )
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(
            [
                "--agent",
                "worker",
                "--session-id",
                session["id"],
                "--no-callback",
                "--message",
                "steer this",
            ]
        )

        with (
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run"]["session_id"] == session["id"]
    stored = request_store.get_run(payload["run"]["id"])
    assert stored is not None
    assert stored["metadata"]["delivery_intent"] == "steer"


def test_agent_run_async_self_target_callback_is_not_duplicated(
    tmp_path: Path, capsys
) -> None:
    from core.services import sessions as sessions_service
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import scope_settings
    from storage.settings_service import upsert_scope

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        engine = create_sqlite_engine(db_path)
        with engine.begin() as conn:
            scope_id = upsert_scope(
                conn,
                platform="avibe",
                scope_type="project",
                native_id="proj_caller",
                now="2026-06-10T00:00:00Z",
            )
            conn.execute(
                scope_settings.insert().values(
                    scope_id=scope_id,
                    enabled=1,
                    role=None,
                    workdir=str(tmp_path),
                    agent_name=None,
                    agent_backend=None,
                    agent_variant=None,
                    model=None,
                    reasoning_effort=None,
                    require_mention=None,
                    settings_version=1,
                    settings_json="{}",
                    created_at="2026-06-10T00:00:00Z",
                    updated_at="2026-06-10T00:00:00Z",
                )
            )
            caller_session = sessions_service.create_session(
                conn,
                scope_id=scope_id,
                agent_backend="codex",
                agent_name="caller",
            )
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="caller", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(["--session-id", caller_session["id"], "--callback", "--message", "hi"])

        with (
            patch.dict(
                "os.environ",
                {
                    "AVIBE_SESSION_ID": caller_session["id"],
                    "AVIBE_RUN_ID": "run-parent",
                    "AVIBE_CALLER_SOURCE": "agent_run",
                    "AVIBE_CALLER_BACKEND": "codex",
                },
            ),
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert "callback_session_id" not in payload["run"]
    assert "callback_notice" not in payload
    stored = request_store.get_run(payload["run"]["id"])
    assert stored is not None
    assert stored["callback_session_id"] is None
    assert stored["callback_status"] is None


def test_agent_run_sync_self_target_detach_callback_is_not_duplicated(
    tmp_path: Path, capsys
) -> None:
    from core.services import sessions as sessions_service
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import scope_settings
    from storage.settings_service import upsert_scope

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        engine = create_sqlite_engine(db_path)
        with engine.begin() as conn:
            scope_id = upsert_scope(
                conn,
                platform="avibe",
                scope_type="project",
                native_id="proj_caller",
                now="2026-06-10T00:00:00Z",
            )
            conn.execute(
                scope_settings.insert().values(
                    scope_id=scope_id,
                    enabled=1,
                    role=None,
                    workdir=str(tmp_path),
                    agent_name=None,
                    agent_backend=None,
                    agent_variant=None,
                    model=None,
                    reasoning_effort=None,
                    require_mention=None,
                    settings_version=1,
                    settings_json="{}",
                    created_at="2026-06-10T00:00:00Z",
                    updated_at="2026-06-10T00:00:00Z",
                )
            )
            caller_session = sessions_service.create_session(
                conn,
                scope_id=scope_id,
                agent_backend="codex",
                agent_name="caller",
            )
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="caller", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(["--session-id", caller_session["id"], "--callback", "--sync", "--message", "hi"])

        with (
            patch.dict(
                "os.environ",
                {
                    "AVIBE_SESSION_ID": caller_session["id"],
                    "AVIBE_RUN_ID": "run-parent",
                    "AVIBE_CALLER_SOURCE": "agent_run",
                    "AVIBE_CALLER_BACKEND": "codex",
                },
            ),
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
            patch(
                "vibe.cli._wait_for_run_result",
                side_effect=lambda _store, run_id, **_kwargs: {
                    "id": run_id,
                    "status": "running",
                    "wait_state": "detached",
                    "handoff_reason": "wait_limit_reached",
                },
            ),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert "callback_session_id" not in payload["run"]
    assert "callback_notice" not in payload
    assert payload["run"].get("callback_status") is None
    stored = request_store.get_run(payload["run"]["id"])
    assert stored is not None
    assert stored["callback_session_id"] is None
    assert stored["callback_status"] is None


def test_agent_run_callback_session_records_sync_route(tmp_path: Path, capsys) -> None:
    from core.services import sessions as sessions_service
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import scope_settings
    from storage.settings_service import upsert_scope

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        engine = create_sqlite_engine(db_path)
        with engine.begin() as conn:
            scope_id = upsert_scope(
                conn,
                platform="avibe",
                scope_type="project",
                native_id="proj_callback_sync",
                now="2026-06-10T00:00:00Z",
            )
            conn.execute(
                scope_settings.insert().values(
                    scope_id=scope_id,
                    enabled=1,
                    role=None,
                    workdir=str(tmp_path),
                    agent_name=None,
                    agent_backend=None,
                    agent_variant=None,
                    model=None,
                    reasoning_effort=None,
                    require_mention=None,
                    settings_version=1,
                    settings_json="{}",
                    created_at="2026-06-10T00:00:00Z",
                    updated_at="2026-06-10T00:00:00Z",
                )
            )
            callback_session = sessions_service.create_session(
                conn,
                scope_id=scope_id,
                agent_backend="codex",
                agent_name="worker",
            )
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(["--agent", "worker", "--sync", "--callback-session-id", callback_session["id"], "--message", "hi"])

        with (
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
            patch("vibe.cli._primary_platform", return_value="slack"),
            patch(
                "vibe.cli._wait_for_run_result",
                side_effect=lambda _store, run_id, **_kwargs: {"id": run_id, "status": "succeeded"},
            ),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    stored = request_store.get_run(payload["run"]["id"])
    assert stored is not None
    assert stored["callback_session_id"] is None
    assert stored["callback_status"] is None


def test_agent_run_sync_waits_for_run_result(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "state" / "vibe.sqlite"
    agent_store = core.vibe_agents.VibeAgentStore(db_path)
    agent_store.create(name="worker", backend="codex")
    request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
    args = _parse_agent_run(["--agent", "worker", "--sync", "--no-callback", "--message", "hi"])

    wait_calls: list[tuple[str, float | None]] = []

    def _wait_for_result(_store, run_id: str, *, wait_timeout: float | None, on_terminal_read=None) -> dict:
        wait_calls.append((run_id, wait_timeout))
        return {"id": "done", "status": "succeeded"}

    with (
        patch("vibe.cli._agent_store", return_value=agent_store),
        patch("vibe.cli._task_request_store", return_value=request_store),
        patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        patch("vibe.cli._primary_platform", return_value="slack"),
        patch("vibe.cli._wait_for_run_result", side_effect=_wait_for_result),
    ):
        result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run"] == {"id": "done", "status": "succeeded"}
    assert len(wait_calls) == 1 and wait_calls[0][1] is None
    assert request_store.get_run(wait_calls[0][0]) is not None


def test_agent_run_sync_wait_timeout_is_passed_to_waiter(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "state" / "vibe.sqlite"
    agent_store = core.vibe_agents.VibeAgentStore(db_path)
    agent_store.create(name="worker", backend="codex")
    request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
    args = _parse_agent_run(
        ["--agent", "worker", "--sync", "--wait-timeout", "2.5", "--no-callback", "--message", "hi"]
    )
    wait_timeouts: list[float | None] = []

    def _wait_for_result(_store, _run_id: str, *, wait_timeout: float | None, on_terminal_read=None) -> dict:
        wait_timeouts.append(wait_timeout)
        return {"id": "done", "status": "succeeded"}

    with (
        patch("vibe.cli._agent_store", return_value=agent_store),
        patch("vibe.cli._task_request_store", return_value=request_store),
        patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        patch("vibe.cli._primary_platform", return_value="slack"),
        patch("vibe.cli._wait_for_run_result", side_effect=_wait_for_result),
    ):
        result = cli.cmd_agent_run(args)

    assert result == 0
    assert wait_timeouts == [2.5]


def test_agent_run_callback_session_records_sync_route_in_sqlite_store(tmp_path: Path, capsys) -> None:
    from core.services import sessions as sessions_service
    from sqlalchemy import select
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import agent_runs, scope_settings
    from storage.settings_service import upsert_scope

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        with create_sqlite_engine(db_path).begin() as conn:
            scope_id = upsert_scope(
                conn,
                platform="slack",
                scope_type="channel",
                native_id="C123",
                now="2026-06-10T00:00:00Z",
            )
            conn.execute(
                scope_settings.insert().values(
                    scope_id=scope_id,
                    enabled=1,
                    role=None,
                    workdir=str(tmp_path),
                    agent_name=None,
                    agent_backend=None,
                    agent_variant=None,
                    model=None,
                    reasoning_effort=None,
                    require_mention=None,
                    settings_version=1,
                    settings_json="{}",
                    created_at="2026-06-10T00:00:00Z",
                    updated_at="2026-06-10T00:00:00Z",
                )
            )
            callback_session = sessions_service.create_session(
                conn,
                scope_id=scope_id,
                agent_backend="codex",
                agent_name="worker",
            )

        args = _parse_agent_run(
            ["--agent", "worker", "--sync", "--callback-session-id", callback_session["id"], "--message", "hi"]
        )

        with (
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
            patch("vibe.cli.paths.get_state_dir", return_value=state_home / "state"),
            patch("vibe.cli._primary_platform", return_value="slack"),
            patch(
                "vibe.cli._wait_for_run_result",
                side_effect=lambda _store, run_id, **_kwargs: {"id": run_id, "status": "succeeded"},
            ),
        ):
            result = cli.cmd_agent_run(args)

        assert result == 0
        payload = json.loads(capsys.readouterr().out)
        with create_sqlite_engine(db_path).connect() as conn:
            assert payload["run"]["number"] == conn.exec_driver_sql(
                "SELECT number FROM agent_messages WHERE run_id=? AND sender_session_id IS NULL",
                (payload["run"]["id"],),
            ).scalar_one()
            row = conn.execute(
                select(agent_runs.c.callback_session_id, agent_runs.c.callback_status)
                .where(agent_runs.c.id == payload["run"]["id"])
                .limit(1)
            ).mappings().one()
        assert row["callback_session_id"] is None
        assert row["callback_status"] is None
        assert core.scheduled_tasks.TaskExecutionStore().list_pending_callbacks() == []


def test_agent_run_sync_detach_marks_callback_pending(tmp_path: Path, capsys) -> None:
    from core.services import sessions as sessions_service
    from sqlalchemy import select
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import agent_runs, scope_settings
    from storage.settings_service import upsert_scope

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        with create_sqlite_engine(db_path).begin() as conn:
            scope_id = upsert_scope(
                conn,
                platform="slack",
                scope_type="channel",
                native_id="C123",
                now="2026-06-10T00:00:00Z",
            )
            conn.execute(
                scope_settings.insert().values(
                    scope_id=scope_id,
                    enabled=1,
                    role=None,
                    workdir=str(tmp_path),
                    agent_name=None,
                    agent_backend=None,
                    agent_variant=None,
                    model=None,
                    reasoning_effort=None,
                    require_mention=None,
                    settings_version=1,
                    settings_json="{}",
                    created_at="2026-06-10T00:00:00Z",
                    updated_at="2026-06-10T00:00:00Z",
                )
            )
            callback_session = sessions_service.create_session(
                conn,
                scope_id=scope_id,
                agent_backend="codex",
                agent_name="worker",
            )

        args = _parse_agent_run(
            ["--agent", "worker", "--sync", "--callback-session-id", callback_session["id"], "--message", "hi"]
        )

        # A detached synchronous Agent shell call still arms its failure notice.
        with (
            patch.dict("os.environ", {"AVIBE_SESSION_ID": callback_session["id"]}),
            patch("vibe.cli._supported_task_platforms", return_value={"slack", "avibe"}),
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
            patch("vibe.cli.paths.get_state_dir", return_value=state_home / "state"),
            patch("vibe.cli._primary_platform", return_value="slack"),
            patch(
                "vibe.cli._wait_for_run_result",
                side_effect=lambda _store, run_id, **_kwargs: {
                    "id": run_id,
                    "status": "running",
                    "wait_state": "detached",
                    "handoff_reason": "wait_limit_reached",
                },
            ),
        ):
            result = cli.cmd_agent_run(args)

        assert result == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["run"]["callback_status"] == "pending"
        with create_sqlite_engine(db_path).connect() as conn:
            row = conn.execute(
                select(agent_runs.c.callback_status, agent_runs.c.callback_completed_at)
                .where(agent_runs.c.id == payload["run"]["id"])
                .limit(1)
            ).mappings().one()
        assert row["callback_status"] == "pending"
        assert row["callback_completed_at"] is None


def test_agent_run_deprecated_callback_flags_do_not_conflict(tmp_path: Path, capsys) -> None:
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import agent_sessions
    from sqlalchemy import select, func

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        args = _parse_agent_run(
            [
                "--agent",
                "worker",
                "--callback-session-id",
                "ses-caller",
                "--no-callback",
                "--message",
                "hi",
            ]
        )

        with (
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
            patch("vibe.cli._primary_platform", return_value="slack"),
        ):
            result = cli.cmd_agent_run(args)

        engine = create_sqlite_engine(db_path)
        with engine.connect() as conn:
            session_count = conn.execute(select(func.count()).select_from(agent_sessions)).scalar_one()

    assert result == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert "callback_session_id" not in payload["run"]
    assert len(captured.err.splitlines()) == 1 and "deprecated" in captured.err
    assert session_count == 1


def _read_session_workdir(db_path: Path, session_id: str):
    from sqlalchemy import select

    from storage.db import create_sqlite_engine
    from storage.models import agent_sessions

    engine = create_sqlite_engine(db_path)
    with engine.connect() as conn:
        return conn.execute(
            select(agent_sessions.c.workdir).where(agent_sessions.c.id == session_id)
        ).scalar_one()


def _seed_bound_session(db_path: Path, tmp_path: Path) -> str:
    from storage.agent_session_rows import create_agent_session_row
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import scope_settings
    from storage.settings_service import upsert_scope

    ensure_sqlite_state()
    engine = create_sqlite_engine(db_path)
    try:
        with engine.begin() as conn:
            scope_id = upsert_scope(
                conn,
                platform="avibe",
                scope_type="project",
                native_id="proj_fork_cli",
                now="2026-06-16T00:00:00Z",
            )
            conn.execute(
                scope_settings.insert().values(
                    scope_id=scope_id,
                    enabled=1,
                    role=None,
                    workdir=str(tmp_path),
                    agent_name="worker",
                    agent_backend="codex",
                    agent_variant="codex",
                    model=None,
                    reasoning_effort=None,
                    require_mention=None,
                    settings_version=1,
                    settings_json="{}",
                    created_at="2026-06-16T00:00:00Z",
                    updated_at="2026-06-16T00:00:00Z",
                )
            )
            return create_agent_session_row(
                conn,
                scope_id=scope_id,
                session_anchor=None,
                agent_backend="codex",
                agent_variant="codex",
                agent_id="agent-worker",
                agent_name="worker",
                model="gpt-5",
                reasoning_effort="medium",
                workdir=str(tmp_path),
                native_session_id="thread-source",
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("placement", "title", "expected"),
    [
        ([], "  Deploy review  ", "Deploy review"),
        (["--same-scope"], "Check → deploy", "Check → deploy"),
        (["--fork-self"], "Alternate fix", "Alternate fix"),
        (["--fork-session"], "Review branch", "Review branch"),
        (["--fork-session"], "  ", None),
    ],
)
def test_agent_run_title_belongs_to_new_session(tmp_path, monkeypatch, capsys, placement, title, expected):
    from contextlib import closing

    from core.services import sessions
    from storage.db import create_sqlite_engine

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    db_path = tmp_path / "state" / "vibe.sqlite"
    source = _seed_bound_session(db_path, tmp_path)
    engine = create_sqlite_engine(db_path)
    try:
        with engine.begin() as conn:
            sessions.update_session(conn, source, title="Original")
        if placement:
            monkeypatch.setenv("AVIBE_SESSION_ID", source)
        if placement == ["--fork-session"]:
            placement = [*placement, source]
        with closing(cli._agent_store()) as agents:
            agents.create(name="reviewer", backend="codex")
        args = _parse_agent_run(["--agent", "reviewer", *placement, "--title", title, "--message", "check this"])
        assert cli.cmd_agent_run(args) == 0
        target = json.loads(capsys.readouterr().out)["run"]["session_id"]
        with engine.connect() as conn:
            session = sessions.get_active_session(conn, target)
            assert sessions.get_active_session(conn, source)["title"] == "Original"
        assert session["title"] == expected
        assert session["metadata"]["title_source"] == "agent"
        assert session["metadata"]["title_user_modified_at"] == session["created_at"]
    finally:
        engine.dispose()


@pytest.mark.parametrize(("target", "title"), [("--session-id", "Rename"), ("--bot", "")])
def test_agent_run_title_rejected_before_target_lookup(target, title, capsys):
    args = _parse_agent_run([target, "missing", "--title", title, "--message", "check this"])
    assert cli.cmd_agent_run(args) == 1
    error = json.loads(capsys.readouterr().err)
    assert error["code"] == "title_requires_new_session"
    assert "--title" in error["error"] and target in error["error"]
    assert len(error["error"].splitlines()) == 1


def test_agent_run_fork_session_reserves_new_session_and_persists_metadata(tmp_path: Path, capsys) -> None:
    from sqlalchemy import select

    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import agent_sessions

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        source_session_id = _seed_bound_session(db_path, tmp_path)
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="reviewer", backend="codex", model="gpt-5.1", reasoning_effort="high")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(
            [
                "--fork-session",
                source_session_id,
                "--agent",
                "reviewer",
                "--model",
                "gpt-5.2",
                "--reasoning-effort",
                "low",
                "--no-callback",
                "--message",
                "continue from here",
            ]
        )

        with (
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
            patch("vibe.cli._primary_platform", return_value="slack"),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run"]["session_id"] != source_session_id

    run = request_store.get_run(payload["run"]["id"])
    assert run is not None
    assert run["metadata"]["session_fork"]["source_native_session_id"] == "thread-source"
    assert run["model"] == "gpt-5.2"
    assert run["reasoning_effort"] == "low"

    engine = create_sqlite_engine(db_path)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                select(agent_sessions).where(agent_sessions.c.id == payload["run"]["session_id"])
            ).mappings().one()
    finally:
        engine.dispose()
    assert row["agent_name"] == "reviewer"
    assert row["agent_variant"] == "codex"
    assert row["native_session_id"] == ""
    assert row["model"] == "gpt-5.2"
    assert row["reasoning_effort"] == "low"
    assert row["scope_id"] == "avibe::project::proj_fork_cli"
    assert row["session_anchor"] == payload["run"]["session_id"]


def test_agent_run_earlier_antigravity_result_survives_controller_admission(tmp_path, capsys):
    # CLI and controller have separate argument schemas. Losing the flag forks the latest turn.
    from storage import messages_service
    from storage.db import create_sqlite_engine
    from tests.helpers.antigravity_harness import seed_fork_source_session

    db_path, scope, source = seed_fork_source_session(
        tmp_path, native_id="proj_agy_cli", worker_name="agy-cli", native_session_id="native", messages=[],
    )
    engine = create_sqlite_engine(db_path)
    try:
        with engine.begin() as conn:
            for text in ("earlier", "later"):
                row = messages_service.append(
                    conn, scope_id=scope, session_id=source, platform="avibe", author="agent",
                    message_type="result", text=text,
                )
                if text == "earlier":
                    earlier = row["id"]
    finally:
        engine.dispose()
    store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
    args = _parse_agent_run(["--fork-session", source, "--fork-after-message", earlier, "--message", "branch"])
    with patch("vibe.cli._task_request_store", return_value=store):
        assert cli.cmd_agent_run(args) == 0
    run = store.get_run(json.loads(capsys.readouterr().out)["run"]["id"])
    assert run["metadata"]["session_fork"]["source_message_id"] == earlier


def test_agent_run_fork_self_uses_caller_session_and_inherits_scope(tmp_path: Path, capsys) -> None:
    from sqlalchemy import select

    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import agent_sessions

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        source_session_id = _seed_bound_session(db_path, tmp_path)
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="reviewer", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(
            [
                "--fork-self",
                "--agent",
                "reviewer",
                "--no-callback",
                "--message",
                "continue from here",
            ]
        )

        with (
            patch.dict("os.environ", {"AVIBE_SESSION_ID": source_session_id}),
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run"]["scope_id"] == "avibe::project::proj_fork_cli"

    engine = create_sqlite_engine(db_path)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                select(agent_sessions).where(agent_sessions.c.id == payload["run"]["session_id"])
            ).mappings().one()
    finally:
        engine.dispose()
    assert row["scope_id"] == "avibe::project::proj_fork_cli"
    assert row["workdir"] == str(tmp_path)


def test_agent_run_create_same_scope_snapshots_scope_workdir(tmp_path: Path, capsys, monkeypatch) -> None:
    from sqlalchemy import select

    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import agent_sessions

    state_home = tmp_path / "home"
    invoke_dir = tmp_path / "invoke"
    invoke_dir.mkdir()
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        caller_session_id = _seed_bound_session(db_path, tmp_path)
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(["--agent", "worker", "--same-scope", "--no-callback", "--message", "hi"])
        monkeypatch.chdir(invoke_dir)

        with (
            patch.dict("os.environ", {"AVIBE_SESSION_ID": caller_session_id}),
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run"]["scope_id"] == "avibe::project::proj_fork_cli"

    engine = create_sqlite_engine(db_path)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                select(agent_sessions).where(agent_sessions.c.id == payload["run"]["session_id"])
            ).mappings().one()
    finally:
        engine.dispose()
    assert row["scope_id"] == "avibe::project::proj_fork_cli"
    assert row["workdir"] == str(tmp_path)


def test_agent_run_same_scope_rejects_standalone_caller(tmp_path: Path, capsys) -> None:
    from core.services import sessions as sessions_service
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        with create_sqlite_engine(db_path).begin() as conn:
            caller_session_id = sessions_service.create_session(
                conn,
                scope_id=None,
                agent_backend="codex",
                agent_name="worker",
            )["id"]
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(
            ["--agent", "worker", "--same-scope", "--no-callback", "--message", "hi"]
        )

        with (
            patch.dict("os.environ", {"AVIBE_SESSION_ID": caller_session_id}),
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 1
    payload = json.loads(capsys.readouterr().err)
    assert payload["code"] == "standalone_session_has_no_scope"
    assert payload["details"]["session_id"] == caller_session_id


def test_agent_run_same_scope_rejects_standalone_fork_source(monkeypatch) -> None:
    args = _parse_agent_run(
        [
            "--agent",
            "worker",
            "--fork-session",
            "ses-standalone",
            "--same-scope",
            "--no-callback",
            "--message",
            "hi",
        ]
    )
    monkeypatch.setattr(cli, "_scope_id_from_session_id", lambda *_args, **_kwargs: None)

    with pytest.raises(cli.TaskCliError) as exc_info:
        cli._resolve_agent_run_scope_key(
            args,
            caller_context=None,
            source_session_id="ses-standalone",
        )

    assert exc_info.value.code == "standalone_session_has_no_scope"


def test_agent_run_fork_defaults_to_source_scope_not_caller_scope(monkeypatch) -> None:
    args = _parse_agent_run(
        [
            "--agent",
            "worker",
            "--fork-session",
            "ses-source",
            "--no-callback",
            "--message",
            "hi",
        ]
    )
    resolved: list[str] = []
    monkeypatch.setattr(
        cli,
        "_scope_id_from_session_id",
        lambda session_id, **_kwargs: resolved.append(session_id) or "avibe::project::proj_caller",
    )

    scope_id = cli._resolve_agent_run_scope_key(
        args,
        caller_context=SimpleNamespace(session_id="ses-caller"),
        source_session_id="ses-source",
    )

    # None is intentional: reserve_forked_session interprets it as inherit the
    # source scope. Reaching the caller resolver here would override placement.
    assert scope_id is None
    assert resolved == []


def test_agent_run_create_scope_id_snapshots_scope_workdir(tmp_path: Path, capsys, monkeypatch) -> None:
    from sqlalchemy import select

    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import agent_sessions

    state_home = tmp_path / "home"
    invoke_dir = tmp_path / "invoke"
    invoke_dir.mkdir()
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        _seed_bound_session(db_path, tmp_path)
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(
            [
                "--agent",
                "worker",
                "--scope-id",
                "avibe::project::proj_fork_cli",
                "--no-callback",
                "--message",
                "hi",
            ]
        )
        monkeypatch.chdir(invoke_dir)

        with (
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run"]["scope_id"] == "avibe::project::proj_fork_cli"

    engine = create_sqlite_engine(db_path)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                select(agent_sessions).where(agent_sessions.c.id == payload["run"]["session_id"])
            ).mappings().one()
    finally:
        engine.dispose()
    assert row["scope_id"] == "avibe::project::proj_fork_cli"
    assert row["workdir"] == str(tmp_path)


def test_agent_run_create_scope_id_requires_existing_scope(tmp_path: Path, capsys) -> None:
    from storage.importer import ensure_sqlite_state

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(
            [
                "--agent",
                "worker",
                "--scope-id",
                "avibe::project::missing",
                "--no-callback",
                "--message",
                "hi",
            ]
        )

        with (
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 1
    payload = json.loads(capsys.readouterr().err)
    assert payload["code"] == "scope_not_found"


def test_agent_run_create_scope_id_rejects_archived_project(tmp_path: Path, capsys) -> None:
    from storage.db import create_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import scope_settings
    from storage.settings_service import upsert_scope

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        with create_sqlite_engine(db_path).begin() as conn:
            scope_id = upsert_scope(
                conn,
                platform="avibe",
                scope_type="project",
                native_id="proj_archived",
                now="2026-06-16T00:00:00Z",
            )
            conn.execute(
                scope_settings.insert().values(
                    scope_id=scope_id,
                    enabled=0,
                    role=None,
                    workdir=str(tmp_path),
                    agent_name="worker",
                    agent_backend="codex",
                    agent_variant="codex",
                    model=None,
                    reasoning_effort=None,
                    require_mention=None,
                    settings_version=1,
                    settings_json="{}",
                    created_at="2026-06-16T00:00:00Z",
                    updated_at="2026-06-16T00:00:00Z",
                )
            )
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(
            [
                "--agent",
                "worker",
                "--scope-id",
                scope_id,
                "--no-callback",
                "--message",
                "hi",
            ]
        )

        with (
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 1
    payload = json.loads(capsys.readouterr().err)
    assert payload["code"] == "scope_archived"


def test_agent_run_fork_rejects_cross_backend_agent(tmp_path: Path, capsys) -> None:
    from storage.importer import ensure_sqlite_state

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        source_session_id = _seed_bound_session(db_path, tmp_path)
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="claude-worker", backend="claude")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(
            [
                "--fork-session",
                source_session_id,
                "--agent",
                "claude-worker",
                "--no-callback",
                "--message",
                "hi",
            ]
        )

        with (
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.out or captured.err)
    assert payload["code"] == "session_fork_failed"


@pytest.mark.parametrize(
    ("flags", "self_fork"),
    [(["--fork-self"], True), (["--fork-session", "SOURCE"], False)],
    ids=["fork-self", "fork-session-naming-own-session"],
)
def test_only_fork_self_is_the_agents_own_fork(tmp_path: Path, capsys, flags, self_fork) -> None:
    # C-10 section 2: --fork-self, which resolves the source from AVIBE_SESSION_ID, is the only self-fork;
    # --fork-session stays a user's fork even when it names the caller's own Session from inside its Turn.
    from core.services import session_fork
    from storage.importer import ensure_sqlite_state

    state_home = tmp_path / "home"
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        source_session_id = _seed_bound_session(db_path, tmp_path)
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(
            [
                *[source_session_id if flag == "SOURCE" else flag for flag in flags],
                "--agent",
                "worker",
                "--no-callback",
                "--message",
                "try the other fix",
            ]
        )

        with (
            patch.dict("os.environ", {"AVIBE_SESSION_ID": source_session_id}),
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
            patch("vibe.cli._primary_platform", return_value="slack"),
            patch.object(
                session_fork, "reserve_forked_session", wraps=session_fork.reserve_forked_session
            ) as reserve,
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    assert reserve.call_args.kwargs["self_fork"] is self_fork


def test_agent_run_fork_reports_unavailable_source_agent_in_english_under_a_zh_ui(monkeypatch) -> None:
    from core.services.session_fork import (
        SESSION_AGENT_UNAVAILABLE_CODE,
        SESSION_AGENT_UNAVAILABLE_I18N_KEY,
        SessionForkError,
    )
    from vibe.i18n import t as i18n_t

    error = SessionForkError(
        "source session Agent is unavailable; choose an enabled Agent override",
        code=SESSION_AGENT_UNAVAILABLE_CODE,
        details={"source_session_id": "ses-source"},
    )
    monkeypatch.setattr(config.v2_config.V2Config, "load", lambda: SimpleNamespace(language="zh"))
    monkeypatch.setattr(
        "core.services.session_fork.reserve_forked_session",
        lambda **_kwargs: (_ for _ in ()).throw(error),
    )

    with pytest.raises(cli.TaskCliError) as exc_info:
        cli._reserve_forked_cli_session(
            source_session_id="ses-source",
            agent_name=None,
            model=None,
            reasoning_effort=None,
            scope_key=None,
            visibility="foreground",
        )

    exc = exc_info.value
    assert exc.code == SESSION_AGENT_UNAVAILABLE_CODE
    assert str(exc) == i18n_t(f"{SESSION_AGENT_UNAVAILABLE_I18N_KEY}.message", "en")
    assert exc.hint == i18n_t(f"{SESSION_AGENT_UNAVAILABLE_I18N_KEY}.hint", "en")
    assert exc.details == {"source_session_id": "ses-source"}


def test_agent_run_callerless_session_workdir_uses_show_workspace(tmp_path: Path, capsys, monkeypatch) -> None:
    """A caller-less run reserves a standalone Session in its Show workspace."""
    from storage.importer import ensure_sqlite_state

    state_home = tmp_path / "home"
    invoke_dir = tmp_path / "repo"
    invoke_dir.mkdir()
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(["--agent", "worker", "--no-callback", "--message", "hi"])
        monkeypatch.chdir(invoke_dir)

        with (
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
            patch("vibe.cli._primary_platform", return_value="slack"),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    expected = state_home / "show" / payload["run"]["session_id"]
    assert _read_session_workdir(db_path, payload["run"]["session_id"]) == str(expected)
    assert expected.is_dir()


def test_agent_run_explicit_cwd_wins(tmp_path: Path, capsys, monkeypatch) -> None:
    from storage.importer import ensure_sqlite_state

    state_home = tmp_path / "home"
    invoke_dir = tmp_path / "repo"
    invoke_dir.mkdir()
    picked_dir = tmp_path / "elsewhere"
    picked_dir.mkdir()
    with patch.dict("os.environ", {"AVIBE_HOME": str(state_home)}):
        ensure_sqlite_state()
        db_path = state_home / "state" / "vibe.sqlite"
        agent_store = core.vibe_agents.VibeAgentStore(db_path)
        agent_store.create(name="worker", backend="codex")
        request_store = core.scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
        args = _parse_agent_run(
            ["--agent", "worker", "--cwd", str(picked_dir), "--no-callback", "--message", "hi"]
        )
        monkeypatch.chdir(invoke_dir)

        with (
            patch("vibe.cli._agent_store", return_value=agent_store),
            patch("vibe.cli._task_request_store", return_value=request_store),
            patch("vibe.cli.paths.get_sqlite_state_path", return_value=db_path),
            patch("vibe.cli._primary_platform", return_value="slack"),
        ):
            result = cli.cmd_agent_run(args)

    assert result == 0
    payload = json.loads(capsys.readouterr().out)
    assert _read_session_workdir(db_path, payload["run"]["session_id"]) == str(picked_dir)


def test_agent_run_cwd_must_exist(tmp_path: Path, capsys) -> None:
    args = _parse_agent_run(
        ["--agent", "worker", "--cwd", str(tmp_path / "missing"), "--message", "hi"]
    )

    result = cli.cmd_agent_run(args)

    assert result == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.out or captured.err)
    assert payload["code"] == "cwd_not_found"


def test_agent_run_cwd_rejected_with_existing_session(capsys) -> None:
    """An existing session keeps its own workdir — --cwd cannot re-route it."""

    args = _parse_agent_run(["--session-id", "ses123", "--cwd", "/tmp", "--message", "hi"])

    result = cli.cmd_agent_run(args)

    assert result == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.out or captured.err)
    assert payload["code"] == "cwd_with_existing_session"


def test_resolve_run_cwd_defaults_by_session_target(monkeypatch, tmp_path: Path) -> None:
    """Caller placement uses its cwd; standalone/scoped reservations derive theirs."""

    from types import SimpleNamespace

    monkeypatch.chdir(tmp_path)
    args = SimpleNamespace(cwd=None)
    assert cli._resolve_run_cwd(args, session_policy="create", help_command="x") is None
    assert (
        cli._resolve_run_cwd(
            args,
            session_policy="create",
            invocation_cwd_default=True,
            help_command="x",
        )
        == str(tmp_path)
    )
    assert cli._resolve_run_cwd(args, session_policy="create", scoped_session=True, help_command="x") is None

    args = SimpleNamespace(cwd=str(tmp_path), deliver_key="slack::channel::C123")
    assert cli._resolve_run_cwd(args, session_policy="create", scoped_session=True, help_command="x") == str(tmp_path)


@pytest.mark.parametrize(
    "activity_at",
    (
        "2099-01-01T00:00:00Z",
        "2099-01-01T00:00:00z",
        "2099-01-01T00:00:00",
        "2099-01-01T08:00:00+08:00",
    ),
)
def test_brief_run_payload_parses_supported_iso_instants(activity_at: str) -> None:
    payload = cli._run_payload(
        {
            "id": "run-live",
            "status": "running",
            "last_activity_at": activity_at,
        },
        brief=True,
    )

    assert payload["activity_age_seconds"] == 0.0
