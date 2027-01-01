// What a clean Ubuntu with Chrome for Testing and playwright-core does at its first start. Nothing of any kit, no site is opened.
import { chromium } from '/w/playwright/index.mjs';
import { createServer } from 'node:http';
import { mkdtempSync } from 'node:fs';
const ext = '/w/extension', more = process.argv.slice(2);
const site = createServer((q, r) => { r.setHeader('Content-Type', 'text/html'); r.end('<title>page</title><h1>page</h1>'); }); await new Promise((ok) => site.listen(18781, '127.0.0.1', ok));
const say = (...x) => console.log('[first]', ...x);
const c = await chromium.launchPersistentContext(mkdtempSync('/tmp/p-'), { executablePath: '/w/chromium/chrome-linux64/chrome', headless: false, locale: 'en-US', chromiumSandbox: true, viewport: null, acceptDownloads: false,
  args: [`--disable-extensions-except=${ext}`, `--load-extension=${ext}`, '--password-store=basic', '--use-mock-keychain', '--disable-sync', '--disable-breakpad', '--disable-crash-reporter', '--disable-background-networking', '--no-proxy-server',
    '--window-size=1280,900', '--disable-features=MediaRouter,AutofillServerCommunication', '--host-resolver-rules=MAP cws-page.test 127.0.0.1, MAP * ~NOTFOUND, EXCLUDE 127.0.0.1', ...more] });
c.setDefaultTimeout(5000);
say('started', c.browser()?.version(), 'args', JSON.stringify(more));
const w = c.serviceWorkers()[0] ?? await c.waitForEvent('serviceworker', { timeout: 20000 }); const id = new URL(w.url()).hostname; say('extension', id);
const cdp = await c.browser().newBrowserCDPSession();
const p = c.pages()[0] ?? await c.newPage(); await p.goto('http://cws-page.test:18781/invoice'); await p.bringToFront();
const pool = (await cdp.send('Target.getTargets', { filter: [{ type: 'tab', exclude: false }, { exclude: true }] })).targetInfos.filter((t) => t.url === p.url()); say('tab targets', pool.length);
try { await cdp.send('Extensions.triggerAction', { id, targetId: pool[0].targetId }); say('triggerAction OK'); } catch (e) { say('triggerAction FAILED:', e.message.split('\n')[0]); }
await new Promise((r) => setTimeout(r, 1500)); say('pages', JSON.stringify(c.pages().map((x) => x.url())));
say('granted', JSON.stringify(await w.evaluate(async () => { const [t] = await chrome.tabs.query({ active: true, lastFocusedWindow: true }); try { const r = await chrome.scripting.executeScript({ target: { tabId: t.id }, func: () => document.title }); return r[0].result; } catch (e) { return String(e); } }).catch((e) => String(e).split('\n')[0])));
const opened = c.waitForEvent('page'); await w.evaluate((url) => chrome.windows.create({ url, type: 'popup', width: 400, height: 660 }), `chrome-extension://${id}/popup.html`); const q = await opened; await q.waitForURL(/popup\.html$/); say('window text', JSON.stringify(await q.locator('body').innerText()));
await c.close(); site.close(); say('closed');
