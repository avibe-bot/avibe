import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createHash, X509Certificate } from 'node:crypto';
import { cpSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { chromium, expect } from '@playwright/test';

const { AVIBE_LINK_FIXTURE_ACCOUNT_ORIGIN: account, AVIBE_LINK_FIXTURE_INSTANCE_ORIGIN: instance,
  AVIBE_LINK_FIXTURE_PAGE_ORIGIN: site, AVIBE_LINK_FIXTURE_TLS_CERT: pem,
  AVIBE_LINK_FIXTURE_CONTROL: controlKey, AVIBE_LINK_FIXTURE_TMP: scratch,
  AVIBE_LINK_FIXTURE_DIALOG_CHECK: dialogCheck, AVIBE_LINK_FIXTURE_EVIDENCE: evidence,
  AVIBE_LINK_FIXTURE_TEST_SNAPSHOT: snapshotMode, AVIBE_LINK_FIXTURE_BUILD_MODE: buildMode } = process.env;
const staging = buildMode === 'staging';
const lanFixture = staging && process.env.AVIBE_LINK_FIXTURE_LAN === '1';
const lan = lanFixture && Boolean(process.env.AVIBE_LINK_FIXTURE_LAN_EXEC);
assert.ok(account && instance && site && pem && controlKey && scratch);
if (process.platform === 'darwin') assert.ok(dialogCheck, 'Set a macOS system dialog check before starting Chromium');
const checkDialogs = () => {
  if (dialogCheck) assert.deepEqual(
    JSON.parse(execFileSync(dialogCheck, ['--details'], { encoding: 'utf8' })), [],
    'System authorization dialog detected',
  );
};
checkDialogs();
const cert = readFileSync(pem);
const publicKey = new X509Certificate(cert).publicKey.export({ type: 'spki', format: 'der' });
const trust = createHash('sha256').update(publicKey).digest('base64');
const extension = join(scratch, 'unpacked-extension');
const output = staging ? 'chrome-mv3-staging' : 'encrypted-fixture/chrome-mv3';
cpSync(join(import.meta.dirname, '../.output', output), extension, { recursive: true });
const profile = join(scratch, 'chromium-profile');
const flags = ['--use-mock-keychain', '--password-store=basic'];
const resolver = staging ? 'MAP page.example.test 127.0.0.1' : 'MAP *.fixture.test 127.0.0.1';
const browser = await chromium.launchPersistentContext(profile, {
  channel: 'chromium', headless: true, locale: 'en-US',
  args: [...flags, `--disable-extensions-except=${extension}`, `--load-extension=${extension}`,
    `--ignore-certificate-errors-spki-list=${trust}`, '--disable-background-networking', '--disable-sync', '--no-proxy-server',
    `--host-resolver-rules=${resolver}, MAP * ~NOTFOUND, EXCLUDE 127.0.0.1${lanFixture ? ', EXCLUDE 192.168.81.10, EXCLUDE 192.168.81.11, EXCLUDE 192.168.81.12' : ''}`],
});
let dialogFailure;
const dialogTimer = setInterval(() => {
  try { checkDialogs(); }
  catch (error) { dialogFailure = error; void browser.close(); }
}, 500);
async function verifyLink() {
  if (process.platform === 'darwin') {
    const processes = execFileSync('/bin/ps', ['-axww', '-o', 'command='], { encoding: 'utf8' });
    const browserProcess = processes.split('\n').find((line) => line.includes(`--user-data-dir=${profile}`) && line.includes(`--load-extension=${extension}`));
    assert.ok(browserProcess && flags.every((flag) => browserProcess.split(/\s+/).includes(flag)), 'Missing live Chromium isolation flags');
    console.log('Chromium process arguments verified');
  }
  checkDialogs();
  const worker = browser.serviceWorkers()[0] ?? await browser.waitForEvent('serviceworker');
  const extensionOrigin = `chrome-extension://${new URL(worker.url()).host}`;
  if (staging) {
    const manifest = JSON.parse(readFileSync(join(extension, 'manifest.json'), 'utf8'));
    const expectedId = [...createHash('sha256').update(Buffer.from(manifest.key, 'base64')).digest('hex').slice(0, 32)]
      .map((n) => String.fromCharCode(97 + Number.parseInt(n, 16))).join('');
    assert.equal(extensionOrigin, `chrome-extension://${expectedId}`);
    assert.deepEqual(manifest.host_permissions, ['https://127.0.0.1/*']);
    assert.ok(manifest.permissions.includes('activeTab') && !manifest.permissions.includes('tabs'));
    assert.equal(Object.keys(JSON.parse(readFileSync(join(extension, 'manifest-roots.json'), 'utf8'))).length, 2);
  }
  const api = await (await import('playwright')).request.newContext({ ignoreHTTPSErrors: true });
  async function control(body = {}) {
    const response = await api.post(account + '/fixture/control', { headers: { 'X-Fixture-Control': controlKey }, data: body });
    assert.equal(response.status(), 200, 'Fixture control request failed');
    return response.json();
  }
  await control({ origin: extensionOrigin });
  const candidates = await control();
  const localOrigin = lan ? `http://${candidates.lan_candidate.host}:${candidates.lan_candidate.port}` :
    `http://127.0.0.1:${candidates.loopback_port}`;
  const channelUrl = account + '/api/device/v1/browser/connection';
  const directChannelUrl = localOrigin + '/api/device/v1/browser/connection';
  // The two-node TLS bridge serves the test account and page; from that peer,
  // the workbench's remote-access gate runs before its tunnel channel handler.
  const transportChecks = [['direct listener', directChannelUrl]];
  if (!lan) transportChecks.unshift(['TLS fixture', channelUrl]);
  for (const [route, endpoint] of transportChecks) {
    for (const [caseName, headers] of [
      ['wrong extension origin', { Origin: `chrome-extension://${'a'.repeat(32)}` }],
      ['cookie', { Origin: extensionOrigin, Cookie: '__Host-vibe_remote_session=synthetic-lax' }],
      ['authorization', { Origin: extensionOrigin, Authorization: 'Bearer synthetic-denied' }],
    ]) assert.equal((await api.get(endpoint, { headers })).status(), 403, `${route} must reject ${caseName}`);
  }
  assert.equal((await api.get(localOrigin + '/api/session')).status(), 404);
  const page = browser.pages()[0] ?? await browser.newPage();
  if (!staging) {
    await page.goto(instance + '/fixture/seed');
    assert.deepEqual((await browser.cookies(instance)).map(({ name }) => name).sort(), ['__Host-vibe_remote_session', 'fixture_cross_site']);
  }
  await page.goto(site + '/fixture/page');
  await page.bringToFront();
  const popupUrl = extensionOrigin + '/popup.html';
  async function openPopup() {
    const background = browser.serviceWorkers()[0] ?? await browser.waitForEvent('serviceworker');
    const opened = browser.waitForEvent('page');
    await background.evaluate((url) => chrome.windows.create({ url, type: 'popup', width: 380, height: 600 }), popupUrl);
    const popup = await opened;
    await popup.waitForURL(popupUrl);
    return popup;
  }
  let popup = await openPopup();
  // "Done" closes its own window, sometimes before the click has reported back. What counts is that the window closes.
  async function finish() {
    const closed = popup.waitForEvent('close');
    const clicked = popup.getByRole('button', { name: 'Done', exact: true }).click().catch((error) => error);
    await closed.catch(async (error) => { throw await clicked ?? error; });
    await clicked;
    popup = await openPopup();
  }
  await popup.getByRole('button', { name: 'Sign in to Avibe' }).click();
  await expect(popup.getByText('Local café')).toBeVisible();
  assert.equal((await control()).gets, 0, 'Directory browsing must not connect without confirmation');
  await popup.getByRole('button', { name: 'Connect selected (1)' }).click();
  await expect.poll(async () => (await control()).connections, { timeout: 20_000 }).toBe(1);
  await expect(popup.getByText('Connected', { exact: true })).toBeVisible();
  assert.equal((await control()).local_gets, lan ? 0 : 1);
  if (lanFixture) assert.deepEqual((await control()).lan_gets, lan ? [1, 0] : [0, 0]);
  assert.equal((await control()).gets, 0);
  console.log(`Signed manifest, ${lan ? 'LAN' : 'loopback'} Noise handshake, and authenticated link passed`);
  async function stopBackground() {
    const session = await browser.newCDPSession(page);
    try {
      const active = (await session.send('Target.getTargets')).targetInfos.find(
        (target) => target.type === 'service_worker' && target.url === worker.url(),
      );
      assert.ok(active, 'The extension service worker was not running');
      const running = async () => (await session.send('Target.getTargets')).targetInfos.some(
        ({ targetId }) => targetId === active.targetId,
      );
      // An event that is already on its way can start it again at once under the same id. Then it is stopped again, until it is seen gone.
      await expect(async () => {
        if (await running()) await session.send('Target.closeTarget', { targetId: active.targetId });
        await expect.poll(running, { timeout: 1_500 }).toBe(false);
      }).toPass({ timeout: 15_000 });
    } finally { await session.detach(); }
  }
  async function duringRestore(action) {
    await control({ pause_manifest: true });
    await stopBackground();
    try {
      await control(action);
      await expect.poll(async () => (await control()).manifest_waiting).toBe(true);
    } finally { await control({ release_manifest: true }); }
  }
  async function accept(create = true) {
    if (create) await control({ create: true });
    const handover = popup.getByRole('button', { name: 'Hand over this tab' }).first();
    await expect(handover).toBeVisible({ timeout: 12_000 });
    await expect(handover).toBeEnabled();
    await handover.click();
    await expect.poll(async () => (await control()).active.length).toBe(1);
    await expect(popup.getByText('Handed over', { exact: true })).toBeVisible();
    const hold = (await control()).active[0];
    await expect.poll(async () => (await control()).attached).toEqual([hold]);
    return hold;
  }
  const actionFailed = () => popup.getByText('Avibe couldn’t finish that action. Try again.');
  async function takeBack({ clearsFailure = false, capture } = {}) {
    const before = (await control()).ended.length;
    await popup.getByRole('button', { name: 'Take back', exact: true }).click();
    await expect.poll(async () => (await control()).ended.length).toBe(before + 1);
    assert.equal((await control()).ended.at(-1), 'taken_back');
    assert.equal((await control()).active.length, 0);
    if (clearsFailure) await expect(actionFailed()).toHaveCount(0);
    await capture?.();
    await finish();
  }
  async function snapshot(hold) {
    return control({ snapshot: hold });
  }
  async function verifyStaging() {
    const photo = async (name) => {
      if (evidence) await popup.screenshot({ path: join(evidence, `staging-${name}.png`) });
    };
    await photo('connected');
    // An Agent finds this Chrome only by the list, and the list only by what the regular account check leaves behind. So Chrome
    // stays connected and untouched here until that check has come round by itself.
    const streams = (await control()).local_gets;
    assert.deepEqual(await control({ age_link: true, list_browsers: true }), ['none']);
    await expect.poll(() => control({ list_browsers: true }), { timeout: 65_000, intervals: [2_000] }).toEqual(['live']);
    assert.equal((await control()).local_gets, streams, 'The list must not need a new connection');
    const tabUrl = () => worker.evaluate(async () => {
      const [active] = await chrome.tabs.query({ active: true, windowType: 'normal' });
      return active?.url;
    });
    await page.bringToFront();
    assert.equal(await tabUrl(), undefined, 'No arbitrary website grant on installation');
    const devtools = await browser.browser().newBrowserCDPSession();
    try {
      const filter = [{ type: 'tab', exclude: false }, { exclude: true }];
      const { targetInfos } = await devtools.send('Target.getTargets', { filter });
      const target = targetInfos.find(({ url }) => url === page.url());
      assert.ok(target, 'Chrome tab target not found');
      await devtools.send('Extensions.triggerAction', { id: new URL(worker.url()).host, targetId: target.targetId });
      await expect.poll(tabUrl).toBe(page.url());
    } finally {
      await devtools.detach();
    }
    // Chrome grants activeTab via the toolbar action. The separate popup window
    // lets Playwright interact without focus dismissing the toolbar widget.
    await popup.bringToFront();
    const hold = await accept();
    await photo('handed-over');
    const original = await snapshot(hold);
    assert.equal(original.code, 'ok');
    assert.match(original.snapshot, /Example invoice café/);
    let idleMs;
    if (lan) {
      const idleStart = Date.now();
      const oldStream = (await control()).lan_gets;
      await popup.close();
      await new Promise((resolve) => setTimeout(resolve, 92_000));
      assert.equal((await snapshot(hold)).snapshot, original.snapshot);
      idleMs = Date.now() - idleStart;
      assert.deepEqual((await control()).lan_gets, oldStream, 'Idle or renewed LAN manifests must not replace a healthy stream');
      popup = await openPopup();
    }
    const before = await control();
    if (lan) {
      assert.deepEqual(await control({ snapshot: hold, cut_snapshot_result: true }), { code: 'connection_interrupted' });
      await control({ move_lan: true });
      await stopBackground();
      await popup.reload();
    } else await control({ route_offline: true, replace_connection: true });
    await expect.poll(async () => (await control()).attached).toEqual([]);
    assert.deepEqual((await control()).active, [hold]);
    await photo('paused');
    await control({ route_offline: false });
    await expect.poll(async () => (await control()).attached, { timeout: 20_000 }).toEqual([hold]);
    if (lan) assert.equal((await control()).dispatched_reads.length, before.dispatched_reads.length + 1, 'No in-flight read replay');
    const recovered = await snapshot(hold);
    assert.equal(recovered.code, 'ok');
    assert.equal(recovered.snapshot, original.snapshot);
    await photo('recovered');
    const after = await control();
    if (lan) {
      assert.equal(after.local_gets, 0);
      assert.equal(after.lan_gets[0], before.lan_gets[0]);
      assert.ok(after.lan_gets[1] >= 1, 'A different LAN address recovered the same hold');
    } else {
      assert.ok(after.local_gets > before.local_gets, 'A different loopback stream recovered the same hold');
      if (lanFixture) assert.deepEqual(after.lan_gets, [0, 0], 'Loopback wins when both candidates are available');
    }
    assert.equal(after.gets, 0, 'Staging never opened the managed HTTPS channel');
    const local = after.requests.filter((request) => (lan ? request.lan : request.loopback) && (request.status === 200 || request.status === 204));
    assert.ok(local.some(({ preamble }) => preamble));
    assert.ok(local.every((row) => row.origin === extensionOrigin && !row.cookie && !row.authorization && !row.query));
    if (lan) assert.ok(local.every(({ expected_peer }) => expected_peer), 'LAN peer is the separate Chrome node');
    await takeBack({ capture: () => photo('taken-back') });
    assert.deepEqual(await snapshot(hold), { code: 'hold_inactive' });
    const removed = lan ? undefined : {
      signedOutInDevices: await readsNothingMore({ sign_out_browser: true }),
      accountRemoved: await readsNothingMore({ account_removed: true }),
    };
    const log = { build: 'staging', ...(removed && { removed }), chrome: browser.browser().version(), oauth: true, signedManifest: true, route: lan ? 'lan' : 'loopback',
      activeTab: true, paused: true, sameHoldRecovered: true, takenBack: true, tunnelGets: after.gets,
      localGets: after.local_gets, ...(lanFixture && { lanGets: after.lan_gets }),
      ...(lan && { noInFlightReplay: true, addressChange: true, idleMs, isolatedSocketPeer: true }) };
    console.log(JSON.stringify(log));
    if (evidence) writeFileSync(join(evidence, 'staging-link.json'), JSON.stringify(log, null, 2) + '\n');
  }
  // Somebody else took this browser away while an Agent was reading a tab: by "Sign out" in Settings > Devices, or because the
  // account no longer belongs here. Nothing is pressed in Chrome. From then on it has to give nothing more, also not by itself later.
  async function readsNothingMore(removal) {
    const hold = await accept();
    assert.equal((await snapshot(hold)).code, 'ok');
    const from = Date.now();
    await control(removal);
    let lastReadMs = null, answer;
    for (;;) {
      answer = await snapshot(hold);
      const ms = Date.now() - from;
      if (answer.code !== 'ok') { answer = { code: answer.code, ms }; break; }
      lastReadMs = ms;
      assert.ok(ms < 15_000, `Still readable ${ms} ms after the removal`);
      await new Promise((resolve) => setTimeout(resolve, 500));
    }
    await expect.poll(async () => (await control()).active, { timeout: 25_000 }).toEqual([]);
    await expect.poll(async () => (await control()).connections, { timeout: 25_000 }).toBe(0);
    await expect(popup.getByText('Handed over', { exact: true })).toHaveCount(0, { timeout: 25_000 });
    const asked = (await control()).dispatched_reads.length;
    // The extension starts anew and may try whatever it likes.
    await popup.goto('about:blank');
    await stopBackground();
    await popup.goto(popupUrl);
    for (let i = 0; i < 8; i += 1) {
      assert.notEqual((await snapshot(hold)).code, 'ok');
      const now = await control();
      assert.deepEqual([now.connections, now.active, now.dispatched_reads.length], [0, [], asked]);
      await new Promise((resolve) => setTimeout(resolve, 1_000));
    }
    assert.ok(!(await control({ list_browsers: true })).includes('live'), 'An Agent must not find this Chrome any more');
    const connect = popup.getByRole('button', { name: 'Connect', exact: true });
    if (removal.account_removed) {
      // A person who presses "Connect" again stays out as long as the account is.
      if (await connect.count()) await connect.click();
      await new Promise((resolve) => setTimeout(resolve, 3_000));
      assert.equal((await control()).connections, 0);
      await control({ account_removed: false });
    } else {
      // Whoever still belongs here may connect again, by a press of his own.
      await connect.click();
      await expect.poll(async () => (await control()).connections, { timeout: 15_000 }).toBe(1);
    }
    return { refusedWith: answer.code, refusedAfterMs: answer.ms, lastReadMs };
  }
  async function checkDisconnectFailure() {
    const background = browser.serviceWorkers()[0] ?? await browser.waitForEvent('serviceworker');
    await background.evaluate(() => {
      const local = chrome.storage.local;
      const set = local.set.bind(local);
      local.set = (values) => Object.keys(values.avibeBrowserAccount?.pendingRevokes ?? {}).length
        ? Promise.reject(new Error('Synthetic Disconnect write failure')) : set(values);
      globalThis.restoreFixtureStorage = () => { local.set = set; };
    });
    try {
      await control({ route_offline: true });
      await popup.evaluate(() => {
        const runtime = chrome.runtime;
        const send = runtime.sendMessage.bind(runtime);
        let failed = false;
        let changed = false;
        const release = new Promise((resolve) => { globalThis.releaseFixtureSnapshot = resolve; });
        const listen = (message, sender) => {
          if (message.type === 'browser-changed' && sender.id === runtime.id) changed = true;
        };
        runtime.onMessage.addListener(listen);
        runtime.sendMessage = async (message) => {
          const result = await send(message);
          if (message.type === 'disconnect') failed = result === false;
          if (message.type === 'snapshot' && changed) {
            await release;
            globalThis.fixtureSnapshotReturned = failed && Boolean(result);
          }
          return result;
        };
        globalThis.restoreFixturePopup = () => {
          runtime.sendMessage = send;
          runtime.onMessage.removeListener(listen);
        };
      });
      await popup.getByRole('button', { name: 'Disconnect', exact: true }).click();
      await popup.getByRole('button', { name: /Disconnect.*take back|Take back.*disconnect/i }).click();
      await expect(actionFailed()).toBeVisible();
      await popup.evaluate(() => globalThis.releaseFixtureSnapshot());
      await popup.waitForFunction(() => globalThis.fixtureSnapshotReturned === true);
      await popup.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      await expect(actionFailed()).toBeVisible({ timeout: 500 });
      await expect(popup.getByText('Connected', { exact: true })).toBeVisible();
    } finally {
      await popup.evaluate(() => {
        globalThis.releaseFixtureSnapshot?.();
        globalThis.restoreFixturePopup?.();
      });
      await background.evaluate(() => globalThis.restoreFixtureStorage());
      await control({ route_offline: false });
    }
  }
  if (staging) {
    await verifyStaging();
    await api.dispose();
    return;
  }
  const startupStream = (await control()).local_gets;
  await duringRestore({ create: true });
  await popup.reload();
  await accept(false);
  await duringRestore({ end_active: true });
  await popup.reload();
  await expect(popup.getByRole('heading', { name: 'Taken back' })).toBeVisible();
  assert.equal((await control()).local_gets, startupStream, 'Service worker suspension must keep the existing instance stream');
  await finish();
  const firstHold = await accept();
  if (evidence) await popup.screenshot({ path: join(evidence, 'encrypted-handover.png') });
  if (snapshotMode === '1') {
    const result = await snapshot(firstHold);
    assert.equal(result.code, 'ok');
    assert.match(result.snapshot, /Example invoice café/);
  }
  await checkDisconnectFailure();
  const background = browser.serviceWorkers()[0] ?? await browser.waitForEvent('serviceworker');
  const credentialDigest = () => background.evaluate(async () => {
    const { avibeBrowserAccount } = await chrome.storage.local.get('avibeBrowserAccount');
    const [link] = Object.values(avibeBrowserAccount.links);
    if (!link) return null;
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(link.credential));
    return Array.from(new Uint8Array(digest));
  });
  const originalCredential = await credentialDigest();
  assert.ok(originalCredential);
  const beforeRace = await control({ wait_for_user: firstHold });
  const userWaiting = popup.getByText('Waiting for your reply in chat.');
  await expect(userWaiting).toBeVisible();
  await control({ reconnect_during_registration_change: true });
  await expect.poll(async () => {
    const state = await control();
    return { race: state.registration_race, attached: state.attached };
  }, { timeout: 16_000 }).toEqual({
    race: { stream_version: beforeRace.key_version, current_version: beforeRace.key_version + 1,
      code: 'authorization_unavailable' },
    attached: [firstHold],
  });
  assert.deepEqual(await credentialDigest(), originalCredential);
  assert.deepEqual((await control()).ended, beforeRace.ended);
  await expect(userWaiting).toBeVisible();
  await expect(actionFailed()).toBeVisible();
  await takeBack({ clearsFailure: true });
  if (snapshotMode === '1') {
    assert.deepEqual(await snapshot(firstHold), { code: 'hold_inactive' });
    await page.goto(site + '/fixture/sensitive');
    const sensitive = await accept();
    const masked = await snapshot(sensitive);
    assert.equal(masked.code, 'ok');
    assert.match(masked.snapshot, /Visible fixture receipt/);
    assert.match(masked.snapshot, /End of fixture receipt$/);
    assert.ok(Buffer.byteLength(masked.snapshot) > 100 * 1024);
    assert.equal(masked.snapshot.match(/Example invoice café for fixture product\./g).length, 2500);
    assert.doesNotMatch(masked.snapshot, /synthetic-(?:password|card|cvv)-marker/);
    await takeBack();
    await page.goto(site + '/fixture/uncertain');
    const uncertain = await accept();
    const refusal = await snapshot(uncertain);
    assert.equal(refusal.code, 'user_turn');
    assert.equal(Object.hasOwn(refusal, 'snapshot'), false);
    await takeBack();
    await page.goto(site + '/fixture/page');
  }
  const localHold = await accept();
  const beforeFallback = await control();
  const readsBeforeFallback = beforeFallback.dispatched_reads.length;
  const localDisconnect = Date.now();
  const acrossCut = await control({ stop_loopback: true, ...(snapshotMode === '1' ? { snapshot: localHold } : {}) });
  if (snapshotMode === '1') {
    assert.equal(acrossCut.code, 'ok');
    assert.match(acrossCut.snapshot, /Example invoice café/);
    const reads = (await control()).dispatched_reads.slice(readsBeforeFallback);
    assert.equal(reads.length, 1, 'The undispatched read must go out exactly once after recovery');
    assert.equal(reads[0][0], localHold);
  }
  await expect.poll(async () => {
    const state = await control();
    return state.gets === 1 && state.connections === 1 && state.attached[0] === localHold;
  }, { timeout: 29_500 }).toBe(true);
  const localFallbackMs = Date.now() - localDisconnect;
  const fallback = await control();
  assert.equal(fallback.local_gets, beforeFallback.local_gets);
  const localPosts = fallback.requests.filter(({ method, loopback, status }) => method === 'POST' && loopback && status === 204);
  const localPostPreflights = fallback.requests.filter(({ preflight_method, loopback, status }) =>
    preflight_method === 'POST' && loopback && status === 204);
  assert.ok(localPosts.length > 1);
  assert.equal(localPostPreflights.length, 1, `Expected ${localPosts.length} loopback POSTs to reuse one preflight`);
  assert.deepEqual(fallback.active, [localHold]);
  assert.deepEqual(fallback.ended, beforeFallback.ended);
  if (snapshotMode === '1') {
    const result = await snapshot(localHold);
    assert.equal(result.code, 'ok');
    assert.match(result.snapshot, /Example invoice café/);
  }
  await takeBack();
  console.log(JSON.stringify({ localFallbackMs, originalHoldResumedOnHTTPS: true }));
  const before = await control();
  const disconnectedAt = Date.now();
  await control({ disconnect: true });
  await expect.poll(async () => {
    const state = await control();
    return state.gets > before.gets && state.connections === 1;
  }, { timeout: 29_500 }).toBe(true);
  const after = await control();
  assert.ok(Date.now() - disconnectedAt < 30_000);
  assert.equal(after.active.length, 0);
  assert.deepEqual(after.ended, before.ended);
  assert.ok(after.posts >= 7, 'The fixture did not carry the expected encrypted messages');
  if (snapshotMode === '1') assert.deepEqual(await snapshot(firstHold), { code: 'hold_inactive' });
  const reconnectMs = Date.now() - disconnectedAt;
  await expect(popup.getByText('Connected', { exact: true })).toBeVisible();
  console.log(JSON.stringify({ reconnectMs, oldHoldActive: false }));
  const sleepingHold = await accept();
  const beforeSleep = (await control()).ended;
  await control({ silence: true });
  await expect.poll(async () => {
    const current = await control();
    return current.silence_ms !== null && current.gets > after.gets && current.connections === 1 &&
      current.attached[0] === sleepingHold;
  }, { timeout: 40_000 }).toBe(true);
  assert.deepEqual((await control()).active, [sleepingHold]);
  assert.deepEqual((await control()).ended, beforeSleep);
  await takeBack();
  const beforeLost = await control();
  await control({ drop_acceptance_receipts: true });
  const recovered = await accept();
  const afterLost = await control();
  assert.deepEqual(afterLost.dropped_replies, [
    { type: 'handover.result', hold_id: recovered }, { type: 'hold.recovery', hold_id: recovered },
  ]);
  assert.deepEqual(afterLost.active, [recovered]);
  assert.deepEqual(afterLost.ended, beforeLost.ended);
  await takeBack();
  const beforeArchive = await control();
  const oldOffer = await control({ create_archive_offer: true });
  const archivedHold = await accept(false);
  const replacementOffer = await control({ archive_and_offer: true });
  await expect(popup.getByRole('button', { name: 'Done', exact: true })).toBeVisible();
  await finish();
  const replacementHold = await accept(false);
  assert.notEqual(replacementHold, archivedHold);
  const afterArchive = await control();
  assert.equal(afterArchive.gets, beforeArchive.gets);
  const frames = afterArchive.handover_frames.filter((frame) =>
    (frame.type === 'hold.ended' && frame.hold_id === archivedHold) || frame.request_id === replacementOffer.request_id);
  assert.deepEqual(frames.map(({ type }) => type), ['hold.ended', 'handover.offer', 'handover.result']);
  assert.equal(frames[0].request_id, oldOffer.request_id);
  assert.equal(frames[2].code, 'accepted');
  assert.ok(frames.every(({ stream }) => stream === frames[0].stream));
  await takeBack();
  const final = await control();
  assert.equal(final.active.length, 0);
  assert.ok(final.silence_ms >= 27_000 && final.silence_ms <= 32_000, `Silence ended at ${final.silence_ms} ms`);
  assert.ok(final.requests.filter((request) => request.dropped).length >= 2);
  const admitted = final.requests.filter((request) => [200, 204].includes(request.status) || request.dropped);
  assert.ok(admitted.some(({ method }) => method === 'OPTIONS'));
  assert.ok(admitted.some(({ loopback }) => loopback));
  assert.ok(admitted.some(({ loopback }) => !loopback));
  assert.ok(admitted.every((request) => request.origin === extensionOrigin && !request.cookie && !request.authorization && !request.query));
  assert.ok(admitted.filter(({ method }) => method === 'GET').every(({ preamble }) => preamble));
  const result = { reconnectMs, localFallbackMs, localStreamGets: final.local_gets, streamGets: final.gets,
    admittedPosts: final.posts, silenceMs: final.silence_ms,
    resumedAfterSilence: true, lostAcceptanceAndRecoveryReceipts: final.dropped_replies.length, activeHolds: final.active.length, deniedOriginAndCredentials: true,
    offerAndEndedSurvivedBackgroundRestore: true,
    popupDisconnectFailureSurvivedPassiveSnapshot: true,
    registrationRaceRecoveredWaitingHold: { ...(await control()).registration_race, sameCredential: true },
    archiveEndedBeforeAcceptedOfferOnSameStream: true,
    localPosts: localPosts.length, localPostPreflights: localPostPreflights.length,
    credentialFreeReceiverRequests: admitted.length, snapshot: snapshotMode === '1' ? 'plain, masked, refused, stale hold denied' : 'awaiting instance operation support' };
  if (snapshotMode === '1') {
    const priorVersion = (await control()).key_version;
    const oldHold = await accept();
    await control({ route_offline: true, replace_connection: true });
    await expect(popup.getByText('Handed over', { exact: true })).toBeVisible();
    await control({ version_increase: true, route_offline: false });
    await expect.poll(async () => (await control()).attached, { timeout: 16_000 }).toEqual([oldHold]);
    assert.equal((await control()).key_version, priorVersion + 1);
    assert.equal((await snapshot(oldHold)).code, 'ok');

    await control({ route_offline: true, drop_revoke_receipt: true });
    await popup.getByRole('button', { name: 'Disconnect', exact: true }).click();
    const confirm = popup.getByRole('button', { name: /Disconnect.*take back|Take back.*disconnect/i });
    await expect(confirm).toBeVisible();
    await confirm.click();
    async function savedRevokes() {
      const background = browser.serviceWorkers()[0] ?? await browser.waitForEvent('serviceworker');
      return background.evaluate(async () => {
        const { avibeBrowserAccount } = await chrome.storage.local.get('avibeBrowserAccount');
        return Object.values(avibeBrowserAccount.pendingRevokes ?? {}).length;
      });
    }
    await expect.poll(savedRevokes).toBe(1);
    await expect(popup.getByText('Handed over', { exact: true })).toHaveCount(0);
    assert.deepEqual((await control()).active, [oldHold]);
    await popup.goto('about:blank');
    await stopBackground();
    await control({ version_increase: true, route_offline: false });
    await popup.goto(popupUrl);
    await expect.poll(async () => (await control()).retirement_frames, { timeout: 12_000 }).toEqual(['receipt_dropped']);
    assert.deepEqual((await control()).active, []);
    assert.equal(await savedRevokes(), 1);
    assert.equal((await snapshot(oldHold)).code, 'hold_inactive');
    await popup.goto('about:blank');
    await stopBackground();
    await control({ route_offline: false });
    await popup.goto(popupUrl);
    await expect.poll(savedRevokes, { timeout: 12_000 }).toBe(0);
    const retired = await control();
    assert.deepEqual(retired.retirement_frames, ['receipt_dropped', 'credential_retired']);
    assert.deepEqual(retired.disconnect_frames, ['authenticate', 'link.revoke', 'authenticate']);
    assert.equal(retired.key_version, priorVersion + 2);
    result.offlineDisconnect = { spontaneousRecovery: true, retainedAfterReceiptLoss: true,
      oldHoldDenied: true, cleanupFrames: retired.disconnect_frames, retirementFrames: retired.retirement_frames };

    // Set up a fresh credential for the existing real-controller restart case.
    await popup.getByRole('button', { name: 'Connect', exact: true }).click();
    await expect(popup.getByText('Connected', { exact: true })).toBeVisible();
    const initial = await control({ start_controller: true });
    assert.equal(initial.started.length, 1);
    await expect.poll(async () => (await control({ controller: {} })).connections, { timeout: 12_000 }).toBe(1);
    await control({ controller: { create: true } });
    const handover = popup.getByRole('button', { name: 'Hand over this tab' }).first();
    await expect(handover).toBeEnabled();
    await handover.click();
    const recoveredState = () => control({ controller: {} });
    await expect.poll(async () => (await recoveredState()).attached.length).toBe(1);
    const [hold] = (await recoveredState()).attached;
    const restarted = await control({ restart_controller: true });
    assert.notEqual(restarted.pid, initial.pid);
    assert.deepEqual(restarted.started, []);
    assert.deepEqual(restarted.grants, [{ id: hold, owner: initial.started[0].turn_id, waiting: false }]);
    await expect.poll(async () => (await recoveredState()).verified, { timeout: 12_000 }).toEqual([hold]);
    assert.deepEqual((await recoveredState()).attached, []);
    result.browserConnectedBeforeRerun = true;
    await control({ controller: { release_rerun: true } });
    await expect.poll(async () => (await recoveredState()).started).toEqual([{ ...initial.started[0], resumed: true }]);
    const pageAfterRestart = await snapshot(hold);
    assert.equal(pageAfterRestart.code, 'ok');
    assert.match(pageAfterRestart.snapshot, /Example invoice café/);
    assert.deepEqual((await recoveredState()).attached, [hold]);
    result.controllerProcessRestartResumed = true;
    await popup.getByRole('button', { name: 'Take back', exact: true }).click();
    await expect.poll(async () => (await recoveredState()).grants).toEqual([]);
  }
  console.log(JSON.stringify(result));
  if (evidence) writeFileSync(join(evidence, 'instance-link.json'), JSON.stringify({ result, requests: final.requests, archiveFrames: frames }, null, 2) + '\n');
  await api.dispose();
}
try {
  await verifyLink();
} catch (error) {
  throw dialogFailure ?? error;
} finally {
  clearInterval(dialogTimer);
  await browser.close();
  rmSync(profile, { recursive: true, force: true });
}
