"""Restart scenes for avibe-bot/avibe#6753, read at 61a3590e. Offline: no agent program, no model.

These assert what SHOULD happen: a test FAILS where the fault exists.

    uv run pytest -q tests/test_restart_scenes_a.py
    uv run pytest -q "tests/test_restart_scenes_a.py::test_projection"
"""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import pytest
from sqlalchemy import update
from config.v2_sessions import SessionsStore, SessionState
from modules.sessions_facade import SessionsFacade
from storage.sessions_service import SQLiteSessionsService
from storage import message_deliveries as d
from storage.models import agent_sessions, runtime_records
from core.session_turns import DeliveryRequest
from modules.agents.opencode.server import native_message_id_for_attempt,native_part_id_for_attempt
from tests.test_session_delivery_fsm import managers,_fsm_schema_template,_context
from tests.test_opencode_v2_recovery_f3_f6 import (_make_poll,_build_restore_harness,_FakeV1Server,_claim_start,_set_opencode_session)

SID='ses_fsm'; TID='t_probe'; NID='ses_abc'; GEN='ocg_live'

def state(engine):
    with engine.connect() as c:
        turn=d.get_turn(c,TID)
        return (turn['terminal_outcome'] or turn['state'],d.get_delivery(c,'q')['state'])

def store(engine):
    # Use the existing real fixture schema, without running any live migration.
    s=SessionsStore.__new__(SessionsStore)
    s.db_path=Path(engine.url.database)
    s.sessions_path=s.db_path.with_name('sessions.json')
    s.state=SessionState()
    s._service=SQLiteSessionsService(s.db_path)
    return SessionsFacade(s)

async def seed(managers,tmp_path,*,bad_id=False,seen=(),starting=False):
    first,m,db,db2,starts=managers
    with db.begin() as c:
        _set_opencode_session(c,SID)
        c.execute(update(agent_sessions).where(agent_sessions.c.id==SID).values(workdir=str(tmp_path)))
        _claim_start(c,first,SID,TID,'d','do it',workdir=str(tmp_path))
        t=d.get_turn(c,TID); aid=t['start_attempt_id']
        if not starting:
            assert d.bind_native_start(c,TID,expected_version=t['version'],runtime_key=SID,runtime_turn_id='rt1',native_turn_id='opencode:'+NID+':123')
            assert d.materialize_start_acceptance(c,turn_id=TID,evidence={'kind':'native_start'})
        d.insert_delivery(c,delivery_id='q',session_id=SID,priority='p3',state='queued',snapshot=d.message_snapshot(scope_id=None,session_id=SID,platform='avibe',author='user',source='human',text='next',content=None),dispatch_text='next')
    poll=_make_poll(opencode_session_id=NID,base_session_id=SID,working_path=str(tmp_path),generation_id=GEN,attempt_id=aid,logical_turn_id=TID)
    poll.seen_tool_calls=list(seen)
    sessions=store(db)
    sessions.sessions_store.add_active_poll(poll)
    if hasattr(first,'record_turn_resume_checkpoint'):
        from modules.agents.opencode.restart_resume import checkpoint
        cp=checkpoint(poll)
        if bad_id:
            cp.update(native_session_id='ses_old',native_turn_id='opencode:ses_old:'+GEN)
        assert await first.record_turn_resume_checkpoint(cp)
    return SimpleNamespace(m=m,db=db2,first=first,starts=starts,sessions=sessions,poll=poll,aid=aid)

def history(x):
    return [{'info':{'id':native_message_id_for_attempt(x.aid),'role':'user','time':{'created':1}},'parts':[{'type':'text','id':native_part_id_for_attempt(x.aid),'text':'do it'}]}]

def answer():
    return {'info':{'id':'msg_done','role':'assistant','finish':'stop','time':{'created':5,'completed':6}},'parts':[{'type':'text','id':'prt_done','text':'DONE'}]}

async def restore(x,mp,rows,status='idle',generation=GEN,release=False):
    s=_FakeV1Server(generation,rows,{'type':status})
    s.active_run_sessions.add(NID)
    h=_build_restore_harness({},s,mp,session_turns=x.m)
    h.agent.sessions=x.sessions
    x.m.controller.agent_service=h.agent.controller.agent_service
    gate=h.agent.controller._delivery_recovery_complete=asyncio.Event()
    n=await h.agent.restore_active_polls()
    x.s=s; x.h=h; x.gate=gate
    x.tasks=list(h.agent._active_requests.values())
    if n:
        assert x.m._active_identity('opencode',SID,TID)
    if release: gate.set()
    return n

async def recover(x):
    try:
        return await x.m.recover_durable_delivery_state(SID,service_restart=True)
    finally:
        x.gate.set()

async def drain(x):
    for t in x.tasks:
        if not t.done(): t.cancel()
    await asyncio.gather(*x.tasks,return_exceptions=True)

async def wait_for(predicate):
    async with asyncio.timeout(3):
        while not predicate(): await asyncio.sleep(.005)

async def test_projection(managers,tmp_path,monkeypatch):
    """An optional checkpoint must not block delivery. Test stale non-object
    shell input on a tool previously shown (existing coverage: only dict input)."""
    x=await seed(managers,tmp_path,seen=['c'])
    rows=history(x)+[{'info':{'role':'assistant','id':'msg_tool','time':{'created':2,'completed':3},'finish':'tool-calls'},'parts':[{'type':'tool','tool':'shell','id':'prt_shell','callID':'c','state':{'input':'echo ok','status':'completed','output':'ok'}}]},answer()]
    assert await restore(x,monkeypatch,rows)==1
    reads=0
    async def read(*args):
        nonlocal reads
        reads+=1
        return rows
    x.s.list_messages=read
    try:
        await recover(x)
        await wait_for(lambda:x.tasks[0].done() or reads>=15)
        print('reads=%d replies=%s closing=%s state=%s' % (reads,[x[0] for x in x.h.results_emitted],getattr(x.h.agent._steering_states.get(SID),'closing',None),state(x.db)))
        if not x.tasks[0].done():
            stopped=await x.m.cancel(SID,person_stop=True,wait_for_interrupt=True)
            baseline=reads
            await wait_for(lambda:reads>=baseline+3 or x.tasks[0].done())
            print('stop=%s extra_reads=%d poll_task_finished=%s'%(stopped['ok'],reads-baseline,x.tasks[0].done()))
        assert [z[0] for z in x.h.results_emitted]==['DONE']
    finally: await drain(x)

from tests.test_ui_session_stream import isolated_state

def test_planned_run(isolated_state,tmp_path,monkeypatch):
    """A complete native answer awaiting delivery on planned shutdown should
    settle its Run once. The equivalent Codex cut has coverage; OpenCode does not."""
    from tests.test_backend_failure_retry import _accepted_turn
    from core.controller import Controller
    from core.scheduled_tasks import TaskExecutionStore
    from core.session_turns import Turn
    from storage.background import attach_agent_run_delivery_in_connection
    from tests.test_harness_failure_visibility import _drain_service
    a=_accepted_turn(tmp_path,backend='opencode')
    m,sid,tid=a.manager,a.session_id,a.turn_id
    m.controller._session_id_from_context=Controller._session_id_from_context
    runs=TaskExecutionStore()
    m.controller.scheduled_task_service=_drain_service(tmp_path,m.controller,runs.sqlite_backend,runs)
    r=runs.enqueue_agent_run(message='work',session_id=sid,agent_name='worker',agent_backend='opencode')
    assert runs.claim(r.id)
    with a.engine.begin() as c:
        t=d.get_turn(c,tid)
        assert t['backend']=='opencode' and t['state']=='active'
        assert attach_agent_run_delivery_in_connection(c,r.id,session_id=sid,delivery_id=t['initial_delivery_id'])
    sessions=store(a.engine)
    poll=_make_poll(opencode_session_id=NID,base_session_id=sid,working_path=str(tmp_path),generation_id=GEN,attempt_id=t['start_attempt_id'],logical_turn_id=tid)
    sessions.sessions_store.add_active_poll(poll)
    s=_FakeV1Server(GEN,history(SimpleNamespace(aid=t['start_attempt_id']))+[answer()],{'type':'idle'})
    s.active_run_sessions.add(NID)
    async def run():
        if hasattr(m,'record_turn_resume_checkpoint'):
            from modules.agents.opencode.restart_resume import checkpoint
            assert await m.record_turn_resume_checkpoint(checkpoint(poll,s.messages))
        task=asyncio.create_task(asyncio.Event().wait())
        m.in_flight[sid]=Turn(task=task,context=a.context(sid),logical_turn_id=tid)
        assert runs.get_run(r.id)['status']=='running'
        await m.release_for_service_shutdown()
        if not task.done(): task.cancel()
        await asyncio.gather(task,return_exceptions=True)
        m.in_flight.clear(); m._shutting_down=False
        h=_build_restore_harness({},s,monkeypatch,session_turns=m)
        h.agent.sessions=sessions
        m.controller.agent_service=h.agent.controller.agent_service
        restored=await h.agent.restore_active_polls()
        await m.recover_durable_delivery_state(service_restart=True)
        await asyncio.gather(*h.agent._active_requests.values())
        print('native=%s restored=%d replies=%d run=%s poll=%s' % (s.messages[-1]['parts'][0]['text'],restored,len(h.results_emitted),runs.get_run(r.id)['status'],bool(sessions.get_active_poll(NID))))
        assert runs.get_run(r.id)['status']=='succeeded'
    asyncio.run(run())

async def test_slow_cleanup(managers,tmp_path,monkeypatch):
    """A confirmed abort must not leave a live Turn with no poll after
    cleanup finishes after the *last* retry, not just the first check."""
    x=await seed(managers,tmp_path,bad_id=True)
    assert await restore(x,monkeypatch,history(x),'busy')==1
    s=x.s
    original=s.mark_run_inactive
    release=asyncio.Event()
    async def slow(sid):
        await release.wait()
        await original(sid)
    s.mark_run_inactive=slow
    try:
        await asyncio.wait_for(recover(x),timeout=12)
        release.set()
        if not hasattr(x.m,'record_turn_resume_checkpoint'):
            print('master: aborts=%s poll=%s'% (s.aborted,bool(x.sessions.get_active_poll(NID))))
            return
        await asyncio.wait_for(asyncio.gather(*x.tasks,return_exceptions=True),timeout=3)
        assert s.aborted==[NID] and not x.sessions.get_active_poll(NID)
        assert not x.h.agent._active_requests
        x.m=x.first
        assert await restore(x,monkeypatch,history(x),'idle')==0
        await recover(x)
        print('aborted=%d poll=%s after_reboot=%s' % (len(s.aborted),bool(x.sessions.get_active_poll(NID)),state(x.db)))
        assert state(x.db)[1]!='queued'
    finally:
        release.set()
        await drain(x)

async def test_late_answer_mismatch(managers,tmp_path,monkeypatch):
    """A checked, completed native response for this very attempt must
    survive stale auxiliary evidence. No existing test combines the two."""
    x=await seed(managers,tmp_path,bad_id=True)
    assert await restore(x,monkeypatch,history(x)+[answer()])==1
    try:
        await recover(x)
        await asyncio.wait_for(asyncio.gather(*x.tasks,return_exceptions=True),timeout=3)
        print('native=DONE replies=%s aborts=%d turn=%s' % ([e[0] for e in x.h.results_emitted],len(x.s.aborted),state(x.db)[0]))
        assert [z[0] for z in x.h.results_emitted]==['DONE']
    finally: await drain(x)

async def test_bad_record(managers,tmp_path,monkeypatch):
    """A single bad optional record must not wedge work through every boot.
    Earlier tests reject obsolete keys, not an unreadable effect in a list."""
    RECORD_TYPE='turn_resume_checkpoint'
    x=await seed(managers,tmp_path)
    from config.json_time import utc_now_iso
    with x.db.begin() as c:
        data=dict(version=1,backend='opencode',session_id=SID,turn_id=TID,native_session_id=NID,effects=[None])
        record=runtime_records.c.record_type==RECORD_TYPE
        c.execute(runtime_records.delete().where(record))
        c.execute(runtime_records.insert().values(id=f'runtime::{RECORD_TYPE}::{TID}',record_type=RECORD_TYPE,record_key=TID,session_anchor=SID,payload_json=json.dumps(data),created_at=utc_now_iso(),updated_at=utc_now_iso()))
    from core.controller import Controller
    async def idle(): pass
    errors=[]
    for reboot in [1,2]:
        assert await restore(x,monkeypatch,history(x)+[answer()])==1
        try:
            local=SimpleNamespace(_delivery_recovery_complete=x.gate,session_turns=x.m,
                                  _recover_vibey_agent_runtime_state=idle,_settle_archived_orphans=idle,
                                  scheduled_task_service=SimpleNamespace(recover_processing_requests=lambda:None),
                                  runtime_work_supervisor=SimpleNamespace(activate=idle),_log_startup_phase=lambda *_:None)
            await Controller._recover_runtime_owners(local)
        except Exception as e:
            errors.append(type(e).__name__+': '+str(e))
        finally:
            print('boot=%d gate=%s turn=%s errors=%s'%(reboot,x.gate.is_set(),state(x.db),errors[-1:]))
            await drain(x)
        x.m=x.first
    assert not errors


async def _record_start(m,sid,ctx,text,path,backend,**kw):
    """File sink substitutes for a model RPC over a lost connection."""
    with path.open('a') as f: print(json.dumps([kw['logical_turn_id'],text]),file=f)
    return m.schedule_native_start(ctx,backend=backend,runtime_key=sid,runtime_turn_id='r'+kw['logical_turn_id'])


async def test_deferred_stop(managers,tmp_path,monkeypatch):
    """Temporary loss of a backend binding is not proof of death. Unlike an
    ordinary Stop this one comes just before a deferred poll is reattached."""
    x=await seed(managers,tmp_path)
    rows=history(x)+[{'info':{'role':'assistant','id':'msg_tool','time':{'created':2}},'parts':[{'type':'tool','tool':'shell','id':'prt_shell','callID':'c','state':{'input':{'command':'append'},'status':'running'}}]}]
    s=_FakeV1Server(GEN,rows,{'type':'busy'})
    s.active_run_sessions.add(NID)
    # Native process simulator: real command, blocked until after Stop. An
    # abort to this fake would prevent the append. Never touches a real CLI.
    import subprocess
    target=tmp_path/'effects'
    child=subprocess.Popen(['/bin/sh','-c','if read ok; then echo finished >> "$1"; fi','sh',str(target)],stdin=subprocess.PIPE)
    async def abort(sid,workdir):
        s.aborted.append(sid)
        child.communicate(timeout=3)
        return True
    s.abort_session=abort
    try:
        await _deferred_stop_case(x,s,child,target,monkeypatch)
    finally:
        if child.poll() is None: child.communicate(timeout=3)

async def _deferred_stop_case(x,s,child,target,monkeypatch):
    h=_build_restore_harness({},s,monkeypatch,session_turns=x.m)
    h.agent.sessions=x.sessions
    x.m.controller.agent_service=h.agent.controller.agent_service
    # Server not yet reachable during the first attempt to bind the generation.
    ready=h.runtime.bind
    async def deferred(*args): raise TimeoutError('server not ready')
    h.runtime.bind=deferred
    assert await h.agent.restore_active_polls()==0
    assert NID in h.agent._polls_awaiting_restore
    await x.m.recover_durable_delivery_state(SID,service_restart=True)
    assert state(x.db)==('active','queued')
    h.runtime.bind=ready
    stopped=await x.m.cancel(SID,person_stop=True,wait_for_interrupt=True)
    await h.agent.restore_active_polls()
    if child.poll() is None: child.communicate(input=b'go\n',timeout=3)
    print('stop=%s aborts=%d wrote_after_stop=%s poll=%s state=%s'%(stopped['ok'],len(s.aborted),target.exists(),bool(x.sessions.get_active_poll(NID)),state(x.db)))
    assert not (target.exists() and stopped['ok'])

async def test_lost_generation(managers,tmp_path,monkeypatch):
    """History remains readable with a completed response, but the process
    changed. Existing dead-process coverage assumes there was nothing to read."""
    x=await seed(managers,tmp_path)
    n=await restore(x,monkeypatch,history(x)+[answer()],generation='ocg_new')
    await recover(x)
    try:
        await asyncio.wait_for(asyncio.gather(*x.tasks,return_exceptions=True),timeout=3)
        native=(await x.s.list_messages(NID,str(tmp_path)))[-1]['parts'][0]['text']
        print('history=%s restored=%d replies=%d state=%s'%(native,n,len(x.h.results_emitted),state(x.db)))
        assert state(x.db)[0]!='failed'
    finally: await drain(x)


