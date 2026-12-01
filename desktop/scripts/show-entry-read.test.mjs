import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

const source = fs.readFileSync(new URL('../src-tauri/src/show_entry_read.js', import.meta.url), 'utf8');
const evaluate = new Function('location', 'origin', 'sessionID', 'fetch', `return (async()=>{${source}})()`);
const origin = 'http://127.0.0.1:51230';
const session = 'same-show';
const page = {
  session_id: session, visibility: 'limited', offline: false,
  share_id: 'recipient-route', title: 'Project board',
};
const access = { can_use: true, can_manage: false, instance_id: 'instance-a' };

async function read({ actualOrigin = origin, pathname = '/', permissions = access, metadata = page, status = 200, id = session } = {}) {
  const calls = [];
  const answer = await evaluate({ origin: actualOrigin, pathname }, origin, id, async (path, options) => {
    calls.push({ path, options });
    return {
      ok: status === 200, url: origin + path,
      json: async () => path.endsWith('/access') ? permissions : metadata,
    };
  });
  return { answer, calls };
}

test('a recipient keeps the share route and native-checked instance identity', async () => {
  const { answer, calls } = await read({ pathname: '/p/recipient-route/' });
  assert.equal(answer.route, '/p/recipient-route/');
  assert.equal(answer.instanceId, 'instance-a');
  assert.equal(answer.title, 'Project board');
  for (const { path, options } of calls) {
    assert.ok(path.startsWith('/api/show-pages/same-show'));
    assert.deepEqual(options, { credentials: 'same-origin', cache: 'no-store', redirect: 'error' });
  }
});

test('an instance viewer on the author surface keeps its route without publishing or management', async () => {
  const { answer, calls } = await read();
  assert.equal(answer.route, '/show/same-show/');
  assert.equal(calls.length, 2);
  assert.ok(calls.every(({ options }) => !('method' in options)));
});

test('a shared document never upgrades to an author target because of management access', async () => {
  for (const visibility of ['limited', 'public']) {
    const { answer } = await read({
      pathname: '/p/recipient-route/', permissions: { ...access, can_manage: true },
      metadata: { ...page, visibility },
    });
    assert.equal(answer.route, '/p/recipient-route/');
  }
});

test('a colon remains literal in the native target while HTTP reads stay encoded', async () => {
  const { answer, calls } = await read({
    id: 'foo:bar',
    metadata: { ...page, session_id: 'foo:bar', visibility: 'private' },
  });
  assert.equal(answer.route, '/show/foo:bar/');
  assert.ok(calls.every(({ path }) => path.startsWith('/api/show-pages/foo%3Abar')));
});

test('a retired document never reads the successor instance', async () => {
  const { answer, calls } = await read({ actualOrigin: 'http://127.0.0.1:51231' });
  assert.equal(answer, null);
  assert.equal(calls.length, 0);
});

test('revocation, offline content and a different Show cannot create an entry', async () => {
  assert.equal((await read({ permissions: { ...access, can_use: false } })).answer, null);
  assert.equal((await read({ metadata: { ...page, offline: true } })).answer, null);
  assert.equal((await read({ metadata: { ...page, session_id: 'another' } })).answer, null);
  await assert.rejects(read({ status: 403 }), /access/);
});
