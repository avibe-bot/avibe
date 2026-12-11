"""Scratch-only diagnostic. Provider speaks Responses only, never the gateway protocol."""
import asyncio, hashlib, json, os, shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from aiohttp import web, WSMsgType, StreamReader
import pytest
from config.paths import get_state_dir
from tests.test_native_responses_gateway import claim, accept, settle, launch
from tests.test_vibey_agent import engine
from tests.test_model_hub_l3 import _source
from tests.test_model_hub_vibey_consumer import _vibey_service
from tests.agent_core.ai.test_provider_adapters import _request, _events
from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
from core.agent_core.ai.provider import Done, ProviderError, ThreadObservation
from core.agent_core.messages import TextBlock, UserMessage
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from modules.agents.vibey.models import selection_from_hop
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
from vibe.model_hub_runtime.installer import EngineRuntimeManager
from vibe.model_hub_runtime.state import EngineStateStore
from vibe.model_hub_runtime.supervisor import EngineSupervisor
from vibe.model_hub_runtime import native_responses_wire as wire
from vibe.model_hub_runtime.client import EngineClient

OUT=Path('/scratch/logs'); ASSETS=Path('/scratch/assets'); SRC='src_native001'; MODEL='shared-model'; URL='http://127.0.0.1:38144/v1'
KEY='synthetic-only-fixture-key'
MAN={'2':'14fcc8588b0b1e8575b2320a6beb5c3bb92e3a262b3fa09c056817b56266b16d','3':'5548a38cfe1eeafe2b8e29c1383c2f3cb6f2915f83e2694343391312e7eb6a86'}
ELF={'2':'e8251b9e3005a24612a4f60893a2d0b3f4d1d4baa66a7437ce4300f43f48db33','3':'a3431fe1c62200dc77ab34a9f3958b6a390fbb2f1ee17995821690794ad9dd57'}
sha=lambda b:hashlib.sha256(b).hexdigest()

def events(n):
    rid=f'resp_{n}'; mid=f'msg_{n}'; item=dict(id=mid,type='message',role='assistant',content=[],status='in_progress'); response=dict(id=rid,status='in_progress',output=[])
    return [dict(type='response.created',response=response),dict(type='response.output_item.added',output_index=0,item=item),dict(type='response.output_text.delta',output_index=0,content_index=0,item_id=mid,delta='violet'),dict(type='response.completed',response={**response,'status':'completed','output':[{**item,'status':'completed','content':[dict(type='output_text',text='violet',annotations=[])]}],'usage':dict(input_tokens=4,output_tokens=1)})]

@pytest.mark.asyncio
@pytest.mark.parametrize('case',['off2','off3','on','refusal','uncertain','oauth'])
async def test_real(engine,tmp_path,monkeypatch,case):
    assert os.geteuid()!=0 and [p.name for p in Path('/sys/class/net').iterdir()]==['lo']
    tag='2' if case=='off2' else '3'; enabled=not case.startswith('off'); sid='ses_fixture'; port=38144
    record={'case':case,'provider':[],'upgrades':[],'dials':[],'engine_tx':[],'engine_rx':[],'ordinary':[],'turns':[]}
    def flush(): (OUT/f'{case}.json').write_text(json.dumps(record,indent=2))
    def captured(req,raw,kind):
        assert req.headers['Authorization']=='Bearer '+KEY
        n=len(record['provider'])+1; name=f'{case}-{n}-{kind}.bin'; (OUT/name).write_bytes(raw)
        body=json.loads(raw); record['provider'].append(dict(kind=kind,path=req.raw_path,method=req.method,length=len(raw),sha256=sha(raw),file=name,account='fixture-key-A',model=body.get('model'),parent=body.get('previous_response_id'),input=body['input'])); flush(); return n
    async def peer(req):
        if req.method=='POST':
            n=captured(req,await req.read(),'http'); return web.Response(content_type='text/event-stream',body=b''.join(b'event: '+e['type'].encode()+b'\ndata: '+json.dumps(e,separators=(',',':')).encode()+b'\n\n' for e in events(n)))
        ws=web.WebSocketResponse(compress=False); await ws.prepare(req); record['upgrades'].append(req.raw_path); flush()
        async for m in ws:
            assert m.type==WSMsgType.TEXT; n=captured(req,m.data.encode(),'ws')
            if case=='uncertain' and n==2: req.transport.abort(); break
            for e in events(n): await ws.send_json(e)
        return ws
    app=web.Application(); app.router.add_route('*','/{tail:.*}',peer); runner=web.AppRunner(app); await runner.setup(); await web.TCPSite(runner,'127.0.0.1',port).start()
    g=None; sup=None; client=None
    try:
        marker=get_state_dir()/'enable-responses-continuation'; assert not marker.exists()
        if enabled: marker.parent.mkdir(parents=True,exist_ok=True); marker.touch()
        record['marker']=marker.exists()
        mpath=(Path('patches/model-hub-engine-candidates')/f'model-hub-engine-v8.1.20-{tag}'/'model-hub-engine-manifest.json').resolve()
        assert sha(mpath.read_bytes())==MAN[tag]; mgr=EngineRuntimeManager(runtime_dir=tmp_path/'runtime',offline=True); mgr.spec=replace(mgr.spec,manifest_resource=str(mpath)); assert mgr.lifecycle_enabled
        am=mgr._manifest_archive_for_platform(mgr.bundled_manifest()); cached=mgr.runtime_dir/'downloads'/mgr._archive_cache_name(am); cached.parent.mkdir(parents=True); shutil.copyfile(ASSETS/f'{tag}.tgz',cached); assert sha(cached.read_bytes())==am.sha256
        store=EngineStateStore(tmp_path/'engine-state'); source=_source(SRC,'fixture'); source.base_url=URL
        if case=='oauth':
            source.kind='subscription'; source.vendor='codex'; source.base_url=None; source.billing='monthly'; source.credential_ref=store.bind_oauth_credential(SRC,'codex','codex-fixture.json')
        else: source.credential_ref=store.store_api_key(KEY,vendor='openai',protocol='openai_responses',base_url=URL)
        svc=_vibey_service(tmp_path,[source]); sup=EngineSupervisor(installer=mgr,state_store=store); assert sup.native_responses_opted_in is enabled
        adapter=CLIProxyEngineAdapter(supervisor=sup); svc.adapter=adapter
        # Fix *inputs* only: CPA derives prompt_cache_key from the per-launch gateway token.
        # Both OFF trials use the same deterministic synthetic token and prefix, not filtered output.
        if not enabled:
            orig=store.prepare_instance
            def prepare(install_id):
                d,s=orig(install_id); return d,replace(s,gateway_token='controlled-off-loopback-token')
            monkeypatch.setattr(store,'prepare_instance',prepare)
        feed=StreamReader.feed_data
        def capture_feed(reader,data,*a,**kw):
            if b'data:' in data or b'event:' in data:
                with (OUT/f'{case}-sse-fragments.bin').open('ab') as f: f.write(data+b'\n')
            return feed(reader,data,*a,**kw)
        monkeypatch.setattr(StreamReader,'feed_data',capture_feed)
        await svc._ensure_engine_synced()
        if not enabled:
            rec=store.get_source(SRC); sf=next(p for p in (tmp_path/'engine-state').rglob('*.json') if rec.prefix.encode() in p.read_bytes() and SRC.encode() in p.read_bytes()); sf.write_bytes(sf.read_bytes().replace(rec.prefix.encode(),b'avibe-0123456789abcdef01234567')); assert store.get_source(SRC).prefix=='avibe-0123456789abcdef01234567'
        await adapter.ensure_installed(); await asyncio.to_thread(sup.ensure_running)
        gen=sup._generation; proc=sup._process; record['binary']={'pid':proc.pid,'sha':sha(Path(f'/proc/{proc.pid}/exe').read_bytes()),'manifest':gen.manifest_sha256,'version':gen.runtime_version,'uid':Path(f'/proc/{proc.pid}/status').read_text().split('Uid:')[1].splitlines()[0].strip()}; assert record['binary']['sha']==ELF[tag] and gen.manifest_sha256==MAN[tag]; flush()
        def traced_socket(sock):
            class Tap:
                def __getattr__(self,k): return getattr(sock,k)
                async def send(self,raw,*a,**kw):
                    value=json.loads(raw); record['engine_tx'].append({'type':value.get('type'),'model':value.get('model'),'previous':value.get('previous_response_id')}); flush(); return await sock.send(raw,*a,**kw)
                async def recv(self,*a,**kw):
                    raw=await sock.recv(*a,**kw); v=json.loads(raw); record['engine_rx'].append({k:v[k] for k in ('type','disposition','capability','response_id','auth_index','generation','frame_bytes','model') if k in v}); flush(); return raw
            return Tap()
        od=wire.dial
        async def dial(route):
            record['dials'].append(dict(source=route.source,model=route.routed_model)); flush(); return traced_socket(await od(route))
        monkeypatch.setattr(wire,'dial',dial)
        oi=EngineClient.invoke
        async def invoke(self,*a,**kw):
            record['ordinary'].append({'source':a[0].source_id,'prefix':a[0].prefix,'model':a[1],'canonical_input':a[2]['input']}); flush(); return await oi(self,*a,**kw)
        monkeypatch.setattr(EngineClient,'invoke',invoke)
        from core.agent_core.ai import openai_responses as response_adapter
        canonical=response_adapter.wire_request
        def capture_request(*a,**kw):
            v=canonical(*a,**kw); record['turns'][-1]['canonical_input']=json.loads(json.dumps(v.body['input'])); return v
        monkeypatch.setattr(response_adapter,'wire_request',capture_request)
        g=ModelHubTurnGateway(svc); router=ModelHubRuntimeRouter(service=svc,turn_gateway=g); hub=SimpleNamespace(controller=SimpleNamespace(model_hub_runtime=router)); client=OpenAIResponsesAdapter(gateway=True); history=()
        for i in range(1 if case=='oauth' else 2):
            tid=f'turn_fixture{i}'; hop=await launch(hub,claim(engine,sid,tid)); accept(engine,tid); ep=selection_from_hop(hop).endpoint
            row={'grant':bool(hop.get('native_responses_grant')),'source':ep.source_id,'model':ep.model_id,'prefix':store.get_source(SRC).prefix}; record['turns'].append(row); flush()
            if case=='oauth':
                assert ep.source_id==SRC and not row['grant'] and sup.native_route(SRC,MODEL) is None and not record['dials'] and not record['provider']; break
            if i and case=='refusal':
                from storage.agent_transcript import SQLiteTranscriptStore
                await SQLiteTranscriptStore(engine).append_payload(sid,'context_edit',{'version':1},turn_id=tid)
            history+= (UserMessage((TextBlock('remember violet' if i==0 else 'which marker?'),)),); obs=ThreadObservation(sid)
            req=replace(_request('openai_responses'),endpoint=ep,messages=history,thread_observation=obs); result=(await asyncio.wait_for(_events(client,req),30))[-1]; row.update(attempts=obs.attempts,result=type(result).__name__); flush()
            if case=='uncertain' and i:
                assert isinstance(result,ProviderError) and not result.retryable and not result.continuable; break
            assert isinstance(result,Done),result; history+=(result.message,); await settle(engine,router,tid)
        ps=record['provider']; kinds=[p['kind'] for p in ps]; assert all(p['model']==MODEL and p['path']=='/v1/responses' for p in ps)
        if case=='oauth': return
        assert all(t['source']==SRC and t['grant']==enabled for t in record['turns'])
        if not enabled:
            assert kinds==['http','http'] and not record['dials'] and not record['upgrades'] and not record['engine_tx'] and len(record['ordinary'])==2
            assert [a['mode'] for t in record['turns'] for a in t['attempts']]==['direct_full']*2
        else:
            assert len(record['dials'])==len(record['upgrades'])==1
            if case=='refusal': assert kinds==['ws','http'] and len(record['engine_tx'])==1 and [a['mode'] for a in record['turns'][1]['attempts']]==['continue','direct_full'] and len(record['ordinary'])==1
            else: assert kinds==['ws','ws'] and len(record['engine_tx'])==2 and ps[1]['parent']=='resp_1' and not record['ordinary']
            commits=[r for r in record['engine_rx'] if r['type']=='native.committed']; assert len(commits)==(2 if case=='on' else 1)
            for r,p in zip(commits,ps): assert r['frame_bytes']==p['length']
        if not enabled or case=='refusal':
            assert ps[1]['input']==record['turns'][1]['canonical_input']
            assert [x['content'][0]['text'] for x in ps[1]['input']]==['remember violet','violet','which marker?'] and ps[1]['parent'] is None
        if case=='off3':
            for n in (1,2):
                a=(OUT/f'off2-{n}-http.bin').read_bytes(); b=(OUT/f'off3-{n}-http.bin').read_bytes(); assert a==b,(sha(a),sha(b))
    finally:
        flush()
        if client: await client.aclose()
        if g: await g.close()
        if sup:
            for f in (tmp_path/'engine-state').rglob('main.log'):
                lines=[s for s in f.read_text(errors='replace').splitlines() if any(k in s.lower() for k in ('error','warn','disconnect','upstream','websocket'))]; (OUT/f'{case}-engine.log').write_text('\n'.join(lines[-60:]))
            await asyncio.to_thread(sup.stop)
        await runner.cleanup()
