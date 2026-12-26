#!/usr/bin/env node
// Self-contained rc28 release-gate Playwright check for a frozen backing mount.
//
// Usage (run from frozen-product/ui where `playwright` is installed):
//   node frozen-chat-image-recovery.mjs <origin> <sessionId> <answerMarker> <imageToken>
//
// Optional env overrides (milliseconds):
//   OPEN_LIMIT_MS=1000        Max allowed time from chat open to visible answer
//   WARM_TIMEOUT_MS=15000     Timeout for initial Workbench shell warm-up
//   FAIL_TIMEOUT_MS=25000     Timeout waiting for frozen image HTTP failure(s)
//   RECOVERY_TIMEOUT_MS=75000 Timeout waiting for automatic image recovery after READY
//
// Stdout protocol:
//   1. Prints `READY` on its own line once the answer is visible (< OPEN_LIMIT_MS)
//      and the inline image has actually failed over HTTP while the mount hangs.
//      The harness thaws the mount upon reading `READY`.
//   2. Confirms the SAME page (no reload) automatically recovers and paints the
//      picture, prints timings (no content/path/token), and exits 0.

import { performance } from 'node:perf_hooks';
import { chromium } from 'playwright';

class StageError extends Error {
  constructor(stage, detail) {
    super(detail);
    this.stage = stage;
  }
}

function envMs(name, fallback) {
  const raw = process.env[name];
  if (!raw) return fallback;
  const parsed = Number(raw);
  if (!Number.isFinite(parsed) || parsed <= 0) {
    throw new StageError('args', `invalid ${name}`);
  }
  return parsed;
}

function parseArgs(argv) {
  if (argv.length !== 4) {
    throw new StageError('args', 'expected 4 positional arguments: <origin> <sessionId> <answerMarker> <imageToken>');
  }
  const [rawOrigin, sessionId, answerMarker, imageToken] = argv;
  let parsedOrigin;
  try {
    const u = new URL(rawOrigin);
    if (u.protocol !== 'http:' && u.protocol !== 'https:') {
      throw new StageError('args', 'origin must use http or https');
    }
    parsedOrigin = u.origin;
  } catch (err) {
    if (err instanceof StageError) throw err;
    throw new StageError('args', 'origin is not a valid URL');
  }
  if (!sessionId || !answerMarker || !imageToken) {
    throw new StageError('args', 'sessionId, answerMarker, and imageToken must be non-empty');
  }
  return { origin: parsedOrigin, sessionId, answerMarker, imageToken };
}

function sanitizeDetail(text, secrets) {
  let out = String(text).split('\n')[0];
  for (const s of secrets) {
    if (!s) continue;
    out = out.split(s).join('<redacted>');
    const encoded = encodeURIComponent(s);
    if (encoded !== s) out = out.split(encoded).join('<redacted>');
  }
  out = out
    .replace(/\/api\/media\/[^\s'")]+/g, '/api/media/<redacted>')
    .replace(/\/chat\/[^\s'")]+/g, '/chat/<redacted>');
  return out.slice(0, 180);
}

function classifyMediaRequest(urlStr, expectedOrigin, imageToken) {
  let u;
  try {
    u = new URL(urlStr);
  } catch {
    return null;
  }
  if (u.origin !== expectedOrigin) return null;
  const rawPath = `/api/media/${imageToken}`;
  const encodedPath = `/api/media/${encodeURIComponent(imageToken)}`;
  if (u.pathname === `${rawPath}/thumb` || u.pathname === `${encodedPath}/thumb`) return 'thumb';
  if (u.pathname === rawPath || u.pathname === encodedPath) return 'original';
  return null;
}

async function waitForCondition(check, timeoutMs, intervalMs = 100) {
  const deadline = performance.now() + timeoutMs;
  while (performance.now() < deadline) {
    if (await check()) return true;
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
  return Boolean(await check());
}

async function main() {
  const OPEN_LIMIT_MS = envMs('OPEN_LIMIT_MS', 1_000);
  const WARM_TIMEOUT_MS = envMs('WARM_TIMEOUT_MS', 15_000);
  const FAIL_TIMEOUT_MS = envMs('FAIL_TIMEOUT_MS', 25_000);
  const RECOVERY_TIMEOUT_MS = envMs('RECOVERY_TIMEOUT_MS', 75_000);

  const { origin, sessionId, answerMarker, imageToken } = parseArgs(process.argv.slice(2));
  const secrets = [sessionId, answerMarker, imageToken];
  const encodedSessionId = encodeURIComponent(sessionId);
  const encodedToken = encodeURIComponent(imageToken);
  const chatPath = `/chat/${encodedSessionId}`;
  const imgSelector = encodedToken === imageToken
    ? `img[src*=${JSON.stringify(`/api/media/${imageToken}`)}]`
    : `img[src*=${JSON.stringify(`/api/media/${imageToken}`)}], img[src*=${JSON.stringify(`/api/media/${encodedToken}`)}]`;

  let stage = 'launch';
  let browser;
  try {
    browser = await chromium.launch({ headless: true });
    const context = await browser.newContext({
      viewport: { width: 1280, height: 800 },
    });

    // Stub native and fallback clipboard paths only; no other mocks or fixtures.
    await context.addInitScript(() => {
      Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: {
          writeText: async () => undefined,
          readText: async () => '',
          write: async () => undefined,
          read: async () => [],
        },
      });
      document.execCommand = () => false;
    });

    const page = await context.newPage();

    // Stage 1: Warm the real built Workbench app on /inbox (assets + auth/bootstrap + idle chunk
    // preload) without touching the target chat. Avoid `networkidle` because /api/events SSE stays open.
    stage = 'warm';
    const warmStart = performance.now();
    await page.goto(`${origin}/inbox`, { waitUntil: 'load', timeout: WARM_TIMEOUT_MS });
    await page.locator('main').waitFor({ state: 'visible', timeout: WARM_TIMEOUT_MS });
    const landedPath = new URL(page.url()).pathname;
    if (landedPath.startsWith('/setup')) {
      throw new StageError('warm', 'instance redirected to /setup instead of Workbench');
    }
    const navLink = page.locator(`a[href="${chatPath}"]`).first();
    // Wait briefly for inbox/sidebar session link and idle route chunk prefetch.
    await navLink.waitFor({ state: 'visible', timeout: 2_000 }).catch(() => {});
    await page.evaluate(
      () => new Promise((resolve) => {
        if (typeof requestIdleCallback === 'function') {
          requestIdleCallback(() => setTimeout(resolve, 250), { timeout: 1_500 });
        } else {
          setTimeout(resolve, 400);
        }
      }),
    );
    const warmMs = Math.round(performance.now() - warmStart);

    // Track real HTTP outcomes for the target image token (statuses/kinds only, never log token).
    const failedResponses = [];
    const failedRequests = [];
    const recoveredResponses = [];
    let readyAt = null;
    let reloadsAfterReady = 0;

    page.on('response', (res) => {
      const kind = classifyMediaRequest(res.url(), origin, imageToken);
      if (!kind) return;
      const status = res.status();
      if (readyAt === null) {
        if (status >= 400) failedResponses.push({ kind, status });
      } else if (status >= 200 && status < 300) {
        recoveredResponses.push({ kind, status, at: performance.now() });
      }
    });

    page.on('requestfailed', (req) => {
      const kind = classifyMediaRequest(req.url(), origin, imageToken);
      if (!kind) return;
      if (readyAt === null) failedRequests.push({ kind });
    });

    page.on('framenavigated', (frame) => {
      if (readyAt !== null && frame === page.mainFrame()) {
        reloadsAfterReady += 1;
      }
    });

    // Stage 2: Open target Workbench chat and assert visible answer < OPEN_LIMIT_MS.
    stage = 'open-chat';
    const hasNavLink = await navLink.isVisible().catch(() => false);
    const openStart = performance.now();
    if (hasNavLink) {
      await navLink.click();
    } else {
      await page.goto(`${origin}${chatPath}`, { waitUntil: 'domcontentloaded', timeout: Math.max(OPEN_LIMIT_MS * 3, 5_000) });
    }

    const answerRow = page.locator('main [data-message-id]').filter({ hasText: answerMarker }).first();
    await answerRow.waitFor({ state: 'visible', timeout: Math.max(OPEN_LIMIT_MS * 3, 5_000) });
    const openMs = Math.round(performance.now() - openStart);
    if (openMs >= OPEN_LIMIT_MS) {
      throw new StageError(
        'open-chat',
        `chat open to visible answer took ${openMs}ms (limit <${OPEN_LIMIT_MS}ms; via=${hasNavLink ? 'spa-click' : 'goto'})`,
      );
    }

    // Stage 3: Verify the inline target image actually fails over HTTP while the backing mount hangs.
    stage = 'frozen-image-failure';
    const failStart = performance.now();
    const targetImg = answerRow.locator(imgSelector).first();
    await targetImg.waitFor({ state: 'attached', timeout: 5_000 });
    await targetImg.scrollIntoViewIfNeeded();

    const readImageState = () =>
      targetImg.evaluate((el) => {
        const src = el.getAttribute('src') || '';
        return {
          complete: el.complete,
          naturalWidth: el.naturalWidth,
          naturalHeight: el.naturalHeight,
          isThumbSrc: /\/api\/media\/[^/?#]+\/thumb(?:[?#]|$)/.test(src),
        };
      });

    // Wait until HTTP >= 400 has occurred and ChatImage has finished its thumb -> original fallback
    // (entering useImageRetry's failed state with its 5s/15s/45s automatic backoff armed).
    let singleUrlFailedAt = null;
    const failedWhileFrozen = await waitForCondition(async () => {
      if (failedResponses.length === 0) return false;
      const st = await readImageState().catch(() => null);
      if (!st || st.naturalWidth > 0 || !st.complete) return false;
      if (!st.isThumbSrc) {
        return failedResponses.some((r) => r.kind === 'original');
      }
      if (singleUrlFailedAt === null) singleUrlFailedAt = performance.now();
      return performance.now() - singleUrlFailedAt >= 300;
    }, FAIL_TIMEOUT_MS);

    if (!failedWhileFrozen) {
      const st = await readImageState().catch(() => null);
      throw new StageError(
        'frozen-image-failure',
        `image did not reach failed HTTP state within ${FAIL_TIMEOUT_MS}ms (http_failures=${failedResponses.length}, net_failures=${failedRequests.length}, naturalWidth=${st?.naturalWidth ?? 'unknown'})`,
      );
    }
    const frozenFailMs = Math.round(performance.now() - failStart);

    // Stage 4: Signal harness to thaw the backing mount, then confirm automatic recovery on the SAME page.
    stage = 'recover';
    readyAt = performance.now();
    process.stdout.write('READY\n');

    const recovered = await waitForCondition(async () => {
      if (reloadsAfterReady > 0) return true;
      if (recoveredResponses.length === 0) return false;
      const st = await readImageState().catch(() => null);
      if (!st || !st.complete || st.naturalWidth <= 0 || st.naturalHeight <= 0) return false;
      return await targetImg.isVisible().catch(() => false);
    }, RECOVERY_TIMEOUT_MS, 150);

    if (reloadsAfterReady > 0) {
      throw new StageError('recover', `unexpected main-frame navigation/reload during recovery (count=${reloadsAfterReady})`);
    }
    if (!recovered) {
      const st = await readImageState().catch(() => null);
      throw new StageError(
        'recover',
        `image did not automatically recover within ${RECOVERY_TIMEOUT_MS}ms (http_2xx=${recoveredResponses.length}, naturalWidth=${st?.naturalWidth ?? 'unknown'})`,
      );
    }

    const recoveryMs = Math.round(performance.now() - readyAt);
    const failedSummary = failedResponses.map((r) => `${r.kind}:${r.status}`).join(',');
    const recoveredSummary = recoveredResponses.map((r) => `${r.kind}:${r.status}`).join(',');
    process.stdout.write(
      `PASS warm_ms=${warmMs} open_ms=${openMs} open_via=${hasNavLink ? 'spa-click' : 'goto'} frozen_fail_ms=${frozenFailMs} recovery_ms=${recoveryMs} failed_http=${failedSummary} recovered_http=${recoveredSummary}\n`,
    );
  } catch (err) {
    if (err instanceof StageError) {
      process.stderr.write(`ERROR stage=${err.stage}: ${sanitizeDetail(err.message, secrets)}\n`);
    } else {
      const name = err instanceof Error ? err.name : 'Error';
      const detail = err instanceof Error ? err.message : 'unexpected failure';
      process.stderr.write(`ERROR stage=${stage}: ${name}: ${sanitizeDetail(detail, secrets)}\n`);
    }
    process.exitCode = 1;
  } finally {
    if (browser) {
      await browser.close().catch(() => {});
    }
  }
}

try {
  await main();
} catch (err) {
  if (err instanceof StageError) {
    process.stderr.write(`ERROR stage=${err.stage}: ${err.message}\n`);
  } else {
    process.stderr.write(`ERROR stage=init: ${err instanceof Error ? err.name : 'Error'}\n`);
  }
  process.exitCode = 1;
}
