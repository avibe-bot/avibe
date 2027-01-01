import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';
import test from 'node:test';
import { runInNewContext } from 'node:vm';

const origin = 'https://instance.example';
const fixture = JSON.parse(readFileSync(new URL('../../tests/fixtures/native_bridge_v1.json', import.meta.url), 'utf8'));
const metadata = { ...fixture.appInfo.result, platform: 'android', shellVersion: '0.1.0 (1)' };
const script = readFileSync(new URL('../app/src/main/assets/native-bridge.js', import.meta.url), 'utf8')
  .replace('__AVIBE_ORIGIN__', JSON.stringify(origin))
  .replace('__AVIBE_METADATA__', JSON.stringify(metadata));

function documentFor({ pageOrigin = origin, mainFrame = true, hasPort = true, logError = () => {}, documentKey = null } = {}) {
  const messages = [];
  const events = new EventTarget();
  const window = {
    setTimeout,
    clearTimeout,
    addEventListener: events.addEventListener.bind(events),
    dispatchEvent: events.dispatchEvent.bind(events),
    avibeNativePort: hasPort ? { postMessage: (data) => messages.push(JSON.parse(data)) } : undefined,
  };
  window.top = mainFrame ? window : {};
  runInNewContext(script.replace('__AVIBE_DOCUMENT__', JSON.stringify(documentKey)),
    { window, Event, location: { origin: pageOrigin }, console: { error: logError } });
  return { window, messages, events, send: (reply) => window.avibeNativePort.onmessage({ data: JSON.stringify(reply) }) };
}

test('the late Android recorder registers its committed document without exposing the general bridge', async () => {
  const { window, messages, send } = documentFor({ documentKey: 'current-document' });
  assert.equal(window.avibeNative, undefined);
  assert.deepEqual(messages, [{ subscribe: true, document: 'current-document' }]);
  const start = window.avibeAndroidVoice.call('voice.captureStart', { take: 'fixture-take' });
  assert.deepEqual(messages[1], {
    id: '1', method: 'voice.captureStart', params: { take: 'fixture-take' }, document: 'current-document',
  });
  send({ id: '1', ok: true, result: { sampleRate: 16000 } });
  assert.equal((await start).sampleRate, 16000);
});

test('bridge is absent outside the selected origin main frame and when transport is absent', () => {
  for (const options of [
    { pageOrigin: 'https://auth.avibe.bot' }, { pageOrigin: `${origin}:8443` },
    { mainFrame: false }, { hasPort: false },
  ]) assert.equal(documentFor(options).window.avibeNative, undefined);
});

test('the selected main frame sees only the implemented v1 capability before page code', async () => {
  const { window, messages, send } = documentFor();
  const native = window.avibeNative;
  assert.equal(native.contract, fixture.appInfo.result.contract);
  assert.equal(native.platform, 'android');
  assert.deepEqual({ ...native.capabilities }, fixture.appInfo.result.capabilities);
  assert.equal(Object.isFrozen(native.capabilities), true);
  const request = fixture.appInfo.request;
  const info = native.call(request.method);
  assert.deepEqual(messages[0], { id: '1', ...request });
  send({ id: '1', ok: true, result: metadata });
  assert.deepEqual(JSON.parse(JSON.stringify(await info)), metadata);
});

test('simultaneous requests receive their own structured result or error', async () => {
  const { window, messages, send } = documentFor();
  const external = fixture.openExternal.request;
  const unknown = fixture.unknownMethod.request;
  const first = window.avibeNative.call(external.method, external.params);
  const second = window.avibeNative.call(unknown.method, unknown.params);
  assert.deepEqual(messages, [{ id: '1', ...external }, { id: '2', ...unknown }]);
  send({ id: '2', ok: false, error: { code: fixture.unknownMethod.errorCode, message: 'Unavailable' } });
  send({ id: '1', ...fixture.openExternal.reply });
  await assert.rejects(second, { code: fixture.unknownMethod.errorCode, message: 'Unavailable' });
  assert.equal((await first).opened, fixture.openExternal.reply.result.opened);
});

test('generated file transport binds the same bounded wire requests to the compatibility document', async () => {
  const document = 'current-document';
  for (const documentKey of [null, document]) {
    const { window, messages, send } = documentFor({ documentKey });
    const native = documentKey ? window.avibeAndroidVoice : window.avibeNative;
    for (const [index, request] of fixture.generatedDocument.requests.entries()) {
      const id = String(index + 1);
      const answer = native.call(request.method, request.params);
      const expected = documentKey ? { id, ...request, document: documentKey } : { id, ...request };
      assert.deepEqual(messages.at(-1), expected);
      assert(JSON.stringify(expected).length <= 16_384);
      send({ id, ...fixture.generatedDocument.reply });
      assert.equal(await answer, null);
    }
  }
});

test('an invalid external URL rejects with the v1 error shape', async () => {
  const { window, messages, send } = documentFor();
  const request = fixture.invalidExternal.request;
  const pending = window.avibeNative.call(request.method, request.params);
  const error = { code: fixture.invalidExternal.errorCode, message: 'Expected a valid external URL.' };
  assert.deepEqual(messages, [{ id: '1', ...request }]);
  send({ id: '1', ok: false, error });
  await assert.rejects(pending, error);
});

test('document restore registers its own event proxy and unsubscription stops delivery', () => {
  const { window, messages, events, send } = documentFor();
  const foregrounds = [];
  const off = window.avibeNative.on(fixture.foreground.event, (payload) => foregrounds.push(payload));
  events.dispatchEvent(new Event('pageshow'));
  assert.deepEqual(messages, [{ subscribe: true }]);
  send(fixture.foreground);
  send(fixture.background);
  off();
  send(fixture.foreground);
  assert.deepEqual(foregrounds, [fixture.foreground.payload]);
});

test('an event handler failure never logs values from the page and does not stop other handlers', () => {
  const logs = [];
  const { window, send } = documentFor({ logError: (...args) => logs.push(args) });
  const foregrounds = [];
  window.avibeNative.on('app.foreground', () => { throw new Error('fixture-private-value'); });
  window.avibeNative.on('app.foreground', (payload) => foregrounds.push(payload));
  send(fixture.foreground);
  assert.deepEqual(logs, [['An Avibe native event handler failed.']]);
  assert.deepEqual(foregrounds, [null]);
});

test('a late route listener re-registers only the existing Android document subscription', () => {
  const event = 'android.workbenchRouteReady';
  const status = { generation: 7, direct: true };
  for (const documentKey of [null, 'current-document']) {
    const { window, messages, events, send } = documentFor({ documentKey });
    const native = documentKey ? window.avibeAndroidVoice : window.avibeNative;
    if (!documentKey) events.dispatchEvent(new Event('pageshow'));
    const register = documentKey ? { subscribe: true, document: documentKey } : { subscribe: true };
    assert.deepEqual(messages, [register]);
    send({ event, payload: status }); // Native was ready before the Workbench mounted.
    const heard = [];
    native.on(event, (payload) => heard.push(payload));
    native.on(event, () => {});
    assert.deepEqual(messages, [register, register]);
    send({ event, payload: status });
    assert.deepEqual(JSON.parse(JSON.stringify(heard)), [status]);
  }
});
