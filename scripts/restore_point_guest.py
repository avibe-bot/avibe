#!/usr/bin/env python3
"""Restore-point release proof. Run only on a disposable Linux guest.
Each case keeps a new fixture under /tmp/avibe-restore-*. Never pass a home,
credentials or a service address. Require exit 0 and a final 'passed' line.
See docs/plans/vibey-restore-points.md for evidence and stop rules.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import AsyncMock


HERE = Path(__file__).resolve()
SID = 'ses_main'
EARLY = 'earlier-alpha'
LATE = 'abandoned-beta'
OLD = 'rollback-gamma'
NEW = 'upgraded-delta'


def report(stage, **fields):
    print(json.dumps(dict(stage=stage, **fields), sort_keys=True), flush=True)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def ledger(db):
    """Compare all rows and all columns, not counts. Never print bodies."""
    from contextlib import closing
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.execute('BEGIN')
        result = {}
        for table, in conn.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name"):
            name = '"' + table.replace('"', '""') + '"'
            columns = list(conn.execute(f'PRAGMA table_info({name})'))
            keys = [column[0] for column in columns if column[5]]
            rows = {}
            names = [column[1] for column in columns]
            for i, row in enumerate(conn.execute(f'SELECT * FROM {name}')):
                key = repr(tuple(row[j] for j in keys)) if keys else str(i)
                record = {column[1]: digest(repr(value).encode()) for column, value in zip(columns, row)}
                if table == 'agent_events':
                    event = dict(zip(names, row))
                    record['_expirable_trace'] = (event['visibility'] == 'trace' and event['event_type'] == 'tool_call'
                                                   and event['context_seq'] is None)
                rows[key] = record
            result[table] = rows
        return result


def changes(stage, before, after):
    protected = {'messages', 'agent_events', 'session_turns', 'message_deliveries', 'restore_points',
                 'context_versions', 'context_roots', 'context_message_epochs', 'payload_blobs'}
    damaged = []
    for table in sorted(before.keys() | after.keys()):
        left, right = before.get(table, {}), after.get(table, {})
        for key in sorted(left.keys() | right.keys()):
            if left.get(key) == right.get(key):
                continue
            op = 'insert' if key not in left else 'delete' if key not in right else 'update'
            columns = [k for k, v in left.get(key, {}).items() if right.get(key, {}).get(k) != v]
            expired = op == 'delete' and table == 'agent_events' and left[key]['_expirable_trace']
            report(stage, table=table, key=key, op=op, changed=columns, expired_tool_trace=expired)
            if table in protected and op != 'insert' and not expired:
                damaged.append((table, key, op, columns))
    if damaged:
        raise RuntimeError(f'STOP: stored records changed: {damaged}')


def added_rows(saved, current):
    # Web order uses wall time, so a later Turn can interleave with saved rows.
    saved_ids = {row[0] for row in saved}
    assert len(saved_ids) == len(saved)
    assert len({row[0] for row in current}) == len(current)
    assert [row for row in current if row[0] in saved_ids] == saved
    return [row for row in current if row[0] not in saved_ids]


def ends_quietly_when_asked_again(provider):
    """The scripted partner says everything in final messages. A version that tells it nobody reads them gets an empty end,
    outside the scripts and the requests that are counted, so the same scripts serve every version."""
    from core.agent_core.ai.provider import Done
    from tests.agent_core.fakes import assistant

    scripted = provider.stream

    async def stream(request, cancel):
        if 'obody reads the final message.' in str(request.messages[-1]):  # Its words changed in 2026-12.
            yield Done(assistant(''))
            return
        async for event in scripted(request, cancel):
            yield event

    provider.stream = stream


class Scenario:
    def __init__(self, home, engine, bot, store, h, client, headers):
        self.home, self.engine, self.bot, self.store = home, engine, bot, store
        self.h, self.client, self.headers = h, client, headers
        self.path = f'/api/sessions/{bot.session_id}'
        self.ipc = None
        assert bot.session_id == SID

    def api(self, method, path, payload=None):
        options = {'headers': self.headers}
        if payload is not None:
            options['json'] = payload
        response = getattr(self.client, method)(path, **options)
        if response.status_code != 200:
            raise RuntimeError(f'{method} {path}: {response.status_code} {response.get_json().get("code")}')
        return response.get_json()

    def point(self, action='', **payload):
        return self.api('post', self.path + '/restore-points' + action, payload)

    def listing(self):
        page = self.api('get', self.path + '/messages?limit=500')
        assert not page.get('next_after_id') and not page.get('next_before_id')
        return [(m['id'], m['type'], m['text']) for m in page['messages']]

    def head(self):
        with self.engine.connect() as conn:
            return max(conn.exec_driver_sql(f'SELECT max(context_seq) FROM {table} WHERE session_id=?', (SID,)).scalar() or 0
                       for table in ('messages', 'agent_events'))

    async def snapshot(self, stage, *, legacy=False):
        rows = self.listing()
        seq = self.head()
        report(stage, head=seq, ids=[r[0] for r in rows], conversation=digest(json.dumps(rows).encode()),
               shown=[s for s in (EARLY, LATE, OLD, NEW) if s in str(rows)])
        response = await self.ipc('/internal/debug/request/preview', {
            'caller': {'kind': 'local'}, 'session_id': SID, 'context_seq': seq,
        })
        result = response.json()
        if legacy and (response.status_code == 409 or (response.status_code == 200 and not result.get('wire_prepared'))):
            report(stage, preview_refusal=result.get('error') or result.get('reason') or result.get('status'))
            try:
                await self.h.agent.store.load_for_preview(SID, context_seq=seq)
            except Exception as exc:
                report(stage, reader=type(exc).__name__, unknown_return='context_return' in str(exc))
            return rows, None
        assert response.status_code == 200 and result['wire_prepared'], result
        path = Path(result['request_body_path']).resolve()
        assert path.is_relative_to(self.home.resolve())
        body = path.read_bytes()
        assert len(body) == result['body_bytes'] and digest(body) == result['body_sha256']
        report(stage, size=len(body), sha256=digest(body), wire=[s for s in (EARLY, LATE, OLD, NEW) if s.encode() in body])
        return rows, body

    async def send(self, value, *, legacy=False):
        from core.agent_core.ai.preview import preview_wire_request
        from tests.test_vibey_agent import _as_agent, _turn, NOW
        from storage.models import session_turns

        start = len(self.h.provider.requests)
        request = _as_agent(self.h.request(value), self.bot.agent)
        request.working_path = str(self.bot.directory)
        error = None
        try:
            await self.h.agent.handle_message(request)
        except Exception as exc:
            if not legacy:
                raise
            error = type(exc).__name__
        # The adapter's test Turn owner observes the terminal callback. Persist
        # that outcome, never a synthetic success on an unknown event/refusal.
        tid = _turn(request.context)
        terminal = next((t for t in self.h.controller.terminals if t['turn'] == tid), None)
        sent = self.h.provider.requests[start:]
        failed = error or not sent or not terminal or terminal['is_error']
        outcome = 'failed' if failed else 'completed'
        report('turn', turn=tid, outcome=outcome, terminal=terminal, requests=len(sent))
        with self.engine.begin() as conn:
            assert conn.execute(session_turns.update().where(session_turns.c.id == tid).values(
                state='terminal', terminal_outcome=outcome, terminal_at=NOW,
                settled_by=terminal['settled_by'] if terminal else 'no_terminal_result')).rowcount == 1
        for request in sent:
            body = (await preview_wire_request(request, gateway=True)).body
            report('provider', sha256=digest(body), size=len(body),
                   includes=[s for s in (EARLY, LATE, OLD, NEW) if s.encode() in body])
        if failed:
            marker = value if value in (EARLY, LATE, OLD, NEW) else 'condensing input'
            report('turn refusal', input=marker, error=error, terminal=self.h.controller.terminal_errors[-1:], requests=len(sent))
            if not legacy:
                raise RuntimeError(f'Expected a completed Turn for {marker}')
        return sent

    async def forward(self, *, roundtrip):
        from core.agent_core.ai.provider import Done
        from tests.agent_core.agent.test_compaction import history, tokens, MIND_FILE, MIND_PLACEHOLDERS, MISSION, MEMO_FILE, _edit, _batch, CHECKPOINT
        from tests.agent_core.fakes import assistant

        h = self.h
        scratch = h.agent._state_dir / 'scratch' / SID
        h.provider.scripts.extend([*history(), _batch(
            _edit('mind', scratch / MIND_FILE, (MIND_PLACEHOLDERS['## Mission'], MISSION)),
            _edit('memo', scratch / MEMO_FILE, ('- [ ] (#1)', '- [x] (#1)')),
        ), [Done(assistant(CHECKPOINT))], [Done(assistant('post-condense'))], [Done(assistant('beta answer'))]])
        await self.send(EARLY)
        await self.send(tokens(22000))
        with self.engine.connect() as conn:
            summary = conn.exec_driver_sql("SELECT content_json FROM agent_events WHERE session_id=? AND "
                                           "event_type='context_compaction' ORDER BY context_seq DESC LIMIT 1", (SID,)).scalar_one()
            assert EARLY in str(json.loads(summary)['memo'])
        self.api('put', '/api/settings/experimental/restore-points', {'enabled': True})
        early = await self.snapshot('A')
        assert early[0] and EARLY in str(early[0]) and EARLY.encode() in early[1] and b'post-condense' in early[1]
        pid = self.point()['point_id']
        await self.send(LATE)
        late = await self.snapshot('B')
        assert LATE.encode() in late[1] and LATE in str(late[0])
        beta = added_rows(early[0], late[0])
        assert len(beta) == 1 and {(kind, text) for _, kind, text in beta} == {('user', LATE)}
        assert b'beta answer' in late[1]
        estimate = self.point('/preview-return', point_id=pid)
        assert not estimate['present_is_point'] and estimate['messages_removed'] == len(late[0]) - len(early[0])
        receipt = self.point('/return', point_id=pid, save_present=True)
        auto = receipt['saved_point_id']
        assert auto and len(receipt['points']) == 2 and LATE not in str(receipt)
        assert await self.snapshot('returned A') == early
        if roundtrip:
            back = self.point('/return', point_id=auto, save_present=True)
            assert back['saved_point_id'] is None and len(back['points']) == 2
            assert await self.snapshot('returned B') == late
            return
        fixture = {'a': early[0], 'b': late[0], 'auto': auto, 'wire': digest(early[1]), 'seq': receipt['context_seq']}
        with self.engine.connect() as conn:
            roots = conn.exec_driver_sql('SELECT event_id,version_id FROM context_roots WHERE session_id=?', (SID,)).all()
            versions = conn.exec_driver_sql('SELECT id,body FROM context_versions').all()
            assert len(roots) == 1 and len(versions) == 2 and all(digest(raw) == vid for vid, raw in versions)
            fixture.update(event=roots[0][0], active=roots[0][1], versions=sorted(v for v, _ in versions))
            report('switch', event=roots[0][0], active=roots[0][1], seq=receipt['context_seq'], versions=fixture['versions'])
        (self.home / 'witness.bin').write_bytes(early[1])
        (self.home / 'witness.json').write_text(json.dumps(fixture))

    def verify_roots(self, witness):
        from storage.context_versions import decode
        with self.engine.connect() as conn:
            event, active = conn.exec_driver_sql('SELECT event_id,version_id FROM context_roots WHERE session_id=?', (SID,)).one()
            assert (event, active) == (witness['event'], witness['active'])
            versions = dict(conn.exec_driver_sql('SELECT id,body FROM context_versions').all())
            assert sorted(versions) == witness['versions']
            labels = conn.exec_driver_sql('SELECT id,version_id FROM restore_points WHERE session_id=?', (SID,)).all()
            assert len(labels) == 2 and {v for _, v in labels} == set(versions)
            for point, vid in labels:
                doc, _ = decode(vid, versions[vid])
                assert (point == witness['auto']) == (vid != active)
                # A line for the partner alone belongs to its memory and stands on no page.
                shown = {mid for mid in doc['display'] if not mid.startswith('topic:')}
                assert shown == {r[0] for r in witness['a' if vid == active else 'b']}
            report('intact', active=active, event=event, versions=sorted(versions))

    async def reopen(self, stage, *, legacy):
        from core.agent_core.ai.provider import Done
        from storage import sqlite_slimming
        from tests.agent_core.fakes import assistant
        witness = json.loads((self.home / 'witness.json').read_text())
        before, before_wire = await self.snapshot(stage, legacy=legacy)
        if not legacy:
            body = before_wire
            self.verify_roots(witness)
            saved = [tuple(row) for row in witness['a']]
            suffix_ids = set()
            assert LATE not in str(before) and LATE.encode() not in body and EARLY.encode() in body
            suffix = self.home / 'suffix.json'
            if stage == 'upgrade' and suffix.exists():
                proof = json.loads(suffix.read_text())
                # Unaccepted input can remain queued; never treat a failed
                # admission as proof that it should be in model context.
                suffix_ids = set(proof['ids'])
                if proof['accepted']:
                    assert OLD.encode() in body
            assert {row[0] for row in added_rows(saved, before)} == suffix_ids
            if self.head() == witness['seq']:
                assert before == saved and body == (self.home / 'witness.bin').read_bytes()
                assert digest(body) == witness['wire']
        value = NEW if stage == 'upgrade' else OLD
        self.h.provider.scripts.append([Done(assistant(value + ' answer'))])
        sent = await self.send(value, legacy=legacy)
        after, body = await self.snapshot(stage + ' after Turn', legacy=legacy)
        if stage == 'rollback':
            with self.engine.connect() as conn:
                # Only a sequenced input entered context. Legacy display-only
                # inserts lack a return epoch and are recorded separately.
                ids = [r[0] for r in conn.exec_driver_sql(
                    "SELECT id FROM messages WHERE session_id=? AND context_seq>? AND type != 'assistant' AND id NOT LIKE 'topic:%'",
                    (SID, witness['seq']),
                )]
                accepted = any(row[0] in ids and OLD in str(row[2]) for row in after)
                report('rollback suffix', ids=ids, accepted=accepted)
                (self.home / 'suffix.json').write_text(json.dumps(dict(ids=ids, accepted=accepted)))
        if not legacy:
            assert len(sent) == 1 and LATE not in str(sent[0].messages) and EARLY in str(sent[0].messages)
            assert value in str(after) and value.encode() in body and LATE.encode() not in body
            if stage == 'upgrade' and OLD.encode() in before_wire:
                assert OLD in str(sent[0].messages) and OLD.encode() in body
        old = ledger(self.home / 'state/vibe.sqlite')
        if not legacy:
            from storage import restore_points
            restore_points.maintain(self.engine)
        from datetime import datetime, timezone
        from storage import agent_events_retention
        retention = agent_events_retention.run_retention(
            self.engine, retention_days=1, now=datetime(2099, 1, 1, tzinfo=timezone.utc))
        status = sqlite_slimming.run_slim(self.engine, compact=False)
        report('maintenance', slim=status.get('status'), deleted=retention['deleted_rows'])
        assert status['status'] == 'ok'
        changes('maintenance', old, ledger(self.home / 'state/vibe.sqlite'))
        if not legacy:
            self.verify_roots(witness)
            assert await self.snapshot(stage + ' after maintenance') == (after, body)


async def exercise(home, engine, stage, *, legacy=False, flip=False):
    import httpx
    from core.bots import BotService
    from core.internal_server import create_app
    from core.session_turns import SessionTurnManager
    from tests.agent_core.agent.test_compaction import reader, tokens
    from tests.test_vibey_agent import _agent_store, _Harness, _SCOPES, upsert_scope, NOW
    from tests.ui_server_test_helpers import csrf_headers
    from vibe import internal_client, ui_server

    store = _agent_store(engine)
    try:
        bots = BotService(store)
        bot = bots.ensure_main_bot() if stage in ('seed', 'roundtrip') else bots.get_bot('main')
        with engine.begin() as conn:
            _SCOPES['avibe'] = upsert_scope(conn, platform='avibe', scope_type='project', native_id='probe', now=NOW)
        client = ui_server.app.test_client()
        h = _Harness(engine, home, 'avibe', [], session_id=SID, tools=[reader(tokens(3000))])
        ends_quietly_when_asked_again(h.provider)
        controller = h.controller
        controller.vibe_agent_store = store
        controller.hub_limits['input_limit'] = 100000
        controller.model_hub_runtime.describe_vibey_request = AsyncMock(return_value=await controller._resolve('vibey', 'test-model'))
        controller.agent_service.agents = {'vibey': h.agent}
        scenario = Scenario(home, engine, bot, store, h, client, csrf_headers(client))
        if stage == 'seed':
            assert not scenario.listing()
            return
        from dataclasses import replace
        controller.resolve_vibe_agent_for_context = lambda *args, **kwargs: replace(bot.agent, model='test-model')
        turns = SessionTurnManager(controller)
        turns._engine = engine
        turns._resume_post_terminal = AsyncMock()  # No pending arrivals in this exercise.
        saved = controller.session_turns
        controller.session_turns = turns
        app = create_app(controller)
        controller.session_turns = saved

        async def ipc(path, data):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://controller') as client:
                return await client.post(path, json=data)

        scenario.ipc = ipc
        if not legacy:
            from core.handlers import restore_points
            from unittest.mock import patch

            async def post(data):
                return (await ipc('/internal/restore-points', data)).json()

            if stage in ('roundtrip', 'switch'):
                with patch.object(internal_client, 'restore_points', post):
                    if flip:
                        assert not restore_points.RESTORE_POINT_RETURN_ENABLED
                        with patch.object(restore_points, 'RESTORE_POINT_RETURN_ENABLED', True):
                            await scenario.forward(roundtrip=stage == 'roundtrip')
                    else:
                        assert restore_points.RESTORE_POINT_RETURN_ENABLED
                        await scenario.forward(roundtrip=stage == 'roundtrip')
                return
            if stage == 'rollback':
                assert not restore_points.RESTORE_POINT_RETURN_ENABLED
                refused = client.post(scenario.path + '/restore-points/return', json={}, headers=scenario.headers)
                assert refused.get_json()['code'] == 'feature_off'
        await scenario.reopen(stage, legacy=legacy)
    finally:
        store.close()


def worker(stage, fixtures, mode, expected, home):
    import importlib.metadata
    import types
    import storage
    from config import paths
    from storage.db import create_sqlite_engine
    from config.v2_config import V2Config

    # Never put a checkout on sys.path: select only the tests package of the
    # matching revision. Every product import must resolve to this installation.
    version = importlib.metadata.version('avibe-os')
    assert version == expected and Path(storage.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    package = types.ModuleType('tests')
    package.__path__ = [str(fixtures / 'tests')]
    sys.modules['tests'] = package
    from vibe import service_main
    # The release probe imports the source entry's name. A wheel ships the
    # very same file as vibe.service_main, never as a top-level main module.
    sys.modules['main'] = service_main
    db = paths.get_sqlite_state_path().resolve()
    assert db == home / 'state/vibe.sqlite'
    paths.ensure_data_dirs()
    if stage in ('seed', 'roundtrip'):
        assert not db.exists()
        V2Config.default().save()
    else:
        assert db.is_file()
    report(stage, version=version, storage=storage.__file__)
    try:
        probe = runpy.run_path(str(fixtures / 'scripts/sqlite_predecessor_contract.py'))
        probe['_prepare_fixture_registry'](home, db)
        engine = create_sqlite_engine(db)
        with engine.connect() as conn:
            report(stage, opened=True, revision=conn.exec_driver_sql('SELECT version_num FROM alembic_version').scalar_one())
    except Exception as exc:
        report(stage, opened=False, refusal=type(exc).__name__)
        if stage == 'rollback' and mode == 'legacy' and type(exc).__name__ in {
            'IncompatibleDatabaseRevisionError', 'CompatibilityEpochError',
        }:
            raise SystemExit(42) from exc
        raise
    try:
        asyncio.run(exercise(home, engine, stage, legacy=mode == 'legacy', flip=mode == 'test'))
    finally:
        engine.dispose()


def run(args):
    root = Path(tempfile.mkdtemp(prefix='avibe-restore-', dir='/tmp'))
    report('guest', evidence=str(root), case=args.case)
    try:
        run_case(args, root)
    except Exception as exc:
        raise RuntimeError(f'STOP: preserve {root} and report it to the lead. Do not retry.') from exc


def run_case(args, root):
    home = root / 'fixture'
    home.mkdir()
    env = runpy.run_path(str(HERE.with_name('sqlite_predecessor_contract.py')))['_probe_env'](home)
    env['PATH'] = '/usr/local/bin:/usr/bin:/bin'
    launcher = root / 'bin/vibe'
    db = home / 'state/vibe.sqlite'

    def step(stage, installation, mode):
        prefix, fixtures, version = installation
        target = Path(prefix).absolute() / 'bin/vibe'
        fixtures = Path(fixtures).resolve()
        python = target.with_name('python')
        before = ledger(db) if db.exists() else None
        subprocess.run([str(python), '-IBc', 'import sys; from vibe.upgrade import activate_launcher_target; '
                        'activate_launcher_target(*sys.argv[1:])', str(launcher), str(target)],
                       env=env, cwd=home, check=True, timeout=60)
        assert launcher.resolve() == target.resolve()
        selected = launcher.resolve().parent / 'python'
        # Exercise the launcher after the selected generation's service-owned
        # preparation. An ordinary CLI must not perform a pending upgrade.
        report(stage, selected=str(selected))
        result = subprocess.run([str(selected), '-IB', str(HERE), '--worker', stage, str(fixtures), mode, version],
                                cwd=home, env=env, timeout=180)
        cli = subprocess.run([str(launcher), 'task', 'list', '--global'], cwd=home, env=env, timeout=60, capture_output=True)
        report(stage, cli=cli.returncode, worker=result.returncode)
        if before is not None and stage in ('rollback', 'upgrade'):
            changes(stage, before, ledger(db))
        if stage == 'rollback' and mode == 'legacy' and result.returncode == 42:
            report(stage, unsupported=True, conversation='not opened', send='not possible',
                   note='Record the reader refusal. The forward build must still reopen and run a Turn.')
            return
        if cli.returncode or result.returncode:
            raise RuntimeError(f'{stage} failed; preserve the fixture and inspect the refusal')

    mode = 'test' if args.simulate_flip else 'shipped'
    if args.case == 'roundtrip':
        step('roundtrip', args.forward, mode)
    else:
        assert args.reader and Path(args.reader[0]).resolve() != Path(args.forward[0]).resolve()
        if args.case == 'stable':
            assert args.reader[2] == '3.2.12'
        elif args.case == 'rc6':
            assert args.reader[2] == '3.2.13rc6'
        step('seed', args.reader, 'seed')
        step('switch', args.forward, mode)
        step('rollback', args.reader, 'legacy' if args.case in ('stable', 'rc6') else 'floor')
        step('upgrade', args.forward, mode)
    report('passed', case=args.case)


if __name__ == '__main__':
    if not __debug__ or sys.platform != 'linux':
        raise SystemExit('Use a disposable Linux guest and run Python without -O.')
    os.umask(0o077)
    if sys.argv[1:2] == ['--worker']:
        home = Path.cwd().resolve()
        assert home.parent.parent == Path('/tmp') and home.parent.name.startswith('avibe-restore-')
        assert home.name == 'fixture' and home == Path(os.environ['AVIBE_HOME']).resolve()
        worker(sys.argv[2], Path(sys.argv[3]), sys.argv[4], sys.argv[5], home)
    else:
        parser = argparse.ArgumentParser(
            description=__doc__,
            epilog='Example: %(prog)s roundtrip --simulate-flip --forward /proof/forward /src/head VERSION',
        )
        parser.add_argument('case', choices=('roundtrip', 'stable', 'rc6', 'floor'))
        parser.add_argument('--simulate-flip', action='store_true',
                            help='Rehearse the flip in a test worker. Omit for the actual flip candidate.')
        for flag, role in (('--forward', 'Candidate'), ('--reader', 'Rollback reader (except roundtrip)')):
            parser.add_argument(flag, nargs=3, required=flag == '--forward', metavar=('VENV', 'SOURCE', 'VERSION'),
                                help=f'{role}: installed environment, matching checkout and distribution version.')
        run(parser.parse_args())
