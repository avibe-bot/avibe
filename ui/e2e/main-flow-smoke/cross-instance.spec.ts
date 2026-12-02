import { request as playwrightRequest } from '@playwright/test';

import { expect, stubVoiceWorklet, test } from '../support/browserTest';
import {
  approveSyntheticIdpLogin,
  assertZeroLoopbackViolations,
  installBrowserLoopbackGuard,
  ManagedHarness,
  writeEvidenceArtifact,
  type EvidenceRecord,
} from './harnessClient';

// S1 & S4: Cross-instance isolation across TWO DISTINCT LOCAL HOSTNAMES
// (inst-a.localhost vs inst-b.localhost) and two completely independent
// isolated Avibe runtimes (separate AVIBE_HOME, SQLite, instance_id, and
// session_secret). Runs on Chromium (which resolves *.localhost natively).
test.describe.serial('real cross-instance isolation across distinct local hostnames (Chromium)', () => {
  const harness = new ManagedHarness();
  const evidence: EvidenceRecord[] = [];
  let originA = '';
  let originB = '';

  test.beforeAll(async () => {
    const info = await harness.start({
      hostA: 'inst-a.localhost',
      hostB: 'inst-b.localhost',
    });
    originA = info.instances.a.origin;
    originB = info.instances.b.origin;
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
        cases: evidence,
      });
    } finally {
      await harness.stop();
    }
  });

  test('BSMOKE-006 & BSMOKE-006-NEG: browser isolation and server rejection across distinct hostnames', async ({ browser }, testInfo) => {
    const engine = testInfo.project.name;
    const context = await browser.newContext({ ignoreHTTPSErrors: true, locale: 'en-US' });
    await stubVoiceWorklet(context);
    const browserViolations = await installBrowserLoopbackGuard(context);
    const pageA = await context.newPage();

    try {
      // 1. Authenticate genuinely on Instance A (inst-a.localhost).
      await pageA.goto(`${originA}/auth/login?next=%2F`);
      await approveSyntheticIdpLogin(pageA, originA);

      const sessAResp = await context.request.get(`${originA}/api/session`);
      expect(sessAResp.status()).toBe(200);
      const sessA = await sessAResp.json() as { authenticated: boolean; authorization_state: string };
      expect(sessA.authenticated).toBe(true);
      expect(sessA.authorization_state).toBe('current');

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

      const sessBResp = await context.request.get(`${originB}/api/session`);
      expect(sessBResp.status()).toBe(200);
      const sessB = await sessBResp.json() as { authenticated: boolean };
      expect(sessB.authenticated).toBe(false);

      const apiBResp = await context.request.get(`${originB}/api/sessions`, { failOnStatusCode: false });
      expect(apiBResp.status()).toBe(401);

      // Verify localStorage on Instance B's origin has ZERO leakage from Instance A.
      await pageB.goto(`${originB}/auth/callback?code=fake&state=probe-origin-b`);
      const leakedMarker = await pageB.evaluate((key) => window.localStorage.getItem(key), markerKey);
      expect(leakedMarker).toBeNull();

      // 3. Server-side cross-instance rejection: explicitly present Instance A's real signed
      //    __Host-vibe_remote_session cookie to Instance B and assert server rejection.
      const forgedClient = await playwrightRequest.newContext({
        ignoreHTTPSErrors: true,
        extraHTTPHeaders: { Cookie: `__Host-vibe_remote_session=${cookieAValue}` },
      });
      try {
        const crossSess = await forgedClient.get(`${originB}/api/session`);
        expect(crossSess.status()).toBe(200);
        const crossSessJson = await crossSess.json() as { authenticated: boolean };
        expect(crossSessJson.authenticated).toBe(false);

        const crossApi = await forgedClient.get(`${originB}/api/sessions`, { failOnStatusCode: false });
        expect(crossApi.status()).toBe(401);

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
            instance_a_authenticated: sessA.authenticated,
            instance_b_intercepted_to_idp: true,
            instance_b_local_storage_marker: leakedMarker,
          },
        });
        evidence.push({
          id: 'BSMOKE-006-NEG',
          kind: 'negative',
          engine,
          status: 'passed',
          observed: {
            same_context_instance_b_api_sessions_status: apiBResp.status(),
            forged_cookie_a_on_instance_b_authenticated: crossSessJson.authenticated,
            forged_cookie_a_on_instance_b_api_sessions_status: crossApi.status(),
            ...egress,
          },
        });
      } finally {
        await forgedClient.dispose();
      }
    } finally {
      await context.close();
    }
  });
});
