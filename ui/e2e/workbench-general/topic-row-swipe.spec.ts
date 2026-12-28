import type { CDPSession, Page } from '@playwright/test';

import { expect, test } from '../support/browserTest';
import { DESKTOP, NARROW, open, serveProduct } from './support';

// Phone topic-row swipe (ui/design: topics/swipe/*), one button on each side:
// - Pull a partner topic right -> stays open showing 「End」; tap End -> row leaves with 「Topic ended」 + 「Undo」;
//   tap Undo -> restores the row back into the list.
// - Pull an ordinary chat right -> stays open showing 「Archive」; tap Archive -> opens the Archive confirmation
//   dialog (Cancel keeps the row and gives it the focus; Confirm archives it).
// - Pull any row left -> stays open showing 「Mark unread」; tapping it only brings the count, and one more
//   pull left offers 「Read」 and takes it back.
// - A pull to the right that starts at the left edge of the screen is the system's Back and moves nothing.
// - Tap on an open row closes it without opening the chat.
// - Downward touch drag scrolls the list while keeping the row closed.
// Chromium exercises real touch via CDP `Input.dispatchTouchEvent`; WebKit exercises touch pointer events.

interface SwipeFixture {
  denied: string[];
  archiveCalls: string[];
  restoreCalls: string[];
  markCalls: string[];
  /** How long the server takes to end or archive a topic. */
  server: { leaveMs: number };
}

interface MountFixtureOptions {
  viewport?: typeof NARROW | typeof DESKTOP;
  path?: string;
  fillCount?: number;
  projectCount?: number;
  archivedBase?: number;
  emitArchivedSse?: boolean;
}

async function mountTopicSwipeFixture(
  page: Page,
  options: MountFixtureOptions = {},
): Promise<SwipeFixture> {
  const {
    viewport = NARROW,
    path = '/projects',
    fillCount = 16,
    projectCount = 12,
    archivedBase = 0,
    emitArchivedSse = false,
  } = options;
  // Keep the page's EventSource open (as a real server does) so Undo's `restored` event
  // arrives immediately instead of hitting reconnect backoff after a closed mock stream.
  await page.addInitScript(() => {
    const streams = new Set<EventTarget>();
    class FixtureEvents extends EventTarget {
      readyState = 1;
      constructor() {
        super();
        streams.add(this);
        queueMicrotask(() => {
          this.dispatchEvent(new Event('open'));
        });
      }
      close() {
        streams.delete(this);
        this.readyState = 2;
      }
    }
    Object.defineProperty(window, 'EventSource', { configurable: true, value: FixtureEvents });
    (
      window as unknown as {
        __emitSse: (type: string, data: object) => void;
      }
    ).__emitSse = (type, data) => {
      for (const stream of streams) {
        stream.dispatchEvent(new MessageEvent(type, { data: JSON.stringify({ type, data }) }));
      }
    };
  });

  const denied = await serveProduct(page, 'en');
  const now = new Date().toISOString();
  const archiveCalls: string[] = [];
  const restoreCalls: string[] = [];
  const markCalls: string[] = [];
  const archived = new Set<string>();

  const makeRow = (
    id: string,
    title: string,
    opts: { partner?: string | null; visibility?: 'topic' | 'foreground'; projectId?: string | null; minutesAgo?: number } = {},
  ) => {
    const at = new Date(Date.now() - (opts.minutesAgo ?? 1) * 60_000).toISOString();
    const isPartner = opts.visibility !== 'foreground';
    return {
      id,
      scope_id: isPartner ? `avibe::topic::${id}` : `avibe::project::${opts.projectId ?? 'proj-1'}`,
      project_id: opts.projectId ?? null,
      title,
      agent_id: isPartner ? null : 'agent_vibey',
      agent_name: isPartner ? null : 'Vibey',
      agent_backend: isPartner ? null : 'vibey',
      agent_variant: null,
      model: null,
      reasoning_effort: null,
      status: 'active',
      visibility: opts.visibility ?? 'topic',
      pinned: false,
      agent_status: 'idle',
      workdir: '/fixture/work',
      native_session_id: isPartner ? null : `native_${id}`,
      created_at: at,
      updated_at: at,
      last_active_at: at,
      partner: isPartner ? (opts.partner ?? 'main') : null,
      sentence: { text: `Summary for ${title}`, message_id: `msg_${id}`, at },
      sorted_at: at,
      unread: 0,
      capabilities: { can_chat: true, can_move: true, can_edit: true },
    };
  };

  // Enough rows so the phone viewport can scroll vertically.
  const allRows = [
    makeRow('top_end_1', 'Friday release check', { visibility: 'topic', partner: 'main', minutesAgo: 1 }),
    makeRow('top_chat_1', 'Fix swipe gesture', { visibility: 'foreground', projectId: null, minutesAgo: 2 }),
    ...Array.from({ length: fillCount }, (_, idx) =>
      makeRow(`top_fill_${idx}`, `Follow-up topic ${idx + 1}`, {
        visibility: 'topic',
        partner: 'main',
        minutesAgo: idx + 3,
      }),
    ),
  ];
  const byId = new Map(allRows.map((row) => [row.id, row]));

  await page.route('**/api/session', (route) =>
    route.fulfill({
      json: {
        remote: false,
        authenticated: true,
        authorization_state: 'current',
        instance_kind: 'personal',
        instance_role: 'owner',
        topic_list: true,
      },
    }),
  );

  await page.route('**/api/inbox**', (route) =>
    route.fulfill({
      json: { sessions: [], unread_by_session: {} },
    }),
  );

  await page.route('**/api/topic-list**', (route) => {
    if (route.request().url().includes('/api/topic-list/row/')) {
      return route.fallback();
    }
    const visible = allRows.filter((row) => !archived.has(row.id));
    return route.fulfill({
      json: {
        root: {
          rows: visible.slice(0, 20),
          next: null,
          unread_rest: 0,
          total: visible.length,
          unread: 0,
        },
        projects: Array.from({ length: projectCount }, (_, idx) => ({
          id: `proj-${idx + 1}`,
          scope_id: `avibe::project::proj-${idx + 1}`,
          display_name: `project-${idx + 1}`,
          folder_path: `/fixture/work/project-${idx + 1}`,
          created_at: '2026-01-01T00:00:00Z',
          last_active_at: now,
          archived: false,
          capabilities: { can_chat: true, has_folder: true },
          total: 0,
          unread: 0,
        })),
        open: {},
        unread_projects: {},
      },
    });
  });

  await page.route('**/api/topic-list/row/*', (route) => {
    const id = decodeURIComponent(route.request().url().split('/api/topic-list/row/')[1]!.split('?')[0]!);
    const row = byId.get(id);
    if (!row || archived.has(id)) {
      return route.fulfill({ status: 404, json: { error: 'not found' } });
    }
    return route.fulfill({ json: { row } });
  });

  await page.route('**/api/sessions/*/archive-preview', (route) =>
    route.fulfill({
      json: { tasks: 0, watches: 0, runs: 0, queued: 0, show_page_online: false },
    }),
  );

  await page.route(/\/api\/sessions\/[^/]+\/mark-(un)?read$/, (route) => {
    const [, id, mark] = /\/api\/sessions\/([^/]+)\/mark-(read|unread)$/.exec(route.request().url())!;
    markCalls.push(`${mark} ${id}`);
    return route.fulfill({
      json: {
        updated: 1,
        unread_by_session: mark === 'unread' ? { [id]: 1 } : {},
        marked_unread: mark === 'unread' ? [id] : [],
      },
    });
  });

  await page.route('**/api/sessions/*/restore', async (route) => {
    const match = /\/api\/sessions\/([^/]+)\/restore/.exec(route.request().url());
    const id = match ? decodeURIComponent(match[1]!) : '';
    restoreCalls.push(id);
    archived.delete(id);
    const row = byId.get(id)!;
    await route.fulfill({ json: { session: { ...row, status: 'active' } } });
    await page.evaluate(
      (payload) => {
        (window as unknown as { __emitSse?: (type: string, data: object) => void }).__emitSse?.(
          'session.activity',
          payload,
        );
      },
      {
        session_id: id,
        scope_id: row.scope_id,
        project_id: row.project_id,
        event: 'restored',
      },
    );
  });

  await page.route('**/api/archived-chats**', (route) =>
    route.fulfill({
      json: { total: archivedBase + archived.size, rows: [], next: null },
    }),
  );

  const server = { leaveMs: 0 };
  await page.route('**/api/sessions/*', async (route) => {
    if (route.request().method() === 'DELETE') {
      const id = decodeURIComponent(route.request().url().split('/api/sessions/')[1]!.split('?')[0]!);
      archiveCalls.push(id);
      await new Promise((resolve) => setTimeout(resolve, server.leaveMs));
      archived.add(id);
      const row = byId.get(id)!;
      await route.fulfill({ json: { ...row, status: 'archived' } });
      if (emitArchivedSse) {
        await page.evaluate(
          (payload) => {
            (window as unknown as { __emitSse?: (type: string, data: object) => void }).__emitSse?.(
              'session.activity',
              payload,
            );
          },
          {
            session_id: id,
            scope_id: row.scope_id,
            project_id: row.project_id,
            event: 'archived',
          },
        );
      }
      return;
    }
    return route.fallback();
  });

  await page.setViewportSize(viewport);
  await open(page, path, { lang: 'en', theme: 'light' });
  await expect(page.locator('[data-topic="top_end_1"]')).toBeVisible();
  return { denied, archiveCalls, restoreCalls, markCalls, server };
}

async function cdpDrag(
  cdp: CDPSession,
  page: Page,
  from: { x: number; y: number },
  dx: number,
  dy: number,
  steps = 8,
  holdMs = 200,
) {
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [from] });
  for (let i = 1; i <= steps; i += 1) {
    await page.waitForTimeout(16);
    await cdp.send('Input.dispatchTouchEvent', {
      type: 'touchMove',
      touchPoints: [
        {
          x: Math.round(from.x + (dx * i) / steps),
          y: Math.round(from.y + (dy * i) / steps),
        },
      ],
    });
  }
  await page.waitForTimeout(holdMs);
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
}

async function pointerTouchDrag(page: Page, selector: string, dx: number, dy: number) {
  await page.evaluate(
    ({ sel, deltaX, deltaY }) => {
      const target = document.querySelector<HTMLElement>(sel)!;
      const rect = target.getBoundingClientRect();
      const startX = Math.round(deltaX < 0 ? rect.right - 40 : rect.left + 60);
      const startY = Math.round(rect.top + rect.height / 2);
      const fire = (type: string, x: number, y: number) => {
        target.dispatchEvent(
          new PointerEvent(type, {
            bubbles: true,
            cancelable: true,
            pointerId: 1,
            pointerType: 'touch',
            isPrimary: true,
            button: 0,
            clientX: x,
            clientY: y,
          }),
        );
      };
      fire('pointerdown', startX, startY);
      const steps = 6;
      for (let i = 1; i <= steps; i += 1) {
        fire(
          'pointermove',
          Math.round(startX + (deltaX * i) / steps),
          Math.round(startY + (deltaY * i) / steps),
        );
      }
      fire('pointerup', startX + deltaX, startY + deltaY);
    },
    { sel: selector, deltaX: dx, deltaY: dy },
  );
}

const settledTx = async (page: Page, id: string): Promise<number> => {
  const slider = page.locator(`[data-flip-id="${id}"] [data-swipe-slider]`);
  await slider.evaluate((el) =>
    Promise.all(el.getAnimations().map((animation) => animation.finished.catch(() => undefined))),
  );
  return slider.evaluate((el) => {
    const transform = getComputedStyle(el).transform;
    const match = /matrix\(([^)]+)\)/.exec(transform);
    return match ? Number(match[1].split(',')[4]) : 0;
  });
};

test('phone topic row swipe opens and stays on either side, End + Undo works, Archive opens confirm dialog, marking goes there and back, tap closes without navigating, and down still scrolls', async ({
  page,
  browserName,
}) => {
  const { denied, archiveCalls, restoreCalls, markCalls } = await mountTopicSwipeFixture(page);
  const cdp = browserName === 'chromium' ? await page.context().newCDPSession(page) : null;

  const pullRow = async (id: string, dx: number) => {
    const link = page.locator(`a[data-topic="${id}"]`);
    await link.scrollIntoViewIfNeeded();
    if (cdp) {
      const box = (await link.boundingBox())!;
      const x = dx < 0 ? box.x + box.width - 36 : box.x + 60;
      await cdpDrag(cdp, page, { x: Math.round(x), y: Math.round(box.y + box.height / 2) }, dx, 0);
    } else {
      await pointerTouchDrag(page, `a[data-topic="${id}"]`, dx, 0);
    }
  };

  // 1. Pull partner topic right, let go -> stays open at 78px and causes no horizontal overflow.
  await pullRow('top_end_1', 96);
  await expect.poll(() => settledTx(page, 'top_end_1')).toBeGreaterThanOrEqual(76);
  const noHorizontalOverflow = await page.evaluate(() => {
    const scroller = document.querySelector<HTMLElement>('#app-shell-scroll');
    return (
      document.documentElement.scrollWidth <= window.innerWidth &&
      (!scroller || scroller.scrollWidth <= scroller.clientWidth)
    );
  });
  expect(noHorizontalOverflow).toBe(true);

  // 2. Tap on the open row itself closes it and does NOT open the chat.
  const openLink = page.locator('a[data-topic="top_end_1"]');
  const openBox = (await openLink.boundingBox())!;
  await page.mouse.click(Math.max(40, openBox.x + 140), openBox.y + openBox.height / 2);
  await expect.poll(() => settledTx(page, 'top_end_1')).toBe(0);
  expect(page.url()).toContain('/projects');

  // 3. Pull partner topic right again, tap End -> row leaves, toast shows 「Topic ended」 + 「Undo」, Undo brings it back.
  await pullRow('top_end_1', 96);
  await expect.poll(() => settledTx(page, 'top_end_1')).toBeGreaterThanOrEqual(76);
  const endBtn = page.locator('[data-flip-id="top_end_1"] [data-topic-swipe-action="end"]');
  await expect(endBtn).toBeVisible();
  await endBtn.click();

  await expect(page.locator('a[data-topic="top_end_1"]')).toHaveCount(0);
  expect(archiveCalls).toEqual(['top_end_1']);

  const undoBtn = page.getByRole('button', { name: 'Undo' });
  await expect(undoBtn).toBeVisible();
  await undoBtn.click();
  await expect.poll(() => restoreCalls).toEqual(['top_end_1']);
  await expect(page.locator('a[data-topic="top_end_1"]')).toBeVisible({ timeout: 5_000 });

  // 4. Ordinary chat pulls right to reveal Archive; tapping opens ArchiveSessionDialog; Cancel keeps it closed in place
  //    and leaves the focus on the row.
  await pullRow('top_chat_1', 96);
  await expect.poll(() => settledTx(page, 'top_chat_1')).toBeGreaterThanOrEqual(76);
  const archiveBtn = page.locator('[data-flip-id="top_chat_1"] [data-topic-swipe-action="archive"]');
  await expect(archiveBtn).toBeVisible();
  await archiveBtn.click();

  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.locator('a[data-topic="top_chat_1"]')).toBeVisible();
  await expect.poll(() => settledTx(page, 'top_chat_1')).toBe(0);
  await expect(page.locator('a[data-topic="top_chat_1"]')).toBeFocused();
  // Focus on the covered button must not scroll its holder to show it.
  const holderScroll = await archiveBtn.evaluate((button: HTMLElement) => {
    button.focus();
    return button.closest('[data-swipe-side]')!.parentElement!.scrollLeft;
  });
  expect(holderScroll).toBe(0);
  expect(archiveCalls).toEqual(['top_end_1']);

  // 5. Pull left -> Mark unread: the count comes, nothing leaves; one more pull offers Read and takes it back.
  const chatRow = page.locator('[data-flip-id="top_chat_1"]');
  for (const [action, count] of [['unread', 1], ['read', 0]] as const) {
    await pullRow('top_chat_1', -96);
    await expect.poll(() => settledTx(page, 'top_chat_1')).toBeLessThanOrEqual(-76);
    await chatRow.locator(`[data-topic-swipe-action="${action}"]`).click();
    await expect(chatRow.locator('[data-unread-count]')).toHaveCount(count);
    await expect.poll(() => settledTx(page, 'top_chat_1')).toBe(0);
  }
  expect(markCalls).toEqual(['unread top_chat_1', 'read top_chat_1']);
  expect(archiveCalls).toEqual(['top_end_1']);
  expect(page.url()).toContain('/projects');

  // 6. Real touch drag in Chromium: 30 deg & 45 deg left-down open the row without scrolling the list,
  //    while a 70 deg steep drag scrolls the list without moving the row.
  if (cdp) {
    const scroller = page.locator('#app-shell-scroll');

    // From the left edge of the screen, a pull to the right is the system's Back: the row stays.
    const edgeBox = (await chatRow.boundingBox())!;
    await cdpDrag(cdp, page, { x: 12, y: Math.round(edgeBox.y + edgeBox.height / 2) }, 96, 0);
    expect(await settledTx(page, 'top_chat_1')).toBe(0);

    // Scroll down partway first so a left-down (+dy) drag WOULD scroll the list back up unless prevented.
    await scroller.evaluate((el) => {
      el.scrollTop = 120;
    });
    const baseScroll = await scroller.evaluate((el) => el.scrollTop);
    expect(baseScroll).toBeGreaterThanOrEqual(100);

    // 30 deg left-down (dx = -96, dy = +55): opens and does not scroll.
    const row30 = page.locator('a[data-topic="top_fill_1"]');
    const box30 = (await row30.boundingBox())!;
    await cdpDrag(
      cdp,
      page,
      { x: Math.round(box30.x + box30.width - 36), y: Math.round(box30.y + box30.height / 2) },
      -96,
      55,
      10,
      200,
    );
    await expect.poll(() => settledTx(page, 'top_fill_1')).toBeLessThanOrEqual(-76);
    expect(Math.abs((await scroller.evaluate((el) => el.scrollTop)) - baseScroll)).toBeLessThanOrEqual(2);

    // Tap to close top_fill_1.
    const closeBox = (await row30.boundingBox())!;
    await page.mouse.click(Math.max(40, closeBox.x + 120), closeBox.y + closeBox.height / 2);
    await expect.poll(() => settledTx(page, 'top_fill_1')).toBe(0);

    // 45 deg left-down (dx = -96, dy = +96): opens and does not scroll.
    const box45 = (await row30.boundingBox())!;
    await cdpDrag(
      cdp,
      page,
      { x: Math.round(box45.x + box45.width - 36), y: Math.round(box45.y + box45.height / 2) },
      -96,
      96,
      10,
      200,
    );
    await expect.poll(() => settledTx(page, 'top_fill_1')).toBeLessThanOrEqual(-76);
    expect(Math.abs((await scroller.evaluate((el) => el.scrollTop)) - baseScroll)).toBeLessThanOrEqual(2);

    // Close again, then drag at 70 deg steep (dx = -65, dy = -180): must scroll the list, row stays at 0.
    const closeBox2 = (await row30.boundingBox())!;
    await page.mouse.click(Math.max(40, closeBox2.x + 120), closeBox2.y + closeBox2.height / 2);
    await expect.poll(() => settledTx(page, 'top_fill_1')).toBe(0);

    const box70 = (await row30.boundingBox())!;
    await cdpDrag(
      cdp,
      page,
      { x: Math.round(box70.x + box70.width / 2), y: Math.round(box70.y + box70.height / 2) },
      -65,
      -180,
      10,
      40,
    );
    await expect.poll(() => scroller.evaluate((el) => el.scrollTop)).toBeGreaterThan(baseScroll + 80);
    expect(await settledTx(page, 'top_fill_1')).toBe(0);
    expect(page.url()).toContain('/projects');
  }

  expect(denied).toEqual([]);
});

test('a topic ended from its open row never opens again on its way out, whenever the server lets it go', async ({
  page,
  browserName,
}) => {
  const { server, archiveCalls } = await mountTopicSwipeFixture(page);
  const cdp = browserName === 'chromium' ? await page.context().newCDPSession(page) : null;
  let copiesSeen = 0;

  // The row springs shut in about 290 ms: removed at its start, on the way, near rest, and after it.
  for (const [index, leaveMs] of [0, 60, 120, 180, 240, 450].entries()) {
    const id = `top_fill_${index}`;
    const row = page.locator(`[data-flip-id="${id}"]`);
    const box = (await row.boundingBox())!;
    if (cdp) await cdpDrag(cdp, page, { x: Math.round(box.x + 60), y: Math.round(box.y + box.height / 2) }, 96, 0);
    else await pointerTouchDrag(page, `a[data-topic="${id}"]`, 96, 0);
    await expect.poll(() => settledTx(page, id)).toBeGreaterThanOrEqual(76);
    server.leaveMs = leaveMs;

    // From the tap on: how far the card stands off its place, in the row at every frame and in the copy that
    // leaves when it is drawn. (The copy lives 160 ms, less than a frame of a slow headless WebKit.)
    const seen = await page.evaluate(async (rowId) => {
      const offset = (slider: Element | null) =>
        slider ? slider.getBoundingClientRect().left - slider.parentElement!.getBoundingClientRect().left : null;
      const live = () => document.querySelector(`[data-flip-id="${rowId}"] [data-swipe-slider]`);
      const frames: { at: number; copy: boolean }[] = [];
      const copies = new MutationObserver((records) => {
        for (const node of records.flatMap((record) => [...record.addedNodes])) {
          if (!(node instanceof HTMLElement) || !node.hasAttribute('data-flip-ghost')) continue;
          const at = offset(node.querySelector('[data-swipe-slider]'));
          if (at !== null) frames.push({ at, copy: true });
        }
      });
      copies.observe(document.body, { childList: true, subtree: true });
      document.querySelector<HTMLElement>(`[data-flip-id="${rowId}"] [data-topic-swipe-action="end"]`)!.click();
      const start = performance.now();
      let gone = 0;
      while (performance.now() - start < 3_000 && (gone === 0 || performance.now() - gone < 400)) {
        await new Promise((resolve) => requestAnimationFrame(resolve));
        const row = offset(live());
        if (row === null && gone === 0) gone = performance.now();
        if (row !== null) frames.push({ at: row, copy: false });
      }
      copies.disconnect();
      return frames;
    }, id);

    copiesSeen += seen.some((frame) => frame.copy) ? 1 : 0;
    let nearest = Number.POSITIVE_INFINITY;
    for (const frame of seen) {
      expect(frame.at, `${leaveMs} ms: ${JSON.stringify(seen)}`).toBeLessThanOrEqual(nearest + 1);
      nearest = Math.min(nearest, frame.at);
    }
    await expect(row).toHaveCount(0);
    await expect(page.locator('[data-flip-ghost]')).toHaveCount(0);
    // Longer than a burst of changes, in which rows only fade.
    await page.waitForTimeout(700);
  }
  expect(copiesSeen).toBeGreaterThanOrEqual(5);
  expect(archiveCalls).toHaveLength(6);
});

for (const surface of ['desktop', 'phone'] as const) {
  test(`ArchivedChatsRow glides with the list and never overlaps its neighbour when a topic ends (${surface})`, async ({
    page,
    browserName,
  }) => {
    const isDesktop = surface === 'desktop';
    const { denied, archiveCalls } = await mountTopicSwipeFixture(page, {
      viewport: isDesktop ? DESKTOP : NARROW,
      path: isDesktop ? '/inbox' : '/projects',
      fillCount: 1,
      projectCount: 1,
      archivedBase: 0,
      emitArchivedSse: true,
    });
    const cdp = browserName === 'chromium' ? await page.context().newCDPSession(page) : null;

    const triggerEndAndMeasureOverlap = async (rowId: string) => {
      const rowSelector = isDesktop ? `[data-topic="${rowId}"] > button` : `a[data-topic="${rowId}"]`;
      const target = page.locator(rowSelector);
      await expect(target).toBeVisible();
      if (cdp && !isDesktop) {
        const box = (await target.boundingBox())!;
        await cdpDrag(cdp, page, { x: Math.round(box.x + 60), y: Math.round(box.y + box.height / 2) }, 96, 0);
      } else {
        await pointerTouchDrag(page, rowSelector, 96, 0);
      }
      await expect.poll(() => settledTx(page, rowId)).toBeGreaterThanOrEqual(76);

      // Read every frame from the tap on (and whenever FlipList mounts a ghost or ArchivedChatsRow mounts,
      // so even slow headless WebKit frames catch transient overlap).
      const result = await page.evaluate(async (id) => {
        const samples: { t: number; lastBottom: number; archivedTop: number; overlap: number; cause: string }[] = [];
        const sample = (cause: string) => {
          const last = document.querySelector<HTMLElement>('[data-flip-id="project:proj-1"]');
          const archived = document.querySelector<HTMLElement>('[data-archived-entry]');
          if (!last || !archived) return;
          const lastBottom = last.getBoundingClientRect().bottom;
          const archivedTop = archived.getBoundingClientRect().top;
          samples.push({
            t: Math.round(performance.now() - started),
            lastBottom: Math.round(lastBottom * 10) / 10,
            archivedTop: Math.round(archivedTop * 10) / 10,
            overlap: Math.round((lastBottom - archivedTop) * 10) / 10,
            cause,
          });
        };
        const started = performance.now();
        let ghostsSeen = 0;
        const observer = new MutationObserver((records) => {
          for (const node of records.flatMap((record) => [...record.addedNodes])) {
            if (node instanceof HTMLElement && node.hasAttribute('data-flip-ghost')) ghostsSeen += 1;
          }
          sample('mutation');
        });
        observer.observe(document.body, { childList: true, subtree: true });

        document.querySelector<HTMLElement>(`[data-flip-id="${id}"] [data-topic-swipe-action="end"]`)!.click();
        let gone = 0;
        while (performance.now() - started < 3_000 && (gone === 0 || performance.now() - gone < 800)) {
          await new Promise((resolve) => requestAnimationFrame(resolve));
          if (!document.querySelector(`[data-flip-id="${id}"]`) && gone === 0) gone = performance.now();
          sample('raf');
        }
        observer.disconnect();
        return { samples, ghostsSeen };
      }, rowId);

      await expect(page.locator(`[data-flip-id="${rowId}"]`)).toHaveCount(0);
      await expect(page.locator('[data-flip-ghost]')).toHaveCount(0);
      return result;
    };

    // 1. First ended topic (count 0 -> 1): ArchivedChatsRow appears for the first time while proj-1 glides up.
    await expect(page.locator('[data-archived-entry]')).toHaveCount(0);
    const first = await triggerEndAndMeasureOverlap('top_end_1');
    await expect(page.locator('[data-archived-entry]')).toBeVisible();
    expect(first.samples.length).toBeGreaterThan(0);
    for (const frame of first.samples) {
      expect(frame.overlap, `${surface} 0->1 overlap at ${frame.t}ms (${frame.cause}): ${JSON.stringify(frame)}`).toBeLessThanOrEqual(2);
    }
    const restingGap = await page.evaluate(() => {
      const last = document.querySelector<HTMLElement>('[data-flip-id="project:proj-1"]')!;
      const archived = document.querySelector<HTMLElement>('[data-archived-entry]')!;
      return Math.round(archived.getBoundingClientRect().top - last.getBoundingClientRect().bottom);
    });
    expect(restingGap).toBe(isDesktop ? 2 : 8);

    // 2. Second ended topic (count 1 -> 2): ArchivedChatsRow is already visible and glides in lockstep with proj-1.
    await page.waitForTimeout(1100);
    const second = await triggerEndAndMeasureOverlap('top_fill_0');
    expect(second.samples.length).toBeGreaterThan(0);
    for (const frame of second.samples) {
      expect(frame.overlap, `${surface} 1->2 overlap at ${frame.t}ms (${frame.cause}): ${JSON.stringify(frame)}`).toBeLessThanOrEqual(2);
    }
    expect(archiveCalls).toEqual(['top_end_1', 'top_fill_0']);
    expect(denied).toEqual([]);
  });
}
