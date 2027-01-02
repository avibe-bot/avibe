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

// The owner's own passkey as third way in, walked with a key of software in real browsers: made by him in the settings, used by a new
// device, and stopped with one that is signed out. The Avibe goes by a name of its own, for a passkey belongs to one; this browser
// is told where that name is.
const harness = new ManagedHarness();
const { test } = harness;
const guard = en.devices.guard;
const NAME = 'walk-app.avibe.bot';
const ORIGIN = `https://${NAME}`;
const HOSTS = new Set([...LOOPBACK_HOSTS, NAME]);

const waitPage = (page: Page, state = 'waiting') => page.locator(`[data-wait-page="${state}"]`);
const mayRead = (page: Page) => page.evaluate(async () => (await fetch('/api/sessions', { cache: 'no-store' })).status);
const row = (page: Page, state: string) => page.locator(`[data-passkey-row="${state}"]`);

test.describe.serial('his own passkey lets in a new device, and stops with a lost one', () => {
  const evidence: EvidenceRecord[] = [];
  const violations: EgressViolation[] = [];
  let behind = '';
  let atHome = '';
  let chrome: Browser;
  let owner: Awaited<ReturnType<typeof open>>;
  /** The key as its keeper has it: on every device of his. */
  let kept: Record<string, unknown> | undefined;

  const open = async (during?: (context: BrowserContext) => Promise<void>) => {
    const context = await chrome.newContext({ ignoreHTTPSErrors: true, locale: 'en-US' });
    await stubVoiceWorklet(context);
    violations.push(...await installBrowserLoopbackGuard(context, HOSTS));
    await during?.(context);
    const page = await context.newPage();
    page.setDefaultTimeout(20_000);
    return Object.assign(page, { keeper: await withKeeper(page) });
  };
  /** A keeper of software in this page, with the key as he has it. */
  const withKeeper = async (page: Page): Promise<{ devtools: CDPSession; authenticatorId: string }> => {
    const devtools = await page.context().newCDPSession(page);
    await devtools.send('WebAuthn.enable');
    const { authenticatorId } = await devtools.send('WebAuthn.addVirtualAuthenticator', { options: {
      protocol: 'ctap2', transport: 'internal', hasResidentKey: true, hasUserVerification: true, isUserVerified: true, automaticPresenceSimulation: true } });
    if (kept) await devtools.send('WebAuthn.addCredential', { authenticatorId, credential: kept as never });
    return { devtools, authenticatorId };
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
    atHome = info.instances.a.local_origin;
    await harness.setIdpMode('normal', false);
    chrome = await playwright.chromium.launch({ args: [`--host-resolver-rules=MAP ${NAME}:443 127.0.0.1:${info.instances.a.port}`] });
  });

  test.afterAll(async () => {
    try {
      await writeEvidenceArtifact('evidence-new-device-passkey.json', { suite: 'new-device-passkey', cases: evidence });
    } finally {
      await Promise.all(chrome?.contexts().map((context) => context.unrouteAll({ behavior: 'ignoreErrors' })) ?? []);
      await chrome?.close();
      await harness.stop();
    }
  });

  test('the row is there with the switch, and he makes the key where he stands', async () => {
    owner = await open(paired);
    await owner.goto(`${ORIGIN}/settings/remote-access`);
    await owner.getByRole('switch', { name: guard.title }).click();
    await expect(owner.locator('[data-guard-just-on]')).toBeVisible();
    await expect(row(owner, 'none')).toContainText(guard.passkey.title);
    // Nobody is told of a third way before there is one.
    const before = await knock();
    await expect(before.locator('[data-wait-way]')).toHaveCount(2);
    await before.context().close();
    await row(owner, 'none').locator('[data-passkey-make]').click();
    await expect(row(owner, 'counts')).toBeVisible({ timeout: 30_000 });
    expect(owner.url()).toBe(`${ORIGIN}/settings/remote-access`);
    await keep(owner);
    expect(kept).toMatchObject({ rpId: NAME, isResidentCredential: true });
    evidence.push({ id: 'BSMOKE-011', kind: 'positive', engine: 'chromium', status: 'passed', observed: { made_at_his_own_address: true } });
  });

  test('with nothing else at hand a new device gets in by it', async () => {
    const phone = await knock();
    // It is never the only way: the two there were stand beside it.
    await expect(phone.locator('[data-wait-way]')).toHaveCount(3);
    await phone.locator('[data-wait-passkey]').click();
    await phone.waitForURL((url) => url.host === NAME && !url.pathname.startsWith('/new-device') && !url.pathname.startsWith('/auth/'), { timeout: 30_000 });
    await expect.poll(() => mayRead(phone).catch(() => 0), { timeout: 20_000 }).toBe(200);
    evidence.push({ id: 'BSMOKE-012', kind: 'positive', engine: 'chromium', status: 'passed', observed: { passkey_lets_in: true } });
    await keep(phone);
    await phone.context().close();
  });

  test('another key of this address lets nobody in, and a page elsewhere cannot ask for his', async () => {
    const mine = kept;
    kept = undefined;
    const stranger = await knock();
    // The page would ask for his key alone. Whoever writes the request himself may sign with one of his own.
    const said = await stranger.evaluate(async () => {
      const text = (raw: ArrayBuffer) => btoa(String.fromCharCode(...new Uint8Array(raw))).replaceAll('+', '-').replaceAll('/', '_').replaceAll('=', '');
      const { csrf_token } = await (await fetch('/api/csrf-token')).json();
      const post = async (path: string, body: object) => (await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Vibe-CSRF-Token': csrf_token }, body: JSON.stringify(body) })).json();
      await navigator.credentials.create({ publicKey: { challenge: new Uint8Array(32), rp: { name: 'x' }, user: { id: new Uint8Array([7]), name: 'x', displayName: 'x' },
        pubKeyCredParams: [{ type: 'public-key', alg: -7 }], authenticatorSelection: { residentKey: 'required', userVerification: 'required' } } });
      const { question } = await post('/auth/new-device/passkey/ask', {});
      const challenge = Uint8Array.from(atob(question.n.replaceAll('-', '+').replaceAll('_', '/')), (each: string) => each.charCodeAt(0));
      const key = await navigator.credentials.get({ publicKey: { challenge, userVerification: 'required' } }) as PublicKeyCredential;
      const signed = key.response as AuthenticatorAssertionResponse;
      const response = { clientDataJSON: text(signed.clientDataJSON), authenticatorData: text(signed.authenticatorData), signature: text(signed.signature) };
      return (await post('/auth/new-device/passkey', { answer: { rawId: text(key.rawId), type: key.type, response } })).state;
    });
    expect(said).toBe('again');
    expect(await mayRead(stranger)).toBe(401);
    kept = mine;
    const elsewhere = await open((context) => context.route('https://other-app.avibe.bot/**', (route) => route.fulfill({ body: '<!doctype html>', contentType: 'text/html' })).then(() => undefined));
    await elsewhere.goto('https://other-app.avibe.bot/');
    expect(await elsewhere.evaluate((rpId) => navigator.credentials.get({ publicKey: { challenge: new Uint8Array(32), rpId } }).then(() => 'given', (error: Error) => error.name), NAME)).toBe('SecurityError');
    evidence.push({ id: 'BSMOKE-012-NEG', kind: 'negative', engine: 'chromium', status: 'passed', observed: { no_other_key_and_no_other_page: true } });
    await Promise.all([stranger.context().close(), elsewhere.context().close()]);
  });

  test('a device of his that is signed out from elsewhere stops it, and one touch where he is in ends that', async () => {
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
    await owner.keeper.devtools.send('WebAuthn.clearCredentials', { authenticatorId: owner.keeper.authenticatorId });
    await owner.keeper.devtools.send('WebAuthn.addCredential', { authenticatorId: owner.keeper.authenticatorId, credential: kept as never });
    await row(owner, 'stopped').locator('[data-passkey-make]').click();
    await expect(row(owner, 'counts')).toBeVisible({ timeout: 30_000 });
    await expect(page.locator('[data-wait-way]')).toHaveCount(3, { timeout: 20_000 });
    evidence.push({ id: 'BSMOKE-011-NEG', kind: 'negative', engine: 'chromium', status: 'passed', observed: { signed_out_device_stops_it: true } });
  });

  test('at the computer itself he takes it away, and makes a new one in the page beside it', async () => {
    kept = undefined;
    const computer = await open(paired);
    await computer.goto(`${atHome}/settings/remote-access`);
    await row(computer, 'counts').locator('[data-passkey-delete]').click();
    await computer.waitForTimeout(600);  // The second half of a double click would be no answer.
    await row(computer, 'counts').locator('[data-passkey-remove]').click();
    await expect(row(computer, 'none')).toBeVisible();
    const beside = computer.context().waitForEvent('page');
    await row(computer, 'none').locator('[data-passkey-make]').click();
    const page = await beside;
    await withKeeper(page);
    await expect(page.locator('[data-passkey-page="ready"]')).toBeVisible({ timeout: 20_000 });
    // Nobody is signed in there, and what was asked has left the address.
    expect(page.url()).toBe(`${ORIGIN}/new-device/passkey`);
    expect(await mayRead(page)).toBe(401);
    await page.locator('[data-passkey-make]').click();
    await expect(page.locator('[data-passkey-page="done"]')).toBeVisible({ timeout: 20_000 });
    await expect(row(computer, 'counts')).toBeVisible({ timeout: 20_000 });
    evidence.push({ id: 'BSMOKE-013', kind: 'positive', engine: 'chromium', status: 'passed', observed: { made_beside_the_computer: true } });
    await assertZeroLoopbackViolations(harness, violations);
  });
});
