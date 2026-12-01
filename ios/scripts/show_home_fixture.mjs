#!/usr/bin/env node
// One HTTPS listener owns the real UI and every synthetic API used by this test.
import { createServer } from 'node:https';
import { readFile, writeFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';

const { values } = parseArgs({ options: {
  cert: { type: 'string' }, key: { type: 'string' }, report: { type: 'string' }, cache: { type: 'string' },
} });
for (const key of ['cert', 'key', 'report', 'cache']) {
  if (!values[key]) throw new Error(`Missing --${key}`);
}
const ui = new URL('../../ui/', import.meta.url);
const require = createRequire(new URL('package.json', ui));
const { createServer: createViteServer } = await import(pathToFileURL(require.resolve('vite')).href);
let vite;
let origin;
const server = createServer({ cert: await readFile(values.cert), key: await readFile(values.key) }, (req, res) => {
  res.setHeader('Cache-Control', 'no-store');
  const send = (status, body, type = 'application/json') => {
    res.writeHead(status, { 'Content-Type': type });
    res.end(typeof body === 'string' ? body : JSON.stringify(body));
  };
  if (req.method !== 'GET') { send(405, { error: 'read only' }); return; }
  const path = (req.url ?? '').split('?')[0];
  const page = { session_id: 'home-fixture', visibility: 'private', title: 'Private Show fixture',
    active_url: `${origin}/show/home-fixture/`, public_url: `${origin}/show/home-fixture/`,
    share_id: null, url_available: true, offline: false };
  if (path.startsWith('/api/show-pages')) {
    if (!(req.headers.cookie ?? '').includes('fixture_session=synthetic')) {
      send(401, { error: 'test login required' }); return;
    }
    const body = path.endsWith('/access') ? { can_use: true, can_manage: false, can_publish_public: false }
      : path === '/api/show-pages' ? { pages: [page] } : page;
    send(200, body); return;
  }
  // Never proxy an API to a user's instance, including unknown API reads.
  if (path.startsWith('/api/')) { send(200, { ok: true, bots: [], sessions: [] }); return; }
  if (path === '/show/home-fixture/') {
    // This proves Safari routing/UI, not real SSO or production authorization.
    send(200, '<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Home fixture</title><link rel="manifest" href="/home.webmanifest"></head><body><h1>CURRENT PRIVATE SHOW home-fixture</h1><p>/show/home-fixture/</p></body></html>', 'text/html'); return;
  }
  if (path === '/home.webmanifest') {
    send(200, { name: 'Home fixture', start_url: '/show/home-fixture/', display: 'standalone' }, 'application/manifest+json'); return;
  }
  if (!vite) { send(503, { error: 'starting' }); return; }
  res.setHeader('Set-Cookie', 'fixture_session=synthetic; HttpOnly; Secure; SameSite=Lax; Path=/');
  vite.middlewares(req, res, () => send(404, { error: 'not found' }));
});
let closing;
function close() {
  return closing ??= (async () => {
    try { await vite?.close(); } finally {
      server.closeAllConnections();
      await new Promise(resolve => server.close(resolve));
    }
  })();
}
for (const signal of ['SIGINT', 'SIGTERM']) process.once(signal, () => {
  close().then(() => process.exit(0), error => { console.error(error); process.exit(1); });
});
try {
  await new Promise((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve); });
  origin = `https://127.0.0.1:${server.address().port}`;
  process.env.VIBE_UI_BACKEND = origin;
  vite = await createViteServer({ root: fileURLToPath(ui), configFile: fileURLToPath(new URL('vite.config.ts', ui)),
    envFile: false, cacheDir: values.cache, logLevel: 'silent', clearScreen: false,
    server: { middlewareMode: true, hmr: false, open: false, cors: false },
  });
  const report = { pid: process.pid, url: `${origin}/e2e/show-home-native/fixture.html` };
  await writeFile(values.report, JSON.stringify(report), { flag: 'wx', mode: 0o600 });
  console.log(JSON.stringify(report));
} catch (error) { await close(); throw error; }
