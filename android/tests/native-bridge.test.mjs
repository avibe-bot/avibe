import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';
import test from 'node:test';
import { runInNewContext } from 'node:vm';

const origin = 'https://instance.example';
const metadata = { contract: 1, platform: 'android', shellVersion: '0.1.0 (1)', capabilities: { app: 1 } };
const script = readFileSync(new URL('../app/src/main/assets/native-bridge.js', import.meta.url), 'utf8')
  .replace('__AVIBE_ORIGIN__', JSON.stringify(origin))
  .replace('__AVIBE_METADATA__', JSON.stringify(metadata));

function documentFor({ pageOrigin = origin, mainFrame = true, hasPort = true, logError = () => {} } = {}) {
  const messages = [];
  const events = new EventTarget();
  const window = {
    setTimeout,
    clearTimeout,
    addEventListener: events.addEventListener.bind(events),
    avibeNativePort: hasPort ? { postMessage: (data) => messages.push(JSON.parse(data)) } : undefined,
  };
  window.top = mainFrame ? window : {};
  runInNewContext(script, { window, location: { origin: pageOrigin }, console: { error: logError } });
  return { window, messages, events, send: (reply) => window.avibeNativePort.onmessage({ data: JSON.stringify(reply) }) };
}

test('bridge is absent outside the selected origin main frame and when transport is absent', () => {
  for (const options of [
    { pageOrigin: 'https://auth.avibe.bot' }, { pageOrigin: `${origin}:8443` },
    { mainFrame: false }, { hasPort: false },
  ]) assert.equal(documentFor(options).window.avibeNative, undefined);
});

test('the selected main frame sees only the implemented v1 capability before page code', async () => {
  const { window, messages, send } = documentFor();
  const native = window.avibeNative;
  assert.equal(native.contract, 1);
  assert.equal(native.platform, 'android');
  assert.deepEqual({ ...native.capabilities }, { app: 1 });
  assert.equal(Object.isFrozen(native.capabilities), true);
  const info = native.call('app.info');
  assert.deepEqual(messages[0], { id: '1', method: 'app.info', params: {} });
  send({ id: '1', ok: true, result: metadata });
  assert.deepEqual(JSON.parse(JSON.stringify(await info)), metadata);
});

test('simultaneous requests receive their own structured result or error', async () => {
  const { window, messages, send } = documentFor();
  const first = window.avibeNative.call('app.openExternal', { url: 'https://example.com/' });
  const second = window.avibeNative.call('files.read', { token: '未提供' });
  assert.equal(messages[1].params.token, '未提供');
  send({ id: '2', ok: false, error: { code: 'unsupported', message: 'Unavailable' } });
  send({ id: '1', ok: true, result: { opened: true } });
  await assert.rejects(second, { code: 'unsupported', message: 'Unavailable' });
  assert.equal((await first).opened, true);
});

test('document restore registers its own event proxy and unsubscription stops delivery', () => {
  const { window, messages, events, send } = documentFor();
  const foregrounds = [];
  const off = window.avibeNative.on('app.foreground', (payload) => foregrounds.push(payload));
  events.dispatchEvent(new Event('pageshow'));
  assert.deepEqual(messages, [{ subscribe: true }]);
  send({ event: 'app.foreground', payload: null });
  off();
  send({ event: 'app.foreground', payload: null });
  assert.deepEqual(foregrounds, [null]);
});

test('an event handler failure never logs values from the page and does not stop other handlers', () => {
  const logs = [];
  const { window, send } = documentFor({ logError: (...args) => logs.push(args) });
  const foregrounds = [];
  window.avibeNative.on('app.foreground', () => { throw new Error('fixture-private-value'); });
  window.avibeNative.on('app.foreground', (payload) => foregrounds.push(payload));
  send({ event: 'app.foreground', payload: null });
  assert.deepEqual(logs, [['An Avibe native event handler failed.']]);
  assert.deepEqual(foregrounds, [null]);
});
