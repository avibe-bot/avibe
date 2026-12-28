"""Synthetic SQLite v1 capsule upgrade, actual Agent.run + scripted provider. No service or network."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import resource
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace

HERE = Path(__file__).resolve()
clock = time.perf_counter


def report(**data):
    print('SCALE', json.dumps(data, sort_keys=True), flush=True)


def driver(old, new, root, smoke=False):
    assert __debug__ and old.is_dir() and new.is_dir() and old != new
    if not smoke:
        assert sys.platform == 'linux' and os.environ.get('GITHUB_ACTIONS') == 'true'
        assert root.is_relative_to(Path(os.environ['RUNNER_TEMP']).resolve())
    root.mkdir(parents=True, exist_ok=True)
    for size in ([136] if smoke else [60000, 100000]):
        width = 1 if smoke else 6
        with tempfile.TemporaryDirectory(dir=root) as td:
            seed = Path(td) / 'seed'
            def child(action, source, count, home):
                env = {k: v for k, v in os.environ.items() if k in ('PATH', 'LANG', 'TMPDIR', 'PYTHONPATH', 'GITHUB_ACTIONS')}
                env.update(HOME=str(home), AVIBE_HOME=str(home/'synthetic'), XDG_CONFIG_HOME=str(home/'config'),
                           XDG_DATA_HOME=str(home/'data'), XDG_CACHE_HOME=str(home/'cache'), PYTHONNOUSERSITE='1')
                subprocess.run([sys.executable, '-B', str(HERE), 'child', action, str(size), str(count)],
                               env=env, cwd=source, check=True, timeout=640)
            seed.mkdir()
            child('seed', old, width, seed)
            for count in ([1] if smoke else [1, 6]):
                for name, source in [('old', old), ('new', new)]:
                    with tempfile.TemporaryDirectory(dir=td) as dest:
                        home = Path(dest)
                        shutil.copytree(seed/'synthetic', home/'synthetic')
                        child(name, source, count, home)
                        if name == 'new':
                            # Same SQLite DB through three independent app processes.
                            # Keep an identical starting point for an old-writer control.
                            control = Path(td) / f'control-{count}'
                            shutil.copytree(home/'synthetic', control)
                            child('back', old, count, home)
                            child('again', new, count, home)
                            # Same HOME path, same input rows. Only difference: let
                            # old build its own newest certificate instead of reading ours.
                            (home/'synthetic').rename(home/'finished')
                            control.rename(home/'synthetic')
                            child('own', old, count, home)
                            bodies = json.loads((home/'back.json').read_text())
                            assert len(bodies) == count and bodies == json.loads((home/'own.json').read_text())
                            report(stage='rollback_equal', size=size, count=count, bodies=bodies)


def worker(action, size, count):
    assert (size == 136 and count == 1) or (sys.platform == 'linux' and os.environ.get('GITHUB_ACTIONS') == 'true'
                                           and size in (60000, 100000) and count in (1, 6))
    sys.path.insert(0, str(Path.cwd()))
    from config import paths
    from core.agent_core.agent.loop import Agent
    from core.agent_core.ai.provider import Done
    from core.agent_core.messages import (ToolCallBlock, ToolResultMessage, text, HostedToolBlock, HostedAction,
                                           HostedRecord, HostedNative, HostedSummary, message_to_dict)
    from storage import agent_transcript as tr, agent_runtime_transcript as ar, migrations, messages_service
    from storage.db import create_sqlite_engine
    from storage.settings_service import upsert_scope
    from tests.agent_core.fakes import FakeJobHost, FakeModelRouter, ScriptedProvider, assistant, input_row, user
    for m in (ar, tr, migrations, sys.modules[Agent.__module__]):
        assert Path(m.__file__).resolve().is_relative_to(Path.cwd())
    assert ar.CAPSULE_VERSION == 1
    assert hasattr(ar, '_REFUSAL_DIGEST') == (action in ('new', 'again'))
    base = Path(os.environ['AVIBE_HOME']).resolve()
    db = paths.get_sqlite_state_path().resolve()
    assert base == Path.home()/'synthetic' and db.is_relative_to(base) and db.exists() == (action != 'seed')
    base.mkdir(exist_ok=True)
    if action != 'seed':
        with db.open('rb') as f:
            report(stage=action, size=size, count=count, input_sha=hashlib.file_digest(f, 'sha256').hexdigest())
    migrations.run_migrations(db)
    engine = create_sqlite_engine(db)
    sessions = [f'ses_bench{i}' for i in range(count)]
    witness = 'ses_overlap'
    stamp = '2026-12-01T00:00:00.000000Z'
    with engine.begin() as c:
        scope = upsert_scope(c, platform='avibe', scope_type='project', native_id='proj_measure', now=stamp)
        if action == 'seed':
            for sid in [*sessions, witness]:
                c.exec_driver_sql("insert into agent_sessions (id,scope_id,agent_name,agent_backend,agent_variant,session_anchor,workdir,native_session_id,status,visibility,pinned,agent_status,metadata_json,created_at,updated_at,last_active_at) values (?,?,'vibey','vibey','vibey',?,?,?,'active','foreground',0,'idle','{}',?,?,?)", (sid, scope, sid, str(base), sid, stamp, stamp, stamp))

    def versions(sid):
        with engine.connect() as c:
            return [json.loads(v or '{}').get(ar.CAPSULE_KEY, {}).get('version') for v, in c.exec_driver_sql(
                "select metadata_json from agent_events where session_id=? and event_type='context_compaction' order by context_seq", (sid,))]

    def versioned(message):
        return dict(version=1, message=message_to_dict(message))

    async def seed(sid):
        store = tr.SQLiteTranscriptStore(engine)
        total = (size-4)//4
        pins = []
        prior = None
        seq = 0
        batch, events = [], []
        def add(kind, payload, body=None):
            nonlocal seq
            seq += 1
            rid = f'{sid}_{seq}'
            is_event = kind in ('tool_result', 'agent_state')
            raw = json.dumps(payload if is_event else {'model': payload}, separators=(',', ':'))
            if is_event:
                events.append((rid, sid, kind, seq, raw, stamp, stamp))
            else:
                batch.append((rid, scope, sid, 'user' if kind == 'user' else 'agent', kind, seq, body, raw, stamp, stamp))
        def flush():
            with engine.begin() as c:
                if batch:
                    c.exec_driver_sql("insert into messages(id,scope_id,session_id,platform,author,type,context_seq,content_text,content_json,metadata_json,created_at,updated_at) values(?,?,?,'avibe',?,?,?,?,?,'{}',?,?)", batch)
                if events:
                    c.exec_driver_sql("insert into agent_events(id,session_id,platform,event_type,visibility,context_seq,content_json,metadata_json,created_at,updated_at) values(?,?,'avibe',?,'context',?,?,'{}',?,?)", events)
            batch.clear()
            events.clear()
        add('agent_state', dict(version=1, state={}))
        nbytes = 0
        for i in range(total):
            word = f'Plot {i}: ' + ('Record the tree height at noon. '*7)
            if i in (0, total//3, 2*total//3):
                pins.append(seq+1)
            add('user', versioned(user(word)), word)
            call = ToolCallBlock(f'c{i}', 'read', {'path': f'plot-{i}.txt'})
            msg = assistant('', calls=[call])
            if i%3 == 0:
                key = f'ws_{i}'
                block = HostedToolBlock(key, 'web_search', HostedAction('search', queries=(f'plot {i}',)), HostedRecord('completed'),
                    HostedNative('src_abcdefgh', ({'type':'server_tool_use','id':key,'name':'web_search','input':{'query':f'plot {i}'}},
                                                 {'type':'web_search_tool_result','tool_use_id':key,'content':[]})))
                msg = replace(msg, content=(block, call), hosted_summary=HostedSummary())
            add('assistant', versioned(msg))
            body = (f'Field {i} birch at the jetty. '*360)[:4096+(i%4)*1024]
            nbytes += len(body)
            add('tool_result', versioned(ToolResultMessage(call.id, 'read', (text(body),))))
            add('result', versioned(assistant(f'Answer {i}')), f'Answer {i}')
            if i in (total//3-1, 2*total//3-1, total-4):
                flush()
                mind = '## Objective\nKeep the measurements by the jetty.'
                cp = dict(version=1, mode='normal', reason='threshold', summary='<context-checkpoint>\n'+mind+'\n</context-checkpoint>',
                          checkpoint=mind, state=[], first_kept_seq=seq-3, summarized_to_seq=seq-4, previous_compaction_id=prior,
                          kept_inputs=list(pins), files_read=['field.txt'], files_modified=[], files_modified_omitted=False,
                          files_read_omitted=False, skills_omitted=False, skills=[], memo=[], tokens_before=22000,
                          tokens_after_estimate=3000, threshold=21000, summarizer=dict(origin=dict(provider='anthropic', api='anthropic',
                          model='claude-opus-5-5'), prompt_version='checkpoint-v2', rounds=0))
                row = await store.append_payload(sid, 'compaction', cp)
                seq += 1
                assert row.context_seq == seq
                prior = row.row_id
                await store.load_for_run(sid)
            elif len(batch) >= 750:
                flush()
        flush()
        assert seq == size and versions(sid) == [1,1,1]
        report(stage='seed', sid=sid, rows=seq, results=total, result_bytes=nbytes, hosted=(total+2)//3, checkpoints=3)

    async def fourth(sid):
        # A genuinely new certificate, with an extra evidence ref not needed by old.
        store = tr.SQLiteTranscriptStore(engine)
        def message(q):
            with engine.begin() as c:
                return messages_service.append(c, session_id=sid, scope_id=scope, platform='avibe', author='user', message_type='user', text=q)['id']
        with engine.connect() as c:
            prior, raw = c.exec_driver_sql("select id, content_json from agent_events where session_id=? and event_type='context_compaction' order by context_seq desc limit 1",(sid,)).one()
        pin = await store.consume_input(sid, message('Rollback pin'), user('Rollback pin'))
        failed = await store.append_response(sid, replace(assistant('',stop_reason='refusal'), refusal_omitted=(pin.row_id,)),final=False)
        floor = await store.consume_input(sid, message('Retain this question'), user('Retain this question'))
        await store.append_response(sid, assistant('Retained answer'),final=True)
        cp = dict(json.loads(raw),first_kept_seq=floor.context_seq,summarized_to_seq=floor.context_seq-1,
                  previous_compaction_id=prior,kept_inputs=[pin.context_seq])
        checkpoint = await store.append_payload(sid, 'compaction', cp)
        await store.load_for_run(sid)
        with engine.connect() as c:
            meta = json.loads(c.exec_driver_sql('select metadata_json from agent_events where id=?',(checkpoint.row_id,)).scalar_one())
        cert = meta[ar.CAPSULE_KEY]
        assert meta['vibey_refusal_digest']==cert['digest'] and cert['version']==1
        assert ['response',sid,failed.context_seq,failed.row_id] in cert['base_refs'] and failed.context_seq<floor.context_seq

    async def measure():
        from core.agent_core.ai.preview import preview_wire_request
        rollback = action in ('back','again','own')
        wires = {}
        loop = asyncio.get_running_loop()
        main = threading.get_ident()
        active = {}
        class Observed(tr.SQLiteTranscriptStore):
            def _load_runtime(self, sid):
                if sid == witness:
                    return super()._load_runtime(sid)
                assert threading.get_ident() != main
                data = active[sid]
                data['read'] = clock()
                # Ask the witness from this reader, not after all six Sessions have answered.
                loop.call_soon_threadsafe(wake.set)
                runtime, pubs = super()._load_runtime(sid)
                data.update(loaded=clock(), published=len(pubs), retained=len(runtime.entries))
                return runtime, pubs
        store = Observed(engine)
        for sid in sessions:
            assert versions(sid) == [1]*(4 if rollback else 3)
            if action == 'own':
                with engine.begin() as c:
                    c.exec_driver_sql("update agent_events set metadata_json='{}' where id=(select id from agent_events where session_id=? and event_type='context_compaction' order by context_seq desc limit 1)",(sid,))
        for n in ([4 if action=='again' else 3] if rollback else [1,2]):
            wake = asyncio.Event()
            active.clear()
            ready = []
            for sid in [*sessions, witness]:
                q = f'Current question {sid} {n}'
                with engine.begin() as c:
                    mid = messages_service.append(c, session_id=sid, scope_id=scope, platform='avibe', author='user', message_type='user', text=q)['id']
                ready.append((sid, q, mid))
                active[sid] = {}
            async def ask(sid, q, mid):
                data = active[sid]
                async def reply(req, cancel):
                    data['send'] = clock()
                    yield Done(assistant('ok'))
                provider = ScriptedProvider([reply])
                agent = Agent(session_id=sid, models=FakeModelRouter(provider), tools=(), hooks=(), store=store, jobs=FakeJobHost(), cwd=str(base))
                if sid == witness:
                    await asyncio.wait_for(wake.wait(), 120)
                data['start'] = clock()
                out = [event async for event in agent.run(input_row(mid,q), turn_id=f'run_{sid}_{n}')]
                data['end'] = clock()
                assert out[-1].reason == 'completed' and len(provider.requests)==1, (sid, out[-1].reason, len(provider.requests))
                body = repr(provider.requests[0].messages)
                assert q in body
                if sid != witness:
                    if rollback:
                        assert 'Retained answer' in body
                        assert ('Rollback pin' in body) == (action!='again')
                        assert ('provider refused to answer it' in body) == (action=='again')
                        wires[sid]=provider.requests[0]
                    else:
                        assert 'Answer '+str((size-4)//4-1) in body
            start = clock()
            errors = await asyncio.gather(*(ask(*spec) for spec in reversed(ready)), return_exceptions=True)
            metrics = {sid:{k:round((v-start)*1000,2) if k not in ('retained','published') else v for k,v in d.items()} for sid,d in active.items()}
            w = active[witness].get('start', 0)
            overlaps = sum(d.get('read', float('inf')) <= w < d.get('loaded', 0) for d in active.values())
            report(stage=action, size=size, sessions=count, turn=n, relative_ms=metrics, witness_overlaps=overlaps,
                   maxrss=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, errors=[type(e).__name__ for e in errors if e])
            for error in errors:
                if error:
                    raise error
            for sid in sessions:
                assert active[sid]['published'] == int((n==1 and action=='new') or action=='own') and versions(sid)[-1]==ar.CAPSULE_VERSION
            if size>136 and n==1 and action=='new':
                assert overlaps
        if action=='new':
            for sid in sessions:
                await fourth(sid)
        if action in ('back','own'):
            digests={}
            for sid, request in wires.items():
                wire=(await preview_wire_request(request)).body
                assert wire and b'Rollback pin' in wire
                digests[sid]=[len(wire),hashlib.sha256(wire).hexdigest()]
                with engine.connect() as c:
                    meta=json.loads(c.exec_driver_sql("select metadata_json from agent_events where session_id=? and event_type='context_compaction' order by context_seq desc limit 1",(sid,)).scalar_one())
                assert ('vibey_refusal_digest' in meta)==(action=='back')
                assert sum(ref[0]=='response' for ref in meta[ar.CAPSULE_KEY]['base_refs'])==(2 if action=='back' else 1)
            (Path.home()/f'{action}.json').write_text(json.dumps(digests))
    async def main():
        if action=='seed':
            for sid in sessions:
                await seed(sid)
        else:
            await measure()
    asyncio.run(main())
    engine.dispose()


if __name__ == '__main__':
    if sys.argv[1] == 'child':
        worker(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]))
    else:
        assert len(sys.argv)==4 or (len(sys.argv)==5 and sys.argv[4]=='--smoke')
        driver(*(Path(arg).resolve() for arg in sys.argv[1:4]), smoke=len(sys.argv)==5)
