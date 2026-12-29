import type { CDPSession, Page } from '@playwright/test';

import { expect, test } from '../support/browserTest';
import { NARROW, open, serveProduct } from './support';

// Real-touch end-to-end walk of 待办 and 收藏 (PR B):
// 1. Put a whole message in 待办 and 收藏 from the bubble bar.
// 2. Put chosen words in 待办 and 收藏 from the selection toolbar.
// 3. Press a quick-reply button on a message with an existing partner to-do -> row turns pale
//    ("You answered") and drops from the tab badge count.
// 4. Open a chosen-words to-do row -> navigates to the message and lights up those words once.
// 5. Strike a waiting row by real touch left-swipe -> moves to "Crossed off today"; tap "Put back"
//    -> returns to the waiting list.
// 6. On /search, swipe a 收藏 row left by real touch -> removes it with "Removed from Saved" + "Undo"
//    toast; tap Undo -> restores it; swipe left again -> stays gone.
// Runs headless with clipboard stubbed (no native clipboard, keychain, or window focus).

type TodoItem = {
  id: string;
  message_id: string;
  n: number;
  session_id: string;
  partner: string;
  topic: string | null;
  kind: 'message';
  line: string;
  words: { text: string; nth: number; of: number } | null;
  hurry: 'urgent' | 'later' | null;
  by: { kind: 'me' } | { kind: 'partner' };
  at: string;
  answered_at: string | null;
  answered_by: { kind: 'me' } | null;
};

type StruckItem = TodoItem & {
  struck_by: { kind: 'me' };
  struck_at: string;
  why: null;
};

type KeepItem = {
  id: string;
  message_id: string;
  session_id: string;
  partner: string | null;
  topic: string | null;
  title: string | null;
  line: string;
  words: { text: string; nth: number; of: number } | null;
  at: string;
};

async function cdpSwipeLeft(cdp: CDPSession, page: Page, box: { x: number; y: number; width: number; height: number }) {
  const from = { x: Math.round(box.x + box.width - 28), y: Math.round(box.y + box.height / 2) };
  const dx = -Math.round(box.width * 0.55);
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [from] });
  for (let i = 1; i <= 8; i += 1) {
    await page.waitForTimeout(16);
    await cdp.send('Input.dispatchTouchEvent', {
      type: 'touchMove',
      touchPoints: [{ x: Math.round(from.x + (dx * i) / 8), y: from.y }],
    });
  }
  await page.waitForTimeout(60);
  await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
}

async function pointerSwipeLeft(page: Page, selector: string) {
  await page.evaluate((sel) => {
    const target = document.querySelector<HTMLElement>(sel)!;
    const rect = target.getBoundingClientRect();
    const startX = Math.round(rect.right - 28);
    const startY = Math.round(rect.top + rect.height / 2);
    const dx = -Math.round(rect.width * 0.55);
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
    for (let i = 1; i <= 6; i += 1) {
      fire('pointermove', Math.round(startX + (dx * i) / 6), startY);
    }
    fire('pointerup', startX + dx, startY);
  }, selector);
}

async function swipeRowLeft(page: Page, browserName: string, cdp: CDPSession | null, selector: string) {
  const locator = page.locator(selector).first();
  await expect(locator).toBeVisible();
  // Let any in-flight FLIP / settle animation finish before measuring touch coordinates.
  await locator.evaluate((el) =>
    Promise.all(el.getAnimations({ subtree: true }).map((a) => a.finished.catch(() => undefined))),
  );
  if (browserName === 'chromium' && cdp) {
    const box = await locator.boundingBox();
    expect(box).not.toBeNull();
    await cdpSwipeLeft(cdp, page, box!);
  } else {
    await pointerSwipeLeft(page, selector);
  }
}

async function tapTouch(page: Page, browserName: string, cdp: CDPSession | null, selector: string) {
  const locator = page.locator(selector).first();
  await expect(locator).toBeVisible();
  if (browserName === 'chromium' && cdp) {
    const box = await locator.boundingBox();
    expect(box).not.toBeNull();
    const pt = { x: Math.round(box!.x + box!.width / 2), y: Math.round(box!.y + box!.height / 2) };
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [pt] });
    await page.waitForTimeout(30);
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
  } else {
    await locator.click();
  }
}

test.describe('Todo and Saved real-touch walk', () => {
  test.use({ hasTouch: true, isMobile: true, viewport: NARROW });

  test('bar & selection add, pale after button press, swipe strike & put back, swipe unsave with undo', async ({
    page,
    browserName,
  }) => {
    // Isolate clipboard (native + fallback) and provide a controllable SSE EventSource.
    await page.addInitScript(() => {
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: {
          writeText: async () => undefined,
          readText: async () => '',
        },
      });
      document.execCommand = () => true;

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
      (window as unknown as { __emitSse: (type: string, data: object) => void }).__emitSse = (type, data) => {
        for (const stream of streams) {
          stream.dispatchEvent(new MessageEvent(type, { data: JSON.stringify({ type, data }) }));
        }
      };
    });

    await serveProduct(page, 'en');

    const now = Date.now();
    const iso = (offsetSec: number) => new Date(now + offsetSec * 1000).toISOString();
    const roomId = 'top_walk_1';

    const messages: Array<Record<string, unknown>> = [
      {
        id: 'm_q1',
        session_id: roomId,
        scope_id: null,
        platform: 'avibe',
        type: 'result',
        author: 'agent',
        source: 'agent',
        text: 'Ready to ship the new release build today?',
        created_at: iso(-600),
        updated_at: iso(-600),
        delivered_at: iso(-600),
        read_at: iso(-600),
        content: { quick_replies: ['Go ahead', 'Wait'] },
        metadata: { author_backend: 'vibey' },
      },
      {
        id: 'm_w2',
        session_id: roomId,
        scope_id: null,
        platform: 'avibe',
        type: 'result',
        author: 'agent',
        source: 'agent',
        text: 'Review the release checklist before Friday afternoon.',
        created_at: iso(-300),
        updated_at: iso(-300),
        delivered_at: iso(-300),
        read_at: iso(-300),
        content: {},
        metadata: { author_backend: 'vibey' },
      },
    ];

    let nextN = 1;
    let todos: TodoItem[] = [
      {
        id: 'm_q1:0',
        message_id: 'm_q1',
        n: 0,
        session_id: roomId,
        partner: 'main',
        topic: 'Release window',
        kind: 'message',
        line: 'Decide on shipping today',
        words: null,
        hurry: 'urgent',
        by: { kind: 'partner' },
        at: iso(-600),
        answered_at: null,
        answered_by: null,
      },
    ];
    let struckToday: StruckItem[] = [];
    let keeps: KeepItem[] = [];

    const sortTodos = () => {
      const rank: Record<string, number> = { urgent: 0, null: 1, later: 2 };
      const w = todos.filter((t) => !t.answered_at).sort((a, b) => rank[String(a.hurry)] - rank[String(b.hurry)] || a.at.localeCompare(b.at));
      const p = todos.filter((t) => Boolean(t.answered_at)).sort((a, b) => (b.answered_at ?? '').localeCompare(a.answered_at ?? ''));
      todos = [...w, ...p];
    };

    const topicSession = {
      id: roomId,
      scope_id: `avibe::topic::${roomId}`,
      project_id: null,
      title: 'Release window',
      agent_id: null,
      agent_name: null,
      agent_backend: null,
      agent_variant: null,
      model: null,
      reasoning_effort: null,
      status: 'active',
      visibility: 'topic',
      partner: 'main',
      pinned: false,
      agent_status: 'idle',
      workdir: null,
      native_session_id: null,
      created_at: iso(-900),
      updated_at: iso(-300),
      last_active_at: iso(-300),
      metadata: {},
    };

    await page.route('**/api/inbox**', (route) =>
      route.fulfill({
        json: {
          sessions: [
            {
              session_id: roomId,
              scope_id: topicSession.scope_id,
              project_id: null,
              project_name: null,
              title: topicSession.title,
              last_activity_at: iso(-300),
              last_message_author: 'agent',
              partner: 'main',
              agent_backend: 'vibey',
              preview_text: 'Review the release checklist before Friday afternoon.',
              preview_at: iso(-300),
              unread_count: 0,
              unread: false,
            },
          ],
          next_cursor: null,
          unread_by_session: {},
          unread_total: 0,
          unread_sessions: 0,
        },
      }),
    );

    await page.route(`**/api/sessions/${roomId}`, (route) => route.fulfill({ json: topicSession }));
    await page.route(`**/api/sessions/${roomId}/bootstrap**`, (route) =>
      route.fulfill({
        json: {
          session: topicSession,
          capabilities: { can_chat: true },
          agents: [],
          default_agent_name: null,
          config: { ui: {} },
          messages,
          queued: [],
          next_after_id: null,
          next_before_id: null,
          draft: { text: '', updated_at: null },
          turn_state: {
            in_flight: null,
            foreground: 'idle',
            native_turn_started: false,
            pending_input_count: 0,
            background_activities: [],
            pending_activity_output_count: 0,
            connection: 'connected',
          },
        },
      }),
    );
    await page.route(`**/api/sessions/${roomId}/turn-state**`, (route) =>
      route.fulfill({
        json: {
          in_flight: null,
          foreground: 'idle',
          native_turn_started: false,
          pending_input_count: 0,
          background_activities: [],
          pending_activity_output_count: 0,
          connection: 'connected',
        },
      }),
    );
    await page.route(`**/api/sessions/${roomId}/queue**`, (route) => route.fulfill({ json: { queued: [] } }));
    await page.route(`**/api/sessions/${roomId}/browser-handovers**`, (route) => route.fulfill({ json: { handovers: [] } }));
    await page.route(`**/api/sessions/${roomId}/draft**`, (route) => route.fulfill({ json: { text: '', updated_at: null } }));
    await page.route(`**/api/sessions/${roomId}/messages`, async (route) => {
      if (route.request().method() === 'POST') {
        const body = route.request().postDataJSON() as { text?: string; metadata?: { quick_reply_for?: string } };
        const createdAt = new Date().toISOString();
        const reply = {
          id: `m_user_${Date.now()}`,
          session_id: roomId,
          scope_id: null,
          platform: 'avibe',
          type: 'user',
          author: 'user',
          source: 'user',
          text: body.text ?? '',
          created_at: createdAt,
          updated_at: createdAt,
          delivered_at: createdAt,
          read_at: createdAt,
          content: {},
          metadata: body.metadata ?? {},
        };
        messages.push(reply);
        if (body.metadata?.quick_reply_for === 'm_q1') {
          messages[0] = {
            ...messages[0],
            content: { ...(messages[0].content as object), quick_reply_chosen: body.text ?? 'Go ahead' },
          };
          todos = todos.map((t) =>
            t.id === 'm_q1:0' ? { ...t, answered_at: createdAt, answered_by: { kind: 'me' } } : t,
          );
          sortTodos();
          await route.fulfill({ json: reply });
          await page.evaluate((updated) => {
            (window as unknown as { __emitSse: (type: string, data: object) => void }).__emitSse('message.updated', updated);
          }, messages[0]);
          return;
        }
        return route.fulfill({ json: reply });
      }
      return route.fulfill({ json: { messages, next_after_id: null, next_before_id: null } });
    });

    await page.route('**/api/todos', (route) => {
      sortTodos();
      return route.fulfill({ json: { todos, struck_today: struckToday, server_time: new Date().toISOString() } });
    });

    await page.route(`**/api/sessions/${roomId}/messages/*/todo`, (route) => {
      const mid = route.request().url().split('/messages/')[1]!.split('/todo')[0]!;
      const body = route.request().postDataJSON() as {
        n?: number;
        words?: { text: string; nth: number };
        waits?: boolean;
        hurry?: 'urgent' | 'later' | null;
      };
      if (body.waits === true) {
        if (typeof body.n === 'number') {
          const hit = struckToday.find((s) => s.message_id === mid && s.n === body.n);
          if (hit) {
            const { struck_by: _sb, struck_at: _sa, why: _w, ...openItem } = hit;
            struckToday = struckToday.filter((s) => s.id !== hit.id);
            todos = [...todos, openItem];
            sortTodos();
            return route.fulfill({ json: { todo: openItem, changed: true } });
          }
        }
        const n = nextN++;
        const msg = messages.find((m) => m.id === mid);
        const item: TodoItem = {
          id: `${mid}:${n}`,
          message_id: mid,
          n,
          session_id: roomId,
          partner: 'main',
          topic: 'Release window',
          kind: 'message',
          line: body.words ? body.words.text : String(msg?.text ?? ''),
          words: body.words ? { ...body.words, of: 1 } : null,
          hurry: null,
          by: { kind: 'me' },
          at: new Date().toISOString(),
          answered_at: null,
          answered_by: null,
        };
        todos = [...todos, item];
        sortTodos();
        return route.fulfill({ json: { todo: item, changed: true } });
      }
      if (body.waits === false) {
        const hit = todos.find((t) => t.message_id === mid && (typeof body.n === 'number' ? t.n === body.n : !t.words));
        if (!hit) return route.fulfill({ json: { todo: null, changed: false } });
        todos = todos.filter((t) => t.id !== hit.id);
        const struck: StruckItem = { ...hit, struck_by: { kind: 'me' }, struck_at: new Date().toISOString(), why: null };
        struckToday = [struck, ...struckToday];
        return route.fulfill({ json: { todo: struck, changed: true } });
      }
      return route.fulfill({ json: { todo: null, changed: false } });
    });

    await page.route('**/api/keeps', (route) => route.fulfill({ json: { keeps } }));

    await page.route(`**/api/sessions/${roomId}/messages/*/keep`, (route) => {
      const mid = route.request().url().split('/messages/')[1]!.split('/keep')[0]!;
      const body = route.request().postDataJSON() as { words?: { text: string; nth: number }; kept: boolean };
      const id = body.words ? `${mid}#${body.words.nth}:${body.words.text}` : mid;
      const msg = messages.find((m) => m.id === mid);
      if (body.kept) {
        if (!keeps.some((k) => k.id === id)) {
          keeps = [
            {
              id,
              message_id: mid,
              session_id: roomId,
              partner: 'main',
              topic: 'Release window',
              title: 'Release window',
              line: body.words ? body.words.text : String(msg?.text ?? ''),
              words: body.words ? { ...body.words, of: 1 } : null,
              at: new Date().toISOString(),
            },
            ...keeps,
          ];
        }
        return route.fulfill({ json: { kept: true } });
      }
      keeps = keeps.filter((k) => k.id !== id);
      return route.fulfill({ json: { kept: false } });
    });

    const cdp = browserName === 'chromium' ? await page.context().newCDPSession(page) : null;

    // 1. Open chat and put m_w2 in 待办 and 收藏 from the bubble bar.
    await open(page, `/chat/${roomId}`, { lang: 'en', theme: 'light' });
    await expect(page.locator('[data-message-id="m_w2"] [data-message-bubble]')).toBeVisible();

    await tapTouch(page, browserName, cdp, '[data-message-id="m_w2"] [data-message-bubble]');
    await expect(page.locator('[data-message-bar]')).toBeVisible();
    await tapTouch(page, browserName, cdp, '[data-bar-todo]');
    await expect(page.locator('[data-message-id="m_w2"] [data-todo-mark]')).toContainText('To-do');

    await tapTouch(page, browserName, cdp, '[data-message-id="m_w2"] [data-message-bubble]');
    await expect(page.locator('[data-bar-keep]')).toBeVisible();
    await tapTouch(page, browserName, cdp, '[data-bar-keep]');
    await expect(page.locator('[data-message-id="m_w2"] [data-kept-mark]')).toBeVisible();

    // 2. Select chosen words ("release checklist") and tap 待办 / 收藏 by REAL TOUCH:
    //    must save AND must NOT open the whole-message bubble bar ([data-message-bar]) underneath!
    await page.evaluate(() => {
      const bubble = document.querySelector('[data-message-id="m_w2"] [data-message-bubble]')!;
      const walker = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT);
      const node = walker.nextNode() as Text;
      const start = node.data.indexOf('release checklist');
      const range = document.createRange();
      range.setStart(node, start);
      range.setEnd(node, start + 'release checklist'.length);
      const sel = window.getSelection()!;
      sel.removeAllRanges();
      sel.addRange(range);
      document.dispatchEvent(new Event('selectionchange'));
    });
    await expect(page.locator('[data-selection-todo]')).toBeVisible();
    // Place [data-selection-todo] squarely over m_w2's bubble so a touch click-through hits the bubble.
    await page.evaluate(() => {
      const btn = document.querySelector<HTMLElement>('[data-selection-todo]');
      const bar = btn?.closest<HTMLElement>('[role="toolbar"]');
      const bubble = document.querySelector<HTMLElement>('[data-message-id="m_w2"] [data-message-bubble]');
      if (btn && bar && bubble) {
        const bRect = bubble.getBoundingClientRect();
        const barRect = bar.getBoundingClientRect();
        const btnRect = btn.getBoundingClientRect();
        const dy = (bRect.top + bRect.height / 2) - (btnRect.top + btnRect.height / 2);
        const dx = (bRect.left + bRect.width / 2) - (btnRect.left + btnRect.width / 2);
        bar.style.top = `${Math.round(barRect.top + dy)}px`;
        bar.style.left = `${Math.round(barRect.left + barRect.width / 2 + dx)}px`;
      }
    });
    await tapTouch(page, browserName, cdp, '[data-selection-todo]');
    await expect(page.locator('[data-selection-todo]')).toHaveCount(0);
    await page.waitForTimeout(250);
    await expect(page.locator('[data-message-bar]')).toHaveCount(0);

    // Position [data-selection-kept] directly over ANOTHER message's bubble (m_q1) and tap by REAL TOUCH:
    // no whole-message bar may open on m_q1 either.
    await page.evaluate(() => {
      const bubble = document.querySelector('[data-message-id="m_w2"] [data-message-bubble]')!;
      const walker = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT);
      const node = walker.nextNode() as Text;
      const start = node.data.indexOf('Friday afternoon');
      const range = document.createRange();
      range.setStart(node, start);
      range.setEnd(node, start + 'Friday afternoon'.length);
      const sel = window.getSelection()!;
      sel.removeAllRanges();
      sel.addRange(range);
      document.dispatchEvent(new Event('selectionchange'));
    });
    await expect(page.locator('[data-selection-kept]')).toBeVisible();
    await page.evaluate(() => {
      const btn = document.querySelector<HTMLElement>('[data-selection-kept]');
      const bar = btn?.closest<HTMLElement>('[role="toolbar"]');
      const otherBubble = document.querySelector<HTMLElement>('[data-message-id="m_q1"] [data-message-bubble]');
      if (btn && bar && otherBubble) {
        const bRect = otherBubble.getBoundingClientRect();
        const barRect = bar.getBoundingClientRect();
        const btnRect = btn.getBoundingClientRect();
        const dy = (bRect.top + bRect.height / 2) - (btnRect.top + btnRect.height / 2);
        const dx = (bRect.left + bRect.width / 2) - (btnRect.left + btnRect.width / 2);
        bar.style.top = `${Math.round(barRect.top + dy)}px`;
        bar.style.left = `${Math.round(barRect.left + barRect.width / 2 + dx)}px`;
      }
    });
    await tapTouch(page, browserName, cdp, '[data-selection-kept]');
    await expect(page.locator('[data-selection-kept]')).toHaveCount(0);
    await page.waitForTimeout(250);
    await expect(page.locator('[data-message-bar]')).toHaveCount(0);

    // 3. Press quick-reply button on m_q1 -> its to-do turns pale ("You answered").
    await tapTouch(page, browserName, cdp, '[data-message-id="m_q1"] button:has-text("Go ahead")');
    await expect(page.locator('[data-message-id="m_q1"] [data-todo-mark]')).toContainText('You answered');

    // 4. Open Inbox -> To-do tab: 2 waiting rows (whole m_w2 + "release checklist"), 1 pale row below them.
    await open(page, '/inbox', { lang: 'en', theme: 'light' });
    await tapTouch(page, browserName, cdp, '[data-inbox-filter="todo"]');
    await expect(page.locator('[data-todo-tab]')).toBeVisible();
    await expect(page.locator('[data-todo-count]')).toHaveText('2');
    await expect(page.locator('[data-todo="m_q1:0"][data-todo-answered]')).toBeVisible();

    // 5. Strike waiting row m_w2:1 by real touch left-swipe, then Put back from "Crossed off today".
    await swipeRowLeft(page, browserName, cdp, '[data-flip-id="m_w2:1"]:not([data-flip-ghost])');
    await expect(page.locator('[data-flip-id="m_w2:1"]:not([data-flip-ghost])')).toHaveCount(0);
    await expect(page.locator('[data-todo-count]')).toHaveText('1');

    await tapTouch(page, browserName, cdp, '[data-folded="crossed"] button');
    await expect(page.locator('[data-crossed="m_w2:1"]')).toBeVisible();
    await tapTouch(page, browserName, cdp, '[data-crossed="m_w2:1"] [data-put-back]');
    await expect(page.locator('[data-flip-id="m_w2:1"]:not([data-flip-ghost]) [data-todo="m_w2:1"]')).toBeVisible();
    await expect(page.locator('[data-todo-count]')).toHaveText('2');

    // 6. Open chosen-words row ("release checklist") -> navigates to m_w2 and lights up the words once.
    await tapTouch(page, browserName, cdp, '[data-flip-id="m_w2:2"]:not([data-flip-ghost]) [data-todo="m_w2:2"]');
    await expect(page.locator('[data-message-id="m_w2"] [data-lit]').first()).toBeVisible({ timeout: 5000 });

    // 7. On /search (empty query), swipe a 收藏 row left -> Removed from Saved + Undo toast -> Undo restores it.
    await open(page, '/search', { lang: 'en', theme: 'light' });
    await expect(page.locator('[data-flip-id="m_w2"]:not([data-flip-ghost]) [data-kept="m_w2"]')).toBeVisible();
    await swipeRowLeft(page, browserName, cdp, '[data-flip-id="m_w2"]:not([data-flip-ghost])');
    await expect(page.locator('[data-flip-id="m_w2"]:not([data-flip-ghost])')).toHaveCount(0);
    await expect(page.getByText('Removed from Saved')).toBeVisible();
    await tapTouch(page, browserName, cdp, 'button:has-text("Undo")');
    await expect(page.locator('[data-flip-id="m_w2"]:not([data-flip-ghost]) [data-kept="m_w2"]')).toBeVisible();
    await expect(page.locator('[data-flip-ghost]')).toHaveCount(0);
    await page.waitForTimeout(200);

    // Swipe left again without Undo -> stays removed.
    await swipeRowLeft(page, browserName, cdp, '[data-flip-id="m_w2"]:not([data-flip-ghost])');
    await expect(page.locator('[data-flip-id="m_w2"]:not([data-flip-ghost])')).toHaveCount(0);
  });

  test('Unread waiting to-dos swap immediately when idle and wait for finger release without click-through at 390px', async ({ page, browserName }) => {
    await page.setViewportSize(NARROW);
    const cdp = browserName === 'chromium' ? await page.context().newCDPSession(page) : null;
    await page.addInitScript(() => {
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: { writeText: async () => undefined, readText: async () => '' },
      });
      document.execCommand = () => true;

      const streams = new Set<EventTarget>();
      class FixtureEvents extends EventTarget {
        readyState = 1;
        onopen: ((ev: Event) => void) | null = null;
        onmessage: ((ev: MessageEvent) => void) | null = null;
        onerror: ((ev: Event) => void) | null = null;
        constructor() {
          super();
          streams.add(this);
          queueMicrotask(() => {
            const ev = new Event('open');
            this.onopen?.(ev);
            this.dispatchEvent(ev);
          });
        }
        close() {
          streams.delete(this);
          this.readyState = 2;
        }
      }
      Object.defineProperty(window, 'EventSource', { configurable: true, value: FixtureEvents });
      (window as unknown as { __emitSse: (type: string, data: object) => void }).__emitSse = (type, data) => {
        for (const stream of streams) {
          stream.dispatchEvent(new MessageEvent(type, { data: JSON.stringify({ type, data }) }));
        }
      };
    });

    await serveProduct(page, 'zh');
    await page.route('**/api/inbox**', (route) => route.fulfill({
      json: { sessions: [], unread_by_session: {}, unread_counts: {}, marked_unread: [], next_cursor: null },
    }));
    await page.route('**/api/sessions/top_1**', (route) => route.fulfill({
      json: {
        id: 'top_1',
        scope_id: 'avibe::topic::top_1',
        title: '发布准备',
        partner: 'main',
        status: 'active',
        visibility: 'topic',
        messages: [],
        queued: [],
        capabilities: { can_chat: true },
      },
    }));
    let waitingTodos = [
      {
        id: 'm_w1:0',
        message_id: 'm_w1',
        n: 0,
        session_id: 'top_1',
        partner: 'main',
        topic: '发布准备',
        kind: 'message',
        line: '定一下发版窗口',
        words: null,
        hurry: 'urgent',
        by: { kind: 'partner' },
        at: new Date(Date.now() - 10 * 60_000).toISOString(),
        answered_at: null,
        answered_by: null,
      },
      {
        id: 'm_w2:0',
        message_id: 'm_w2',
        n: 0,
        session_id: 'top_1',
        partner: 'main',
        topic: '发布准备',
        kind: 'message',
        line: '核对最后一张截图',
        words: null,
        hurry: null,
        by: { kind: 'me' },
        at: new Date(Date.now() - 5 * 60_000).toISOString(),
        answered_at: null,
        answered_by: null,
      },
    ];
    await page.route('**/api/todos', (route) => route.fulfill({
      json: {
        todos: waitingTodos,
        struck_today: [],
        server_time: new Date().toISOString(),
      },
    }));
    await page.route('**/api/sessions/top_1/messages/*/todo', (route) => {
      const mid = route.request().url().split('/messages/')[1]!.split('/todo')[0]!;
      waitingTodos = waitingTodos.filter((item) => item.message_id !== mid);
      return route.fulfill({ json: { todo: null, changed: true } });
    });

    const arrivedRow = {
      session_id: 'ses_new',
      scope_id: null,
      project_id: null,
      project_name: null,
      title: '新来的消息',
      last_activity_at: new Date().toISOString(),
      last_message_author: 'agent',
      preview_text: '请看一眼',
      preview_at: new Date().toISOString(),
      unread_count: 1,
      unread: true,
    };
    const emitUnread = () => page.evaluate((row) => {
      const emit = (window as unknown as { __emitSse: (type: string, data: object) => void }).__emitSse;
      emit('inbox.session.updated', row);
      emit('inbox.unread.changed', {
        session_id: row.session_id,
        unread_counts: {},
        unread_by_session: { [row.session_id]: 1 },
      });
    }, arrivedRow);

    // 1. Swipe one of two waiting rows away by real touch, lift, then deliver a new unread message:
    //    Unread list must replace the remaining waiting row without needing another touch.
    await open(page, '/inbox', { lang: 'zh', theme: 'light' });
    await expect(page.getByText('都看完了，还有这些在等你')).toBeVisible();
    await expect(page.locator('[data-todo="m_w1:0"]').first()).toBeVisible();
    await expect(page.locator('[data-todo="m_w2:0"]').first()).toBeVisible();

    await swipeRowLeft(page, browserName, cdp, '[data-flip-id="m_w1:0"]:not([data-flip-ghost])');
    await expect(page.locator('[data-flip-id="m_w1:0"]:not([data-flip-ghost])')).toHaveCount(0);
    await expect(page.locator('[data-todo="m_w2:0"]').first()).toBeVisible();
    await page.waitForTimeout(250);

    await emitUnread();
    await expect(page.locator('[data-inbox-unread-waiting]')).toHaveCount(0);
    await expect(page.getByText('新来的消息')).toBeVisible();
    await expect(page.locator('[data-inbox-markall]')).toBeVisible();

    // 2. Finger pressed on a waiting row while unread arrives: row stays under the finger,
    //    and lifting opens THAT waiting to-do's chat (never the newly arrived unread row).
    await open(page, '/inbox', { lang: 'zh', theme: 'light' });
    await expect(page.getByText('都看完了，还有这些在等你')).toBeVisible();
    const firstRow = page.locator('[data-todo="m_w2:0"]').first();
    const box = await firstRow.boundingBox();
    expect(box).not.toBeNull();
    const x = Math.round(box!.x + box!.width * 0.45);
    const y = Math.round(box!.y + box!.height * 0.5);

    if (cdp) {
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y, id: 1 }] });
    } else {
      await page.mouse.move(x, y);
      await page.mouse.down();
    }
    await emitUnread();
    // Waiting row remains visible under the held finger.
    await expect(firstRow).toBeVisible();
    await expect(page.getByText('新来的消息')).toHaveCount(0);

    // Lift finger: tap counts for the original waiting row, navigating to top_1?msg=m_w2, not ses_new.
    if (cdp) {
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    } else {
      await page.mouse.up();
    }
    await expect(page).toHaveURL(/\/chat\/top_1\?msg=m_w2/);
  });
});
