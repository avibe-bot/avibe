import { mkdirSync } from 'node:fs';
import { join } from 'node:path';

import { expect, test, type Page } from '../support/browserTest';
import { NARROW, open, serveProduct } from './support';

// Built-UI E2E verification for revise-latest successor rows (F1) and answered
// since-line suppression (F2), plus phone zh light/dark screenshots showing:
// a successor with buttons, a withdrawn successor, and an ordinary grey output.

const BOT_SESSION_ID = 'ses_xiaozhou_successor_e2e';
const SHOTS_DIR = process.env.SUCCESSOR_SHOTS_DIR || '';

type FixtureMessage = {
  id: string;
  scope_id: string | null;
  session_id: string;
  platform: string;
  author: 'user' | 'agent';
  type: 'user' | 'result' | 'output';
  source: 'user' | 'agent';
  author_id: string | null;
  author_name: string | null;
  native_message_id: string | null;
  parent_native_message_id: string | null;
  text: string;
  content: Record<string, unknown>;
  metadata: Record<string, unknown>;
  created_at: string;
  updated_at: string;
  delivered_at: string | null;
  read_at: string | null;
  revision?: number;
  revised_at?: string | null;
  withdrawn?: boolean;
  seen_revision?: number | null;
  revision_successor?: boolean;
};

function localIso(
  year: number,
  monthIndex: number,
  day: number,
  hour: number,
  minute: number,
  second = 0,
): string {
  return new Date(year, monthIndex, day, hour, minute, second).toISOString();
}

function makeMessage(
  id: string,
  author: 'user' | 'agent',
  text: string,
  createdAt: string,
  extra: Partial<FixtureMessage> = {},
): FixtureMessage {
  return {
    id,
    scope_id: 'scope_bot_xiaozhou',
    session_id: BOT_SESSION_ID,
    platform: 'avibe',
    author,
    type: author === 'user' ? 'user' : 'result',
    source: author,
    author_id: author === 'user' ? 'local' : null,
    author_name: author === 'agent' ? 'xiaozhou' : null,
    native_message_id: null,
    parent_native_message_id: null,
    text,
    content: {},
    metadata: {},
    created_at: createdAt,
    updated_at: createdAt,
    delivered_at: null,
    read_at: createdAt,
    ...extra,
  };
}

async function serveSuccessorChat(
  page: Page,
  options: {
    messages: FixtureMessage[];
    reviseLatest?: boolean;
  },
) {
  const { reviseLatest = true } = options;
  const state = {
    messages: options.messages.map((m) => ({ ...m })),
    sentBodies: [] as Array<Record<string, unknown>>,
    markReadBodies: [] as Array<Record<string, unknown>>,
  };

  // Stub both native clipboard and fallback execCommand + install a controllable SSE hub.
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: async () => undefined,
        readText: async () => '',
        write: async () => undefined,
        read: async () => [],
      },
    });
    const origExecCommand = document.execCommand?.bind(document);
    document.execCommand = (cmd: string, ...args: unknown[]) => {
      if (cmd.toLowerCase() === 'copy' || cmd.toLowerCase() === 'cut') return true;
      return origExecCommand ? origExecCommand(cmd, ...(args as [boolean?, string?])) : false;
    };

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
        stream.dispatchEvent(
          new MessageEvent(type, { data: JSON.stringify({ type, data }) }),
        );
      }
    };
  });

  const denied = await serveProduct(page, 'zh');

  const bot = {
    handle: 'xiaozhou',
    display_name: '小舟',
    avatar: { kind: 'initial', hue: 205 },
    role: '上线清单与发布推进',
    agent_name: 'codex',
    session_id: BOT_SESSION_ID,
    builtin: false,
    hide_details: true,
  };
  const session = {
    id: BOT_SESSION_ID,
    scope_id: 'scope_bot_xiaozhou',
    project_id: null,
    title: '小舟',
    agent_id: 'agt-codex',
    agent_name: 'codex',
    agent_backend: 'codex',
    agent_variant: null,
    model: 'gpt-6.3-astra',
    reasoning_effort: 'high',
    status: 'active',
    agent_status: 'idle',
    pinned: false,
    workdir: '/fixture/work',
    native_session_id: null,
    metadata: { kind: 'bot' },
    created_at: '2026-12-23T00:00:00Z',
    updated_at: '2026-12-23T00:00:00Z',
    last_active_at: '2026-12-23T00:00:00Z',
  };
  const turnState = {
    in_flight: false,
    foreground: 'idle',
    native_turn_started: false,
    pending_input_count: 0,
    background_activities: [],
    pending_activity_output_count: 0,
    connection: 'connected',
  };

  await page.route('**/api/session', (route) =>
    route.fulfill({
      json: {
        remote: false,
        authenticated: true,
        authorization_state: 'current',
        instance_kind: 'personal',
        instance_role: 'owner',
        author_id: 'local',
        revise_latest: reviseLatest,
      },
    }),
  );
  await page.route('**/api/bots', (route) =>
    route.fulfill({
      json: {
        ok: true,
        bots: [
          {
            handle: 'main',
            display_name: '',
            avatar: { kind: 'mascot' },
            role: 'Main Bot',
            agent_name: 'codex',
            session_id: 'ses_main',
            builtin: true,
          },
          bot,
        ],
      },
    }),
  );
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/bootstrap`, (route) =>
    route.fulfill({
      json: {
        session,
        capabilities: { can_chat: true },
        agents: [{ id: 'agt-codex', name: 'codex', backend: 'codex', enabled: true }],
        default_agent_name: 'codex',
        config: { ui: { show_agent_activity: false } },
        messages: state.messages,
        queued: [],
        next_after_id: null,
        next_before_id: null,
        draft: { text: '', updated_at: null },
        turn_state: turnState,
        unread_count: 0,
        first_unread_message_id: null,
      },
    }),
  );
  await page.route(`**/api/sessions/${BOT_SESSION_ID}`, (route) => route.fulfill({ json: session }));
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/queue`, (route) =>
    route.fulfill({ json: { queued: [] } }),
  );
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/turn-state`, (route) =>
    route.fulfill({ json: turnState }),
  );
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/activity**`, (route) =>
    route.fulfill({ json: { groups: [] } }),
  );
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/draft`, (route) =>
    route.fulfill({ json: { ok: true, draft: { text: '', updated_at: null } } }),
  );
  await page.route(`**/api/inbox/${BOT_SESSION_ID}/read`, (route) =>
    route.fulfill({ json: { ok: true } }),
  );
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/mark-read`, async (route) => {
    const raw = route.request().postData();
    const parsed = raw ? (JSON.parse(raw) as Record<string, unknown>) : {};
    state.markReadBodies.push(parsed);
    await route.fulfill({ json: { updated: 0, unread_counts: {}, unread_by_session: {} } });
  });
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/messages**`, async (route) => {
    if (route.request().method() === 'POST') {
      const parsed = JSON.parse(route.request().postData() || '{}') as {
        text?: string;
        metadata?: Record<string, unknown>;
      };
      state.sentBodies.push(parsed);
      const created = makeMessage(
        `u_sent_${state.sentBodies.length}`,
        'user',
        parsed.text ?? '',
        new Date().toISOString(),
        { metadata: parsed.metadata ?? {} },
      );
      state.messages.push(created);
      await route.fulfill({ json: created });
      return;
    }
    await route.fulfill({
      json: { messages: state.messages, next_before_id: null, next_after_id: null },
    });
  });

  const emitSse = async (type: 'message.updated' | 'message.new', payload: FixtureMessage) => {
    if (type === 'message.updated') {
      const idx = state.messages.findIndex((m) => m.id === payload.id);
      if (idx >= 0) state.messages[idx] = payload;
    } else {
      state.messages.push(payload);
    }
    await page.evaluate(
      ({ eventType, data }) => {
        (
          window as unknown as {
            __emitSse: (t: string, d: object) => void;
          }
        ).__emitSse(eventType, data);
      },
      { eventType: type, data: payload },
    );
  };

  return { denied, state, emitSse };
}

test('phone zh: r3 on page -> late reply -> restore -> successor clears since-line, draws mint successor, and omits held_revision below successor', async ({
  page,
}) => {
  const now = new Date();
  const y = now.getFullYear();
  const mo = now.getMonth();
  const d = now.getDate();

  const qRow = makeMessage('u_q', 'user', '欢迎流程周一能上线吗？', localIso(y, mo, d, 3, 55, 30));
  const r3Row = makeMessage(
    'm1',
    'agent',
    '试用登录已经改好，复验约在周二上午十点。帮助文档也写完了，截图用的是浅色。\n\n现在只差复验。上线改到周三，还是先上不含试用登录的那一半？我的建议：改到周三。',
    localIso(y, mo, d, 3, 55, 35),
    {
      revision: 3,
      read_at: localIso(y, mo, d, 3, 56, 0),
      revised_at: localIso(y, mo, d, 3, 58, 0),
      seen_revision: 1,
      content: { quick_replies: ['改到周三', '先上一半'] },
    },
  );

  const { denied, state, emitSse } = await serveSuccessorChat(page, {
    messages: [qRow, r3Row],
  });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.setViewportSize(NARROW);
  await open(page, `/chat/${BOT_SESSION_ID}`, { lang: 'zh', theme: 'light' });

  // 1. Initially on page at r3: the mark stands, and says that it is news.
  const m1Row = page.locator('[data-message-id="m1"]');
  await expect(m1Row.locator('[data-message-rewritten]')).toContainText('改过');
  await expect(m1Row.locator('[data-since-line]')).toHaveText('你上次看过之后改写过');

  // 2. Owner taps 「先上一半」 (late reply carrying held_revision: m1@3).
  await m1Row.getByRole('button', { name: '先上一半' }).click();
  await expect.poll(() => state.sentBodies.length).toBe(1);
  expect(state.sentBodies[0].metadata).toMatchObject({
    quick_reply_for: 'm1',
    held_revision: { message_id: 'm1', revision: 3 },
  });

  // 3. Server split: restores m1 (with quick_reply_chosen, rev 5) and emits successor row below.
  const restoredM1: FixtureMessage = {
    ...r3Row,
    revision: 5,
    revised_at: localIso(y, mo, d, 3, 58, 44),
    seen_revision: 1,
    content: { quick_replies: ['改到周三', '先上一半'], quick_reply_chosen: '先上一半' },
  };
  const successorRow = makeMessage(
    'm1_succ',
    'agent',
    '复验提前做完了，通过。清单上没有剩下的事，整个流程周一就能上。\n\n周一上午十点发布，可以吗？',
    new Date(Date.now() + 1_000).toISOString(),
    {
      type: 'output',
      revision: undefined,
      revision_successor: true,
      content: { quick_replies: ['可以，周一十点', '还是周三'] },
    },
  );
  await emitSse('message.updated', restoredM1);
  await emitSse('message.new', successorRow);

  // Latched since-line on m1 disappears immediately once his reply stands below it.
  await expect(m1Row.locator('[data-since-line]')).toHaveCount(0);

  // Successor draws as a mint Bot bubble (not grey output) with live buttons and no head stamp.
  const succRow = page.locator('[data-message-id="m1_succ"]');
  await expect(succRow).toContainText('复验提前做完了，通过');
  const succBubble = succRow.locator('[data-message-bubble]');
  await expect(succBubble).toHaveClass(/bg-mint/);
  await expect(succRow.locator('[data-head-stamp], [data-message-rewritten]')).toHaveCount(0);
  await expect(succRow.getByRole('button', { name: '可以，周一十点' })).toBeEnabled();
  await expect(succRow.getByRole('button', { name: '还是周三' })).toBeEnabled();

  // Restored revision (rev 5, not the earlier rev 3) still reports via standalone seen_revisions with mark_read: false.
  await expect
    .poll(() =>
      state.markReadBodies.some(
        (b) =>
          b.mark_read === false &&
          Array.isArray(b.seen_revisions) &&
          b.seen_revisions.some(
            (e: { message_id?: string; revision?: number }) =>
              e.message_id === 'm1' && e.revision === 5,
          ),
      ),
    )
    .toBe(true);

  // 4. Typed reply below the successor omits held_revision (successor is newest Bot row without revision).
  const composerInput = page
    .locator('[data-composer-input="true"], [contenteditable="true"], textarea:not([disabled])')
    .first();
  await composerInput.click();
  await page.keyboard.type('好的，周一十点见');
  await page.getByRole('button', { name: '发送' }).click();
  await expect.poll(() => state.sentBodies.length).toBe(2);
  expect('held_revision' in ((state.sentBodies[1].metadata as Record<string, unknown>) ?? {})).toBe(
    false,
  );
  expect(denied).toEqual([]);
});

// Phone screenshots (390x844, zh, light and dark): successor with buttons,
// withdrawn successor, and an ordinary grey output beside them.
test.describe('phone zh built-UI successor screenshots (390x844, light & dark)', () => {
  const now = new Date();
  const y = now.getFullYear();
  const mo = now.getMonth();
  const d = now.getDate();

  for (const theme of ['light', 'dark'] as const) {
    test(`successor + withdrawn successor + ordinary grey output (${theme})`, async ({ page }) => {
      const messages: FixtureMessage[] = [
        makeMessage('u1', 'user', '先上一半', localIso(y, mo, d, 3, 58, 43)),
        makeMessage(
          'm_succ_buttons',
          'agent',
          '复验提前做完了，通过。清单上没有剩下的事，整个流程周一就能上。\n\n周一上午十点发布，可以吗？',
          localIso(y, mo, d, 3, 58, 44),
          {
            type: 'output',
            revision: undefined,
            revision_successor: true,
            content: { quick_replies: ['可以，周一十点', '还是周三'] },
          },
        ),
        makeMessage('m_succ_withdrawn', 'agent', '', localIso(y, mo, d, 4, 13, 36), {
          type: 'output',
          revision: undefined,
          revision_successor: true,
          withdrawn: true,
          revised_at: localIso(y, mo, d, 4, 13, 36),
          content: {},
        }),
        makeMessage(
          'm_plain_output',
          'agent',
          '安全审查报告与回滚演练记录已归档，正在核对发布清单。',
          localIso(y, mo, d, 4, 14, 10),
          {
            type: 'output',
            revision: undefined,
            content: {},
          },
        ),
      ];

      await serveSuccessorChat(page, { messages });
      await page.emulateMedia({ reducedMotion: 'reduce' });
      await page.setViewportSize(NARROW);
      await open(page, `/chat/${BOT_SESSION_ID}`, { lang: 'zh', theme });

      // 1. Successor with buttons: mint bubble + live buttons.
      const succEl = page.locator('[data-message-id="m_succ_buttons"]');
      await expect(succEl.locator('[data-message-bubble]')).toHaveClass(/bg-mint/);
      await expect(succEl.getByRole('button', { name: '可以，周一十点' })).toBeEnabled();
      await expect(succEl.getByRole('button', { name: '还是周三' })).toBeEnabled();

      // 2. Withdrawn successor: head-only 「04:13 撤回」, no bubble, no dash.
      const withdrawnEl = page.locator('[data-message-id="m_succ_withdrawn"]');
      await expect(withdrawnEl.locator('[data-message-withdrawn]')).toHaveCount(1);
      await expect(withdrawnEl.locator('[data-message-bubble]')).toHaveCount(0);
      await expect(withdrawnEl.locator('[data-head-stamp]')).toHaveText('04:13 撤回');

      // 3. Ordinary grey output: muted grey bubble (not mint).
      const plainEl = page.locator('[data-message-id="m_plain_output"]');
      const plainBubble = plainEl.locator('[data-message-bubble]');
      await expect(plainBubble).toHaveClass(/bg-foreground\/\[0\.03\]/);
      await expect(plainBubble).not.toHaveClass(/bg-mint/);

      if (SHOTS_DIR) {
        mkdirSync(SHOTS_DIR, { recursive: true });
        await page.waitForTimeout(250);
        await page.screenshot({ path: join(SHOTS_DIR, `phone-successor-zh-${theme}.png`) });
      }
    });
  }
});
