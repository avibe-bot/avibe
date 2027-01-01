import { readFile } from 'node:fs/promises';
import path from 'node:path';

import en from '../../src/i18n/en.json' with { type: 'json' };
import { expect, stubVoiceWorklet, type Browser, type BrowserContext, type CDPSession, type Page } from '../support/browserTest';
import {
  assertZeroLoopbackViolations,
  installBrowserLoopbackGuard,
  LOOPBACK_HOSTS,
  ManagedHarness,
  writeEvidenceArtifact,
  type EgressViolation,
  type EvidenceRecord,
} from './harnessClient';

// The passkey of the owner's avibe.bot account as third way in, walked with a key of software in real browsers: touched once by
// him in the settings, used by a new device, and not to be borrowed by somebody who leads him to that page. The Avibe goes by a name of its own, for this way
// exists only under one; this browser is told where that name is.
const harness = new ManagedHarness();
const { test } = harness;
const guard = en.devices.guard;
const NAME = 'walk-app.avibe.bot';
const ORIGIN = `https://${NAME}`;
const PAGE = 'https://confirm.avibe.bot';
const HOSTS = new Set([...LOOPBACK_HOSTS, NAME]);
/** `site/` of avibe-bot/confirm-page, to walk with the page itself; else the few lines of it that this Avibe relies on. */
const SITE = process.env.AVIBE_CONFIRM_PAGE;
const TYPES: Record<string, string> = { html: 'text/html', js: 'text/javascript', css: 'text/css', png: 'image/png' };
const STAND_IN = `<!doctype html><h1></h1><button id="go">go</button><script type="module">
  const q = new URLSearchParams(location.hash.slice(1)); history.replaceState(null, '', '/');
  const bytes = (t) => Uint8Array.from(atob(t.replaceAll('-', '+').replaceAll('_', '/')), (c) => c.charCodeAt(0));
  const text = (b) => btoa(String.fromCharCode(...new Uint8Array(b))).replaceAll('+', '-').replaceAll('/', '_').replaceAll('=', '');
  const [word, at, port] = [q.get('do'), q.get('at'), q.get('port')];
  document.querySelector('h1').textContent = at;
  const head = new TextEncoder().encode('avibe-confirm:v1:' + word + '\\n' + at + '\\n');
  const challenge = await crypto.subtle.digest('SHA-256', new Uint8Array([...head, ...bytes(q.get('n'))]));
  document.getElementById('go').onclick = async () => {
    const { rawId, response: r, type } = await navigator.credentials.get({ publicKey: { challenge, rpId: 'avibe.bot', userVerification: 'required' } });
    const response = { clientDataJSON: text(r.clientDataJSON), authenticatorData: text(r.authenticatorData), signature: text(r.signature) };
    const said = text(new TextEncoder().encode(JSON.stringify({ rawId: text(rawId), type, response })));
    const back = word === 'prove' ? '/new-device/passkey#' : '/settings/devices/passkey#';
    location.replace((port ? 'http://127.0.0.1:' + port : 'https://' + at) + back + said);
  };
</script>`;

const waitPage = (page: Page, state = 'waiting') => page.locator(`[data-wait-page="${state}"]`);
const mayRead = (page: Page) => page.evaluate(async () => (await fetch('/api/sessions', { cache: 'no-store' })).status);
const row = (page: Page, state: string) => page.locator(`[data-passkey-row="${state}"]`);
/** He reads which Avibe asks, and touches. */
const touch = async (page: Page) => {
  await page.waitForURL(`${PAGE}/`);
  await expect(page.getByText(NAME, { exact: true })).toBeVisible();
  await page.locator('#go').click();
};

test.describe.serial('his passkey lets in the new device that asked, and no other', () => {
  const evidence: EvidenceRecord[] = [];
  const violations: EgressViolation[] = [];
  let behind = '';
  let chrome: Browser;
  let owner: Awaited<ReturnType<typeof open>>;
  /** The key as its keeper has it: on every device of his. */
  let kept: Record<string, unknown> | undefined;

  const open = async (during?: (context: BrowserContext) => Promise<void>) => {
    const context = await chrome.newContext({ ignoreHTTPSErrors: true, locale: 'en-US' });
    await stubVoiceWorklet(context);
    violations.push(...await installBrowserLoopbackGuard(context, HOSTS));
    await context.route(`${PAGE}/**`, async (route) => {
      const name = new URL(route.request().url()).pathname.slice(1) || 'index.html';
      return route.fulfill(SITE
        ? { body: await readFile(path.join(SITE, name)), contentType: TYPES[name.split('.').pop() ?? ''] }
        : { body: STAND_IN, contentType: 'text/html' });
    });
    await context.route('https://avibe.bot/**', (route) => route.fulfill({ body: '<!doctype html>', contentType: 'text/html' }));
    await during?.(context);
    const page = await context.newPage();
    page.setDefaultTimeout(20_000);
    const devtools = await context.newCDPSession(page);
    await devtools.send('WebAuthn.enable');
    const { authenticatorId } = await devtools.send('WebAuthn.addVirtualAuthenticator', { options: {
      protocol: 'ctap2', transport: 'internal', hasResidentKey: true, hasUserVerification: true, isUserVerified: true, automaticPresenceSimulation: true } });
    if (kept) await devtools.send('WebAuthn.addCredential', { authenticatorId, credential: kept as never });
    return Object.assign(page, { keeper: { devtools, authenticatorId } as { devtools: CDPSession; authenticatorId: string } });
  };
  /** What the key is after its use: it counts its touches, and an older copy of it is not believed. */
  const keep = async ({ keeper: { devtools, authenticatorId } }: Awaited<ReturnType<typeof open>>) => {
    const { credentials } = await devtools.send('WebAuthn.getCredentials', { authenticatorId });
    expect(credentials).toHaveLength(1);
    kept = { ...credentials[0] };
  };
  // The harness has a proxy of its own where an Avibe has its tunnel, and the page draws the switch beside an address in use.
  const paired = (context: BrowserContext) => context.route('**/api/remote-access/status', async (route) => {
    // The test itself is not told where the name is, only its browser.
    const asked = route.request();
    const answer = await route.fetch(asked.url().startsWith(ORIGIN) ? { url: asked.url().replace(ORIGIN, behind), headers: { ...await asked.allHeaders(), host: NAME } } : {});
    await route.fulfill({ response: answer, json: { ...await answer.json() as object, paired: true, running: true } });
  }).then(() => undefined);
  const knock = async () => {
    const page = await open();
    await page.goto(`${ORIGIN}/`);
    await expect(waitPage(page)).toBeVisible({ timeout: 30_000 });
    expect(await mayRead(page)).toBe(401);
    return page;
  };

  test.beforeAll(async ({ playwright }) => {
    const info = await harness.start({ hostA: NAME });
    expect(info.instances.a.origin).toBe(ORIGIN);
    behind = `https://127.0.0.1:${info.instances.a.port}`;
    await harness.setIdpMode('normal', false);
    chrome = await playwright.chromium.launch({ args: [`--host-resolver-rules=MAP ${NAME}:443 127.0.0.1:${info.instances.a.port}`] });
  });

  test.afterAll(async () => {
    try {
      await writeEvidenceArtifact('evidence-new-device-passkey.json', { suite: 'new-device-passkey', cases: evidence });
    } finally {
      await chrome?.close();
      await harness.stop();
    }
  });

  test('without a passkey on his account nobody speaks of one', async () => {
    owner = await open(paired);
    await owner.goto(`${ORIGIN}/settings/remote-access`);
    await owner.getByRole('switch', { name: guard.title }).click();
    await expect(owner.locator('[data-guard-just-on]')).toBeVisible();
    await expect(owner.locator('[data-guard-passkey-ask]')).toHaveCount(0);
    await owner.getByRole('button', { name: guard.justOnDismiss, exact: true }).click();
    await expect(row(owner, 'none')).toContainText(guard.passkey.none);
    const page = await knock();
    await expect(page.locator('[data-wait-way="known"]')).toBeVisible();
    await expect(page.locator('[data-wait-way="passkey"]')).toHaveCount(0);
    await page.context().close();
  });

  test('the press that turns the switch on asks for one touch, and from then on it counts', async () => {
    // The passkey he signs in to avibe.bot with, made there.
    await owner.goto('https://avibe.bot/');
    const made = await owner.evaluate(async () => {
      const text = (raw: ArrayBuffer | Uint8Array) => btoa(String.fromCharCode(...new Uint8Array(raw as ArrayBuffer))).replaceAll('+', '-').replaceAll('/', '_').replaceAll('=', '');
      const key = await navigator.credentials.create({ publicKey: { challenge: new Uint8Array(32), rp: { id: 'avibe.bot', name: 'avibe.bot' },
        user: { id: new Uint8Array([7]), name: 'owner', displayName: 'owner' }, pubKeyCredParams: [{ type: 'public-key', alg: -7 }],
        authenticatorSelection: { residentKey: 'required', userVerification: 'required' } } }) as PublicKeyCredential;
      const data = new Uint8Array((key.response as AuthenticatorAttestationResponse).getAuthenticatorData());
      return { credential_id: text(key.rawId), public_key: text(data.slice(55 + data[53] * 256 + data[54])) };
    });
    await harness.setOwnerPasskeys([{ ...made, name: 'iPhone · Safari', created_at: '2026-11-07T04:00:00.000Z' }]);
    await owner.goto(`${ORIGIN}/settings/remote-access`);
    await expect(row(owner, 'there')).toContainText(guard.passkey.off);
    // That avibe.bot lists it lets nobody in.
    const before = await knock();
    await expect(before.locator('[data-wait-way]')).toHaveCount(2);
    await before.context().close();

    await owner.getByRole('switch', { name: guard.title }).click();
    await expect(row(owner, 'there')).toHaveCount(0);
    await owner.getByRole('switch', { name: guard.title }).click();
    await expect(owner.locator('[data-guard-passkey-ask]')).toContainText(guard.passkey.ask);
    await owner.locator('[data-passkey-enable]').click();
    await touch(owner);
    await expect(row(owner, 'counts')).toContainText('iPhone · Safari', { timeout: 30_000 });
    expect(new URL(owner.url())).toMatchObject({ origin: ORIGIN, pathname: '/settings/remote-access', hash: '' });
    await expect(owner.locator('[data-guard-just-on]')).toBeVisible();
    await keep(owner);
    evidence.push({ id: 'BSMOKE-011', kind: 'positive', engine: 'chromium', status: 'passed', observed: { counts_from_his_touch: true } });
  });

  test('with nothing else at hand a new device gets in by it', async () => {
    const phone = await knock();
    // It is never the only way: the two there were stand beside it.
    await expect(phone.locator('[data-wait-way]')).toHaveCount(3);
    await phone.locator('[data-wait-passkey]').click();
    await touch(phone);
    await phone.waitForURL((url) => url.host === NAME && !url.pathname.startsWith('/new-device') && !url.pathname.startsWith('/auth/'), { timeout: 30_000 });
    await expect.poll(() => mayRead(phone).catch(() => 0), { timeout: 20_000 }).toBe(200);
    evidence.push({ id: 'BSMOKE-012', kind: 'positive', engine: 'chromium', status: 'passed', observed: { passkey_lets_in: true } });
    await keep(phone);
    await phone.context().close();
  });

  test('who leads him to that page gets nothing, and he reads who it was', async () => {
    const stranger = await knock();
    const led = await stranger.evaluate(async () => {
      const { csrf_token } = await (await fetch('/api/csrf-token')).json();
      const answer = await fetch('/auth/new-device/passkey/ask', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Vibe-CSRF-Token': csrf_token }, body: '{}' });
      return (await answer.json()).go as string;
    });
    // His own browser, which is in and waits for nothing, with the same passkey as it was synced.
    await owner.keeper.devtools.send('WebAuthn.clearCredentials', { authenticatorId: owner.keeper.authenticatorId });
    await owner.keeper.devtools.send('WebAuthn.addCredential', { authenticatorId: owner.keeper.authenticatorId, credential: kept as never });
    await owner.goto(led);
    await touch(owner);
    const warning = owner.locator('[data-stray-page]');
    await expect(warning).toContainText(guard.stray.title, { timeout: 30_000 });
    await expect(warning).toContainText('smoke-owner-a@example.test');
    await expect(waitPage(stranger, 'refused')).toBeVisible({ timeout: 15_000 });
    expect([await mayRead(stranger), await mayRead(owner)]).toEqual([401, 200]);
    // Loaded again the warning stands, though this browser is in; the facts are said once.
    await owner.reload();
    await expect(warning).toContainText(guard.stray.title);
    await expect(owner.getByText(guard.stray.refused)).toHaveCount(0);
    evidence.push({ id: 'BSMOKE-012-NEG', kind: 'negative', engine: 'chromium', status: 'passed', observed: { lured_owner_lets_nobody_in: true } });
  });

  test('a device of his that is signed out from elsewhere takes it along, and the settings say why', async () => {
    await owner.goto(`${ORIGIN}/settings/remote-access`);
    await expect(row(owner, 'counts')).toBeVisible();
    const other = await owner.context().newPage();
    await other.goto(`${ORIGIN}/settings/remote-access`);
    const gone = await other.evaluate(async () => {
      const { csrf_token } = await (await fetch('/api/csrf-token')).json();
      const phone = (await (await fetch('/api/devices')).json()).mine.find((each: { kind: string; current: boolean }) => each.kind !== 'host' && !each.current);
      const answer = await fetch(`/api/devices/${encodeURIComponent(phone.id)}/sign-out`, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Vibe-CSRF-Token': csrf_token }, body: '{}' });
      return [answer.status, phone.display_name];
    });
    expect(gone[0]).toBe(200);
    // Done elsewhere: the page that is open sees it by its own refresh.
    await expect(row(owner, 'stopped')).toContainText(String(gone[1]), { timeout: 45_000 });
    const page = await knock();
    await expect(page.locator('[data-wait-way]')).toHaveCount(2);
    evidence.push({ id: 'BSMOKE-011-NEG', kind: 'negative', engine: 'chromium', status: 'passed', observed: { signed_out_device_takes_it_along: true } });
    await assertZeroLoopbackViolations(harness, violations);
  });
});
