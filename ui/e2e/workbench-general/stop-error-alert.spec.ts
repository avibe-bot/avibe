import { expect, test, type Page } from '../support/browserTest';
import { open, serveProduct } from './support';

// Pressing Stop (急停) clears any previous alert before asking the server, so a
// second identical 503 failure draws a fresh role="alert" element (re-running its
// fade-in and screen-reader announcement) — even when the response lands in the
// same tick via a stubbed fetch. Success, not_in_flight, and successor_running
// leave no alert behind.

const SESSION_ID = 'stop-error-alert-fixture';
const STOP_ERROR = 'Stop could not be confirmed.';

type CancelOutcome =
  | { status: number; body: Record<string, unknown> };

async function serveRunningChat(page: Page, nextOutcome: () => CancelOutcome) {
  await serveProduct(page);
  const session = {
    id: SESSION_ID,
    scope_id: 'fixture',
    project_id: 'proj-1',
    title: 'Stop alert check',
    agent_id: 'agt-codex',
    agent_name: 'codex',
    agent_backend: 'codex',
    model: null,
    reasoning_effort: null,
    status: 'active',
    agent_status: 'running',
    pinned: false,
    workdir: '/fixture/work',
    native_session_id: null,
    metadata: {},
    created_at: '2026-12-28T00:00:00Z',
    updated_at: '2026-12-28T00:00:00Z',
  };
  let inFlight = true;
  const turnState = () => ({
    in_flight: inFlight,
    foreground: inFlight ? 'running' : 'idle',
    native_turn_started: inFlight,
    pending_input_count: 0,
    background_activities: [],
    pending_activity_output_count: 0,
    connection: 'connected',
  });
  const messages = [
    {
      id: 'msg-1',
      scope_id: null,
      session_id: SESSION_ID,
      platform: 'avibe',
      author: 'user',
      type: 'user',
      source: 'user',
      author_id: 'owner',
      author_name: null,
      native_message_id: null,
      parent_native_message_id: null,
      text: 'Still running.',
      content: {},
      metadata: {},
      created_at: '2026-12-28T00:00:01Z',
      updated_at: '2026-12-28T00:00:01Z',
      delivered_at: null,
      read_at: null,
    },
  ];

  await page.route(`**/api/sessions/${SESSION_ID}/bootstrap`, (route) =>
    route.fulfill({
      json: {
        session,
        capabilities: { can_chat: true },
        agents: [{ id: 'agt-codex', name: 'codex', backend: 'codex', enabled: true }],
        default_agent_name: 'codex',
        config: { ui: {} },
        messages,
        queued: [],
        next_after_id: null,
        next_before_id: null,
        draft: { text: '', updated_at: null },
        turn_state: turnState(),
      },
    }),
  );
  await page.route(`**/api/sessions/${SESSION_ID}`, (route) => route.fulfill({ json: session }));
  await page.route(`**/api/sessions/${SESSION_ID}/queue`, (route) => route.fulfill({ json: { queued: [] } }));
  await page.route(`**/api/sessions/${SESSION_ID}/turn-state`, (route) => route.fulfill({ json: turnState() }));
  await page.route(`**/api/sessions/${SESSION_ID}/activity**`, (route) => route.fulfill({ json: { groups: [] } }));
  await page.route(`**/api/inbox/${SESSION_ID}/read`, (route) => route.fulfill({ json: { ok: true } }));
  await page.route(`**/api/sessions/${SESSION_ID}/messages**`, (route) =>
    route.fulfill({ json: { messages, next_before_id: null, next_after_id: null } }),
  );
  await page.route(`**/api/sessions/${SESSION_ID}/cancel`, (route) => {
    const outcome = nextOutcome();
    if (outcome.body.code === 'not_in_flight') inFlight = false;
    return route.fulfill({ status: outcome.status, json: outcome.body });
  });
}

async function pressStop(page: Page) {
  await page.locator('[data-chat-header] button[aria-label="Session actions"]:visible').first().click();
  await page.getByRole('button', { name: 'Stop now' }).click();
}

test('Stop replaces an identical 503 alert (including same-tick fetch) and clears on success, successor_running, and not_in_flight', async ({ page }) => {
  const outcomes: CancelOutcome[] = [
    { status: 503, body: { ok: false, detail: STOP_ERROR } },
    { status: 503, body: { ok: false, detail: STOP_ERROR } },
    // Press 3 uses an in-page same-tick fetch stub (never hits page.route).
    { status: 200, body: { ok: true } },
    { status: 503, body: { ok: false, detail: STOP_ERROR } },
    { status: 409, body: { ok: false, code: 'successor_running' } },
    { status: 503, body: { ok: false, detail: STOP_ERROR } },
    { status: 404, body: { ok: false, code: 'not_in_flight' } },
  ];
  await serveRunningChat(page, () => outcomes.shift() ?? { status: 200, body: { ok: true } });
  await open(page, `/chat/${SESSION_ID}`, { lang: 'en' });
  await expect(page.getByText('Still running.')).toBeVisible();

  const alert = page.getByRole('alert').filter({ hasText: STOP_ERROR });

  // 1. First press -> 503 -> alert appears.
  await pressStop(page);
  await expect(alert).toBeVisible();

  // Watch DOM removal + re-insertion of the alert node across the second press.
  await page.evaluate((text) => {
    const first = [...document.querySelectorAll('[role="alert"]')].find((el) => el.textContent?.includes(text))!;
    const lab = window as unknown as {
      stopAlertLab: { prev: Element; removed: number; added: number; observer: MutationObserver };
    };
    const state = { prev: first, removed: 0, added: 0 };
    const observer = new MutationObserver((records) => {
      for (const record of records) {
        for (const node of record.removedNodes) {
          if (node === state.prev || (node instanceof HTMLElement && node.contains(state.prev))) {
            state.removed += 1;
          }
        }
        for (const node of record.addedNodes) {
          if (node instanceof HTMLElement && (node.matches('[role="alert"]') || node.querySelector('[role="alert"]'))) {
            state.added += 1;
          }
        }
      }
    });
    observer.observe(document.body, { childList: true, subtree: true });
    lab.stopAlertLab = Object.assign(state, { observer });
  }, STOP_ERROR);

  // 2. Second press -> 503 with identical words -> fresh alert DOM element with fade-in.
  await pressStop(page);
  await expect(alert).toBeVisible();
  const second = await page.evaluate((text) => {
    const lab = (window as unknown as {
      stopAlertLab: { prev: Element; removed: number; added: number };
    }).stopAlertLab;
    const current = [...document.querySelectorAll('[role="alert"]')].find((el) => el.textContent?.includes(text))!;
    const out = {
      isNewNode: current !== lab.prev,
      prevDisconnected: !lab.prev.isConnected,
      removed: lab.removed,
      added: lab.added,
      animationName: getComputedStyle(current).animationName,
    };
    lab.prev = current;
    lab.removed = 0;
    lab.added = 0;
    return out;
  }, STOP_ERROR);
  expect(second).toEqual({
    isNewNode: true,
    prevDisconnected: true,
    removed: expect.any(Number),
    added: expect.any(Number),
    animationName: 'motion-fade-in',
  });
  expect(second.removed).toBeGreaterThanOrEqual(1);
  expect(second.added).toBeGreaterThanOrEqual(1);

  // 3. Same-tick stubbed fetch returning 503 with the exact same words: clearing must still be drawn once.
  await page.evaluate((detail) => {
    const origFetch = window.fetch.bind(window);
    window.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      if (url.includes('/cancel')) {
        window.fetch = origFetch;
        return Promise.resolve(
          new Response(JSON.stringify({ ok: false, detail }), {
            status: 503,
            headers: { 'Content-Type': 'application/json' },
          }),
        );
      }
      return origFetch(input, init);
    }) as typeof window.fetch;
  }, STOP_ERROR);
  await pressStop(page);
  await expect(alert).toBeVisible();
  const sameTick = await page.evaluate((text) => {
    const lab = (window as unknown as {
      stopAlertLab: { prev: Element; removed: number; added: number; observer: MutationObserver };
    }).stopAlertLab;
    const current = [...document.querySelectorAll('[role="alert"]')].find((el) => el.textContent?.includes(text))!;
    lab.observer.disconnect();
    return {
      isNewNode: current !== lab.prev,
      prevDisconnected: !lab.prev.isConnected,
      removed: lab.removed,
      added: lab.added,
    };
  }, STOP_ERROR);
  expect(sameTick.isNewNode).toBe(true);
  expect(sameTick.prevDisconnected).toBe(true);
  expect(sameTick.removed).toBeGreaterThanOrEqual(1);
  expect(sameTick.added).toBeGreaterThanOrEqual(1);

  // 4. Press again with success -> alert is gone and stays gone.
  await pressStop(page);
  await expect(page.getByRole('alert')).toHaveCount(0);
  await page.waitForTimeout(150);
  await expect(page.getByRole('alert')).toHaveCount(0);

  // 5. Old alert + successor_running -> no alert, old alert does not stay.
  await pressStop(page);
  await expect(alert).toBeVisible();
  await pressStop(page);
  await expect(page.getByRole('alert')).toHaveCount(0);

  // 6. Old alert + not_in_flight -> no alert, old alert does not stay.
  await pressStop(page);
  await expect(alert).toBeVisible();
  await pressStop(page);
  await expect(page.getByRole('alert')).toHaveCount(0);
});
