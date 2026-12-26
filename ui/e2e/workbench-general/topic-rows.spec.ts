import { expect, test } from '../support/browserTest';
import { NARROW, open, serveProduct } from './support';

// Phone topic-list rows (variant B, ui/design: topics/row-layouts/phone):
//   - fixed 54px height and full-width row link (no visible ⋯ taking space)
//   - line 1: title + pin + unread count (no time)
//   - line 2: short summary (including localized `Image: …` for kind='image') + time (always shown)
//   - far-right touch starts `selectNothingWhileHeld` (`data-finger-held`)
//   - keyboard Tab reveals the sr-only action button at the row's right end without layout shift,
//     and Enter opens the same row action sheet.
test('phone topic rows keep 54px full-width layout, guard far-right hold, and reveal action button on keyboard focus', async ({ page }) => {
  const denied = await serveProduct(page, 'en');
  const now = new Date().toISOString();
  const twoHoursAgo = new Date(Date.now() - 2 * 60 * 60 * 1000).toISOString();
  const oneMinAgo = new Date(Date.now() - 60 * 1000).toISOString();

  await page.route('**/api/session', (route) => route.fulfill({
    json: {
      remote: false,
      authenticated: true,
      authorization_state: 'current',
      instance_kind: 'personal',
      instance_role: 'owner',
      topic_list: true,
    },
  }));

  await page.route('**/api/inbox**', (route) => route.fulfill({
    json: {
      sessions: [],
      unread_by_session: { ses_row_unread: 2 },
    },
  }));

  const makeRow = (
    id: string,
    title: string,
    sentence: { text: string; kind?: 'image'; message_id: string; at: string } | null,
    opts: { pinned?: boolean; unread?: number; sorted_at?: string } = {},
  ) => ({
    id,
    scope_id: `avibe::topic::${id}`,
    project_id: null,
    title,
    agent_id: null,
    agent_name: null,
    agent_backend: null,
    agent_variant: null,
    model: null,
    reasoning_effort: null,
    status: 'active',
    visibility: 'topic',
    pinned: opts.pinned ?? false,
    agent_status: 'idle',
    workdir: '/fixture/work',
    native_session_id: null,
    created_at: opts.sorted_at ?? now,
    updated_at: opts.sorted_at ?? now,
    last_active_at: opts.sorted_at ?? now,
    partner: 'main',
    sentence,
    sorted_at: opts.sorted_at ?? now,
    unread: opts.unread ?? 0,
    capabilities: { can_chat: true, can_move: true, can_edit: true },
  });

  await page.route('**/api/topic-list**', (route) => route.fulfill({
    json: {
      root: {
        rows: [
          makeRow(
            'ses_row_unread',
            'Friday release check',
            { text: 'Went through the list…', message_id: 'm1', at: twoHoursAgo },
            { pinned: true, unread: 2, sorted_at: twoHoursAgo },
          ),
          makeRow(
            'ses_row_picture',
            'Onboarding is too long',
            { kind: 'image', text: 'Onboarding, step two', message_id: 'm2', at: oneMinAgo },
            { sorted_at: oneMinAgo },
          ),
          makeRow(
            'ses_row_empty',
            'Pictures for the release notes',
            null,
            { sorted_at: oneMinAgo },
          ),
        ],
        next: null,
        unread_rest: 0,
        total: 3,
        unread: 2,
      },
      projects: [{
        id: 'proj-1',
        scope_id: 'avibe::project::proj-1',
        display_name: 'avibe',
        folder_path: '/fixture/work/avibe',
        created_at: '2026-01-01T00:00:00Z',
        last_active_at: now,
        archived: false,
        capabilities: { can_chat: true, has_folder: true },
        total: 0,
        unread: 0,
      }],
      open: {},
      unread_projects: { ses_row_unread: null },
    },
  }));

  await page.setViewportSize(NARROW);
  await open(page, '/projects', { lang: 'en', theme: 'light' });

  const unreadRow = page.locator('a[data-topic="ses_row_unread"]');
  const pictureRow = page.locator('a[data-topic="ses_row_picture"]');
  const emptyRow = page.locator('a[data-topic="ses_row_empty"]');
  await expect(unreadRow).toBeVisible();
  await expect(pictureRow).toContainText('Image: Onboarding, step two');
  await expect(emptyRow).toBeVisible();

  // Every row keeps 54px height, spans 100% of its parent width, keeps its hidden button out of
  // layout/touch, and routes a hit at the far right edge to the row link itself.
  const metrics = await page.evaluate(() => {
    const links = [...document.querySelectorAll<HTMLAnchorElement>('a[data-topic]')];
    return links.map((link) => {
      const parent = link.parentElement as HTMLElement;
      const lr = link.getBoundingClientRect();
      const pr = parent.getBoundingClientRect();
      const btn = parent.querySelector<HTMLButtonElement>('button[aria-label]');
      const br = btn?.getBoundingClientRect();
      const hitAtFarRight = document.elementFromPoint(pr.right - 4, pr.top + pr.height / 2);
      const col = link.children[1] as HTMLElement;
      const [line1, line2] = Array.from(col.children) as HTMLElement[];
      return {
        id: link.dataset.topic,
        linkHeight: Math.round(lr.height),
        linkEqualsParentWidth: Math.abs(lr.width - pr.width) < 0.5,
        btnWidthUnfocused: br ? Math.round(br.width) : null,
        hitAtFarRightIsLink: hitAtFarRight === link,
        line1Text: line1.textContent ?? '',
        line2Summary: line2.children[0]?.textContent ?? '',
        line2Time: line2.children[1]?.textContent ?? '',
      };
    });
  });

  expect(metrics).toHaveLength(3);
  for (const row of metrics) {
    expect(row.linkHeight).toBeGreaterThanOrEqual(53);
    expect(row.linkHeight).toBeLessThanOrEqual(55);
    expect(row.linkEqualsParentWidth).toBe(true);
    expect(row.btnWidthUnfocused).toBeLessThanOrEqual(1);
    expect(row.hitAtFarRightIsLink).toBe(true);
    expect(row.line2Time.trim().length).toBeGreaterThan(0);
  }
  // Unread row keeps unread badge on line 1 and time on line 2 (not on line 1).
  expect(metrics[0].line1Text).toContain('2');
  expect(metrics[0].line1Text).not.toContain(metrics[0].line2Time);
  // Empty row has blank summary and time alone on line 2.
  expect(metrics[2].line2Summary).toBe('');

  // Touch press at the far right edge starts selectNothingWhileHeld and pointerup clears it.
  const holdResult = await page.evaluate(() => {
    const link = document.querySelector<HTMLAnchorElement>('a[data-topic="ses_row_unread"]')!;
    const rect = link.getBoundingClientRect();
    link.dispatchEvent(new PointerEvent('pointerdown', {
      bubbles: true,
      cancelable: true,
      button: 0,
      pointerType: 'touch',
      pointerId: 11,
      clientX: rect.right - 4,
      clientY: rect.top + rect.height / 2,
    }));
    const heldAfterDown = document.documentElement.hasAttribute('data-finger-held');
    window.dispatchEvent(new PointerEvent('pointerup', {
      bubbles: true,
      pointerType: 'touch',
      pointerId: 11,
    }));
    const heldAfterUp = document.documentElement.hasAttribute('data-finger-held');
    return { heldAfterDown, heldAfterUp };
  });
  expect(holdResult).toEqual({ heldAfterDown: true, heldAfterUp: false });

  // Keyboard Tab from the row link focuses the hidden button, revealing it at the row's right
  // end without shrinking the row link, and Enter opens the row action sheet.
  const linkBefore = await unreadRow.boundingBox();
  expect(linkBefore).not.toBeNull();
  await unreadRow.focus();
  await page.keyboard.press('Tab');

  const focusResult = await page.evaluate(() => {
    const active = document.activeElement as HTMLElement | null;
    const style = active ? getComputedStyle(active) : null;
    const rect = active?.getBoundingClientRect();
    const linkRect = document.querySelector<HTMLAnchorElement>('a[data-topic="ses_row_unread"]')!.getBoundingClientRect();
    return {
      tag: active?.tagName,
      label: active?.getAttribute('aria-label'),
      position: style?.position,
      width: rect ? Math.round(rect.width) : null,
      height: rect ? Math.round(rect.height) : null,
      linkWidthAfterFocus: Math.round(linkRect.width),
    };
  });
  expect(focusResult).toEqual({
    tag: 'BUTTON',
    label: 'Conversation actions',
    position: 'absolute',
    width: 32,
    height: 32,
    linkWidthAfterFocus: Math.round(linkBefore!.width),
  });

  await page.keyboard.press('Enter');
  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText('Friday release check');
  await expect(dialog).toContainText('Move to…');
  expect(denied).toEqual([]);
});
