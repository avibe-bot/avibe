import { expect, test, type Page } from '../support/browserTest';
import en from '../../src/i18n/en.json' with { type: 'json' };
import { open, serveProduct } from './support';

// A page's file that fails to load once must not keep that page shut until the
// document reloads (src/lib/lazyPage.ts). Runs against the built app, whose
// pages are files of their own; every answer is synthetic.
const CHAT = /\/assets\/ChatPage-[^/]+\.js/;
const SESSION = 'page-file-fixture';

async function serveChat(page: Page) {
  await serveProduct(page);
  const session = {
    id: SESSION, title: 'Page file', agent_name: 'codex', agent_backend: 'codex',
    status: 'active', agent_status: 'idle', metadata: {}, scope_id: null, project_id: null,
  };
  const turn = {
    in_flight: false, foreground: 'idle', native_turn_started: false, pending_input_count: 0,
    background_activities: [], pending_activity_output_count: 0, connection: 'connected',
  };
  await page.route(`**/api/sessions/${SESSION}/**`, (route) => route.fulfill({ json: {} }));
  await page.route(`**/api/sessions/${SESSION}/bootstrap`, (route) => route.fulfill({ json: {
    session, capabilities: { can_chat: true },
    agents: [{ name: 'codex', backend: 'codex', enabled: true }], default_agent_name: 'codex',
    config: { ui: {} }, messages: [], queued: [], next_after_id: null, next_before_id: null,
    draft: { text: '', updated_at: null }, turn_state: turn,
  } }));
  await page.route(`**/api/sessions/${SESSION}`, (route) => route.fulfill({ json: session }));
  await page.route(`**/api/sessions/${SESSION}/turn-state`, (route) => route.fulfill({ json: turn }));
}

/** Fails every request for the file while `broken`, and counts them. */
async function breakFile(page: Page, file: RegExp) {
  const state = { broken: true, failures: 0 };
  await page.route(file, (route) => {
    if (!state.broken) return route.fallback();
    state.failures += 1;
    return route.fulfill({ status: 404, headers: { 'cache-control': 'no-store' }, body: '' });
  });
  return state;
}

/** Resolves once no further request for the file came for a while. */
async function settled(page: Page, state: { failures: number }) {
  await expect.poll(() => state.failures, { timeout: 20_000 }).toBeGreaterThan(0);
  let seen: number;
  do {
    seen = state.failures;
    await page.waitForTimeout(1_000);
  } while (state.failures !== seen);
}

// In-app navigation: a reload would hide the fault. The key is what a link's own navigation
// brings, and what clears a crashed page's card.
const go = (page: Page, path: string) => page.evaluate((to) => {
  window.history.pushState({ usr: null, key: `to:${to}:${performance.now()}`, idx: window.history.length }, '', to);
  window.dispatchEvent(new PopStateEvent('popstate'));
}, path);

const card = (page: Page) => page.getByText(en.errorBoundary.chunkLoadTitle);
const composer = (page: Page) => page.locator('main [contenteditable="true"]').last();
const noPrefetch = (page: Page) => page.addInitScript(() => {
  window.requestIdleCallback = () => 0;
  window.cancelIdleCallback = () => undefined;
});

test('a background download that failed leaves the page openable', async ({ page }) => {
  await serveChat(page);
  const chat = await breakFile(page, CHAT);
  await open(page, '/inbox');
  await settled(page, chat);
  chat.broken = false;

  await go(page, `/chat/${SESSION}`);
  await expect(composer(page)).toBeVisible();
  await expect(card(page)).toHaveCount(0);
});

test('a page whose file failed is fetched again the next time it is opened', async ({ page }) => {
  await serveChat(page);
  await noPrefetch(page);
  const chat = await breakFile(page, CHAT);
  await open(page, '/inbox');
  await expect(page.getByRole('heading', { name: en.workbench.inbox.title })).toBeVisible();
  await go(page, `/chat/${SESSION}`);
  await expect(card(page)).toBeVisible();
  chat.broken = false;

  await go(page, '/inbox');
  await expect(card(page)).toHaveCount(0);
  await go(page, `/chat/${SESSION}`);
  await expect(composer(page)).toBeVisible();
});

test('a file that is gone ends in the card without a loop, and its button loads the whole page', async ({ page }) => {
  await serveChat(page);
  await noPrefetch(page);
  const chat = await breakFile(page, CHAT);
  await open(page, '/inbox');
  await expect(page.getByRole('heading', { name: en.workbench.inbox.title })).toBeVisible();
  await go(page, `/chat/${SESSION}`);
  await expect(card(page)).toBeVisible();
  await settled(page, chat);
  // Two tries, each at most the preload, the fetch that undoes its failure, and the import.
  expect(chat.failures).toBeLessThanOrEqual(6);

  chat.broken = false;
  const document = page.waitForRequest((request) => request.resourceType() === 'document');
  await page.getByRole('button', { name: en.errorBoundary.reload }).click();
  await document;
  await expect(composer(page)).toBeVisible();
});

test('a reload while files are still on their way asks for none of them from the page it leaves', async ({ page }) => {
  await serveChat(page);
  const errors: string[] = [];
  // WebKit reports a fetch the reload cancelled as a page error; the app's own reads may be among them.
  page.on('pageerror', (error) => { if (error.message.includes('/assets/')) errors.push(error.message); });
  let hold = true;
  let held = 0;
  await page.route(CHAT, async (route) => {
    held += 1;
    if (hold) await new Promise((resolve) => { setTimeout(resolve, 3_000); });
    await route.fallback().catch(() => undefined);
  });
  await page.goto(`/chat/${SESSION}`, { waitUntil: 'commit' });
  await expect.poll(() => held).toBeGreaterThan(0);
  hold = false;
  await page.reload();
  await expect(composer(page)).toBeVisible();
  expect(errors).toEqual([]);
});

test('a page pressed while a reload hangs opens once that reload is given up, without the card', async ({ page, browserName }) => {
  test.skip(browserName !== 'webkit', 'only WebKit refuses a page its files while the next document is on its way');
  await serveChat(page);
  await noPrefetch(page);
  await open(page, '/inbox');
  await expect(page.getByRole('heading', { name: en.workbench.inbox.title })).toBeVisible();
  let asked = 0;
  await page.route((url) => url.pathname === '/', () => { asked += 1; });
  await page.evaluate(() => { setTimeout(() => window.location.assign('/'), 0); });
  await expect.poll(() => asked).toBe(1);

  // While the next document is on its way WebKit fails every import at once.
  await go(page, `/chat/${SESSION}`);
  await page.waitForTimeout(2_500);
  // Locators wait for the navigation to end; evaluate reads the page that is still here.
  expect(await page.evaluate(() => document.body.innerText)).not.toContain(en.errorBoundary.chunkLoadTitle);
  await page.evaluate(() => window.stop());
  await expect(composer(page)).toBeVisible();
  await expect(card(page)).toHaveCount(0);
});

test('Settings over a page opens again after its file failed once', async ({ page }) => {
  await serveChat(page);
  await noPrefetch(page);
  const settings = await breakFile(page, /\/assets\/settingsRoutePages-[^/]+\.js/);
  await open(page, '/inbox');
  await expect(page.getByRole('heading', { name: en.workbench.inbox.title })).toBeVisible();
  await page.locator('a[href="/settings/general"]').first().click();
  await expect(card(page)).toBeVisible();
  settings.broken = false;

  await page.goBack();
  await expect(card(page)).toHaveCount(0);
  await page.locator('a[href="/settings/general"]').first().click();
  await expect(page.locator('a[href="/settings/notifications"]').first()).toBeVisible();
  await expect(card(page)).toHaveCount(0);
});

test('a page whose words failed in the background opens with them, never with their keys', async ({ page }) => {
  await serveChat(page);
  const words = await breakFile(page, /\/assets\/inbox-[^/]+\.js/);
  await open(page, '/');
  await settled(page, words);
  words.broken = false;

  await go(page, '/inbox');
  await expect(page.getByRole('heading', { name: en.workbench.inbox.title })).toBeVisible();
  await expect(page.locator('main')).not.toContainText('workbench.inbox.');
});
