// Real macOS file picker acceptance. The settlement-only check uses no GUI.
// Run the GUI mode only in an isolated, already authorized session. Neither
// mode requests permissions or installs apps.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { mkdir, mkdtemp, readFile, realpath, rename, rm, stat, writeFile } from 'node:fs/promises';
import { basename, join, resolve } from 'node:path';
import { createInterface } from 'node:readline';
import { setTimeout as pause } from 'node:timers/promises';
import { fileURLToPath, pathToFileURL } from 'node:url';

const [, , mode, nativePath, third, fourth, fifth] = process.argv;
const settlementOnly = mode === '--settlement-only';
assert(nativePath && ((settlementOnly && third && !fourth) ||
    (mode === '--isolated-gui' && third && fourth && fifth)),
  'Usage: node select-file.mjs --settlement-only DRIVER SCRATCH_PARENT or --isolated-gui DRIVER CHROME_FOR_TESTING SCRATCH_PARENT FILE_PARENT');
const driver = await realpath(nativePath);
const browser = settlementOnly ? null : await realpath(third);
if (browser) assert(browser.endsWith('/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing'),
  'Use the Chrome for Testing executable');
const scratchParent = settlementOnly ? third : fourth;
const fileParent = fifth;
const profilePolicy = fileURLToPath(new URL('../file-picker/policy.yaml', import.meta.url));
const scratch = await mkdtemp(join(await realpath(scratchParent), 'picker-fixture-'));
const roots = [scratch];
const children = [];

function start(executable, args, env = process.env, stdio = ['ignore', 'ignore', 'ignore']) {
  const child = spawn(executable, args, { env, stdio });
  children.push(child);
  return child;
}

async function until(check, ms = 8000) {
  const end = performance.now() + ms;
  while (performance.now() < end) {
    const value = await check();
    if (value) return value;
    await pause(125);
  }
  throw Error('Fixture state did not become available');
}

function jsonRpc(send) {
  let sequence = 0;
  const pending = new Map();
  return {
    receive({ id, result, error }) {
      const reply = pending.get(id);
      if (reply) reply(error ? null : result);
    },
    notify(method, params) { send({ jsonrpc: '2.0', method, params }); },
    async call(method, params = {}) {
      const id = ++sequence;
      const timeout = new AbortController();
      try {
        const result = await Promise.race([
          new Promise((done) => {
            pending.set(id, done);
            send({ jsonrpc: '2.0', method, params, id });
          }),
          pause(18000, null, { signal: timeout.signal }),
        ]);
        if (result === null || result === undefined) throw Error(`Fixture RPC failed (${method})`);
        return result;
      } finally {
        pending.delete(id);
        timeout.abort();
      }
    },
  };
}

async function driverProxy(socket, env) {
  const common = ['--embedded', '--socket', socket, '--host-bundle-id', 'bot.avibe.desktop'];
  const daemon = start(driver, ['serve', '--parent-liveness-stdio', '--no-permissions-gate',
    '--permission-mode', 'standard', ...common], env, ['pipe', 'ignore', 'inherit']);
  await until(async () => (await stat(socket).catch(() => null))?.isSocket());
  assert(daemon.exitCode === null, 'Fixture driver exited before the proxy started');
  const proxy = start(driver, ['mcp', ...common], env, ['pipe', 'pipe', 'inherit']);
  const rpc = jsonRpc((data) => proxy.stdin.write(`${JSON.stringify(data)}\n`));
  for (const stream of [daemon.stdin, proxy.stdin]) stream.on('error', () => {});
  createInterface({ input: proxy.stdout }).on('line', (line) => rpc.receive(JSON.parse(line)));
  await rpc.call('initialize', { protocolVersion: '2025-06-18', capabilities: {},
    clientInfo: { name: 'isolated-file-picker-fixture', version: '1' } });
  rpc.notify('notifications/initialized', {});
  return rpc;
}

async function fixturePage(chrome, profile, expectedUrl) {
  const page = await until(async () => {
    if (chrome.exitCode !== null) throw Error('The isolated Chrome for Testing process exited');
    try {
      const [port] = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split('\n');
      const pages = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
      return pages.find((p) => p.type === 'page' && p.url === expectedUrl && p.title === 'Avibe File Picker Fixture');
    } catch { return null; }
  });
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  try {
    await until(() => ws.readyState === WebSocket.OPEN);
  } catch (error) {
    ws.close();
    throw error;
  }
  const rpc = jsonRpc(({ jsonrpc, ...data }) => ws.send(JSON.stringify(data)));
  ws.onmessage = (message) => rpc.receive(JSON.parse(message.data));
  return { rpc, close: () => ws.close() };
}

function isolatedEnv(home, tmp, policy) {
  return { PATH: process.env.PATH, LANG: 'en_US.UTF-8', HOME: home, AVIBE_HOME: home,
    TMPDIR: tmp, CUA_DRIVER_RS_HOME: home, CUA_DRIVER_EMBEDDED: '1',
    CUA_DRIVER_EMBEDDED_HOST_PID: String(process.pid), CUA_DRIVER_RS_TELEMETRY_ENABLED: '0',
    CUA_DRIVER_RS_UPDATE_CHECK: '0', CUA_DRIVER_MANAGED_POLICY_FILE: policy,
    AVIBE_MAC_DESKTOP_CONTROL_POLICY: join(home, 'desktop-control-policy.json') };
}

// Exercise the actual daemon tombstone, SDK adapter and MCP proxy without
// activating any app or addressing any existing window. The check must not
// revive the retired session, and the older profile must not gain the bypass.
async function retiredSessionChecks() {
  for (const [policy, managed] of [[profilePolicy, true],
    [fileURLToPath(new URL('../desktop-control/policy.yaml', import.meta.url)), false]]) {
    const home = await mkdtemp(join(scratch, 'profile-'));
    const short = await mkdtemp('/private/tmp/avfp-');
    roots.push(short);
    const rpc = await driverProxy(join(short, 'driver.sock'), isolatedEnv(home, short, policy));
    const tools = (await rpc.call('tools/list')).tools;
    assert.equal(tools.some((tool) => tool.name === 'select_file'), managed);
    const session = 'retired-picker-fixture';
    const call = (name, fields) => rpc.call('tools/call', {name, arguments: {session, ...fields}});
    const target = {pid: 2147483647, window_id: 4294967295};
    const query = { ...target, include_accessibility_tree: false, include_screenshot: false,
      query: 'avibe:file-picker-settlement:v1' };
    const ended = await call('end_session', {});
    assert.notEqual(ended.isError, true);
    const expectsEnded = async (name, args) => {
      const result = await call(name, args);
      assert.equal(result.isError, true);
      assert(result.content.some((item) => item.type === 'text' && item.text.includes('session has ended')),
        'The retired session should keep refusing ordinary calls');
    };
    await expectsEnded('get_window_state', target);
    if (managed) {
      const checked = await call('get_window_state', query);
      assert.notEqual(checked.isError, true);
      assert.deepEqual(checked.structuredContent, {file_selection_check: 'idle'});
    } else {
      await expectsEnded('get_window_state', query);
    }
    for (const nearMatch of [{...query, query: `${query.query}:extra`},
      {...query, include_accessibility_tree: true}, {...query, include_screenshot: true},
      {...query, timeout_ms: 100}]) {
      await expectsEnded('get_window_state', nearMatch);
    }
    await expectsEnded('get_session', {});
    await expectsEnded('get_window_state', target);
    console.log(`Retired-session check: ${managed ? 'managed exact query settles' : 'old profile refuses'}; ordinary calls remain retired.`);
  }
}

let page;
async function guiFixture() {
  const root = await mkdtemp(join(await realpath(fileParent), 'avibe-picker-fixture-'));
  roots.push(root);
  const short = await mkdtemp('/private/tmp/avfp-');
  roots.push(short);
  const file = join(root, '陶陶-é.txt');
  const bytes = 'Synthetic file picker fixture.\n';
  await writeFile(file, bytes, { mode: 0o600 });
  // A large destination directory must not make proof scan its full rows.
  await Promise.all(Array.from({length: 256}, (_, index) =>
    writeFile(join(root, `unselected-${index}.txt`), '', { mode: 0o600 })));
  const html = join(root, 'fixture.html');
  await writeFile(html, '<title>Avibe File Picker Fixture</title><input id="pick" type="file">');
  // A picker opening in a directory containing only many folders must not
  // require an initial regular-file row in order to offer selection.
  const initial = join(root, 'initial-folders');
  await mkdir(initial);
  await Promise.all(Array.from({length: 80}, (_, index) => mkdir(join(initial, `folder-${index}`))));
  const profile = join(scratch, 'chrome-profile');
  await mkdir(join(profile, 'Default'), { recursive: true, mode: 0o700 });
  await writeFile(join(profile, 'Default/Preferences'), JSON.stringify({ selectfile: { last_directory: initial } }));
  const rpc = await driverProxy(join(short, 'driver.sock'), isolatedEnv(scratch, short, profilePolicy));
  const inventory = await rpc.call('tools/list');
  assert(inventory.tools.some((tool) => tool.name === 'select_file'), 'Managed file picker tool is missing');
  const session = 'avibe-isolated-picker-fixture';
  const call = (name, fields) => rpc.call('tools/call', { name, arguments: { session, ...fields } });
  const settlement = (target) => call('get_window_state', { ...target, include_accessibility_tree: false,
    include_screenshot: false, query: 'avibe:file-picker-settlement:v1' });
  // The mutex check must not resolve even deliberately nonexistent windows.
  const idle = await settlement({ pid: 2147483647, window_id: 4294967295 });
  assert.notEqual(idle.isError, true);
  assert.deepEqual(idle.structuredContent, { file_selection_check: 'idle' });
  const url = pathToFileURL(html).href;
  const chrome = start(browser, ['--use-mock-keychain', '--password-store=basic', `--user-data-dir=${profile}`,
    '--remote-debugging-port=0', '--no-first-run', '--no-default-browser-check', '--disable-background-networking', url]);
  page = await fixturePage(chrome, profile, url);
  await page.rpc.call('Page.bringToFront');
  const window = await until(async () => {
    const result = await call('list_windows', { pid: chrome.pid });
    const matches = (result.structuredContent?.windows ?? []).filter((win) =>
      win.title === 'Avibe File Picker Fixture' && win.pid === chrome.pid);
    return matches.length === 1 && matches[0];
  });
  const target = { pid: chrome.pid, window_id: window.window_id };
  // DevTools only opens the fixture's own HTML control and reads the eventual
  // file list. The driver must interact with the genuine AppKit picker.
  await page.rpc.call('Runtime.evaluate', { expression: 'document.getElementById("pick").click()', userGesture: true });
  const observe = () => call('get_window_state', { ...target, include_screenshot: false });
  const proof = await until(async () => {
    const observation = (await observe()).structuredContent;
    const blocker = observation?.blocked_by_dialog;
    const picker = observation?.file_picker ?? blocker?.file_picker;
    if (!picker) return null;
    assert.equal(observation.pid, target.pid);
    assert.equal(observation.window_id, target.window_id);
    if (blocker?.file_picker) {
      assert.equal(observation.observation_only, true);
      assert.deepEqual(observation.elements, []);
      assert.deepEqual(blocker.identity, {
        pid: target.pid, window_id: picker.sheet_id, space_id: picker.space_id,
      });
    } else {
      assert.notEqual(observation.observation_only, true);
      assert(Array.isArray(observation.elements));
    }
    return picker;
  });
  const selected = await stat(file, { bigint: true });
  const request = { ...target, path: file, picker: proof, policy_revision: randomUUID(),
    file_identity: { device: String(selected.dev), inode: String(selected.ino) } };
  const absent = await call('select_file', request);
  assert.equal(absent.structuredContent?.code, 'select_file_lease_invalid');
  assert.equal(absent.structuredContent?.dispatched, false);
  const staged = join(scratch, 'select-file-policy.new');
  const leasePath = join(scratch, 'select-file-policy.json');
  async function publishLease(bound) {
    const { pid, window_id, picker, file_identity, policy_revision: revision } = bound;
    await writeFile(staged, JSON.stringify({ version: 1, revision, session, expires_at_unix_ms: Date.now() + 60000,
      pid, window_id, picker, file_identity }), { mode: 0o600 });
    await rename(staged, leasePath);
  }
  const staleRequest = { ...request, policy_revision: randomUUID(),
    picker: { ...proof, host_window_id: proof.host_window_id + 1 } };
  await publishLease(request);
  const mismatch = await call('select_file', { ...request, picker: staleRequest.picker });
  assert.equal(mismatch.structuredContent?.code, 'select_file_lease_invalid');
  assert.equal(mismatch.structuredContent?.dispatched, false);
  await publishLease(staleRequest);
  const stale = await call('select_file', staleRequest);
  assert.equal(stale.structuredContent?.code, 'select_file_picker_unverified');
  assert.equal(stale.structuredContent?.dispatched, false);
  await publishLease(request);
  const result = await call('select_file', request);
  const read = await page.rpc.call('Runtime.evaluate', { returnByValue: true,
    expression: 'Array.from(document.getElementById("pick").files, ({name,size}) => ({name,size}))' });
  const visible = await Promise.all([call('list_windows', { pid: proof.host_pid }), call('list_windows', { pid: target.pid })]);
  const pickerIds = [proof.sheet_id, proof.host_window_id];
  const retired = visible.every((part) => Array.isArray(part.structuredContent?.windows)
    && part.structuredContent.windows.every((win) => !pickerIds.includes(win.window_id)));
  const original = (await observe()).structuredContent;
  await rm(leasePath);
  const settled = await settlement(target);
  assert.notEqual(settled.isError, true);
  assert.deepEqual(settled.structuredContent, { file_selection_check: 'idle' });
  const appReadback = read.result.value?.length === 1
    && read.result.value[0].name.normalize('NFC') === basename(file).normalize('NFC')
    && read.result.value[0].size === Buffer.byteLength(bytes);
  const { status, code, stage, committed, panel_closed, detail } = result.structuredContent ?? {};
  console.log(JSON.stringify({ status, code, stage, committed, panel_closed,
    ax_error: detail?.ax_error, appReadback, openPickerIdsRetired: retired, originalReadable: !!original && !original.observation_only }));
  assert.deepEqual(result.structuredContent, {
    status: 'handoff_unverified', effect: 'unverifiable', committed: true, panel_closed: true,
  });
  assert(appReadback, 'Fixture original input did not confirm the requested file');
  assert(retired, 'An original Open picker window still appears in the inventory');
  assert(original && !original.observation_only && !original.blocked_by_dialog, 'Original observation remained blocked');
  console.log('Managed wire accepted one non-ASCII file after fresh proof; the HTML input confirmed it. Missing lease, mismatched lease, and stale picker refused before input.');
}

try {
  if (settlementOnly) await retiredSessionChecks();
  else await guiFixture();
} finally {
  await page?.rpc.call('Browser.close').catch(() => {});
  page?.close();
  for (const child of children.reverse()) {
    if (child.exitCode !== null || child.signalCode !== null) continue;
    child.stdin?.end();
    child.kill('SIGTERM');
    await until(() => child.exitCode !== null || child.signalCode !== null, 2500).catch(() => child.kill('SIGKILL'));
  }
  for (const root of roots.reverse()) await rm(resolve(root), { recursive: true, force: true });
}
