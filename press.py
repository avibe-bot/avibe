"""press.py NAME offer VERSION | NAME refused : one desktop browser on the real page. Presses "check", then (offer) "update", and writes down what the panel says until the version has changed."""
import json,sys,time,urllib.request
from pathlib import Path
from playwright.sync_api import sync_playwright
name,want=sys.argv[1:3]; target=(sys.argv+[None]*2)[3]; B='http://127.0.0.1:5123'; O=Path('shots'); O.mkdir(exist_ok=True); T0=time.monotonic(); rows=[]
def at(): return round(time.monotonic()-T0,1)
def runs():
    try: return json.load(urllib.request.urlopen(B+'/api/version',timeout=4))['current']
    except Exception as e: return type(e).__name__
def look(p):
    try: return p.evaluate("""()=>{const p=document.querySelector('[data-update-panel]');return [p?p.getAttribute('data-update-status'):null,p?p.innerText.replace(/\\s+/g,' ').slice(0,300):null]}""")
    except Exception as e: return ['page is away',type(e).__name__]
def say(*a): print(*a,flush=True)
with sync_playwright() as pw:
    p=pw.chromium.launch().new_context(viewport={'width':1280,'height':820},locale='zh-CN').new_page(); was=runs(); say('runs',was)
    def panel():
        p.goto(B+'/'); b=p.locator('button').filter(has_text=runs()).first; b.wait_for(timeout=60000); b.click(); p.locator('[data-update-panel]').wait_for(timeout=30000)
    try:
        panel(); p.screenshot(path=O/f'{name}-1.png'); say('before',look(p)); p.locator('[data-update-panel]').get_by_role('button',name='检查更新').first.click()
        end=time.monotonic()+60; time.sleep(1.5)
        while time.monotonic()<end and look(p)[0] in ('checking',None): time.sleep(.3)
        time.sleep(1); s=look(p); p.screenshot(path=O/f'{name}-2-checked.png'); say('checked',s)
        u=p.locator('[data-update-panel]').get_by_role('button',name='更新',exact=True)
        if want=='refused': say('RIGHT: nothing to press' if s[0]!='available' and not u.count() else 'WRONG: it is offered'); sys.exit()
        if target.replace('rc','') not in (s[1] or '').replace('-rc.','').replace('rc',''): say('WRONG: the panel does not name',target); sys.exit()
        p.evaluate('window.__before=1'); T0=time.monotonic(); u.click(); last=None
        while time.monotonic()-T0<420:
            s=look(p)
            if s[0]!=last: last=s[0]; rows.append([at(),*s]); say(*rows[-1]); last=='page is away' or p.screenshot(path=O/f'{name}-3-{len(rows):02}-{last}.png')
            if runs() not in (was,'URLError','HTTPError','TimeoutError','ConnectionResetError','RemoteDisconnected') and time.monotonic()-T0>5: say('RUNS',runs(),'after',at(),'s'); break
            time.sleep(.2)
        fresh=False
        while not fresh and time.monotonic()-T0<150:
            try: fresh=p.evaluate("window.__before===undefined && !!document.querySelector('button')")
            except Exception: pass
            time.sleep(.3)
        say('the page came back by itself:',fresh,'after',at(),'s'); time.sleep(2); p.screenshot(path=O/f'{name}-4-after.png'); panel(); time.sleep(2); say('after',look(p)); p.screenshot(path=O/f'{name}-5-panel.png')
        say('RIGHT' if runs()==target and fresh else 'WRONG, it runs '+runs())
    except BaseException as e:
        if not isinstance(e,SystemExit): p.screenshot(path=O/f'{name}-9-failed.png'); say('FAILED',type(e).__name__,str(e)[:300],p.url,look(p))
