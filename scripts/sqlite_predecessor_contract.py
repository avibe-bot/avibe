#!/usr/bin/env python3
"""Verify released predecessor storage behavior and independent build capabilities.

Ordinary CI labels the published binary it tested. The 3.2.13 release promise
requires stable v3.2.12, the real service and a same-home write round trip.
Only then may publishing activate proven build literals. Isolated -I probe
children import the selected wheel, not this checkout's product modules.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import errno
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
from typing import NamedTuple
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
FUTURE_REVISION = "20991231_9999"
COMPACT_HISTORY_TAG = 'v3.2.11'
ADDITIVE_WRITER_TAG = 'v3.2.9'
EXTRA = {"opaque": ["future", {"value": 7}]}
TABLES = ("scope_settings", "agent_sessions", "runtime_records", "run_definitions", "messages", "agent_events", "state_meta")


class CompactFactMismatch(Exception):
    """Only explicit comparisons of completed product calls raise this verdict."""


def _expect_fact(matches: bool, fact: str) -> None:
    if not matches:
        raise CompactFactMismatch(fact)


# The entire negative-verdict vocabulary on the probe wire. Candidate stages
# cannot issue a negative verdict; exceptions from product/harness code are fatal.
READER_FACTS = {"epoch3-read": {"cache", "catalog", "vault"}, "epoch3-exercise": {"cache", "catalog", "vault"},
                "projection-read": {"projection"}}


def _prepare_fixture_registry(home: Path, db: Path) -> None:
    """Run service-owned startup on exactly the registry the caller seeded."""
    from unittest.mock import patch

    from config import paths
    from config.v2_config import V2Config
    from vibe import device_cutover_handoff as handoff, runtime

    if paths.get_sqlite_state_path().resolve() != db.resolve() or db.resolve().parent.parent != home.resolve():
        raise RuntimeError("Service preparation must own the fixture registry")
    if runtime.current_process_owns_service_instance():
        raise RuntimeError("Fixture process already owns a service instance")
    import main as service

    try:
        if not service.device_channel_release.SHIPS_V1:
            # Match the ordinary service entry. OFF owns the registry lock but
            # cannot issue a device handoff or claim to have crossed the cut.
            runtime.acquire_service_instance_lock()
            service.prepare_sqlite_state(V2Config.default())
            return
        # The fixture is private to this probe. Restrict discovery, not the
        # exclusion check, issued guard, migration or pair verification.
        with patch.object(handoff.processes.psutil, "pids", lambda: [os.getpid()]):
            with service._shipping_preparation() as prepare:
                prepare(V2Config.default())
    finally:
        if runtime.current_process_owns_service_instance():
            runtime.release_service_instance_lock()


def _probe(action: str, home: Path) -> dict:
    """Run common real store APIs under whichever binary owns this interpreter."""
    import storage
    from storage import importer, migrations

    db = home / "state" / "vibe.sqlite"
    try:
        version = importlib.metadata.version("avibe-os")
    except importlib.metadata.PackageNotFoundError:
        version = "source"
    identity = {"version": version, "storage": str(Path(storage.__file__).resolve())}
    if action == 'post-cut-openers':
        from scripts.migration_release_openers import check_openers

        check_openers(home)
        return identity
    if action == "prepare-head":
        _prepare_fixture_registry(home, db)
        return identity
    if action == "identity":
        try:
            from storage.compatibility import SUPPORTED_COMPATIBILITY_EPOCHS
        except ModuleNotFoundError as exc:
            if exc.name != "storage.compatibility":
                raise
            return {**identity, "supported_epochs": []}
        return {**identity, "supported_epochs": sorted(SUPPORTED_COMPATIBILITY_EPOCHS)}
    if action in ('seed-pairing', 'read-pairing', 'service-ready', 'contract-profile', 'seed-phone',
                  'projection-sources', 'projection-files'):
        if action == 'contract-profile':
            from alembic.script import ScriptDirectory
            from storage import compatibility

            graph = ScriptDirectory.from_config(migrations.alembic_config(db))
            try:
                from storage.device_migration_target import device_boundary
            except ModuleNotFoundError as exc:
                if exc.name != 'storage.device_migration_target':
                    raise
                return {**identity, 'cut': None, 'compact': getattr(compatibility, 'VERIFIED_COMPACT_WRITER_EPOCH', None)}
            cut = device_boundary(graph)
            if cut is None:
                return {**identity, 'cut': None, 'compact': getattr(compatibility, 'VERIFIED_COMPACT_WRITER_EPOCH', None)}
            from core import device_channel_release

            revision = graph.get_current_head() if device_channel_release.SHIPS_V1 else cut.down_revision
            return {**identity, "cut": cut.revision, "parent": cut.down_revision, "revision": revision,
                    "epoch": migrations.declared_compatibility_epoch(graph, {revision}),
                    "compact": compatibility.VERIFIED_COMPACT_WRITER_EPOCH}
        probe = runpy.run_path(str(Path(__file__).with_name("sqlite_cut_release_probe.py")))
        if action == 'service-ready':
            return {**identity, **probe['service_ready'](home)}
        if action == 'seed-phone':
            return {**identity, **probe['seed_phone'](home)}
        if action == 'projection-sources':
            return {**identity, **probe['source_facts'](home)}
        if action == 'projection-files':
            source = json.loads((home / 'projection-sources.json').read_text())
            return {**identity, **probe['projection_files'](home, source)}
        return {**identity, "pairing": probe["pairing"](home, seed=action == "seed-pairing")}
    if action == 'held-schema':
        from storage.device_cutover import MAIN_TABLES
        from storage.models import metadata

        with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
            missing = [table.name for table in metadata.tables.values() if table.name not in MAIN_TABLES
                       and set(table.columns.keys()) - {row[0] for row in conn.execute(
                           'SELECT name FROM pragma_table_info(?)', (table.name,))}]
        return {**identity, 'missing': missing}
    if action == 'additive-parent':
        from storage import migration_space
        from storage.device_migration_target import device_boundary
        from types import SimpleNamespace
        from unittest.mock import patch

        cut = device_boundary(migrations._script_directory(migrations.alembic_config(db)))
        decision = migrations.preflight_database(db, revision=cut.down_revision, read_only=True)
        if not decision.skip_snapshot or decision.stored_revisions == {cut.down_revision}:
            raise RuntimeError('Released below-parent home did not qualify for the additive no-copy path')
        with patch.object(migration_space.shutil, 'disk_usage', return_value=SimpleNamespace(free=1)):
            result = migrations.run_migrations(db, revision=cut.down_revision)
        if not result.skip_snapshot:
            raise RuntimeError('Additive parent upgrade did not take the no-copy path')
        _require_position(db, cut.down_revision, 3)
        return {**identity, 'revision': cut.down_revision, 'pid': os.getpid()}
    if action == 'open':
        try:
            migrations.run_migrations(db)
        except migrations.IncompatibleDatabaseRevisionError as exc:
            return {**identity, 'refused': True, 'reason': str(exc)}
        return {**identity, "refused": False}

    if action == "epoch3-prepare":
        # Use a real ancestor schema, never a head DB with its marker lowered.
        from alembic.script import ScriptDirectory
        from storage.compatibility import BRIDGE_REVISION

        graph = ScriptDirectory.from_config(migrations.alembic_config(db))
        try:
            from storage.device_migration_target import device_boundary
        except ModuleNotFoundError as exc:
            if exc.name != 'storage.device_migration_target':
                raise
            boundary = None
        else:
            boundary = device_boundary(graph)
        if boundary is not None:
            # Certify the actual last additive stamp, not just any epoch-3
            # ancestor. A stale/deferred fixture must fail before a reader runs.
            parent = boundary.down_revision
            migrations.run_migrations(db, revision=parent)
            _require_position(db, parent, 3)
            return {**identity, 'revision': parent}
        head = graph.get_current_head()
        for revision in graph.iterate_revisions(head, BRIDGE_REVISION, inclusive=True):
            if migrations.declared_compatibility_epoch(graph, {revision.revision}) == 3:
                migrations.run_migrations(db, revision=revision.revision)
                return {**identity, "revision": revision.revision}
        raise RuntimeError("No epoch-3 writer fixture on the candidate graph")
    if action.startswith(("projection-", "epoch3-")):
        try:
            if action.startswith("projection-"):
                _projection_probe(action, home)
            else:
                # Only harness code is loaded from this path; product imports still
                # belong to the isolated interpreter (no checkout sys.path injection).
                probe = runpy.run_path(str(Path(__file__).with_name("sqlite_epoch3_probe.py")))
                probe["run"](action, home, expect=_expect_fact)
        except CompactFactMismatch as exc:
            if str(exc) not in READER_FACTS.get(action, ()):
                raise
            return {**identity, "stage": action, "verdict": str(exc)}
        return {**identity, "stage": action, "verdict": "passed"}

    from config.v2_settings import ChannelSettings, SettingsState
    from storage import agent_events_service, messages_service
    from storage.background import SQLiteBackgroundTaskStore
    from storage.db import create_sqlite_engine
    from storage.sessions_service import SQLiteSessionsService
    from storage.settings_service import SQLiteSettingsService
    from vibe.authorization import AuthorizationContext

    owner = AuthorizationContext(instance_role="owner")
    fixture_file = home / "rows.json"
    run_file = home / 'proof-id'
    run_id = run_file.read_text() if run_file.exists() else None
    write_text = f'{run_id}:candidate' if action == 'write-head' else f'{run_id}:released' if run_id else 'new runtime'
    previous_text = f'{run_id}:previous' if run_id else 'previous writer'
    old_rows = home / 'released-rows.json'
    if action == 'seed-bulk-history':
        # Released application writes real, readable messages, no sparse files,
        # page padding, raw SQL inserts, or changes to the device rows.
        fixture = json.loads(fixture_file.read_text())
        from config.v2_config import V2Config

        config = V2Config.load()
        config.runtime.default_cwd = str(home / 'workspace')
        config.save()
        engine = create_sqlite_engine(db)
        try:
            with engine.begin() as conn:
                for n in range(1024):
                    text = f'Isolated release history {run_id}/{n:04d}\n' + 'synthetic release proof. ' * 700
                    row = messages_service.append(conn, scope_id=None, session_id=fixture['session'], platform='slack',
                                                   author='agent', message_type='output', text=text)
                    if n in (0, 1023) and messages_service.get_message(conn, row['id'])['text'] != text:
                        raise RuntimeError('Released reader did not return its bulk history')
        finally:
            engine.dispose()
        return {**identity, 'new_messages': 1024}
    if action == 'write-head':
        old_rows.write_text(fixture_file.read_text())
    if action in ('seed', 'seed-head', 'write-head'):
        if action == 'seed-head':
            # Prepare before attempting an ordinary open on the released home.
            from alembic.script import ScriptDirectory

            _prepare_fixture_registry(home, db)
            graph = ScriptDirectory.from_config(migrations.alembic_config(db))
            head = graph.get_current_head()
            _require_position(db, head, migrations.declared_compatibility_epoch(graph, {head}))
        if action != 'write-head':
            importer.repair_sqlite_state(db_path=db, state_dir=db.parent)
        settings = SQLiteSettingsService(db)
        sessions = SQLiteSessionsService(db)
        harness = SQLiteBackgroundTaskStore(db)
        try:
            settings.save_state(SettingsState(channels={
                "slack::reader-contract": ChannelSettings(enabled=True, custom_cwd=str(home / "workspace")),
            }), user_context=owner)
            if fixture_file.exists():
                session = json.loads(fixture_file.read_text())["session"]
            else:
                session = sessions.reserve_standalone_agent_session(
                    agent_backend="codex", session_anchor="reader-contract", workdir=str(home / "workspace"),
                    authorization_context=owner,
                )
                assert sessions.bind_agent_session_by_id(
                    session_id=session, native_session_id="reader-contract-native",
                ) == session
            assert sessions.set_agent_session_runtime_marker(
                session, backend="codex", native_session_id="reader-contract-native",
                key="reader_contract_extra", value=EXTRA,
            )
            sessions.upsert_active_poll({
                "opencode_session_id": "reader-contract-poll", "platform": "slack",
                "settings_key": "reader-contract", "base_session_id": "reader-contract",
                "reader_contract_extra": EXTRA,
            })
            assert harness.upsert_watch({
                "id": "reader-contract-watch", "name": "new runtime", "shell_command": "true", "enabled": False,
                "created_at": "2026-11-08T00:00:00Z", "updated_at": "2026-11-08T00:00:00Z",
            })
            with sessions.engine.begin() as conn:
                message = messages_service.append(
                    conn, scope_id=None, session_id=session, platform="slack", author="agent", message_type="output",
                    content={"text": write_text, "reader_contract_extra": EXTRA},
                )
                event = agent_events_service.append(
                    conn, scope_id=None, session_id=session, platform="slack", event_type="tool_call",
                    text="new tool trace", content={"reader_contract_extra": EXTRA},
                )
            fixture_file.write_text(json.dumps({"session": session, "message": message["id"], "event": event["id"], "text": write_text}))
        finally:
            settings.close()
            sessions.close()
            harness.close()
        return identity

    fixture = json.loads(fixture_file.read_text())
    settings = SQLiteSettingsService(db)
    sessions = SQLiteSessionsService(db)
    harness = SQLiteBackgroundTaskStore(db)
    engine = create_sqlite_engine(db)
    try:
        state = settings.load_state()
        assert "slack::reader-contract" in state.channels
        session = sessions.get_agent_session_by_id(fixture["session"])
        assert session is not None
        stored = sessions.load_state()
        assert stored.active_polls["reader-contract-poll"]["reader_contract_extra"] == EXTRA
        watch = harness.get_watch("reader-contract-watch")
        assert watch is not None and not watch["enabled"]
        with engine.connect() as conn:
            message = messages_service.get_message(conn, fixture["message"])
            assert message["type"] == "output" and message["text"] == fixture["text"]
            assert message["content"]["reader_contract_extra"] == EXTRA
            history = messages_service.list_session_messages(conn, session_id=fixture["session"], authorization_context=owner)
            assert any(row["id"] == fixture["message"] for row in history["messages"])
            if old_rows.exists():
                original = json.loads(old_rows.read_text())
                assert any(row['id'] == original['message'] and row['text'] == original['text'] for row in history['messages'])
        if action == "exercise":
            state.channels["slack::reader-contract"].require_mention = True
            settings.save_state(state, user_context=owner)
            sessions.save_state(stored)
            # Whole-record upserts catch INSERT OR REPLACE-style loss of new
            # columns. JSON bags must retain their uninterpreted extensions.
            assert harness.upsert_watch({**watch, "name": "previous writer"})
            with engine.begin() as conn:
                messages_service.append(
                    conn, scope_id=None, session_id=fixture["session"], platform="slack", author="agent",
                    message_type="output", text=previous_text,
                )
                agent_events_service.append(
                    conn, scope_id=None, session_id=fixture["session"], platform="slack",
                    event_type="tool_call", text="previous writer",
                )
        elif action == "verify":
            assert state.channels["slack::reader-contract"].require_mention is True
            assert watch["name"] == "previous writer"
            with engine.connect() as conn:
                history = messages_service.list_session_messages(conn, session_id=fixture["session"], authorization_context=owner)
                assert any(row["text"] == previous_text for row in history["messages"])
        elif action != 'read-seed':
            raise ValueError(f"unknown probe action {action}")
    finally:
        settings.close()
        sessions.close()
        harness.close()
        engine.dispose()
    return identity


def _projection_facts(steps, groups, details, sql, canonical) -> dict:
    """Only the stable identity/order/outcome contract, not renderer copy/schema.

    Additional presentation fields and formatting changes are compatible. Count,
    ordering, call facts, Turn membership and SQL interpretation are not optional.
    """
    step_keys = ("id", "response_id", "call_id", "context_seq", "name", "arguments", "turn_id",
                 "order_micros", "order_index", "status", "started_at", "ended_at", "duration_ms")
    group_keys = ("id", "anchor_message_id", "anchor_position", "open", "status", "steps")
    row_keys = ("id", "kind", "order_micros", "order_index", "status", "started_at", "ended_at", "duration_ms")
    def facts(row, keys):
        return {key: row.get(key) for key in keys}
    return json.loads(json.dumps({
        "steps": [facts(row, step_keys) for row in steps],
        "groups": [facts(group, group_keys) for group in groups["groups"]],
        "details": [{**facts(group, group_keys), "rows": [facts(row, row_keys) for row in group["rows"]]} for group in details],
        "sql": sql, "canonical": canonical,
    }))


def _projection_probe(action: str, home: Path) -> None:
    """Actual candidate writes, then actual released Activity/SQL readers.

    No source import is added by this helper: its reader runs in the wheel's -I
    subprocess. The prospective capability is enabled only in the candidate's
    isolated test process so --activate can prove a currently disabled build.
    """
    from sqlalchemy import select

    from storage import agent_activity_service, tool_activity_service
    from storage.db import create_sqlite_engine
    from storage.models import agent_events, messages
    from storage.read_only_query import run_read_only_query
    from vibe.authorization import AuthorizationContext

    db = home / "state" / "vibe.sqlite"
    fixture_path = home / "projection.json"
    session = json.loads((home / "epoch3.json").read_text())["session"]
    engine = create_sqlite_engine(db)
    try:
        if action == "projection-seed":
            import asyncio

            from core.agent_core.messages import AssistantMessage, Origin, ToolCallBlock, ToolResultMessage, UserMessage, text
            from core.message_mirror import persist_agent_message
            from modules.im.base import MessageContext
            from storage import agent_events_service, messages_service
            from storage.agent_transcript import SQLiteTranscriptStore

            store = SQLiteTranscriptStore(engine)
            async def seed():
                with engine.begin() as conn:
                    agent_events_service.append(conn, scope_id=None, session_id=session, platform="slack",
                                                event_type="tool_call", text="legacy tool trace")
                    user = messages_service.append(conn, scope_id=None, session_id=session, platform="avibe",
                                                   author="user", message_type="user", text="projection contract")
                await store.consume_input(session, user["id"], UserMessage((text("projection contract"),)))
                responses = []
                # Same provider id in distinct responses must not alias its result.
                for index in range(2):
                    message = AssistantMessage((ToolCallBlock("reused/id", "read", {"path": f"/work/{index}.py"}),),
                                               Origin("contract", "anthropic", "contract"), "tool_use")
                    response = await store.append_response(session, message, final=False, metadata={
                        "tool_projection": {"version": 1, "backend": "vibey", "platform": "avibe", "cwd": "/work"},
                    })
                    responses.append(response.row_id)
                    await store.append_tool_result(session, ToolResultMessage("reused/id", "read", (text(f"result {index}"),),
                                                                              is_error=bool(index)), details={})
                return responses
            responses = asyncio.run(seed())
            context = MessageContext(user_id="contract", channel_id="contract", platform="avibe",
                                     platform_specific={"agent_session_id": session, "suppress_delivery": True})
            with engine.connect() as conn:
                steps = tool_activity_service.response_steps(conn, session_id=session, response_ids=responses)
            assert len(steps) == 2
            for step in steps:
                errors = []
                persist_agent_message(context, "toolcall", step["text"], metadata=step["metadata"], error_sink=errors)
                assert not errors, errors
            fixture_path.write_text(json.dumps({"responses": responses}))
        fixture = json.loads(fixture_path.read_text())
        with engine.connect() as conn:
            # The preexisting non-Vibey compatibility trace survives unchanged.
            _expect_fact(conn.execute(select(agent_events.c.content_text).where(
                agent_events.c.session_id == session, agent_events.c.event_type == "tool_call",
            ).order_by(agent_events.c.id)).scalars().all() == ["legacy tool trace"], "projection")
            steps = tool_activity_service.response_steps(conn, session_id=session, response_ids=fixture["responses"])
            steps.sort(key=lambda row: (row["order_micros"], row["order_index"], row["id"]))
            _expect_fact([row["status"] for row in steps] == ["completed", "failed"], "projection")
            groups = agent_activity_service.list_turn_groups(conn, session_id=session)
            details = [agent_activity_service.get_turn_group(conn, session_id=session, group_id=group["id"])
                       for group in groups["groups"]]
            tool_rows = {row["id"] for group in details for row in group["rows"] if row["kind"] == "tool_call"}
            _expect_fact(tool_rows.issuperset(row["id"] for row in steps), "projection")
            canonical = [tuple(row) for row in conn.execute(select(messages.c.id, messages.c.content_json, messages.c.context_seq)
                                                          .where(messages.c.id.in_(fixture["responses"])).order_by(messages.c.id))]
        query = run_read_only_query(
            "select id, name, arguments_json, status from tool_calls where source = 'canonical' order by order_micros, order_index, id",
            db_path=db, page_request=None, user_context=AuthorizationContext(instance_role="owner"),
        )
        snapshot = _projection_facts(steps, groups, details, query.rows, canonical)
        if action == "projection-seed":
            fixture_path.write_text(json.dumps({**fixture, "snapshot": snapshot}))
        else:
            _expect_fact(snapshot == fixture["snapshot"], "projection")
    finally:
        engine.dispose()


def _run(*args: str, **kwargs) -> str:
    if args[:2] == ("gh", "api") or args[:3] == ("gh", "release", "download"):
        # Lazy import: isolated --probe processes must import only the actual
        # predecessor wheel, not this checkout's scripts or dependencies.
        from scripts.release_asset_download import run_gh_read

        return run_gh_read(*args[1:], **kwargs)
    result = subprocess.run(args, check=True, capture_output=True, text=True, **kwargs)
    return result.stdout


def _is_avibe_release(tag: str) -> bool:
    from scripts.release_package_version import package_version_from_release_tag

    try:
        package_version_from_release_tag(tag)
    except ValueError:
        return False
    return True


def _requires_3212(tag: str | None) -> bool:
    if tag is None:
        return False
    from scripts.release_package_version import package_version_from_release_tag

    return re.match(r'^3\.2\.13(?:$|\D)', package_version_from_release_tag(tag)) is not None


def previous_release(repo: str, *, release_tag: str | None = None) -> dict:
    pages = json.loads(_run("gh", "api", f"repos/{repo}/releases?per_page=100", "--paginate", "--slurp"))
    if _requires_3212(release_tag):
        exact = [item for page in pages for item in page if item['tag_name'] == 'v3.2.12'
                 and item.get('draft') is False and item.get('prerelease') is False and item.get('published_at')]
        if len(exact) != 1:
            raise RuntimeError('Required stable predecessor v3.2.12 is not published; an RC cannot satisfy this release proof')
        return exact[0]
    # The repository also publishes managed-runtime assets (model-hub-engine-v*,
    # git-runtime-v*); they carry no Avibe wheel and are never a predecessor.
    releases = [item for page in pages for item in page if not item["draft"] and item.get("published_at")
                and _is_avibe_release(item["tag_name"])]
    # A rerun of an already-published target still compares with its immediate
    # predecessor, not with itself or a release published after that target.
    target = next((item for item in releases if item["tag_name"] == release_tag), None)
    candidates = [item for item in releases if item["tag_name"] != release_tag
                  and (target is None or item["published_at"] < target["published_at"])]
    if not candidates:
        raise RuntimeError("No published predecessor is available; cannot verify the reader contract")
    return max(candidates, key=lambda item: item["published_at"])


def _probe_env(home: Path, *, tmpdir: str | None = None) -> dict[str, str]:
    # Do not leak the caller's Avibe routing, credentials, config overrides or
    # Python import environment into either binary. All writes are test-owned.
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "LANG") if key in os.environ}
    for name, subdir in {
        "HOME": "home", "AVIBE_HOME": ".", "XDG_CONFIG_HOME": "config", "XDG_DATA_HOME": "data",
        "XDG_STATE_HOME": "xdg-state", "XDG_CACHE_HOME": "cache", "TMPDIR": "tmp",
    }.items():
        path = Path(tmpdir) if name == "TMPDIR" and tmpdir else home / subdir
        path.mkdir(parents=True, exist_ok=True)
        env[name] = str(path)
    return env


def run_probe(python: Path, action: str, home: Path, *, current: bool = False, trace: Path | None = None) -> dict:
    command = [str(python), "-I"]
    arguments = [str(Path(__file__).resolve()), "--probe", action, "--home", str(home)]
    if current:
        # Only the candidate process gets source imports. The released binary
        # always executes the external script with isolated site-packages.
        command += ["-c", f"import sys,runpy;sys.path.insert(0,{str(ROOT)!r});sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name='__main__')"]
    env = _probe_env(home)
    if trace is not None:
        command = _trace_command(trace) + command
    try:
        result = _run(*command, *arguments, cwd=home, env=env, timeout=75)
    except subprocess.CalledProcessError as exc:
        # These subprocesses receive only the sanitized fixture environment.
        raise RuntimeError(f"Isolated {action} probe failed:\n{exc.stderr[-6000:]}") from exc
    return json.loads(result.strip().splitlines()[-1])


def _artifacts(home: Path) -> dict[str, bytes]:
    state = home / "state"
    files = list(state.glob(".*.backup-lifecycle.json")) + list((state / "backups").rglob("*"))
    return {str(path.relative_to(state)): path.read_bytes() for path in files if path.is_file()}


def _logical_db(db: Path) -> str:
    with closing(sqlite3.connect(db)) as conn:
        return "\n".join(conn.iterdump())


def _column_values(conn: sqlite3.Connection, table: str) -> dict[tuple, tuple]:
    keys = [row[1] for row in sorted(conn.execute(f'PRAGMA table_info("{table}")'), key=lambda row: row[5]) if row[5]]
    columns = ", ".join(f'"{key}"' for key in keys)
    return {tuple(row[:-2]): tuple(row[-2:]) for row in conn.execute(
        f'SELECT {columns}, reader_contract_optional, reader_contract_default FROM "{table}"'
    )}


class BuildCapabilities(NamedTuple):
    predecessor_epoch: int | None
    compact_writer_epoch: int | None
    pre_cut_no_copy_epoch: int | None = None


def _require_position(db: Path, revision: str, epoch: int) -> None:
    with closing(sqlite3.connect(db)) as conn:
        stamps = conn.execute("SELECT version_num FROM alembic_version").fetchall()
        marker = conn.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone()
    if stamps != [(revision,)] or marker != (str(epoch),):
        raise RuntimeError(f"Expected fixture at {revision} epoch {epoch}; found {stamps}, {marker}")


def _protected_bytes(home: Path) -> dict[str, str]:
    paths = [*(home / 'state').rglob('*'), *(home / 'config').rglob('*')]
    result = {}
    for path in paths:
        if path.is_symlink():
            value = 'link:' + os.readlink(path)
        elif path.is_dir():
            value = 'directory'
        elif path.is_file():
            value = hashlib.sha256(path.read_bytes()).hexdigest()
        else:
            value = 'special'
        result[str(path.relative_to(home))] = value
    return result


def _ordinary_command(python: Path, home: Path, *, required: bool) -> bool:
    before = _protected_bytes(home)
    result = subprocess.run([str(python.parent / 'vibe'), 'task', 'list', '--global'], cwd=home,
                            env=_probe_env(home), capture_output=True, text=True, timeout=30)
    if not required:
        if result.returncode != 0:
            raise RuntimeError(f'Schema-complete ordinary opener was not admitted: {result.stderr!r}')
        return False
    try:
        reason = json.loads(result.stderr)
    except json.JSONDecodeError:
        reason = None
    if result.returncode != 1 or result.stdout or not isinstance(reason, dict) or (
        reason.get('schema_version'), reason.get('ok'), reason.get('kind'), reason.get('code'), reason.get('execution')
    ) != (1, False, 'error', 'service_update_pending', 'not_executed'):
        raise RuntimeError(f'Candidate ordinary command did not refuse with service_update_pending: '
                           f'exit={result.returncode}, stdout={result.stdout!r}, stderr={result.stderr!r}')
    if _protected_bytes(home) != before:
        raise RuntimeError('Refused candidate opener changed protected bytes')
    return True


class DatabaseCopyObserved(RuntimeError):
    """Scoped trace matched a main or owned private migration copy."""


def _trace_events(trace: str, owner: int | None) -> list[tuple[str, str, str]]:
    """Reassemble interleaved syscalls; require a terminal record for every traced task."""
    if not trace.endswith('\n'):
        raise RuntimeError('SQLite copy trace is missing or incomplete')
    pending: dict[str, tuple[str, str]] = {}
    active, finished, spawned = set(), set(), set()
    events = []
    root = None
    for line in trace.splitlines():
        match = re.fullmatch(r'(\d+)\s+(\S.*)', line)
        if not match:
            raise RuntimeError('SQLite copy trace is missing or incomplete')
        pid, event = match.groups()
        if root is None:
            root = pid
        if pid in finished:
            raise RuntimeError('SQLite copy trace has events after task exit')
        active.add(pid)
        if re.fullmatch(r'\+\+\+ (?:exited with \d+|killed by SIG\w+(?: \(core dumped\))?) \+\+\+', event):
            if pid in pending or (pid == root and event != '+++ exited with 0 +++'):
                raise RuntimeError('SQLite copy trace is missing or incomplete')
            finished.add(pid)
            continue
        if event.startswith('--- ') and event.endswith(' ---'):
            continue
        if resumed := re.fullmatch(r'<\.\.\. (\w+) resumed>(.*)', event):
            syscall, tail = resumed.groups()
            started, entry = pending.pop(pid, (None, None))
            if started != syscall:
                raise RuntimeError('SQLite copy trace has a resumed syscall without its entry')
            event = entry + tail
        elif entry := re.fullmatch(r'(\w+)\(.* <unfinished \.\.\.>', event):
            if pid in pending:
                raise RuntimeError('SQLite copy trace is missing or incomplete')
            pending[pid] = (entry[1], event.removesuffix(' <unfinished ...>'))
            continue
        if not (call := re.fullmatch(r'(\w+)\(.*\)\s+=\s+(.+)', event)):
            raise RuntimeError('SQLite copy trace has a missing or truncated syscall')
        syscall, result = call.groups()
        if re.search(r'"\.\.\.', event) and (syscall not in _BYTE_WRITES or '""...' not in event):
            raise RuntimeError('SQLite copy trace has a missing or truncated syscall')
        if syscall in ('clone', 'clone3', 'fork', 'vfork') and (child := re.match(r'([1-9]\d*)\b', result)):
            spawned.add(child[1])
        events.append((pid, syscall, event))
    if (not root or not events or (owner is not None and root != str(owner)) or pending
            or active != finished or spawned != active - {root}):
        raise RuntimeError('SQLite copy trace is missing or incomplete')
    return events


_BYTE_WRITES = frozenset({'write', 'writev', 'pwrite64', 'pwritev', 'pwritev2'})
_TRANSFER = frozenset({'copy_file_range', 'sendfile', 'splice'})
_TRACE_SYSCALLS = ('open,openat,openat2,creat,mkdir,mkdirat,rename,renameat,renameat2,'
                   'link,linkat,symlink,symlinkat,unlink,unlinkat,rmdir,clone,clone3,fork,vfork,'
                   'write,writev,pwrite64,pwritev,pwritev2,copy_file_range,sendfile,splice,'
                   'truncate,ftruncate,fallocate,ioctl,lseek,mmap')
_TRACE_NAMES = frozenset(_TRACE_SYSCALLS.split(','))
_TRACE_PATH = re.compile(r'"((?:[^"\\]|\\.)*)"|<(/[^>]+)>')
_TRACE_ERRNOS = frozenset(errno.errorcode.values())
_MKDIR = re.compile(r'mkdir\("([^"\\]+)", 0[0-7]+\)\s+=\s+')
_MKDIRAT = re.compile(r'mkdirat\((AT_FDCWD|-?\d+)(?:<(/[^>\\]+)>)?, "([^"\\]+)", 0[0-7]+\)\s+=\s+')


def _event_paths(event: str) -> list[str]:
    return [quoted or dirfd for quoted, dirfd in _TRACE_PATH.findall(event)]


def _mkdir_target(call: str, event: str) -> Path | None:
    """Resolve the pathname operand, not the base descriptor that -yy includes."""
    if call == 'mkdir' and (match := _MKDIR.match(event)):
        target, base = Path(match[1]), None
    elif call == 'mkdirat' and (match := _MKDIRAT.match(event)):
        target, base = Path(match[3]), match[2]
    else:
        return None
    if '..' in target.parts or (base and base.endswith(' (deleted)')):
        return None
    if target.is_absolute():
        return target
    return Path(base) / target if base else None


def _trace_failure_summary(pid: str, call: str, event: str, *, owner: str, home: Path | None,
                           stage: Path | None = None, published: Path | None = None) -> str:
    """Return only fixed labels and bounded numeric fields, never raw trace text."""
    redacted = _TRACE_PATH.sub('', event)
    result = redacted.rsplit(' = ', 1)[-1].split()
    code = result[0] if result and re.fullmatch(r'-?\d{1,19}', result[0]) else 'non-integer'
    if code == '-1' and len(result) > 1 and result[1] in _TRACE_ERRNOS:
        code += ' ' + result[1]
    if call in ('open', 'openat', 'openat2', 'creat'):
        flags = set(re.findall(r'\bO_[A-Z_]+\b', redacted))
        operation = ('create' if call == 'creat' or flags & {'O_CREAT', 'O_TMPFILE'} else
                     'open-for-write' if flags & {'O_WRONLY', 'O_RDWR', 'O_TRUNC'} else 'open-for-read')
    else:
        operation = next((label for calls, label in (
            ({'mkdir', 'mkdirat'}, 'mkdir'), ({'rename', 'renameat', 'renameat2'}, 'rename'),
            ({'unlink', 'unlinkat', 'rmdir'}, 'unlink'), ({'link', 'linkat', 'symlink', 'symlinkat'}, 'link'),
            (_BYTE_WRITES, 'write'), (_TRANSFER, 'copy'), ({'ftruncate', 'truncate'}, 'truncate'),
            ({'lseek'}, 'seek'), ({'mmap'}, 'map'), ({'ioctl'}, 'ioctl'), ({'fallocate'}, 'allocate'),
        ) if call in calls), 'other')
    roles = {'main.sqlite3': 'main-image', 'private.sqlite3': 'private-image', 'manifest': 'manifest',
             'main.sqlite3-journal': 'main-journal', 'private.sqlite3-journal': 'private-journal'}
    paths = set()
    target = _mkdir_target(call, event)
    for value in [str(target)] if target is not None else _event_paths(event):
        path = Path(value.removesuffix(' (deleted)'))
        if home is not None and not path.is_absolute():
            path = home / path
        for directory, role, shape in ((stage, 'stage-dir', 'state/mobile/<stage>'),
                                       (published, 'published-dir', 'state/mobile/<published>')):
            if directory is not None and path == directory:
                paths.add((role, shape))
                break
            if directory is not None and directory in path.parents:
                name = path.name if path.parent == directory and path.name in roles else None
                paths.add((roles[name] if name else 'other-cutover-file', f'{shape}/{name or "<other>"}'))
                break
        else:
            backups = home / 'state/backups' if home is not None else None
            if backups is not None and (path == backups or backups in path.parents):
                paths.add(('backup', 'state/backups/<entry>' if path != backups else 'state/backups'))
            else:
                paths.add(('outside-cutover', '<outside>'))
    return json.dumps({'syscall': call if call in _TRACE_NAMES else 'unknown', 'operation': operation,
                       'paths': [{'role': role, 'shape': shape} for role, shape in sorted(paths)],
                       'pid_role': 'service' if pid == owner else 'child', 'return_code': code}, sort_keys=True)


def _is_db_copy(syscall: str, event: str, home: Path | None) -> bool:
    if syscall in _BYTE_WRITES or syscall in ('ftruncate', 'truncate', 'fallocate', 'ioctl', 'lseek', 'mmap'):
        if syscall == 'ioctl' and re.search(r'\bFICLONE(?:RANGE)?\b', event):
            return True
        # SQLite page writes to an unexplained descriptor (including a name
        # without an extension) are never granted the live-registry exception.
        if home is not None and syscall in ('pwrite64', 'pwritev', 'pwritev2'):
            paths = _event_paths(event)
            if not paths:
                return True
            allowed = [home / 'state/vibe.sqlite', home / 'state/mobile/mobile.sqlite3']
            return Path(paths[0].removesuffix(' (deleted)')) not in {
                Path(str(path) + suffix) for path in allowed for suffix in ('', '-wal', '-shm', '-journal')
            }
        return False
    if syscall in _TRANSFER:
        return True
    if syscall in ('open', 'openat', 'openat2') and not re.search(r'\bO_(?:CREAT|TMPFILE|TRUNC)\b', event):
        return False
    if syscall in ('clone', 'clone3', 'fork', 'vfork'):
        return False
    # -yy decodes dirfd paths. Inspect source and destination of a rename or
    # link, so staged database creation cannot disappear with a later unlink.
    paths = _event_paths(event)
    if (mkdir_target := _mkdir_target(syscall, event)) is not None:
        paths.append(str(mkdir_target))
    if re.search(r'\bO_TMPFILE\b', event):
        return True
    live = {'vibe.sqlite', 'mobile.sqlite3', 'device-v1.sqlite3'}
    for path in paths:
        parts = Path(path).parts
        if not parts:
            continue
        name = parts[-1]
        if any(part.startswith(('avibe-sqlite-', 'baseline-', '.pair-')) for part in parts):
            return True
        if 'backups' in parts[:-1] or (name == 'backups' and syscall not in ('mkdir', 'mkdirat')):
            return True
        if name in live or any(name == db + suffix for db in live for suffix in ('-shm', '-wal', '-journal')):
            if name in live and syscall in ('unlink', 'unlinkat', 'rename', 'renameat', 'renameat2',
                                             'link', 'linkat', 'symlink', 'symlinkat'):
                return True
            # A live file or SQLite sidecar is allowed only at its actual state
            # path. The same basename elsewhere is a copy, not a sidecar.
            if home is None:
                continue
            state = home / 'state'
            expected = state if name.startswith('vibe.sqlite') else state / 'mobile'
            if Path(path).parent == expected or path == str((expected / name).relative_to(home)):
                continue
            if len(parts) == 1 and str(expected) in paths:
                continue
            if name == 'mobile.sqlite3' and syscall in ('mkdir', 'mkdirat'):
                continue
        if re.search(r'(?i)\.(?:sqlite3?|db)(?:\b|_)', name):
            return True
    return False


def _projection_lifecycle(events: list, projection: dict, *, owner: str, home: Path | None) -> set[int]:
    """Require one creation and one disjoint, bounded write pass per image.

    A final valid hash cannot excuse an earlier image, overwrite, truncate,
    unlink, clone, or second publication at the same path. File contents are
    never recorded. The caller verifies the retained format and source rows.
    """
    stage, published = Path(projection['stage']), Path(projection['published'])
    images = {role + '.sqlite3': details['bytes'] for role, details in projection['images'].items()}
    limits = {**images, 'manifest': projection['manifest_bytes']}
    created: dict[str, str] = {}
    writes: dict[str, list[tuple[int, int]]] = {}
    journals: set[str] = set()
    removed: set[str] = set()
    used = set()
    stage_pid = None
    moved = False

    def unexplained(reason: str, pid: str, call: str, event: str) -> DatabaseCopyObserved:
        summary = _trace_failure_summary(pid, call, event, owner=owner, home=home, stage=stage, published=published)
        return DatabaseCopyObserved(f'{reason}: {summary}')

    for index, (pid, call, event) in enumerate(events):
        paths = {Path(p.removesuffix(' (deleted)')) for p in _event_paths(event) if p}
        target = _mkdir_target(call, event)
        if target is not None:
            paths.add(target)
        scoped = {p for p in paths if p == stage or p == published or stage in p.parents or published in p.parents}
        if not scoped:
            continue
        used.add(index)
        result = event.rsplit(' = ', 1)[-1]
        success_zero = result == '0'
        if target == stage and stage_pid is None and success_zero and scoped == {stage}:
            stage_pid = pid
            continue
        if (target == stage and scoped == {stage} and pid == stage_pid and pid != owner and not moved
                and not created and re.fullmatch(r'-1 EEXIST(?: \([^\n]*\))?', result)):
            # mkdtemp created this exact directory; ensure_private_directory
            # retries mkdir. -yy can also include the cwd/dirfd, not a target.
            continue
        if call in ('rename', 'renameat', 'renameat2') and stage != published and scoped == {stage, published}:
            # The source and destination must be exactly these two paths in
            # that order, not a rename in the reverse direction or a replace.
            if (call != 'renameat2' or 'RENAME_NOREPLACE' not in event
                    or _event_paths(event) != [str(stage), str(published)]
                    or moved or pid != stage_pid or not success_zero
                    or set(created) != set(limits) | removed):
                raise unexplained('Device evidence directory was replaced or published out of order', pid, call, event)
            moved = True
            continue
        file_paths = scoped - {stage, published}
        if not file_paths and call in ('open', 'openat', 'openat2') and 'O_DIRECTORY' in event and 'O_CREAT' not in event:
            continue
        if len(file_paths) != 1:
            raise unexplained('Unexplained device evidence filesystem operation', pid, call, event)
        path = file_paths.pop()
        name = path.name
        journal = name.endswith('-journal') and name.removesuffix('-journal') in images
        if path.parent not in {stage, published} or (name not in limits and not journal):
            raise unexplained('Unexpected file in device evidence publication', pid, call, event)
        if call in ('open', 'openat', 'openat2'):
            if not any(flag in event for flag in ('O_CREAT', 'O_TRUNC', 'O_TMPFILE')):
                if name not in created or name in removed:
                    raise unexplained('Opened device evidence outside its creation lifetime', pid, call, event)
                continue
            if (name == 'manifest' and name in created and pid == stage_pid and not moved
                    and not writes.get(name) and 'O_TRUNC' in event and result[0].isdigit()):
                # Path.write_bytes opens the already-touched empty manifest.
                writes[name] = [(0, 0)]
                continue
            if (moved or pid != stage_pid or name in created or path.parent != stage or 'O_CREAT' not in event
                    or 'O_TMPFILE' in event or 'O_TRUNC' in event
                    or ('O_EXCL' not in event and not journal) or not result[0].isdigit()):
                raise unexplained('Device evidence was replaced or did not have one exclusive creation', pid, call, event)
            if journal and name.removesuffix('-journal') not in created:
                raise unexplained('Unbound device evidence journal', pid, call, event)
            created[name] = pid
            if journal:
                journals.add(name)
            continue
        if call in ('unlink', 'unlinkat') and journal and name in journals and name not in removed:
            if moved or pid != stage_pid or not success_zero:
                raise unexplained('Unexplained device evidence journal deletion', pid, call, event)
            removed.add(name)
            continue
        if call == 'lseek' and name in created and name not in removed:
            continue
        if call == 'mmap' and 'PROT_WRITE' not in event and name in created and name not in removed:
            continue
        if call in ('write', 'pwrite64') and not moved and name in created and name not in removed and pid == stage_pid:
            # -s 0: only sizes and offsets, never write payloads. SQLite images
            # use pwrite; the bounded manifest is a single sequential write.
            size = re.match(r'([1-9]\d*)\b', result)
            offset = re.search(r', (\d+)\)\s+=', event) if call == 'pwrite64' else None
            if size and (offset or (name == 'manifest' and writes.get(name, []) in ([], [(0, 0)]))):
                beginning = int(offset[1]) if offset else 0
                end = beginning + int(size[1])
                intervals = writes.setdefault(name, [])
                if (end <= limits.get(name, 16 * 1024)
                        and (sum(b - a for a, b in intervals) + int(size[1]) <= 16 * 1024 if journal
                             else not any(beginning < b and a < end for a, b in intervals))):
                    intervals.append((beginning, end))
                    continue
        raise unexplained('Unexplained write, replacement, or deletion of device evidence', pid, call, event)
    if not stage_pid or moved != (stage != published) or set(created) != set(limits) | journals or journals != removed:
        raise DatabaseCopyObserved('Device evidence lifecycle did not close')
    for name, limit in limits.items():
        if sum(b - a for a, b in writes.get(name, [])) != limit:
            raise DatabaseCopyObserved('Device evidence does not match the observed writes')
    return used


def _require_copy_free_trace(trace: str, *, owner: int | None = None, home: Path | None = None,
                             projection: dict | None = None) -> None:
    events = _trace_events(trace, owner)
    root = str(owner) if owner is not None else events[0][0]
    explained = _projection_lifecycle(events, projection, owner=root, home=home) if projection is not None else set()
    for index, (pid, syscall, event) in enumerate(events):
        if index not in explained and _is_db_copy(syscall, event, home):
            summary = _trace_failure_summary(pid, syscall, event, owner=root, home=home)
            raise DatabaseCopyObserved(f'Candidate attempted a database copy in the observed process tree: {summary}')


def _read_copy_trace(trace: Path, home: Path, *, owner: int | None = None, projection: dict | None = None) -> None:
    try:
        _require_copy_free_trace(trace.read_text(), owner=owner, home=home, projection=projection)
    finally:
        trace.unlink(missing_ok=True)


def _trace_command(trace: Path) -> list[str]:
    tracer = shutil.which('strace')
    if not tracer or sys.platform != 'linux':
        raise RuntimeError('The SQLite release proof requires Linux with strace for transient DB copies')
    # File names/fd paths remain decoded; -s 0 suppresses all write buffers.
    return [tracer, '-f', '--kill-on-exit', '-yy', '-s', '0', '-e', f'trace={_TRACE_SYSCALLS}', '-o', str(trace)]


def _verify_trace_observer(home: Path) -> None:
    # Fork through sh: both the child creation and the final absence must be
    # observed, not merely supported by the tracer's command-line parser.
    trace = home / 'observer-control.trace'
    backup = home / 'state/backups/avibe-sqlite-observer-control'
    trace_command = _trace_command(trace)
    control = home / 'observer.sqlite'
    with closing(sqlite3.connect(control)) as db, db:
        db.execute('CREATE TABLE control(value TEXT NOT NULL)')
        db.execute('INSERT INTO control VALUES (?)', ('synthetic',))
    print(_run(trace_command[0], '--version', timeout=10).splitlines()[0], flush=True)
    command = trace_command + ['sh', '-c', 'mkdir -p "$1" && cp "$2" "$1/vibe.sqlite.tmp" && '
                                       'cmp "$2" "$1/vibe.sqlite.tmp" && rm "$1/vibe.sqlite.tmp" && rmdir "$1"',
                                       'observer-control', str(backup), str(control)]
    try:
        _run(*command, cwd=home, env=_probe_env(home), timeout=20)
        trace_text = trace.read_text()
        events = _trace_events(trace_text, None)
        root_pid = events[0][0]
        created = any(pid != root_pid and call in ('open', 'openat', 'openat2', 'creat')
                      and 'vibe.sqlite.tmp' in event and ('O_CREAT' in event or call == 'creat')
                      for pid, call, event in events)
        removed = any(call in ('unlink', 'unlinkat') and 'vibe.sqlite.tmp' in event for _, call, event in events)
        if backup.exists() or not created or not removed:
            raise RuntimeError('Transient SQLite copy observer did not see the test file created and deleted')
        try:
            _require_copy_free_trace(trace_text, home=home)
        except DatabaseCopyObserved:
            print('Transient SQLite copy observer control: detected one created and deleted fixture', flush=True)
            return
        raise RuntimeError('Transient SQLite copy observer did not reject the create/delete control')
    finally:
        trace.unlink(missing_ok=True)


def _candidate_service_command(python: Path, home: Path, trace: Path, pid_path: Path) -> list[str]:
    launcher = home / 'start-proof-service.sh'
    # The live census examines every argv, including strace's. Keep the
    # recognized service entry out of the observer's args, not out of the
    # actual service's args. The exec keeps the recorded PID.
    with launcher.open('x') as script:
        script.write('#!/bin/sh\nset -eu\nprintf "%s\\n" "$$" > "$1"\nexec "$2" -IB -m vibe.service_main\n')
    return _trace_command(trace) + ['sh', str(launcher), str(pid_path), str(python)]


def _run_candidate_service(python: Path, home: Path, *, expected_position: tuple, pairing: dict,
                           source: dict | None = None) -> dict | None:
    env = _probe_env(home)
    trace = home / 'service.trace'
    pid_path = home / 'candidate-service.pid'
    with (home / 'service.out').open('w+') as log:
        process = subprocess.Popen(
            _candidate_service_command(python, home, trace, pid_path),
            cwd=home, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            ready = run_probe(python, 'service-ready', home)
            if process.poll() is not None or ready['pid'] != int(pid_path.read_text()):
                raise RuntimeError('The answering service was not the launched candidate')
            if tuple(ready['position']) != expected_position or ready['pairing'] != pairing:
                raise RuntimeError('Serving candidate did not reach head with the released pairing intact')
        except Exception:
            log.seek(0)
            print(log.read()[-6000:], file=sys.stderr, flush=True)
            raise
        finally:
            if process.poll() is None:
                if pid_path.exists():
                    try:
                        os.kill(int(pid_path.read_text()), signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
        if not ready.get('storage') or not Path(ready['storage']).is_relative_to(python.parent.parent):
            raise RuntimeError('Readiness client imported the wrong binary')
        if process.returncode != 0:
            raise RuntimeError(f'Candidate service/trace terminated with exit {process.returncode}')
    try:
        projection = None
        if source is not None:
            (home / 'projection-sources.json').write_text(json.dumps(source))
            projection = run_probe(python, 'projection-files', home)
            if (projection.get('storage'), projection.get('version')) != (ready['storage'], ready['version']):
                raise RuntimeError('Device evidence verification imported the wrong candidate wheel')
        _read_copy_trace(trace, home, owner=ready['pid'], projection=projection)
        return projection
    finally:
        trace.unlink(missing_ok=True)


def _build_candidate(work: Path) -> Path:
    _verify_trace_observer(work)
    wheel_dir = work / 'candidate-wheel'
    try:
        _run('uv', 'build', '--wheel', '--out-dir', str(wheel_dir), cwd=ROOT, timeout=180)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f'Candidate wheel build failed before the release proof:\n{exc.stderr[-4000:]}') from exc
    [wheel] = wheel_dir.glob('avibe_os-*-py3-none-any.whl')
    venv = work / 'candidate'
    _run('uv', 'venv', '--python', sys.executable, str(venv), timeout=60)
    python = venv / 'bin/python'
    _run('uv', 'pip', 'install', '--python', str(python), str(wheel), timeout=180)
    version = wheel.name.split('-')[1]
    print(json.dumps({'candidate_wheel': wheel.name, 'version': version,
                      'digest': 'sha256:' + hashlib.sha256(wheel.read_bytes()).hexdigest(),
                      'source_sha': _run('git', '-C', str(ROOT), 'rev-parse', 'HEAD').strip()}), flush=True)
    return python


def _verify_cut_release(python: Path, candidate: Path, history_python: Path, home: Path,
                        reader: dict, *, strict: bool) -> int | None:
    profile = run_probe(candidate, 'contract-profile', home)
    if not Path(profile['storage']).is_relative_to(candidate.parent.parent) or not profile['cut']:
        raise RuntimeError(f'Candidate proof did not import the installed cut-bearing wheel: {profile}')
    history = run_probe(history_python, 'contract-profile', home)
    if not Path(history['storage']).is_relative_to(history_python.parent.parent) or history.get('compact') != 3:
        raise RuntimeError(f'Released compact-history writer is not authorized at epoch 3: {history}')
    db = home / 'state/vibe.sqlite'
    run_id = uuid4().hex
    (home / 'proof-id').write_text(run_id)
    print(json.dumps({'cut_release_run': run_id, 'installed_candidate': profile,
                      'installed_fallback': reader, 'installed_compact_history_writer': history}), flush=True)

    def probe(action, role):
        interpreter, identity = {'history': (history_python, history), 'fallback': (python, reader),
                                 'candidate': (candidate, profile)}[role]
        result = run_probe(interpreter, action, home)
        if any(result.get(key) != identity[key] for key in ('version', 'storage')):
            raise RuntimeError(f'{action}: wrong installed {role} binary: {result}')
        if action in ('epoch3-read', 'epoch3-seed', 'epoch3-exercise', 'epoch3-return', 'projection-seed', 'projection-read'):
            if set(result) != {'version', 'storage', 'stage', 'verdict'} or result.get('stage') != action:
                raise RuntimeError(f'Unexpected {action} probe result: {result}')
            if result['verdict'] != 'passed':
                raise RuntimeError(f'{role} {action}: {result["verdict"]}')
        return result

    probe('epoch3-prepare', 'history')
    _require_position(db, profile['parent'], 3)
    probe('seed', 'history')
    pairing = probe('seed-pairing', 'history')['pairing']
    probe('seed-phone', 'history')
    for action in ('epoch3-seed', 'projection-seed', 'epoch3-read', 'projection-read'):
        probe(action, 'history')
    _require_position(db, profile['parent'], 3)
    missing = probe('held-schema', 'candidate')['missing']
    # A schema-complete older target legitimately admits local commands. Only
    # the exact 3.2.13 contract requires refusal even if the schema check says
    # otherwise. Admission is never logged or counted as refusal evidence.
    refused = _ordinary_command(candidate, home, required=strict or bool(missing))
    _require_position(db, profile['parent'], 3)
    head = profile['revision'], profile['epoch']
    if head[0] == profile['parent'] or head[1] < 4:
        raise RuntimeError(f'Candidate is not crossing the device cut: {head}')
    # Both runs start with the same released, real device rows and identity.
    # This fixture copy is made before observing either service, on synthetic
    # data only. Bulk history is added with the released application writer.
    source = probe('projection-sources', 'candidate')
    bulk_home = home.with_name(f'{home.name}-bulk')
    shutil.copytree(home, bulk_home)
    bulk = run_probe(history_python, 'seed-bulk-history', bulk_home)
    if (bulk['version'], bulk['storage'], bulk['new_messages']) != (history['version'], history['storage'], 1024):
        raise RuntimeError('Bulk projection comparison did not use the released application writer')
    bulk_source = run_probe(candidate, 'projection-sources', bulk_home)
    probe_tools = runpy.run_path(str(Path(__file__).with_name('sqlite_cut_release_probe.py')))
    if (bulk_source.get('version'), bulk_source.get('storage')) != (profile['version'], profile['storage']):
        raise RuntimeError('Bulk projection source reader was not the installed candidate')
    if (source['sections'] != bulk_source['sections'] or
            bulk_source['bytes']['main'] - source['bytes']['main'] < probe_tools['MIN_BULK_GROWTH']):
        raise RuntimeError('Paired comparison needs identical device rows and significantly different physical main databases')
    projections = {}
    for label, root, input_facts in [('ordinary', home, source), ('large-history', bulk_home, bulk_source)]:
        projections[label] = _run_candidate_service(candidate, root, expected_position=head, pairing=pairing,
                                                    source=input_facts)
        _require_position(root / 'state/vibe.sqlite', *head)
        probe_tools['integrity'](root / 'state/vibe.sqlite')
    if projections['ordinary']['images'] != projections['large-history']['images']:
        raise RuntimeError('The paired projection depends on unrelated application history')
    print(json.dumps({'cut_release_run': run_id, 'paired_projection': {
        label: {key: result[key] for key in ('source_bytes', 'images', 'max_image_bytes', 'total_image_bytes', 'manifest_bytes')}
        | {'publication': 'baseline-<cut>-<stage>' if result['retained'] else '.pair-<cut>-<stage> → baseline-<cut>'}
        for label, result in projections.items()}, 'fixed_image_bounds': probe_tools['PROJECTION_MAX']}), flush=True)
    integrity = probe_tools['integrity']
    for action in ('read-seed', 'epoch3-read', 'projection-read', 'write-head'):
        probe(action, 'candidate')
    print(json.dumps({'cut_release_run': run_id, 'held_refusal': refused, 'served_no_copy': True,
                      'revision': head[0], 'epoch': head[1]}), flush=True)
    if head[1] not in reader['supported_epochs']:
        before = _logical_db(db), _artifacts(home)
        if probe('open', 'fallback').get('refused') is not True or (_logical_db(db), _artifacts(home)) != before:
            raise RuntimeError('Unsupported predecessor failed the exact-head no-mutation refusal control')
        if strict:
            raise RuntimeError(f'Required stable v3.2.12 cannot admit crossed candidate epoch {head[1]}')
        print(json.dumps({'cut_release_run': run_id, 'crossed_round_trip': 'unsupported-epoch (negative control)'}), flush=True)
        return None
    # Prove the exact candidate revision before any synthetic future-schema control.
    before, backups = _logical_db(db), _artifacts(home)
    released_open = probe('open', 'fallback')
    if released_open.get('refused') is not False:
        raise RuntimeError(f'Released predecessor refused the real crossed candidate revision: {released_open.get("reason")}')
    for action in ('epoch3-read', 'projection-read', 'read-seed'):
        probe(action, 'fallback')
    if (_logical_db(db), _artifacts(home)) != (before, backups):
        raise RuntimeError('Released predecessor read mutated the crossed home')
    probe('exercise', 'fallback')
    for action in ('verify', 'epoch3-read', 'projection-read'):
        probe(action, 'candidate')
    if probe('read-pairing', 'candidate')['pairing'] != pairing:
        raise RuntimeError('Crossed round trip changed the released pairing')
    _require_position(db, *head)
    integrity(db)
    _verify_future_schema(python, home, reader['supported_epochs'], head[1], candidate=candidate, history=True)
    print(json.dumps({'cut_release_run': run_id, 'crossed_round_trip': 'passed'}), flush=True)
    return head[1]


def verify_predecessor(python: Path, home: Path, *, expected_version: str, require_refusal: bool = False,
                       history_python: Path | None = None, candidate: Path | None = None,
                       strict: bool = False, release_mode: bool = False) -> BuildCapabilities:
    identity = run_probe(python, "identity", home)
    if identity["version"] != expected_version or not Path(identity["storage"]).is_relative_to(python.parent.parent):
        raise RuntimeError(f"Probe imported the wrong predecessor: {identity}")
    print(json.dumps({"previous_binary": identity}), flush=True)
    if not require_refusal and (release_mode or strict or candidate is not None or history_python is not None):
        if candidate is None or history_python is None:
            raise RuntimeError('The cut proof needs both an installed candidate and a released compact-history writer')
        epoch = _verify_cut_release(python, candidate, history_python, home, identity, strict=strict)
        return BuildCapabilities(epoch, None)
    predecessor_epoch = _verify_migration(python, home, identity["supported_epochs"])
    if require_refusal and predecessor_epoch is not None:
        raise RuntimeError('The negative floor control unexpectedly admitted the candidate')
    proofs = BuildCapabilities(predecessor_epoch, None)
    print(json.dumps({"verified_capabilities": proofs._asdict()}), flush=True)
    return proofs


def _verify_migration(python: Path, home: Path, supported_epochs: list[int]) -> int | None:
    run_probe(python, "seed", home)
    run_probe(python, "exercise", home)
    run_probe(Path(sys.executable), "seed-head", home, current=True)
    db = home / "state" / "vibe.sqlite"
    with closing(sqlite3.connect(db)) as conn:
        epoch = json.loads(conn.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone()[0])
    if epoch not in supported_epochs:
        # Test the actual candidate revision, not just an artificial future stamp.
        # This is the trace-only floor refusal, before backup/import/repair.
        before, artifacts = _logical_db(db), _artifacts(home)
        assert run_probe(python, "open", home)["refused"]
        assert _logical_db(db) == before and _artifacts(home) == artifacts
        print(json.dumps({"reader_contract": "not-applicable", "reason": "predecessor lacks this epoch", "epoch": epoch}), flush=True)
        return None
    return _verify_future_schema(python, home, supported_epochs, epoch)


def _verify_future_schema(python: Path, home: Path, supported_epochs: list[int], epoch: int,
                          *, candidate: Path | None = None, history: bool = False) -> int:
    db = home / 'state/vibe.sqlite'
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE alembic_version SET version_num=?", (FUTURE_REVISION,))
        for table in TABLES:
            conn.execute(f'ALTER TABLE "{table}" ADD COLUMN reader_contract_optional TEXT')
            conn.execute(f'ALTER TABLE "{table}" ADD COLUMN reader_contract_default INTEGER NOT NULL DEFAULT 17')
            conn.execute(f'UPDATE "{table}" SET reader_contract_optional=?, reader_contract_default=23', (table,))
        conn.execute("CREATE TABLE reader_contract_independent(id TEXT PRIMARY KEY, body TEXT)")
        conn.execute("INSERT INTO reader_contract_independent VALUES ('new', 'preserve')")
        before_columns = {table: _column_values(conn, table) for table in TABLES}
        receipts = conn.execute("SELECT key, value_json, updated_at FROM state_meta WHERE key IN "
                                "('compatibility_epoch', 'json_import_completed_at', 'background_json_import_completed_at') "
                                "ORDER BY key").fetchall()
    artifacts, before = _artifacts(home), _logical_db(db)
    assert not run_probe(python, 'open', home)['refused']
    if history:
        for action in ('epoch3-read', 'projection-read'):
            result = run_probe(python, action, home)
            if result.get('verdict') != 'passed' or result.get('stage') != action:
                raise RuntimeError(f'{action} on compatible future stamp failed: {result}')
    assert _logical_db(db) == before and _artifacts(home) == artifacts
    run_probe(python, "exercise", home)
    run_probe(candidate or Path(sys.executable), 'verify', home, current=candidate is None)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [(FUTURE_REVISION,)]
        assert conn.execute("SELECT key, value_json, updated_at FROM state_meta WHERE key IN "
                            "('compatibility_epoch', 'json_import_completed_at', 'background_json_import_completed_at') "
                            "ORDER BY key").fetchall() == receipts
        assert conn.execute("SELECT * FROM reader_contract_independent").fetchall() == [("new", "preserve")]
        for table, existing in before_columns.items():
            after = _column_values(conn, table)
            assert all(after.get(key) == value for key, value in existing.items()), f"{table}: old writer lost new values"
            assert all(value == (None, 17) for key, value in after.items() if key not in existing), f"{table}: omitted defaults"
        session = json.loads((home / "rows.json").read_text())["session"]
        payload = conn.execute("SELECT metadata_json FROM agent_sessions WHERE id=?", (session,)).fetchone()[0]
        assert json.loads(payload)["reader_contract_extra"] == EXTRA
    assert _artifacts(home) == artifacts
    if history:
        result = run_probe(python, 'epoch3-exercise', home)
        if result.get('verdict') != 'passed':
            raise RuntimeError(f'Historical duplicate/catalog cleanup failed after the round trip: {result}')
        run_probe(candidate, 'epoch3-return', home)
    # A real protocol reader also refuses unsupported epochs without mutations.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE state_meta SET value_json=? WHERE key='compatibility_epoch'", (str(max(supported_epochs) + 1),))
    before = _logical_db(db)
    assert run_probe(python, "open", home)["refused"]
    assert _logical_db(db) == before and _artifacts(home) == artifacts
    print(json.dumps({"reader_contract": "passed", "verified_epoch": epoch}), flush=True)
    return epoch


def activate_build(proofs: BuildCapabilities) -> None:
    approved = {'predecessor_epoch': proofs.predecessor_epoch, 'compact_writer_epoch': proofs.compact_writer_epoch,
                'pre_cut_no_copy_epoch': proofs.pre_cut_no_copy_epoch}
    if any(epoch is not None and (type(epoch) is not int or epoch < 1) for epoch in approved.values()):
        raise RuntimeError('Invalid SQLite capability literal')
    path = ROOT / "storage" / "compatibility.py"
    source = path.read_text(encoding="utf-8")
    for name, epoch in (("VERIFIED_PREDECESSOR_EPOCH", proofs.predecessor_epoch),
                        ('VERIFIED_COMPACT_WRITER_EPOCH', proofs.compact_writer_epoch),
                        ('VERIFIED_PRE_CUT_NO_COPY_EPOCH', proofs.pre_cut_no_copy_epoch)):
        prefix = f"{name}: int | None = "
        source, count = re.subn(rf"(?m)^{re.escape(prefix)}(?:None|[1-9][0-9]*)$", prefix + repr(epoch), source)
        if count != 1 or len(re.findall(rf"(?m)^{name}\b", source)) != 1:
            raise RuntimeError(f"Missing/ambiguous build capability literal: {name}")
    path.write_text(source, encoding="utf-8")


def _published_wheel(repo: str, release: dict, directory: Path) -> tuple[Path, dict]:
    from scripts.release_package_version import package_version_from_release_tag

    tag = release['tag_name']
    version = package_version_from_release_tag(tag)
    name = f'avibe_os-{version}-py3-none-any.whl'
    asset = next((asset for asset in release['assets'] if asset['name'] == name), None)
    if asset is None or not re.fullmatch(r'sha256:[0-9a-f]{64}', asset.get('digest') or ''):
        raise RuntimeError(f'Published predecessor {tag} lacks a checksummed {name}')
    _run('gh', 'release', 'download', tag, '--repo', repo, '--pattern', name, '--dir', str(directory), '--clobber')
    wheel = directory / name
    digest = 'sha256:' + hashlib.sha256(wheel.read_bytes()).hexdigest()
    if digest != asset['digest']:
        raise RuntimeError(f'Published predecessor wheel checksum mismatch: {tag} {name}')
    print(json.dumps({'previous_release': tag, 'published_at': release['published_at'], 'wheel': name, 'digest': digest}), flush=True)
    return wheel, asset


def _stable_release(repo: str, tag: str) -> dict:
    release = json.loads(_run('gh', 'api', f'repos/{repo}/releases/tags/{tag}'))
    if (release.get('tag_name') != tag or not release.get('published_at')
            or release.get('draft') is not False or release.get('prerelease') is not False):
        raise RuntimeError(f'The SQLite proof needs the published stable {tag} wheel')
    return release


def _install_wheel(wheel: Path, venv: Path) -> Path:
    _run('uv', 'venv', '--python', sys.executable, str(venv), timeout=60)
    python = venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    try:
        _run('uv', 'pip', 'install', '--python', str(python), str(wheel), timeout=180)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f'Failed to install proof wheel {wheel.name}:\n{exc.stderr[-4000:]}') from exc
    return python


def _verify_pre_cut(repo: str, work: Path, candidate: Path, parent_reader: Path) -> int:
    # One representative released below-parent writer, not a second history sweep.
    release = _stable_release(repo, ADDITIVE_WRITER_TAG)
    wheel, _ = _published_wheel(repo, release, work)
    venv = work / 'pre-cut-writer'
    old = _install_wheel(wheel, venv)
    home = work / 'pre-cut-home'
    identity = run_probe(old, 'identity', home)
    if identity['version'] != '3.2.9' or not Path(identity['storage']).is_relative_to(venv):
        raise RuntimeError(f'Wrong binary for the independent pre-cut proof: {identity}')
    _probe_env(home)
    (home / 'proof-id').write_text(uuid4().hex)
    run_probe(old, 'seed', home)
    pairing = run_probe(old, 'seed-pairing', home)['pairing']
    before = _artifacts(home)
    trace = work / 'additive-parent.trace'
    profile = run_probe(candidate, 'additive-parent', home, trace=trace)
    _read_copy_trace(trace, home, owner=profile['pid'])
    if not Path(profile['storage']).is_relative_to(candidate.parent.parent):
        raise RuntimeError('Independent additive proof ran the wrong candidate binary')
    if before != _artifacts(home):
        raise RuntimeError('The low-space additive parent path changed backups')
    db = home / 'state/vibe.sqlite'
    _require_position(db, profile['revision'], 3)
    contents = _logical_db(db)
    run_probe(parent_reader, 'read-seed', home)
    if run_probe(parent_reader, 'read-pairing', home)['pairing'] != pairing or _logical_db(db) != contents:
        raise RuntimeError('The additive parent reader changed released data or pairing')
    # Separate historical edge: clone-first, capacity refusal/omission and rollback.
    # These are exact-graph mechanism controls, not a wheel or rollback claim.
    run = subprocess.run([sys.executable, '-m', 'pytest', '-p', 'no:asyncio', '-q',
        'tests/test_epoch3_low_space.py::test_exact_boundary_clones_before_reserve_or_copies_or_omits',
        'tests/test_epoch3_low_space.py::test_real_clone_errors_never_authorize_omission',
        'tests/test_epoch3_low_space.py::test_unproved_paths_keep_reserve_before_any_clone',
        'tests/test_epoch3_low_space.py::test_partial_conversion_rolls_back_schema_epoch_and_notice'], cwd=ROOT, timeout=180)
    if run.returncode:
        raise RuntimeError('Historical 0088→0089 clone/space/rollback control failed')
    print(json.dumps({'pre_cut_no_copy_epoch': 3, 'additive_parent': profile['revision'],
                      'historical_clone_controls': 'passed'}), flush=True)
    return 3


def main(argv: list[str] | None = None) -> int:
    if not __debug__:
        raise RuntimeError("SQLite predecessor verification requires Python assertions")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default="avibe-bot/avibe")
    parser.add_argument("--release-tag", help="Target being published (excluded from predecessor selection)")
    parser.add_argument('--activate', action='store_true', help='Fill independently proven release build capability literals')
    parser.add_argument("--require-refusal", action="store_true", help="Negative floor control: require unsupported-reader refusal, never activate")
    parser.add_argument('--probe', choices=('identity', 'prepare-head', 'post-cut-openers', 'seed', 'seed-head', 'open',
                                            'exercise', 'verify', 'projection-seed', 'projection-read', 'write-head',
                                            'epoch3-prepare', 'epoch3-seed', 'epoch3-read', 'epoch3-exercise', 'epoch3-return',
                                            'seed-pairing', 'read-pairing', 'service-ready', 'contract-profile', 'read-seed',
                                            'additive-parent', 'held-schema', 'seed-phone', 'seed-bulk-history',
                                            'projection-sources', 'projection-files'),
                        help=argparse.SUPPRESS)
    parser.add_argument("--home", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.probe:
        print(json.dumps(_probe(args.probe, args.home)))
        return 0
    sys.path.insert(0, str(ROOT))
    if args.activate and not args.release_tag:
        parser.error('--activate requires an explicit release tag')
    if args.require_refusal and (_requires_3212(args.release_tag) or args.activate):
        parser.error('--require-refusal cannot be a release-qualification run')
    from scripts.release_package_version import package_version_from_release_tag

    release = previous_release(args.repo, release_tag=args.release_tag)
    tag = release["tag_name"]
    version = package_version_from_release_tag(tag)
    strict = _requires_3212(args.release_tag)
    with tempfile.TemporaryDirectory(prefix='sqlite-predecessor-') as directory:
        home = Path(directory).resolve()
        wheel, asset = _published_wheel(args.repo, release, home)
        python = _install_wheel(wheel, home / 'venv')
        compact_release = compact_asset = None
        candidate = history_python = None
        if not args.require_refusal:
            compact_release = release if tag == COMPACT_HISTORY_TAG else _stable_release(args.repo, COMPACT_HISTORY_TAG)
            if compact_release == release:
                history_python = python
            else:
                compact_wheel, compact_asset = _published_wheel(args.repo, compact_release, home)
                history_python = _install_wheel(compact_wheel, home / 'compact-writer')
            candidate = _build_candidate(home)
        proofs = verify_predecessor(python, home / 'state-proof', expected_version=version,
                                    require_refusal=args.require_refusal, candidate=candidate,
                                    history_python=history_python, strict=strict, release_mode=bool(args.release_tag))
        if not args.require_refusal:
            proofs = proofs._replace(pre_cut_no_copy_epoch=_verify_pre_cut(args.repo, home, candidate, history_python))
        current = previous_release(args.repo, release_tag=args.release_tag)
        if current['tag_name'] != tag or asset not in current.get('assets', ()):
            raise RuntimeError('Published predecessor changed during verification; rerun against the actual asset')
        if compact_asset is not None and compact_asset not in _stable_release(args.repo, COMPACT_HISTORY_TAG).get('assets', ()):
            raise RuntimeError('Published compact-history wheel changed during verification')
    if args.require_refusal:
        return 0
    from storage.compatibility import VERIFIED_COMPACT_WRITER_EPOCH, VERIFIED_PRE_CUT_NO_COPY_EPOCH, VERIFIED_PREDECESSOR_EPOCH

    if strict and proofs.predecessor_epoch != 4:
        raise RuntimeError('Missing exact stable v3.2.12 crossed read/write proof')
    # Publishing reruns the tests, not the decision to drop a reviewed source claim.
    if VERIFIED_PREDECESSOR_EPOCH is not None and VERIFIED_PREDECESSOR_EPOCH != proofs.predecessor_epoch:
        raise RuntimeError('This source enables head no-copy without a passing published-predecessor contract')
    if VERIFIED_COMPACT_WRITER_EPOCH is not None and VERIFIED_COMPACT_WRITER_EPOCH != proofs.compact_writer_epoch:
        raise RuntimeError('This source enables compact writes without a passing epoch-3 writer contract')
    if proofs.pre_cut_no_copy_epoch != VERIFIED_PRE_CUT_NO_COPY_EPOCH or proofs.pre_cut_no_copy_epoch != 3:
        raise RuntimeError('Missing independent pre-cut no-copy and clone/space proof')
    if args.release_tag and proofs.predecessor_epoch is None:
        raise RuntimeError('Missing crossed published-predecessor proof')
    if args.activate:
        activate_build(proofs)
    print(json.dumps({'verified_capabilities': proofs._asdict(), 'activated': args.activate}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
