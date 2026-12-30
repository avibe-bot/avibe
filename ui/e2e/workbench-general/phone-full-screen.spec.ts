import { APPLICATION_ROUTE_PATHS } from '../../src/lib/applicationRoutes';
import { expect, test } from '../support/browserTest';

import { NARROW, open, serveProduct } from './support';

// On a phone these routes own the whole screen: the shell draws neither its brand bar nor its tab bar. So
// each must hold the status bar clear itself and lead back. Every built-in app route is here by its own
// declaration (`APPLICATION_ROUTE_PATHS`); a new one is checked without being added.
const APP_ROUTES = APPLICATION_ROUTE_PATHS.filter((path) => path.startsWith('/apps/'));
const STATUS_BAR = 62;
const HOME_INDICATOR = 34;

for (const path of [...APP_ROUTES, '/apps/show/ses_fixture', '/topics/new', '/search', '/settings']) {
  test(`${path} keeps the status bar clear and leads back`, async ({ page }) => {
    await serveProduct(page);
    // Topics are on: without them a new topic has no page.
    await page.route('**/api/session', (route) => route.fulfill({ json: {
      remote: false, authenticated: true, authorization_state: 'current', instance_kind: 'personal', instance_role: 'owner', topic_list: true,
    } }));
    await page.route('**/api/sessions', (route) => {
      if (route.request().method() === 'POST') {
        return route.fulfill({
          status: 201,
          json: { id: 'ses_fixture', title: '', status: 'active', project_id: null, visibility: 'foreground', metadata: { opened_empty_by: 'local' } },
        });
      }
      return route.fulfill({ json: { sessions: [], next_before_id: null } });
    });
    // Register the broader ses_fixture stub BEFORE /bootstrap and /empty:
    // Playwright matches routes in reverse registration order (last wins).
    await page.route('**/api/sessions/ses_fixture**', (route) => route.fulfill({
      json: { id: 'ses_fixture', title: 'Fixture', status: 'active', project_id: null, metadata: {} },
    }));
    await page.route('**/api/sessions/ses_fixture/empty**', (route) => route.fulfill({
      json: { ok: true, deleted: true },
    }));
    await page.route('**/api/sessions/ses_fixture/bootstrap**', (route) => route.fulfill({
      json: {
        session: { id: 'ses_fixture', title: '', status: 'active', project_id: null, visibility: 'foreground', metadata: { opened_empty_by: 'local' } },
        capabilities: { can_chat: true },
        agents: [],
        default_agent_name: null,
        config: { ui: {} },
        messages: [],
        next_after_id: null,
        next_before_id: null,
        turn_state: { foreground: 'idle', background_activities: [] },
        queued: [],
        draft: { text: '', updated_at: null },
      },
    }));
    // The Model Hub before its first provider.
    await page.route('**/api/models/sources', (route) => route.fulfill({ json: { sources: [] } }));
    await page.route('**/api/models/agents**', (route) => route.fulfill({ json: { agents: [] } }));
    await page.route('**/api/models/runtime/status', (route) => route.fulfill({ json: {
      contract_version: 23, enabled: true,
      manifest: { name: 'cliproxyapi', resolution: 'resolved', version: 'fixture', source_sha: 'f'.repeat(40), assets: [] },
      status: { installed_version: 'fixture', verified: true, listening: { host: '127.0.0.1', port: 43123 }, health: 'ok' },
    } }));
    const cdp = await page.context().newCDPSession(page);
    await cdp.send('Emulation.setSafeAreaInsetsOverride', { insets: { top: STATUS_BAR, bottom: HOME_INDICATOR, left: 0, right: 0 } });
    await page.setViewportSize(NARROW);
    await open(page, path);

    const main = page.locator('main#app-shell-scroll');
    // The page itself, not its frame while the body is still on its way.
    await expect.poll(() => main.evaluate((root) => {
      const body = root.cloneNode(true) as HTMLElement;
      for (const each of body.querySelectorAll('header, .sr-only, style, script')) each.remove();
      return body.querySelector('iframe') !== null || (!/\bloading\b/i.test(body.textContent ?? '') && Boolean(body.textContent?.trim()));
    })).toBe(true);
    await expect(main.getByText('Something went wrong')).toHaveCount(0);
    if (path === '/topics/new') {
      expect(new URL(page.url()).pathname).toMatch(/^\/chat\//);
    } else {
      expect(new URL(page.url()).pathname).toBe(path);
    }
    const under = await main.evaluate((root, statusBar) => {
      const words = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      const found: string[] = [];
      const range = document.createRange();
      for (let node = words.nextNode(); node; node = words.nextNode()) {
        const parent = node.parentElement!;
        if (!node.textContent?.trim() || parent.closest('.sr-only, style, script') || !parent.checkVisibility({ checkVisibilityCSS: true })) continue;
        range.selectNodeContents(node);
        const box = range.getBoundingClientRect();
        if (box.height > 0 && box.width > 0 && box.top < statusBar) found.push(node.textContent.trim());
      }
      for (const control of root.querySelectorAll('button, a, input, [role="tab"]')) {
        const box = control.getBoundingClientRect();
        if (box.height > 1 && box.width > 1 && box.bottom > 0 && box.top < statusBar) found.push(control.outerHTML.slice(0, 80));
      }
      return found;
    }, STATUS_BAR);
    expect(under).toEqual([]);
    if (path.startsWith('/apps/')) await expect(main.getByRole('button', { name: 'Back', exact: true })).toBeVisible();
  });
}

test('the App Library fills the phone, and its list ends above the home indicator', async ({ page }) => {
  await serveProduct(page);
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('Emulation.setSafeAreaInsetsOverride', { insets: { top: STATUS_BAR, bottom: HOME_INDICATOR, left: 0, right: 0 } });
  await page.setViewportSize(NARROW);
  await open(page, '/apps/library');
  const main = page.locator('main#app-shell-scroll');
  await expect(main.getByText('App Library', { exact: true }).first()).toBeVisible();
  const list = main.locator('.overflow-y-auto').first();
  await expect(list).toBeVisible();
  const box = (await list.boundingBox())!;
  expect(box.x).toBe(0);
  expect(box.width).toBe(NARROW.width);
  expect(Math.round(box.y + box.height)).toBe(NARROW.height - HOME_INDICATOR);
});
