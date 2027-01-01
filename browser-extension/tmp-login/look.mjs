import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { chromium } from 'playwright';
const extension = process.argv[2], id = 'badbncpidahpfhacoplbflhiagoknoem', popupURL = `chrome-extension://${id}/popup.html`;
const short = (u) => { try { const x = new URL(u); return x.origin + x.pathname + (x.search ? '?' + [...x.searchParams.keys()].join('&') : ''); } catch { return u; } };
const context = await chromium.launchPersistentContext(mkdtempSync(join(tmpdir(), 'look-')), { channel: 'chromium', headless: false, locale: 'en-US', viewport: null,
  args: [`--disable-extensions-except=${extension}`, `--load-extension=${extension}`, '--password-store=basic', '--use-mock-keychain', '--disable-sync', '--disable-background-networking', '--no-proxy-server', '--window-size=1280,900'] });
const t0 = Date.now(); const say = (...x) => console.log(String(Date.now() - t0).padStart(6), ...x);
const worker = context.serviceWorkers()[0] ?? await context.waitForEvent('serviceworker');
const cdp = await context.browser().newBrowserCDPSession();
cdp.on('Target.targetCreated', ({ targetInfo: t }) => say('target+', t.type, t.subtype ?? '', t.targetId.slice(0, 6), 'opener', t.openerId?.slice(0, 6) ?? '-', short(t.url)));
cdp.on('Target.targetInfoChanged', ({ targetInfo: t }) => say('target~', t.type, t.targetId.slice(0, 6), short(t.url)));
cdp.on('Target.targetDestroyed', ({ targetId }) => say('target-', targetId.slice(0, 6)));
await cdp.send('Target.setDiscoverTargets', { discover: true });
context.on('page', (p) => { say('page', short(p.url())); p.on('framenavigated', (f) => { if (f === p.mainFrame()) say('navigated', short(f.url())); }); p.on('close', () => say('page closed')); });
context.on('request', (r) => { if (!r.isNavigationRequest()) return; let f; try { f = r.frame().page().url(); } catch (e) { f = 'NO FRAME ' + e.message.slice(0, 50); } say('request', short(r.url()), '| from', r.redirectedFrom() ? short(r.redirectedFrom().url()) : '-', '| page', short(f)); });
context.on('requestfailed', (r) => { if (r.isNavigationRequest()) say('failed', short(r.url()), r.failure()?.errorText); });
const opened = context.waitForEvent('page');
await worker.evaluate((url) => chrome.windows.create({ url, type: 'popup', width: 400, height: 660 }), popupURL);
const popup = await opened; await popup.waitForURL(popupURL);
say('--- press'); await popup.getByRole('button', { name: 'Sign in to Avibe', exact: true }).click();
await new Promise((r) => setTimeout(r, 8000));
say('--- pages', JSON.stringify(context.pages().map((p) => short(p.url()))));
const all = (await cdp.send('Target.getTargets', { filter: [{}] })).targetInfos; for (const t of all) say('has', t.type, t.subtype ?? '', t.targetId.slice(0, 6), 'attached', t.attached, short(t.url));
for (const p of context.pages()) if (p !== popup && p.url().startsWith('https://avibe.bot')) { const s = await context.newCDPSession(p); const { frameTree: f } = await s.send('Page.getFrameTree'); say('tree', f.frame.loaderId.slice(0, 6), short(f.frame.url), 'children', f.childFrames?.length ?? 0); const h = await s.send('Page.getNavigationHistory'); say('history', h.currentIndex, JSON.stringify(h.entries.map((e) => [short(e.userTypedURL), short(e.url), e.transitionType]))); }
await context.close();
