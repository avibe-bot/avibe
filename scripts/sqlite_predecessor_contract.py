#!/usr/bin/env python3
"""Verify released predecessor storage behavior and independent build capabilities.

Ordinary CI labels the published binary it tested. The 3.2.13 release promise
requires stable v3.2.12, the real service and a same-home write round trip.
Only then may publishing stamp the verified predecessor epoch. Isolated -I probe
children import the selected wheel, not this checkout's product modules.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
import errno
import hashlib
from http.client import HTTPException
import importlib.metadata
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
from typing import NamedTuple, TypedDict
from urllib import request as http
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
FUTURE_REVISION = "20991231_9999"
# Text is persisted twice (plain and rich message content). Keep enough real
# allocated data to exceed the floor and gap, without an unbounded seed WAL.
BULK_MESSAGES = 1152
BULK_BATCH = 32
BULK_TEXT = 'synthetic release proof. ' * 7000
COMPACT_RC_TAG = 'gh-v3.2.12rc9'
COMPACT_RC_WHEEL = 'avibe_os-3.2.12rc9-py3-none-any.whl'
COMPACT_RC_DIGEST = 'sha256:810dde810219e3fd620ee4511da5ef06702e563fc550803b02f271fe13b5aa6d'
COMPACT_HISTORY_TAG = 'v3.2.11'
ADDITIVE_WRITER_TAG = 'v3.2.9'
REGISTRY_WAL = 'state/vibe.sqlite-wal'
REGISTRY_SHM = 'state/vibe.sqlite-shm'
REGISTRY_JOURNAL = 'state/vibe.sqlite-journal'
MIGRATION_LOCK = 'state/migration.lock'
WAL_HEADER_BYTES = 32
SHM_REGION_BYTES = 32 * 1024
STRICT_PREDECESSOR = 'v3.2.12'
PREVIEW_LIMIT = '3.2.13 fall-back: NOT PROVED (stable v3.2.12 unpublished)'
# Independent release-proof expectations for revisions strictly after the device cut.
# A UNIQUE index or constraint on a pre-existing table, or an INDEXED BY without a fallback,
# is never "needs nothing".
OPENER_NEEDS_NOTHING = frozenset({
    '20261209_0108',  # Five performance indexes; no required schema.
    '20261213_0111',  # Optional restore-point tables; no ordinary opener depends on them.
    '20261213_0112',  # Independent optional root index; no return writer in the predecessor.
    '20261213_0113',  # Optional Session overrides; ordinary Turns also work without this table.
    '20261213_0114',  # Covering index on session_turns for interrupted Vibey recovery; no required schema.
    '20261213_0115',  # Covering index on messages for unread_counts() scope aggregation; no required schema.
    '20261214_0117',  # Browser handovers belong to the optional browser connection.
    '20261216_0120',  # Covering index on agent_runs for recall sessions parent_session_id lookup; no required schema.
    '20261217_0121',  # Job-watch reads retry unpinned via try_read_index on pre-upgrade homes.
    '20261218_0123',  # Historical job owner lookup does not require its expression index.
    '20261220_0126',  # Unpinned non-unique duplicates/prefixes: no new schema or change to old reads/writes.
    # Neither opener pins ix_messages_scope_unread. Both use ix_messages_unread_scope / ix_messages_unread_session
    # for unread counts; ix_messages_scope_created still serves _scope_has_history and the scope_id FK cascade.
    '20261220_0127',
    '20261220_0129',  # No-op. rc7's optional indexes are harmless to rc6, rc7 and rc8.
    '20261221_0131',  # Optional Turn-end index; no table, column or hard hint change.
    '20261221_0135',  # Optional envelope class seeks; missing index hints retry unhinted.
    '20261228_0154',  # Optional index for the owner's list of letters; no required schema.
    '20261225_0146',  # Neither opener needs the optional proof table (unique within it) or the nullable session link.
    # Strict left-prefix duplicate of ix_messages_session_created_id; v3.3.0/rc7/rc8 all use _id.
    '20270102_0169',
})
OPENER_REQUIRES_REFUSAL = frozenset({
    '20261209_0109',
    '20261209_0110',
    '20261214_0116',  # Ordinary open checks device_channel_link_kinds in model metadata, even without device links.
    '20261215_0118',  # Model-metadata table required by head admission, delete, and sweep paths.
    '20261215_0119',  # Ordinary open checks browser_account_links in model metadata, even with the browser channel off.
    '20261217_0122',  # Ordinary open checks browser_handover_grants in model metadata.
    '20261219_0124',  # Ordinary open checks secure_issued_at in model metadata.
    '20261219_0125',  # Ordinary open and Session deletion require session_status in model metadata.
    '20261220_0128',  # Ordinary envelope writes require the additive table in model metadata.
    '20261220_0130',  # Head admission requires session_envelopes.answered_at in model metadata.
    '20261221_0133',  # Head admission requires the mail_letters table even with the switch off.
    '20261221_0134',  # Ordinary open and Session deletion require session_digest_runs.
    '20261221_0136',  # Head admission requires topics and topic_messages even with the switch off.
    '20261222_0137',  # Head admission requires the three message revision tables even with the switch off.
    '20261223_0138',  # Head admission and confirmed reset require peer mail tables even with the switch off.
    '20261224_0139',  # Required mailbox address and friendship tables.
    '20261225_0140',  # Task edits and resume write the cron clock in the definition transaction.
    '20261225_0141',  # Head admission requires all three mail_outbox retry columns in model metadata even with mail off.
    '20261228_0156',  # Pairing reset clears ordinary mail that is on its way even with mail off; its index is optional.
    '20261225_0142',  # Pairing reset clears private friend work even with mail off.
    '20261225_0143',  # Direct Agent Run admission requires the numbered message ledger.
    '20261225_0144',  # Reads must know which letters may arm notices.
    '20261225_0145',  # Room references require the additional columns on that ledger.
    '20261225_0147',  # Exchange assigns a local message number to each new letter.
    '20261225_0148',  # Every Delivery read names the room column.
    '20261226_0149',  # Ordinary open checks browser_handover_grants.topic_id in model metadata.
    '20261226_0150',  # Head admission requires mail_known, and every mail read names the stranger column.
    '20261226_0151',  # A mail read names the outside column.
    '20261228_0157',  # Message marks are required model tables; only the service may upgrade a held home.
    '20261228_0153',  # Session projections include marked_unread_at.
    '20261228_0155',  # Head admission and Vault factor reads require the new nullable custody columns.
    '20261227_0152',  # Head admission requires the two message_search_words tables in model metadata.
    '20261229_0158',  # Head admission requires the Surface registry tables in model metadata.
    '20261229_0160',  # Head admission requires the tables of matters in hand and waits in model metadata.
    '20261229_0159',  # Head admission requires the topic column of mail_sending in model metadata, even with mail off.
    '20261230_0161',  # A mail read names the enclosed column.
    '20261231_0165',  # Head admission requires the known-device tables and the activity detail column in model metadata.
    '20261230_0162',  # Head admission requires definition_revisions in model metadata.
    '20261231_0163',  # Head admission requires live_activity_trackings scope/last_busy_at/last_turn_id in model metadata.
    '20270102_0168',  # Matter scans require session_waits.waiting_since, even when old rows have no value.
    '20270102_0170',  # Head admission requires the tables of the device passkeys in model metadata.
    '20270102_0171',  # Vault list/find and delivery require the source tables even on homes with no connections.
    '20270103_0172',  # Every read of a known device names its road column.
})  # Required model schema needs a service update before opening.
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
    if action.startswith('compact-roundtrip-'):
        probe = runpy.run_path(str(Path(__file__).with_name('sqlite_compact_roundtrip.py')))
        probe['run'](action.removeprefix('compact-roundtrip-'), home)
        return {**identity, 'stage': action, 'verdict': 'passed'}
    if action in ('seed-show-workdir', 'repair-show-workdir', 'read-show-workdir'):
        from types import SimpleNamespace
        from config import paths
        from core.services.agent_run_target import resolve_agent_run_target
        from modules.im import MessageContext
        from storage.db import create_sqlite_engine
        from storage.workbench_sessions_service import create_session

        engine = create_sqlite_engine(db)
        marker = home / 'reader-contract-show-id'
        try:
            with engine.begin() as conn:
                if action == 'seed-show-workdir':
                    sid = create_session(conn, scope_id=None, agent_backend='codex')['id']
                    marker.write_text(sid)
                else:
                    sid = marker.read_text()
                row = dict(conn.exec_driver_sql('SELECT * FROM agent_sessions WHERE id=?', (sid,)).mappings().one())
                destination = paths.get_show_page_dir(sid)
                former = home.with_name(home.name + '-former-show') / 'show' / sid
                if action == 'seed-show-workdir':
                    assert row['workdir'] == str(destination) and destination.is_dir() and not former.exists()
                    conn.exec_driver_sql('UPDATE agent_sessions SET workdir=? WHERE id=?', (str(former), sid))
                    return {**identity, 'row': row}
            context = MessageContext(platform='avibe', channel_id=sid, user_id='workbench',
                                     platform_specific={'agent_session_id': sid})
            target = resolve_agent_run_target(context, controller=SimpleNamespace(sqlite_engine=engine))
            assert target.agent_session_id == sid and target.workdir == str(destination) and not former.exists()
            with engine.connect() as conn:
                row = dict(conn.exec_driver_sql('SELECT * FROM agent_sessions WHERE id=?', (sid,)).mappings().one())
            return {**identity, 'row': row}
        finally:
            engine.dispose()
    if action in ('seed-bot-home', 'repair-bot-home', 'read-bot-home'):
        from core.bots import BotService
        from storage import messages_service
        from vibe.authorization import instance_owner_context

        with BotService() as bots:
            bot = (bots.create_bot(display_name='Reader contract', handle='reader-contract') if action == 'seed-bot-home'
                   else bots.get_bot('reader-contract'))
            sid = bot.session_id
            assert bots.ensure_home(bot)['id'] == sid
            with bots.engine.begin() as conn:
                if action == 'seed-bot-home':
                    messages_service.append(conn, scope_id=None, session_id=sid, platform='avibe', author='user',
                                            text='from the predecessor')
                assert sid in [entry.session_id for entry in bots.roster(conn, authorization_context=instance_owner_context())]
                row = dict(conn.exec_driver_sql('SELECT * FROM agent_sessions WHERE id=?', (sid,)).mappings().one())
                history = messages_service.list_session_messages(conn, session_id=sid, authorization_context=instance_owner_context())
                transcript = [(entry['id'], entry['text']) for entry in history['messages']]
                if action == 'seed-bot-home':
                    assert len(transcript) == 1 and transcript[0][1] == 'from the predecessor'
                    conn.exec_driver_sql("UPDATE agent_sessions SET status='archived', visibility='background', agent_id=NULL, "
                                         "agent_name=NULL, session_anchor=? WHERE id=?", (f'archived:{sid}', sid))
        return {**identity, 'row': row, 'transcript': transcript}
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
    if action in ('seed-pairing', 'read-pairing', 'service-ready', 'contract-profile', 'seed-phone', 'projection-files'):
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
        if action == 'projection-files':
            source = json.loads((home / 'projection-sources.json').read_text())
            return {**identity, **probe['projection_files'](home, source)}
        return {**identity, "pairing": probe["pairing"](home, seed=action == "seed-pairing")}
    if action == 'device-floor':
        from storage.device_move_space import MOVE_FLOOR, _health_bytes

        return {**identity, 'floor_bytes': max(MOVE_FLOOR, _health_bytes(home / 'state/mobile'))}
    if action == 'parent-upgrade-path':
        from alembic.script import ScriptDirectory
        from storage.device_migration_target import device_boundary

        graph = ScriptDirectory.from_config(migrations.alembic_config(db))
        cut = device_boundary(graph)
        head = graph.get_current_head()
        if cut is None or head is None:
            raise RuntimeError('Expected one installed cut-bearing head')
        # Graph only: no SQLite open on the held home before the ordinary
        # command. Its actual stamp and epoch are verified before service.
        pending = [item.revision for item in graph.iterate_revisions(head, cut.down_revision)]
        if not pending or pending[-1] != cut.revision:
            raise RuntimeError('Installed upgrade path does not cross the device cut from the held parent')
        return {**identity, 'parent_revision': cut.down_revision, 'candidate_head': head, 'pending_application': pending[:-1]}
    if action == 'additive-parent':
        from storage.device_migration_target import device_boundary

        cut = device_boundary(migrations._script_directory(migrations.alembic_config(db)))
        decision = migrations.preflight_database(db, revision=cut.down_revision, read_only=True)
        if not decision.skip_snapshot or decision.stored_revisions == {cut.down_revision}:
            raise RuntimeError('Released below-parent home did not qualify for the additive no-copy path')
        result = migrations.run_migrations(db, revision=cut.down_revision)
        if not result.skip_snapshot:
            raise RuntimeError('Additive parent upgrade did not take the no-copy path')
        _require_position(db, cut.down_revision, 3)
        return {**identity, 'revision': cut.down_revision, 'pid': os.getpid()}
    if action in ('open', 'open-read-only'):
        try:
            if action == 'open-read-only':
                # Exercise old admission without writing its PID lock. This is
                # only the rehearsal control, not a released writer claim.
                migrations.preflight_database(db, read_only=True)
            else:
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
    if action in ('seed-bulk-history', 'read-bulk-history'):
        # Keep capacity history in a separate session, so pagination in the
        # ordinary round-trip fixture still exercises exactly the same rows.
        engine = create_sqlite_engine(db)
        bulk = home / 'bulk-rows.json'
        def text(n):
            return f'Isolated release history {run_id}/{n:04d}\n' + BULK_TEXT
        try:
            if action == 'seed-bulk-history':
                sessions = SQLiteSessionsService(db)
                try:
                    session = sessions.reserve_standalone_agent_session(
                        agent_backend='codex', session_anchor='capacity-history', workdir=str(home / 'workspace'),
                        authorization_context=owner)
                finally:
                    sessions.close()
                ids = []
                for start in range(0, BULK_MESSAGES, BULK_BATCH):
                    # The historical wheel writes every row. Commit batches so
                    # WAL allocation does not scale with the entire fixture.
                    with engine.begin() as conn:
                        for n in range(start, min(start + BULK_BATCH, BULK_MESSAGES)):
                            row = messages_service.append(conn, scope_id=None, session_id=session, platform='slack',
                                                           author='agent', message_type='output', text=text(n))
                            ids.append(row['id'])
                bulk.write_text(json.dumps(ids))
            ids = json.loads(bulk.read_text())
            if len(ids) != BULK_MESSAGES or len(set(ids)) != BULK_MESSAGES:
                raise RuntimeError('Incomplete released bulk-history witness')
            with engine.connect() as conn:
                for n, key in enumerate(ids):
                    row = messages_service.get_message(conn, key)
                    if row is None or row['text'] != text(n):
                        raise RuntimeError('Released bulk history lost or changed a message')
        finally:
            engine.dispose()
        return {**identity, 'new_messages': len(ids)}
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


class ReleasesRateLimit(RuntimeError):
    """The release lookup cannot proceed until GitHub resets its quota."""


def _github_releases(repo: str, tail: str):
    from scripts.release_asset_download import retry_urlopen

    if not re.fullmatch(r'[\w.-]+/[\w.-]+', repo, re.ASCII) or {'.', '..'}.intersection(repo.split('/')):
        raise RuntimeError('Invalid public releases repository')
    if not re.fullmatch(r'/tags/(?:gh-)?v[0-9]+\.[0-9]+\.[0-9]+(?:rc[0-9]+)?|\?per_page=100&page=[1-9][0-9]*', tail):
        raise RuntimeError('Invalid public releases endpoint')
    request = Request(f'https://api.github.com/repos/{repo}/releases{tail}',
                      headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'avibe-sqlite-proof'})
    if token := os.environ.get('AVIBE_SQLITE_RELEASES_TOKEN'):
        # urllib follows redirects, but never forwards unredirected headers.
        request.add_unredirected_header('Authorization', f'Bearer {token}')
    def open_release(request, *, timeout):
        # Classify here while the HTTP error body is still open. Retry handling
        # deliberately does not retry this class of failure.
        try:
            return http.urlopen(request, timeout=timeout)
        except HTTPError as exc:
            headers = exc.headers or {}
            limited = exc.code == 429
            if exc.code == 403:
                limited = (headers.get('X-RateLimit-Remaining') == '0' or bool(headers.get('Retry-After'))
                           or 'rate limit' in str(exc.reason).lower())
                if not limited:
                    with suppress(OSError, HTTPException):
                        limited = b'rate limit' in exc.read(8192).lower()
            if limited:
                exc.close()
                raise ReleasesRateLimit('GitHub releases API rate limit reached; rerun after the limit resets.') from None
            raise

    return retry_urlopen(request, lambda response: (json.load(response), response.headers.get('Link', '')),
                         opener=open_release)


def _release_pages(repo: str):
    for page in range(1, 101):
        entries, links = _github_releases(repo, f'?per_page=100&page={page}')
        if not isinstance(entries, list):
            raise RuntimeError('Public releases API did not return a release list')
        yield entries
        if 'rel="next"' not in links:
            return
    raise RuntimeError('Public release list exceeded the proof pagination limit')


def _published_3212(repo: str) -> dict | None:
    try:
        return _stable_release(repo, STRICT_PREDECESSOR)
    except HTTPError as exc:
        if exc.code != 404:
            raise
        return None


def previous_release(repo: str, *, release_tag: str | None = None) -> dict:
    if release_tag is None or _requires_3212(release_tag):
        release = _published_3212(repo)
        if release is not None:
            return release
        if release_tag is not None:
            raise RuntimeError(f'{PREVIEW_LIMIT}; an RC cannot satisfy this release proof')
        # Rehearse this release chain with the last stable before v3.2.12.
        # No RC appears in either slot, even if published more recently.
        return _stable_release(repo, COMPACT_HISTORY_TAG)
    pages = _release_pages(repo)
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
        "XDG_STATE_HOME": "xdg-state", "XDG_CACHE_HOME": "cache", "XDG_RUNTIME_DIR": "xdg-runtime",
        "TMPDIR": "tmp", "SQLITE_TMPDIR": "tmp",
    }.items():
        path = Path(tmpdir) if tmpdir and name in ('TMPDIR', 'SQLITE_TMPDIR') else home / subdir
        path.mkdir(parents=True, exist_ok=True)
        env[name] = str(path)
    return env


def run_probe(python: Path, action: str, home: Path, *, current: bool = False) -> dict:
    command = [str(python), "-IB"]
    arguments = [str(Path(__file__).resolve()), "--probe", action, "--home", str(home)]
    if current:
        # Only the candidate process gets source imports. The released binary
        # always executes the external script with isolated site-packages.
        command += ["-c", f"import sys,runpy;sys.path.insert(0,{str(ROOT)!r});sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name='__main__')"]
    env = _probe_env(home)
    try:
        timeout = 300 if action in ('seed-bulk-history', 'read-bulk-history') else 75
        result = _run(*command, *arguments, cwd=home, env=env, timeout=timeout)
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
        digest = hashlib.sha256()
        (user_version,) = conn.execute('PRAGMA user_version').fetchone()
        digest.update(b'UV' + struct.pack('<q', user_version))
        schema = conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        for row in schema:
            for value in row:
                if value is None:
                    digest.update(b'N')
                else:
                    encoded = value.encode('utf-8')
                    digest.update(b'T' + struct.pack('<Q', len(encoded)) + encoded)
            digest.update(b'\x1e')
        for kind, name, _, sql in schema:
            if kind != 'table':
                continue
            if sql and re.match(r'\s*CREATE\s+VIRTUAL\s+TABLE\b', sql, re.IGNORECASE):
                # Virtual table DDL is hashed via sqlite_master above, and its
                # backing shadow tables appear as ordinary tables in schema.
                continue
            quoted = name.replace('"', '""')
            name_bytes = name.encode('utf-8')
            digest.update(b'TABLE' + struct.pack('<Q', len(name_bytes)) + name_bytes)
            cursor = conn.execute(f'SELECT * FROM "{quoted}"')
            while True:
                rows = cursor.fetchmany(256)
                if not rows:
                    break
                for row in rows:
                    for value in row:
                        if value is None:
                            digest.update(b'N')
                        elif isinstance(value, str):
                            encoded = value.encode('utf-8')
                            digest.update(b'T' + struct.pack('<Q', len(encoded)) + encoded)
                        elif isinstance(value, bytes):
                            digest.update(b'B' + struct.pack('<Q', len(value)) + value)
                        elif isinstance(value, int):
                            digest.update(b'I' + struct.pack('<q', value))
                        else:
                            digest.update(b'F' + struct.pack('<d', value))
                    digest.update(b'\x1e')
        return digest.hexdigest()


def _column_values(conn: sqlite3.Connection, table: str) -> dict[tuple, tuple]:
    keys = [row[1] for row in sorted(conn.execute(f'PRAGMA table_info("{table}")'), key=lambda row: row[5]) if row[5]]
    columns = ", ".join(f'"{key}"' for key in keys)
    return {tuple(row[:-2]): tuple(row[-2:]) for row in conn.execute(
        f'SELECT {columns}, reader_contract_optional, reader_contract_default FROM "{table}"'
    )}


class BuildCapabilities(NamedTuple):
    predecessor_epoch: int | None
    pre_cut_no_copy_epoch: int | None = None


def _require_position(db: Path, revision: str, epoch: int) -> None:
    with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('BEGIN')
        stamps = conn.execute("SELECT version_num FROM alembic_version").fetchall()
        marker = conn.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone()
    if stamps != [(revision,)] or marker != (str(epoch),):
        raise RuntimeError(f"Expected fixture at {revision} epoch {epoch}; found {stamps}, {marker}")


def _protected_bytes(home: Path, *, ignore: set[str]) -> dict[str, str]:
    paths = [*(home / 'state').rglob('*'), *(home / 'config').rglob('*')]
    result = {}
    for path in paths:
        relative = str(path.relative_to(home))
        if relative in ignore:
            continue
        if path.is_symlink():
            value = 'link:' + os.readlink(path)
        elif path.is_dir():
            value = 'directory'
        elif path.is_file():
            with path.open('rb') as file:
                value = hashlib.file_digest(file, 'sha256').hexdigest()
        else:
            value = 'special'
        result[relative] = value
    return result


def _valid_wal_header(header: bytes) -> bool:
    # Eight big-endian words. The magic selects the byte order of the
    # checksum input, not of the two stored checksum words.
    if len(header) != WAL_HEADER_BYTES:
        return False
    magic, version, page_size, _, _, _, first, second = struct.unpack('>8I', header)
    if (magic not in (0x377F0682, 0x377F0683) or version != 3007000
            or not 512 <= page_size <= 65536 or page_size & (page_size - 1)):
        return False
    words = struct.unpack('<6I' if magic == 0x377F0682 else '>6I', header[:24])
    s0 = s1 = 0
    for a, b in zip(words[::2], words[1::2]):
        s0 = (s0 + a + s1) & 0xFFFFFFFF
        s1 = (s1 + b + s0) & 0xFFFFFFFF
    return (s0, s1) == (first, second)


def _ordinary_sidecar_allocation(home: Path, block_size: int) -> int:
    if os.path.lexists(home / REGISTRY_JOURNAL):
        raise RuntimeError('Rollback journal present around the ordinary command')
    total = 0
    for name, max_size in ((REGISTRY_WAL, WAL_HEADER_BYTES), (REGISTRY_SHM, SHM_REGION_BYTES)):
        path = home / name
        try:
            entry = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
            raise RuntimeError(f'Unexpected SQLite side-file type: {name}')
        if name == REGISTRY_WAL and entry.st_size and (
            entry.st_size != WAL_HEADER_BYTES or not _valid_wal_header(path.read_bytes())
        ):
            raise RuntimeError('Ordinary command WAL is not empty or a valid zero-frame header')
        allocated = entry.st_blocks * 512
        rounded_limit = ((entry.st_size + block_size - 1) // block_size) * block_size
        if entry.st_size > max_size or allocated > rounded_limit:
            raise RuntimeError(f'SQLite side file exceeds its allocation bound: {name}')
        total += allocated
    return total


def _migration_lock_stamp(home: Path, block_size: int) -> tuple[tuple, int] | None:
    path = home / MIGRATION_LOCK
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return None
    allocated = entry.st_blocks * 512
    if (not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1 or not 1 <= entry.st_size <= 10
            or allocated > block_size or not re.fullmatch(rb'[1-9][0-9]*', path.read_bytes())):
        raise RuntimeError('Refusal migration.lock is not a regular, single-link PID stamp')
    return ((entry.st_dev, entry.st_ino, entry.st_mode, entry.st_uid, entry.st_gid), allocated)


def _run_ordinary_cli(python: Path, home: Path, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run([str(python), '-B', str(python.parent / 'vibe'), 'task', 'list', '--global'],
                          cwd=home, env=env, capture_output=True, timeout=30)


def _ordinary_command(python: Path, home: Path, *, required: bool, block_size: int, has_pending: bool = False) -> int:
    """Enforce the selected CLI outcome and return permitted physical growth."""
    env = _probe_env(home)
    ignored = {REGISTRY_WAL, REGISTRY_SHM}
    if required:
        ignored.add(MIGRATION_LOCK)
    before = _protected_bytes(home, ignore=ignored)
    before_allocated = _ordinary_sidecar_allocation(home, block_size)
    before_lock = _migration_lock_stamp(home, block_size) if required else None
    result = _run_ordinary_cli(python, home, env)
    if required:
        try:
            reason = json.loads(result.stderr)
        except (UnicodeDecodeError, json.JSONDecodeError):
            reason = None
        if result.returncode != 1 or result.stdout or not isinstance(reason, dict) or (
            reason.get('schema_version'), reason.get('ok'), reason.get('kind'), reason.get('code'),
            reason.get('execution'), reason.get('error')
        ) != (1, False, 'error', 'service_update_pending', 'not_executed',
              'The Avibe service is still running the previous version, so this command did not run. It will work once the service has restarted. If you are an Agent, do not restart Avibe yourself: wait and try again, or tell the user.'):
            raise RuntimeError(f'Candidate ordinary command did not refuse with service_update_pending: '
                               f'exit={result.returncode}, stdout={result.stdout!r}, stderr={result.stderr!r}')
    elif result.returncode != 0:
        expectation = 'listed as needing nothing' if has_pending else 'expected to run with no later revisions pending'
        raise RuntimeError(f'Ordinary command {expectation} but refused or failed: '
                           f'exit={result.returncode}, stderr={result.stderr!r}')
    after_allocated = _ordinary_sidecar_allocation(home, block_size)
    after = _protected_bytes(home, ignore=ignored)
    if before != after:
        changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
        raise RuntimeError(f'Ordinary command changed protected bytes: {changed}')
    if not required:
        return max(0, after_allocated - before_allocated)
    after_lock = _migration_lock_stamp(home, block_size)
    if before_lock is not None and (after_lock is None or after_lock[0] != before_lock[0]):
        raise RuntimeError('Refusal removed, replaced or changed metadata of migration.lock')
    return max(0, after_allocated + (after_lock[1] if after_lock else 0)
                  - before_allocated - (before_lock[1] if before_lock else 0))


def _start_installed_service(python: Path, home: Path, *, expected_position: tuple, pairing: dict) -> dict:
    env = _probe_env(home)
    with (home / 'service.out').open('w+') as log:
        process = subprocess.Popen(
            [str(python), '-IB', '-m', 'vibe.service_main'],
            cwd=home, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            ready = run_probe(python, 'service-ready', home)
            if process.poll() is not None or ready['pid'] != process.pid:
                raise RuntimeError('The answering service was not the launched candidate')
            if tuple(ready['position']) != expected_position or ready['pairing'] != pairing:
                raise RuntimeError('Serving candidate did not reach head with the released pairing intact')
        except Exception:
            log.seek(0)
            print(log.read()[-6000:], file=sys.stderr, flush=True)
            raise
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
        if not ready.get('storage') or not Path(ready['storage']).is_relative_to(python.parent.parent):
            raise RuntimeError('Readiness client imported the wrong binary')
        if process.returncode != 0:
            raise RuntimeError(f'Candidate service terminated with exit {process.returncode}')
    return ready


def _run_candidate_service(python: Path, home: Path, *, expected_position: tuple, pairing: dict,
                           source: dict) -> dict:
    ready = _start_installed_service(python, home, expected_position=expected_position, pairing=pairing)
    (home / 'projection-sources.json').write_text(json.dumps(source, ensure_ascii=False))
    projection = run_probe(python, 'projection-files', home)
    if (projection.get('storage'), projection.get('version')) != (ready['storage'], ready['version']):
        raise RuntimeError('Device evidence verification imported the wrong candidate wheel')
    return projection


def _copy_build_source(source: Path, destination: Path) -> None:
    # ui/dist is a mandatory wheel input. Discard only root packaging output,
    # not other directories with that name.
    def ignored(path, names):
        excluded = {'node_modules', '.venv', '.pytest_cache', '__pycache__'}
        if Path(path) == source:
            excluded.update(('dist', 'release-automation', 'runtime-artifacts', 'ci-junit'))
        return excluded.intersection(names)

    shutil.copytree(source, destination, symlinks=True, ignore=ignored)


def _build_candidate(work: Path) -> Path:
    wheel_dir = work / 'candidate-wheel'
    # Hatch's VCS hook writes vibe/_version.py; build in the bounded mount,
    # never make the release checkout writable to the proof processes.
    build_source = work.parent / 'build-source'
    _copy_build_source(ROOT, build_source)
    try:
        _run('uv', 'build', '--wheel', '--out-dir', str(wheel_dir), cwd=build_source, timeout=180)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f'Candidate wheel build failed before the release proof:\n{exc.stderr[-4000:]}') from exc
    finally:
        shutil.rmtree(build_source)
    [wheel] = wheel_dir.glob('avibe_os-*-py3-none-any.whl')
    venv = work / 'candidate'
    _run('uv', 'venv', '--python', sys.executable, str(venv), timeout=60)
    python = venv / 'bin/python'
    _run('uv', 'pip', 'install', '--compile-bytecode', '--python', str(python), str(wheel), timeout=180)
    version = wheel.name.split('-')[1]
    print(json.dumps({'candidate_wheel': wheel.name, 'version': version,
                      'digest': 'sha256:' + hashlib.sha256(wheel.read_bytes()).hexdigest(),
                      'source_sha': _run('git', '-C', str(ROOT), 'rev-parse', 'HEAD').strip()}), flush=True)
    return python


def _capacity_volume() -> Path:
    from scripts.sqlite_proof_capacity import verify_volume

    root = os.environ.get('AVIBE_SQLITE_PROOF_VOLUME')
    if not root:
        raise RuntimeError('Missing dedicated SQLite release-proof volume')
    volume = Path(root).resolve(strict=True)
    verify_volume(volume)
    return volume


def _cut_probe(action: str, interpreter: Path, identity: dict, home: Path) -> dict:
    result = run_probe(interpreter, action, home)
    if any(result.get(key) != identity[key] for key in ('version', 'storage')):
        raise RuntimeError(f'{action}: probe imported the wrong installed binary')
    if action.startswith('compact-roundtrip-') or action in ('epoch3-read', 'epoch3-seed', 'epoch3-exercise', 'epoch3-return', 'projection-seed', 'projection-read'):
        if set(result) != {'version', 'storage', 'stage', 'verdict'} or result.get('stage') != action:
            raise RuntimeError(f'Unexpected {action} probe result: {result}')
        if result['verdict'] != 'passed':
            raise RuntimeError(f'{action}: {result["verdict"]}')
    return result


def _seed_cut(candidate: Path, history_python: Path, home: Path) -> dict:
    profile = run_probe(candidate, 'contract-profile', home)
    # Only the released seed writer's compact setting is evidence.
    profile.pop('compact', None)
    if not Path(profile['storage']).is_relative_to(candidate.parent.parent) or not profile['cut']:
        raise RuntimeError(f'Candidate proof did not import the installed cut-bearing wheel: {profile}')
    history = run_probe(history_python, 'contract-profile', home)
    if not Path(history['storage']).is_relative_to(history_python.parent.parent) or history.get('compact') != 3:
        raise RuntimeError(f'Released compact-history writer is not authorized at epoch 3: {history}')
    run_id = uuid4().hex
    (home / 'proof-id').write_text(run_id)
    db = home / 'state/vibe.sqlite'

    def probe(action):
        return _cut_probe(action, history_python, history, home)

    probe('epoch3-prepare')
    _require_position(db, profile['parent'], 3)
    probe('seed')
    pairing = probe('seed-pairing')['pairing']
    paired_device = probe('seed-phone')['paired_device']
    for action in ('epoch3-seed', 'projection-seed', 'epoch3-read', 'projection-read'):
        probe(action)
    if probe('seed-bulk-history')['new_messages'] != BULK_MESSAGES:
        raise RuntimeError('Bulk fixture must be committed by the released application writer')
    # Do not reopen SQLite after the final released writer closes. That could
    # create side files which would then be copied into the exercise baseline.
    floor = _cut_probe('device-floor', candidate, profile, home)['floor_bytes']
    return dict(profile=profile, history=history, run_id=run_id, pairing=pairing, paired_device=paired_device, floor=floor)


def _require_same_inodes(home: Path, source: dict) -> None:
    for role, path in [('main', home / 'state/vibe.sqlite'), ('private', home / 'state/mobile/mobile.sqlite3')]:
        state = path.lstat()
        if path.is_symlink() or [state.st_dev, state.st_ino] != source['inodes'][role]:
            raise RuntimeError(f'Proof no longer uses the original {role} database inode')


def _requires_held_refusal(pending: list[str]) -> bool:
    """The held home is at the cut's parent: pending lists the entire post-cut graph."""
    installed = set(pending)
    both = OPENER_NEEDS_NOTHING & OPENER_REQUIRES_REFUSAL
    if both:
        raise RuntimeError(f'Conflicting ordinary opener classifications: {sorted(both)}')
    classified = OPENER_NEEDS_NOTHING | OPENER_REQUIRES_REFUSAL
    for revision in sorted(installed - classified):
        raise RuntimeError(f'Revision {revision} comes after the device cut and is not classified. '
                           'Add it to OPENER_NEEDS_NOTHING in scripts/sqlite_predecessor_contract.py '
                           'if an ordinary command needs nothing it adds (for example indexes only), '
                           'or to OPENER_REQUIRES_REFUSAL if a command must be refused until the service has updated the home.')
    if classified - installed:
        raise RuntimeError(f'Classified revisions outside the installed post-cut graph: {sorted(classified - installed)}')
    return bool(installed & OPENER_REQUIRES_REFUSAL)


def _verify_cut_release(python: Path, candidate: Path, home: Path, reader: dict, *, strict: bool, seed: dict) -> int | None:
    from scripts.sqlite_proof_capacity import allocation_changes, check_window, constrain, file_allocations

    volume = _capacity_volume()
    profile, run_id = (seed[key] for key in ('profile', 'run_id'))
    db = home / 'state/vibe.sqlite'
    print(json.dumps({'cut_release_run': run_id, 'installed_candidate': profile,
                      'installed_fallback': reader, 'installed_compact_history_writer': seed['history']}), flush=True)

    def probe(action, role):
        interpreter, identity = (candidate, profile) if role == 'candidate' else (python, reader)
        return _cut_probe(action, interpreter, identity, home)

    path = probe('parent-upgrade-path', 'candidate')
    head = profile['revision'], profile['epoch']
    if (head[0] == profile['parent'] or head[1] < 4
            or path['parent_revision'] != profile['parent'] or path['candidate_head'] != head[0]):
        raise RuntimeError('Candidate and released seed do not match the cut-bearing service target')
    refusal_required = _requires_held_refusal(path['pending_application'])
    print(json.dumps({'cut_release_run': run_id, 'seed_revision': profile['parent'],
                      'candidate_head': head[0], 'pending_application': path['pending_application']}), flush=True)
    if not path['pending_application']:
        print('candidate adds no pending schema: refusal not applicable', flush=True)
    probe_tools = runpy.run_path(str(Path(__file__).with_name('sqlite_cut_release_probe.py')))
    inodes = {role: [entry.st_dev, entry.st_ino] for role, entry in (
        ('main', db.lstat()), ('private', (home / 'state/mobile/mobile.sqlite3').lstat()),
    )}
    floor = probe('device-floor', 'candidate')['floor_bytes']
    if floor != seed['floor']:
        raise RuntimeError('Device move floor changed after transplanting the seed')
    env = _probe_env(home)
    (home / 'state/backups').mkdir(exist_ok=True)
    with constrain(volume, home, env, floor=floor) as baseline:
        print(json.dumps({'cut_release_run': run_id, 'exercise_capacity': baseline}), flush=True)
        before_used = baseline['used_bytes_before']
        before_files = file_allocations(volume)
        # No verifier opens either held DB before these two physical samples.
        allowed_growth = _ordinary_command(candidate, home, required=refusal_required,
                                           has_pending=bool(path['pending_application']),
                                           block_size=baseline['filesystem_block_bytes'])
        refused = refusal_required
        after_open = check_window(volume, db, floor, stage='after ordinary opener')
        after_used = after_open['used_bytes_before']
        print(json.dumps({'cut_release_run': run_id, 'capacity_after_ordinary_opener': after_open,
                          'ordinary_command': 'service_update_pending/not_executed' if refused else (
                              'admitted: later revisions add nothing an opener needs' if path['pending_application']
                              else 'admitted: no later revisions'),
                          'ordinary_used_bytes': [before_used, after_used],
                          'ordinary_allowed_allocation_growth_bytes': allowed_growth}), flush=True)
        if after_used - before_used > allowed_growth:
            try:
                changes = allocation_changes(before_files, file_allocations(volume))
                print(json.dumps({'ordinary_allocation_changes': changes}), flush=True)
            except OSError as error:
                path = Path(os.fsdecode(error.filename)) if error.filename is not None else None
                with suppress(OSError):  # Even an unavailable output stream must not mask the growth failure.
                    print(json.dumps({'ordinary_allocation_changes': 'could not be taken', 'error': type(error).__name__,
                                      'path': str(path.relative_to(volume)) if path and path.is_relative_to(volume) else None}),
                          file=sys.stderr, flush=True)
            raise RuntimeError('Ordinary command grew the bounded volume beyond SQLite side-file and permitted PID stamp allocation')
        _require_same_inodes(home, {'inodes': inodes})
        _require_position(db, profile['parent'], 3)
        source = probe_tools['source_facts'](home, seed['paired_device'])
        remaining = check_window(volume, db, floor, stage='after held position verification')
        print(json.dumps({'cut_release_run': run_id, 'capacity_after_position_check': remaining}), flush=True)
        if not refused:
            print(json.dumps({'cut_release_run': run_id,
                              'free_bytes_after_ordinary_admission': after_open['available_bytes']}), flush=True)
        return _cross_and_reopen(python, candidate, home, reader, strict=strict, seed=seed, source=source,
                                 probe=probe, head=head, refused=refused, probe_tools=probe_tools)


def _cross_and_reopen(python, candidate, home, reader, *, strict, seed, source, probe, head, refused, probe_tools):
    run_id, pairing = seed['run_id'], seed['pairing']
    db = home / 'state/vibe.sqlite'
    projection = _run_candidate_service(candidate, home, expected_position=head, pairing=pairing, source=source)
    _require_position(db, *head)
    _require_same_inodes(home, source)
    probe_tools['integrity'](db)
    print(json.dumps({'cut_release_run': run_id, 'paired_projection': {
        key: projection[key] for key in ('source_bytes', 'images', 'max_image_bytes', 'total_image_bytes',
                                         'manifest_bytes', 'missing_device_control')},
        'fixed_image_bounds': probe_tools['PROJECTION_MAX']}), flush=True)
    integrity = probe_tools['integrity']
    for action in ('read-seed', 'read-bulk-history', 'epoch3-read', 'projection-read', 'write-head'):
        probe(action, 'candidate')
    print(json.dumps({'cut_release_run': run_id, 'held_refusal': refused, 'served_under_capacity_limit': True,
                      'revision': head[0], 'epoch': head[1]}), flush=True)
    if head[1] not in reader['supported_epochs']:
        if strict:
            raise RuntimeError(f'Required stable v3.2.12 cannot admit crossed candidate epoch {head[1]}')
        # A read-only WAL connection may update the transient shared-memory
        # index. This historical negative control protects logical data and
        # backups; the candidate's ordinary refusal has the byte-level check.
        before = _logical_db(db), _artifacts(home)
        refusal = probe('open-read-only', 'fallback')
        if (refusal.get('refused') is not True
                or f'unsupported compatibility_epoch {head[1]};' not in refusal.get('reason', '')
                or (_logical_db(db), _artifacts(home)) != before):
            raise RuntimeError('Unsupported predecessor failed the exact-head no-mutation refusal control')
        _require_same_inodes(home, source)
        print(json.dumps({'cut_release_run': run_id, 'crossed_round_trip': 'not proved',
                          'preview_unsupported_epoch_refusal': 'passed', 'previous_version': reader['version']}), flush=True)
        return None
    # Prove the exact candidate revision before any synthetic future-schema control.
    before, backups = _logical_db(db), _artifacts(home)
    released_open = probe('open', 'fallback')
    if released_open.get('refused') is not False:
        raise RuntimeError(f'Released predecessor refused the real crossed candidate revision: {released_open.get("reason")}')
    for action in ('epoch3-read', 'projection-read', 'read-seed', 'read-bulk-history'):
        probe(action, 'fallback')
    if (_logical_db(db), _artifacts(home)) != (before, backups):
        raise RuntimeError('Released predecessor read mutated the crossed home')
    # Use the same home and the identity-checked installed interpreters, after
    # the non-mutating fallback check and before the synthetic future schema.
    original_show = probe('seed-show-workdir', 'fallback')['row']
    corrected_show = probe('repair-show-workdir', 'candidate')['row']
    reopened_show = probe('read-show-workdir', 'fallback')['row']
    if not original_show == corrected_show == reopened_show:
        raise RuntimeError('Released reader did not reopen its original Show workspace and complete Session row')
    baseline = probe('seed-bot-home', 'fallback')
    repaired = probe('repair-bot-home', 'candidate')
    reopened = probe('read-bot-home', 'fallback')
    if repaired['row'] != reopened['row'] or not (baseline['transcript'] == repaired['transcript'] == reopened['transcript']):
        raise RuntimeError('Released reader did not reopen the same repaired Bot conversation')
    # The ordinary repair timestamp may advance; compare every other stored column byte-for-byte.
    stamp = repaired['row']['updated_at']
    if stamp < baseline['row']['updated_at'] or repaired['row'] != dict(baseline['row'], updated_at=stamp):
        raise RuntimeError('Repaired Bot differs from the predecessor-created row')
    probe('exercise', 'fallback')
    for action in ('verify', 'epoch3-read', 'projection-read'):
        probe(action, 'candidate')
    _require_same_inodes(home, source)
    if probe('read-pairing', 'candidate')['pairing'] != pairing:
        raise RuntimeError('Crossed round trip changed the released pairing')
    _require_position(db, *head)
    integrity(db)
    _verify_future_schema(python, home, reader['supported_epochs'], head[1], candidate=candidate, history=True)
    _require_same_inodes(home, source)
    print(json.dumps({'cut_release_run': run_id, 'crossed_round_trip': 'passed'}), flush=True)
    return head[1]


def verify_predecessor(python: Path, home: Path, *, expected_version: str, require_refusal: bool = False,
                       history_python: Path | None = None, candidate: Path | None = None,
                       strict: bool = False, release_mode: bool = False, seed: dict | None = None) -> BuildCapabilities:
    identity = run_probe(python, "identity", home)
    if identity["version"] != expected_version or not Path(identity["storage"]).is_relative_to(python.parent.parent):
        raise RuntimeError(f"Probe imported the wrong predecessor: {identity}")
    print(json.dumps({"previous_binary": identity}), flush=True)
    if not require_refusal and (release_mode or strict or candidate is not None or history_python is not None):
        if candidate is None or history_python is None:
            raise RuntimeError('The cut proof needs both an installed candidate and a released compact-history writer')
        seed = seed if seed is not None else _seed_cut(candidate, history_python, home)
        epoch = _verify_cut_release(python, candidate, home, identity, strict=strict, seed=seed)
        return BuildCapabilities(epoch)
    predecessor_epoch = _verify_migration(python, home, identity["supported_epochs"])
    if require_refusal and predecessor_epoch is not None:
        raise RuntimeError('The negative floor control unexpectedly admitted the candidate')
    proofs = BuildCapabilities(predecessor_epoch)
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
        # This is the unsupported-epoch refusal, before backup/import/repair.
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
            if table == 'messages' and history:
                # Only the conversation fixture needs non-default values. Do
                # not rewrite the capacity history just to set a test column.
                witness = json.loads((home / 'rows.json').read_text())['session']
                conn.execute('UPDATE messages SET reader_contract_optional=?, reader_contract_default=23 WHERE session_id=?',
                             (table, witness))
            else:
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


def activate_build(proofs: BuildCapabilities, *, source_root: Path | None = None) -> None:
    name, epoch = 'VERIFIED_PREDECESSOR_EPOCH', proofs.predecessor_epoch
    if epoch is not None and (type(epoch) is not int or epoch < 1):
        raise RuntimeError('Invalid SQLite predecessor epoch')
    path = (source_root or ROOT) / 'storage' / 'compatibility.py'
    source = path.read_text(encoding='utf-8')
    prefix = f'{name}: int | None = '
    source, count = re.subn(rf'(?m)^{re.escape(prefix)}(?:None|[1-9][0-9]*)$', prefix + repr(epoch), source)
    if count != 1 or len(re.findall(rf'(?m)^{name}\b', source)) != 1:
        raise RuntimeError(f'Missing/ambiguous build capability literal: {name}')
    path.write_text(source, encoding='utf-8')


class PublishedWheelIdentity(TypedDict):
    tag: str
    release_id: int
    name: str
    asset_id: int
    digest: str


def _published_wheel_identity(release: dict, role: str,
                              *, expected: PublishedWheelIdentity | None = None) -> PublishedWheelIdentity:
    from scripts.release_package_version import package_version_from_release_tag

    tag = release.get('tag_name')
    if not isinstance(tag, str):
        raise RuntimeError(f'Published {role} release tag is missing or invalid')
    if expected is not None and tag != expected['tag']:
        raise RuntimeError(f'Published {role} release selection changed')
    release_id = release.get('id')
    if type(release_id) is not int or release_id <= 0:
        raise RuntimeError(f'Published {role} release ID is missing or invalid')
    if expected is not None and release_id != expected['release_id']:
        raise RuntimeError(f'Published {role} release ID changed')
    if expected is None:
        try:
            version = package_version_from_release_tag(tag)
        except ValueError:
            raise RuntimeError(f'Published {role} release tag is missing or invalid') from None
        name = f'avibe_os-{version}-py3-none-any.whl'
    else:
        name = expected['name']
    assets = release.get('assets')
    if not isinstance(assets, list):
        raise RuntimeError(f'Published {role} wheel asset list is missing or invalid')
    matches = [asset for asset in assets if isinstance(asset, dict) and asset.get('name') == name]
    if not matches:
        raise RuntimeError(f'Published {role} wheel is missing')
    if len(matches) != 1:
        raise RuntimeError(f'Published {role} wheel name is ambiguous')
    asset = matches[0]
    asset_id = asset.get('id')
    if type(asset_id) is not int or asset_id <= 0:
        raise RuntimeError(f'Published {role} wheel asset ID is missing or invalid')
    if expected is not None and asset_id != expected['asset_id']:
        raise RuntimeError(f'Published {role} wheel asset ID changed')
    digest = asset.get('digest')
    if not isinstance(digest, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise RuntimeError(f'Published {role} wheel SHA-256 is missing or invalid')
    if expected is not None and digest != expected['digest']:
        raise RuntimeError(f'Published {role} wheel SHA-256 changed')
    # Snapshot only identity, not counters or presentation fields that can
    # change between requests (including as a result of our own download).
    return dict(tag=tag, release_id=release_id, name=name, asset_id=asset_id, digest=digest)


def _published_wheel(repo: str, release: dict, directory: Path, *,
                     role: str = 'predecessor') -> tuple[Path, PublishedWheelIdentity]:
    from scripts.release_asset_download import retry_urlopen

    identity = _published_wheel_identity(release, role)
    tag, name = identity['tag'], identity['name']
    wheel = directory / name
    url = f'https://github.com/{repo}/releases/download/{quote(tag, safe="")}/{quote(name, safe="")}'

    temporary = wheel.with_suffix('.whl.part')
    try:
        def save(response):
            with temporary.open('wb') as file:
                shutil.copyfileobj(response, file)

        retry_urlopen(Request(url, headers={'User-Agent': 'avibe-sqlite-proof'}), save)
        with temporary.open('rb') as file:
            digest = 'sha256:' + hashlib.file_digest(file, 'sha256').hexdigest()
        if digest != identity['digest']:
            raise RuntimeError(f'Published {role} wheel checksum mismatch: {tag} {name}')
        temporary.replace(wheel)
    finally:
        temporary.unlink(missing_ok=True)
    print(json.dumps({'previous_release': tag, 'published_at': release['published_at'], 'release_id': identity['release_id'],
                      'wheel': name, 'asset_id': identity['asset_id'], 'digest': digest}), flush=True)
    return wheel, identity


def _stable_release(repo: str, tag: str) -> dict:
    release, _ = _github_releases(repo, f'/tags/{quote(tag, safe="")}')
    if (release.get('tag_name') != tag or not release.get('published_at')
            or release.get('draft') is not False or release.get('prerelease') is not False):
        raise RuntimeError(f'The SQLite proof needs the published stable {tag} wheel')
    return release


def _install_wheel(wheel: Path, venv: Path) -> Path:
    _run('uv', 'venv', '--python', sys.executable, str(venv), timeout=60)
    python = venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    try:
        _run('uv', 'pip', 'install', '--compile-bytecode', '--python', str(python), str(wheel), timeout=180)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f'Failed to install proof wheel {wheel.name}:\n{exc.stderr[-4000:]}') from exc
    return python


def _download_and_install_wheel(
    repo: str, release: dict, work: Path, venv: Path, *, role: str = 'predecessor',
) -> tuple[Path, PublishedWheelIdentity]:
    wheel, identity = _published_wheel(repo, release, work, role=role)
    return _install_wheel(wheel, venv), identity


def _compact_middle_version(wheel: dict) -> str:
    if (wheel.get('tag'), wheel.get('name'), wheel.get('digest')) == (COMPACT_RC_TAG, COMPACT_RC_WHEEL, COMPACT_RC_DIGEST):
        return '3.2.12rc9'
    raise RuntimeError('Wrong published compact middle wheel: ' + str(wheel))


def _compact_middle_release(repo: str) -> dict:
    # The middle must write long forms at epoch 4. A later stable is not a substitute.
    required = f'The pinned pre-release {COMPACT_RC_TAG} and its wheel must stay published.'
    try:
        release, _ = _github_releases(repo, f'/tags/{COMPACT_RC_TAG}')
    except HTTPError as exc:
        if exc.code == 404:
            raise RuntimeError(required) from exc
        raise
    if (release.get('tag_name') != COMPACT_RC_TAG or not release.get('published_at')
            or release.get('draft') is not False or release.get('prerelease') is not True):
        raise RuntimeError(required)
    return release


def _compact_middle_env(middle: dict, predecessor: dict) -> str:
    _compact_middle_version(middle)
    if middle['tag'] != predecessor['tag']:
        return 'compact-middle'
    if middle != predecessor:
        raise RuntimeError('Published compact middle differs from installed predecessor wheel')
    return 'venv'


def _install_compact_middle(repo: str, work: Path, predecessor: dict) -> dict:
    release = _compact_middle_release(repo)
    middle = _published_wheel_identity(release, 'compact-middle')
    env = _compact_middle_env(middle, predecessor)
    if env != 'venv':
        path, installed = _published_wheel(repo, release, work, role='compact-middle')
        if installed != middle:
            raise RuntimeError('Compact middle wheel changed before installation')
        _install_wheel(path, work / env)
    return middle


def _verify_compact_fallback(work: Path, home: Path) -> dict:
    """On a fresh home, require the released middle to serve the actual candidate stamp."""
    record = json.loads((work / 'bootstrap.json').read_text())
    wheel = record['compact_middle']
    middle_env = _compact_middle_env(wheel, record['predecessor'])
    if record['history_wheel']['tag'] != COMPACT_HISTORY_TAG:
        raise RuntimeError('Wrong published wheels for compact fall-back')
    home.mkdir(exist_ok=False)
    (home / 'proof-id').write_text(uuid4().hex)
    db = home / 'state/vibe.sqlite'
    history, middle, candidate = (work / v / 'bin/python' for v in (record['history_venv'], middle_env, 'candidate'))
    profiles = {p: run_probe(p, 'contract-profile', home) for p in (history, middle, candidate)}
    for p, profile in profiles.items():
        if not Path(profile['storage']).is_relative_to(p.parent.parent):
            raise RuntimeError(f'Wrong installed compact proof interpreter: {p}')
    if (profiles[history]['version'], profiles[middle]['version']) != ('3.2.11', _compact_middle_version(wheel)):
        raise RuntimeError('Compact proof requires the actual published history and middle packages')
    for role, p in [('history', history), ('profile', candidate)]:
        if any(profiles[p].get(k) != record['seed'][role].get(k) for k in ('version', 'storage', 'revision')):
            raise RuntimeError('Compact proof must reuse the installed wheel from the crossed proof')
    print(json.dumps({'compact_home': str(home), 'installed_history': profiles[history],
                      'predecessor': record['predecessor']['tag'], 'middle_wheel': wheel,
                      'installed_middle': profiles[middle], 'installed_candidate': profiles[candidate]}), flush=True)

    def probe(p, action):
        return _cut_probe(action, p, profiles[p], home)

    for action in ('epoch3-prepare', 'seed'):
        probe(history, action)
    pairing = probe(history, 'seed-pairing')['pairing']
    probe(history, 'seed-phone')
    probe(history, 'compact-roundtrip-history')
    _require_position(db, profiles[middle]['parent'], 3)
    inodes = {role: [p.stat().st_dev, p.stat().st_ino] for role, p in (
        ('main', db), ('private', home / 'state/mobile/mobile.sqlite3'))}
    def serve(p, position):
        ready = _start_installed_service(p, home, expected_position=position, pairing=pairing)
        if any(ready.get(k) != profiles[p][k] for k in ('version', 'storage')):
            raise RuntimeError('Wrong installed service readiness client in compact fall-back proof')
        _require_position(db, *position)
        _require_same_inodes(home, {'inodes': inodes})

    for p, action in ((middle, 'before'), (candidate, 'short')):
        head = (profiles[p]['revision'], profiles[p]['epoch'])
        if head[1] != 4:
            raise RuntimeError('Expected epoch 4 on the compact release chain')
        serve(p, head)
        probe(p, 'compact-roundtrip-' + action)
    _require_position(db, *head)
    before = _logical_db(db), _artifacts(home)
    refusal = probe(history, 'open-read-only')
    if refusal.get('refused') is not True or 'unsupported compatibility_epoch 4;' not in refusal.get('reason', ''):
        raise RuntimeError(f'{COMPACT_HISTORY_TAG} did not refuse epoch 4: {refusal}')
    if (_logical_db(db), _artifacts(home)) != before:
        raise RuntimeError(f'{COMPACT_HISTORY_TAG} changed compact home during refusal')
    opened = probe(middle, 'open')
    if opened.get('refused') is not False:
        raise RuntimeError(f"{wheel['tag']} refused compact fall-back home at {head}: {opened}")
    _require_position(db, *head)
    serve(middle, head)
    probe(middle, 'compact-roundtrip-read')
    probe(middle, 'compact-roundtrip-after')
    if probe(candidate, 'open').get('refused') is not False:
        raise RuntimeError('Returning candidate refused compact fall-back home')
    probe(candidate, 'compact-roundtrip-return')
    _require_position(db, *head)
    _require_same_inodes(home, {'inodes': inodes})
    session, cohorts = json.loads((home / 'compact-cohorts.json').read_text())
    print(json.dumps({'compact_session': session, 'compact_position': head, 'verified_wheel': wheel,
                      'verified_rows': {stage: {'response': c['response'], 'attempt': c['attempt'], 'fork': c['fork'],
                          'catalogs': list(c['events']), 'audits': [row[0] for row in c['audits'].values()]}
                          for stage, c in cohorts.items()}}), flush=True)
    return {'wheel': wheel, 'predecessor': record['predecessor']['tag'], 'history_refusal': COMPACT_HISTORY_TAG}


def _release_metadata(repo: str, tag: str | None) -> dict:
    # Only public wheel identity and publication time cross into the proof.
    # Exclude counters and other mutable metadata from the final comparison.
    with ThreadPoolExecutor(max_workers=4) as pool:
        releases = {
            'predecessor': pool.submit(previous_release, repo, release_tag=tag),
            'compact-history': pool.submit(_stable_release, repo, COMPACT_HISTORY_TAG),
            'below-parent': pool.submit(_stable_release, repo, ADDITIVE_WRITER_TAG),
            'compact-middle': pool.submit(_compact_middle_release, repo),
        }
        snapshot = {}
        for role, future in releases.items():
            release = future.result()
            wheel = _published_wheel_identity(release, role)
            snapshot[role] = {'tag_name': wheel['tag'], 'id': wheel['release_id'],
                              'published_at': release['published_at'],
                              'assets': [{'name': wheel['name'], 'id': wheel['asset_id'], 'digest': wheel['digest']}]}
        return snapshot


def _seed_pre_cut(repo: str, work: Path, release: dict) -> dict:
    wheel, identity = _published_wheel(repo, release, work, role='below-parent')
    # Only used during bootstrap seeding; keep outside work/ so it is not copied
    # into the bounded final volume, and remove immediately once seeded.
    venv = work.parent / 'pre-cut-writer'
    try:
        old = _install_wheel(wheel, venv)
        home = work / 'pre-cut-home'
        binary = run_probe(old, 'identity', home)
        if binary['version'] != '3.2.9' or not Path(binary['storage']).is_relative_to(venv):
            raise RuntimeError(f'Wrong binary for the independent pre-cut proof: {binary}')
        (home / 'proof-id').write_text(uuid4().hex)
        _cut_probe('seed', old, binary, home)
        pairing = _cut_probe('seed-pairing', old, binary, home)['pairing']
        if _cut_probe('seed-bulk-history', old, binary, home)['new_messages'] != BULK_MESSAGES:
            raise RuntimeError('Independent additive proof did not populate released history')
        return {'pairing': pairing, 'wheel': identity}
    finally:
        shutil.rmtree(venv, ignore_errors=True)


HISTORICAL_CLONE_CONTROLS = (
    'tests/test_epoch3_low_space.py::test_exact_boundary_clones_before_reserve_or_copies_or_omits',
    'tests/test_epoch3_low_space.py::test_real_clone_errors_never_authorize_omission',
    'tests/test_epoch3_low_space.py::test_unproved_paths_keep_reserve_before_any_clone',
    'tests/test_epoch3_low_space.py::test_partial_conversion_rolls_back_schema_epoch_and_notice',
)


def _run_historical_clone_controls() -> None:
    # Run the four independent exact-graph mechanism controls concurrently in
    # isolated basetemp directories (after constrain() has already exited).
    with tempfile.TemporaryDirectory(prefix='epoch3-clone-controls-') as control_root:
        def _run_one(item: tuple[int, str]) -> tuple[str, subprocess.CompletedProcess[str]]:
            index, node = item
            basetemp = Path(control_root) / f'lane-{index}'
            result = subprocess.run(
                [sys.executable, '-m', 'pytest', '-p', 'no:asyncio', '-p', 'no:cacheprovider', '-q',
                 '--basetemp', str(basetemp), node],
                cwd=ROOT, capture_output=True, text=True, timeout=180,
            )
            return node, result

        with ThreadPoolExecutor(max_workers=len(HISTORICAL_CLONE_CONTROLS)) as pool:
            results = list(pool.map(_run_one, enumerate(HISTORICAL_CLONE_CONTROLS)))
        failed = []
        for node, result in results:
            if result.stdout:
                sys.stdout.write(result.stdout)
            if result.stderr:
                sys.stderr.write(result.stderr)
            if result.returncode != 0:
                failed.append(f'{node} (exit {result.returncode})')
        sys.stdout.flush()
        sys.stderr.flush()
        if failed:
            raise RuntimeError(f'Historical 0088→0089 clone/space/rollback control failed: {", ".join(failed)}')


def _verify_pre_cut(work: Path, candidate: Path, parent_reader: Path, seed: dict) -> int:
    from scripts.sqlite_proof_capacity import constrain

    home = work / 'pre-cut-home'
    before = _artifacts(home)
    (home / 'state/backups').mkdir(exist_ok=True)
    with constrain(_capacity_volume(), home, _probe_env(home), floor=256 * 1024 * 1024) as capacity:
        print(json.dumps({'additive_parent_capacity': capacity}), flush=True)
        profile = run_probe(candidate, 'additive-parent', home)
    if not Path(profile['storage']).is_relative_to(candidate.parent.parent):
        raise RuntimeError('Independent additive proof ran the wrong candidate binary')
    if before != _artifacts(home):
        raise RuntimeError('The low-space additive parent path changed backups')
    db = home / 'state/vibe.sqlite'
    _require_position(db, profile['revision'], 3)
    contents = _logical_db(db)
    run_probe(parent_reader, 'read-seed', home)
    run_probe(parent_reader, 'read-bulk-history', home)
    if run_probe(parent_reader, 'read-pairing', home)['pairing'] != seed['pairing'] or _logical_db(db) != contents:
        raise RuntimeError('The additive parent reader changed released data or pairing')
    # Separate historical edge: clone-first, capacity refusal/omission and rollback.
    # These are exact-graph mechanism controls, not a wheel or rollback claim.
    _run_historical_clone_controls()
    print(json.dumps({'pre_cut_no_copy_epoch': 3, 'additive_parent': profile['revision'],
                      'historical_clone_controls': 'passed'}), flush=True)
    return 3


def _seed_on_bootstrap(repo: str, tag: str | None, work: Path, releases: dict | None = None) -> None:
    from scripts.sqlite_proof_capacity import allocated_main, volume_numbers

    with ThreadPoolExecutor(max_workers=5) as pool:
        candidate_future = pool.submit(_build_candidate, work)
        if releases is None:
            releases = _release_metadata(repo, tag)
        release = releases['predecessor']
        additive_future = pool.submit(_seed_pre_cut, repo, work, releases['below-parent'])
        if tag is None and release['tag_name'] == COMPACT_HISTORY_TAG:
            print(f'Latest published stable predecessor for rehearsal: {COMPACT_HISTORY_TAG}', flush=True)
            print(PREVIEW_LIMIT, flush=True)

        predecessor_identity = _published_wheel_identity(release, 'predecessor')
        predecessor_wheel_future = pool.submit(
            _download_and_install_wheel, repo, release, work, work / 'venv', role='predecessor',
        )

        history_release = releases['compact-history']
        middle_release = releases['compact-middle']
        middle_identity = _published_wheel_identity(middle_release, 'compact-middle')
        middle_env = _compact_middle_env(middle_identity, predecessor_identity)

        history_future = None
        if predecessor_identity['tag'] != COMPACT_HISTORY_TAG:
            history_future = pool.submit(
                _download_and_install_wheel, repo, history_release, work, work / 'compact-writer',
                role='compact-history',
            )
        middle_future = None
        if middle_env != 'venv':
            middle_future = pool.submit(
                _download_and_install_wheel, repo, middle_release, work, work / middle_env,
                role='compact-middle',
            )

        candidate = candidate_future.result()
        if history_future is not None:
            history_python, history_wheel = history_future.result()
        else:
            history_python, history_wheel = predecessor_wheel_future.result()

        # Start seeding state-proof as soon as candidate + history_python are ready,
        # overlapping with remaining venv installs and _seed_pre_cut.
        seed = _seed_cut(candidate, history_python, work / 'state-proof')
        _, predecessor = predecessor_wheel_future.result()
        if predecessor != predecessor_identity:
            raise RuntimeError('Predecessor wheel changed before installation')
        if middle_future is not None:
            _, installed_middle = middle_future.result()
            if installed_middle != middle_identity:
                raise RuntimeError('Compact middle wheel changed before installation')
        middle = middle_identity
        additive = additive_future.result()

    volume = _capacity_volume()
    db = work / 'state-proof/state/vibe.sqlite'
    os.sync()  # The launcher sizes the transplant from the seeded allocation.
    allocated = allocated_main(db, volume.stat().st_dev)
    print(json.dumps({'bootstrap_capacity': volume_numbers(volume, seed['floor'], allocated)}), flush=True)
    with db.open('rb') as file:
        digest = hashlib.file_digest(file, 'sha256').hexdigest()
    record = dict(seed=seed, additive=additive, predecessor=predecessor, compact_middle=middle, history_wheel=history_wheel,
                  history_venv=history_python.parent.parent.name, allocated_main=allocated, main_sha256=digest)
    (work / 'bootstrap.json').write_text(json.dumps(record))


def _exercise_from_seed(repo: str, tag: str | None, work: Path, releases: dict | None = None) -> tuple[BuildCapabilities, str]:
    from scripts.release_package_version import package_version_from_release_tag
    from scripts.sqlite_proof_capacity import allocated_main

    record = json.loads((work / 'bootstrap.json').read_text())
    volume = _capacity_volume()
    db = work / 'state-proof/state/vibe.sqlite'
    allocated_main(db, volume.stat().st_dev)
    with db.open('rb') as file:
        if hashlib.file_digest(file, 'sha256').hexdigest() != record['main_sha256']:
            raise RuntimeError('Transplanted main database differs from the released seed')
    candidate = work / 'candidate/bin/python'
    predecessor = record['predecessor']
    proofs = verify_predecessor(work / 'venv/bin/python', work / 'state-proof',
                                expected_version=package_version_from_release_tag(predecessor['tag']),
                                candidate=candidate, history_python=work / record['history_venv'] / 'bin/python',
                                strict=_requires_3212(tag), release_mode=bool(tag), seed=record['seed'])
    tools = runpy.run_path(str(Path(__file__).with_name('sqlite_cut_release_probe.py')))
    proof_home = work / 'state-proof'
    tools['verify_paired_device'](proof_home, json.loads((proof_home / 'projection-sources.json').read_text()))
    proofs = proofs._replace(pre_cut_no_copy_epoch=_verify_pre_cut(
        work, candidate, work / record['history_venv'] / 'bin/python', record['additive']))
    # With the read-only snapshot, the action rechecks these same identities
    # against GitHub after both proof phases and before stamping the build.
    if releases is None:
        releases = _release_metadata(repo, tag)
    for role, expected in {'predecessor': predecessor, 'compact-history': record['history_wheel'],
                           'below-parent': record['additive']['wheel'], 'compact-middle': record['compact_middle']}.items():
        _published_wheel_identity(releases[role], role, expected=expected)
    return proofs, predecessor['tag']


def _no_shm_observation(work: Path, volume: Path) -> dict:
    # This is the bootstrap copy, after the independent final volume was
    # transplanted. No diagnostic can change the timed service fixture.
    record = json.loads((work / 'bootstrap.json').read_text())
    profile = record['seed']['profile']
    home = work / 'state-proof'
    candidate = work / 'candidate/bin/python'
    path = _cut_probe('parent-upgrade-path', candidate, profile, home)
    facts = {'candidate_version': profile['version'], 'candidate_head': path['candidate_head'],
             'pending_application': path['pending_application'], 'required_shm_bytes': SHM_REGION_BYTES,
             'normal_space_refusal_required': _requires_held_refusal(path['pending_application'])}
    if not path['pending_application']:
        return dict(facts, status='not applicable: candidate adds no pending schema')
    if path['parent_revision'] != profile['parent'] or path['candidate_head'] != profile['revision']:
        raise RuntimeError('Diagnostic does not use the expected installed upgrade path')
    db = home / 'state/vibe.sqlite'
    _require_position(db, profile['parent'], 3)
    # Quiesce only this disposable copy through SQLite, before restricting
    # capacity. Neither the required refusal nor this CLI is patched.
    with closing(sqlite3.connect(db.as_uri() + '?mode=rw', uri=True)) as conn:
        if conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone() != (0, 0, 0):
            raise RuntimeError('Could not checkpoint the disposable diagnostic fixture')
    with db.open('rb') as file:
        header = file.read(20)
    if header[18:20] != b'\x02\x02' or any(os.path.lexists(home / name) for name in (REGISTRY_WAL, REGISTRY_SHM, REGISTRY_JOURNAL)):
        raise RuntimeError('Diagnostic needs a quiescent WAL-mode home without preallocated side files')
    env = _probe_env(home)
    ballast = volume / '.no-shm-reserve'

    def available() -> int:
        fs = os.statvfs(volume)
        return fs.f_bavail * fs.f_frsize

    with ballast.open('xb') as file:
        os.sync()  # This independent diagnostic window does not use constrain().
        # Leave two filesystem blocks for incidental metadata. Large extent
        # allocation may itself use blocks; back off on ENOSPC and resample.
        unit = os.statvfs(volume).f_frsize
        offset = 0
        chunk = available()
        while available() >= SHM_REGION_BYTES:
            length = min(chunk, max(unit, available() - 2 * unit))
            if length < unit:
                raise RuntimeError('Could not obtain the diagnostic no-SHM range')
            try:
                os.posix_fallocate(file.fileno(), offset, length)
            except OSError as exc:
                if exc.errno != errno.ENOSPC:
                    raise
                chunk = (length // unit // 2) * unit
            else:
                offset += length
        os.fsync(file.fileno())
        free = available()
        if not 0 <= free < SHM_REGION_BYTES:
            raise RuntimeError('Diagnostic volume can still allocate SHM')
        facts.update(available_bytes_before=free, filesystem_block_bytes=unit, shm_absent_before=True)
        try:
            result = _run_ordinary_cli(candidate, home, env)
            output = dict(status='observed', exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr)
        except subprocess.TimeoutExpired as exc:
            output = dict(status='timed out', exit_code=None, stdout=exc.stdout or b'', stderr=exc.stderr or b'')
        shm = home / REGISTRY_SHM
        try:
            entry = shm.lstat()
        except FileNotFoundError:
            entry = None
        facts.update(available_bytes_after=available(), shm_size_after=entry.st_size if entry else None,
                     shm_allocated_bytes_after=entry.st_blocks * 512 if entry else 0)
    ballast.unlink()
    # surrogateescape plus JSON ASCII escaping preserves even non-UTF8 output.
    for stream in ('stdout', 'stderr'):
        output[stream] = output[stream].decode('utf-8', errors='surrogateescape')
    return {**facts, **output}


def _activate_verified_build(facts: BuildCapabilities, *, source_root: Path) -> None:
    if (type(facts.predecessor_epoch) is not int or facts.predecessor_epoch < 4
            or type(facts.pre_cut_no_copy_epoch) is not int or facts.pre_cut_no_copy_epoch != 3):
        raise RuntimeError('Incomplete constrained SQLite release evidence; nothing activated')
    activate_build(facts, source_root=source_root)
    print(json.dumps({'activated': True, 'verified_capabilities': facts._asdict()}))


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except ReleasesRateLimit as exc:
        raise SystemExit(str(exc)) from None


def _main(argv: list[str] | None = None) -> int:
    if not __debug__:
        raise RuntimeError("SQLite predecessor verification requires Python assertions")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default="avibe-bot/avibe")
    parser.add_argument("--release-tag", help="Target being published (excluded from predecessor selection)")
    parser.add_argument('--activate', action='store_true', help='Stamp the proven predecessor epoch in the release build')
    parser.add_argument("--require-refusal", action="store_true", help="Negative floor control: require unsupported-reader refusal, never activate")
    parser.add_argument('--probe', choices=('identity', 'prepare-head', 'post-cut-openers', 'seed', 'seed-head',
                                            'seed-show-workdir', 'repair-show-workdir', 'read-show-workdir',
                                            'open', 'open-read-only', 'seed-bot-home', 'repair-bot-home', 'read-bot-home',
                                            'exercise', 'verify', 'projection-seed', 'projection-read', 'write-head',
                                            'epoch3-prepare', 'epoch3-seed', 'epoch3-read', 'epoch3-exercise', 'epoch3-return',
                                            'seed-pairing', 'read-pairing', 'service-ready', 'contract-profile', 'read-seed',
                                            'additive-parent', 'parent-upgrade-path', 'seed-phone', 'seed-bulk-history', 'read-bulk-history',
                                            'device-floor', 'projection-files', 'compact-roundtrip-history', 'compact-roundtrip-before',
                                            'compact-roundtrip-short', 'compact-roundtrip-read', 'compact-roundtrip-after',
                                            'compact-roundtrip-return'),
                        help=argparse.SUPPRESS)
    parser.add_argument('--capacity-phase', choices=('seed', 'exercise', 'diagnostic', 'compact-fallback'), help=argparse.SUPPRESS)
    parser.add_argument('--proof-result', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--snapshot-releases', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--release-metadata', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--activate-result', type=Path, help=argparse.SUPPRESS)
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

    if args.activate:
        parser.error('--activate must be handled by scripts/run_sqlite_predecessor_contract.sh after both capacity phases')
    if args.snapshot_releases:
        print(json.dumps(_release_metadata(args.repo, args.release_tag), sort_keys=True))
        return 0
    if args.activate_result:
        facts = BuildCapabilities(**json.loads(args.activate_result.read_text()))
        _activate_verified_build(facts, source_root=Path.cwd())
        return 0
    if args.require_refusal:
        release = previous_release(args.repo, release_tag=args.release_tag)
        with tempfile.TemporaryDirectory(prefix='sqlite-predecessor-refusal-') as directory:
            home = Path(directory).resolve()
            wheel, _ = _published_wheel(args.repo, release, home)
            verify_predecessor(_install_wheel(wheel, home / 'venv'), home / 'state-proof',
                               expected_version=package_version_from_release_tag(release['tag_name']), require_refusal=True)
        return 0
    if args.capacity_phase == 'compact-fallback':
        # Separate fresh scratch mount; the existing capacity proof has finished.
        root = Path('/proof')
        receipt = _verify_compact_fallback(root / 'work', root / 'compact-home')
        receipt['status'] = 'passed'
        receipt['head'] = _run('git', '-C', str(ROOT), 'rev-parse', 'HEAD').strip()
        with (root / 'compact-result.json').open('x') as file:
            json.dump(receipt, file)
        return 0
    volume = _capacity_volume()
    work = volume / 'work'
    metadata = json.loads(args.release_metadata.read_text()) if args.release_metadata else None
    if args.capacity_phase == 'seed':
        work.mkdir()
        _seed_on_bootstrap(args.repo, args.release_tag, work, metadata)
        return 0
    if args.capacity_phase == 'diagnostic':
        try:
            info = _no_shm_observation(work, volume)
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            info = {'status': 'not observed: diagnostic setup or collection failed', 'error': str(exc)}
        receipt = json.dumps({'informational_only': True, 'command': 'vibe task list --global', **info})
        print(receipt, flush=True)
        return 0
    if args.capacity_phase != 'exercise' or args.proof_result != volume / 'verified.json':
        parser.error('Run the two-volume proof via scripts/run_sqlite_predecessor_contract.sh')
    proofs, predecessor = _exercise_from_seed(args.repo, args.release_tag, work, metadata)
    strict = _requires_3212(args.release_tag)
    from storage.compatibility import VERIFIED_PREDECESSOR_EPOCH

    if strict and proofs.predecessor_epoch != 4:
        raise RuntimeError('Missing exact stable v3.2.12 crossed read/write proof')
    # Publishing reruns the tests, not the decision to drop a reviewed source claim.
    if VERIFIED_PREDECESSOR_EPOCH is not None and VERIFIED_PREDECESSOR_EPOCH != proofs.predecessor_epoch:
        raise RuntimeError('This source enables head no-copy without a passing published-predecessor contract')
    # Pre-cut no-copy remains a required observation, never a source stamp.
    if type(proofs.pre_cut_no_copy_epoch) is not int or proofs.pre_cut_no_copy_epoch != 3:
        raise RuntimeError('Missing independent pre-cut no-copy and clone/space proof')
    if proofs.predecessor_epoch is None and (args.release_tag or predecessor != COMPACT_HISTORY_TAG):
        raise RuntimeError('Missing crossed published-predecessor proof')
    print('Capacity proof: update completed below main-DB allocation; smaller temporary files are not excluded.', flush=True)
    with args.proof_result.open('x') as file:
        json.dump(proofs._asdict(), file)
    print(json.dumps({'verified_capabilities': proofs._asdict(), 'activated': False}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
