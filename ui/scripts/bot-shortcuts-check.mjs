// Run against the task-owned preview on :5213. All API data is local to the
// browser; no installed Desktop app, user profile or running Runtime is used.
import { mkdir } from 'node:fs/promises';
import { expect } from '@playwright/test';
import { launchSafeBrowser, assertSafePage } from './safe-browser.mjs';
import { serveProduct, ORIGIN, DESKTOP } from '../e2e/workbench-general/support.ts';

const shots = new URL('../e2e/.artifacts/bot-shortcuts/', import.meta.url).pathname;
await mkdir(shots, { recursive: true });
const bots = [
  { handle: 'main', display_name: 'Vibey', avatar: { kind: 'mascot' }, builtin: true },
  { handle: 'pm', display_name: 'PM', avatar: null, builtin: false },
  { handle: 'sre', display_name: '运维', avatar: null, builtin: false },
].map((bot) => ({ ...bot, role: '', agent_name: bot.handle, session_id: `ses_${bot.handle}` }));
const turnState = {
  in_flight: false, foreground: 'idle', native_turn_started: false, pending_input_count: 0,
  background_activities: [], pending_activity_output_count: 0, connection: 'connected',
};

async function fixture(page, lang, desktop = true, apple = true, ios = false) {
  const denied = await serveProduct(page, lang);
  await page.addInitScript(({ lang, desktop, apple, ios }) => {
    localStorage.setItem('i18nextLng', lang);
    Object.defineProperty(navigator, 'platform', { value: apple ? 'MacIntel' : 'Win32' });
    if (desktop) Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { value: true });
    if (ios) window.__AVIBE_BROWSER_ISOLATION__.setNativeMock({
      contract: 1, platform: 'ios', shellVersion: 'fixture', capabilities: {},
      on: () => () => {}, call: async () => null,
    });
    if (typeof AudioWorklet !== 'undefined') AudioWorklet.prototype.addModule = async () => undefined;
  }, { lang, desktop, apple, ios });
  await page.route('**/api/bots', (route) => route.fulfill({ json: { ok: true, bots } }));
  for (const bot of bots) {
    const session = {
      id: bot.session_id, title: bot.display_name, agent_name: bot.agent_name, agent_backend: 'codex',
      status: 'active', agent_status: 'idle', pinned: false, visibility: 'foreground',
      metadata: { kind: bot.builtin ? 'main' : 'bot' }, created_at: '2026-12-04T00:00:00Z',
    };
    let draft = { text: '', updated_at: null };
    await page.route(`**/api/sessions/${bot.session_id}/bootstrap`, (route) => route.fulfill({ json: {
      session, capabilities: { can_chat: true }, config: { ui: {} }, agents: [], default_agent_name: 'codex',
      messages: [], queued: [], next_after_id: null, next_before_id: null, draft, turn_state: turnState,
    } }));
    await page.route(`**/api/sessions/${bot.session_id}`, (route) => route.fulfill({ json: session }));
    await page.route(`**/api/sessions/${bot.session_id}/draft`, (route) => {
      if (route.request().method() !== 'GET') {
        draft = { text: route.request().postDataJSON()?.text ?? '', updated_at: new Date().toISOString() };
      }
      return route.fulfill({ json: { ok: true, draft } });
    });
    await page.route(`**/api/sessions/${bot.session_id}/mark-read`, (route) => route.fulfill({ json: { ok: true } }));
    await page.route(`**/api/sessions/${bot.session_id}/turn-state`, (route) => route.fulfill({ json: turnState }));
    await page.route(`**/api/sessions/${bot.session_id}/queue`, (route) => route.fulfill({ json: [] }));
    await page.route(`**/api/sessions/${bot.session_id}/activity**`, (route) => route.fulfill({ json: { groups: [] } }));
  }
  return denied;
}

for (const lang of ['en', 'zh']) {
  for (const theme of ['light', 'dark']) {
    const browser = await launchSafeBrowser({ contextOptions: { viewport: DESKTOP, colorScheme: theme } });
    try {
      const page = await browser.context.newPage();
      const denied = await fixture(page, lang);
      await page.goto(`${ORIGIN}/chat/ses_main?theme=${theme}`);
      const input = page.locator('main').getByRole('textbox').first();
      await expect(input).toBeVisible();
      await expect(input).toBeFocused();
      await input.fill('Keep this draft');
      await page.keyboard.press('Meta+Digit2');
      await expect(page).toHaveURL(/\/chat\/ses_pm/);
      await expect(input).toHaveAttribute('aria-label', /PM/);
      await expect(input).toBeFocused();
      await page.keyboard.press('Meta+Digit1');
      await expect(page).toHaveURL(/\/chat\/ses_main/);
      await expect(input).toHaveAttribute('aria-label', /Vibey/);
      await expect(input).toContainText('Keep this draft');
      await page.keyboard.down('Meta');
      await expect(page.locator('[data-bot-shortcut-number]')).toHaveCount(3);
      await assertSafePage(page);
      await page.screenshot({ path: `${shots}${lang}-${theme}-numbers.png` });
      await page.keyboard.up('Meta');
      await expect(page.locator('[data-bot-shortcut-number]')).toHaveCount(0);
      await expect(page.locator('[data-bot-hold-anchor="pm"]')).toHaveAttribute('title', 'PM ⌘2');
      await page.locator('[data-bot-handle="pm"]').hover();
      await expect(page.getByText('⌘2', { exact: true })).toBeVisible({ timeout: 8_000 });
      await page.goto(`${ORIGIN}/settings/shortcuts?theme=${theme}`);
      await expect(page.getByText(lang === 'en' ? 'Built-in shortcuts' : '内置快捷键', { exact: true })).toBeVisible();
      await assertSafePage(page);
      await page.screenshot({ path: `${shots}${lang}-${theme}-settings.png` });
      console.log(`${lang}/${theme}: navigation, focus, draft, numbers, tooltip, settings passed; ${denied.length} unrelated requests safely refused`);
    } finally {
      await browser.close();
    }
  }
}

for (const desktop of [false, true]) {
  const browser = await launchSafeBrowser({ contextOptions: { viewport: DESKTOP } });
  try {
    const page = await browser.context.newPage();
    await fixture(page, 'en', desktop, false);
    await page.goto(`${ORIGIN}/chat/ses_main`);
    await expect(page.locator('main').getByRole('textbox').first()).toBeVisible();
    await page.keyboard.press('Control+Digit2');
    if (desktop) await expect(page).toHaveURL(/\/chat\/ses_pm/);
    else await expect(page).toHaveURL(/\/chat\/ses_main/);
    console.log(`${desktop ? 'Windows Desktop' : 'Web'}: scope check passed`);
  } finally {
    await browser.close();
  }
}
for (const lang of ['en', 'zh']) {
  for (const host of ['web', 'ios']) {
    const browser = await launchSafeBrowser({ contextOptions: { viewport: DESKTOP, colorScheme: 'light' } });
    try {
      const page = await browser.context.newPage();
      await fixture(page, lang, false, true, host === 'ios');
      await page.goto(`${ORIGIN}/chat/ses_main`);
      await expect(page.locator('main').getByRole('textbox').first()).toBeVisible();
      await page.keyboard.press('Meta+Digit2');
      await expect(page).toHaveURL(/\/chat\/ses_main/);
      await page.goto(`${ORIGIN}/settings/shortcuts?theme=light`);
      await expect(page.getByRole('heading', { name: lang === 'en' ? 'Shortcuts' : '快捷键', exact: true })).toBeVisible();
      await expect(page.getByText(lang === 'en' ? 'Built-in shortcuts' : '内置快捷键', { exact: true })).toHaveCount(0);
      await assertSafePage(page);
      await page.screenshot({ path: `${shots}${lang}-${host}-settings.png` });
      console.log(`${lang}/${host}: no Bot navigation or built-in section; screenshot captured`);
    } finally {
      await browser.close();
    }
  }
}
console.log(`Screenshots: ${shots}`);
