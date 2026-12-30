import { expect, test, type Page } from '../support/browserTest';

import { DESKTOP, NARROW, open, serveProduct } from './support';

const LANDSCAPE_PHONE = { width: 844, height: 390 };

const SESSION = {
  remote: false,
  authenticated: true,
  authorization_state: 'current',
  instance_kind: 'personal',
  instance_role: 'owner',
  capabilities: {
    is_instance_owner: true,
    can_read_instance: true,
    can_chat: true,
    can_manage_projects: true,
    can_manage_agents: true,
    can_manage_instance: true,
    can_manage_access_members: true,
    can_use_agents: true,
    can_use_skills: true,
    can_use_vault_secrets: true,
    can_use_show_pages: true,
    can_use_terminal_files: true,
    can_use_terminal: true,
    can_use_files: true,
    can_use_system: true,
  },
};

const MANY_BOTS = Array.from({ length: 24 }, (_, i) => ({
  handle: i === 0 ? 'main' : `bot-fixture-${String(i + 1).padStart(2, '0')}`,
  display_name: i === 0 ? '' : `Bot Fixture ${i + 1}`,
  avatar: { kind: i === 0 ? 'mascot' : 'glyph', glyph: 'B' },
  role: `Fixture bot ${i + 1} with enough rows to exercise Intelligence page desktop inner scroll.`,
  agent_name: i === 0 ? 'main' : `agent-fixture-${String(i + 1).padStart(2, '0')}`,
  session_id: i === 0 ? 'ses_main' : `ses_bot_${i + 1}`,
  builtin: i === 0,
}));

const MANY_AGENTS = Array.from({ length: 32 }, (_, i) => ({
  name: `agent-fixture-${String(i + 1).padStart(2, '0')}`,
  backend: i % 2 === 0 ? 'codex' : 'claude',
  enabled: true,
  description: `Fixture agent ${i + 1} with enough vertical content to exceed the desktop viewport height cleanly.`,
}));

const MANY_SKILLS = Array.from({ length: 64 }, (_, i) => ({
  name: `skill-fixture-${String(i + 1).padStart(2, '0')}`,
  description: `Fixture skill description ${i + 1} used to exercise desktop inner shell scrolling and find-in-page.`,
  source: 'local',
  path: `/fixture/skills/skill-${i + 1}`,
  enabled: true,
}));

const MANY_SECRETS = Array.from({ length: 80 }, (_, i) => ({
  id: `sec-${String(i + 1).padStart(3, '0')}`,
  name: `SECRET_FIXTURE_${String(i + 1).padStart(3, '0')}`,
  description: `Fixture secret entry ${i + 1} exercising Vaults incremental list loading inside #app-shell-scroll.`,
  kind: 'api_key',
  tier: 'standard',
  tags: ['fixture'],
  policy: {
    auth: { type: 'bearer' },
    allowed_domains: [],
    allowed_agents: [],
  },
  created_at: '2026-01-01T00:00:00Z',
  updated_at: '2026-01-01T00:00:00Z',
}));

const MANY_INBOX = Array.from({ length: 36 }, (_, i) => ({
  session_id: `ses-inbox-${String(i + 1).padStart(2, '0')}`,
  title: `Inbox thread ${i + 1}`,
  preview: `Latest reply preview for inbox thread ${i + 1} with enough rows to scroll inside #app-shell-scroll.`,
  project_id: 'proj-1',
  project_name: '中文项目',
  agent_name: 'codex',
  updated_at: new Date(Date.now() - i * 60_000).toISOString(),
  unread_count: 1,
  state: 'idle',
}));

async function serveDensePages(page: Page) {
  const denied = await serveProduct(page);
  const unreadBySession = Object.fromEntries(MANY_INBOX.map((s) => [s.session_id, 1]));
  await page.route('**/api/session', (route) => route.fulfill({ json: SESSION }));
  await page.route('**/api/models/**', (route) => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname === '/api/models/sources') return route.fulfill({ json: { sources: [] } });
    if (pathname === '/api/models/agents') return route.fulfill({ json: { agents: [] } });
    if (pathname === '/api/models/bots') return route.fulfill({ json: { bots: [] } });
    if (pathname === '/api/models/quota') {
      return route.fulfill({ json: { quota: { refresh_interval_seconds: 300, sources: [] } } });
    }
    if (pathname === '/api/models/balance') {
      return route.fulfill({ json: { balance: { refresh_interval_seconds: 300, accounts: [], unsupported: [] } } });
    }
    return route.fulfill({ json: { ok: true } });
  });
  await page.route('**/api/bots**', (route) => route.fulfill({
    json: { ok: true, bots: MANY_BOTS },
  }));
  await page.route('**/api/agents**', (route) => route.fulfill({
    json: { ok: true, agents: MANY_AGENTS, default_agent_name: 'agent-fixture-01' },
  }));
  await page.route('**/api/skills**', (route) => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname === '/api/skills') {
      return route.fulfill({ json: { ok: true, skills: MANY_SKILLS } });
    }
    if (pathname === '/api/skills/check') {
      return route.fulfill({ json: { ok: true, skills: [] } });
    }
    if (pathname === '/api/skills/find') {
      return route.fulfill({ json: { ok: true, count: 0, skills: [] } });
    }
    return route.fallback();
  });
  await page.route('**/api/vault**', (route) => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname === '/api/vault/status') {
      return route.fulfill({
        json: {
          ok: true,
          initialized: true,
          unlocked: true,
          protected_unlocked: true,
          capabilities: { secrets: true, signing: false },
        },
      });
    }
    if (pathname === '/api/vault/secrets') {
      return route.fulfill({ json: { ok: true, secrets: MANY_SECRETS } });
    }
    if (pathname === '/api/vault/requests') {
      return route.fulfill({ json: { ok: true, requests: [] } });
    }
    if (pathname === '/api/vault/grants') {
      return route.fulfill({ json: { ok: true, grants: [] } });
    }
    if (pathname === '/api/vault/audit') {
      return route.fulfill({ json: { ok: true, events: [] } });
    }
    return route.fulfill({ json: { ok: true } });
  });
  await page.route('**/api/inbox/unread-counts', (route) => route.fulfill({
    json: {
      unread_by_session: unreadBySession,
      unread_total: MANY_INBOX.length,
      unread_sessions: MANY_INBOX.length,
    },
  }));
  await page.route('**/api/inbox**', (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === '/api/inbox/unread-counts') return route.fallback();
    return route.fulfill({
      json: {
        sessions: MANY_INBOX,
        next_cursor: null,
        unread_by_session: unreadBySession,
        unread_total: MANY_INBOX.length,
        unread_sessions: MANY_INBOX.length,
      },
    });
  });
  return denied;
}

async function readScrollGeometry(page: Page) {
  return page.evaluate(() => {
    const main = document.getElementById('app-shell-scroll');
    const doc = document.documentElement;
    const glow = document.querySelector<HTMLElement>('[data-app-shell-glow="console"]');
    return {
      windowMaxY: Math.max(0, doc.scrollHeight - window.innerHeight),
      htmlAttr: doc.hasAttribute('data-desktop-shell-scroll'),
      mainOverflowY: main ? getComputedStyle(main).overflowY : null,
      mainBg: main ? getComputedStyle(main).backgroundColor : null,
      mainScrollTop: main ? Math.round(main.scrollTop) : -1,
      mainMaxY: main ? Math.max(0, main.scrollHeight - main.clientHeight) : -1,
      glowVisible: glow ? getComputedStyle(glow).display !== 'none' : false,
    };
  });
}

test.describe('Desktop inner scroll on /agents, /skills, /vaults, /inbox', () => {
  test('locks window (maxY=0) and scrolls inside transparent #app-shell-scroll across all four routes in light and dark mode', async ({ page }) => {
    await page.setViewportSize(DESKTOP);
    const denied = await serveDensePages(page);

    for (const theme of ['light', 'dark'] as const) {
      await page.emulateMedia({ colorScheme: theme });
      for (const route of ['/agents', '/skills', '/vaults', '/inbox']) {
        await open(page, route);
        await expect.poll(async () => (await readScrollGeometry(page)).mainMaxY).toBeGreaterThan(200);
        const geo = await readScrollGeometry(page);
        expect(geo.windowMaxY, `${route} (${theme}) window must not scroll`).toBe(0);
        expect(geo.htmlAttr, `${route} (${theme}) data-desktop-shell-scroll`).toBe(true);
        expect(geo.mainOverflowY, `${route} (${theme}) #app-shell-scroll overflowY`).toBe('auto');
        expect(geo.mainBg, `${route} (${theme}) #app-shell-scroll must stay transparent over glow`).toBe('rgba(0, 0, 0, 0)');
        expect(geo.glowVisible, `${route} (${theme}) fixed -z-10 glow backdrop visible`).toBe(true);
      }
    }
    expect(denied).toEqual([]);
  });

  test('preserves Back position, keeps place on Vaults tag & entry close, resets fresh pages to 0, keeps position across Settings overlay, glides natively on keys right after clicking sidebar links, sticky heads, dialogs, and find-in-page', async ({ page, browserName }) => {
    await page.setViewportSize(DESKTOP);
    const denied = await serveDensePages(page);
    await open(page, '/vaults');
    await expect(page.getByText('SECRET_FIXTURE_001')).toBeVisible();
    await expect.poll(async () => (await readScrollGeometry(page)).mainMaxY).toBeGreaterThan(1400);

    // 1. Vaults scrolled to 1200: clicking a tag in a visible row (replace searchParams)
    //    and opening/closing an entry must keep #app-shell-scroll near 1200, never jump to 0.
    await page.evaluate(() => {
      const main = document.getElementById('app-shell-scroll')!;
      main.scrollTop = 1200;
      main.dispatchEvent(new Event('scroll'));
    });
    expect((await readScrollGeometry(page)).mainScrollTop).toBe(1200);

    const visibleTag = page.locator('#app-shell-scroll button', { hasText: /^fixture$/ }).nth(20);
    await visibleTag.scrollIntoViewIfNeeded();
    const beforeTagTop = (await readScrollGeometry(page)).mainScrollTop;
    expect(beforeTagTop).toBeGreaterThan(800);
    await visibleTag.click();
    await expect(page).toHaveURL(/tag=fixture/);
    expect((await readScrollGeometry(page)).mainScrollTop).toBeGreaterThan(800);
    // Toggle tag back off (another same-pathname replace) -> still stays down.
    await visibleTag.click();
    await expect(page).not.toHaveURL(/tag=fixture/);
    expect((await readScrollGeometry(page)).mainScrollTop).toBeGreaterThan(800);

    // Open and close a Vaults row at this scrolled offset -> stays in place (never jumps to 0).
    const beforeRowTop = (await readScrollGeometry(page)).mainScrollTop;
    await page.getByText('SECRET_FIXTURE_025').click();
    await page.keyboard.press('Escape');
    expect((await readScrollGeometry(page)).mainScrollTop).toBeGreaterThan(800);
    expect(Math.abs((await readScrollGeometry(page)).mainScrollTop - beforeRowTop)).toBeLessThan(120);

    // 2. Click Skills in the sidebar (focus stays on the sidebar <a href="/skills"> link in Chromium!)
    //    and press PageDown / Space / End / Home with ZERO blur or click on <main> -> resets to 0 on
    //    new pathname, then glides natively inside #app-shell-scroll.
    await page.locator('aside a[href="/skills"]').first().click();
    await expect(page).toHaveURL(/\/skills/);
    await expect(page.getByText('skill-fixture-01')).toBeVisible();
    await expect.poll(async () => (await readScrollGeometry(page)).mainMaxY).toBeGreaterThan(400);
    expect((await readScrollGeometry(page)).mainScrollTop).toBe(0);

    await page.keyboard.press('PageDown');
    await expect.poll(async () => (await readScrollGeometry(page)).mainScrollTop).toBeGreaterThan(200);
    const afterPageDown = (await readScrollGeometry(page)).mainScrollTop;

    await page.keyboard.press('Space');
    await expect.poll(async () => (await readScrollGeometry(page)).mainScrollTop).toBeGreaterThan(afterPageDown);
    const afterSpace = (await readScrollGeometry(page)).mainScrollTop;

    await page.keyboard.press('End');
    await expect.poll(async () => {
      const g = await readScrollGeometry(page);
      return g.mainScrollTop >= g.mainMaxY - 4 && g.mainScrollTop > afterSpace;
    }).toBe(true);

    await page.keyboard.press('Home');
    await expect.poll(async () => (await readScrollGeometry(page)).mainScrollTop).toBe(0);

    // Back to Vaults restores the scrolled position (> 800), then Forward returns to Skills.
    await page.goBack();
    await expect(page).toHaveURL(/\/vaults/);
    await expect(page.getByText('SECRET_FIXTURE_001')).toBeVisible();
    await expect.poll(async () => (await readScrollGeometry(page)).mainScrollTop).toBeGreaterThan(800);

    await page.goForward();
    await expect(page).toHaveURL(/\/skills/);
    await expect(page.getByText('skill-fixture-01')).toBeVisible();

    // 3. Scroll halfway down /skills, open & close Settings overlay -> exact scrollTop preserved.
    await page.evaluate(() => {
      const main = document.getElementById('app-shell-scroll')!;
      main.scrollTop = 520;
      main.dispatchEvent(new Event('scroll'));
    });
    expect((await readScrollGeometry(page)).mainScrollTop).toBe(520);

    const settingsBtn = page.locator('aside a[href^="/settings"], aside button[aria-label*="Settings"]').first();
    await settingsBtn.click();
    await expect(page).toHaveURL(/\/settings/);
    expect((await readScrollGeometry(page)).mainOverflowY).toBe('auto');
    const closeSettingsBtn = page.getByRole('button', { name: 'Close Settings' });
    await closeSettingsBtn.waitFor({ state: 'visible' });
    await closeSettingsBtn.click();
    await expect(page).toHaveURL(/\/skills/);
    expect((await readScrollGeometry(page)).mainScrollTop).toBe(520);

    // 4. Open a dialog from a scrolled page -> portaled above #app-shell-scroll without clipping,
    //    and preserves scrollTop on close.
    await page.getByRole('button', { name: /add skill/i }).first().dispatchEvent('click');
    const dialog = page.getByRole('dialog').first();
    await expect(dialog).toBeVisible();
    const dialogBox = await dialog.boundingBox();
    expect(dialogBox).not.toBeNull();
    expect(dialogBox!.y).toBeGreaterThanOrEqual(0);
    expect(dialogBox!.y + dialogBox!.height).toBeLessThanOrEqual(DESKTOP.height);
    expect((await readScrollGeometry(page)).mainScrollTop).toBe(520);
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    expect((await readScrollGeometry(page)).mainScrollTop).toBe(520);

    // 5. Open portaled menus/overlays from the sidebar (Search ⌘K & Apps popover) while scrolled ->
    //    render unclipped above #app-shell-scroll and preserve scrollTop on Escape.
    await page.locator('aside button[aria-label*="Search"]').first().click();
    await expect(page.getByRole('dialog').first()).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(page.getByRole('dialog')).toHaveCount(0);
    expect((await readScrollGeometry(page)).mainScrollTop).toBe(520);

    const appsBtn = page.getByRole('button', { name: 'Apps' }).first();
    if (await appsBtn.isVisible().catch(() => false)) {
      await appsBtn.click();
      await page.keyboard.press('Escape');
      expect((await readScrollGeometry(page)).mainScrollTop).toBe(520);
    }

    // 6. Sticky element inside #app-shell-scroll stays pinned to the top of #app-shell-scroll.
    const stickyTop = await page.evaluate(() => {
      const main = document.getElementById('app-shell-scroll')!;
      const probe = document.createElement('div');
      probe.id = 'sticky-probe';
      probe.style.position = 'sticky';
      probe.style.top = '0px';
      probe.style.height = '24px';
      main.firstElementChild!.prepend(probe);
      main.scrollTop = 520;
      const delta = Math.abs(probe.getBoundingClientRect().top - main.getBoundingClientRect().top);
      probe.remove();
      main.scrollTop = 520;
      main.dispatchEvent(new Event('scroll'));
      return delta;
    });
    expect(stickyTop).toBeLessThanOrEqual(2);

    // 7. Find bar (`window.find`) locates below-the-fold text inside #app-shell-scroll.
    await page.evaluate(() => {
      const main = document.getElementById('app-shell-scroll')!;
      main.scrollTop = 0;
      window.getSelection()?.removeAllRanges();
    });
    const findResult = await page.evaluate((isWebKit) => {
      const findFn = (window as unknown as { find?: (q: string) => boolean }).find;
      const found = typeof findFn === 'function' ? findFn('skill-fixture-34') : false;
      const sel = window.getSelection();
      const range = sel && sel.rangeCount > 0 ? sel.getRangeAt(0) : null;
      const main = document.getElementById('app-shell-scroll')!;
      const inMain = !!(range && main.contains(range.startContainer));
      if (!isWebKit && range) {
        const el = range.startContainer instanceof Element ? range.startContainer : range.startContainer.parentElement;
        el?.scrollIntoView({ block: 'center' });
      }
      return { found, inMain, scrollTop: Math.round(main.scrollTop), windowY: Math.round(window.scrollY) };
    }, browserName === 'webkit');
    expect(findResult.found).toBe(true);
    expect(findResult.inMain).toBe(true);
    expect(findResult.scrollTop).toBeGreaterThan(200);
    expect(findResult.windowY).toBe(0);

    // 8. A deep link to a row (`/skills?skill=skill-fixture-30`) lands cleanly with window locked.
    await open(page, '/skills?skill=skill-fixture-30');
    await expect(page.getByText('skill-fixture-30').first()).toBeVisible();
    expect((await readScrollGeometry(page)).windowMaxY).toBe(0);

    expect(denied).toEqual([]);
  });

  test('locks document on landscape phone (844x390, md+) and leaves upright phone (390x844) untouched', async ({ page }) => {
    const denied = await serveDensePages(page);

    // Landscape phone (844px wide -> md+): window must not scroll behind #app-shell-scroll.
    await page.setViewportSize(LANDSCAPE_PHONE);
    await open(page, '/skills');
    await expect.poll(async () => (await readScrollGeometry(page)).mainMaxY).toBeGreaterThan(200);
    const landscapeGeo = await readScrollGeometry(page);
    expect(landscapeGeo.windowMaxY).toBe(0);
    expect(landscapeGeo.mainOverflowY).toBe('auto');

    // Upright phone (390px wide -> < md): phone shell & swipe stay untouched.
    await page.setViewportSize(NARROW);
    await open(page, '/inbox');
    await expect.poll(async () => (await readScrollGeometry(page)).mainMaxY).toBeGreaterThan(200);
    const phoneGeo = await readScrollGeometry(page);
    expect(phoneGeo.windowMaxY).toBe(0);
    expect(phoneGeo.mainOverflowY).toBe('auto');
    expect(denied).toEqual([]);
  });
});
