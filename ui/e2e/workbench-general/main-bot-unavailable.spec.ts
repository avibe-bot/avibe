import { expect, test, type Page } from '../support/browserTest';

import { DESKTOP, NARROW, open, serveProduct, type Lang } from './support';

const MAIN = {
  handle: 'main',
  display_name: '',
  avatar: { kind: 'mascot' },
  role: "The user's main Bot and first point of contact.",
  agent_name: 'main',
  session_id: 'ses_main',
  builtin: true,
  hide_details: true,
};

const CSO = {
  handle: 'cso',
  display_name: 'Security Lead',
  avatar: { kind: 'emoji', emoji: '🛡️', hue: 200 },
  role: 'Dependency and permission audits',
  agent_name: 'cso',
  session_id: 'ses_cso',
  builtin: false,
  hide_details: true,
};

const PM = {
  handle: 'pm',
  display_name: 'Product Lead',
  avatar: { kind: 'emoji', emoji: '🧭', hue: 42 },
  role: 'Owns the backlog and its priorities',
  agent_name: 'pm',
  session_id: 'ses_pm',
  builtin: false,
  hide_details: true,
};

const CSO_SESSION = {
  id: 'ses_cso',
  scope_id: null,
  project_id: null,
  title: CSO.display_name,
  agent_id: 'agt-cso',
  agent_name: 'cso',
  agent_backend: 'vibey',
  agent_variant: 'vibey',
  model: 'gpt-6-astra',
  reasoning_effort: 'high',
  speed: null,
  status: 'active',
  agent_status: 'idle',
  pinned: false,
  visibility: 'foreground',
  workdir: '/fixture/.avibe/bots/cso',
  native_session_id: null,
  metadata: { kind: 'bot' },
  created_at: '2026-11-01T00:00:00Z',
  updated_at: '2026-11-01T07:00:00Z',
};

const TURN_STATE = {
  in_flight: false,
  foreground: 'idle',
  native_turn_started: false,
  pending_input_count: 0,
  background_activities: [],
  pending_activity_output_count: 0,
  connection: 'connected',
};

async function serveUnavailableMain(
  page: Page,
  lang: Lang,
  code: 'main_session_invalid' | 'main_session_archived',
) {
  const denied = await serveProduct(page, lang);
  const bots = code === 'main_session_invalid' ? [MAIN, CSO, PM] : [CSO, PM];
  await page.route('**/api/version**', (route) =>
    route.fulfill({ json: { current: '3.2.13', latest: '3.2.13', has_update: false, error: null } }),
  );
  await page.route('**/api/bots', (route) =>
    route.fulfill({
      json: { ok: true, bots, limit: { count: 2, max: 8 }, main_bot_unavailable: code },
    }),
  );
  await page.route('**/api/sessions/main', (route) =>
    route.fulfill({
      status: 409,
      json: { ok: false, error: { code, message: code } },
    }),
  );
  await page.route('**/api/sessions/ses_cso', (route) => route.fulfill({ json: CSO_SESSION }));
  await page.route('**/api/sessions/ses_pm', (route) =>
    route.fulfill({ json: { ...CSO_SESSION, id: 'ses_pm', title: PM.display_name, agent_name: 'pm' } }),
  );
  await page.route('**/api/sessions/ses_cso/bootstrap', (route) =>
    route.fulfill({
      json: {
        session: CSO_SESSION,
        capabilities: { can_chat: true },
        agents: [],
        default_agent_name: 'vibey',
        config: { ui: {} },
        messages: [],
        queued: [],
        next_after_id: null,
        next_before_id: null,
        draft: { text: '', updated_at: null },
        turn_state: TURN_STATE,
      },
    }),
  );
  await page.route('**/api/sessions/ses_cso/turn-state', (route) => route.fulfill({ json: TURN_STATE }));
  return denied;
}

test('main_session_invalid shows the home line + feedback button, prefills NewSessionSheet without sending, disables the main strip slot, and keeps other Bots openable', async ({ page }) => {
  await page.setViewportSize(DESKTOP);
  const denied = await serveUnavailableMain(page, 'en', 'main_session_invalid');
  await open(page, '/', { lang: 'en' });

  const line = page.locator('main p');
  await expect(line).toHaveText("The main Bot's data is damaged.");
  await expect(page.locator('main [role="status"]')).toHaveCount(0);
  await expect(page.locator('main textarea')).toHaveCount(0);
  await expect(page.locator('main a')).toHaveCount(0);

  const feedbackButton = page.locator('main').getByRole('button', { name: 'Send feedback' });
  await expect(feedbackButton).toBeVisible();
  await feedbackButton.click();

  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();
  await expect(dialog.locator('textarea')).toHaveValue(
    "Please report this problem to Avibe: the main Bot's data is damaged (code main_session_invalid, version 3.2.13).",
  );
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();

  const mainSlot = page.locator('[data-bot-handle="main"] button');
  await expect(mainSlot).toBeDisabled();

  const csoSlot = page.locator('[data-bot-handle="cso"] button');
  await expect(csoSlot).toBeEnabled();
  await csoSlot.click();
  await expect(page).toHaveURL(/\/chat\/ses_cso$/);
  expect(denied).toEqual([]);
});

test('main_session_archived shows the zh line + feedback button, prefills zh draft, omits main from the strip, and drops the phone main-Bot tab center', async ({ page }) => {
  await page.setViewportSize(NARROW);
  const denied = await serveUnavailableMain(page, 'zh', 'main_session_archived');
  await open(page, '/', { lang: 'zh' });

  const line = page.locator('main p');
  await expect(line).toHaveText('主伙伴的数据损坏了。');
  await expect(page.locator('main [role="status"]')).toHaveCount(0);
  await expect(page.locator('main textarea')).toHaveCount(0);
  await expect(page.getByTestId('mobile-tab-bar-new-chat')).toBeVisible();
  await expect(page.locator('[data-bot-handle="main"]')).toHaveCount(0);

  const feedbackButton = page.locator('main').getByRole('button', { name: '反馈问题' });
  await expect(feedbackButton).toBeVisible();
  await feedbackButton.click();

  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();
  await expect(dialog.locator('textarea')).toHaveValue(
    '帮我向 Avibe 反馈这个问题：主伙伴的数据损坏了（代码 main_session_archived，版本 3.2.13）。',
  );
  expect(denied).toEqual([]);
});
