import en from '../../src/i18n/en.json' with { type: 'json' };
import { expect, stubVoiceWorklet, type Page, type Request, type Response } from '../support/browserTest';
import {
  approveSyntheticIdpLogin,
  assertZeroLoopbackViolations,
  expectedAgentReply,
  installBrowserLoopbackGuard,
  loopbackHttpsGet,
  ManagedHarness,
  sha256Prefix8,
  writeEvidenceArtifact,
  type EvidenceRecord,
} from './harnessClient';
import {
  classifyOriginClass,
  classifyPageErrorCategory,
  classifyReferencedRoute,
  classifyRequestFailure,
  evaluatePostLogoutBrowserWsOutcome,
  LogoutSubresourceDiagnostics,
  sanitizeNetError,
  sanitizeRouteTemplate,
  type DiagOriginClass,
  type DiagPhase,
  type PageErrorCategory,
  type PostLogoutBrowserWsOutcome,
  type ReferencedRouteTemplate,
  type RequestFailureCategory,
  type SanitizedRouteTemplate,
} from './logoutDiagnostics';
import { runAllLogoutDiagnosticsChecks } from './logoutDiagnosticsChecks';

const chatComposerRoot = (page: Page) => page.locator('main [data-composer-root]');
const chatComposerEditor = (page: Page) => chatComposerRoot(page).locator('[contenteditable="true"]');
const sendButton = (page: Page) => chatComposerRoot(page).getByRole('button', { name: en.chat.compose.send, exact: true });
const assistantRows = (page: Page) => page.locator('[data-message-id]:not([data-transcript-side="end"])');
const userRows = (page: Page) => page.locator('[data-message-id][data-transcript-side="end"]');

type AssertionOutcome = 'passed' | 'passed_document_replaced' | 'failed' | 'unreached';

type Probe3TextMatch = {
  text_len: number;
  probe3_len: number;
  matches_probe3_exact: boolean;
  is_probe3_prefix: boolean;
  is_probe3_suffix: boolean;
  contains_probe3_marker: boolean;
  contains_probe3_ts: boolean;
  contains_controlled_error: boolean;
};

function classifyProbe3Text(raw: string, probe3: string, probe3Ts: string): Probe3TextMatch {
  const trimmed = raw.trim();
  return {
    text_len: raw.length,
    probe3_len: probe3.length,
    matches_probe3_exact: raw.includes(probe3),
    is_probe3_prefix: trimmed.length > 0 && probe3.startsWith(trimmed),
    is_probe3_suffix: trimmed.length > 0 && probe3.endsWith(trimmed),
    contains_probe3_marker: raw.includes('SMOKE_PROBE_3_NEG_'),
    contains_probe3_ts: probe3Ts.length > 0 && raw.includes(probe3Ts),
    contains_controlled_error: raw.includes('SMOKE_CONTROLLED_AGENT_ERROR'),
  };
}

type Turn2SessionGetOutcome = {
  count: number;
  httpStatus: 200;
  finishedBeforeReload: true;
};

function createTurn2SessionGetObserver(options: {
  page: Page;
  origin: string;
  sessionId: string;
  getDocSeq: () => number;
}) {
  const { page, origin, sessionId, getDocSeq } = options;
  const expectedDocSeq = getDocSeq();
  const encodedSessionId = encodeURIComponent(decodeURIComponent(sessionId));
  const targetSessionPath = `/api/sessions/${encodedSessionId}`;
  const targetSessionMessagesPath = `${targetSessionPath}/messages`;

  type TrackedTurn2SessionGet = {
    startedDocSeq: number;
    status: number | null;
    fromServiceWorker: boolean;
    responseReceived: boolean;
    requestFinished: boolean;
    responseFinishedChecked: boolean;
    responseFinishedError: string | null;
    failed: boolean;
    failureCategory: RequestFailureCategory | null;
  };

  let turn2PostObserved = false;
  let unexpectedDocChange = false;
  const trackedList: TrackedTurn2SessionGet[] = [];
  const trackedByRequest = new WeakMap<Request, TrackedTurn2SessionGet>();
  let onStateChange: (() => void) | null = null;

  const notify = () => {
    onStateChange?.();
  };

  const parseSameOriginMainFrameUrl = (req: Request): URL | null => {
    try {
      if (req.frame() !== page.mainFrame()) return null;
    } catch {
      return null;
    }
    let parsed: URL;
    try {
      parsed = new URL(req.url());
    } catch {
      return null;
    }
    if (parsed.origin !== origin || parsed.search !== '') return null;
    return parsed;
  };

  const handleDomContentLoaded = () => {
    unexpectedDocChange = true;
    notify();
  };

  const handleRequest = (req: Request) => {
    if (unexpectedDocChange || getDocSeq() !== expectedDocSeq) return;
    const parsed = parseSameOriginMainFrameUrl(req);
    if (!parsed) return;
    if (req.method() === 'POST' && parsed.pathname === targetSessionMessagesPath) {
      turn2PostObserved = true;
      notify();
      return;
    }
    if (!turn2PostObserved) return;
    if (req.method() !== 'GET' || parsed.pathname !== targetSessionPath) return;

    const entry: TrackedTurn2SessionGet = {
      startedDocSeq: getDocSeq(),
      status: null,
      fromServiceWorker: false,
      responseReceived: false,
      requestFinished: false,
      responseFinishedChecked: false,
      responseFinishedError: null,
      failed: false,
      failureCategory: null,
    };
    trackedList.push(entry);
    trackedByRequest.set(req, entry);
    notify();
  };

  const handleResponse = (resp: Response) => {
    const entry = trackedByRequest.get(resp.request());
    if (!entry) return;
    entry.responseReceived = true;
    entry.status = resp.status();
    entry.fromServiceWorker = resp.fromServiceWorker();
    void resp.finished().then(
      (finishErr) => {
        entry.responseFinishedChecked = true;
        if (finishErr) {
          entry.responseFinishedError = finishErr.message || 'response_finished_error';
        }
        notify();
      },
      (err) => {
        entry.responseFinishedChecked = true;
        const msg = err instanceof Error ? err.message : String(err);
        entry.responseFinishedError = msg || 'response_finished_error';
        notify();
      },
    );
    notify();
  };

  const handleRequestFinished = (req: Request) => {
    const entry = trackedByRequest.get(req);
    if (!entry) return;
    entry.requestFinished = true;
    notify();
  };

  const handleRequestFailed = (req: Request) => {
    const entry = trackedByRequest.get(req);
    if (!entry) return;
    entry.failed = true;
    entry.failureCategory = classifyRequestFailure(req.failure()?.errorText);
    notify();
  };

  page.on('domcontentloaded', handleDomContentLoaded);
  page.on('request', handleRequest);
  page.on('response', handleResponse);
  page.on('requestfinished', handleRequestFinished);
  page.on('requestfailed', handleRequestFailed);

  const dispose = () => {
    onStateChange = null;
    page.off('domcontentloaded', handleDomContentLoaded);
    page.off('request', handleRequest);
    page.off('response', handleResponse);
    page.off('requestfinished', handleRequestFinished);
    page.off('requestfailed', handleRequestFailed);
  };

  const evaluateBarrier = ():
    | { done: true; result: Turn2SessionGetOutcome }
    | { done: false; error?: Error } => {
    if (unexpectedDocChange || getDocSeq() !== expectedDocSeq) {
      return {
        done: false,
        error: new Error(
          `Old document changed before Turn 2 target session GET finished `
            + `(expected doc_seq=${expectedDocSeq}, actual=${getDocSeq()})`,
        ),
      };
    }
    for (const entry of trackedList) {
      if (entry.failed) {
        return {
          done: false,
          error: new Error(
            `Turn 2 target session GET failed before reload (failure_category=${entry.failureCategory ?? 'unknown'})`,
          ),
        };
      }
      if (entry.responseReceived && entry.fromServiceWorker) {
        return {
          done: false,
          error: new Error('Turn 2 target session GET was answered by a service worker instead of origin'),
        };
      }
      if (entry.responseReceived && entry.status !== 200) {
        return {
          done: false,
          error: new Error(`Turn 2 target session GET returned HTTP ${entry.status} instead of 200`),
        };
      }
      if (entry.responseFinishedError !== null) {
        return {
          done: false,
          error: new Error(
            `Turn 2 target session GET response body did not finish cleanly before reload `
              + `(${classifyRequestFailure(entry.responseFinishedError)})`,
          ),
        };
      }
    }
    if (!turn2PostObserved || trackedList.length === 0) {
      return { done: false };
    }
    const allFinished = trackedList.every(
      (entry) =>
        entry.startedDocSeq === expectedDocSeq
        && entry.responseReceived
        && entry.status === 200
        && !entry.fromServiceWorker
        && entry.requestFinished
        && entry.responseFinishedChecked
        && entry.responseFinishedError === null
        && !entry.failed,
    );
    if (!allFinished) {
      return { done: false };
    }
    return {
      done: true,
      result: {
        count: trackedList.length,
        httpStatus: 200,
        finishedBeforeReload: true,
      },
    };
  };

  const waitUntilFinished = (timeoutMs: number): Promise<Turn2SessionGetOutcome> =>
    new Promise<Turn2SessionGetOutcome>((resolve, reject) => {
      let settled = false;
      const finish = (cb: () => void) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        onStateChange = null;
        cb();
      };
      const check = () => {
        const verdict = evaluateBarrier();
        if (verdict.done) {
          finish(() => resolve(verdict.result));
          return;
        }
        if (verdict.error) {
          finish(() => reject(verdict.error));
        }
      };
      const timer = setTimeout(() => {
        finish(() => {
          reject(
            new Error(
              `Timed out after ${timeoutMs}ms waiting for Turn 2 same-origin GET /api/sessions/:id `
                + `(post_observed=${turn2PostObserved}, matching_gets=${trackedList.length}, `
                + `finished_gets=${trackedList.filter((e) => e.requestFinished && e.responseFinishedChecked).length})`,
            ),
          );
        });
      }, timeoutMs);
      onStateChange = check;
      check();
    });

  return { waitUntilFinished, dispose };
}

type PostReloadBootstrapOutcome = {
  openChatInitialCount: number;
  mainBotPrefetchCount: number;
  totalBootstrapCount: number;
  httpStatus: 200;
  finishedBeforeLogout: true;
};

/**
 * Observes the finite post-reload `/api/sessions/:id/bootstrap` business reads on the
 * reloaded `/chat/:id` document so logout does not race an already-scheduled pre-logout
 * bootstrap (specifically `ChatPage`'s initial open-chat bootstrap and `useChatPrefetch`'s
 * once-per-document pinned main-Bot `X-Avibe-Prefetch: 1` bootstrap, which WebKit schedules
 * via `whenIdle`'s 1500ms fallback timer).
 *
 * Does not touch or close `/api/events`, does not wait for `networkidle`, and uses no sleep.
 */
function createPostReloadBootstrapObserver(options: {
  page: Page;
  origin: string;
  openSessionId: string;
  mainBotSessionId: string;
  getDocSeq: () => number;
}) {
  const { page, origin, openSessionId, mainBotSessionId, getDocSeq } = options;
  const expectedPostReloadDocSeq = getDocSeq() + 1;
  const openChatBootstrapPath = `/api/sessions/${encodeURIComponent(decodeURIComponent(openSessionId))}/bootstrap`;
  const mainBotBootstrapPath = `/api/sessions/${encodeURIComponent(decodeURIComponent(mainBotSessionId))}/bootstrap`;
  const expectedReloadPathname = `/chat/${encodeURIComponent(decodeURIComponent(openSessionId))}`;

  type TrackedBootstrap = {
    kind: 'open_chat_initial' | 'main_bot_prefetch' | 'other_bootstrap';
    status: number | null;
    fromServiceWorker: boolean;
    responseReceived: boolean;
    requestFinished: boolean;
    responseFinishedChecked: boolean;
    responseFinishedError: string | null;
    failed: boolean;
    failureCategory: RequestFailureCategory | null;
  };

  let reloadNavStarted = false;
  let reloadCommitted = false;
  let reloadDomLoaded = false;
  let unexpectedDocChange = false;
  const trackedList: TrackedBootstrap[] = [];
  const trackedByRequest = new WeakMap<Request, TrackedBootstrap>();
  let onStateChange: (() => void) | null = null;

  const notify = () => {
    onStateChange?.();
  };

  const parseSameOriginMainFrameUrl = (req: Request): URL | null => {
    try {
      if (req.frame() !== page.mainFrame()) return null;
    } catch {
      return null;
    }
    let parsed: URL;
    try {
      parsed = new URL(req.url());
    } catch {
      return null;
    }
    if (parsed.origin !== origin) return null;
    return parsed;
  };

  const handleFrameNavigated = (frame: ReturnType<Page['mainFrame']>) => {
    if (frame !== page.mainFrame() || !reloadNavStarted || reloadCommitted) return;
    let parsed: URL;
    try {
      parsed = new URL(frame.url());
    } catch {
      return;
    }
    if (parsed.origin === origin && parsed.pathname === expectedReloadPathname) {
      reloadCommitted = true;
      notify();
    }
  };

  const handleDomContentLoaded = () => {
    if (!reloadDomLoaded) {
      reloadDomLoaded = true;
      if (getDocSeq() !== expectedPostReloadDocSeq) {
        unexpectedDocChange = true;
      }
      notify();
      return;
    }
    unexpectedDocChange = true;
    notify();
  };

  const handleRequest = (req: Request) => {
    if (unexpectedDocChange) return;
    let isMainFrame: boolean;
    try {
      isMainFrame = req.frame() === page.mainFrame();
    } catch {
      return;
    }
    if (!isMainFrame) return;
    if (req.isNavigationRequest()) {
      const parsedNav = parseSameOriginMainFrameUrl(req);
      if (!reloadNavStarted && parsedNav && parsedNav.pathname === expectedReloadPathname) {
        reloadNavStarted = true;
        notify();
      } else if (reloadCommitted) {
        unexpectedDocChange = true;
        notify();
      }
      return;
    }
    if (!reloadCommitted) return;
    const parsed = parseSameOriginMainFrameUrl(req);
    if (!parsed) return;
    if (req.method() !== 'GET' || parsed.search !== '') return;
    if (!/^\/api\/sessions\/[^/]+\/bootstrap$/.test(parsed.pathname)) return;

    const isPrefetch = (req.headers()['x-avibe-prefetch'] ?? '').trim() === '1';
    const kind: TrackedBootstrap['kind'] =
      parsed.pathname === openChatBootstrapPath && !isPrefetch
        ? 'open_chat_initial'
        : parsed.pathname === mainBotBootstrapPath && isPrefetch
          ? 'main_bot_prefetch'
          : 'other_bootstrap';

    const entry: TrackedBootstrap = {
      kind,
      status: null,
      fromServiceWorker: false,
      responseReceived: false,
      requestFinished: false,
      responseFinishedChecked: false,
      responseFinishedError: null,
      failed: false,
      failureCategory: null,
    };
    trackedList.push(entry);
    trackedByRequest.set(req, entry);
    notify();
  };

  const handleResponse = (resp: Response) => {
    const entry = trackedByRequest.get(resp.request());
    if (!entry) return;
    entry.responseReceived = true;
    entry.status = resp.status();
    entry.fromServiceWorker = resp.fromServiceWorker();
    void resp.finished().then(
      (finishErr) => {
        entry.responseFinishedChecked = true;
        if (finishErr) {
          entry.responseFinishedError = finishErr.message || 'response_finished_error';
        }
        notify();
      },
      (err) => {
        entry.responseFinishedChecked = true;
        const msg = err instanceof Error ? err.message : String(err);
        entry.responseFinishedError = msg || 'response_finished_error';
        notify();
      },
    );
    notify();
  };

  const handleRequestFinished = (req: Request) => {
    const entry = trackedByRequest.get(req);
    if (!entry) return;
    entry.requestFinished = true;
    notify();
  };

  const handleRequestFailed = (req: Request) => {
    const entry = trackedByRequest.get(req);
    if (!entry) return;
    entry.failed = true;
    entry.failureCategory = classifyRequestFailure(req.failure()?.errorText);
    notify();
  };

  page.on('framenavigated', handleFrameNavigated);
  page.on('domcontentloaded', handleDomContentLoaded);
  page.on('request', handleRequest);
  page.on('response', handleResponse);
  page.on('requestfinished', handleRequestFinished);
  page.on('requestfailed', handleRequestFailed);

  const dispose = () => {
    onStateChange = null;
    page.off('framenavigated', handleFrameNavigated);
    page.off('domcontentloaded', handleDomContentLoaded);
    page.off('request', handleRequest);
    page.off('response', handleResponse);
    page.off('requestfinished', handleRequestFinished);
    page.off('requestfailed', handleRequestFailed);
  };

  const evaluateBarrier = ():
    | { done: true; result: PostReloadBootstrapOutcome }
    | { done: false; error?: Error } => {
    if (unexpectedDocChange || (reloadDomLoaded && getDocSeq() !== expectedPostReloadDocSeq)) {
      return {
        done: false,
        error: new Error(
          `Post-reload document changed before pre-logout bootstraps finished `
            + `(expected doc_seq=${expectedPostReloadDocSeq}, actual=${getDocSeq()})`,
        ),
      };
    }
    for (const entry of trackedList) {
      if (entry.failed) {
        return {
          done: false,
          error: new Error(
            `Post-reload ${entry.kind} bootstrap failed before logout `
              + `(failure_category=${entry.failureCategory ?? 'unknown'})`,
          ),
        };
      }
      if (entry.responseReceived && entry.fromServiceWorker) {
        return {
          done: false,
          error: new Error(`Post-reload ${entry.kind} bootstrap was answered by a service worker instead of origin`),
        };
      }
      if (entry.responseReceived && entry.status !== 200) {
        return {
          done: false,
          error: new Error(`Post-reload ${entry.kind} bootstrap returned HTTP ${entry.status} instead of 200`),
        };
      }
      if (entry.responseFinishedError !== null) {
        return {
          done: false,
          error: new Error(
            `Post-reload ${entry.kind} bootstrap response body did not finish cleanly before logout `
              + `(${classifyRequestFailure(entry.responseFinishedError)})`,
          ),
        };
      }
    }
    if (!reloadCommitted || !reloadDomLoaded) {
      return { done: false };
    }
    const openChatInitialCount = trackedList.filter((e) => e.kind === 'open_chat_initial').length;
    const mainBotPrefetchCount = trackedList.filter((e) => e.kind === 'main_bot_prefetch').length;
    if (openChatInitialCount === 0 || mainBotPrefetchCount === 0) {
      return { done: false };
    }
    const allFinished = trackedList.every(
      (entry) =>
        entry.responseReceived
        && entry.status === 200
        && !entry.fromServiceWorker
        && entry.requestFinished
        && entry.responseFinishedChecked
        && entry.responseFinishedError === null
        && !entry.failed,
    );
    if (!allFinished) {
      return { done: false };
    }
    return {
      done: true,
      result: {
        openChatInitialCount,
        mainBotPrefetchCount,
        totalBootstrapCount: trackedList.length,
        httpStatus: 200,
        finishedBeforeLogout: true,
      },
    };
  };

  const waitUntilFinished = (timeoutMs: number): Promise<PostReloadBootstrapOutcome> =>
    new Promise<PostReloadBootstrapOutcome>((resolve, reject) => {
      let settled = false;
      const finish = (cb: () => void) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        onStateChange = null;
        cb();
      };
      const check = () => {
        const verdict = evaluateBarrier();
        if (verdict.done) {
          finish(() => resolve(verdict.result));
          return;
        }
        if (verdict.error) {
          finish(() => reject(verdict.error));
        }
      };
      const timer = setTimeout(() => {
        finish(() => {
          reject(
            new Error(
              `Timed out after ${timeoutMs}ms waiting for post-reload same-origin GET /api/sessions/:id/bootstrap `
                + `(reload_committed=${reloadCommitted}, reload_dom_loaded=${reloadDomLoaded}, `
                + `open_chat_initial=${trackedList.filter((e) => e.kind === 'open_chat_initial').length}, `
                + `main_bot_prefetch=${trackedList.filter((e) => e.kind === 'main_bot_prefetch').length}, `
                + `total=${trackedList.length}, `
                + `finished=${trackedList.filter((e) => e.requestFinished && e.responseFinishedChecked).length})`,
            ),
          );
        });
      }, timeoutMs);
      onStateChange = check;
      check();
    });

  return { waitUntilFinished, dispose };
}

async function readOAuthErrorPage(page: Page): Promise<{
  code: string;
  diagnostics: Record<string, string>;
}> {
  const codeLocator = page.locator('.oauth-error-code');
  await expect(codeLocator).toBeVisible({ timeout: 15_000 });
  const code = (await codeLocator.textContent() ?? '').trim();
  const diagPre = page.locator('.oauth-error-details pre');
  const rawDiag = (await diagPre.count()) > 0 ? ((await diagPre.textContent()) ?? '') : '';
  const diagnostics: Record<string, string> = {};
  for (const line of rawDiag.split(/\r?\n/)) {
    const idx = line.indexOf(':');
    if (idx === -1) continue;
    const key = line.slice(0, idx).trim();
    const val = line.slice(idx + 1).trim();
    if (key === 'error' || key === 'reason' || key === 'handshake_cookie_present') {
      diagnostics[key] = val;
    }
  }
  return { code, diagnostics };
}

async function readLiveMainDocKey(page: Page): Promise<string | null> {
  try {
    const val = await page.evaluate(() => {
      const key = (window as unknown as { __avibeDiagDocKey?: unknown }).__avibeDiagDocKey;
      return typeof key === 'string' ? key : null;
    });
    return typeof val === 'string' && val.length > 0 ? val : null;
  } catch {
    return null;
  }
}

const harness = new ManagedHarness();
const { test } = harness;

test('BSMOKE-DIAG-CONTRACT: offline logout subresource diagnostics contract (no browser)', () => {
  runAllLogoutDiagnosticsChecks();
});

test.describe.serial('real hosted main-flow smoke (Chromium & WebKit)', () => {
  const evidence: EvidenceRecord[] = [];
  let origin = '';
  let tlsPort = 0;

  test.beforeAll(async () => {
    const info = await harness.start({ hostA: 'localhost' });
    origin = info.instances.a.origin;
    tlsPort = info.instances.a.port;
    await harness.setIdpMode('normal', true);
    await harness.setAgentMode('a', 'reply');
  });

  test.afterAll(async ({ browserName }, testInfo) => {
    try {
      const egress = await harness.egressAudit();
      await writeEvidenceArtifact(`evidence-main-flow-${testInfo.project.name}.json`, {
        suite: 'main-flow-smoke',
        browser: browserName,
        engine: testInfo.project.name,
        host: 'localhost',
        backend_non_loopback_attempts: egress.count,
        backend_non_loopback_detail: egress.attempts,
        cases: evidence,
      });
    } finally {
      await harness.stop();
    }
  });

  test('BSMOKE-001 & BSMOKE-001-NEG: unauthenticated AuthGuard interception and API 401', async ({ browser }, testInfo) => {
    const engine = testInfo.project.name;
    const context = await browser.newContext({ ignoreHTTPSErrors: true, locale: 'en-US' });
    await stubVoiceWorklet(context);
    const browserViolations = await installBrowserLoopbackGuard(context);
    const page = await context.newPage();
    try {
      // Unauthenticated visit to / must be intercepted by AuthGuard and redirected to IdP.
      await page.goto(`${origin}/`);
      await expect(page.locator('#approve-login')).toBeVisible({ timeout: 20_000 });
      await expect(page.locator('[data-composer-root]')).toHaveCount(0);

      // Unauthenticated deep link to /chat/:id must also be intercepted.
      await page.goto(`${origin}/chat/ses_unauthenticated_probe`);
      await expect(page.locator('#approve-login')).toBeVisible({ timeout: 20_000 });
      await expect(page.locator('[data-composer-root]')).toHaveCount(0);

      // Unauthenticated API read must return exact HTTP 401.
      const apiResp = await context.request.get(`${origin}/api/sessions`, { failOnStatusCode: false });
      expect(apiResp.status()).toBe(401);

      const cookies = await context.cookies(origin);
      const hasSessionCookie = cookies.some((c) => c.name === '__Host-vibe_remote_session');
      expect(hasSessionCookie).toBe(false);

      const egress = await assertZeroLoopbackViolations(harness, browserViolations);
      evidence.push({
        id: 'BSMOKE-001-NEG',
        kind: 'negative',
        engine,
        status: 'passed',
        observed: {
          root_intercepted_to_idp: true,
          deep_link_intercepted_to_idp: true,
          unauthenticated_api_sessions_status: apiResp.status(),
          session_cookie_present: hasSessionCookie,
          ...egress,
        },
      });
    } finally {
      await context.close();
    }
  });

  test('BSMOKE-WS-GUARD-NEG: browser WebSocket loopback allowlist rejects and counts non-loopback wss without egress', async ({ browser }, testInfo) => {
    const engine = testInfo.project.name;
    // Unlike the other cases this one has no Node-side context.request calls.
    // Require Chromium to accept the proxy key without per-page error recovery.
    const context = await browser.newContext({ ignoreHTTPSErrors: engine !== 'chromium', locale: 'en-US' });
    await stubVoiceWorklet(context);
    const browserViolations = await installBrowserLoopbackGuard(context);
    const page = await context.newPage();
    try {
      // Load a real document on the loopback origin, then attempt a non-loopback WebSocket.
      await page.goto(`${origin}/auth/callback?code=fake&state=ws-guard-probe`);
      const wsOutcome = await page.evaluate(() => new Promise<{ opened: boolean; closed: boolean; readyState: number }>((resolve) => {
        let opened = false;
        const ws = new WebSocket('wss://blocked-egress.invalid/ws-probe');
        const finish = (closed: boolean) => resolve({ opened, closed, readyState: ws.readyState });
        ws.addEventListener('open', () => {
          opened = true;
          ws.close();
          finish(false);
        });
        ws.addEventListener('close', () => finish(true));
        ws.addEventListener('error', () => {
          if (ws.readyState === WebSocket.CLOSED) finish(true);
        });
        setTimeout(() => finish(ws.readyState === WebSocket.CLOSED), 5_000);
      }));

      expect(wsOutcome.opened).toBe(false);
      expect(wsOutcome.closed).toBe(true);
      expect(browserViolations).toContainEqual({
        method: 'WEBSOCKET',
        host: 'blocked-egress.invalid',
        path: '/ws-probe',
      });
      const backendAudit = await harness.egressAudit();
      expect(backendAudit.count).toBe(0);

      evidence.push({
        id: 'BSMOKE-WS-GUARD-NEG',
        kind: 'negative',
        engine,
        status: 'passed',
        observed: {
          non_loopback_ws_opened: wsOutcome.opened,
          non_loopback_ws_closed: wsOutcome.closed,
          blocked_ws_violations_recorded: browserViolations.filter((v) => v.method === 'WEBSOCKET').length,
          backend_non_loopback_attempts: backendAudit.count,
        },
      });
    } finally {
      await context.close();
    }
  });

  test('BSMOKE-002-NEG: OAuth tampered state, wrong nonce, wrong instance, and token rejection', async ({ browser }, testInfo) => {
    const engine = testInfo.project.name;
    const context = await browser.newContext({ ignoreHTTPSErrors: true, locale: 'en-US' });
    await stubVoiceWorklet(context);
    const browserViolations = await installBrowserLoopbackGuard(context);
    const page = await context.newPage();
    const observedSubcases: Record<string, unknown> = {};

    try {
      // (a) Isolated tampered OAuth state with a real handshake cookie AND a real, valid,
      // unused authorization code from the IdP. Proves the product itself rejects the
      // mismatched state (`invalid_oauth_state`) BEFORE calling `/oauth/token` (0 token
      // exchanges), distinct from an IdP rejection (`oauth_exchange_failed`), with no session.
      const beforeTamperStats = await harness.idpStats();
      await page.goto(`${origin}/auth/login?next=%2F`);
      const approveForTamper = page.locator('#approve-login');
      await expect(approveForTamper).toBeVisible({ timeout: 20_000 });
      const approveHref = await approveForTamper.getAttribute('href');
      expect(approveHref).toBeTruthy();
      const tamperedCallbackUrl = new URL(approveHref!);
      expect(tamperedCallbackUrl.pathname).toBe('/auth/callback');
      expect(tamperedCallbackUrl.searchParams.get('code')).toBeTruthy();
      expect(tamperedCallbackUrl.searchParams.get('state')).toBeTruthy();
      // Keep the real exchangeable authorization code; tamper ONLY with `state`.
      tamperedCallbackUrl.searchParams.set('state', 'tampered-invalid-state');

      const tamperResp = await page.goto(tamperedCallbackUrl.toString());
      const tamperStatus = tamperResp?.status() ?? 0;
      expect(tamperStatus).toBe(400);
      const tamperErr = await readOAuthErrorPage(page);
      expect(tamperErr.code).toBe('invalid_oauth_state');
      expect(tamperErr.diagnostics.error).toBe('invalid_oauth_state');
      expect(tamperErr.diagnostics.handshake_cookie_present).toBe('true');

      const afterTamperStats = await harness.idpStats();
      const tamperAuthorizeDelta = afterTamperStats.authorize_count - beforeTamperStats.authorize_count;
      const tamperTokenExchangeDelta = afterTamperStats.token_exchange_count - beforeTamperStats.token_exchange_count;
      const tamperTokenSucceededDelta =
        afterTamperStats.token_exchange_succeeded_count - beforeTamperStats.token_exchange_succeeded_count;
      expect(tamperAuthorizeDelta).toBe(1);
      expect(tamperTokenExchangeDelta).toBe(0);
      expect(tamperTokenSucceededDelta).toBe(0);

      const tamperCookies = await context.cookies(origin);
      const tamperHasSessionCookie = tamperCookies.some((c) => c.name === '__Host-vibe_remote_session');
      expect(tamperHasSessionCookie).toBe(false);
      const afterTamperSession = await context.request.get(`${origin}/api/session`);
      expect(afterTamperSession.status()).toBe(200);
      const afterTamperSessionJson = await afterTamperSession.json() as { authenticated: boolean };
      expect(afterTamperSessionJson.authenticated).toBe(false);
      const afterTamperApi = await context.request.get(`${origin}/api/sessions`, { failOnStatusCode: false });
      expect(afterTamperApi.status()).toBe(401);
      observedSubcases.tampered_state = {
        callback_status: tamperStatus,
        rejection_error_code: tamperErr.code,
        handshake_cookie_present: tamperErr.diagnostics.handshake_cookie_present === 'true',
        token_exchange_calls_delta: tamperTokenExchangeDelta,
        token_exchange_succeeded_delta: tamperTokenSucceededDelta,
        session_cookie_present: tamperHasSessionCookie,
        api_session_authenticated: afterTamperSessionJson.authenticated,
        api_sessions_status: afterTamperApi.status(),
      };

      // (b) Wrong nonce, wrong vibe_instance_id, and IdP token endpoint rejection.
      // Each reaches `/oauth/token` (delta === 1) and yields its distinct product error code.
      const expectedNegErrorByMode: Record<'wrong_nonce' | 'wrong_instance' | 'reject_token', string> = {
        wrong_nonce: 'invalid_oauth_nonce',
        wrong_instance: 'remote_pairing_mismatch',
        reject_token: 'oauth_exchange_failed',
      };
      for (const negMode of ['wrong_nonce', 'wrong_instance', 'reject_token'] as const) {
        const beforeNegStats = await harness.idpStats();
        await harness.setIdpMode(negMode, true);
        await page.goto(`${origin}/auth/login?next=%2F`);
        await expect(page.locator('#approve-login')).toBeVisible({ timeout: 20_000 });
        const [cbResp] = await Promise.all([
          page.waitForResponse((resp) => new URL(resp.url()).pathname === '/auth/callback', { timeout: 20_000 }),
          page.locator('#approve-login').click(),
        ]);
        const cbStatus = cbResp.status();
        expect(cbStatus).toBe(400);
        const negErr = await readOAuthErrorPage(page);
        expect(negErr.code).toBe(expectedNegErrorByMode[negMode]);
        expect(negErr.code).not.toBe('invalid_oauth_state');
        if (negMode === 'wrong_instance') {
          expect(negErr.diagnostics.reason).toBe('invalid_instance_id');
        }
        const afterNegStats = await harness.idpStats();
        const tokenDelta = afterNegStats.token_exchange_count - beforeNegStats.token_exchange_count;
        expect(tokenDelta).toBe(1);

        const cookies = await context.cookies(origin);
        const hasSessionCookie = cookies.some((c) => c.name === '__Host-vibe_remote_session');
        expect(hasSessionCookie).toBe(false);
        const sessResp = await context.request.get(`${origin}/api/session`);
        expect(sessResp.status()).toBe(200);
        const sessJson = await sessResp.json() as { authenticated: boolean };
        expect(sessJson.authenticated).toBe(false);
        const apiResp = await context.request.get(`${origin}/api/sessions`, { failOnStatusCode: false });
        expect(apiResp.status()).toBe(401);
        observedSubcases[negMode] = {
          callback_status: cbStatus,
          rejection_error_code: negErr.code,
          ...(negErr.diagnostics.reason ? { rejection_reason: negErr.diagnostics.reason } : {}),
          token_exchange_calls_delta: tokenDelta,
          session_cookie_present: hasSessionCookie,
          api_session_authenticated: sessJson.authenticated,
          api_sessions_status: apiResp.status(),
        };
      }

      await harness.setIdpMode('normal', true);
      const egress = await assertZeroLoopbackViolations(harness, browserViolations);
      evidence.push({
        id: 'BSMOKE-002-NEG',
        kind: 'negative',
        engine,
        status: 'passed',
        observed: { ...observedSubcases, ...egress },
      });
    } finally {
      await harness.setIdpMode('normal', true);
      await context.close();
    }
  });

  test('BSMOKE-002..005 & S3: real login, Turn 1 reply, background drop + recovery, Turn 2 distinct reply, echo-only negative, logout & revocation replay', async ({ browser }, testInfo) => {
    const engine = testInfo.project.name;
    const context = await browser.newContext({ ignoreHTTPSErrors: true, locale: 'en-US' });
    await stubVoiceWorklet(context);
    const browserViolations = await installBrowserLoopbackGuard(context);
    const page = await context.newPage();
    const diagStartMs = Date.now();
    const relMs = () => Date.now() - diagStartMs;
    let diagPhase: DiagPhase = 'login';
    let docSeq = 0;

    type SanitizedPageError = {
      phase: DiagPhase;
      doc_seq: number;
      rel_ms: number;
      page_route_template: SanitizedRouteTemplate;
      error_category: PageErrorCategory;
      referenced_route_template: ReferencedRouteTemplate;
      has_stack: boolean;
      correlated_session_get_req_id: number | 'unknown';
    };
    type SessionGetRecord = {
      req_id: number;
      method: 'GET';
      route_template: '/api/sessions/:id';
      started_phase: DiagPhase;
      started_doc_seq: number;
      started_rel_ms: number;
      outcome: 'pending' | 'http_response' | 'request_failed';
      settled_phase: DiagPhase | null;
      settled_doc_seq: number | null;
      settled_rel_ms: number | null;
      finished_phase: DiagPhase | null;
      finished_doc_seq: number | null;
      finished_rel_ms: number | null;
      http_status: number | null;
      failure_category: RequestFailureCategory | null;
    };
    type NavTimelineEntry = {
      kind: 'document_load' | 'frame_navigated';
      doc_seq: number;
      phase: DiagPhase;
      rel_ms: number;
      route_template: SanitizedRouteTemplate;
    };

    const pageErrors: SanitizedPageError[] = [];
    const failedMainDocNavigations: {
      phase: DiagPhase;
      rel_ms: number;
      route_template: SanitizedRouteTemplate;
      origin_class: DiagOriginClass;
      net_error: string;
    }[] = [];
    const sessionGetTimeline: SessionGetRecord[] = [];
    const sessionGetByRequest = new WeakMap<Request, SessionGetRecord>();
    const navTimeline: NavTimelineEntry[] = [];
    const logoutDiag = new LogoutSubresourceDiagnostics({
      instanceOrigin: origin,
      idpOrigin: harness.info.idp_origin,
    });

    // Passively observe real main-document commits (before DOMContentLoaded, unaffected by
    // same-document history.pushState) and old-document pagehide without altering fetch/Promises.
    await page.exposeFunction(
      '__avibeDiagMainDocEvent',
      (payload: { kind?: unknown; docKey?: unknown; pathname?: unknown; origin?: unknown; persisted?: unknown }) => {
        const docKey = typeof payload?.docKey === 'string' ? payload.docKey : '';
        const pathname = typeof payload?.pathname === 'string' ? payload.pathname : '';
        const docOrigin = typeof payload?.origin === 'string' ? payload.origin : '';
        if (payload?.kind === 'main_document_commit' && docKey) {
          logoutDiag.recordMainDocumentCommit({ docKey, pathname, origin: docOrigin, phase: diagPhase });
        } else if (payload?.kind === 'pagehide') {
          logoutDiag.recordMainDocumentPagehide({
            docKey,
            pathname,
            origin: docOrigin,
            persisted: Boolean(payload.persisted),
            phase: diagPhase,
          });
        }
      },
    );
    await page.addInitScript(() => {
      if (window !== window.top) return;
      const docKey = `${Math.random().toString(36).slice(2)}_${performance.now()}`;
      try {
        Object.defineProperty(window, '__avibeDiagDocKey', {
          value: docKey,
          enumerable: false,
          configurable: false,
          writable: false,
        });
      } catch {
        // Ignore if non-configurable in an unusual environment.
      }
      const emit = (payload: { kind: 'main_document_commit' | 'pagehide'; persisted?: boolean }) => {
        try {
          const fn = (window as unknown as { __avibeDiagMainDocEvent?: (p: Record<string, unknown>) => unknown })
            .__avibeDiagMainDocEvent;
          if (typeof fn === 'function') {
            void fn({
              ...payload,
              docKey,
              pathname: window.location.pathname,
              origin: window.location.origin,
            });
          }
        } catch {
          // Diagnostic RPC only; never alter application control flow.
        }
      };
      emit({ kind: 'main_document_commit' });
      window.addEventListener('pagehide', (ev) => {
        emit({ kind: 'pagehide', persisted: Boolean(ev.persisted) });
      });
    });

    page.on('domcontentloaded', () => {
      docSeq += 1;
      navTimeline.push({
        kind: 'document_load',
        doc_seq: docSeq,
        phase: diagPhase,
        rel_ms: relMs(),
        route_template: sanitizeRouteTemplate(page.url()),
      });
    });
    page.on('framenavigated', (frame) => {
      if (frame !== page.mainFrame()) return;
      navTimeline.push({
        kind: 'frame_navigated',
        doc_seq: docSeq,
        phase: diagPhase,
        rel_ms: relMs(),
        route_template: sanitizeRouteTemplate(frame.url()),
      });
    });

    page.on('request', (req) => {
      let isMainFrame: boolean;
      try {
        isMainFrame = req.frame() === page.mainFrame();
      } catch {
        isMainFrame = false;
      }
      if (isMainFrame) {
        logoutDiag.recordRequestStart({
          requestKey: req,
          method: req.method(),
          rawUrl: req.url(),
          phase: diagPhase,
          isNavigationRequest: req.isNavigationRequest(),
          redirectedFromKey: req.redirectedFrom(),
        });
      }
      if (req.method() !== 'GET') return;
      let parsed: URL;
      try {
        parsed = new URL(req.url());
      } catch {
        return;
      }
      if (parsed.origin !== origin || !/^\/api\/sessions\/[^/]+$/.test(parsed.pathname)) return;
      const rec: SessionGetRecord = {
        req_id: sessionGetTimeline.length + 1,
        method: 'GET',
        route_template: '/api/sessions/:id',
        started_phase: diagPhase,
        started_doc_seq: docSeq,
        started_rel_ms: relMs(),
        outcome: 'pending',
        settled_phase: null,
        settled_doc_seq: null,
        settled_rel_ms: null,
        finished_phase: null,
        finished_doc_seq: null,
        finished_rel_ms: null,
        http_status: null,
        failure_category: null,
      };
      sessionGetTimeline.push(rec);
      sessionGetByRequest.set(req, rec);
    });
    page.on('response', (resp) => {
      logoutDiag.recordResponseHeaders({
        requestKey: resp.request(),
        status: resp.status(),
        rawUrl: resp.request().url(),
        rawLocationHeader: resp.headers()['location'],
      });
      const rec = sessionGetByRequest.get(resp.request());
      if (!rec) return;
      rec.outcome = 'http_response';
      rec.settled_phase = diagPhase;
      rec.settled_doc_seq = docSeq;
      rec.settled_rel_ms = relMs();
      rec.http_status = resp.status();
    });
    page.on('requestfinished', (req) => {
      logoutDiag.recordRequestFinished(req);
      const rec = sessionGetByRequest.get(req);
      if (!rec) return;
      rec.finished_phase = diagPhase;
      rec.finished_doc_seq = docSeq;
      rec.finished_rel_ms = relMs();
    });
    page.on('requestfailed', (req) => {
      logoutDiag.recordRequestFailed(req, req.failure()?.errorText);
      try {
        if (req.isNavigationRequest() && req.frame() === page.mainFrame()) {
          failedMainDocNavigations.push({
            phase: diagPhase,
            rel_ms: relMs(),
            route_template: sanitizeRouteTemplate(req.url()),
            origin_class: classifyOriginClass(req.url(), origin, harness.info.idp_origin),
            net_error: sanitizeNetError(req.failure()?.errorText),
          });
        }
      } catch {
        // Ignore detached frame queries.
      }
      const rec = sessionGetByRequest.get(req);
      if (!rec) return;
      rec.outcome = 'request_failed';
      rec.settled_phase = diagPhase;
      rec.settled_doc_seq = docSeq;
      rec.settled_rel_ms = relMs();
      rec.failure_category = classifyRequestFailure(req.failure()?.errorText);
    });

    page.on('pageerror', (err) => {
      logoutDiag.recordPageError({
        phase: diagPhase,
        rawPageUrl: page.url(),
        errorName: err.name,
        errorMessage: err.message,
        errorStack: err.stack,
      });
      const nowRel = relMs();
      const referencedRoute = classifyReferencedRoute(err.message);
      let correlatedReqId: number | 'unknown' = 'unknown';
      if (referencedRoute === '/api/sessions/:id') {
        const candidates = sessionGetTimeline.filter((rec) => {
          if (rec.outcome === 'http_response') return false;
          if (rec.outcome === 'request_failed') {
            return rec.settled_rel_ms !== null && Math.abs(nowRel - rec.settled_rel_ms) <= 250;
          }
          return rec.started_doc_seq === docSeq;
        });
        if (candidates.length === 1) {
          correlatedReqId = candidates[0].req_id;
        }
      }
      pageErrors.push({
        phase: diagPhase,
        doc_seq: docSeq,
        rel_ms: nowRel,
        page_route_template: sanitizeRouteTemplate(page.url()),
        error_category: classifyPageErrorCategory(err.name, err.message),
        referenced_route_template: referencedRoute,
        has_stack: Boolean(err.stack && err.stack.includes('    at ')),
        correlated_session_get_req_id: correlatedReqId,
      });
    });

    const assertionOutcomes: Record<string, AssertionOutcome> = {
      logout_http_ok: 'unreached',
      browser_current_doc_ws_closed: 'unreached',
      proxy_active_zero_and_closed: 'unreached',
      existing_open_tab_redirected_to_idp: 'unreached',
      cookie_cleared_in_browser: 'unreached',
      fresh_tab_root_intercepted: 'unreached',
      replay_cookie_session_unauthenticated: 'unreached',
      replay_cookie_sessions_401: 'unreached',
      replay_cookie_events_401: 'unreached',
      zero_loopback_egress: 'unreached',
      page_errors_empty: 'unreached',
    };
    let latestLogoutObserved: Record<string, unknown> | null = null;
    let probe3FailureDiag: Record<string, unknown> | null = null;
    let smoke005Pushed = false;
    let postReloadBootstrapObserver: ReturnType<typeof createPostReloadBootstrapObserver> | null = null;

    type TrackedEventSocket = {
      id: number;
      phase: 'before_s3_drop' | 'after_s3_drop' | 'after_reload' | 'after_logout';
      closed: boolean;
      closed_in_phase: string | null;
      received_login_required_frame: boolean;
    };
    let wsPhase: TrackedEventSocket['phase'] = 'before_s3_drop';
    const trackedEventSockets: TrackedEventSocket[] = [];
    page.on('websocket', (ws) => {
      try {
        if (new URL(ws.url()).pathname === '/api/events') {
          const entry: TrackedEventSocket = {
            id: trackedEventSockets.length + 1,
            phase: wsPhase,
            closed: ws.isClosed(),
            closed_in_phase: ws.isClosed() ? wsPhase : null,
            received_login_required_frame: false,
          };
          ws.on('framereceived', ({ payload }) => {
            const text = typeof payload === 'string' ? payload : payload.toString('utf8');
            if (text.includes('event: remote.authorization') && text.includes('remote_access_login_required')) {
              entry.received_login_required_frame = true;
            }
          });
          ws.on('close', () => {
            entry.closed = true;
            entry.closed_in_phase = wsPhase;
          });
          trackedEventSockets.push(entry);
        }
      } catch {
        // Ignore unparseable websocket URLs.
      }
    });

    const safeBuildLogoutDiag = () => {
      try {
        return logoutDiag.buildSnapshot();
      } catch {
        return 'unknown' as const;
      }
    };

    try {
      await harness.setIdpMode('normal', true);
      await harness.setAgentMode('a', 'reply');

      // BSMOKE-002 + open-redirect sanitization: next=//evil.example must stay on origin.
      await page.goto(`${origin}/auth/login?next=%2F%2Fevil.example`);
      await approveSyntheticIdpLogin(page, origin);
      expect(new URL(page.url()).origin).toBe(origin);
      expect(new URL(page.url()).pathname).toBe('/');
      logoutDiag.confirmActiveMainDocument(await readLiveMainDocKey(page));

      const cookiesAfterLogin = await context.cookies(origin);
      const sessionCookie = cookiesAfterLogin.find((c) => c.name === '__Host-vibe_remote_session');
      expect(sessionCookie).toBeDefined();
      expect(sessionCookie!.httpOnly).toBe(true);
      expect(sessionCookie!.secure).toBe(true);
      expect(sessionCookie!.path).toBe('/');
      // Keep raw value in memory for replay check only; never print or serialize it.
      const preLogoutCookieValue = sessionCookie!.value;

      const sessionStateResp = await context.request.get(`${origin}/api/session`);
      expect(sessionStateResp.status()).toBe(200);
      const sessionState = await sessionStateResp.json() as {
        remote: boolean; authenticated: boolean; authorization_state: string;
      };
      expect(sessionState.remote).toBe(true);
      expect(sessionState.authenticated).toBe(true);
      expect(sessionState.authorization_state).toBe('current');

      evidence.push({
        id: 'BSMOKE-002',
        kind: 'positive',
        engine,
        status: 'passed',
        observed: {
          open_redirect_sanitized_pathname: new URL(page.url()).pathname,
          session_cookie_http_only: sessionCookie!.httpOnly,
          session_cookie_secure: sessionCookie!.secure,
          authorization_state: sessionState.authorization_state,
        },
      });

      // BSMOKE-003-NEG: missing CSRF token on authenticated POST /api/sessions must return 403.
      const csrfNegResp = await context.request.post(`${origin}/api/sessions`, {
        headers: { Origin: origin, 'Content-Type': 'application/json' },
        data: { title: 'must-reject-missing-csrf' },
        failOnStatusCode: false,
      });
      expect(csrfNegResp.status()).toBe(403);
      evidence.push({
        id: 'BSMOKE-003-NEG',
        kind: 'negative',
        engine,
        status: 'passed',
        observed: { missing_csrf_post_sessions_status: csrfNegResp.status() },
      });

      // BSMOKE-003 & BSMOKE-004 (Turn 1): as an authenticated Owner on `/`, open a new
      // conversation in the seeded "Smoke Workspace" project via the real sidebar button
      // (WorkbenchSidebar -> onCreateSession -> /chat/:id), then send Turn 1 through the
      // real ChatPage composer and verify an independent agent reply (not user echo).
      diagPhase = 'turn_1';
      const probe1 = `SMOKE_PROBE_1_${engine}_${Date.now()}`;
      const reply1 = expectedAgentReply(1, probe1);
      expect(reply1).not.toBe(probe1);

      const sidebar = page.locator('aside');
      const projectLabel = sidebar.getByText('Smoke Workspace', { exact: true });
      await expect(projectLabel).toBeVisible({ timeout: 20_000 });
      await projectLabel.hover();
      const newTopicLabel = en.topics.new.inProject.replace('{{name}}', 'Smoke Workspace');
      const addSessionButton = sidebar.getByRole('button', { name: newTopicLabel, exact: true }).first();
      await expect(addSessionButton).toBeVisible({ timeout: 10_000 });
      await addSessionButton.click();
      const temporaryAgentOption = page.locator('[data-new-topic-with=""]').first();
      const pickerOrChat = await Promise.race([
        temporaryAgentOption.waitFor({ state: 'visible', timeout: 20_000 }).then(() => 'picker' as const),
        page.waitForURL((url) => url.origin === origin && /^\/chat\/[^/]+$/.test(url.pathname), { timeout: 20_000 }).then(() => 'direct' as const),
      ]);
      if (pickerOrChat === 'picker') {
        await temporaryAgentOption.click();
      }
      await page.waitForURL(
        (url) => url.origin === origin && /^\/chat\/(?!__new_)[^/]+$/.test(url.pathname),
        { timeout: 20_000 },
      );
      const sessionId = new URL(page.url()).pathname.replace('/chat/', '');
      expect(sessionId.length).toBeGreaterThan(0);

      await expect(chatComposerEditor(page)).toBeVisible({ timeout: 20_000 });
      await chatComposerEditor(page).click();
      await page.keyboard.type(probe1);
      await expect(sendButton(page)).toBeEnabled({ timeout: 10_000 });
      await sendButton(page).click();

      // Assert independent assistant reply row renders (distinct from user echo) and Turn 1 settles.
      await expect(userRows(page).filter({ hasText: probe1 })).toHaveCount(1, { timeout: 20_000 });
      await expect(assistantRows(page).filter({ hasText: reply1 })).toHaveCount(1, { timeout: 30_000 });
      await expect.poll(
        async () => {
          const tsResp = await context.request.get(`${origin}/api/sessions/${sessionId}/turn-state`);
          if (tsResp.status() !== 200) return false;
          const ts = await tsResp.json() as { in_flight?: boolean };
          return ts.in_flight === false;
        },
        { timeout: 15_000 },
      ).toBe(true);

      evidence.push({
        id: 'BSMOKE-003',
        kind: 'positive',
        engine,
        status: 'passed',
        observed: { opened_chat_route: true, turn_1_user_row_visible: true },
      });

      // S3: Verify live /api/events transport, simulate background disconnect, recover on foreground return.
      diagPhase = 's3_drop';
      await expect.poll(async () => (await harness.eventStreamStats('a')).active, { timeout: 15_000 }).toBeGreaterThanOrEqual(1);
      const statsBeforeDrop = await harness.eventStreamStats('a');

      await page.evaluate(() => {
        Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true });
        document.dispatchEvent(new Event('visibilitychange'));
      });
      wsPhase = 'after_s3_drop';
      const droppedStreams = await harness.dropEventStreams('a');
      expect(droppedStreams).toBeGreaterThanOrEqual(1);

      await page.evaluate(() => {
        Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
        document.dispatchEvent(new Event('visibilitychange'));
        window.dispatchEvent(new Event('focus'));
        window.dispatchEvent(new Event('online'));
      });
      await expect.poll(
        async () => {
          const stats = await harness.eventStreamStats('a');
          return stats.active >= 1 && stats.total_opened > statsBeforeDrop.total_opened;
        },
        { timeout: 20_000 },
      ).toBe(true);
      const statsAfterRecover = await harness.eventStreamStats('a');

      // S3 Turn 2: send second message after foreground recovery and verify DIFFERENT real reply #2.
      diagPhase = 'turn_2';
      const probe2 = `SMOKE_PROBE_2_${engine}_${Date.now()}`;
      const reply2 = expectedAgentReply(2, probe2);
      expect(reply2).not.toBe(reply1);
      expect(reply2).not.toBe(probe2);

      await expect(chatComposerEditor(page)).toBeVisible({ timeout: 15_000 });
      await chatComposerEditor(page).click();
      await page.keyboard.type(probe2);
      await expect(sendButton(page)).toBeEnabled({ timeout: 10_000 });

      // Observe on the same old document BEFORE triggering Turn 2 so we wait for
      // this turn's real same-origin GET /api/sessions/:id to return HTTP 200 and
      // finish reading in the browser before reloading (preventing WebKit from
      // aborting the in-flight refresh fetch during reload into an old-doc pageerror).
      const turn2SessionGetObserver = createTurn2SessionGetObserver({
        page,
        origin,
        sessionId,
        getDocSeq: () => docSeq,
      });
      let turn2SessionGetBarrier: Turn2SessionGetOutcome;
      try {
        await sendButton(page).click();

        await expect(userRows(page).filter({ hasText: probe2 })).toHaveCount(1, { timeout: 20_000 });
        await expect(assistantRows(page).filter({ hasText: reply2 })).toHaveCount(1, { timeout: 30_000 });

        turn2SessionGetBarrier = await turn2SessionGetObserver.waitUntilFinished(20_000);
      } finally {
        turn2SessionGetObserver.dispose();
      }

      // Reload persistence: both independent replies must survive reload from real SQLite.
      // Attach the post-reload bootstrap observer BEFORE reloading so we observe both
      // finite document bootstraps (`ChatPage` initial open-chat bootstrap and `useChatPrefetch`'s
      // once-per-document pinned main-Bot `X-Avibe-Prefetch: 1` bootstrap) and wait for them to
      // finish before logout, without touching `/api/events` or using `networkidle`/sleeps.
      const botsResp = await context.request.get(`${origin}/api/bots`);
      expect(botsResp.status()).toBe(200);
      const botsPayload = await botsResp.json() as {
        bots?: Array<{ builtin?: boolean; handle?: string; session_id?: string | null }>;
      };
      const mainBotSessionId =
        botsPayload.bots?.find((b) => b.builtin === true || b.handle === 'main')?.session_id ?? '';
      expect(mainBotSessionId.length).toBeGreaterThan(0);
      expect(mainBotSessionId).not.toBe(sessionId);

      const statsBeforeReload = await harness.eventStreamStats('a');
      postReloadBootstrapObserver = createPostReloadBootstrapObserver({
        page,
        origin,
        openSessionId: sessionId,
        mainBotSessionId,
        getDocSeq: () => docSeq,
      });
      diagPhase = 'reload';
      wsPhase = 'after_reload';
      await page.reload();
      await expect(assistantRows(page).filter({ hasText: reply1 })).toHaveCount(1, { timeout: 25_000 });
      await expect(assistantRows(page).filter({ hasText: reply2 })).toHaveCount(1, { timeout: 25_000 });
      logoutDiag.confirmActiveMainDocument(await readLiveMainDocKey(page));

      evidence.push({
        id: 'BSMOKE-004',
        kind: 'positive',
        engine,
        status: 'passed',
        observed: {
          turn_1_reply_distinct_from_echo: true,
          dropped_event_streams: droppedStreams,
          event_streams_reconnected: statsAfterRecover.total_opened > statsBeforeDrop.total_opened,
          turn_2_reply_distinct_from_turn_1: reply2 !== reply1,
          turn_2_session_get_count: turn2SessionGetBarrier.count,
          turn_2_session_get_http_status: turn2SessionGetBarrier.httpStatus,
          turn_2_session_get_finished_before_reload: turn2SessionGetBarrier.finishedBeforeReload,
          reload_persisted_both_replies: true,
        },
      });

      // BSMOKE-004-NEG (S4): controlled agent error renders user echo but zero independent agent reply.
      diagPhase = 'turn_3_neg';
      await harness.setAgentMode('a', 'error');
      const probe3Ts = String(Date.now());
      const probe3 = `SMOKE_PROBE_3_NEG_${engine}_${probe3Ts}`;
      const probe3Digest = sha256Prefix8(probe3);

      await chatComposerEditor(page).click();
      await page.keyboard.type(probe3);
      await expect(sendButton(page)).toBeEnabled({ timeout: 10_000 });
      const [probe3PostResp] = await Promise.all([
        page.waitForResponse(
          (resp) => new URL(resp.url()).pathname === `/api/sessions/${sessionId}/messages`
            && resp.request().method() === 'POST',
          { timeout: 20_000 },
        ),
        sendButton(page).click(),
      ]);
      const probe3PostStatus = probe3PostResp.status();
      expect([200, 201, 202]).toContain(probe3PostStatus);

      let probe3PostDiag: Record<string, unknown> = { status: probe3PostStatus };
      try {
        const reqBody = probe3PostResp.request().postDataJSON() as Record<string, unknown> | null;
        const respBody = await probe3PostResp.json().catch(() => null) as Record<string, unknown> | null;
        probe3PostDiag = {
          status: probe3PostStatus,
          req_text: typeof reqBody?.text === 'string'
            ? classifyProbe3Text(reqBody.text, probe3, probe3Ts)
            : null,
          resp_has_id: typeof respBody?.id === 'string' && respBody.id.length > 0,
          resp_type: typeof respBody?.type === 'string' ? respBody.type : null,
          resp_author: typeof respBody?.author === 'string' ? respBody.author : null,
          resp_state: typeof respBody?.state === 'string' ? respBody.state : null,
          resp_delivery_state: typeof respBody?.delivery_state === 'string' ? respBody.delivery_state : null,
          resp_queued: typeof respBody?.queued === 'boolean' ? respBody.queued : null,
          resp_projection: typeof respBody?.projection === 'string' ? respBody.projection : null,
          resp_text: typeof respBody?.text === 'string'
            ? classifyProbe3Text(respBody.text, probe3, probe3Ts)
            : null,
        };
      } catch {
        // Keep status-only summary if request/response body cannot be parsed.
      }

      try {
        await expect(userRows(page).filter({ hasText: probe3 })).toHaveCount(1, { timeout: 20_000 });
      } catch (err) {
        try {
          const [messagesResp, queueResp, turnStateResp] = await Promise.all([
            context.request.get(`${origin}/api/sessions/${sessionId}/messages`).catch(() => null),
            context.request.get(`${origin}/api/sessions/${sessionId}/queue`).catch(() => null),
            context.request.get(`${origin}/api/sessions/${sessionId}/turn-state`).catch(() => null),
          ]);
          const messagesPayload = messagesResp && messagesResp.status() === 200
            ? (await messagesResp.json().catch(() => null) as {
                messages?: Array<{
                  type?: unknown;
                  author?: unknown;
                  source?: unknown;
                  state?: unknown;
                  projection?: unknown;
                  text?: unknown;
                }>;
              } | null)
            : null;
          const queuePayload = queueResp && queueResp.status() === 200
            ? (await queueResp.json().catch(() => null) as {
                queued?: Array<{
                  type?: unknown;
                  author?: unknown;
                  state?: unknown;
                  text?: unknown;
                }>;
              } | null)
            : null;
          const turnStatePayload = turnStateResp && turnStateResp.status() === 200
            ? (await turnStateResp.json().catch(() => null) as {
                in_flight?: unknown;
                foreground?: unknown;
                pending_input_count?: unknown;
              } | null)
            : null;
          const domSnapshot = await page.evaluate(
            ({ target, ts }) => {
              const classify = (raw: string) => {
                const trimmed = raw.trim();
                return {
                  text_len: raw.length,
                  probe3_len: target.length,
                  matches_probe3_exact: raw.includes(target),
                  is_probe3_prefix: trimmed.length > 0 && target.startsWith(trimmed),
                  is_probe3_suffix: trimmed.length > 0 && target.endsWith(trimmed),
                  contains_probe3_marker: raw.includes('SMOKE_PROBE_3_NEG_'),
                  contains_probe3_ts: ts.length > 0 && raw.includes(ts),
                  contains_controlled_error: raw.includes('SMOKE_CONTROLLED_AGENT_ERROR'),
                };
              };
              const messageNodes = Array.from(document.querySelectorAll('[data-message-id]'));
              const queueNodes = Array.from(document.querySelectorAll('[data-queue-row]'));
              const unconfirmedNodes = Array.from(document.querySelectorAll('[data-unconfirmed-row]'));
              const statusNodes = Array.from(document.querySelectorAll('[role="status"]'));
              const editor = document.querySelector('main [data-composer-root] [contenteditable="true"]');
              return {
                all_message_rows: messageNodes.map((el) => ({
                  side: el.getAttribute('data-transcript-side'),
                  aria_busy: el.getAttribute('aria-busy'),
                  ...classify(el.textContent ?? ''),
                })),
                queue_rows: queueNodes.map((el) => classify(el.textContent ?? '')),
                unconfirmed_rows: unconfirmedNodes.map((el) => ({
                  state: el.getAttribute('data-unconfirmed-row'),
                  ...classify(el.textContent ?? ''),
                })),
                status_nodes: statusNodes.map((el) => classify(el.textContent ?? '')),
                user_row_count: document.querySelectorAll('[data-message-id][data-transcript-side="end"]').length,
                assistant_row_count: document.querySelectorAll('[data-message-id]:not([data-transcript-side="end"])').length,
                composer_editor_count: editor ? 1 : 0,
                composer_text: editor ? classify(editor.textContent ?? '') : null,
                alert_count: document.querySelectorAll('[role="alert"]').length,
              };
            },
            { target: probe3, ts: probe3Ts },
          ).catch(() => null);
          probe3FailureDiag = {
            rel_ms: relMs(),
            doc_seq: docSeq,
            page_route_template: sanitizeRouteTemplate(page.url()),
            post: probe3PostDiag,
            server_messages: {
              http_status: messagesResp?.status() ?? null,
              count: messagesPayload?.messages?.length ?? null,
              rows: (messagesPayload?.messages ?? []).map((row) => ({
                type: typeof row.type === 'string' ? row.type : null,
                author: typeof row.author === 'string' ? row.author : null,
                source: typeof row.source === 'string' ? row.source : null,
                state: typeof row.state === 'string' ? row.state : null,
                projection: typeof row.projection === 'string' ? row.projection : null,
                ...classifyProbe3Text(typeof row.text === 'string' ? row.text : '', probe3, probe3Ts),
              })),
            },
            server_queue: {
              http_status: queueResp?.status() ?? null,
              count: queuePayload?.queued?.length ?? null,
              rows: (queuePayload?.queued ?? []).map((row) => ({
                type: typeof row.type === 'string' ? row.type : null,
                author: typeof row.author === 'string' ? row.author : null,
                state: typeof row.state === 'string' ? row.state : null,
                ...classifyProbe3Text(typeof row.text === 'string' ? row.text : '', probe3, probe3Ts),
              })),
            },
            server_turn_state: {
              http_status: turnStateResp?.status() ?? null,
              in_flight: typeof turnStatePayload?.in_flight === 'boolean' ? turnStatePayload.in_flight : null,
              foreground: typeof turnStatePayload?.foreground === 'string' ? turnStatePayload.foreground : null,
              pending_input_count: typeof turnStatePayload?.pending_input_count === 'number'
                ? turnStatePayload.pending_input_count
                : null,
            },
            dom: domSnapshot,
          };
          console.error('BSMOKE-004-NEG probe3_user_row_missing_diag', JSON.stringify(probe3FailureDiag));
        } catch {
          // Never let diagnostic capture mask the primary assertion failure.
        }
        throw err;
      }
      let settledMessages: Array<{ author?: string; type?: string; text?: string }> = [];
      await expect.poll(
        async () => {
          const [tsResp, mResp] = await Promise.all([
            context.request.get(`${origin}/api/sessions/${sessionId}/turn-state`),
            context.request.get(`${origin}/api/sessions/${sessionId}/messages`),
          ]);
          if (tsResp.status() !== 200 || mResp.status() !== 200) return false;
          const ts = await tsResp.json() as { in_flight?: boolean };
          const payload = await mResp.json() as { messages: Array<{ author?: string; type?: string; text?: string }> };
          settledMessages = payload.messages;
          const persistedUser = settledMessages.some(
            (m) => m.author === 'user' && (m.text ?? '').includes(probe3),
          );
          const controlledErrorRow = settledMessages.some(
            (m) => m.author === 'agent' && (m.text ?? '').includes('SMOKE_CONTROLLED_AGENT_ERROR'),
          );
          return persistedUser && controlledErrorRow && ts.in_flight === false;
        },
        { timeout: 25_000 },
      ).toBe(true);

      const matchingAssistantCount = await assistantRows(page).filter({ hasText: probe3Digest }).count();
      expect(matchingAssistantCount).toBe(0);
      const hasUserEcho = settledMessages.some((m) => m.author === 'user' && (m.text ?? '').includes(probe3));
      const controlledErrorObserved = settledMessages.some(
        (m) => m.author === 'agent' && (m.text ?? '').includes('SMOKE_CONTROLLED_AGENT_ERROR'),
      );
      const hasAgentReplyForProbe3 = settledMessages.some(
        (m) => m.author === 'agent' && (m.text ?? '').includes(probe3Digest),
      );
      expect(hasUserEcho).toBe(true);
      expect(controlledErrorObserved).toBe(true);
      expect(hasAgentReplyForProbe3).toBe(false);
      await harness.setAgentMode('a', 'reply');

      evidence.push({
        id: 'BSMOKE-004-NEG',
        kind: 'negative',
        engine,
        status: 'passed',
        observed: {
          probe3_post_status: probe3PostStatus,
          user_echo_rendered: hasUserEcho,
          controlled_agent_error_observed: controlledErrorObserved,
          independent_agent_reply_count: matchingAssistantCount,
          echo_rejected_as_reply: hasUserEcho && controlledErrorObserved && !hasAgentReplyForProbe3,
        },
      });

      // BSMOKE-005 & BSMOKE-005-NEG: real logout terminates the ALREADY-OPEN tab's live
      // `/api/events` subscription, forces that open tab itself off the workbench to IdP login,
      // clears the browser cookie, intercepts fresh navigation, and rejects pre-logout cookie replay.
      let postReloadBootstrapBarrier: PostReloadBootstrapOutcome;
      try {
        postReloadBootstrapBarrier = await postReloadBootstrapObserver!.waitUntilFinished(20_000);
      } finally {
        postReloadBootstrapObserver?.dispose();
        postReloadBootstrapObserver = null;
      }

      await expect(page).toHaveURL(new RegExp(`/chat/${sessionId}$`));
      await expect.poll(
        () => trackedEventSockets.filter((s) => s.phase === 'after_reload' && !s.closed).length,
        { timeout: 15_000 },
      ).toBeGreaterThanOrEqual(1);
      await expect.poll(
        async () => {
          const stats = await harness.eventStreamStats('a');
          return stats.active >= 1
            && stats.active_stream_ids.every((id) => id > statsBeforeReload.total_opened);
        },
        { timeout: 15_000 },
      ).toBe(true);
      const currentDocPreLogoutSockets = trackedEventSockets.filter(
        (s) => s.phase === 'after_reload' && !s.closed,
      );
      const priorDocUnclosedInPlaywright = trackedEventSockets.filter(
        (s) => s.phase !== 'after_reload' && !s.closed,
      );
      const preLogoutEventStats = await harness.eventStreamStats('a');
      expect(currentDocPreLogoutSockets.length).toBe(preLogoutEventStats.active);

      const csrfResp = await context.request.get(`${origin}/api/csrf-token`);
      expect(csrfResp.status()).toBe(200);
      const { csrf_token: csrfToken } = await csrfResp.json() as { csrf_token: string };
      diagPhase = 'logout';
      wsPhase = 'after_logout';
      logoutDiag.markLogoutStarted(await readLiveMainDocKey(page));
      const logoutResp = await context.request.post(`${origin}/auth/logout`, {
        headers: { Origin: origin, 'X-Vibe-CSRF-Token': csrfToken, 'Content-Type': 'application/json' },
        data: {},
      });
      const logoutBody = await logoutResp.json() as { ok: boolean };
      assertionOutcomes.logout_http_ok = logoutResp.status() === 200 && logoutBody.ok === true ? 'passed' : 'failed';
      expect(logoutResp.status()).toBe(200);
      expect(logoutBody.ok).toBe(true);

      // Collect all three post-logout observations (browser socket listener, proxy active/closed,
      // and existing open tab navigation) and always record sanitized evidence even if an earlier
      // assertion fails, without weakening or swallowing any assertion.
      // Chromium can replace the workbench document on cross-origin IdP redirect before CDP
      // delivers Network.webSocketClosed; record that separately while proxy_active_zero_and_closed proves teardown.
      const logoutFailures: Error[] = [];
      try {
        let wsOutcome: PostLogoutBrowserWsOutcome = 'failed';
        await expect.poll(
          () => {
            wsOutcome = evaluatePostLogoutBrowserWsOutcome({
              sockets: currentDocPreLogoutSockets,
              pageUrl: page.url(),
              idpOrigin: harness.info.idp_origin,
            });
            return wsOutcome !== 'failed';
          },
          { timeout: 15_000 },
        ).toBe(true);
        assertionOutcomes.browser_current_doc_ws_closed = wsOutcome;
      } catch (err) {
        assertionOutcomes.browser_current_doc_ws_closed = 'failed';
        logoutFailures.push(err instanceof Error ? err : new Error(String(err)));
      }

      try {
        await expect.poll(
          async () => {
            const stats = await harness.eventStreamStats('a');
            return stats.active === 0
              && stats.active_stream_ids.length === 0
              && stats.total_closed >= preLogoutEventStats.total_closed + preLogoutEventStats.active;
          },
          { timeout: 15_000 },
        ).toBe(true);
        assertionOutcomes.proxy_active_zero_and_closed = 'passed';
      } catch (err) {
        assertionOutcomes.proxy_active_zero_and_closed = 'failed';
        logoutFailures.push(err instanceof Error ? err : new Error(String(err)));
      }
      const postLogoutEventStats = await harness.eventStreamStats('a');

      try {
        await expect(page.locator('#approve-login')).toBeVisible({ timeout: 20_000 });
        await expect(page.locator('[data-composer-root]')).toHaveCount(0);
        expect(new URL(page.url()).origin).toBe(harness.info.idp_origin);
        assertionOutcomes.existing_open_tab_redirected_to_idp = 'passed';
      } catch (err) {
        assertionOutcomes.existing_open_tab_redirected_to_idp = 'failed';
        logoutFailures.push(err instanceof Error ? err : new Error(String(err)));
      }

      const existingTabUrl = new URL(page.url());
      const existingTabApproveVisible = await page.locator('#approve-login').isVisible();
      const existingTabComposerCount = await page.locator('[data-composer-root]').count();
      const existingTabRedirectedToIdp =
        existingTabApproveVisible
        && existingTabComposerCount === 0
        && existingTabUrl.origin === harness.info.idp_origin;

      const cookiesAfterLogout = await context.cookies(origin);
      const cookieClearedInBrowser = !cookiesAfterLogout.some((c) => c.name === '__Host-vibe_remote_session');
      assertionOutcomes.cookie_cleared_in_browser = cookieClearedInBrowser ? 'passed' : 'failed';

      latestLogoutObserved = {
        logout_status: logoutResp.status(),
        pre_logout_browser_current_doc_open_count: currentDocPreLogoutSockets.length,
        pre_logout_browser_prior_doc_unclosed_count: priorDocUnclosedInPlaywright.length,
        pre_logout_proxy_active_count: preLogoutEventStats.active,
        pre_logout_proxy_active_stream_ids: preLogoutEventStats.active_stream_ids,
        post_logout_browser_current_doc_all_closed: currentDocPreLogoutSockets.every((s) => s.closed),
        post_logout_browser_current_doc_received_revocation_frame: currentDocPreLogoutSockets.every(
          (s) => s.received_login_required_frame,
        ),
        tracked_browser_sockets: trackedEventSockets.map((s) => ({
          id: s.id,
          phase: s.phase,
          closed: s.closed,
          closed_in_phase: s.closed_in_phase,
          received_login_required_frame: s.received_login_required_frame,
        })),
        server_active_event_streams_after_logout: postLogoutEventStats.active,
        server_active_stream_ids_after_logout: postLogoutEventStats.active_stream_ids,
        server_closed_event_streams_delta: postLogoutEventStats.total_closed - preLogoutEventStats.total_closed,
        existing_open_tab_redirected_to_idp: existingTabRedirectedToIdp,
        existing_open_tab_route_template: sanitizeRouteTemplate(page.url()),
        existing_open_tab_approve_visible: existingTabApproveVisible,
        existing_open_tab_composer_count: existingTabComposerCount,
        cookie_cleared_in_browser: cookieClearedInBrowser,
        post_reload_open_chat_bootstrap_count: postReloadBootstrapBarrier.openChatInitialCount,
        post_reload_main_bot_prefetch_bootstrap_count: postReloadBootstrapBarrier.mainBotPrefetchCount,
        post_reload_total_bootstrap_count: postReloadBootstrapBarrier.totalBootstrapCount,
        post_reload_bootstrap_http_status: postReloadBootstrapBarrier.httpStatus,
        post_reload_bootstrap_finished_before_logout: postReloadBootstrapBarrier.finishedBeforeLogout,
        failed_main_doc_navigations: failedMainDocNavigations,
      };

      if (logoutFailures.length > 0) {
        throw logoutFailures[0];
      }

      // 3. Keep existing checks: cookie cleared in browser, fresh tab root also intercepted,
      //    and pre-logout cookie replay rejected across /api/session, /api/sessions, and /api/events.
      diagPhase = 'post_logout_replay';
      expect(cookieClearedInBrowser).toBe(true);

      const postLogoutPage = await context.newPage();
      try {
        await postLogoutPage.goto(`${origin}/`);
        await expect(postLogoutPage.locator('#approve-login')).toBeVisible({ timeout: 20_000 });
        assertionOutcomes.fresh_tab_root_intercepted = 'passed';
      } catch (err) {
        assertionOutcomes.fresh_tab_root_intercepted = 'failed';
        throw err;
      } finally {
        await postLogoutPage.close();
      }

      const replaySession = await loopbackHttpsGet({
        host: 'localhost',
        port: tlsPort,
        pathname: '/api/session',
        cookieHeader: `__Host-vibe_remote_session=${preLogoutCookieValue}`,
      });
      expect(replaySession.status).toBe(200);
      const replaySessionJson = JSON.parse(replaySession.body) as { authenticated: boolean };
      assertionOutcomes.replay_cookie_session_unauthenticated =
        replaySessionJson.authenticated === false ? 'passed' : 'failed';
      expect(replaySessionJson.authenticated).toBe(false);

      const replayApi = await loopbackHttpsGet({
        host: 'localhost',
        port: tlsPort,
        pathname: '/api/sessions',
        cookieHeader: `__Host-vibe_remote_session=${preLogoutCookieValue}`,
      });
      assertionOutcomes.replay_cookie_sessions_401 = replayApi.status === 401 ? 'passed' : 'failed';
      expect(replayApi.status).toBe(401);

      const replayEvents = await loopbackHttpsGet({
        host: 'localhost',
        port: tlsPort,
        pathname: '/api/events',
        cookieHeader: `__Host-vibe_remote_session=${preLogoutCookieValue}`,
      });
      assertionOutcomes.replay_cookie_events_401 = replayEvents.status === 401 ? 'passed' : 'failed';
      expect(replayEvents.status).toBe(401);

      const egress = await assertZeroLoopbackViolations(harness, browserViolations);
      assertionOutcomes.zero_loopback_egress = 'passed';
      assertionOutcomes.page_errors_empty = pageErrors.length === 0 ? 'passed' : 'failed';
      expect(pageErrors).toEqual([]);

      smoke005Pushed = true;
      evidence.push({
        id: 'BSMOKE-005',
        kind: 'positive',
        engine,
        status: 'passed',
        observed: {
          ...latestLogoutObserved,
          post_logout_root_intercepted: true,
          assertions: { ...assertionOutcomes },
          page_errors_count: pageErrors.length,
          page_errors: pageErrors,
          session_get_timeline: sessionGetTimeline,
          nav_timeline: navTimeline,
          logout_subresource_diag: safeBuildLogoutDiag(),
        },
      });
      evidence.push({
        id: 'BSMOKE-005-NEG',
        kind: 'negative',
        engine,
        status: 'passed',
        observed: {
          replayed_cookie_authenticated: replaySessionJson.authenticated,
          replayed_cookie_api_sessions_status: replayApi.status,
          replayed_cookie_api_events_status: replayEvents.status,
          ...egress,
        },
      });
    } finally {
      postReloadBootstrapObserver?.dispose();
      if (!smoke005Pushed) {
        try {
          if (assertionOutcomes.page_errors_empty === 'unreached' && pageErrors.length > 0) {
            assertionOutcomes.page_errors_empty = 'failed';
          }
          evidence.push({
            id: 'BSMOKE-005',
            kind: 'positive',
            engine,
            status: 'failed',
            observed: {
              ...(latestLogoutObserved ?? { logout_stage_reached: false }),
              ...(probe3FailureDiag ? { probe3_failure_diag: probe3FailureDiag } : {}),
              assertions: { ...assertionOutcomes },
              page_errors_count: pageErrors.length,
              page_errors: pageErrors,
              session_get_timeline: sessionGetTimeline,
              nav_timeline: navTimeline,
              logout_subresource_diag: safeBuildLogoutDiag(),
            },
          });
        } catch {
          // Never let diagnostic recording in finally mask the primary test failure.
        }
      }
      await harness.setAgentMode('a', 'reply');
      await context.close();
    }
  });
});
