import { expect, test, type Page } from '../support/browserTest';
import { open, serveProduct } from './support';

// Real-browser proofs against the live Web UI:
// (1) Home B receives ZERO PUT /draft and ZERO POST /api/asr/transcribe requests
//     from Home A's pending work: on cold open, on an already-open tab resuming,
//     with the same and with another account, with delayed /api/session, and
//     with an empty main conversation (ses_main) at Home B; and Home B never
//     paints Home A's cached conversation list while /api/session is still out.
// (2) Positive control: a draft of the current home saves with BOTH
//     X-Avibe-Origin-Instance + X-Avibe-Origin-Principal headers and survives reload,
//     AND the same seeded kept voice recording IS uploaded at its own home with
//     both origin headers.
// (3) Update case: with a realistic pre-update v2 boot record and unmarked v1
//     draft, the pre-update draft stays visible and saves with neither origin
//     header, while words typed over it after the update are stamped to Home A
//     and never reach Home B.

const SESSION_ID = 'ses_main';
const SECOND_SESSION_ID = 'ses_post_update';
const HOME_A_MARK = 'hm1.homeA00000000000000000000000000000000000000';
const HOME_B_MARK = 'hm1.homeB00000000000000000000000000000000000000';

const OWNER_CAPABILITIES = {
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
  can_use_model_hub_reset_cards: true,
};

type RecordedDraftPut = {
  text: string;
  originInstance: string | undefined;
  originPrincipal: string | undefined;
};

type RecordedAsrPost = {
  originInstance: string | undefined;
  originPrincipal: string | undefined;
};

type HomeState = {
  homeMark: string;
  sub: string;
  principal: string;
  sessionDelayMs: number;
  failDraftPut: boolean;
  draft: { text: string; updated_at: string | null };
  revision: number;
  draftPuts: RecordedDraftPut[];
  asrPosts: number;
  asrRequests: RecordedAsrPost[];
  sessionReads: number;
  inboxTitles: string[];
};

function createHome(homeMark: string, sub: string, inboxTitles: string[] = []): HomeState {
  return {
    homeMark,
    sub,
    principal: `remote:${sub}`,
    sessionDelayMs: 0,
    failDraftPut: false,
    draft: { text: '', updated_at: null },
    revision: 0,
    draftPuts: [],
    asrPosts: 0,
    asrRequests: [],
    sessionReads: 0,
    inboxTitles,
  };
}

async function attachHomeServer(page: Page, getHome: () => HomeState) {
  const denied = await serveProduct(page);

  // Inject <meta name="avibe-home-mark" content="..."> into served SPA HTML
  // just as vibe/ui_server.py:_serve_index_document does for remote hosts.
  await page.route('**/*', async (route) => {
    const req = route.request();
    if (req.isNavigationRequest() && req.resourceType() === 'document') {
      const response = await route.fetch();
      const contentType = response.headers()['content-type'] ?? '';
      if (contentType.includes('text/html')) {
        const html = await response.text();
        const mark = getHome().homeMark;
        const tag = `<meta name="avibe-home-mark" content="${mark}">`;
        const body = html.includes('</head>') ? html.replace('</head>', `${tag}</head>`) : `${tag}${html}`;
        await route.fulfill({ response, body });
        return;
      }
      await route.fulfill({ response });
      return;
    }
    await route.fallback();
  });

  await page.route('**/api/session', async (route) => {
    const home = getHome();
    home.sessionReads += 1;
    if (home.sessionDelayMs > 0) {
      await new Promise((r) => setTimeout(r, home.sessionDelayMs));
    }
    await route.fulfill({
      json: {
        remote: true,
        authenticated: true,
        email: `${home.sub}@example.com`,
        sub: home.sub,
        author_id: home.principal,
        home_mark: home.homeMark,
        instance_kind: 'personal',
        instance_role: 'owner',
        capabilities: OWNER_CAPABILITIES,
        owns_instance: true,
        authorization_state: 'current',
        session_expires_at: Math.floor(Date.now() / 1000) + 3600,
      },
    });
  });

  const sessionObj = (id: string) => ({
    id,
    scope_id: null,
    project_id: null,
    title: id === SESSION_ID ? 'Main Bot' : 'Post Update Topic',
    agent_id: 'agt-main',
    agent_name: 'main',
    agent_backend: 'vibey',
    model: null,
    reasoning_effort: null,
    status: 'active',
    agent_status: 'idle',
    pinned: id === SESSION_ID,
    workdir: '/fixture/work',
    native_session_id: null,
    metadata: id === SESSION_ID ? { partner: 'main' } : {},
    created_at: '2027-01-01T00:00:00Z',
    updated_at: '2027-01-01T00:00:00Z',
  });

  const turnState = {
    in_flight: false,
    foreground: 'idle',
    native_turn_started: false,
    pending_input_count: 0,
    background_activities: [],
    pending_activity_output_count: 0,
    connection: 'connected',
  };

  for (const sid of [SESSION_ID, SECOND_SESSION_ID]) {
    await page.route(`**/api/sessions/${sid}/bootstrap`, async (route) => {
      const home = getHome();
      await route.fulfill({
        json: {
          session: sessionObj(sid),
          capabilities: { can_chat: true },
          agents: [{ id: 'agt-main', name: 'main', backend: 'vibey', enabled: true }],
          default_agent_name: 'main',
          config: { ui: {} },
          messages: [],
          queued: [],
          next_after_id: null,
          next_before_id: null,
          draft: sid === SESSION_ID ? home.draft : { text: '', updated_at: null },
          turn_state: turnState,
        },
      });
    });

    await page.route(`**/api/sessions/${sid}`, (route) => route.fulfill({ json: sessionObj(sid) }));
    await page.route(`**/api/sessions/${sid}/queue`, (route) => route.fulfill({ json: { queued: [] } }));
    await page.route(`**/api/sessions/${sid}/turn-state`, (route) => route.fulfill({ json: turnState }));
    await page.route(`**/api/sessions/${sid}/activity**`, (route) => route.fulfill({ json: { groups: [] } }));
    await page.route(`**/api/inbox/${sid}/read`, (route) => route.fulfill({ json: { ok: true } }));

    await page.route(`**/api/sessions/${sid}/draft`, async (route) => {
      const home = getHome();
      if (route.request().method() === 'PUT') {
        const headers = route.request().headers();
        const body = route.request().postDataJSON() as { text?: string };
        home.draftPuts.push({
          text: body?.text ?? '',
          originInstance: headers['x-avibe-origin-instance'],
          originPrincipal: headers['x-avibe-origin-principal'],
        });
        if (home.failDraftPut) {
          await route.fulfill({ status: 503, json: { error: 'offline' } });
          return;
        }
        home.revision += 1;
        const nextDraft = {
          text: body?.text ?? '',
          updated_at: `2027-01-02T10:00:${String(home.revision).padStart(2, '0')}Z`,
        };
        if (sid === SESSION_ID) home.draft = nextDraft;
        await route.fulfill({ json: { ok: true, draft: nextDraft } });
        return;
      }
      await route.fulfill({ json: sid === SESSION_ID ? home.draft : { text: '', updated_at: null } });
    });
  }

  await page.route('**/api/inbox**', async (route) => {
    const home = getHome();
    if (route.request().url().endsWith('/read')) {
      await route.fulfill({ json: { ok: true } });
      return;
    }
    const sessions = home.inboxTitles.map((title, idx) => ({
      id: idx === 0 ? SESSION_ID : `ses_inbox_${idx}`,
      title,
      agent_name: 'main',
      status: 'active',
      pinned: idx === 0,
      unread_count: 0,
      updated_at: '2027-01-02T09:00:00Z',
      last_active_at: '2027-01-02T09:00:00Z',
    }));
    await route.fulfill({ json: { sessions, unread_total: 0 } });
  });
  await page.route('**/api/asr/status', (route) =>
    route.fulfill({ json: { available: true, consent: 'granted' } }),
  );
  await page.route('**/api/asr/telemetry', (route) => route.fulfill({ json: { ok: true } }));
  await page.route('**/api/cloud/token', (route) => route.fulfill({ status: 503, json: {} }));
  await page.route('**/api/asr/transcribe', async (route) => {
    const headers = route.request().headers();
    const home = getHome();
    home.asrPosts += 1;
    home.asrRequests.push({
      originInstance: headers['x-avibe-origin-instance'],
      originPrincipal: headers['x-avibe-origin-principal'],
    });
    await route.fulfill({ json: { text: 'transcribed kept voice take', cleanup: 'success' } });
  });

  return denied;
}

async function seedPendingVoiceTakeForHome(page: Page, homeMark: string, principal: string, id: string) {
  await page.evaluate(
    async ({ session, owner, takeId }) => {
      const request = indexedDB.open('avibe-voice-takes', 1);
      request.onupgradeneeded = () => {
        const db = request.result;
        if (!db.objectStoreNames.contains('takes')) db.createObjectStore('takes', { keyPath: 'id' });
        if (!db.objectStoreNames.contains('segments')) {
          db.createObjectStore('segments', { keyPath: 'id' }).createIndex('byTake', 'take');
        }
      };
      const db = await new Promise<IDBDatabase>((resolve, reject) => {
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error);
      });
      const tx = db.transaction(['takes', 'segments'], 'readwrite');
      tx.objectStore('takes').put({
        id: takeId,
        target: session,
        intent: 'send',
        status: 'pending',
        principal: owner,
        generation: Number(localStorage.getItem('avibe.sign-out-generation.v1') ?? 0),
        revision: 1,
        createdAt: Date.now(),
        updatedAt: Date.now(),
        segments: [{ sequence: 0, durationMs: 1200, final: true }],
      });
      tx.objectStore('segments').put({
        id: [takeId, 0],
        take: takeId,
        audio: new Uint8Array([1, 2, 3, 4]).buffer,
      });
      await new Promise<void>((resolve, reject) => {
        tx.oncomplete = () => resolve();
        tx.onerror = () => reject(tx.error);
      });
      db.close();
    },
    { session: SESSION_ID, owner: `${homeMark}\u0000${principal}`, takeId: id },
  );
}

test('Home B receives ZERO draft PUTs and ZERO audio uploads from Home A across cold open (delayed, same & different account) and already-open tab resume, and never paints Home A conversation list while /api/session is pending', async ({
  page,
  context,
}) => {
  let activeHome = createHome(HOME_A_MARK, 'alice', ['Home A Private Topic']);
  activeHome.failDraftPut = true; // Keep Home A's draft dirty locally.

  await attachHomeServer(page, () => activeHome);
  await open(page, `/chat/${SESSION_ID}`);
  const composer = page.getByRole('textbox').first();
  await expect(composer).toBeVisible();
  await composer.fill('secret unsaved draft on Home A');

  // Wait for the dirty v2 draft to land in localStorage under Home A's mark.
  await expect
    .poll(async () =>
      page.evaluate(() =>
        Object.keys(localStorage).filter((k) => k.startsWith('avibe.session-draft-mutation.v2.')).length,
      ),
    )
    .toBeGreaterThan(0);

  // Also seed a kept pending voice take belonging to Home A.
  await seedPendingVoiceTakeForHome(page, HOME_A_MARK, 'remote:alice', 'take-home-a');

  // --- (1a) Already-open tab of Home A resuming when Home B (same account alice, empty ses_main) now answers ---
  const homeBSame = createHome(HOME_B_MARK, 'alice');
  activeHome = homeBSame;
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('online'));
  });
  await expect.poll(() => homeBSame.sessionReads).toBeGreaterThan(0);
  await page.waitForTimeout(800);
  expect(homeBSame.draftPuts).toEqual([]);
  expect(homeBSame.asrPosts).toBe(0);

  // --- (1b) Cold open on Home B with DELAYED /api/session, SAME account (remote:alice), empty ses_main ---
  // Also verify Home A's cached conversation list is NOT painted while Home B's /api/session is still out.
  const pageB1 = await context.newPage();
  const homeBDelayed = createHome(HOME_B_MARK, 'alice', ['Home B Fresh Topic']);
  homeBDelayed.sessionDelayMs = 600;
  await attachHomeServer(pageB1, () => homeBDelayed);
  await open(pageB1, `/chat/${SESSION_ID}`);
  // While /api/session is still delayed, Home A's cached conversation title must NOT appear.
  expect(await pageB1.getByText('Home A Private Topic').count()).toBe(0);
  await expect.poll(() => homeBDelayed.sessionReads).toBeGreaterThan(0);
  await expect(pageB1.getByRole('textbox').first()).toBeVisible();
  await pageB1.waitForTimeout(800);
  expect(homeBDelayed.draftPuts).toEqual([]);
  expect(homeBDelayed.asrPosts).toBe(0);
  expect(await pageB1.getByText('Home A Private Topic').count()).toBe(0);
  expect((await pageB1.getByRole('textbox').first().textContent())?.trim() ?? '').toBe('');
  await pageB1.close();

  // --- (1c) Cold open on Home B with DIFFERENT account (remote:bob), empty ses_main ---
  const pageB2 = await context.newPage();
  const homeBOther = createHome(HOME_B_MARK, 'bob');
  await attachHomeServer(pageB2, () => homeBOther);
  await open(pageB2, `/chat/${SESSION_ID}`);
  await expect.poll(() => homeBOther.sessionReads).toBeGreaterThan(0);
  await expect(pageB2.getByRole('textbox').first()).toBeVisible();
  await pageB2.waitForTimeout(800);
  expect(homeBOther.draftPuts).toEqual([]);
  expect(homeBOther.asrPosts).toBe(0);
  expect((await pageB2.getByRole('textbox').first().textContent())?.trim() ?? '').toBe('');

  // Verify Home A's stored v2 draft was NOT deleted by Home B.
  const homeADraftStillPresent = await pageB2.evaluate((mark) => {
    const encoded = encodeURIComponent(mark);
    return Object.keys(localStorage).some(
      (k) => k.startsWith(`avibe.session-draft-mutation.v2.${encoded}:`),
    );
  }, HOME_A_MARK);
  expect(homeADraftStillPresent).toBe(true);
  await pageB2.close();
});

test('positive control: current home draft and seeded kept voice recording upload with BOTH origin headers', async ({ page }) => {
  const homeB = createHome(HOME_B_MARK, 'bob');
  await attachHomeServer(page, () => homeB);
  await open(page, `/chat/${SESSION_ID}`);

  const composer = page.getByRole('textbox').first();
  await expect(composer).toBeVisible();
  await composer.fill('fresh draft on Home B');

  await expect.poll(() => homeB.draftPuts.length).toBeGreaterThan(0);
  const lastPut = homeB.draftPuts.at(-1)!;
  expect(lastPut.text).toBe('fresh draft on Home B');
  expect(lastPut.originInstance).toBe(HOME_B_MARK);
  expect(lastPut.originPrincipal).toBe('remote:bob');

  // Seed a kept voice recording for Home B (same helper used for Home A's zero-leak
  // proof) and reload so the counter-test proves the recording IS uploaded at its own home.
  await seedPendingVoiceTakeForHome(page, HOME_B_MARK, 'remote:bob', 'take-home-b-positive');
  await page.reload();
  await expect(page.getByRole('textbox').first()).toContainText('fresh draft on Home B');
  await expect.poll(() => homeB.asrPosts, { timeout: 10_000 }).toBeGreaterThan(0);
  const asrReq = homeB.asrRequests[0]!;
  expect(asrReq.originInstance).toBe(HOME_B_MARK);
  expect(asrReq.originPrincipal).toBe('remote:bob');
});

test('update case: with a pre-update boot record, untouched unmarked draft stays visible and saves without headers, while new words typed over it stay bound to Home A', async ({
  page,
  context,
}) => {
  const homeA = createHome(HOME_A_MARK, 'alice');

  // Seed a realistic pre-update browser state: a v2 boot record (no home_mark),
  // an unmarked v1 dirty draft, and a kept new-topic draft in sessionStorage.
  await page.addInitScript((ownerCaps) => {
    if (!localStorage.getItem('__seeded_legacy_v1')) {
      localStorage.setItem('__seeded_legacy_v1', '1');
      localStorage.setItem(
        'avibe.boot-session.v1',
        JSON.stringify({
          version: 2,
          savedAt: Date.now() - 1000,
          generation: 0,
          session: {
            remote: true,
            authenticated: true,
            email: 'alice@example.com',
            sub: 'alice',
            author_id: 'remote:alice',
            instance_kind: 'personal',
            instance_role: 'owner',
            capabilities: ownerCaps,
            owns_instance: true,
            authorization_state: 'current',
            session_expires_at: Math.floor(Date.now() / 1000) + 3600,
          },
        }),
      );
      localStorage.setItem(
        'avibe.session-draft.v1.ses_main',
        JSON.stringify({
          version: 1,
          text: 'pre-update unsaved draft',
          serverUpdatedAt: null,
          dirty: true,
          mutationId: 'legacy-m1',
          savedAt: Date.now() - 5000,
        }),
      );
      sessionStorage.setItem('avibe:new-topic-draft:v1:remote:alice', 'kept new topic words');
    }
  }, OWNER_CAPABILITIES);

  await attachHomeServer(page, () => homeA);
  await open(page, `/chat/${SESSION_ID}`);

  // Pre-update unmarked draft appears in composer and syncs with NEITHER origin header.
  await expect(page.getByRole('textbox').first()).toContainText('pre-update unsaved draft');
  await expect.poll(() => homeA.draftPuts.some((p) => p.text === 'pre-update unsaved draft')).toBe(true);
  const legacyPut = homeA.draftPuts.find((p) => p.text === 'pre-update unsaved draft')!;
  expect(legacyPut.originInstance).toBeUndefined();
  expect(legacyPut.originPrincipal).toBeUndefined();

  // Kept new-topic draft survived the first load after the update (v2 boot replay -> live answer).
  expect(
    await page.evaluate(() => sessionStorage.getItem('avibe:new-topic-draft:v1:remote:alice')),
  ).toBe('kept new topic words');

  // Typing new words over that old draft after the update stamps them to Home A (v2) and
  // retires the old v1 key so they never reach Home B.
  homeA.failDraftPut = true;
  await page.getByRole('textbox').first().fill('new words typed after update on Home A');
  await expect
    .poll(async () =>
      page.evaluate((mark) => {
        const encoded = encodeURIComponent(mark);
        return (
          Object.keys(localStorage).some(
            (k) => k.startsWith(`avibe.session-draft-mutation.v2.${encoded}:`),
          )
          && localStorage.getItem('avibe.session-draft.v1.ses_main') === null
        );
      }, HOME_A_MARK),
    )
    .toBe(true);

  // Open Home B (same account alice, empty conversation): Home A's post-update draft NEVER reaches Home B.
  const pageB = await context.newPage();
  const homeB = createHome(HOME_B_MARK, 'alice');
  await attachHomeServer(pageB, () => homeB);
  await open(pageB, `/chat/${SESSION_ID}`);
  await expect.poll(() => homeB.sessionReads).toBeGreaterThan(0);
  await expect(pageB.getByRole('textbox').first()).toBeVisible();
  await pageB.waitForTimeout(800);
  expect(homeB.draftPuts).toEqual([]);
  expect((await pageB.getByRole('textbox').first().textContent())?.trim() ?? '').toBe('');
  await pageB.close();
});
