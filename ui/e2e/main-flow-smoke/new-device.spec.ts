import en from '../../src/i18n/en.json' with { type: 'json' };
import { devices, expect, stubVoiceWorklet, type Browser, type BrowserContext, type Page } from '../support/browserTest';
import {
  assertZeroLoopbackViolations,
  installBrowserLoopbackGuard,
  ManagedHarness,
  writeEvidenceArtifact,
  type EgressViolation,
  type EvidenceRecord,
} from './harnessClient';

// "New devices need my confirmation", walked with two real browsers: the owner's own device is Chromium, whoever comes
// new is WebKit. Every way in runs through the real sign-in, the real event stream and the real store; the provider
// signs whoever asks in as the owner, which is just what the switch is for.
const harness = new ManagedHarness();
const { test } = harness;
const guard = en.devices.guard;
const SESSION = '__Host-vibe_remote_session';

const card = (page: Page) => page.locator('[data-knock-card]');
/** He reads first: the card takes no answer in its first moment (`NO_ANSWER_MS`). */
const press = async (page: Page, which: 'yes' | 'no') => {
  await page.waitForTimeout(1_000);
  await page.locator(`[data-knock-${which}]`).click();
};
const waitPage = (page: Page, state = 'waiting') => page.locator(`[data-wait-page="${state}"]`);
/** What this page's own browser may read of the Avibe: 200 only for who is in. */
const mayRead = (page: Page) => page.evaluate(async () => (await fetch('/api/sessions', { cache: 'no-store' })).status);

test.describe.serial('a new device waits until a confirmed one, or the computer, says yes', () => {
  const evidence: EvidenceRecord[] = [];
  const violations: EgressViolation[] = [];
  let origin = '';
  let atHome = '';
  let stranger: Browser;
  let phone: Page;

  const open = async (browser: Browser, during?: (context: BrowserContext) => Promise<void>) => {
    const context = await browser.newContext({
      ignoreHTTPSErrors: true, locale: 'en-US',
      // The project's own user agent is Chrome's, for every engine.
      ...(browser === stranger && { userAgent: devices['Desktop Safari'].userAgent }),
    });
    await stubVoiceWorklet(context);
    violations.push(...await installBrowserLoopbackGuard(context));
    await during?.(context);
    const page = await context.newPage();
    page.setDefaultTimeout(20_000);
    return page;
  };

  /** A browser nobody has seen: it signs in correctly, and gets the page of the new device and nothing else. */
  const knock = async (during?: (context: BrowserContext) => Promise<void>) => {
    const page = await open(stranger, during);
    await page.goto(`${origin}/`);
    await expect(waitPage(page)).toBeVisible({ timeout: 30_000 });
    expect((await page.context().cookies(origin)).some((each) => each.name === SESSION)).toBe(false);
    expect(await mayRead(page)).toBe(401);
    return page;
  };

  const isIn = async (page: Page) => {
    await page.waitForURL((url) => !url.pathname.startsWith('/new-device') && !url.pathname.startsWith('/auth/'), { timeout: 30_000 });
    // Asked while the page still moves on, the question is lost with it.
    await expect.poll(() => mayRead(page).catch(() => 0), { timeout: 20_000 }).toBe(200);
  };

  test.beforeAll(async ({ playwright }) => {
    const info = await harness.start({ hostA: 'localhost' });
    origin = info.instances.a.origin;
    atHome = info.instances.a.local_origin;
    await harness.setIdpMode('normal', false);
    // Without the project's own arguments: CI has Chromium write a log, and WebKit does not start with that word.
    stranger = await playwright.webkit.launch({ args: [] });
  });

  test.afterAll(async () => {
    try {
      await phone?.context().unrouteAll({ behavior: 'ignoreErrors' });
      await writeEvidenceArtifact('evidence-new-device.json', { suite: 'new-device', cases: evidence });
    } finally {
      await stranger?.close();
      await harness.stop();
    }
  });

  test('the owner turns it on, and a new device gets in by his yes', async ({ browser }) => {
    phone = await open(browser, async (context) => void await context.route('**/api/remote-access/status', async (route) => {
      // The harness has a proxy of its own where an Avibe has its tunnel, and the page draws the switch beside an address in use.
      const answer = await route.fetch();
      await route.fulfill({ response: answer, json: { ...await answer.json() as object, paired: true, running: true } });
    }));
    await phone.goto(`${origin}/settings/remote-access`);
    await phone.getByRole('switch', { name: guard.title }).click();
    await expect(phone.locator('[data-guard-just-on]')).toContainText(guard.justOn_one);
    await phone.getByRole('button', { name: guard.justOnDismiss, exact: true }).click();

    // He is anywhere in his Avibe; the card comes by itself.
    await phone.goto(`${origin}/`);
    const laptop = await knock();
    await expect(laptop.getByText(guard.wait.knownHow).first()).toBeVisible();
    await expect(card(phone)).toContainText(guard.card.title, { timeout: 15_000 });
    await press(phone, 'yes');
    await expect(card(phone)).toContainText(guard.card.letIn);
    // Nothing is pressed on the new device.
    await isIn(laptop);
    await expect(card(phone)).toHaveCount(0, { timeout: 10_000 });
    evidence.push({ id: 'BSMOKE-008', kind: 'positive', engine: 'chromium+webkit', status: 'passed', observed: { confirmed_device_lets_in: true } });
    await laptop.context().close();
  });

  test('a no keeps it out, and what was open meanwhile stays shut', async () => {
    const other = await knock();
    await expect(card(phone)).toBeVisible({ timeout: 15_000 });
    await press(phone, 'no');
    await expect(card(phone)).toContainText(guard.card.keptOut);
    await expect(waitPage(other, 'refused')).toBeVisible({ timeout: 15_000 });
    await expect(other.getByText(guard.wait.refused)).toBeVisible();
    expect(await mayRead(other)).toBe(401);
    // Opening the Avibe again only makes it ask again; and it can give up by itself.
    await other.goto(`${origin}/`);
    await expect(waitPage(other)).toBeVisible({ timeout: 30_000 });
    expect(await mayRead(other)).toBe(401);
    await other.getByRole('button', { name: guard.wait.signOut, exact: true }).click();
    await expect(other.getByText(guard.wait.left)).toBeVisible();
    evidence.push({ id: 'BSMOKE-008-NEG', kind: 'negative', engine: 'chromium+webkit', status: 'passed', observed: { refused_device_reads: 401 } });
    await other.context().close();
  });

  test('off again, a new device comes in by itself', async () => {
    await phone.goto(`${origin}/settings/remote-access`);
    await phone.getByRole('switch', { name: guard.title }).click();
    await expect(phone.getByRole('switch', { name: guard.title })).toHaveAttribute('aria-checked', 'false');
    const page = await open(stranger);
    await page.goto(`${origin}/`);
    await isIn(page);
    await page.context().close();
  });

  // Last, these two: an Agent may not answer at the computer, so they stand only where no Agent runs them, as in CI.
  test('without any confirmed device the terminal of the computer opens it', async () => {
    await phone.getByRole('switch', { name: guard.title }).click();
    await expect(phone.locator('[data-guard-just-on]')).toBeVisible();
    // The cookies of his only device at hand are cleared: to his Avibe he is new. No page stands open meanwhile: one that is
    // refused loads itself anew, and that would break off the visit below.
    await phone.goto('about:blank');
    await phone.context().clearCookies();
    await phone.goto(`${origin}/`);
    await expect(waitPage(phone)).toBeVisible({ timeout: 30_000 });
    await expect(phone.getByText(guard.wait.host, { exact: true })).toBeVisible();
    await expect(phone.getByText('vibe remote allow')).toBeVisible();
    expect(await harness.terminal('a', ['remote', 'allow'], 'yes')).toContain('It is let in.');
    await isIn(phone);
    evidence.push({ id: 'BSMOKE-009', kind: 'positive', engine: 'chromium', status: 'passed', observed: { terminal_lets_in: true } });
  });

  test('without any confirmed device the screen of the computer opens it', async ({ browser }) => {
    // The clock of the new device is two years ahead.
    const travelled = await knock((context) => context.clock.setSystemTime(Date.now() + 2 * 365 * 86_400_000));
    const screen = await open(browser);
    await screen.goto(`${atHome}/`);
    await expect(card(screen)).toContainText(guard.card.title, { timeout: 20_000 });
    await press(screen, 'yes');
    await expect(card(screen)).toContainText(guard.card.letIn);
    await isIn(travelled);
    evidence.push({ id: 'BSMOKE-010', kind: 'positive', engine: 'chromium+webkit', status: 'passed', observed: { screen_lets_in: true } });
    await screen.context().close();
    await assertZeroLoopbackViolations(harness, violations);
  });
});
