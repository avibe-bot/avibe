/**
 * RC35 Row 2 (#6659) real-service phone-width Playwright verifier (Chromium & WebKit).
 *
 * Exercises all 5 points of gate deputy sesdsyh9bmz5f/18757 Row 2:
 *   1. Slow POST /api/sessions -> type & send before creation resolves -> Back at once -> stands once in new chat
 *   2. + and Back without a word -> nothing is left (SQLite, topic-list, sessions, archived-chats)
 *   3. Saved draft in the chat he came from stays intact (and never leaks to the new chat)
 *   4. Second manager (member) sees and hears nothing (0 SSE frames, 0 list rows, 404 direct GET) before first word
 *   5. Way back to rc34 (e918307c3df5) with one empty chat open -> ordinary chat, zero errors, send works
 */

import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';

const RC35_ROOT = path.resolve(process.env.ROW2_RC35_ROOT);
const RC34_ROOT = path.resolve(process.env.ROW2_RC34_ROOT);
const RC35_PYTHON = path.resolve(process.env.ROW2_RC35_PYTHON);
const RC34_PYTHON = path.resolve(process.env.ROW2_RC34_PYTHON);
const HARNESS_PY = path.resolve(process.env.ROW2_HARNESS_PY);
const BROWSER_NAME = process.env.ROW2_BROWSER || 'chromium';
const REPORT_PATH = path.resolve(process.env.ROW2_REPORT_PATH || `row2-report-${BROWSER_NAME}.json`);

const requireFromUi = createRequire(path.join(RC35_ROOT, 'ui', 'package.json'));
const playwright = requireFromUi('playwright');

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function waitForFile(filePath, timeoutMs = 60_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const txt = await fs.readFile(filePath, 'utf-8');
      if (txt.trim()) return JSON.parse(txt);
    } catch {}
    await sleep(200);
  }
  throw new Error(`Timed out waiting for ${filePath}`);
}

async function ctrlGet(controlUrl, p) {
  const r = await fetch(`${controlUrl}${p}`);
  assert.equal(r.status, 200, `GET ${p} failed: ${r.status}`);
  return r.json();
}

async function ctrlPost(controlUrl, p, body) {
  const r = await fetch(`${controlUrl}${p}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const txt = await r.text();
  assert.equal(r.status, 200, `POST ${p} failed: ${r.status} ${txt}`);
  return JSON.parse(txt);
}

async function waitForCondition(fn, timeoutMs = 20_000, label = 'condition') {
  const deadline = Date.now() + timeoutMs;
  let lastVal;
  while (Date.now() < deadline) {
    lastVal = await fn();
    if (lastVal) return lastVal;
    await sleep(150);
  }
  throw new Error(`Timed out waiting for ${label} (last=${JSON.stringify(lastVal)})`);
}

async function pageFetch(page, pathStr) {
  return page.evaluate(async (p) => {
    const resp = await fetch(p, { credentials: 'include' });
    const text = await resp.text();
    let json = null;
    try {
      json = JSON.parse(text);
    } catch {}
    return { status: resp.status, text, json };
  }, pathStr);
}

async function signInViaOidc(page, origin) {
  await page.goto(`${origin}/auth/login?next=%2Fprojects`, { waitUntil: 'domcontentloaded' });
  // LoopbackOIDCProvider defaults to _consent_ui=False (auto-302 callback into /projects),
  // so the real OIDC PKCE exchange completes automatically and lands on Topics home (/projects).
  await page.waitForURL((u) => u.origin === origin && !u.pathname.startsWith('/auth/'), { timeout: 25_000 });
  if (new URL(page.url()).pathname !== '/projects') {
    await page.goto(`${origin}/projects`, { waitUntil: 'domcontentloaded' });
  }
  await page.locator('[data-topics-plus]').waitFor({ state: 'visible', timeout: 25_000 });
}

async function openPlusTemporaryAgent(page) {
  const plus = page.locator('[data-topics-plus]');
  await plus.waitFor({ state: 'visible', timeout: 15_000 });
  const t0 = Date.now();
  await plus.click();
  // Either picker opens (partners/new-project offered) or navigates directly to /chat/__new_...
  const face = page.locator('[data-new-topic-with=""]');
  const appeared = await Promise.race([
    face.waitFor({ state: 'visible', timeout: 5_000 }).then(() => 'picker'),
    page.waitForURL(/\/chat\//, { timeout: 5_000 }).then(() => 'direct'),
  ]);
  let tapToChatMs;
  if (appeared === 'picker') {
    const tPick = Date.now();
    await face.click();
    await page.waitForURL(/\/chat\//, { timeout: 10_000 });
    tapToChatMs = Date.now() - tPick;
  } else {
    tapToChatMs = Date.now() - t0;
  }
  return { tapToChatMs, urlAfterTap: page.url() };
}

async function typeIntoComposer(page, text) {
  const box = page.getByRole('textbox').first();
  await box.waitFor({ state: 'visible', timeout: 10_000 });
  await box.click();
  await page.keyboard.type(text);
}

async function clickSend(page) {
  const btn = page.getByRole('button', { name: /^Send$/i }).first();
  await btn.waitFor({ state: 'visible', timeout: 10_000 });
  await waitForCondition(async () => !(await btn.isDisabled()), 10_000, 'send button enabled');
  await btn.click();
}

async function clickBack(page) {
  const btn = page.getByRole('button', { name: /^Back$/i }).first();
  await btn.waitFor({ state: 'visible', timeout: 10_000 });
  await btn.click();
}

async function run() {
  const tmpDir = await fs.mkdtemp(path.join(os.tmpdir(), 'avibe-row2-ready-'));
  const readyFile = path.join(tmpDir, 'ready.json');
  const stderrChunks = [];

  const child = spawn(
    RC35_PYTHON,
    [
      HARNESS_PY,
      '--rc35-root', RC35_ROOT,
      '--rc35-python', RC35_PYTHON,
      '--rc34-root', RC34_ROOT,
      '--rc34-python', RC34_PYTHON,
      '--ready-file', readyFile,
    ],
    { stdio: ['ignore', 'pipe', 'pipe'] },
  );
  let childExited = null;
  child.on('exit', (code, sig) => {
    childExited = `code=${code} signal=${sig}`;
  });
  child.on('error', (err) => {
    childExited = `spawn error: ${err}`;
  });
  child.stderr.on('data', (d) => stderrChunks.push(d.toString()));
  child.stdout.on('data', (d) => stderrChunks.push(d.toString()));

  const waitForReady = async (timeoutMs = 75_000) => {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (childExited) {
        throw new Error(`Harness exited early (${childExited}):\n${stderrChunks.join('')}`);
      }
      try {
        const txt = await fs.readFile(readyFile, 'utf-8');
        if (txt.trim()) return JSON.parse(txt);
      } catch {}
      await sleep(200);
    }
    throw new Error(`Timed out waiting for ${readyFile}:\n${stderrChunks.join('')}`);
  };

  const report = {
    browser: BROWSER_NAME,
    viewport: '390x844',
    rc35_sha: process.env.ROW2_RC35_SHA || 'unknown',
    rc34_sha: process.env.ROW2_RC34_SHA || 'unknown',
    checks: {},
    pageErrors: [],
    webkitUnloadAborts: [],
    http5xx: [],
    note: 'Physical iPhone soft-keyboard persistence after + is not exercised in Linux WebKit.',
  };

  let fullDocumentNavInFlight = false;
  const attachListeners = (page, who) => {
    page.on('pageerror', (err) => {
      const message = String(err);
      if (
        BROWSER_NAME === 'webkit'
        && fullDocumentNavInFlight
        && message.includes('due to access control checks')
      ) {
        report.webkitUnloadAborts.push({ who, message });
        return;
      }
      report.pageErrors.push({ who, message });
    });
    page.on('response', (resp) => {
      if (resp.status() >= 500) report.http5xx.push({ who, status: resp.status(), url: resp.url() });
    });
  };

  const openPriorDraftChatFromTopics = async (page, draftChatId) => {
    const row = page.getByText('Prior Draft Chat', { exact: true }).first();
    if (!(await row.isVisible().catch(() => false))) {
      const proj = page.getByText('Smoke Workspace', { exact: true }).first();
      await proj.waitFor({ state: 'visible', timeout: 15_000 });
      await proj.click();
    }
    await row.waitFor({ state: 'visible', timeout: 15_000 });
    await row.click();
    await page.waitForURL(new RegExp(`/chat/${draftChatId}$`), { timeout: 15_000 });
  };

  let browser;
  let ownerPage;
  let mgr2Page;
  try {
    const info = await waitForReady(75_000);
    const { control_url: controlUrl, origin, draft_chat_id: draftChatId } = info;
    console.log(`[row2:${BROWSER_NAME}] harness ready at ${origin}, draftChatId=${draftChatId}`);

    const engine = BROWSER_NAME === 'webkit' ? playwright.webkit : playwright.chromium;
    browser = await engine.launch();

    // Context A: Owner at phone width 390x844
    const ownerCtx = await browser.newContext({
      viewport: { width: 390, height: 844 },
      hasTouch: true,
      ignoreHTTPSErrors: true,
      locale: 'en-US',
    });
    ownerPage = await ownerCtx.newPage();
    attachListeners(ownerPage, 'owner');
    await signInViaOidc(ownerPage, origin);

    // Context B: Second Manager (member) at phone width 390x844
    await ctrlPost(controlUrl, '/control/oidc-user', {
      subject: 'row2-manager-2',
      email: 'manager2@row2.local',
      role: 'member',
      access_source: 'email',
    });
    const mgr2Ctx = await browser.newContext({
      viewport: { width: 390, height: 844 },
      hasTouch: true,
      ignoreHTTPSErrors: true,
      locale: 'en-US',
    });
    mgr2Page = await mgr2Ctx.newPage();
    attachListeners(mgr2Page, 'manager2');
    await signInViaOidc(mgr2Page, origin);

    // Verify roles via real /api/session (through browser fetch so *.localhost resolves inside Docker)
    const ownerSessResp = await pageFetch(ownerPage, '/api/session');
    const mgr2SessResp = await pageFetch(mgr2Page, '/api/session');
    assert.equal(ownerSessResp.status, 200, `owner /api/session status ${ownerSessResp.status}`);
    assert.equal(mgr2SessResp.status, 200, `mgr2 /api/session status ${mgr2SessResp.status}`);
    const ownerSess = ownerSessResp.json;
    const mgr2Sess = mgr2SessResp.json;
    assert.equal(ownerSess.instance_role, 'owner');
    assert.equal(ownerSess.topic_list, true);
    assert.equal(mgr2Sess.instance_role, 'member');
    assert.equal(mgr2Sess.topic_list, true);

    // ------------------------------------------------------------------
    // CHECK 3 (setup): Save a real draft in the prior chat before tapping +
    // ------------------------------------------------------------------
    const DRAFT_TEXT = 'Saved draft in prior chat 42';
    await openPriorDraftChatFromTopics(ownerPage, draftChatId);
    await ownerPage.getByText('Existing note in prior chat').waitFor({ state: 'visible', timeout: 15_000 });
    const draftSaveResp = ownerPage.waitForResponse(
      (r) => r.url().includes(`/api/sessions/${draftChatId}/draft`) && r.request().method() === 'PUT' && r.status() === 200,
      { timeout: 15_000 },
    );
    await typeIntoComposer(ownerPage, DRAFT_TEXT);
    await draftSaveResp;
    const dbAfterDraft = await ctrlGet(controlUrl, `/control/db-inspect?sid=${draftChatId}`);
    assert.equal(dbAfterDraft.saved_draft, DRAFT_TEXT, 'Prior chat draft must be saved in SQLite');
    await clickBack(ownerPage);
    await ownerPage.locator('[data-topics-plus]').waitFor({ state: 'visible', timeout: 15_000 });

    // ------------------------------------------------------------------
    // CHECK 1: Slow POST /api/sessions -> type & send before POST resolves -> Back at once
    // ------------------------------------------------------------------
    const SLOW_MSG = 'Sent during slow create once';
    let slowCreatedSid = null;
    let slowPostResolvedAt = 0;
    const slowPostStarted = { at: 0 };

    const slowHandler = async (route) => {
      const req = route.request();
      if (req.method() === 'POST' && new URL(req.url()).pathname === '/api/sessions') {
        slowPostStarted.at = Date.now();
        await sleep(1400);
        await route.continue();
        return;
      }
      await route.continue();
    };
    await ownerPage.route('**/api/sessions', slowHandler);

    const slowCreateRespPromise = ownerPage.waitForResponse(
      (r) => new URL(r.url()).pathname === '/api/sessions' && r.request().method() === 'POST' && r.status() === 201,
      { timeout: 20_000 },
    );

    const openSlow = await openPlusTemporaryAgent(ownerPage);
    assert.match(openSlow.urlAfterTap, /\/chat\/__new_/, `Expected pending URL, got ${openSlow.urlAfterTap}`);
    // Verify zero cross-chat draft leak into the new chat composer
    const initialNewBoxText = ((await ownerPage.getByRole('textbox').first().textContent()) || '').trim();
    assert.equal(initialNewBoxText, '', `New chat leaked prior draft: ${initialNewBoxText}`);

    await typeIntoComposer(ownerPage, SLOW_MSG);
    await clickSend(ownerPage);
    await clickBack(ownerPage);
    const backClickedAt = Date.now();
    await ownerPage.locator('[data-topics-plus]').waitFor({ state: 'visible', timeout: 15_000 });

    const slowCreateResp = await slowCreateRespPromise;
    slowPostResolvedAt = Date.now();
    const slowCreated = await slowCreateResp.json();
    slowCreatedSid = slowCreated.id;
    assert.ok(slowCreatedSid && !slowCreatedSid.startsWith('__new_'), `Expected real sid, got ${slowCreatedSid}`);
    assert.ok(
      backClickedAt < slowPostResolvedAt,
      `Back must happen BEFORE slow POST resolved (back=${backClickedAt}, postResolved=${slowPostResolvedAt})`,
    );

    await ownerPage.unroute('**/api/sessions', slowHandler);

    // Wait for off-page deferred send to commit in real SQLite
    const slowDb = await waitForCondition(async () => {
      const infoDb = await ctrlGet(controlUrl, `/control/db-inspect?sid=${slowCreatedSid}`);
      return infoDb.user_messages && infoDb.user_messages.length > 0 ? infoDb : null;
    }, 20_000, 'slow-create message persisted in SQLite');
    await sleep(800); // give any buggy duplicate retry a window to fire
    const slowDbFinal = await ctrlGet(controlUrl, `/control/db-inspect?sid=${slowCreatedSid}`);
    assert.deepEqual(slowDbFinal.user_messages, [SLOW_MSG], 'Message must stand ONCE in SQLite');
    assert.equal(slowDbFinal.session.opened_empty_by, null, 'Promoted chat must clear opened_empty_by');

    // Open the new chat via SPA topic row and verify it renders ONCE in the transcript
    const slowRow = ownerPage.getByText(SLOW_MSG, { exact: true }).first();
    await slowRow.waitFor({ state: 'visible', timeout: 15_000 });
    await slowRow.click();
    await ownerPage.waitForURL(new RegExp(`/chat/${slowCreatedSid}$`), { timeout: 15_000 });
    const transcript = ownerPage.getByTestId('chat-transcript');
    await transcript.getByText(SLOW_MSG, { exact: true }).waitFor({ state: 'visible', timeout: 15_000 });
    const slowDomCount = await transcript.getByText(SLOW_MSG, { exact: true }).count();
    assert.equal(slowDomCount, 1, `Expected message rendered once in transcript DOM, got ${slowDomCount}`);
    report.checks.slow_create_send_and_back = {
      passed: true,
      sid: slowCreatedSid,
      tapToChatMs: openSlow.tapToChatMs,
      backBeforePostMs: slowPostResolvedAt - backClickedAt,
      dbMessageCount: slowDbFinal.user_messages.length,
      domMessageCount: slowDomCount,
    };

    await clickBack(ownerPage);
    await ownerPage.locator('[data-topics-plus]').waitFor({ state: 'visible', timeout: 15_000 });

    // CHECK 3 (verify): Prior chat saved draft is STILL intact in both SQLite and DOM
    const priorDbAfter = await ctrlGet(controlUrl, `/control/db-inspect?sid=${draftChatId}`);
    assert.equal(priorDbAfter.saved_draft, DRAFT_TEXT, 'Saved draft in prior chat must remain in SQLite');
    await openPriorDraftChatFromTopics(ownerPage, draftChatId);
    await waitForCondition(async () => {
      const txt = ((await ownerPage.getByRole('textbox').first().textContent()) || '').trim();
      return txt.includes(DRAFT_TEXT);
    }, 15_000, 'prior chat draft restored in DOM');
    report.checks.saved_draft_in_prior_chat_preserved = {
      passed: true,
      draftChatId,
      draftText: DRAFT_TEXT,
    };

    await clickBack(ownerPage);
    await ownerPage.locator('[data-topics-plus]').waitFor({ state: 'visible', timeout: 15_000 });

    // ------------------------------------------------------------------
    // CHECK 2: + and Back without a word -> nothing is left
    // ------------------------------------------------------------------
    const emptyCreatePromise = ownerPage.waitForResponse(
      (r) => new URL(r.url()).pathname === '/api/sessions' && r.request().method() === 'POST' && r.status() === 201,
      { timeout: 15_000 },
    );
    await openPlusTemporaryAgent(ownerPage);
    const emptyCreateResp = await emptyCreatePromise;
    const emptySid = (await emptyCreateResp.json()).id;
    await ownerPage.waitForURL(new RegExp(`/chat/${emptySid}$`), { timeout: 15_000 });

    const deletePromise = ownerPage.waitForResponse(
      (r) => new URL(r.url()).pathname === `/api/sessions/${emptySid}/empty` && r.request().method() === 'DELETE',
      { timeout: 15_000 },
    );
    await clickBack(ownerPage);
    const deleteResp = await deletePromise;
    assert.equal(deleteResp.status(), 200, `Empty discard DELETE /empty returned ${deleteResp.status()}`);
    const deleteBody = await deleteResp.json();
    assert.equal(deleteBody.deleted, true, `Expected deleted=true, got ${JSON.stringify(deleteBody)}`);
    await ownerPage.locator('[data-topics-plus]').waitFor({ state: 'visible', timeout: 15_000 });

    const emptyDb = await ctrlGet(controlUrl, `/control/db-inspect?sid=${emptySid}`);
    assert.equal(emptyDb.session_exists, false, 'Untouched empty chat must be deleted from SQLite');
    const topicListText = (await pageFetch(ownerPage, '/api/topic-list')).text;
    const sessionsText = (await pageFetch(ownerPage, '/api/sessions')).text;
    const archivedText = (await pageFetch(ownerPage, '/api/archived-chats')).text;
    assert.ok(!topicListText.includes(emptySid), 'emptySid must not appear in /api/topic-list');
    assert.ok(!sessionsText.includes(emptySid), 'emptySid must not appear in /api/sessions');
    assert.ok(!archivedText.includes(emptySid), 'emptySid must not appear in /api/archived-chats');
    report.checks.plus_and_back_leaves_nothing = {
      passed: true,
      discardedSid: emptySid,
      deleteStatus: deleteResp.status(),
      sessionExistsInDb: emptyDb.session_exists,
    };

    // ------------------------------------------------------------------
    // CHECK 4: Second manager sees and hears nothing before the first word
    // ------------------------------------------------------------------
    await mgr2Page.evaluate(() => {
      window.__row2SseFrames = [];
      const es = new EventSource('/api/events');
      const record = (kind) => (ev) => {
        window.__row2SseFrames.push({ kind, data: String(ev.data || '') });
      };
      for (const k of [
        'session.activity',
        'session.turn_state',
        'message.new',
        'message.updated',
        'inbox.session.updated',
        'inbox.unread.changed',
      ]) {
        es.addEventListener(k, record(k));
      }
      es.onmessage = record('message');
      window.__row2Es = es;
    });
    await sleep(500); // allow EventSource handshake to attach

    await ownerPage.locator('[data-topics-plus]').waitFor({ state: 'visible', timeout: 15_000 });
    const privCreatePromise = ownerPage.waitForResponse(
      (r) => new URL(r.url()).pathname === '/api/sessions' && r.request().method() === 'POST' && r.status() === 201,
      { timeout: 15_000 },
    );
    await openPlusTemporaryAgent(ownerPage);
    const privSid = (await (await privCreatePromise).json()).id;
    await ownerPage.waitForURL(new RegExp(`/chat/${privSid}$`), { timeout: 15_000 });
    await sleep(1200); // give any leaky SSE frame time to arrive

    const mgr2FramesBefore = await mgr2Page.evaluate(() => window.__row2SseFrames);
    const leakyFrames = mgr2FramesBefore.filter((f) => f.data.includes(privSid));
    assert.equal(leakyFrames.length, 0, `Second manager received SSE frame for private empty chat: ${JSON.stringify(leakyFrames)}`);

    const mgr2TopicList = (await pageFetch(mgr2Page, '/api/topic-list')).text;
    const mgr2Sessions = (await pageFetch(mgr2Page, '/api/sessions')).text;
    const mgr2Inbox = (await pageFetch(mgr2Page, '/api/inbox')).text;
    const mgr2Direct = await pageFetch(mgr2Page, `/api/sessions/${privSid}`);
    assert.ok(!mgr2TopicList.includes(privSid), 'Second manager must not see privSid in /api/topic-list');
    assert.ok(!mgr2Sessions.includes(privSid), 'Second manager must not see privSid in /api/sessions');
    assert.ok(!mgr2Inbox.includes(privSid), 'Second manager must not see privSid in /api/inbox');
    assert.equal(mgr2Direct.status, 404, `Second manager direct GET expected 404, got ${mgr2Direct.status}`);

    // Now Owner sends first word -> Second manager sees it!
    const FIRST_PUBLIC_WORD = 'First word promotes chat';
    await typeIntoComposer(ownerPage, FIRST_PUBLIC_WORD);
    await clickSend(ownerPage);
    await waitForCondition(async () => {
      const r = await pageFetch(mgr2Page, `/api/sessions/${privSid}`);
      return r.status === 200;
    }, 15_000, 'second manager sees promoted chat');
    const mgr2ListAfter = (await pageFetch(mgr2Page, '/api/topic-list')).text;
    assert.ok(mgr2ListAfter.includes(privSid), 'Second manager must see promoted chat in /api/topic-list');
    await mgr2Page.evaluate(() => {
      window.__row2Es?.close();
    });
    report.checks.second_manager_isolated_before_first_word = {
      passed: true,
      privSid,
      sseFramesCapturedTotal: mgr2FramesBefore.length,
      sseLeakyFrames: leakyFrames.length,
      directGetBeforeStatus: mgr2Direct.status,
      visibleAfterFirstWord: true,
    };

    // ------------------------------------------------------------------
    // CHECK 5: Way back to rc34 with one empty chat open -> ordinary chat
    // ------------------------------------------------------------------
    await clickBack(ownerPage);
    await ownerPage.locator('[data-topics-plus]').waitFor({ state: 'visible', timeout: 15_000 });
    const rbCreatePromise = ownerPage.waitForResponse(
      (r) => new URL(r.url()).pathname === '/api/sessions' && r.request().method() === 'POST' && r.status() === 201,
      { timeout: 15_000 },
    );
    await openPlusTemporaryAgent(ownerPage);
    const rollbackSid = (await (await rbCreatePromise).json()).id;
    await ownerPage.waitForURL(new RegExp(`/chat/${rollbackSid}$`), { timeout: 15_000 });
    const rbDbBefore = await ctrlGet(controlUrl, `/control/db-inspect?sid=${rollbackSid}`);
    assert.ok(rbDbBefore.session?.opened_empty_by, 'rollbackSid must be stamped opened_empty_by before rollback');

    // Roll back real server from rc35 -> rc34 on the exact same AVIBE_HOME & SQLite!
    fullDocumentNavInFlight = true;
    const switched = await ctrlPost(controlUrl, '/control/switch-to-rc34', {});
    assert.equal(switched.active_version, 'rc34');

    // Reload the open empty chat on real rc34
    await ownerPage.goto(`${origin}/chat/${rollbackSid}`, { waitUntil: 'domcontentloaded' });
    await ownerPage.getByRole('textbox').first().waitFor({ state: 'visible', timeout: 20_000 });
    await mgr2Page.goto(`${origin}/projects`, { waitUntil: 'domcontentloaded' });
    await mgr2Page.locator('[data-topics-plus]').waitFor({ state: 'visible', timeout: 15_000 });
    fullDocumentNavInFlight = false;
    const rbGet = await pageFetch(ownerPage, `/api/sessions/${rollbackSid}`);
    assert.equal(rbGet.status, 200, `rc34 GET /api/sessions/${rollbackSid} returned ${rbGet.status}`);
    const rbTopicList = (await pageFetch(ownerPage, '/api/topic-list')).text;
    assert.ok(rbTopicList.includes(rollbackSid), 'Open empty chat should appear as an ordinary chat on rc34');

    // Send a real message in that chat on rc34 to prove nothing is broken
    const RC34_MSG = 'Still works normally on rc34';
    await typeIntoComposer(ownerPage, RC34_MSG);
    await clickSend(ownerPage);
    await waitForCondition(async () => {
      const d = await ctrlGet(controlUrl, `/control/db-inspect?sid=${rollbackSid}`);
      return d.user_messages && d.user_messages.includes(RC34_MSG);
    }, 15_000, 'rc34 message persisted in rollback chat');

    // Verify second manager also loads rc34 /api/topic-list cleanly
    const mgr2Rc34 = await pageFetch(mgr2Page, '/api/topic-list');
    assert.equal(mgr2Rc34.status, 200);

    report.checks.rollback_to_rc34_with_empty_chat_open = {
      passed: true,
      rollbackSid,
      rc34GetStatus: rbGet.status,
      rc34MessagePersisted: true,
      mgr2Rc34ListStatus: mgr2Rc34.status,
    };

    assert.equal(report.pageErrors.length, 0, `Unexpected page errors: ${JSON.stringify(report.pageErrors)}`);
    assert.equal(report.http5xx.length, 0, `Unexpected HTTP 5xx: ${JSON.stringify(report.http5xx)}`);
    report.verdict = 'PASS';

    await ownerCtx.close();
    await mgr2Ctx.close();
  } catch (err) {
    report.verdict = 'FAIL';
    report.error = String(err?.stack || err);
    report.debug = {
      ownerUrl: ownerPage ? ownerPage.url() : null,
      ownerText: ownerPage ? await ownerPage.evaluate(() => (document.body?.innerText || '').slice(0, 400)).catch(() => null) : null,
      mgr2Url: mgr2Page ? mgr2Page.url() : null,
    };
    console.error('[row2:debug]', JSON.stringify(report.debug));
    report.harnessStderr = stderrChunks.join('').slice(-6000);
    throw err;
  } finally {
    await fs.writeFile(REPORT_PATH, JSON.stringify(report, null, 2), 'utf-8');
    console.log(`[row2:${BROWSER_NAME}] verdict=${report.verdict} report=${REPORT_PATH}`);
    if (browser) await browser.close().catch(() => {});
    child.kill('SIGTERM');
    await sleep(500);
    if (!child.killed) child.kill('SIGKILL');
    await fs.rm(tmpDir, { recursive: true, force: true }).catch(() => {});
  }
}

run().catch((err) => {
  console.error(err);
  process.exit(1);
});
