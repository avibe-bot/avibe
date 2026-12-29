import type { CDPSession, Page, WebSocketRoute } from '@playwright/test';
import { expect, stubVoiceWorklet, test } from '../support/browserTest';
import en from '../../src/i18n/en.json' with { type: 'json' };
import zh from '../../src/i18n/zh.json' with { type: 'json' };
import { DESKTOP, NARROW, open, serveProduct, type Lang } from './support';

// Variant 2 Inbox E2E coverage:
// - 54 px row height for both read and unread rows
// - touch swipe marks an unread row read without opening it
// - desktop hover swaps time -> Mark read in place with zero layout shift
// - Mark all read + Undo 6 s hold, live reply arriving in between, and commit with until_message_id
// - the tab changes only when a person taps it, also with nothing unread
// - 375 px English layout with 99+ unread and a muted kind (no overflow or control overlap)

const NOW = new Date('2026-11-01T08:00:00Z').getTime();
const ago = (minutes: number) => new Date(NOW - minutes * 60_000).toISOString();

const BOTS = [
  { handle: 'main', display_name: '', avatar: { kind: 'mascot' }, role: 'Main Bot', agent_name: 'main', session_id: 'ses_main', builtin: true },
  { handle: 'cso', display_name: 'Security Lead', avatar: { kind: 'emoji', emoji: '🛡️', hue: 200 }, role: 'Security audits', agent_name: 'cso', session_id: 'ses_cso', builtin: false },
  { handle: 'pm', display_name: 'Product Lead', avatar: { kind: 'emoji', emoji: '🧭', hue: 42 }, role: 'Roadmap and backlog', agent_name: 'pm', session_id: 'ses_pm', builtin: false },
];

interface MockInboxOptions {
  lang?: Lang;
  unreadBySession?: Record<string, number>;
  preferences?: { enabled: boolean; bots: boolean; sessions: boolean };
}

async function serveInboxTwo(page: Page, options: MockInboxOptions = {}) {
  const lang = options.lang ?? 'zh';
  const denied = await serveProduct(page, lang);
  await page.clock.setFixedTime(NOW);

  let unreadBySession: Record<string, number> = options.unreadBySession
    ? { ...options.unreadBySession }
    : { ses_pm: 1, ses_in_pr: 2, ses_cso: 128 };

  const makeSessions = () => [
    {
      session_id: 'ses_pm',
      scope_id: null,
      project_id: null,
      project_name: null,
      title: 'Product Lead',
      last_activity_at: ago(1),
      last_message_author: 'agent',
      summary: { text: 'Three options ready for tomorrow morning.' },
      preview_message_id: `msg_ses_pm_${unreadBySession.ses_pm ?? 0}`,
      preview_text: 'Three options ready for tomorrow morning.',
      preview_at: ago(1),
      unread_count: unreadBySession.ses_pm ?? 0,
      unread: (unreadBySession.ses_pm ?? 0) > 0,
    },
    {
      session_id: 'ses_in_pr',
      scope_id: 'scope-1',
      project_id: 'proj-1',
      project_name: 'avibe',
      title: 'Deliver PR #3073',
      agent_backend: 'codex',
      last_activity_at: ago(12),
      last_message_author: 'agent',
      summary: { text: 'CI rerun started after transient SQLite lock.' },
      preview_message_id: `msg_ses_in_pr_${unreadBySession.ses_in_pr ?? 0}`,
      preview_text: 'CI rerun started after transient SQLite lock.',
      preview_at: ago(12),
      unread_count: unreadBySession.ses_in_pr ?? 0,
      unread: (unreadBySession.ses_in_pr ?? 0) > 0,
    },
    {
      session_id: 'ses_cso',
      scope_id: null,
      project_id: null,
      project_name: null,
      title: 'Security Lead',
      last_activity_at: ago(26),
      last_message_author: 'agent',
      summary: { text: 'Found 2 issues in dependencies; upgrading fixes both.' },
      preview_message_id: `msg_ses_cso_${unreadBySession.ses_cso ?? 0}`,
      preview_text: 'Found 2 issues in dependencies; upgrading fixes both.',
      preview_at: ago(26),
      unread_count: unreadBySession.ses_cso ?? 0,
      unread: (unreadBySession.ses_cso ?? 0) > 0,
    },
    {
      session_id: 'ses_in_release',
      scope_id: null,
      project_id: null,
      project_name: null,
      title: 'Friday release check',
      partner: 'main',
      agent_backend: 'vibey',
      last_activity_at: ago(52),
      last_message_author: 'agent',
      summary: { text: 'Only the Desktop signature is left.' },
      preview_message_id: `msg_ses_in_release_${unreadBySession.ses_in_release ?? 0}`,
      preview_text: 'Only the Desktop signature is left.',
      preview_at: ago(52),
      unread_count: unreadBySession.ses_in_release ?? 0,
      unread: (unreadBySession.ses_in_release ?? 0) > 0,
    },
  ];

  const markReadCalls: Array<{ sessionId: string; untilMessageId?: string }> = [];
  let wsRoute: WebSocketRoute | null = null;

  await page.route('**/api/session', (route) =>
    route.fulfill({
      json: {
        remote: false,
        authenticated: true,
        authorization_state: 'current',
        instance_kind: 'personal',
        instance_role: 'owner',
        event_stream_transport: 'websocket-sse-v1',
      },
    }),
  );

  await page.routeWebSocket('**/api/events**', (ws) => {
    wsRoute = ws;
  });

  await page.route('**/api/bots', (route) => route.fulfill({ json: { ok: true, bots: BOTS } }));

  if (options.preferences) {
    await page.route('**/api/notifications/preferences', (route) =>
      route.fulfill({ json: { ok: true, preferences: options.preferences } }),
    );
  }

  await page.route('**/api/inbox/unread-counts', (route) => {
    const counts = Object.values(unreadBySession).filter((n) => n > 0);
    return route.fulfill({
      json: {
        unread_by_session: unreadBySession,
        unread_total: counts.reduce((sum, n) => sum + n, 0),
        unread_sessions: counts.length,
      },
    });
  });

  await page.route('**/api/inbox**', (route) => {
    const url = new URL(route.request().url());
    if (url.pathname === '/api/inbox/unread-counts') return route.fallback();
    const only = url.searchParams.get('session');
    const sessions = makeSessions();
    const counts = Object.values(unreadBySession).filter((n) => n > 0);
    return route.fulfill({
      json: {
        sessions: only ? sessions.filter((s) => s.session_id === only) : sessions,
        next_cursor: null,
        unread_by_session: unreadBySession,
        unread_total: counts.reduce((sum, n) => sum + n, 0),
        unread_sessions: counts.length,
      },
    });
  });

  await page.route('**/api/sessions/*/mark-read', async (route) => {
    const url = new URL(route.request().url());
    const match = url.pathname.match(/\/api\/sessions\/([^/]+)\/mark-read$/);
    const sessionId = match?.[1] ?? '';
    const body = (route.request().postDataJSON() ?? {}) as { until_message_id?: string };
    markReadCalls.push({ sessionId, untilMessageId: body.until_message_id });
    if (sessionId) {
      const next = { ...unreadBySession };
      const current = next[sessionId] ?? 0;
      const cutoffMatch = body.until_message_id?.match(/_(\d+)$/);
      const cleared = cutoffMatch ? Number(cutoffMatch[1]) : current;
      const remaining = Math.max(0, current - cleared);
      if (remaining > 0) next[sessionId] = remaining;
      else delete next[sessionId];
      unreadBySession = next;
    }
    await route.fulfill({
      json: {
        updated: 1,
        unread_counts: {},
        unread_by_session: { ...unreadBySession },
      },
    });
  });

  const emitUnreadChanged = (sessionId: string, unreadCount: number) => {
    const next = { ...unreadBySession };
    if (unreadCount > 0) next[sessionId] = unreadCount;
    else delete next[sessionId];
    unreadBySession = next;
    const updatedRow = makeSessions().find((row) => row.session_id === sessionId);
    if (updatedRow) {
      const sessionEnvelope = { type: 'inbox.session.updated', data: updatedRow };
      wsRoute?.send(`event: inbox.session.updated\ndata: ${JSON.stringify(sessionEnvelope)}\n\n`);
    }
    const unreadEnvelope = {
      type: 'inbox.unread.changed',
      data: {
        session_id: sessionId,
        unread_counts: {},
        unread_by_session: { ...unreadBySession },
      },
    };
    wsRoute?.send(`event: inbox.unread.changed\ndata: ${JSON.stringify(unreadEnvelope)}\n\n`);
  };

  const emit = (type: string, data: object) => wsRoute?.send(`event: ${type}\ndata: ${JSON.stringify({ type, data })}\n\n`);
  return { denied, markReadCalls, emit, emitUnreadChanged, hasSocket: () => wsRoute !== null };
}

async function touchDrag(
  cdp: CDPSession,
  page: Page,
  from: { x: number; y: number },
  dx: number,
  stepsCount = 8,
) {
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [from] });
  for (let i = 1; i <= stepsCount; i += 1) {
    await page.waitForTimeout(16);
    await cdp.send('Input.dispatchTouchEvent', {
      type: 'touchMove',
      touchPoints: [{ x: Math.round(from.x + (dx * i) / stepsCount), y: from.y }],
    });
  }
  await page.waitForTimeout(120);
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
}

test('rows are 54 px tall for both unread and read rows, and desktop hover swaps time in place with zero shift', async ({ page }) => {
  const { denied } = await serveInboxTwo(page, { lang: 'zh' });
  await page.setViewportSize(DESKTOP);
  await open(page, '/inbox', { lang: 'zh', theme: 'light' });

  // Switch to All so both unread (ses_pm, ses_in_pr) and read (ses_in_release) rows are rendered together.
  await page.getByRole('tab', { name: zh.workbench.inbox.filterAll, exact: true }).click();
  const unreadRow = page.locator('[data-inbox-session-id="ses_in_pr"]');
  const readRow = page.locator('[data-inbox-session-id="ses_in_release"]');
  const neighbourRow = page.locator('[data-inbox-session-id="ses_cso"]');
  await expect(unreadRow).toBeVisible();
  await expect(readRow).toBeVisible();

  const unreadBefore = (await unreadRow.boundingBox())!;
  const readBox = (await readRow.boundingBox())!;
  const neighbourBefore = (await neighbourRow.boundingBox())!;
  expect(Math.abs(unreadBefore.height - 54)).toBeLessThanOrEqual(1);
  expect(Math.abs(readBox.height - 54)).toBeLessThanOrEqual(1);

  const timeSlot = unreadRow.locator('[data-inbox-time]');
  const timeBoxBefore = (await timeSlot.boundingBox())!;
  const markReadBtn = unreadRow.getByRole('button', { name: zh.workbench.inbox.markRead });

  // Hover reveals Mark read in the time's place without shifting the row or its neighbour.
  await unreadRow.hover();
  await expect(markReadBtn).toBeVisible();
  const markBtnBox = (await markReadBtn.boundingBox())!;
  const unreadDuring = (await unreadRow.boundingBox())!;
  const neighbourDuring = (await neighbourRow.boundingBox())!;

  expect(Math.abs(unreadDuring.height - unreadBefore.height)).toBeLessThanOrEqual(0.5);
  expect(Math.abs(unreadDuring.y - unreadBefore.y)).toBeLessThanOrEqual(0.5);
  expect(Math.abs(neighbourDuring.y - neighbourBefore.y)).toBeLessThanOrEqual(0.5);
  // Mark read sits on the same second line at the right edge where time stood.
  expect(Math.abs(markBtnBox.y + markBtnBox.height / 2 - (timeBoxBefore.y + timeBoxBefore.height / 2))).toBeLessThanOrEqual(4);
  expect(Math.abs(markBtnBox.x + markBtnBox.width - (timeBoxBefore.x + timeBoxBefore.width))).toBeLessThanOrEqual(2);
  expect(denied).toEqual([]);
});

test('on a phone, touch swipe marks an unread row read without opening it', async ({ browser }) => {
  const context = await browser.newContext({
    viewport: NARROW,
    hasTouch: true,
    isMobile: true,
  });
  await stubVoiceWorklet(context);
  const page = await context.newPage();
  try {
    const { denied, markReadCalls } = await serveInboxTwo(page, { lang: 'zh' });
    await open(page, '/inbox', { lang: 'zh', theme: 'light' });

    const row = page.locator('[data-inbox-session-id="ses_in_pr"]');
    await expect(row).toBeVisible();
    const box = (await row.boundingBox())!;
    expect(Math.abs(box.height - 54)).toBeLessThanOrEqual(1);

    const cdp = await context.newCDPSession(page);
    await touchDrag(cdp, page, { x: box.x + box.width - 36, y: box.y + box.height / 2 }, -box.width * 0.45);

    await expect(row).toHaveCount(0);
    await expect(page).toHaveURL(/\/inbox/);
    await expect.poll(() => markReadCalls.map((call) => call.sessionId)).toEqual(['ses_in_pr']);
    expect(denied).toEqual([]);
  } finally {
    await context.close();
  }
});

test('Mark all read holds writes for Undo, shows a mid-hold reply, restores on Undo, and commits with until_message_id on navigation', async ({ page }) => {
  const { denied, markReadCalls, emitUnreadChanged, hasSocket } = await serveInboxTwo(page, {
    lang: 'zh',
    unreadBySession: { ses_pm: 1, ses_in_pr: 2 },
  });
  await page.setViewportSize(DESKTOP);
  await open(page, '/inbox', { lang: 'zh', theme: 'light' });

  await expect(page.locator('[data-inbox-session-id="ses_pm"]')).toBeVisible();
  await expect(page.locator('[data-inbox-session-id="ses_in_pr"]')).toBeVisible();
  await expect.poll(hasSocket).toBe(true);

  // Tap Mark all read: rows clear immediately, toast offers Undo, ZERO writes sent yet.
  await page.locator('[data-inbox-markall]').click();
  await expect(page.locator('[data-inbox-session-id]')).toHaveCount(0);
  await expect(page.getByText(zh.workbench.inbox.allMarkedRead)).toBeVisible();
  const undoBtn = page.getByRole('button', { name: zh.common.undo });
  await expect(undoBtn).toBeVisible();
  expect(markReadCalls).toEqual([]);

  // A new reply arrives in ses_in_pr during the hold (2 -> 3): only the 1 new reply surfaces.
  emitUnreadChanged('ses_in_pr', 3);
  const prRow = page.locator('[data-inbox-session-id="ses_in_pr"]');
  await expect(prRow).toBeVisible();
  await expect(prRow.locator('[data-unread-count]')).toHaveText('1');
  expect(markReadCalls).toEqual([]);

  // Tap Undo: drops held writes, restores server counts (ses_pm: 1, ses_in_pr: 3).
  await undoBtn.click();
  // Its toast fades out before the next one comes.
  await expect(page.getByText(zh.workbench.inbox.allMarkedRead)).toHaveCount(0);
  await expect(page.locator('[data-inbox-session-id="ses_pm"]')).toBeVisible();
  await expect(prRow.locator('[data-unread-count]')).toHaveText('3');
  expect(markReadCalls).toEqual([]);

  // Tap Mark all read again, let a reply arrive on ses_in_pr (3 -> 4), then navigate inside the app.
  await page.locator('[data-inbox-markall]').click();
  await expect(page.getByText(zh.workbench.inbox.allMarkedRead)).toBeVisible();
  emitUnreadChanged('ses_in_pr', 4);
  await expect(prRow.locator('[data-unread-count]')).toHaveText('1');

  // Navigating inside the app commits all held writes with their captured preview_message_id and dismisses the toast.
  await page.locator('aside a[href="/"]').first().click();
  await expect.poll(() => markReadCalls.length).toBe(2);
  expect(markReadCalls).toEqual(
    expect.arrayContaining([
      { sessionId: 'ses_pm', untilMessageId: 'msg_ses_pm_1' },
      { sessionId: 'ses_in_pr', untilMessageId: 'msg_ses_in_pr_3' },
    ]),
  );
  await expect(page.getByText(zh.workbench.inbox.allMarkedRead)).toHaveCount(0);
  // The reply that arrived after msg_ses_in_pr_3 remains unread on the sidebar Inbox link.
  await expect(page.locator('aside a[href="/inbox"]')).toContainText('1');
  expect(denied).toEqual([]);
});

test('the tab changes only when a person taps it: with the last one read, Unread stays open and says so', async ({ page }) => {
  const { denied } = await serveInboxTwo(page, { lang: 'zh', unreadBySession: { ses_pm: 1 } });
  await page.setViewportSize(DESKTOP);
  await open(page, '/inbox', { lang: 'zh', theme: 'light' });
  const unreadTab = page.getByRole('tab', { name: new RegExp(`^${zh.workbench.inbox.filterUnread}`) });
  const allTab = page.getByRole('tab', { name: zh.workbench.inbox.filterAll, exact: true });

  // Read the last one: the list is empty and says so, in the tab he is in.
  const row = page.locator('[data-inbox-session-id="ses_pm"]');
  await row.hover();
  await row.getByRole('button', { name: zh.workbench.inbox.markRead }).click();
  await expect(page.locator('[data-inbox-empty]')).toHaveText(zh.workbench.inbox.allClearTitle);
  await expect(unreadTab).toHaveAttribute('aria-selected', 'true');

  // The same after leaving and coming back, and after a fresh load.
  await page.locator('aside a[href="/"]').first().click();
  await page.goBack();
  await expect(page.locator('[data-inbox-empty]')).toBeVisible();
  await expect(unreadTab).toHaveAttribute('aria-selected', 'true');
  await page.reload();
  await expect(page.locator('[data-inbox-empty]')).toBeVisible();
  await expect(unreadTab).toHaveAttribute('aria-selected', 'true');

  // All lasts as long as this visit: a fresh load stands on Unread again.
  await allTab.click();
  await expect(page.locator('[data-inbox-session-id]')).toHaveCount(4);
  await page.reload();
  await expect(page.locator('[data-inbox-empty]')).toBeVisible();
  await expect(unreadTab).toHaveAttribute('aria-selected', 'true');
  expect(denied).toEqual([]);
});

// Owner, 2026-12-29: whoever comes to the Inbox stands on Unread; going back finds the tab and the place.
for (const device of ['desktop', 'phone'] as const) {
  test(`to-dos are worked through one by one: back finds the tab and the place, coming anew opens Unread (${device})`, async ({ page }) => {
    const { denied, emit } = await serveInboxTwo(page, { lang: 'zh', unreadBySession: { ses_pm: 1 } });
    let todos = Array.from({ length: 60 }, (_, index) => ({
      id: `td-${index}`, kind: 'message', session_id: 'ses_pm', message_id: `msg_td_${index}`, n: index + 1,
      line: `待办第 ${index} 条`, words: null, hurry: null, partner: 'main', topic: '发布清单',
      by: { kind: 'me' }, at: ago(5 + index), answered_at: null as string | null, answered_by: null as { kind: 'me' } | null,
    }));
    await page.route('**/api/todos', (route) => route.fulfill({ json: { todos, struck_today: [], server_time: new Date().toISOString() } }));
    // The conversation the to-dos stand in.
    const session = {
      id: 'ses_pm', scope_id: null, project_id: null, title: 'Product Lead', agent_id: 'agt-codex', agent_name: 'codex', agent_backend: 'codex',
      model: null, reasoning_effort: null, status: 'active', agent_status: 'idle', pinned: false, workdir: '/fixture', native_session_id: null,
      metadata: {}, created_at: ago(90), updated_at: ago(5),
    };
    const turn_state = {
      in_flight: false, foreground: 'idle', native_turn_started: false, pending_input_count: 0,
      background_activities: [], pending_activity_output_count: 0, connection: 'connected',
    };
    await page.route('**/api/sessions/ses_pm', (route) => route.fulfill({ json: session }));
    await page.route('**/api/sessions/ses_pm/bootstrap**', (route) => route.fulfill({ json: {
      session, capabilities: { can_chat: true }, agents: [], default_agent_name: 'codex', config: { ui: {} }, messages: [], queued: [],
      next_after_id: null, next_before_id: null, draft: { text: '', updated_at: null }, turn_state,
    } }));
    await page.route('**/api/sessions/ses_pm/messages**', (route) => route.fulfill({ json: { messages: [], next_after_id: null, next_before_id: null } }));
    await page.route('**/api/sessions/ses_pm/queue', (route) => route.fulfill({ json: { queued: [] } }));
    await page.route('**/api/sessions/ses_pm/turn-state', (route) => route.fulfill({ json: turn_state }));
    await page.route('**/api/sessions/ses_pm/activity**', (route) => route.fulfill({ json: { groups: [] } }));
    await page.setViewportSize(device === 'phone' ? { width: 390, height: 844 } : DESKTOP);
    await open(page, '/inbox', { lang: 'zh', theme: 'light' });
    const chosen = (tab: string) => expect(page.locator(`[data-inbox-filter="${tab}"]`)).toHaveAttribute('aria-selected', 'true');
    await chosen('unread');
    await page.locator('[data-inbox-filter="todo"]').click();
    // Not the picture the list's motion draws of a row while it moves.
    const todo = (id: string) => page.locator(`[data-todo="${id}"]:not([data-flip-ghost] *)`);
    const row = todo('td-25');
    const top = () => row.evaluate((node) => node.getBoundingClientRect().top);

    for (const way of ['history', 'arrow'] as const) {
      await row.evaluate((node) => node.scrollIntoView({ block: 'center' }));
      const before = await top();
      await row.getByRole('link').click();
      await expect(page).toHaveURL(/\/chat\/ses_pm/);
      await expect(page.locator('[data-chat-header]')).toBeVisible();
      if (way === 'arrow' && device === 'phone') await page.locator('[data-chat-header] button').first().click();
      else await page.goBack();
      await expect(page).toHaveURL(/\/inbox(\?|$)/);
      await chosen('todo');
      await expect.poll(async () => Math.abs((await top()) - before)).toBeLessThan(2);
    }

    // The topmost one in view is answered in its chat and moves down to the answered ones: he stays
    // where he was, with the next one to do, and does not follow it to the end of the list.
    const next = todo('td-26');
    const nextTop = () => next.evaluate((node) => node.getBoundingClientRect().top);
    await page.evaluate(() => {
      const shell = document.getElementById('app-shell-scroll')!;
      const owner = getComputedStyle(shell).overflowY === 'visible' ? document.scrollingElement! : shell;
      const edge = owner === document.scrollingElement ? 0 : owner.getBoundingClientRect().top;
      owner.scrollTop += document.querySelector('[data-todo="td-25"]')!.getBoundingClientRect().top - edge;
    });
    const place = await nextTop();
    // Pressed where it stands: a driven click would first scroll a row at the very edge.
    await row.getByRole('link').evaluate((node: HTMLElement) => node.click());
    await expect(page.locator('[data-chat-header]')).toBeVisible();
    todos = [...todos.filter((each) => each.id !== 'td-25'), { ...todos[25], answered_at: new Date().toISOString(), answered_by: { kind: 'me' } }];
    const reread = page.waitForResponse('**/api/todos');
    emit('todos.changed', { session_id: 'ses_pm' });
    await reread;
    await page.goBack();
    await chosen('todo');
    await expect(row).toHaveAttribute('data-todo-answered', '');
    // The list may close up by the one row that left, when the answer is read only after he is back.
    await expect.poll(async () => Math.abs((await nextTop()) - place)).toBeLessThanOrEqual(60);

    // From another page, and after a fresh start, it is Unread.
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.locator('a[href="/projects"]:visible, aside a[href="/"]:visible').first().click();
    await expect(page).not.toHaveURL(/\/inbox(\?|$)/);
    await page.locator('a[href="/inbox"]:visible').first().click();
    await expect(page).toHaveURL(/\/inbox(\?|$)/);
    await chosen('unread');
    await page.mouse.move(900, 700); // Off the sidebar's icon, whose list would open over the page.
    await page.locator('[data-inbox-filter="todo"]').click();
    await chosen('todo');
    await page.reload();
    await chosen('unread');
    expect(denied).toEqual([]);
  });
}

test('375 px English phone with 99+ unread and muted sessions has no overflow and shows muted styling', async ({ page }) => {
  const manyUnread: Record<string, number> = {
    ses_cso: 128,
    ses_in_pr: 3,
    ...Object.fromEntries(Array.from({ length: 105 }, (_, i) => [`ses_far_${i}`, 1])),
  };
  const { denied } = await serveInboxTwo(page, {
    lang: 'en',
    unreadBySession: manyUnread,
    preferences: { enabled: true, bots: true, sessions: false },
  });
  await page.setViewportSize({ width: 375, height: 812 });
  await open(page, '/inbox', { lang: 'en', theme: 'light' });

  const unreadTab = page.getByRole('tab', { name: new RegExp(`^${en.workbench.inbox.filterUnread}`) });
  await expect(unreadTab).toContainText('99+');

  const bell = page.locator('[data-inbox-bell]');
  await expect(bell).toBeVisible();
  const markAll = page.locator('[data-inbox-markall]');
  await expect(markAll).toBeVisible();

  // Controls fit inside 375 px on one row without horizontal overflow or overlapping each other.
  const scrollWidth = await page.evaluate(() => document.documentElement.scrollWidth);
  expect(scrollWidth).toBeLessThanOrEqual(375);

  const allTabBox = (await page.getByRole('tab', { name: en.workbench.inbox.filterAll, exact: true }).boundingBox())!;
  const bellBox = (await bell.boundingBox())!;
  const markAllBox = (await markAll.boundingBox())!;
  expect(allTabBox.x + allTabBox.width).toBeLessThanOrEqual(markAllBox.x + 1);
  expect(markAllBox.x + markAllBox.width).toBeLessThanOrEqual(bellBox.x + 1);
  expect(bellBox.x + bellBox.width).toBeLessThanOrEqual(375);
  expect(Math.abs(allTabBox.y + allTabBox.height / 2 - (markAllBox.y + markAllBox.height / 2))).toBeLessThanOrEqual(6);

  // Unmuted Bot row keeps the mint count pill with 99+; muted Session row uses the quiet grey pill.
  const csoPill = page.locator('[data-inbox-session-id="ses_cso"] [data-unread-count]');
  const prPill = page.locator('[data-inbox-session-id="ses_in_pr"] [data-unread-count]');
  await expect(csoPill).toHaveText('99+');
  await expect(csoPill).toHaveClass(/bg-mint/);
  await expect(prPill).not.toHaveClass(/bg-mint/);
  await expect(prPill).toHaveClass(/bg-foreground/);
  expect(denied).toEqual([]);
});
