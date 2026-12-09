"""PERMISSIONS-028: deferred work admits its effective target before it is written.

A Run row, a callback route and a stored Task/Watch definition are all replayed
later under the authority recorded when the row was written. Passing the command's
role floor only says the caller may create work of that kind; it does not say they
may put it in *this* Session. Without that second question the CLI wrote the row
first and discovered the refusal at dispatch, where nobody is waiting for it, and a
caller who cannot chat in a Project — or cannot use the Agent that Session runs on
— could occupy the target anyway.

These cases drive the real ``main`` dispatch with the caller env the host writes,
against a real pairing, real Projects, real Agent ACLs and the real stores. A
refusal has to leave the counts and the stored row exactly as they were; being
refused later at execution is not the property under test.

Saved automation control is deliberately outside this gate: running, pausing or
resuming a stored definition steers work that already carries its own authority
and must not restamp itself to whoever asked.
"""

from __future__ import annotations

import json
import sys
from contextlib import closing
from dataclasses import asdict
import os
from pathlib import Path
import shutil
import sqlite3
from threading import Lock
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from config import paths
from config.v2_config import V2Config
from core.caller_context import CALLER_CONTEXT_ENV_NAMES, CallerContext
from core.scheduled_tasks import (
    BINDING_FOLLOWS_SESSION_METADATA_KEY,
    ScheduledTaskStore,
    TaskExecutionStore,
)
from core.vibe_agents import VibeAgentStore
from core.watches import ManagedWatchStore, WatchRuntimeStateStore
from storage import (
    background,
    importer,
    project_access_service,
    projects_service,
    resource_access_service,
)
from storage.db import create_sqlite_engine, dispose_cached_sqlite_engines, resolve_sqlite_path
from storage.importer import MigrationImportReport, ensure_sqlite_state
from storage.models import agent_runs, agent_sessions, resource_access_policies, scopes
from storage.sessions_service import SQLiteSessionsService
from storage.workbench_sessions_service import create_session
from tests._fast_sqlite_fixture import (
    memoize_migration_policy,
    memoize_ready_background_schema,
)
from vibe import cli

pytestmark = pytest.mark.usefixtures("in_process_cli_control")

from tests.scenarios.permissions.test_cli_invocation_authority import (
    _INSTANCE_ID,
    _pair_instance,
    _snapshot,
)

BOUND_VIEWER_EMAIL = "viewer@example.com"
IM_SCOPE_KEY = "slack::channel::C123"
IM_ANCHOR = "slack_C123"


@pytest.fixture(scope="module", autouse=True)
def _accelerate_preflight_module():
    """Reuse immutable parser/migration policy/schema checks across PERMISSIONS-028 cases."""
    orig_build_parser = cli.build_parser
    cached_parser = orig_build_parser()
    verified_inodes: set[tuple[Path, int, int]] = set()
    lock = Lock()

    def _inode_key(db_path: Path | None) -> tuple[Path, int, int] | None:
        try:
            target = resolve_sqlite_path(db_path)
            st = target.stat()
        except Exception:
            return None
        if not st.st_size:
            return None
        return (target, st.st_dev, st.st_ino)

    def register_verified_db(target: Path) -> None:
        key = _inode_key(target)
        if key is not None:
            with lock:
                verified_inodes.add(key)

    with memoize_migration_policy(), memoize_ready_background_schema():
        orig_ready = background.background_tables_ready
        orig_indexes = background.ensure_background_indexes
        orig_ensure = importer.ensure_sqlite_state

        def fast_ready(db_path: Path | None = None) -> bool:
            key = _inode_key(db_path)
            if key is not None:
                with lock:
                    if key in verified_inodes:
                        return True
            return orig_ready(db_path)

        def fast_indexes(db_path: Path | None = None) -> None:
            key = _inode_key(db_path)
            if key is not None:
                with lock:
                    if key in verified_inodes:
                        return
            orig_indexes(db_path)

        def fast_ensure(*, db_path=None, state_dir=None, primary_platform=None):
            key = _inode_key(db_path)
            if key is not None:
                with lock:
                    if key in verified_inodes:
                        return MigrationImportReport(db_path=key[0], imported=False)
            return orig_ensure(
                db_path=db_path, state_dir=state_dir, primary_platform=primary_platform
            )

        cli.build_parser = lambda: cached_parser
        background.background_tables_ready = fast_ready
        background.ensure_background_indexes = fast_indexes
        importer.ensure_sqlite_state = fast_ensure
        for module in tuple(sys.modules.values()):
            try:
                if getattr(module, "ensure_sqlite_state", None) is orig_ensure:
                    setattr(module, "ensure_sqlite_state", fast_ensure)
            except Exception:
                continue
        try:
            yield register_verified_db
        finally:
            cli.build_parser = orig_build_parser
            background.background_tables_ready = orig_ready
            background.ensure_background_indexes = orig_indexes
            importer.ensure_sqlite_state = orig_ensure
            for module in tuple(sys.modules.values()):
                try:
                    if getattr(module, "ensure_sqlite_state", None) is fast_ensure:
                        setattr(module, "ensure_sqlite_state", orig_ensure)
                except Exception:
                    continue


@pytest.fixture(scope="module")
def _targets_templates(tmp_path_factory, _sqlite_state_template_factory):
    """Pre-seed one checkpointed SQLite DB + config per instance kind; each test clones its own copy."""
    built: dict[str, dict] = {}
    template_root = tmp_path_factory.mktemp("permissions-028-targets")
    base_db = _sqlite_state_template_factory()

    def _get(kind: str) -> dict:
        if kind in built:
            return built[kind]

        kind_root = template_root / kind
        avibe_home = kind_root / ".avibe"
        open_folder = kind_root / "open"
        closed_folder = kind_root / "closed"
        avibe_home.mkdir(parents=True)
        open_folder.mkdir()
        closed_folder.mkdir()

        prev_avibe_home = os.environ.get("AVIBE_HOME")
        os.environ["AVIBE_HOME"] = str(avibe_home)
        dispose_cached_sqlite_engines()
        importer.reset_ensured_sqlite_state()
        try:
            seeded_db = paths.get_sqlite_state_path()
            seeded_db.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(base_db, seeded_db)
            _pair_instance(instance_kind=kind)
            ensure_sqlite_state()
            assert background.background_tables_ready(seeded_db)
            background.ensure_background_indexes(seeded_db)

            # Legacy scope keys are an IM shape, and a task/watch target is refused on an
            # unenabled platform before any authorization runs. Enable the transport the
            # keys below name so those cases reach the gate under test; no credential is
            # configured and nothing connects.
            config = V2Config.load()
            if "slack" not in config.platforms.enabled:
                config.platforms.enabled.append("slack")
            config.save()

            store = VibeAgentStore()
            store.ensure_builtin_default_agent(backend="codex")
            agent = store.require("codex")
            engine = create_sqlite_engine()
            try:
                with engine.begin() as conn:
                    open_project = projects_service.create_project(
                        conn, str(open_folder), display_name="开放项目"
                    )
                    project_access_service.apply_project_access_intent(
                        conn,
                        {
                            "project_id": open_project["id"],
                            "revision": 1,
                            "mode": "restricted",
                            "organization_id": "org-1",
                            "bindings": [
                                {
                                    "principal_kind": "email",
                                    "principal_value": BOUND_VIEWER_EMAIL,
                                    "access_role": "editor",
                                }
                            ],
                        },
                    )
                    closed_project = projects_service.create_project(
                        conn, str(closed_folder), display_name="受限项目"
                    )
                    project_access_service.apply_project_access_intent(
                        conn,
                        {
                            "project_id": closed_project["id"],
                            "revision": 1,
                            "mode": "restricted",
                            "organization_id": "foreign-org",
                            "bindings": [
                                {
                                    "principal_kind": "organization_group",
                                    "principal_value": "other-group",
                                    "access_role": "viewer",
                                }
                            ],
                        },
                    )
                    sessions = {
                        name: create_session(
                            conn,
                            scope_id=scope,
                            agent_backend=agent.backend,
                            agent_name=agent.name,
                            title=f"目标会话 {name}",
                        )["id"]
                        for name, scope in (
                            ("open", open_project["scope_id"]),
                            ("closed", closed_project["scope_id"]),
                            ("standalone", None),
                        )
                    }
                    now = conn.execute(
                        select(agent_sessions.c.created_at).where(agent_sessions.c.id == sessions["open"])
                    ).scalar_one()
                    if (
                        conn.execute(
                            select(agent_sessions.c.id).where(agent_sessions.c.id == "ses_main").limit(1)
                        ).first()
                        is None
                    ):
                        conn.execute(
                            agent_sessions.insert().values(
                                id="ses_main",
                                scope_id=None,
                                agent_id=agent.id,
                                agent_name=agent.name,
                                agent_backend=agent.backend,
                                agent_variant="default",
                                session_anchor="anchor_main_bot",
                                native_session_id="",
                                status="active",
                                metadata_json="{}",
                                created_at=now,
                                updated_at=now,
                                last_active_at=now,
                            )
                        )
                    sessions["bot"] = "ses_main"
                    resource_access_service.ensure_resource_policy(
                        conn,
                        resource_kind="agent",
                        resource_id=agent.id,
                        owner_user_id="someone-else",
                        organization_id="org-1",
                        access_level="public",
                        group_ids=[],
                    )

                # The legacy target: an IM thread, resolved by ``(scope, anchor)`` exactly the
                # way an inbound message resolves it.
                service = SQLiteSessionsService(paths.get_sqlite_state_path())
                try:
                    sessions["legacy"] = service.reserve_agent_session(
                        scope_key=IM_SCOPE_KEY,
                        agent_backend=agent.backend,
                        session_anchor=IM_ANCHOR,
                        agent_name=agent.name,
                    )
                finally:
                    service.close()
            finally:
                store.close()
                engine.dispose()

            db_path = paths.get_sqlite_state_path()
            dispose_cached_sqlite_engines()
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            config_bytes = paths.get_config_path().read_bytes()
        finally:
            dispose_cached_sqlite_engines()
            importer.reset_ensured_sqlite_state()
            if prev_avibe_home is None:
                os.environ.pop("AVIBE_HOME", None)
            else:
                os.environ["AVIBE_HOME"] = prev_avibe_home

        entry = {
            "db_path": db_path,
            "config_bytes": config_bytes,
            "agent": agent,
            "sessions": sessions,
            "open_project": open_project,
            "closed_project": closed_project,
        }
        built[kind] = entry
        return entry

    return _get


@pytest.fixture(params=["personal", "organization"])
def targets(request, tmp_path, in_process_cli_control, _targets_templates, _accelerate_preflight_module):
    """One instance holding every kind of target a deferred command can name."""

    kind = request.param
    template = _targets_templates(kind)

    config_path = paths.get_config_path()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_bytes(template["config_bytes"])

    db_path = paths.get_sqlite_state_path()
    dispose_cached_sqlite_engines(db_path)
    importer.reset_ensured_sqlite_state()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm", "-journal"):
        sidecar = db_path.with_name(f"{db_path.name}{suffix}")
        if sidecar.exists() or sidecar.is_symlink():
            sidecar.unlink()
    shutil.copyfile(template["db_path"], db_path)
    _accelerate_preflight_module(db_path)

    agent = template["agent"]
    sessions = dict(template["sessions"])
    open_project = dict(template["open_project"])
    closed_project = dict(template["closed_project"])

    # Warm the exact stores a real controller owns, scoped to this test's isolated DB.
    agent_store = VibeAgentStore()
    task_store = ScheduledTaskStore()
    watch_store = ManagedWatchStore()
    watch_runtime_store = WatchRuntimeStateStore()
    request_store = TaskExecutionStore()
    in_process_cli_control.agent_store = agent_store
    in_process_cli_control.task_store = task_store
    in_process_cli_control.watch_store = watch_store
    in_process_cli_control.watch_runtime_store = watch_runtime_store
    in_process_cli_control.request_store = request_store
    engine = create_sqlite_engine(db_path)

    def usable_agent():
        with engine.begin() as conn:
            resource_access_service.ensure_resource_policy(
                conn,
                resource_kind="agent",
                resource_id=agent.id,
                owner_user_id="someone-else",
                organization_id="org-1",
                access_level="public",
                group_ids=[],
            )

    def unusable_agent():
        with engine.begin() as conn:
            conn.execute(
                resource_access_policies.delete().where(
                    resource_access_policies.c.resource_id == agent.id
                )
            )

    def counts():
        with engine.connect() as conn:
            return {
                "sessions": conn.execute(
                    select(func.count()).select_from(agent_sessions)
                ).scalar_one(),
                # A placement check has to resolve the Scope it is asked about, and
                # resolving a legacy key can create one. Counting Scopes is how a
                # refusal proves it left nothing behind.
                "scopes": conn.execute(select(func.count()).select_from(scopes)).scalar_one(),
                "runs": conn.execute(select(func.count()).select_from(agent_runs)).scalar_one(),
                "tasks": len(task_store.list_tasks()),
                "watches": len(watch_store.list_watches()),
            }

    def task_rows():
        return {item.id: asdict(item) for item in task_store.list_tasks()}

    def watch_rows():
        return {item.id: asdict(item) for item in watch_store.list_watches()}

    yield SimpleNamespace(
        kind=kind,
        agent=agent,
        sessions=sessions,
        open_project=open_project,
        closed_project=closed_project,
        usable_agent=usable_agent,
        unusable_agent=unusable_agent,
        counts=counts,
        task_rows=task_rows,
        watch_rows=watch_rows,
        tmp_path=tmp_path,
    )
    for store in (agent_store, task_store, watch_store, watch_runtime_store, request_store):
        close = getattr(store, "close", None)
        if callable(close):
            close()
        sqlite_backend = getattr(store, "_sqlite", None) or getattr(store, "sqlite_backend", None)
        if sqlite_backend is not None and hasattr(sqlite_backend, "close"):
            sqlite_backend.close()
    engine.dispose()


@pytest.fixture
def run_cli(monkeypatch, capsys):
    """Run the real entry point as a caller, and report its exit code and refusal."""

    # No waiter process runs in a hermetic test, so startup would never be
    # confirmed. Observe the definition the command actually stored instead of
    # waiting for it: the write still has to have happened for this to answer.
    async def stored_watch(store, runtime_store, watch_id, **kwargs):
        return store.get_watch(watch_id), runtime_store.load().get("watches", {}).get(watch_id)

    monkeypatch.setattr(cli, "_wait_for_watch_startup", stored_watch)

    def run(argv, *, role="member", kind="organization", caller_session=None):
        for name in CALLER_CONTEXT_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
        if role is not None:
            env = CallerContext(
                session_id=caller_session or "ses_cli_caller",
                is_remote=True,
                resource_user_context=_snapshot(
                    role, instance_kind=kind, instance_id=_INSTANCE_ID
                ),
            ).to_env()
            for name, value in env.items():
                monkeypatch.setenv(name, value)
        monkeypatch.setattr(sys, "argv", ["vibe", *argv])
        capsys.readouterr()
        with pytest.raises(SystemExit) as exited:
            cli.main()
        captured = capsys.readouterr()
        payload = None
        if captured.err.strip():
            try:
                payload = json.loads(captured.err.strip())
            except json.JSONDecodeError:
                payload = None
        return int(exited.value.code or 0), payload

    return run


def _viewer_email_snapshot_matches_open_project() -> bool:
    """The signed Viewer snapshot carries the email the open Project binds as editor."""

    return _snapshot("viewer")["email"] == BOUND_VIEWER_EMAIL


def _message_task_argv(session_flag, value, *, name="t"):
    return [
        "task",
        "add",
        "--name",
        name,
        session_flag,
        value,
        "--cron",
        "0 9 * * *",
        "--message",
        "hello",
    ]


def _watch_argv(session_flag, value, *, name="w"):
    return [
        "watch",
        "add",
        "--name",
        name,
        session_flag,
        value,
        "--message",
        "hello",
        "--",
        "true",
    ]


def _placed_argv(kind_of_work, placement, scope_id, *, name="p"):
    """Create work whose Sessions are placed in ``scope_id``, not bound to one.

    A watch's own command follows ``--``, so its placement flags have to precede
    that terminator -- appended after it they are silently the command's arguments,
    and the definition falls back to the caller's own Session.
    """

    flags = [placement, "--scope-id", scope_id]
    if kind_of_work == "task":
        return ["task", "add", "--name", name, "--cron", "0 9 * * *", "--message", "hello", *flags]
    return ["watch", "add", "--name", name, "--message", "hello", *flags, "--", "true"]


def test_permissions_028_the_open_project_binds_the_signed_viewer():
    """PERMISSIONS-028: the fixture's Viewer control matches the open Project's editor binding."""

    assert _viewer_email_snapshot_matches_open_project()


@pytest.mark.parametrize(
    "command",
    ["agent_run", "task_add", "watch_add"],
)
def test_permissions_028_every_producer_refuses_an_unreachable_target(targets, run_cli, command):
    """PERMISSIONS-028: no producer writes work into a Session its caller cannot drive."""

    state = targets
    bot = state.sessions["bot"]
    open_session = state.sessions["open"]
    before = state.counts()

    def _argv(session_id: str) -> list[str]:
        return {
            "agent_run": ["agent", "run", "--session-id", session_id, "--message", "hi", "--no-callback"],
            "task_add": _message_task_argv("--session-id", session_id),
            "watch_add": _watch_argv("--session-id", session_id),
        }[command]

    # A Bot session is Owner-only on either instance kind, so both Member and
    # verified legacy wire editor are refused before writing any row.
    for role in ("member", "editor"):
        code, payload = run_cli(_argv(bot), role=role, kind=state.kind)
        assert code == 1
        assert payload["code"] == "session_not_found"
        assert state.counts() == before

    # Even with an editor Project binding, a Viewer is refused before any write.
    viewer_code, viewer_payload = run_cli(_argv(open_session), role="viewer", kind=state.kind)
    assert viewer_code == 1
    assert viewer_payload["code"] == "instance_access_forbidden"
    assert state.counts() == before


def test_permissions_028_the_callers_own_session_is_an_effective_target(targets, run_cli):
    """PERMISSIONS-028: a target Avibe defaulted from the caller env is still checked."""

    state = targets
    before = state.counts()

    # ``task add`` with no target means "here", so the Session comes from the
    # caller environment rather than the argument -- and is just as much an
    # effective target as one that was typed.
    code, payload = run_cli(
        ["task", "add", "--name", "t", "--cron", "0 9 * * *", "--message", "hello"],
        kind=state.kind,
        caller_session=state.sessions["bot"],
    )
    assert code == 1
    assert payload["code"] == "session_not_found"
    assert state.counts() == before

    viewer_code, viewer_payload = run_cli(
        ["task", "add", "--name", "t", "--cron", "0 9 * * *", "--message", "hello"],
        role="viewer",
        kind=state.kind,
        caller_session=state.sessions["open"],
    )
    assert viewer_code == 1
    assert viewer_payload["code"] == "instance_access_forbidden"
    assert state.counts() == before


@pytest.mark.parametrize("target", ["open", "bot"])
def test_permissions_028_deprecated_callback_flags_never_add_a_destination(targets, run_cli, target):
    """PERMISSIONS-028: ignored callback flags add no route and cannot bypass target admission."""

    state = targets
    before = state.counts()
    code, payload = run_cli(
        [
            "agent", "run", "--session-id", state.sessions[target], "--message", "hi",
            "--callback-session-id", state.sessions["bot"],
        ],
        kind=state.kind,
    )
    if target == "bot":
        assert code == 1
        assert payload["code"] == "session_not_found"
        assert state.counts() == before
    else:
        assert code == 0, payload
        assert state.counts() == {**before, "runs": before["runs"] + 1}
        with create_sqlite_engine().connect() as conn:
            assert conn.execute(select(agent_runs.c.callback_session_id)).scalars().all() == [None]


def test_permissions_028_member_and_legacy_editor_reach_project_and_policyless_agent_while_viewer_is_refused(
    targets, run_cli
):
    """PERMISSIONS-028: Member (and legacy wire editor) reach restricted projects and policy-less agents; Viewer never does."""

    state = targets
    state.unusable_agent()
    before = state.counts()

    for argv in (
        _message_task_argv("--session-id", state.sessions["open"]),
        ["agent", "run", "--session-id", state.sessions["open"], "--message", "hi", "--no-callback"],
    ):
        viewer_code, viewer_payload = run_cli(argv, role="viewer", kind=state.kind)
        assert viewer_code == 1
        assert viewer_payload["code"] == "instance_access_forbidden"
    assert state.counts() == before

    for index, role in enumerate(("member", "editor")):
        task_code, task_payload = run_cli(
            _message_task_argv("--session-id", state.sessions["closed"], name=f"t-{role}"),
            role=role,
            kind=state.kind,
        )
        assert task_code == 0, task_payload
        run_code, run_payload = run_cli(
            ["agent", "run", "--session-id", state.sessions["open"], "--message", "hi", "--no-callback"],
            role=role,
            kind=state.kind,
        )
        assert run_code == 0, run_payload
        assert state.counts()["tasks"] == before["tasks"] + index + 1
        assert state.counts()["runs"] == before["runs"] + index + 1


def test_permissions_028_a_permitted_member_still_queues_the_turn(targets, run_cli):
    """PERMISSIONS-028: the gate refuses what a caller may not reach, nothing more."""

    state = targets
    before = state.counts()

    code, payload = run_cli(
        ["agent", "run", "--session-id", state.sessions["open"], "--message", "hi", "--no-callback"],
        kind=state.kind,
    )
    assert code == 0, payload
    assert state.counts()["runs"] == before["runs"] + 1

    tasks_before = state.counts()
    assert (
        run_cli(_message_task_argv("--session-id", state.sessions["open"]), kind=state.kind)[0] == 0
    )
    assert state.counts()["tasks"] == tasks_before["tasks"] + 1


@pytest.mark.parametrize("role", ["member", "editor", "owner", None])
def test_permissions_028_runtime_management_and_local_callers_are_unchanged(targets, run_cli, role):
    """PERMISSIONS-028: Member (and legacy wire editor), Owner and local callers keep their reach."""

    state = targets
    before = state.counts()

    code, payload = run_cli(
        ["agent", "run", "--session-id", state.sessions["standalone"], "--message", "hi", "--no-callback"],
        role=role,
        kind=state.kind,
    )
    assert code == 0, payload
    assert state.counts()["runs"] == before["runs"] + 1

    if role in {"owner", None}:
        bot_code, bot_payload = run_cli(
            ["agent", "run", "--session-id", state.sessions["bot"], "--message", "hi", "--no-callback"],
            role=role,
            kind=state.kind,
        )
        assert bot_code == 0, bot_payload
        assert state.counts()["runs"] == before["runs"] + 2


def test_permissions_028_an_update_reauthorizes_its_effective_target(targets, run_cli):
    """PERMISSIONS-028: retargeting rewrites the definition under the invoker."""

    state = targets
    assert run_cli(_message_task_argv("--session-id", state.sessions["open"], name="keep"), kind=state.kind)[0] == 0
    rows = state.task_rows()
    task_id = next(iter(rows))
    before = state.counts()

    code, payload = run_cli(
        ["task", "update", task_id, "--session-id", state.sessions["bot"]],
        kind=state.kind,
    )
    assert code == 1
    assert payload["code"] == "session_not_found"
    # The whole stored definition, not just its target: a refused edit writes nothing.
    assert state.task_rows() == rows
    assert state.counts() == before

    viewer_code, viewer_payload = run_cli(
        ["task", "update", task_id, "--name", "viewer-edit"],
        role="viewer",
        kind=state.kind,
    )
    assert viewer_code == 1
    assert viewer_payload["code"] == "instance_access_forbidden"
    assert state.task_rows() == rows
    assert state.counts() == before


def test_permissions_028_an_inherited_update_target_is_checked_too(targets, run_cli):
    """PERMISSIONS-028: an edit that never names the Session still speaks in it."""

    state = targets
    seeded, seeded_payload = run_cli(_watch_argv("--session-id", state.sessions["bot"]), role=None)
    assert seeded == 0, seeded_payload
    rows = state.watch_rows()
    watch_id = next(iter(rows))

    code, payload = run_cli(["watch", "update", watch_id, "--name", "renamed"], kind=state.kind)
    assert code == 1
    assert payload["code"] == "session_not_found"
    assert state.watch_rows() == rows


@pytest.mark.parametrize("kind_of_work", ["task", "watch"])
@pytest.mark.parametrize("placement", ["--create-session", "--create-session-per-run"])
def test_permissions_028_a_permitted_destination_still_takes_the_work(
    targets, run_cli, kind_of_work, placement
):
    """PERMISSIONS-028: the placement gate refuses a destination, not the shape of one."""

    state = targets
    code, payload = run_cli(
        _placed_argv(kind_of_work, placement, state.open_project["scope_id"]),
        kind=state.kind,
        # A real Session for the caller env: ``watch add`` reads it for delivery,
        # and an invented id fails there long before the gate under test.
        caller_session=state.sessions["open"],
    )
    assert code == 0, payload
    rows = state.task_rows() if kind_of_work == "task" else state.watch_rows()
    assert len(rows) == 1
    assert next(iter(rows.values()))["session_policy"] == (
        "create_once" if placement == "--create-session" else "create_per_run"
    )


@pytest.mark.parametrize("role", ["viewer", "member", "editor", None])
def test_permissions_028_per_run_work_with_no_scope_is_a_stream_of_standalone_sessions(
    targets, run_cli, role
):
    """PERMISSIONS-028: creating unplaced Sessions repeatedly requires Member reach."""

    state = targets
    before = state.counts()
    code, payload = run_cli(
        ["task", "add", "--name", "p", "--cron", "0 9 * * *", "--message", "hello", "--create-session-per-run"],
        role=role,
        kind=state.kind,
    )

    if role == "viewer":
        assert code == 1
        assert payload["code"] == "instance_access_forbidden"
        assert state.counts() == before
    else:
        assert code == 0, payload
        assert state.counts()["tasks"] == before["tasks"] + 1


@pytest.mark.parametrize("kind_of_work", ["task", "watch"])
def test_permissions_028_a_replacement_target_is_the_one_that_is_admitted(
    targets, run_cli, kind_of_work
):
    """PERMISSIONS-028: an edit that replaces the Session is judged on where it lands.

    The definition will never speak in the old row again, so holding the caller to
    the abandoned Bot session would refuse a Member for a Session their own edit is
    removing. What has to be admitted is the destination they chose -- and it is,
    by the reservation writer, before the replacement Session exists.
    """

    state = targets
    seeded = (
        _message_task_argv("--session-id", state.sessions["bot"], name="move")
        if kind_of_work == "task"
        else _watch_argv("--session-id", state.sessions["bot"], name="move")
    )
    assert run_cli(seeded, role=None)[0] == 0
    rows = state.task_rows() if kind_of_work == "task" else state.watch_rows()
    definition_id = next(iter(rows))

    code, payload = run_cli(
        [
            kind_of_work,
            "update",
            definition_id,
            "--create-session",
            "--scope-id",
            state.open_project["scope_id"],
        ],
        kind=state.kind,
    )
    assert code == 0, payload

    after = (state.task_rows() if kind_of_work == "task" else state.watch_rows())[definition_id]
    assert after["session_policy"] == "create_once"
    assert after["session_id"] not in (None, "", state.sessions["bot"])


@pytest.mark.parametrize("kind_of_work", ["task", "watch"])
@pytest.mark.parametrize("placement", ["--create-session", "--create-session-per-run"])
def test_permissions_028_a_replacement_refuses_viewer_and_admits_member(
    targets, run_cli, kind_of_work, placement
):
    """PERMISSIONS-028: Viewer (even with an editor project binding) cannot retarget; Member can."""

    state = targets
    seeded = (
        _message_task_argv("--session-id", state.sessions["open"], name="move")
        if kind_of_work == "task"
        else _watch_argv("--session-id", state.sessions["open"], name="move")
    )
    assert run_cli(seeded, role=None)[0] == 0
    rows = state.task_rows() if kind_of_work == "task" else state.watch_rows()
    definition_id = next(iter(rows))
    before = state.counts()

    viewer_code, viewer_payload = run_cli(
        [
            kind_of_work,
            "update",
            definition_id,
            placement,
            "--scope-id",
            state.open_project["scope_id"],
        ],
        role="viewer",
        kind=state.kind,
    )
    assert viewer_code == 1
    assert viewer_payload["code"] == "instance_access_forbidden"
    assert state.counts() == before
    assert (state.task_rows() if kind_of_work == "task" else state.watch_rows()) == rows

    member_code, member_payload = run_cli(
        [
            kind_of_work,
            "update",
            definition_id,
            placement,
            "--scope-id",
            state.closed_project["scope_id"],
        ],
        kind=state.kind,
    )
    assert member_code == 0, member_payload


@pytest.mark.parametrize("kind_of_work", ["task", "watch"])
def test_permissions_028_per_run_work_admits_the_agent_every_fire_will_use(
    targets, run_cli, kind_of_work
):
    """PERMISSIONS-028: converting follow-the-Session work to per-run resolves the Agent and refuses Viewers."""

    state = targets
    seeded = (
        _message_task_argv("--session-id", state.sessions["open"], name="follow")
        if kind_of_work == "task"
        else _watch_argv("--session-id", state.sessions["open"], name="follow")
    )
    assert run_cli(seeded, role=None)[0] == 0
    definition_id = next(iter(state.task_rows() if kind_of_work == "task" else state.watch_rows()))
    assert run_cli([kind_of_work, "update", definition_id, "--clear-agent"], kind=state.kind)[0] == 0

    state.unusable_agent()
    rows = state.task_rows() if kind_of_work == "task" else state.watch_rows()
    assert rows[definition_id]["metadata"][BINDING_FOLLOWS_SESSION_METADATA_KEY] is True
    before = state.counts()

    viewer_code, viewer_payload = run_cli(
        [
            kind_of_work,
            "update",
            definition_id,
            "--create-session-per-run",
            "--scope-id",
            state.open_project["scope_id"],
        ],
        role="viewer",
        kind=state.kind,
    )
    assert viewer_code == 1
    assert viewer_payload["code"] == "instance_access_forbidden"
    assert (state.task_rows() if kind_of_work == "task" else state.watch_rows()) == rows
    assert state.counts() == before

    code, payload = run_cli(
        [
            kind_of_work,
            "update",
            definition_id,
            "--create-session-per-run",
            "--scope-id",
            state.open_project["scope_id"],
        ],
        kind=state.kind,
    )
    assert code == 0, payload
    after = (state.task_rows() if kind_of_work == "task" else state.watch_rows())[definition_id]
    assert BINDING_FOLLOWS_SESSION_METADATA_KEY not in after["metadata"]
    assert after["agent_name"] == state.agent.name


@pytest.mark.parametrize("kind_of_work", ["task", "watch"])
def test_permissions_028_an_admitted_per_run_target_keeps_the_agent_it_resolved(
    targets, run_cli, kind_of_work
):
    """PERMISSIONS-028: the same conversion, admitted, records what it admitted.

    The Agent is resolved before the placement question so the answer is about the
    Agent the fires will run as -- and the definition is then saved carrying it,
    rather than an obsolete "ask my Session" that no longer names one.
    """

    state = targets
    seeded = (
        _message_task_argv("--session-id", state.sessions["open"], name="follow")
        if kind_of_work == "task"
        else _watch_argv("--session-id", state.sessions["open"], name="follow")
    )
    assert run_cli(seeded, role=None)[0] == 0
    definition_id = next(iter(state.task_rows() if kind_of_work == "task" else state.watch_rows()))
    assert run_cli([kind_of_work, "update", definition_id, "--clear-agent"], kind=state.kind)[0] == 0

    code, payload = run_cli(
        [
            kind_of_work,
            "update",
            definition_id,
            "--create-session-per-run",
            "--scope-id",
            state.open_project["scope_id"],
        ],
        kind=state.kind,
    )
    assert code == 0, payload

    after = (state.task_rows() if kind_of_work == "task" else state.watch_rows())[definition_id]
    assert after["session_policy"] == "create_per_run"
    assert (after["session_id"], after["session_key"]) == (None, "")
    assert BINDING_FOLLOWS_SESSION_METADATA_KEY not in after["metadata"]
    assert after["agent_name"] == state.agent.name


@pytest.mark.parametrize("kind_of_work", ["task", "watch"])
def test_permissions_028_a_bound_session_still_keeps_the_agents_authority(
    targets, run_cli, kind_of_work
):
    """PERMISSIONS-028: the marker is dropped where it is obsolete, and nowhere else.

    HFR-245/256: a definition bound to a Session must come back from an unrelated
    edit still following it, or the next ``--name`` silently moves every fire onto
    today's default Agent. That is the state the case above ends, so it is asserted
    here in the shape that keeps it.
    """

    state = targets
    seeded = (
        _message_task_argv("--session-id", state.sessions["open"], name="follow")
        if kind_of_work == "task"
        else _watch_argv("--session-id", state.sessions["open"], name="follow")
    )
    assert run_cli(seeded, role=None)[0] == 0
    definition_id = next(iter(state.task_rows() if kind_of_work == "task" else state.watch_rows()))

    assert run_cli([kind_of_work, "update", definition_id, "--clear-agent"], kind=state.kind)[0] == 0
    cleared = (state.task_rows() if kind_of_work == "task" else state.watch_rows())[definition_id]
    assert cleared["agent_name"] is None
    assert cleared["metadata"][BINDING_FOLLOWS_SESSION_METADATA_KEY] is True

    assert run_cli([kind_of_work, "update", definition_id, "--name", "renamed"], kind=state.kind)[0] == 0
    renamed = (state.task_rows() if kind_of_work == "task" else state.watch_rows())[definition_id]
    assert renamed["agent_name"] is None
    assert renamed["metadata"][BINDING_FOLLOWS_SESSION_METADATA_KEY] is True
    assert renamed["session_id"] == cleared["session_id"]


@pytest.mark.parametrize("kind_of_work", ["task", "watch"])
def test_permissions_028_a_reserved_replacement_still_follows_the_session_it_makes(
    targets, run_cli, kind_of_work
):
    """PERMISSIONS-028: one reusable Session is a row, so it can still own the Agent.

    This is the boundary of the case above: ``--create-session`` reserves the
    Session during the edit -- the same shape the reset rebind stamps the marker on
    -- and the reservation writer resolves and admits the Agent it gives that
    Session. Nothing here is unasked, so the definition keeps following the Session
    it now has instead of being re-pinned.

    That reservation had never actually run on this branch: the follow-the-Session
    path left ``agent`` unbound and the writer read it, so the combination failed
    with an internal error rather than either answer.
    """

    state = targets
    seeded = (
        _message_task_argv("--session-id", state.sessions["open"], name="follow")
        if kind_of_work == "task"
        else _watch_argv("--session-id", state.sessions["open"], name="follow")
    )
    assert run_cli(seeded, role=None)[0] == 0
    definition_id = next(iter(state.task_rows() if kind_of_work == "task" else state.watch_rows()))
    assert run_cli([kind_of_work, "update", definition_id, "--clear-agent"], kind=state.kind)[0] == 0
    cleared = (state.task_rows() if kind_of_work == "task" else state.watch_rows())[definition_id]

    code, payload = run_cli(
        [
            kind_of_work,
            "update",
            definition_id,
            "--create-session",
            "--scope-id",
            state.open_project["scope_id"],
        ],
        kind=state.kind,
    )
    assert code == 0, payload

    after = (state.task_rows() if kind_of_work == "task" else state.watch_rows())[definition_id]
    assert after["session_policy"] == "create_once"
    assert after["session_id"] not in (None, "", cleared["session_id"])
    assert after["agent_name"] is None
    assert after["metadata"][BINDING_FOLLOWS_SESSION_METADATA_KEY] is True


@pytest.mark.parametrize("kind_of_work", ["task", "watch"])
def test_permissions_028_clearing_the_agent_on_per_run_work_resolves_one(
    targets, run_cli, kind_of_work
):
    """PERMISSIONS-028: the same question, reached from the other side.

    A definition that already creates one Session per run has no Session to hand
    Agent authority back to, so ``--clear-agent`` on it is the request the marker
    cannot serve. It resolves the Agent the fires will use and is admitted for it,
    instead of saving a definition with no Agent and no Session to ask.

    The rename rides along because clearing alone changes nothing once the Agent is
    resolved back -- the edit is refused as empty, which is true but says nothing
    about the gate under test.
    """

    state = targets
    seeded, seeded_payload = run_cli(
        _placed_argv(
            kind_of_work,
            "--create-session-per-run",
            state.open_project["scope_id"],
            name="perrun",
        ),
        kind=state.kind,
        caller_session=state.sessions["open"],
    )
    assert seeded == 0, seeded_payload
    definition_id = next(iter(state.task_rows() if kind_of_work == "task" else state.watch_rows()))

    state.unusable_agent()
    rows = state.task_rows() if kind_of_work == "task" else state.watch_rows()
    assert rows[definition_id]["session_policy"] == "create_per_run"
    before = state.counts()

    viewer_code, viewer_payload = run_cli(
        [kind_of_work, "update", definition_id, "--clear-agent", "--name", "renamed"],
        role="viewer",
        kind=state.kind,
    )
    assert viewer_code == 1
    assert viewer_payload["code"] == "instance_access_forbidden"
    assert (state.task_rows() if kind_of_work == "task" else state.watch_rows()) == rows
    assert state.counts() == before

    code, payload = run_cli(
        [kind_of_work, "update", definition_id, "--clear-agent", "--name", "renamed"],
        kind=state.kind,
    )
    assert code == 0, payload
    after = (state.task_rows() if kind_of_work == "task" else state.watch_rows())[definition_id]
    assert BINDING_FOLLOWS_SESSION_METADATA_KEY not in after["metadata"]
    assert after["agent_name"] == state.agent.name


@pytest.mark.parametrize("role", ["member", "owner", None])
def test_permissions_028_the_callers_that_could_still_retarget_per_run_work(
    targets, run_cli, role
):
    """PERMISSIONS-028: Member, Owner and a local caller keep converting definitions."""

    state = targets
    assert run_cli(_message_task_argv("--session-id", state.sessions["open"], name="follow"), role=None)[0] == 0
    task_id = next(iter(state.task_rows()))
    assert run_cli(["task", "update", task_id, "--clear-agent"], role=role, kind=state.kind)[0] == 0

    code, payload = run_cli(
        [
            "task",
            "update",
            task_id,
            "--create-session-per-run",
            "--scope-id",
            state.open_project["scope_id"],
        ],
        role=role,
        kind=state.kind,
    )
    assert code == 0, payload
    after = state.task_rows()[task_id]
    assert after["agent_name"] == state.agent.name
    assert BINDING_FOLLOWS_SESSION_METADATA_KEY not in after["metadata"]


def test_permissions_028_saved_control_keeps_the_definitions_own_authority(targets, run_cli):
    """PERMISSIONS-028: pausing saved work is admission, not a reauthorization."""

    state = targets
    assert run_cli(_message_task_argv("--session-id", state.sessions["bot"]), role=None)[0] == 0
    rows = state.task_rows()
    task_id = next(iter(rows))

    # A Viewer cannot steer saved work at all.
    viewer_code, viewer_payload = run_cli(["task", "pause", task_id], role="viewer", kind=state.kind)
    assert viewer_code == 1
    assert viewer_payload["code"] == "instance_access_forbidden"

    # A Member may steer a definition targeting a Bot session they could not
    # have created: control must not restamp it to the invoker.
    assert run_cli(["task", "pause", task_id], kind=state.kind)[0] == 0
    paused = state.task_rows()[task_id]
    assert paused["session_id"] == rows[task_id]["session_id"]
    assert paused["metadata"] == rows[task_id]["metadata"]

    assert run_cli(["task", "resume", task_id], kind=state.kind)[0] == 0
    assert state.task_rows()[task_id]["metadata"] == rows[task_id]["metadata"]
