import { expect, test, type Page } from '../support/browserTest';
import { NARROW, open, serveProduct } from './support';

// Built-UI phone (390x844) E2E for revise-latest sends:
// 1. Open chat -> see the since-line on a rewritten Bot message -> one coalesced
//    POST /api/sessions/<id>/mark-read arrives with `seen_revisions` + safe `until_message_id`
//    (leaving the since-line visible for this visit) -> reopen chat -> since-line is gone.
// 2. Quick-reply tap and typed composer send include `metadata.held_revision`.

const BOT_SESSION_ID = 'ses_pm_sends_e2e';

type FixtureMessage = {
  id: string;
  scope_id: string | null;
  session_id: string;
  platform: string;
  author: 'user' | 'agent';
  type: 'user' | 'result';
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
  revising?: string | null;
  seen_revision?: number | null;
};

async function serveReviseSendsChat(
  page: Page,
  serverState: {
    messages: FixtureMessage[];
    markReadBodies: Array<Record<string, unknown>>;
    sentMessageBodies: Array<Record<string, unknown>>;
  },
) {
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
  });

  const denied = await serveProduct(page, 'en');

  const bot = {
    handle: 'pm',
    display_name: 'Product lead',
    avatar: { kind: 'emoji', emoji: '🧭', hue: 42 },
    role: 'Backlog and priorities',
    agent_name: 'codex',
    session_id: BOT_SESSION_ID,
    builtin: false,
    hide_details: true,
  };
  const session = {
    id: BOT_SESSION_ID,
    scope_id: 'scope_bot_pm',
    project_id: null,
    title: 'Product lead',
    agent_id: 'agt-codex',
    agent_name: 'codex',
    agent_backend: 'codex',
    agent_variant: null,
    model: 'gpt-6-astra',
    reasoning_effort: 'high',
    status: 'active',
    agent_status: 'idle',
    pinned: false,
    workdir: '/fixture/work',
    native_session_id: null,
    metadata: { kind: 'bot' },
    created_at: '2026-12-22T06:00:00Z',
    updated_at: '2026-12-22T07:00:00Z',
    last_active_at: '2026-12-22T07:00:00Z',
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
        revise_latest: true,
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
        messages: serverState.messages,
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
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/mark-read`, (route) => {
    const body = (route.request().postDataJSON() ?? {}) as Record<string, unknown>;
    serverState.markReadBodies.push(body);
    // Apply server-side `seen_revisions` update onto the fixture messages so reopening sees it.
    const seenList = Array.isArray(body.seen_revisions)
      ? (body.seen_revisions as Array<{ message_id: string; revision: number }>)
      : [];
    for (const item of seenList) {
      const target = serverState.messages.find((m) => m.id === item.message_id);
      if (target && typeof target.revision === 'number') {
        const capped = Math.min(item.revision, target.revision);
        target.seen_revision = Math.max(target.seen_revision ?? 0, capped);
      }
    }
    return route.fulfill({
      json: { updated: 0, unread_counts: {}, unread_by_session: {} },
    });
  });
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/messages**`, (route) => {
    if (route.request().method() === 'POST') {
      const body = (route.request().postDataJSON() ?? {}) as Record<string, unknown>;
      serverState.sentMessageBodies.push(body);
      const replyRow: FixtureMessage = {
        id: `m_user_${serverState.sentMessageBodies.length}`,
        scope_id: 'scope_bot_pm',
        session_id: BOT_SESSION_ID,
        platform: 'avibe',
        author: 'user',
        type: 'user',
        source: 'user',
        author_id: 'local',
        author_name: null,
        native_message_id: null,
        parent_native_message_id: null,
        text: String(body.text ?? ''),
        content: (body.content as Record<string, unknown>) ?? {},
        metadata: (body.metadata as Record<string, unknown>) ?? {},
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
        delivered_at: new Date().toISOString(),
        read_at: null,
      };
      serverState.messages.push(replyRow);
      return route.fulfill({ json: replyRow });
    }
    return route.fulfill({
      json: { messages: serverState.messages, next_before_id: null, next_after_id: null },
    });
  });

  return { denied };
}

test('phone: seeing the since-line sends one mark-read with seen_revisions, keeps line for the visit, and hides it on reopen; sends carry held_revision', async ({
  page,
}) => {
  const nowMs = Date.now();
  const serverState = {
    messages: [
      {
        id: 'm1',
        scope_id: 'scope_bot_pm',
        session_id: BOT_SESSION_ID,
        platform: 'avibe',
        author: 'user' as const,
        type: 'user' as const,
        source: 'user' as const,
        author_id: 'local',
        author_name: null,
        native_message_id: null,
        parent_native_message_id: null,
        text: 'Can we ship Monday?',
        content: {},
        metadata: {},
        created_at: new Date(nowMs - 20 * 60_000).toISOString(),
        updated_at: new Date(nowMs - 20 * 60_000).toISOString(),
        delivered_at: new Date(nowMs - 20 * 60_000).toISOString(),
        read_at: null,
      },
      {
        id: 'm2',
        scope_id: 'scope_bot_pm',
        session_id: BOT_SESSION_ID,
        platform: 'avibe',
        author: 'agent' as const,
        type: 'result' as const,
        source: 'agent' as const,
        author_id: null,
        author_name: 'pm',
        native_message_id: null,
        parent_native_message_id: null,
        text: 'The launch moved to Wednesday. Should I make a dark screenshot set too?',
        content: { quick_replies: ['Make a dark set', 'Light is enough'] },
        metadata: {},
        created_at: new Date(nowMs - 15 * 60_000).toISOString(),
        updated_at: new Date(nowMs - 15 * 60_000).toISOString(),
        delivered_at: new Date(nowMs - 15 * 60_000).toISOString(),
        read_at: new Date(nowMs - 12 * 60_000).toISOString(),
        revision: 2,
        revised_at: new Date(nowMs - 5 * 60_000).toISOString(),
        seen_revision: null,
      },
    ],
    markReadBodies: [] as Array<Record<string, unknown>>,
    sentMessageBodies: [] as Array<Record<string, unknown>>,
  };

  const { denied } = await serveReviseSendsChat(page, serverState);
  await page.setViewportSize(NARROW);
  await open(page, `/chat/${BOT_SESSION_ID}`, { lang: 'en', theme: 'light' });

  const row = page.getByTestId('chat-transcript').locator('[data-message-id="m2"]');
  await expect(row.locator('[data-since-line]')).toHaveText('Rewritten since you last looked');

  // After 500 ms continuous visibility + 1 s coalesce, ONE standalone mark-read fires with `{ seen_revisions, mark_read: false }` (no `until_message_id`).
  await expect.poll(() => serverState.markReadBodies.length, { timeout: 5_000 }).toBe(1);
  expect(serverState.markReadBodies[0]).toEqual({
    seen_revisions: [{ message_id: 'm2', revision: 2 }],
    mark_read: false,
  });

  // The since-line STAYS visible for this visit after the mark-read succeeded.
  await expect(row.locator('[data-since-line]')).toHaveText('Rewritten since you last looked');
  // No duplicate mark-read fires during this visit.
  await page.waitForTimeout(1_300);
  expect(serverState.markReadBodies).toHaveLength(1);

  // Quick-reply tap sends `held_revision` for the drawn row (`m2@2`) and neither `operation_id` nor top-level `revision`.
  await row.getByRole('button', { name: 'Light is enough' }).click();
  await expect.poll(() => serverState.sentMessageBodies.length).toBe(1);
  expect(
    (serverState.sentMessageBodies[0].metadata as Record<string, unknown>).held_revision,
  ).toEqual({ message_id: 'm2', revision: 2 });
  expect(
    (serverState.sentMessageBodies[0].metadata as Record<string, unknown>).quick_reply_for,
  ).toBe('m2');
  expect('operation_id' in serverState.sentMessageBodies[0]).toBe(false);
  expect('revision' in serverState.sentMessageBodies[0]).toBe(false);

  // Reopen the chat: server now returns `seen_revision: 2`, so the since-line is GONE and no second mark-read fires.
  await page.reload();
  const reopenedRow = page.getByTestId('chat-transcript').locator('[data-message-id="m2"]');
  await expect(reopenedRow).toBeVisible();
  await expect(reopenedRow.locator('[data-since-line]')).toHaveCount(0);
  await page.waitForTimeout(1_700);
  expect(serverState.markReadBodies).toHaveLength(1);

  // Typed composer send carries `metadata.held_revision` for the newest Bot message (`m2@2`).
  const composerInput = page
    .locator('[data-composer-input="true"], [contenteditable="true"], textarea:not([disabled])')
    .first();
  await composerInput.click();
  await page.keyboard.type('Also update the changelog');
  await page.keyboard.press('Enter');
  await expect.poll(() => serverState.sentMessageBodies.length).toBe(2);
  expect(
    (serverState.sentMessageBodies[1].metadata as Record<string, unknown>).held_revision,
  ).toEqual({ message_id: 'm2', revision: 2 });

  expect(denied).toEqual([]);
});
