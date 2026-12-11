import { expect, test, type Page } from '../support/browserTest';
import en from '../../src/i18n/en.json' with { type: 'json' };
import { open, serveProduct } from './support';

// iPhone 18 Pro Max portrait geometry (440x956) and its soft-keyboard height
// (~347pt docked keyboard -> 609pt visible viewport height).
const IPHONE_FULL = { width: 440, height: 956 };
const KEYBOARD_HEIGHT = 347;
const IPHONE_SHRUNK = { width: 440, height: IPHONE_FULL.height - KEYBOARD_HEIGHT }; // 609
const SAMPLE_LINE = 'Hello! Please reply with code 123456.';

type Surface = 'member-home' | 'owner-home' | 'chat';
type ViewportMode = 'native-resize' | 'safari-visual-viewport' | 'browser-resize';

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
  {
    id: 'msg_2',
    scope_id: 'scope-mem',
    session_id: 'ses_demo_chat',
    platform: 'avibe',
    author: 'agent',
    type: 'result',
    source: 'agent',
    text: 'Everything is healthy and running on the latest stable build.',
    content: {},
    metadata: {},
    created_at: '2026-12-11T10:01:00Z',
    updated_at: '2026-12-11T10:01:00Z',
  },
];

async function installKeyboardEnv(page: Page, mode: ViewportMode) {
  await page.addInitScript(({ isNative }) => {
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
    if (isNative) {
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
    }
    (window as unknown as {
      __setViewport: (height: number, offsetTop?: number) => void;
    }).__setViewport = (height, offsetTop = 0) => {
      viewport.height = height;
      viewport.width = window.innerWidth;
      viewport.offsetTop = offsetTop;
      viewport.dispatchEvent(new Event('resize'));
      window.dispatchEvent(new Event('resize'));
    };
  }, { isNative: mode === 'native-resize' });
}

async function setupSurface(page: Page, surface: Surface) {
  const denied = await serveProduct(page, 'en');
  await page.route('**/api/asr/status**', (route) =>
    route.fulfill({ json: { available: true, max_file_bytes: 26214400 } }));

  if (surface === 'member-home') {
    await page.route('**/api/session', (route) => route.fulfill({ json: MEMBER_SESSION }));
    await page.route('**/api/bots', (route) => route.fulfill({ json: { ok: true, bots: [] } }));
    await page.route('**/api/projects**', (route) => route.fulfill({ json: MEMBER_PROJECTS }));
    await page.route('**/api/workbench/projects-bootstrap**', (route) => route.fulfill({ json: MEMBER_PROJECTS }));
  } else if (surface === 'owner-home') {
    await page.route('**/api/sessions/ses_main', (route) => route.fulfill({
      json: { ok: true, session: { ...CHAT_SESSION, id: 'ses_main', title: null, agent_name: 'main' } },
    }));
  } else if (surface === 'chat') {
    await page.route('**/api/sessions/ses_demo_chat/bootstrap**', (route) => route.fulfill({
      json: {
        session: CHAT_SESSION,
        capabilities: { can_chat: true },
        agents: [
          { name: 'codex', backend: 'codex', enabled: true },
          { name: 'claude', backend: 'claude', enabled: true },
        ],
        default_agent_name: 'codex',
        config: {
          version: 'v2',
          mode: 'local',
          ui: {},
          agents: {
            codex: { enabled: true, cli_path: 'codex' },
            claude: { enabled: true, cli_path: 'claude' },
          },
          language: 'en',
        },
        messages: CHAT_MESSAGES,
        next_after_id: null,
        next_before_id: null,
        queued: [],
        draft: { text: '', updated_at: null },
        turn_state: {
          in_flight: false,
          foreground: 'idle',
          native_turn_started: false,
          pending_input_count: 0,
          background_activities: [],
          pending_activity_output_count: 0,
          connection: 'connected',
        },
        unread_count: 0,
        first_unread_message_id: null,
      },
    }));
    await page.route('**/api/sessions/ses_demo_chat/turn-state**', (route) => route.fulfill({
      json: {
        in_flight: false,
        foreground: 'idle',
        native_turn_started: false,
        pending_input_count: 0,
        background_activities: [],
        pending_activity_output_count: 0,
        connection: 'connected',
      },
    }));
    await page.route('**/api/sessions/ses_demo_chat/activity**', (route) => route.fulfill({
      json: { groups: [] },
    }));
    await page.route('**/api/sessions/ses_demo_chat/messages**', (route) => route.fulfill({
      json: { ok: true, messages: CHAT_MESSAGES },
    }));
    await page.route('**/api/sessions/ses_demo_chat', (route) => route.fulfill({
      json: { ...CHAT_SESSION, capabilities: { can_chat: true } },
    }));
  }
  return denied;
}

async function setSimulatedViewport(page: Page, height: number, mode: ViewportMode, offsetTop = 0) {
  if (mode === 'native-resize' || mode === 'browser-resize') {
    await page.setViewportSize({ width: IPHONE_FULL.width, height });
  }
  await page.evaluate(({ nextHeight, nextOffsetTop }) => {
    (window as unknown as { __setViewport: (h: number, offsetTop?: number) => void }).__setViewport(nextHeight, nextOffsetTop);
  }, { nextHeight: height, nextOffsetTop: offsetTop });
  await page.evaluate(() => new Promise<void>((resolve) => {
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
  }));
}

async function measureComposer(page: Page) {
  return page.evaluate((labels) => {
    const composer = document.querySelector<HTMLElement>('[data-composer-root]');
    const sendBtn = composer?.querySelector<HTMLElement>(`button[aria-label="${labels.send}"]`);
    const attachBtn = composer?.querySelector<HTMLElement>(`button[aria-label="${labels.attach}"]`);
    const micBtn = composer?.querySelector<HTMLElement>(`button[aria-label="${labels.voice}"]`);
    const tabBar = document.querySelector<HTMLElement>('[data-mobile-tab-bar]');
    const vv = window.visualViewport;
    const visTop = vv?.offsetTop ?? 0;
    const visBottom = visTop + (vv?.height ?? window.innerHeight);
    const cRect = composer?.getBoundingClientRect();
    const sRect = sendBtn?.getBoundingClientRect();
    const aRect = attachBtn?.getBoundingClientRect();
    const mRect = micBtn?.getBoundingClientRect();
    const tRect = tabBar?.getBoundingClientRect();
    return {
      visTop,
      visBottom,
      composerTop: cRect ? Math.round(cRect.top) : null,
      composerBottom: cRect ? Math.round(cRect.bottom) : null,
      sendBottom: sRect ? Math.round(sRect.bottom) : null,
      attachBottom: aRect ? Math.round(aRect.bottom) : null,
      micBottom: mRect ? Math.round(mRect.bottom) : null,
      tabBarTop: tRect && tRect.height > 0 ? Math.round(tRect.top) : null,
    };
  }, {
    send: en.chat.compose.send,
    attach: en.chat.compose.attach,
    voice: en.chat.compose.voice,
  });
}

async function expectComposerAboveKeyboard(page: Page, surface: Surface, mode: ViewportMode) {
  await expect.poll(async () => {
    const m = await measureComposer(page);
    if (m.composerTop === null || m.composerBottom === null) return false;
    if (m.sendBottom === null || m.attachBottom === null || m.micBottom === null) return false;
    const aboveKeyboard = m.composerTop >= m.visTop - 1
      && m.composerBottom <= m.visBottom + 1
      && m.sendBottom <= m.visBottom + 1
      && m.attachBottom <= m.visBottom + 1
      && m.micBottom <= m.visBottom + 1;
    if (!aboveKeyboard) return false;
    if (mode === 'browser-resize' && surface !== 'chat' && m.tabBarTop !== null) {
      return m.composerBottom <= m.tabBarTop + 1;
    }
    return true;
  }).toBe(true);
}

const HOME_SURFACES: Array<'member-home' | 'owner-home'> = ['member-home', 'owner-home'];
const MODES: ViewportMode[] = ['native-resize', 'safari-visual-viewport', 'browser-resize'];

test.describe('composer action row stays above the soft keyboard', () => {
  for (const surface of HOME_SURFACES) {
    for (const mode of MODES) {
      test(`${surface} (${mode}) keeps the whole composer box visible above the keyboard`, async ({ page }) => {
        const denied = await setupSurface(page, surface);
        await page.setViewportSize(IPHONE_FULL);
        await installKeyboardEnv(page, mode);

        await open(page, '/', { theme: 'light', lang: 'en' });
        await setSimulatedViewport(page, IPHONE_FULL.height, mode);
        await expect(page.locator('[data-composer-root]')).toBeVisible();

        // Direct tap into the composer input and type one line.
        const input = page.locator('[data-composer-root] textarea');
        await expect(input).toBeVisible();
        await input.click();
        await expect(input).toBeFocused();
        await page.keyboard.type(SAMPLE_LINE);

        // Shrink the visible viewport by 347pt to simulate the docked soft keyboard.
        await setSimulatedViewport(page, IPHONE_SHRUNK.height, mode);
        await expectComposerAboveKeyboard(page, surface, mode);

        if (mode === 'safari-visual-viewport') {
          await input.evaluate((node) => (node as HTMLElement).blur());
          await setSimulatedViewport(page, IPHONE_FULL.height, mode);
          await expect.poll(() =>
            page.locator('main#app-shell-scroll').evaluate((node) => (node as HTMLElement).style.paddingBottom),
          ).toBe('');
        }

        expect(denied).toEqual([]);
      });
    }
  }

  test('member-home (native-resize) keeps the action row visible as multiline typing grows the textarea', async ({ page }) => {
    const denied = await setupSurface(page, 'member-home');
    await page.setViewportSize(IPHONE_FULL);
    await installKeyboardEnv(page, 'native-resize');

    await open(page, '/', { theme: 'light', lang: 'en' });
    await setSimulatedViewport(page, IPHONE_FULL.height, 'native-resize');
    const input = page.locator('[data-composer-root] textarea');
    await expect(input).toBeVisible();
    await input.click();
    await page.keyboard.type(SAMPLE_LINE);

    await setSimulatedViewport(page, IPHONE_SHRUNK.height, 'native-resize');
    await expectComposerAboveKeyboard(page, 'member-home', 'native-resize');
    const singleLineHeight = await page.locator('[data-composer-root]').evaluate((el) => el.getBoundingClientRect().height);

    // Type additional lines so the textarea auto-grows and triggers ResizeObserver.
    await page.keyboard.press('Enter');
    await page.keyboard.type('Line two of the message');
    await page.keyboard.press('Enter');
    await page.keyboard.type('Line three of the message');
    await page.keyboard.press('Enter');
    await page.keyboard.type('Line four of the message');

    await expect.poll(() =>
      page.locator('[data-composer-root]').evaluate((el) => el.getBoundingClientRect().height),
    ).toBeGreaterThan(singleLineHeight);
    await expectComposerAboveKeyboard(page, 'member-home', 'native-resize');
    expect(denied).toEqual([]);
  });

  test('member-home (safari-visual-viewport) keeps the composer visible when visualViewport is panned (offsetTop > 0)', async ({ page }) => {
    const denied = await setupSurface(page, 'member-home');
    await page.setViewportSize(IPHONE_FULL);
    await installKeyboardEnv(page, 'safari-visual-viewport');

    await open(page, '/', { theme: 'light', lang: 'en' });
    await setSimulatedViewport(page, IPHONE_FULL.height, 'safari-visual-viewport');
    const input = page.locator('[data-composer-root] textarea');
    await expect(input).toBeVisible();
    await input.click();
    await page.keyboard.type(SAMPLE_LINE);

    // Simulate Safari panning the visual viewport while the keyboard is up.
    await setSimulatedViewport(page, 520, 'safari-visual-viewport', 60);
    await expectComposerAboveKeyboard(page, 'member-home', 'safari-visual-viewport');
    expect(denied).toEqual([]);
  });

  // ChatPage already keeps the composer above the keyboard in the normal
  // focus-then-shrink sequence; keep these three cases as regression guards.
  for (const mode of MODES) {
    test(`chat (${mode}) regression guard: composer remains above the keyboard`, async ({ page }) => {
      const denied = await setupSurface(page, 'chat');
      await page.setViewportSize(IPHONE_FULL);
      await installKeyboardEnv(page, mode);

      await open(page, '/chat/ses_demo_chat', { theme: 'light', lang: 'en' });
      await setSimulatedViewport(page, IPHONE_FULL.height, mode);
      const editor = page.locator('[data-composer-root] [contenteditable="true"]');
      await expect(editor).toBeVisible();
      await editor.click();
      await expect(editor).toBeFocused();
      await page.keyboard.type(SAMPLE_LINE);

      await setSimulatedViewport(page, IPHONE_SHRUNK.height, mode);
      await expectComposerAboveKeyboard(page, 'chat', mode);
      expect(denied).toEqual([]);
    });
  }

  test('chat (safari-visual-viewport) lifts the composer when focus arrives after visualViewport already shrank', async ({ page }) => {
    const denied = await setupSurface(page, 'chat');
    await page.setViewportSize(IPHONE_FULL);
    await installKeyboardEnv(page, 'safari-visual-viewport');

    await open(page, '/chat/ses_demo_chat', { theme: 'light', lang: 'en' });
    await setSimulatedViewport(page, IPHONE_FULL.height, 'safari-visual-viewport');
    const editor = page.locator('[data-composer-root] [contenteditable="true"]');
    await expect(editor).toBeVisible();

    // Viewport contracts before focusin reaches the editor.
    await setSimulatedViewport(page, IPHONE_SHRUNK.height, 'safari-visual-viewport');
    await editor.focus();
    await page.keyboard.type(SAMPLE_LINE);

    await expectComposerAboveKeyboard(page, 'chat', 'safari-visual-viewport');
    expect(denied).toEqual([]);
  });
});
