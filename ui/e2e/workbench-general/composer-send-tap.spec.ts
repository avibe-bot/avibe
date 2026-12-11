import { expect, test, type Page } from '../support/browserTest';
import en from '../../src/i18n/en.json' with { type: 'json' };
import { open, serveProduct } from './support';

// iPhone 18 Pro Max portrait geometry (440x956) and docked soft keyboard (~347pt -> 609pt).
const IPHONE_FULL = { width: 440, height: 956 };
const IPHONE_SHRUNK = { width: 440, height: 609 };
const SAMPLE_LINE = 'Hello! Please reply with code 123456.';

type Surface = 'member-home' | 'owner-home' | 'chat';

const MEMBER_SESSION = {
  remote: true,
  authenticated: true,
  authorization_state: 'current',
  instance_kind: 'organization',
  instance_role: 'member',
  email: 'demo@avibe.bot',
  capabilities: {
    can_chat: true,
    can_use_agents: true,
    can_use_skills: true,
    can_use_vault_secrets: true,
    can_use_show_pages: true,
    can_read_instance: false,
    can_manage_instance: false,
    is_instance_owner: false,
    can_create_project: true,
  },
};

const MEMBER_PROJECTS = {
  projects: [
    {
      id: 'proj-mem',
      scope_id: 'scope-mem',
      display_name: 'mem',
      folder_path: '/fixture/mem',
      created_at: '2026-01-01T00:00:00Z',
      last_active_at: '2026-12-11T10:00:00Z',
      archived: false,
      capabilities: { can_chat: true, has_folder: true },
    },
    {
      id: 'proj-play',
      scope_id: 'scope-play',
      display_name: 'play',
      folder_path: '/fixture/play',
      created_at: '2026-01-01T00:00:00Z',
      last_active_at: '2026-12-11T09:00:00Z',
      archived: false,
      capabilities: { can_chat: true, has_folder: true },
    },
    {
      id: 'proj-work',
      scope_id: 'scope-work',
      display_name: 'work',
      folder_path: '/fixture/work',
      created_at: '2026-01-01T00:00:00Z',
      last_active_at: '2026-12-11T08:00:00Z',
      archived: false,
      capabilities: { can_chat: true, has_folder: true },
    },
  ],
  sessions: {},
};

const CHAT_SESSION = {
  id: 'ses_demo_chat',
  scope_id: 'scope-mem',
  project_id: 'proj-mem',
  title: 'Demo conversation',
  status: 'active',
  agent_name: 'codex',
  agent_backend: 'codex',
  model: null,
  reasoning_effort: null,
  created_at: '2026-12-11T10:00:00Z',
  updated_at: '2026-12-11T10:05:00Z',
  metadata: {},
};

const CHAT_MESSAGES = [
  {
    id: 'msg_1',
    scope_id: 'scope-mem',
    session_id: 'ses_demo_chat',
    platform: 'avibe',
    author: 'user',
    type: 'user',
    source: 'user',
    text: 'Can you check the deployment status?',
    content: {},
    metadata: {},
    created_at: '2026-12-11T10:00:00Z',
    updated_at: '2026-12-11T10:00:00Z',
  },
];

async function installNativeKeyboardEnv(page: Page) {
  await page.addInitScript(() => {
    try {
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: {
          writeText: async () => undefined,
          readText: async () => '',
          write: async () => undefined,
          read: async () => [],
        },
      });
    } catch {
      // Ignore if already locked.
    }
    try {
      document.execCommand = () => false;
    } catch {
      // Ignore if already locked.
    }

    const viewport = Object.assign(new EventTarget(), {
      height: window.innerHeight,
      width: window.innerWidth,
      offsetTop: 0,
      offsetLeft: 0,
      pageTop: 0,
      pageLeft: 0,
      scale: 1,
    });
    Object.defineProperty(window, 'visualViewport', { configurable: true, value: viewport });
    Object.defineProperty(navigator, 'maxTouchPoints', { configurable: true, get: () => 5 });
    Object.defineProperty(window, 'avibeNative', {
      configurable: true,
      value: {
        contract: 1,
        platform: 'ios',
        shellVersion: '85.1',
        capabilities: { keyboardResizesViewport: 1 },
        call: async () => null,
        on: () => () => undefined,
      },
    });
    (window as unknown as {
      __setViewport: (height: number, offsetTop?: number) => void;
    }).__setViewport = (height, offsetTop = 0) => {
      viewport.height = height;
      viewport.width = window.innerWidth;
      viewport.offsetTop = offsetTop;
      viewport.dispatchEvent(new Event('resize'));
      window.dispatchEvent(new Event('resize'));
    };
  });
}

async function setViewportHeight(page: Page, height: number) {
  await page.setViewportSize({ width: IPHONE_FULL.width, height });
  await page.evaluate((nextHeight) => {
    (window as unknown as { __setViewport: (h: number, offsetTop?: number) => void }).__setViewport(nextHeight, 0);
  }, height);
  await page.evaluate(() => new Promise<void>((resolve) => {
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
  }));
}

async function setupSurfaceWithSendCapture(page: Page, surface: Surface) {
  const sendCalls: Array<{ url: string; body: unknown }> = [];
  const denied = await serveProduct(page, 'en');

  await page.route('**/api/asr/status**', (route) =>
    route.fulfill({ json: { available: true, max_file_bytes: 26214400 } }));

  if (surface === 'member-home') {
    await page.route('**/api/session', (route) => route.fulfill({ json: MEMBER_SESSION }));
    await page.route('**/api/bots', (route) => route.fulfill({ json: { ok: true, bots: [] } }));
    await page.route('**/api/projects**', (route) => route.fulfill({ json: MEMBER_PROJECTS }));
    await page.route('**/api/workbench/projects-bootstrap**', (route) => route.fulfill({ json: MEMBER_PROJECTS }));
    // MemberHome creates a new session then posts its first message.
    await page.route('**/api/sessions', async (route) => {
      if (route.request().method() !== 'POST') return route.fallback();
      return route.fulfill({
        status: 200,
        json: { ...CHAT_SESSION, id: 'ses_created_member' },
      });
    });
    await page.route('**/api/sessions/ses_created_member/messages', async (route) => {
      if (route.request().method() !== 'POST') return route.fallback();
      sendCalls.push({ url: route.request().url(), body: route.request().postDataJSON() });
      return route.fulfill({ status: 200, json: { ok: true, id: 'msg_sent_1' } });
    });
    await page.route('**/api/sessions/ses_created_member/bootstrap**', (route) => route.fulfill({
      json: {
        session: { ...CHAT_SESSION, id: 'ses_created_member' },
        capabilities: { can_chat: true },
        agents: [{ name: 'codex', backend: 'codex', enabled: true }],
        default_agent_name: 'codex',
        config: { version: 'v2', mode: 'local', ui: {}, agents: { codex: { enabled: true } }, language: 'en' },
        messages: [],
        next_after_id: null,
        next_before_id: null,
        queued: [],
        draft: { text: '', updated_at: null },
        turn_state: { in_flight: false, foreground: 'idle', native_turn_started: false, pending_input_count: 0, background_activities: [], pending_activity_output_count: 0, connection: 'connected' },
        unread_count: 0,
        first_unread_message_id: null,
      },
    }));
  } else if (surface === 'owner-home') {
    await page.route('**/api/sessions/ses_main', (route) => route.fulfill({
      json: { ok: true, session: { ...CHAT_SESSION, id: 'ses_main', title: null, agent_name: 'main' } },
    }));
    await page.route('**/api/sessions/ses_main/messages', async (route) => {
      if (route.request().method() !== 'POST') return route.fallback();
      sendCalls.push({ url: route.request().url(), body: route.request().postDataJSON() });
      return route.fulfill({ status: 200, json: { ok: true, id: 'msg_sent_main' } });
    });
    await page.route('**/api/sessions/ses_main/bootstrap**', (route) => route.fulfill({
      json: {
        session: { ...CHAT_SESSION, id: 'ses_main', title: null, agent_name: 'main' },
        capabilities: { can_chat: true },
        agents: [{ name: 'codex', backend: 'codex', enabled: true }],
        default_agent_name: 'codex',
        config: { version: 'v2', mode: 'local', ui: {}, agents: { codex: { enabled: true } }, language: 'en' },
        messages: [],
        next_after_id: null,
        next_before_id: null,
        queued: [],
        draft: { text: '', updated_at: null },
        turn_state: { in_flight: false, foreground: 'idle', native_turn_started: false, pending_input_count: 0, background_activities: [], pending_activity_output_count: 0, connection: 'connected' },
        unread_count: 0,
        first_unread_message_id: null,
      },
    }));
  } else if (surface === 'chat') {
    await page.route('**/api/sessions/ses_demo_chat/bootstrap**', (route) => route.fulfill({
      json: {
        session: CHAT_SESSION,
        capabilities: { can_chat: true },
        agents: [{ name: 'codex', backend: 'codex', enabled: true }],
        default_agent_name: 'codex',
        config: { version: 'v2', mode: 'local', ui: {}, agents: { codex: { enabled: true } }, language: 'en' },
        messages: CHAT_MESSAGES,
        next_after_id: null,
        next_before_id: null,
        queued: [],
        draft: { text: '', updated_at: null },
        turn_state: { in_flight: false, foreground: 'idle', native_turn_started: false, pending_input_count: 0, background_activities: [], pending_activity_output_count: 0, connection: 'connected' },
        unread_count: 0,
        first_unread_message_id: null,
      },
    }));
    await page.route('**/api/sessions/ses_demo_chat/turn-state**', (route) => route.fulfill({
      json: { in_flight: false, foreground: 'idle', native_turn_started: false, pending_input_count: 0, background_activities: [], pending_activity_output_count: 0, connection: 'connected' },
    }));
    await page.route('**/api/sessions/ses_demo_chat/activity**', (route) => route.fulfill({ json: { groups: [] } }));
    await page.route('**/api/sessions/ses_demo_chat/messages**', async (route) => {
      if (route.request().method() === 'POST') {
        sendCalls.push({ url: route.request().url(), body: route.request().postDataJSON() });
        return route.fulfill({ status: 200, json: { ok: true, id: 'msg_sent_chat' } });
      }
      return route.fulfill({ json: { ok: true, messages: CHAT_MESSAGES } });
    });
    await page.route('**/api/sessions/ses_demo_chat', (route) => route.fulfill({
      json: { ...CHAT_SESSION, capabilities: { can_chat: true } },
    }));
  }

  return { sendCalls, denied };
}

/**
 * Mouse press-hold-release on a composer action button while the soft keyboard
 * is up:
 * 1. Press down at button center (`pointerdown` + `mousedown`), then wait two
 *    animation frames before releasing.
 * 2. Without `onMouseDown` `preventDefault()`, pressing a `<button>` blurs the
 *    focused input before release, letting `HomeLayout` release its held height
 *    and shift the button out from under the pointer so `mouseup`/`click` misses.
 */
async function performMousePressHoldRelease(page: Page, selector: string) {
  const box = await page.locator(selector).boundingBox();
  if (!box) throw new Error(`Missing target ${selector}`);
  const x = box.x + box.width / 2;
  const y = box.y + box.height / 2;

  const beforeHeadingTop = await page.evaluate(() => {
    const h = document.querySelector('h1');
    return h ? h.getBoundingClientRect().top : null;
  });

  // Press down at the button center (pointerdown + mousedown).
  await page.mouse.move(x, y);
  await page.mouse.down();
  // Give React/layout two animation frames to react if press caused blur/reflow.
  await page.evaluate(() => new Promise<void>((resolve) => {
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
  }));

  const midTapState = await page.evaluate((sel) => {
    const h = document.querySelector('h1');
    const btn = document.querySelector<HTMLElement>(sel);
    const active = document.activeElement;
    return {
      headingTop: h ? h.getBoundingClientRect().top : null,
      btnTop: btn ? btn.getBoundingClientRect().top : null,
      activeTag: active?.tagName ?? null,
      activeEditable: active instanceof HTMLElement && (active.tagName === 'TEXTAREA' || active.isContentEditable),
    };
  }, selector);

  // Release at the exact same coordinates: if the button shifted away while
  // pressed, mouseup lands on a different element and click does NOT fire.
  await page.mouse.up();

  return { beforeHeadingTop, beforeBtnTop: box.y, midTapState };
}

test.describe('single tap on Send while soft keyboard is open sends immediately', () => {
  for (const surface of ['member-home', 'owner-home', 'chat'] as const) {
    test(`${surface}: mouse press-hold-release on Send with keyboard up sends once without shifting layout`, async ({ page }) => {
      const { sendCalls, denied } = await setupSurfaceWithSendCapture(page, surface);
      await page.setViewportSize(IPHONE_FULL);
      await installNativeKeyboardEnv(page);

      const routePath = surface === 'chat' ? '/chat/ses_demo_chat' : '/';
      await open(page, routePath, { theme: 'light', lang: 'en' });
      await setViewportHeight(page, IPHONE_FULL.height);

      const input = surface === 'chat'
        ? page.locator('[data-composer-root] [contenteditable="true"]')
        : page.locator('[data-composer-root] textarea');
      await expect(input).toBeVisible();
      await input.tap();
      await expect(input).toBeFocused();
      await page.keyboard.type(SAMPLE_LINE);

      // Shrink viewport to 440x609 (docked soft keyboard) and wait for composer to settle above it.
      await setViewportHeight(page, IPHONE_SHRUNK.height);
      const sendSelector = `[data-composer-root] button[aria-label="${en.chat.compose.send}"]`;
      await expect.poll(async () => {
        const box = await page.locator(sendSelector).boundingBox();
        return box !== null && box.y + box.height <= IPHONE_SHRUNK.height + 1;
      }).toBe(true);

      const { beforeHeadingTop, beforeBtnTop, midTapState } = await performMousePressHoldRelease(page, sendSelector);

      // Wait for the POST and settle briefly so duplicate sends also fail.
      await expect.poll(() => sendCalls.length, { timeout: 1500 }).toBe(1);
      await page.waitForTimeout(250);
      expect(sendCalls).toHaveLength(1);

      // Pressing Send must NOT steal focus from the input before release, and
      // Home/Send must NOT shift vertically during the press (> 1px).
      expect(midTapState.activeEditable).toBe(true);
      if (midTapState.btnTop !== null) {
        expect(Math.abs(midTapState.btnTop - beforeBtnTop)).toBeLessThanOrEqual(1);
      }
      if (surface !== 'chat' && beforeHeadingTop !== null && midTapState.headingTop !== null) {
        expect(Math.abs(midTapState.headingTop - beforeHeadingTop)).toBeLessThanOrEqual(1);
      }
      expect(denied).toEqual([]);
    });
  }

  for (const surface of ['member-home', 'owner-home', 'chat'] as const) {
    test(`${surface}: real touch tap() on Send with keyboard up sends once without shifting layout`, async ({ page }) => {
      const { sendCalls, denied } = await setupSurfaceWithSendCapture(page, surface);
      await page.setViewportSize(IPHONE_FULL);
      await installNativeKeyboardEnv(page);

      const routePath = surface === 'chat' ? '/chat/ses_demo_chat' : '/';
      await open(page, routePath, { theme: 'light', lang: 'en' });
      await setViewportHeight(page, IPHONE_FULL.height);

      const input = surface === 'chat'
        ? page.locator('[data-composer-root] [contenteditable="true"]')
        : page.locator('[data-composer-root] textarea');
      await expect(input).toBeVisible();
      await input.tap();
      await expect(input).toBeFocused();
      await page.keyboard.type(SAMPLE_LINE);

      await setViewportHeight(page, IPHONE_SHRUNK.height);
      const sendSelector = `[data-composer-root] button[aria-label="${en.chat.compose.send}"]`;
      const sendButton = page.locator(sendSelector);
      await expect.poll(async () => {
        const box = await sendButton.boundingBox();
        return box !== null && box.y + box.height <= IPHONE_SHRUNK.height + 1;
      }).toBe(true);

      // Snapshot heading & Send button Y before tap and again in a capture
      // click listener (before submit() blurs/navigates) to verify <= 1px shift.
      const before = await page.evaluate((sel) => {
        const h = document.querySelector('h1');
        const btn = document.querySelector<HTMLElement>(sel);
        const state = {
          atClickHeadingTop: null as number | null,
          atClickBtnTop: null as number | null,
          atClickEditable: false,
        };
        (window as unknown as { __tapClickMetrics?: typeof state }).__tapClickMetrics = state;
        btn?.addEventListener('click', () => {
          const curH = document.querySelector('h1');
          const curBtn = document.querySelector<HTMLElement>(sel);
          const active = document.activeElement;
          state.atClickHeadingTop = curH ? curH.getBoundingClientRect().top : null;
          state.atClickBtnTop = curBtn ? curBtn.getBoundingClientRect().top : null;
          state.atClickEditable = active instanceof HTMLElement
            && (active.tagName === 'TEXTAREA' || active.isContentEditable);
        }, { capture: true, once: true });
        return {
          headingTop: h ? h.getBoundingClientRect().top : null,
          btnTop: btn ? btn.getBoundingClientRect().top : null,
        };
      }, sendSelector);

      await sendButton.tap();
      await expect.poll(() => sendCalls.length, { timeout: 1500 }).toBe(1);
      await page.waitForTimeout(250);
      expect(sendCalls).toHaveLength(1);

      const atClick = await page.evaluate(() => (
        window as unknown as {
          __tapClickMetrics?: {
            atClickHeadingTop: number | null;
            atClickBtnTop: number | null;
            atClickEditable: boolean;
          };
        }
      ).__tapClickMetrics);
      expect(atClick?.atClickEditable).toBe(true);
      if (before.btnTop !== null && atClick?.atClickBtnTop != null) {
        expect(Math.abs(atClick.atClickBtnTop - before.btnTop)).toBeLessThanOrEqual(1);
      }
      if (surface !== 'chat' && before.headingTop !== null && atClick?.atClickHeadingTop != null) {
        expect(Math.abs(atClick.atClickHeadingTop - before.headingTop)).toBeLessThanOrEqual(1);
      }
      expect(denied).toEqual([]);
    });
  }

  test('member-home: first tap on Attach, Voice, and Agent chooser with keyboard up lands without shifting Home', async ({ page }) => {
    const { denied } = await setupSurfaceWithSendCapture(page, 'member-home');
    await page.setViewportSize(IPHONE_FULL);
    await installNativeKeyboardEnv(page);

    await open(page, '/', { theme: 'light', lang: 'en' });
    await setViewportHeight(page, IPHONE_FULL.height);

    const input = page.locator('[data-composer-root] textarea');
    await expect(input).toBeVisible();
    await input.tap();
    await expect(input).toBeFocused();
    await page.keyboard.type(SAMPLE_LINE);

    await setViewportHeight(page, IPHONE_SHRUNK.height);

    const attachSelector = `[data-composer-root] button[aria-label="${en.chat.compose.attach}"]`;
    const voiceSelector = `[data-composer-root] button[aria-label="${en.chat.compose.voice}"]`;
    const agentSelector = '[data-composer-root] button[aria-haspopup="dialog"]';

    await expect(page.locator(attachSelector)).toBeVisible();
    await expect(page.locator(voiceSelector)).toBeVisible();
    await expect(page.locator(agentSelector)).toBeVisible();

    // 1. Attach (+): spy on hidden file input click without opening a native OS dialog.
    await page.evaluate(() => {
      (window as unknown as { __attachClicks: number }).__attachClicks = 0;
      const fileInput = document.querySelector<HTMLInputElement>('[data-composer-root] input[type="file"]');
      if (fileInput) {
        fileInput.addEventListener('click', (event) => {
          event.preventDefault();
          (window as unknown as { __attachClicks: number }).__attachClicks += 1;
        });
      }
    });
    const attachTap = await performMousePressHoldRelease(page, attachSelector);
    expect(attachTap.midTapState.activeEditable).toBe(true);
    expect(Math.abs((attachTap.midTapState.headingTop ?? 0) - (attachTap.beforeHeadingTop ?? 0))).toBeLessThanOrEqual(1);
    await expect.poll(() => page.evaluate(() => (window as unknown as { __attachClicks: number }).__attachClicks)).toBe(1);

    // 2. Voice (mic): observe click landing without losing focus or shifting Home mid-tap.
    await page.evaluate((sel) => {
      (window as unknown as { __voiceClicks: number }).__voiceClicks = 0;
      const btn = document.querySelector<HTMLButtonElement>(sel);
      if (btn) {
        btn.addEventListener('click', (event) => {
          event.stopImmediatePropagation();
          event.preventDefault();
          (window as unknown as { __voiceClicks: number }).__voiceClicks += 1;
        }, true);
      }
    }, voiceSelector);
    const voiceTap = await performMousePressHoldRelease(page, voiceSelector);
    expect(voiceTap.midTapState.activeEditable).toBe(true);
    expect(Math.abs((voiceTap.midTapState.headingTop ?? 0) - (voiceTap.beforeHeadingTop ?? 0))).toBeLessThanOrEqual(1);
    await expect.poll(() => page.evaluate(() => (window as unknown as { __voiceClicks: number }).__voiceClicks)).toBe(1);

    // 3. Agent chooser: first tap keeps Home steady mid-tap and opens the picker on first tap.
    const agentTap = await performMousePressHoldRelease(page, agentSelector);
    expect(agentTap.midTapState.activeEditable).toBe(true);
    expect(Math.abs((agentTap.midTapState.headingTop ?? 0) - (agentTap.beforeHeadingTop ?? 0))).toBeLessThanOrEqual(1);
    await expect(page.getByRole('dialog')).toBeVisible();

    expect(denied).toEqual([]);
  });
});
