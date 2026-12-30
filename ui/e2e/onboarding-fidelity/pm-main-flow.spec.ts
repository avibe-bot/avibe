import { expect, test } from '../support/browserTest';
import { guardRetiredMemory, isRetiredMemoryPath, ORIGIN, serveProduct } from './support';
import { readFileSync } from 'node:fs';
const en=JSON.parse(readFileSync(new URL('../../src/i18n/en.json', import.meta.url),'utf8'));

for (const [width,chosen] of [[1200,"claude"],[390,"claude"],[1200,"codex"]] as const) {
 test(`normal setup model choice entry reload ${width} ${chosen}`, async ({page},info) => {
  await page.setViewportSize({width,height:844});
  const denied=await serveProduct(page);
  let completed=false;
  let defaultName='claude';
  const hops=[{source_id:'src_fixture',model_id:'gpt-5'},{source_id:'src_fixture',model_id:'gpt-4.1'}];
  type Write={setup_completed?:boolean,name?:string,model?:string,models?:Array<{id:string}>};
  const writes: Array<{path:string,body:Write|null}>=[];
  const errors:string[]=[]; page.on('pageerror', e=>errors.push(e.message));
  // Neither Agent's model is supplied yet, so each card asks for a model.
  const models:Record<string,string>={claude:'opus-5',codex:'o3'};
  const routed=(b:string)=>hops.filter(h=>h.model_id===models[b]);
  const agent=(backend:string)=>({id:`fixture-${backend}`,name:backend,backend,model:models[backend],enabled:true,archived:false,metadata:{builtin_default:true},source:'builtin',display_name:backend,description:'',system_prompt:null,reasoning_effort:null});
  const config=()=>({version:'v2',mode:'self_host',setup_completed:completed,setup_state:{needs_setup:!completed},capabilities:{model_hub:{enabled:true}},platforms:{primary:'slack',enabled:[]},runtime:{},agents:Object.fromEntries(['claude','codex','opencode'].map(b=>[b,{enabled:b!=='opencode',cli_path:b}])),agent:{default_cwd:'/fixture/work'},model_hub:{enabled:true,runtime_default_applied:true}});
  const source={id:'src_fixture',kind:'api_key',vendor:'openai',display_name:'Fixture source',protocol:'openai_chat',supply_channel:'hub',billing:'metered',state:{status:'active'},masked_credential:'fixture-only',models:hops.map(h=>({id:h.model_id,display_name:h.model_id==='gpt-5'?'GPT-5':undefined,origin:'discovered',reasoning_efforts:[],reasoning_efforts_source:null})),last_discovered_at:null};
  const supply=(b:string)=>({backend:b,cli_present:true,mode:'hub',menu_kind:'fixed',sources:{order:[source.id],eligibility:[{source_id:source.id,eligible:true}]},routes:{},builtin_models:[],catalog_models:[],menu:null,model_supply:[],named_agents:[{name:b,effective_model_id:agent(b).model,supply_status:routed(b).length?'ok':'unavailable'}],supply_status:routed(b).length?'ok':'unavailable'});
  const chain=(b:string,hs=routed(b))=>({contract_version:23,backend:b,model_id:agent(b).model,manual_override:null,route_origin:'automatic',current:hs[0]??null,chain:hs.map(h=>({...h,channel:'hub',health:'healthy',runnable:true,reason:null,retry_at:null})),supply_state:hs.length?'ok':'unavailable'});
  await page.addInitScript(()=>localStorage.setItem('i18nextLng','en'));
  await page.route(`${ORIGIN}/api/**`,async route=>{
   const req=route.request(),path=new URL(req.url()).pathname;
   const answer=(json:unknown)=>route.fulfill({json});
   const body:Write|null=req.method()==='GET'?null:req.postDataJSON() as Write;
   if(req.method()!=='GET') writes.push({path,body});
   if(path==='/api/config'){if(body?.setup_completed===true)completed=true;return answer(config());}
   if(path==='/api/session')return answer({remote:false,instance_kind:'personal'});
   if(path==='/api/version')return answer({current:'1.0.0',latest:'1.0.0',has_update:false,error:null});
   if(path==='/api/agents/default'){
    if(typeof body?.name==='string') defaultName=body.name;
    return answer({ok:true,default_agent_name:defaultName,agent:agent(defaultName)});
   }
   if(path==='/api/agents')return answer({ok:true,default_agent_name:defaultName,agents:[agent('claude'),agent('codex')]});
   if(/^\/api\/agents\/(claude|codex)$/.test(path)){
    const b=path.split('/').at(-1)!;
    if(req.method()==='PATCH'&&typeof body?.model==='string')models[b]=body.model;
    return answer({ok:true,agent:agent(b),default_agent_name:defaultName});
   }
   if(path==='/api/models/runtime/status')return answer({ok:true,runtime:{contract_version:23,enabled:true,host_platform:'linux',manifest:{name:'cliproxyapi',resolution:'resolved',version:'fixture',source_sha:'a'.repeat(40),assets:[]},status:{installed_version:'fixture',verified:true,health:'ok'}}});
   if(path==='/api/models/sources')return answer({ok:true,sources:[source]});
   if(path==='/api/models/agents')return answer({ok:true,agents:[supply('claude'),supply('codex')]});
   if(/\/api\/models\/agents\/(claude|codex)\/chains$/.test(path)){
    const b=path.split('/')[4];return answer({ok:true,chains:[chain(b)]});
   }
   if(/\/api\/models\/agents\/(claude|codex)\/models\/candidates$/.test(path))return answer({ok:true,candidates:{builtin:[],in_list:[],
    providers:source.models.map(m=>({id:m.id,display_name:m.display_name??null,reasoning_efforts:[],origin:'provider',suppliers:[{source_id:source.id,source_name:source.display_name,model_id:m.id}]}))}});
   if(/\/api\/models\/agents\/(claude|codex)\/models$/.test(path))return answer({ok:true,agent:supply(path.split('/')[4])});
   if(/\/api\/models\/agents\/(claude|codex)\/chain/.test(path))return answer({ok:true,chain:chain(path.split('/')[4])});
   if(/\/api\/backend\/[^/]+\/connection$/.test(path)){
    const b=path.split('/')[3],ready=!!routed(b).length;
    return answer({ok:true,backend:b,enabled:b!=='opencode',installed:true,supply_mode:'hub',auth:'api_key',application:'applied',ready,entry_eligible:ready});
   }
   if(path==='/api/projects')return answer({ok:true,projects:[]});
   if(path==='/api/topic-list')return answer({projects:[],root:{rows:[],total:0,next:null,unread:0},open:{},unread_projects:{}});
   if(path==='/api/scopes')return answer({ok:true,scopes:[]});
   if(path==='/api/inbox')return answer({sessions:[],next_cursor:null,unread_by_session:{},unread_total:0,unread_sessions:0});
   if(path==='/api/events')return route.fulfill({status:204});
   return route.fallback();
  });
  await page.goto('/setup');
  await page.getByRole('button',{name:'Get started',exact:true}).click();
  const primary=page.locator('.onboarding-primary-action');
  await expect(page.locator('[data-setup-screen="providers"]')).toBeVisible();
  try { await expect(primary).toBeEnabled(); } catch(e) { console.log('DIAGNOSTIC',JSON.stringify({errors,denied,writes,dom:await page.locator('.onboarding-shell').evaluate(e=>e.outerHTML)})); throw e;} await primary.click();
  const card=page.locator(`[data-setup-screen-root="assistants"] .onboarding-assistant[aria-label="${chosen==='claude'?'Claude Code':'Codex'}"]`);
  // The card's one action is the model; route order stays in Settings › Models.
  await card.getByRole('button',{name:en.onboarding.setup.configureRoute,exact:true}).click();
  const picker=page.getByRole('dialog');
  await picker.getByRole('radio',{name:/GPT-5/}).click();
  await page.screenshot({path:info.outputPath('picker.png'),fullPage:true});
  await picker.getByRole('button',{name:en.settings.models.gateway.picker.use,exact:true}).click();
  await expect.poll(()=>models[chosen]).toBe('gpt-5');
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expect(card.getByText('GPT-5')).toBeVisible();
  const other=chosen==='claude'?'codex':'claude';
  expect(writes.filter(w=>w.path===`/api/agents/${other}`||w.path.startsWith(`/api/models/agents/${other}/`))).toEqual([]);
  expect(writes.filter(w=>/\/chain/.test(w.path))).toEqual([]);
  await page.screenshot({path:info.outputPath('assistants.png'),fullPage:true});
  await page.getByRole('button',{name:'Enter workspace',exact:true}).click();
  await expect.poll(()=>completed).toBe(true);
  await expect(page).toHaveURL(`${ORIGIN}/`);
  await page.reload();await expect(page).toHaveURL(`${ORIGIN}/`);
  await expect(page.locator('.onboarding-shell')).toHaveCount(0);
  expect(errors).toEqual([]);
  expect(writes.filter(w=>w.path==='/api/config').at(-1)?.body?.setup_completed).toBe(true);
  expect(denied.filter(r=>/PUT|POST.*(?:auth|runtime)/.test(r))).toEqual([]);
  expect(denied.filter(r=>isRetiredMemoryPath(new URL(r.slice(r.indexOf(' ') + 1)).pathname))).toEqual([]);
 });
}

test('retired Memory API guard rejects root and nested requests without overmatching', async ({page}) => {
 // The guard alone, in front of an API that answers everything: what it does not
 // refuse must come back answered. Under serveProduct the general refusal of
 // unanswered API reads would hide an overmatch behind its own abort.
 const denied:string[]=[];
 await page.route('**/*',route=>{
  const url=new URL(route.request().url());
  if(url.origin!==ORIGIN)return route.abort();
  if(url.pathname.startsWith('/api/'))return route.fulfill({json:{ok:true}});
  return route.request().method()==='GET'?route.fallback():route.abort();
 });
 await guardRetiredMemory(page,denied);
 await page.goto('/e2e/onboarding-fidelity/fixture.html');
 const results=await page.evaluate(async()=>{
  const url=(path:string)=>`${location.origin}${path}`;
  const requests=[
   new Request(url('/api/memory?probe=root'),{method:'GET'}),
   new Request(url('/api/memory/status?probe=nested'),{method:'POST'}),
   new Request(url('/api/memory/items/1?probe=deep'),{method:'PUT'}),
   new Request(url('/api/memory-bank/status'),{method:'GET'}),
  ];
  return Promise.all(requests.map(async request=>{
   try {
    const response=await fetch(request);
    return {path:new URL(request.url).pathname,status:response.status};
   } catch {
    return {path:new URL(request.url).pathname,failed:true};
   }
  }));
 });
 expect(results.slice(0,3).every(result=>'failed' in result)).toBe(true);
 expect(results[3]).toEqual({path:'/api/memory-bank/status',status:200});
 // The three are sent together, so they reach the guard in any order.
 expect(denied.filter(r=>isRetiredMemoryPath(new URL(r.slice(r.indexOf(' ') + 1)).pathname)).sort()).toEqual([
  'GET http://127.0.0.1:5212/api/memory?probe=root',
  'POST http://127.0.0.1:5212/api/memory/status?probe=nested',
  'PUT http://127.0.0.1:5212/api/memory/items/1?probe=deep',
 ]);
});
