import { expect, stubVoiceWorklet } from '../support/browserTest';
import {
  approveSyntheticIdpLogin,
  assertZeroLoopbackViolations,
  installBrowserLoopbackGuard,
  loopbackHttpsGet,
  ManagedHarness,
  writeEvidenceArtifact,
  type EvidenceRecord,
} from './harnessClient';

// S1 & S4: Cross-instance isolation across TWO DISTINCT LOCAL HOSTNAMES
// (inst-a.localhost vs inst-b.localhost) and two completely independent
// isolated Avibe runtimes (separate AVIBE_HOME, SQLite, instance_id, and
// session_secret). Runs on Chromium (which resolves *.localhost natively);
// browser-context API checks execute inside the real browser pages on each
// origin, while server-side cross-instance rejection connects directly to
// 127.0.0.1 with explicit TLS SNI and Host header so Node never relies on OS
// DNS for *.localhost and verifies both distinct hostnames stay on loopback.
const harness = new ManagedHarness();
const { test } = harness;

test.describe.serial('real cross-instance isolation across distinct local hostnames (Chromium)', () => {
  const evidence: EvidenceRecord[] = [];
  let originA = '';
  let originB = '';
  let portA = 0;
  let portB = 0;

  test.beforeAll(async () => {
    const info = await harness.start({
      hostA: 'inst-a.localhost',
      hostB: 'inst-b.localhost',
    });
    originA = info.instances.a.origin;
    originB = info.instances.b.origin;
    portA = info.instances.a.port;
    portB = info.instances.b.port;
    await harness.setIdpMode('normal', true);
  });

  test.afterAll(async ({ browserName }, testInfo) => {
    try {
      const egress = await harness.egressAudit();
      await writeEvidenceArtifact(`evidence-cross-instance-${testInfo.project.name}.json`, {
        suite: 'cross-instance-isolation',
        browser: browserName,
        engine: testInfo.project.name,
        host_a: 'inst-a.localhost',
        host_b: 'inst-b.localhost',
        backend_non_loopback_attempts: egress.count,
        backend_non_loopback_detail: egress.attempts,
        cases: evidence,
      });
    } finally {
      await harness.stop();
    }
  });

  test('BSMOKE-006 & BSMOKE-006-NEG: browser isolation and server rejection across distinct hostnames', async ({ browser }, testInfo) => {
    const engine = testInfo.project.name;
    const context = await browser.newContext({ ignoreHTTPSErrors: false, locale: 'en-US' });
    await stubVoiceWorklet(context);
    const browserViolations = await installBrowserLoopbackGuard(context);
    const pageA = await context.newPage();

    try {
      // 0. Prove both distinct hostnames connect strictly to loopback 127.0.0.1.
      const probeA = await loopbackHttpsGet({ host: 'inst-a.localhost', port: portA, pathname: '/api/session' });
      const probeB = await loopbackHttpsGet({ host: 'inst-b.localhost', port: portB, pathname: '/api/session' });
      expect(probeA.status).toBe(200);
      expect(probeB.status).toBe(200);

      // 1. Authenticate genuinely on Instance A (inst-a.localhost).
      await pageA.goto(`${originA}/auth/login?next=%2F`);
      await approveSyntheticIdpLogin(pageA, originA);
      expect(await pageA.evaluate(() => window.location.hostname)).toBe('inst-a.localhost');

      const sessA = await pageA.evaluate(async () => {
        const res = await fetch('/api/session', { cache: 'no-store' });
        return { status: res.status, body: await res.json() as { authenticated: boolean; authorization_state: string } };
      });
      expect(sessA.status).toBe(200);
      expect(sessA.body.authenticated).toBe(true);
      expect(sessA.body.authorization_state).toBe('current');

      // Write a synthetic localStorage marker on Instance A's origin.
      const markerKey = 'avibe.smoke.cross_instance_marker';
      await pageA.evaluate((key) => {
        window.localStorage.setItem(key, 'only-instance-a');
      }, markerKey);

      const cookiesA = await context.cookies(originA);
      const cookieA = cookiesA.find((c) => c.name === '__Host-vibe_remote_session');
      expect(cookieA).toBeDefined();
      const cookieAValue = cookieA!.value;

      // 2. Browser isolation check: in the SAME BrowserContext, visit Instance B (inst-b.localhost).
      const pageB = await context.newPage();
      await pageB.goto(`${originB}/`);
      // AuthGuard must intercept Instance B and redirect to IdP for inst-smoke-b.
      await expect(pageB.locator('#approve-login')).toBeVisible({ timeout: 20_000 });
      await expect(pageB.locator('[data-smoke-idp-instance="inst-smoke-b"]')).toBeVisible();

      // Same BrowserContext must NOT send Instance A's cookie to inst-b.localhost.
      const cookiesForB = await context.cookies(originB);
      expect(cookiesForB.some((c) => c.name === '__Host-vibe_remote_session')).toBe(false);

      // Land directly on Instance B's origin and run real browser-side fetch + localStorage checks.
      await pageB.goto(`${originB}/auth/callback?code=fake&state=probe-origin-b`);
      expect(await pageB.evaluate(() => window.location.hostname)).toBe('inst-b.localhost');

      const sameContextB = await pageB.evaluate(async (key) => {
        const sessRes = await fetch('/api/session', { cache: 'no-store' });
        const sessJson = await sessRes.json() as { authenticated: boolean };
        const apiRes = await fetch('/api/sessions', { cache: 'no-store' });
        return {
          sessionStatus: sessRes.status,
          authenticated: sessJson.authenticated,
          apiSessionsStatus: apiRes.status,
          leakedMarker: window.localStorage.getItem(key),
        };
      }, markerKey);
      expect(sameContextB.sessionStatus).toBe(200);
      expect(sameContextB.authenticated).toBe(false);
      expect(sameContextB.apiSessionsStatus).toBe(401);
      expect(sameContextB.leakedMarker).toBeNull();

      // 3. Server-side cross-instance rejection: explicitly present Instance A's real signed
      //    __Host-vibe_remote_session cookie to Instance B over loopback TLS with inst-b.localhost Host/SNI.
      const crossSess = await loopbackHttpsGet({
        host: 'inst-b.localhost',
        port: portB,
        pathname: '/api/session',
        cookieHeader: `__Host-vibe_remote_session=${cookieAValue}`,
      });
      expect(crossSess.status).toBe(200);
      const crossSessJson = JSON.parse(crossSess.body) as { authenticated: boolean };
      expect(crossSessJson.authenticated).toBe(false);

      const crossApi = await loopbackHttpsGet({
        host: 'inst-b.localhost',
        port: portB,
        pathname: '/api/sessions',
        cookieHeader: `__Host-vibe_remote_session=${cookieAValue}`,
      });
      expect(crossApi.status).toBe(401);

      const egress = await assertZeroLoopbackViolations(harness, browserViolations);
      evidence.push({
        id: 'BSMOKE-006',
        kind: 'positive',
        engine,
        status: 'passed',
        observed: {
          host_a: new URL(originA).hostname,
          host_b: new URL(originB).hostname,
          distinct_hostnames: new URL(originA).hostname !== new URL(originB).hostname,
          host_a_loopback_peer: probeA.remoteAddress,
          host_b_loopback_peer: probeB.remoteAddress,
          instance_a_authenticated: sessA.body.authenticated,
          instance_b_intercepted_to_idp: true,
          instance_b_local_storage_marker: sameContextB.leakedMarker,
        },
      });
      evidence.push({
        id: 'BSMOKE-006-NEG',
        kind: 'negative',
        engine,
        status: 'passed',
        observed: {
          same_context_instance_b_authenticated: sameContextB.authenticated,
          same_context_instance_b_api_sessions_status: sameContextB.apiSessionsStatus,
          forged_cookie_a_on_instance_b_authenticated: crossSessJson.authenticated,
          forged_cookie_a_on_instance_b_api_sessions_status: crossApi.status,
          ...egress,
        },
      });
    } finally {
      await context.close();
    }
  });
});
