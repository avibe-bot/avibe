import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { runInNewContext } from 'node:vm';

const origin = 'https://appassets.androidplatform.net';
const script = readFileSync(new URL('../app/src/main/assets/mobile-bridge.js', import.meta.url), 'utf8')
  .replace('__AVIBE_MOBILE_ORIGIN__', JSON.stringify(origin));

function install({ pageOrigin = origin, pathname = '/mobile/mobile.html', mainFrame = true } = {}) {
  const sent = [];
  const port = { postMessage: (data) => sent.push(JSON.parse(data)) };
  const window = { setTimeout, clearTimeout, avibeMobilePort: port };
  window.top = mainFrame ? window : {};
  runInNewContext(script, { window, location: { origin: pageOrigin, pathname } });
  return { bridge: window.avibeMobile, sent, answer: (data) => port.onmessage({ data: JSON.stringify(data) }) };
}

test('only the bundled account main frame gets the account bridge', () => {
  for (const options of [{ pageOrigin: 'https://instance.example' }, { pathname: '/mobile/assets/app.js' }, { mainFrame: false }]) {
    assert.equal(install(options).bridge, undefined);
  }
  const { bridge } = install();
  assert.equal(bridge.platform, 'android');
  assert.equal(bridge.contract, 1);
});

test('account operations retain their own replies and reject oversized requests before dispatch', async () => {
  const { bridge, sent, answer } = install();
  const bootstrap = bridge.call('session.bootstrap');
  const selection = bridge.call('session.selectInstance', { id: 'owned' });
  await assert.rejects(bridge.call('auth.signInWithPassword', { password: 'x'.repeat(4096) }), { code: 'invalid_argument' });
  assert.equal(sent.length, 2);
  answer({ id: sent[1].id, ok: false, error: { code: 'instance_unavailable' } });
  answer({ id: sent[0].id, ok: true, result: { status: 'signedOut' } });
  await assert.rejects(selection, { code: 'instance_unavailable' });
  assert.deepEqual(JSON.parse(JSON.stringify(await bootstrap)), { status: 'signedOut' });
});

test('a browser reply survives the deadline for account network requests', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const { bridge, sent, answer } = install();
  const page = bridge.call('app.openPage', { page: 'privacyPolicy' });
  const terms = bridge.call('app.openPage', { page: 'termsOfUse' });
  const timedOut = assert.rejects(bridge.call('session.refresh'), { code: 'network' });
  t.mock.timers.tick(91_000);
  await timedOut;
  answer({ id: sent[0].id, ok: true, result: { completed: false } });
  answer({ id: sent[1].id, ok: true, result: { completed: false } });
  assert.equal((await page).completed, false);
  assert.equal((await terms).completed, false);
  assert.deepEqual(sent[1].params, { page: 'termsOfUse' });
});
