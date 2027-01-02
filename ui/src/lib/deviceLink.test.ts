/** @vitest-environment jsdom */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  ensureDeviceChannelVersion,
  forgetDeviceLinkAttempts,
  getDeviceChannelRestartHint,
  getDeviceChannelVersionStatus,
  isEligiblePrimaryWorkbenchPath,
  probeDeviceChannelVersion,
  reprobeDeviceChannelOnStreamReconnect,
  requestDeviceChannelVersion,
  startDeviceLinkSession,
  subscribeDeviceChannelRestartHint,
  subscribeDeviceChannelVersion,
  type DeviceLinkRequestFn,
} from './deviceLink';
import { bumpSignOutGeneration, SIGN_OUT_GENERATION_KEY } from './signOutGeneration';
import { setLocalSnapshotPrincipal } from './localSnapshots';
import type { AvibeDevicePageApi } from './native';

// Synthetic test values matching wire token shapes (22-char attempt, 43-char base64url, 32-hex display_id).
const ATTEMPT_1 = 'AAAAAAAAAAAAAAAAAAAAAA';
const ATTEMPT_2 = 'BBBBBBBBBBBBBBBBBBBBBB';
const ATTEMPT_3 = 'CCCCCCCCCCCCCCCCCCCCCC';
const CHALLENGE_1 = '1111111111111111111111111111111111111111111';
const CHALLENGE_2 = '2222222222222222222222222222222222222222222';
const CHALLENGE_3 = '3333333333333333333333333333333333333333333';
const CODE_1 = 'code_11111111111111111111111111111111111111';
const CODE_2 = 'code_22222222222222222222222222222222222222';
const CODE_3 = 'code_33333333333333333333333333333333333333';
const APPROVAL_1 = 'appr_11111111111111111111111111111111111111';
const DISPLAY_ID_1 = '0123456789abcdef0123456789abcdef';
const EXPIRES_AT = '2026-11-30T15:00:00+00:00';
const TICKET_1 = 'ticket1111111111111111111111111111111111111';

const described = {
  kind: 'iphone_app',
  display_name: 'iPhone 16 Pro',
  installation_id: '5eeb24aca55730b9f93cc16472af8b16',
  aliases: [],
  app_version: '3.2.11 (100)',
  system_version: 'iOS 26.1',
};

function jsonResponse(body: unknown, status = 200, headers?: Record<string, string>): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json', ...headers },
  });
}

function installIosBridge(
  callImpl: (method: string, params?: Record<string, unknown>) => Promise<unknown>,
  capabilities: Record<string, number> = { device: 1, deviceLink: 1, deviceHealthApproval: 1 },
  platform: 'ios' | 'android' | 'desktop' = 'ios',
) {
  const call = vi.fn(callImpl);
  const bridge = {
    contract: 1 as const,
    platform,
    shellVersion: '3.2.11 (100)',
    capabilities,
    call,
    on: vi.fn(() => () => undefined),
  };
  Object.defineProperty(window, 'avibeNative', {
    value: bridge,
    configurable: true,
    writable: true,
  });
  return { bridge, call };
}

function removeIosBridge() {
  delete (window as { avibeNative?: unknown }).avibeNative;
  delete (window as { avibeDevice?: AvibeDevicePageApi }).avibeDevice;
}

function triggerPageReactivation() {
  Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true });
  document.dispatchEvent(new Event('visibilitychange'));
  Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
  document.dispatchEvent(new Event('visibilitychange'));
}

async function flushMicrotasks(rounds = 12) {
  for (let i = 0; i < rounds; i += 1) {
    if (vi.isFakeTimers()) {
      await vi.advanceTimersByTimeAsync(0);
    } else {
      await new Promise((resolve) => setTimeout(resolve, 0));
    }
  }
}

describe('deviceLink (signed page half of device channel v1)', () => {
  let cleanups: Array<() => void> = [];

  beforeEach(() => {
    cleanups = [];
    window.history.replaceState({}, '', '/inbox');
    Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
    vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    setLocalSnapshotPrincipal('remote:sub_1');
  });

  afterEach(() => {
    for (const stop of cleanups) stop();
    cleanups = [];
    removeIosBridge();
    setLocalSnapshotPrincipal(null);
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  describe('Row 1: ineligible contexts (non-primary frame, excluded paths, non-v1 shells)', () => {
    it('does nothing inside an iframe (window.self !== window.top)', async () => {
      const { call } = installIosBridge(async () => ({}));
      const request = vi.fn<DeviceLinkRequestFn>(async () => jsonResponse({ current: '3.2.11', device_channel: 1 }));
      const originalTop = Object.getOwnPropertyDescriptor(window, 'top');
      Object.defineProperty(window, 'top', { value: {}, configurable: true });
      try {
        expect(isEligiblePrimaryWorkbenchPath()).toBe(false);
        const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
        cleanups.push(stop);
        await flushMicrotasks();
        expect(request).not.toHaveBeenCalled();
        expect(call).not.toHaveBeenCalled();
        expect(window.avibeDevice).toBeUndefined();
      } finally {
        if (originalTop) Object.defineProperty(window, 'top', originalTop);
      }
    });

    it.each(['/show', '/show/ses_1', '/p', '/p/pub_1', '/api', '/api/version', '/auth/login', '/pet'])(
      'does nothing on excluded path %s',
      async (path) => {
        window.history.replaceState({}, '', path);
        const { call } = installIosBridge(async () => ({}));
        const request = vi.fn<DeviceLinkRequestFn>(async () => jsonResponse({ current: '3.2.11', device_channel: 1 }));

        expect(isEligiblePrimaryWorkbenchPath()).toBe(false);
        const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
        cleanups.push(stop);
        await flushMicrotasks();

        expect(request).not.toHaveBeenCalled();
        expect(call).not.toHaveBeenCalled();
        expect(window.avibeDevice).toBeUndefined();
      },
    );

    it.each([
      ['missing deviceLink capability (bridge method exists)', { device: 1 }, 'ios' as const],
      ['non-1 numeric deviceLink', { device: 1, deviceLink: 2 }, 'ios' as const],
      ['Android platform', { device: 1, deviceLink: 1, deviceHealthApproval: 1 }, 'android' as const],
      ['Desktop platform', { device: 1, deviceLink: 1, deviceHealthApproval: 1 }, 'desktop' as const],
    ])('does nothing on %s', async (_name, caps, platform) => {
      const { call } = installIosBridge(async () => ({ state: 'linked', device_id: 'dev_1' }), caps, platform);
      const request = vi.fn<DeviceLinkRequestFn>(async () => jsonResponse({ current: '3.2.11', device_channel: 1 }));

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      expect(request).not.toHaveBeenCalled();
      expect(call).not.toHaveBeenCalled();
      expect(window.avibeDevice).toBeUndefined();
    });
  });

  describe('Row 2: /api/version readiness probe, indeterminate backoff, legacy delegation, and v1 pin', () => {
    it('probes /api/version fresh (same-origin, no-store, manual redirect) and classifies strictly', async () => {
      const request = vi.fn<DeviceLinkRequestFn>();

      request.mockResolvedValueOnce(jsonResponse({ current: '3.2.11', device_channel: 1 }));
      await expect(probeDeviceChannelVersion(request)).resolves.toEqual({ kind: 'v1' });
      expect(request).toHaveBeenCalledWith('/api/version', expect.objectContaining({
        method: 'GET',
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: 'manual',
      }));

      // Positive legacy evidence: 200 JSON object with current and no device_channel.
      request.mockResolvedValueOnce(jsonResponse({ current: '3.2.10' }));
      await expect(probeDeviceChannelVersion(request)).resolves.toEqual({ kind: 'legacy' });

      // Unknown device_channel values, missing current, non-object JSON, redirects, 503 never qualify as legacy.
      const redirected = jsonResponse({ current: '3.2.10' }, 200);
      Object.defineProperty(redirected, 'redirected', { value: true });

      for (const [response, expectedSwitched] of [
        [jsonResponse({ current: '3.2.11', device_channel: 0 }), true],
        [jsonResponse({ current: '3.2.11', device_channel: 2 }), true],
        [jsonResponse({ current: '3.2.11', device_channel: '1' }), true],
        [jsonResponse({ current: '3.2.11', device_channel: null }), true],
        [jsonResponse({ current: '3.2.11', device_channel: true }), true],
        [jsonResponse({ latest: '3.2.10' }), false],
        [jsonResponse(['not-an-object']), false],
        [new Response('null', { status: 200 }), false],
        [redirected, false],
        [jsonResponse({ ok: false, code: 'registry_unavailable' }, 503, { 'Retry-After': '30' }), false],
      ] as const) {
        request.mockResolvedValueOnce(response);
        const result = await probeDeviceChannelVersion(request);
        expect(result.kind).toBe('indeterminate');
        if (result.kind === 'indeterminate') {
          expect(Boolean(result.switched)).toBe(expectedSwitched);
        }
      }
    });

    it('coalesces shared probes, retries indeterminate on bounded backoff (2/5/15 s, Retry-After), re-probes unpinned legacy on reconnect, and preserves the v1 pin', async () => {
      vi.useFakeTimers();
      installIosBridge(async () => described, { device: 1 });
      const unsubscribe = subscribeDeviceChannelVersion(() => undefined);
      cleanups.push(unsubscribe);

      let resolveFirst!: (res: Response) => void;
      const request = vi.fn<DeviceLinkRequestFn>(
        () => new Promise<Response>((resolve) => { resolveFirst = resolve; }),
      );

      expect(getDeviceChannelVersionStatus()).toBe('pending');
      const p1 = ensureDeviceChannelVersion(request);
      const p2 = ensureDeviceChannelVersion(request);
      await Promise.resolve();
      expect(request).toHaveBeenCalledTimes(1);

      resolveFirst(jsonResponse({ ok: false }, 503, { 'Retry-After': '10' }));
      await expect(Promise.all([p1, p2])).resolves.toEqual([
        { kind: 'indeterminate', retryAfterMs: 10_000 },
        { kind: 'indeterminate', retryAfterMs: 10_000 },
      ]);
      expect(getDeviceChannelVersionStatus()).toBe('indeterminate');

      // Before Retry-After (10 s): another mount respects retryNotBefore and does not fire early.
      await vi.advanceTimersByTimeAsync(9_000);
      await ensureDeviceChannelVersion(request);
      expect(request).toHaveBeenCalledTimes(1);

      // Bounded automatic retries: Retry-After (10 s) -> 5 s -> 15 s -> stops after 3 auto retries (4 total calls).
      request.mockResolvedValue(jsonResponse({ ok: false }, 503));
      await vi.advanceTimersByTimeAsync(1_000);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(2);

      await vi.advanceTimersByTimeAsync(5_000);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(3);

      await vi.advanceTimersByTimeAsync(15_000);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(4);

      // No further automatic timers fire once the 3 automatic retries are spent.
      await vi.advanceTimersByTimeAsync(120_000);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(4);

      // Once retryNotBefore has passed, a new consumer mount re-probes and recovers to legacy.
      request.mockResolvedValueOnce(jsonResponse({ current: '3.2.10' }));
      await expect(ensureDeviceChannelVersion(request)).resolves.toEqual({ kind: 'legacy' });
      expect(request).toHaveBeenCalledTimes(5);
      expect(getDeviceChannelVersionStatus()).toBe('legacy');

      // On stream reconnect, an unpinned legacy cache re-probes and pins v1 when the instance switches.
      request.mockResolvedValueOnce(jsonResponse({ current: '3.2.11', device_channel: 1 }));
      await expect(reprobeDeviceChannelOnStreamReconnect(request)).resolves.toEqual({ kind: 'v1' });
      expect(request).toHaveBeenCalledTimes(6);
      expect(getDeviceChannelVersionStatus()).toBe('v1');

      // One-way v1 pin survives sign-out reset and never re-probes or falls back to legacy.
      forgetDeviceLinkAttempts();
      expect(getDeviceChannelVersionStatus()).toBe('v1');
      expect(reprobeDeviceChannelOnStreamReconnect(request)).toBeNull();
      await expect(requestDeviceChannelVersion(request)).resolves.toEqual({ kind: 'v1' });
      expect(request).toHaveBeenCalledTimes(6);
    });

    it('keeps cached legacy on failed re-probe (503, network error, redirect, missing current) and leaves only on device_channel', async () => {
      vi.useFakeTimers();
      installIosBridge(async () => described, { device: 1 });
      const changes: string[] = [];
      const unsubscribe = subscribeDeviceChannelVersion(() => {
        changes.push(getDeviceChannelVersionStatus());
      });
      cleanups.push(unsubscribe);

      const request = vi.fn<DeviceLinkRequestFn>();
      request.mockResolvedValueOnce(jsonResponse({ current: '3.2.10' }));
      await expect(ensureDeviceChannelVersion(request)).resolves.toEqual({ kind: 'legacy' });
      expect(getDeviceChannelVersionStatus()).toBe('legacy');
      expect(changes).toEqual(['legacy']);

      const redirected = jsonResponse({ current: '3.2.10' }, 200);
      Object.defineProperty(redirected, 'redirected', { value: true });

      // 503, network error, redirect, and 200 without current all keep `legacy` and arm no retry timers.
      request.mockResolvedValueOnce(jsonResponse({ error: 'down' }, 503));
      await expect(reprobeDeviceChannelOnStreamReconnect(request)).resolves.toEqual({ kind: 'legacy' });
      request.mockRejectedValueOnce(new TypeError('offline'));
      await expect(requestDeviceChannelVersion(request, undefined, { reprobeLegacy: true, scheduleAutoRetry: true })).resolves.toEqual({ kind: 'legacy' });
      request.mockResolvedValueOnce(redirected);
      await expect(reprobeDeviceChannelOnStreamReconnect(request)).resolves.toEqual({ kind: 'legacy' });
      request.mockResolvedValueOnce(jsonResponse({ latest: '3.2.10' }));
      await expect(reprobeDeviceChannelOnStreamReconnect(request)).resolves.toEqual({ kind: 'legacy' });

      expect(getDeviceChannelVersionStatus()).toBe('legacy');
      expect(changes).toEqual(['legacy']);
      const callsAfterFailures = request.mock.calls.length;
      await vi.advanceTimersByTimeAsync(60_000);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(callsAfterFailures);

      // Fresh 200 JSON carrying device_channel: 0 leaves `legacy` into `indeterminate` (switched, not ready).
      request.mockResolvedValueOnce(jsonResponse({ current: '3.2.11', device_channel: 0 }));
      await expect(reprobeDeviceChannelOnStreamReconnect(request)).resolves.toEqual({
        kind: 'indeterminate',
        retryAfterMs: null,
        switched: true,
      });
      expect(getDeviceChannelVersionStatus()).toBe('indeterminate');
      expect(changes).toEqual(['legacy', 'indeterminate']);
    });

    it('wakes an active v1-capable link session when a reconnect re-probe discovers device_channel: 1', async () => {
      let switched = false;
      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') return { state: 'linked', device_id: 'dev_1' };
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') {
          return switched
            ? jsonResponse({ current: '3.2.11', device_channel: 1 })
            : jsonResponse({ current: '3.2.10' });
        }
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      expect(getDeviceChannelVersionStatus()).toBe('legacy');
      expect(window.avibeDevice).toBeUndefined();
      expect(call).not.toHaveBeenCalledWith('device.linkChallenge', expect.anything());

      // Instance upgrades in place; workbench reconnect re-probe pins v1 and immediately resumes the link session.
      switched = true;
      await reprobeDeviceChannelOnStreamReconnect(request);
      await flushMicrotasks();

      expect(getDeviceChannelVersionStatus()).toBe('v1');
      expect(window.avibeDevice).toBeDefined();
      expect(call).toHaveBeenCalledWith('device.linkChallenge', {});
    });

    it('retries indeterminate /api/version under bounded backoff (honoring Retry-After) and links when v1 arrives', async () => {
      vi.useFakeTimers();
      let versionCalls = 0;
      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') return { state: 'linked', device_id: 'dev_1' };
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') {
          versionCalls += 1;
          if (versionCalls === 1) {
            return jsonResponse({ ok: false, code: 'registry_unavailable' }, 503, { 'Retry-After': '30' });
          }
          return jsonResponse({ current: '3.2.11', device_channel: 1 });
        }
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      // Indeterminate: no v1, no window.avibeDevice, no POST /api/devices/self, no health_binding.
      expect(versionCalls).toBe(1);
      expect(window.avibeDevice).toBeUndefined();
      expect(call).not.toHaveBeenCalled();

      // Before Retry-After (30s): does not retry yet.
      await vi.advanceTimersByTimeAsync(29_000);
      expect(versionCalls).toBe(1);

      // At 30s: retries /api/version, receives v1, installs window.avibeDevice, reports self, links.
      await vi.advanceTimersByTimeAsync(1_000);
      await flushMicrotasks();
      expect(versionCalls).toBe(2);
      expect(window.avibeDevice).toBeDefined();
      expect(call).toHaveBeenCalledWith('device.describe', {});
      expect(call).toHaveBeenCalledWith('device.linkChallenge', {});
    });

    it('retries indeterminate /api/version on 2/5/15s quick back-off, continues on the 30s tail while visible, and pauses while hidden until reactivation', async () => {
      vi.useFakeTimers();
      const request = vi.fn<DeviceLinkRequestFn>(async () => jsonResponse({ error: 'down' }, 503));
      installIosBridge(async () => described);

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(1);

      // 3 quick automatic retries: 2s, 5s, 15s -> 4 total calls.
      await vi.advanceTimersByTimeAsync(2_000);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(2);

      await vi.advanceTimersByTimeAsync(5_000);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(3);

      await vi.advanceTimersByTimeAsync(15_000);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(4);

      // Slow tail continues every 30s while visible (4 more calls over 120s -> 8 total).
      await vi.advanceTimersByTimeAsync(120_000);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(8);

      // While hidden, no tail timer fires; reactivation after the back-off makes a fresh attempt.
      Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true });
      document.dispatchEvent(new Event('visibilitychange'));
      await vi.advanceTimersByTimeAsync(60_000);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(8);

      Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
      document.dispatchEvent(new Event('visibilitychange'));
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(9);
    });

    it('carries the instance hint verbatim after all three back-offs, keeps reference stable, and clears when v1 arrives', async () => {
      vi.useFakeTimers();
      let ready = false;
      const hint = {
        en: 'Restart Avibe once to use phone features.',
        zh: '重启一次 Avibe，手机功能就能用了。',
      };
      installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') return { state: 'linked', device_id: 'dev_1' };
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') {
          if (ready) return jsonResponse({ current: '3.2.11', device_channel: 1 });
          return jsonResponse({
            current: '3.2.11',
            device_channel: 0,
            hint: { ...hint },
          }, 200, { 'Retry-After': '2' });
        }
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();
      // Three failures so far (attempts 1 to 3) are not "through the three back-offs": nothing is said.
      await vi.advanceTimersByTimeAsync(2_000);
      await flushMicrotasks();
      await vi.advanceTimersByTimeAsync(5_000);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(3);
      expect(getDeviceChannelRestartHint()).toBeNull();
      // The attempt after the 15 s back-off fails too: now the exact sentence pair is exposed.
      await vi.advanceTimersByTimeAsync(15_000);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(4);
      const firstHint = getDeviceChannelRestartHint();
      expect(firstHint).toEqual(hint);

      // A subsequent tail attempt returning the same hint text preserves referential stability.
      await vi.advanceTimersByTimeAsync(30_000);
      await flushMicrotasks();
      expect(getDeviceChannelRestartHint()).toBe(firstHint);

      // The instance becomes ready (one restart later): the link goes through and the notice goes away.
      ready = true;
      await vi.advanceTimersByTimeAsync(30_000);
      await flushMicrotasks();
      expect(getDeviceChannelRestartHint()).toBeNull();
    });

    it('ends the notice on an answered device_channel: 0 without the sentence, not on a dropped connection', async () => {
      vi.useFakeTimers();
      let mode: 'sentence' | 'dropped' | 'bare' = 'sentence';
      const lowSpaceHint = {
        en: 'Not enough disk space for phone features. Free up space, then restart Avibe once.',
        zh: '磁盘空间不足，手机功能暂时不可用。腾出空间后重启一次 Avibe。',
      };
      installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url !== '/api/version') throw new Error(`unexpected ${url}`);
        if (mode === 'dropped') return jsonResponse({ error: 'down' }, 503);
        return jsonResponse({
          current: '3.2.11',
          device_channel: 0,
          ...(mode === 'sentence' ? { hint: { ...lowSpaceHint } } : {}),
        });
      });
      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();
      for (const delay of [2_000, 5_000, 15_000]) {
        await vi.advanceTimersByTimeAsync(delay);
        await flushMicrotasks();
      }
      expect(getDeviceChannelRestartHint()).toEqual(lowSpaceHint);

      // The connection drops: nothing is known about the home, the notice stays.
      mode = 'dropped';
      await vi.advanceTimersByTimeAsync(30_000);
      await flushMicrotasks();
      expect(request.mock.calls.length).toBeGreaterThan(4);
      expect(getDeviceChannelRestartHint()).toEqual(lowSpaceHint);

      // After the restart the home answers 0 again, now without the sentence (it is starting): the notice ends.
      mode = 'bare';
      await vi.advanceTimersByTimeAsync(30_000);
      await flushMicrotasks();
      expect(getDeviceChannelRestartHint()).toBeNull();
    });

    it('never lights on a slow start or migration (bare device_channel: 0 longer than all back-offs and tail retries)', async () => {
      vi.useFakeTimers();
      installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 0 }, 200, { 'Retry-After': '2' });
        throw new Error(`unexpected ${url}`);
      });
      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();
      for (const delay of [2_000, 5_000, 15_000, 30_000, 30_000]) {
        await vi.advanceTimersByTimeAsync(delay);
        await flushMicrotasks();
      }
      expect(request).toHaveBeenCalledTimes(6);
      expect(getDeviceChannelRestartHint()).toBeNull();
    });

    it('rejects whitespace-only hint strings and trims padded valid hint strings', async () => {
      const request = vi.fn<DeviceLinkRequestFn>();

      for (const badHint of [
        { en: '   ', zh: '重启一次 Avibe，手机功能就能用了。' },
        { en: 'Restart Avibe once to use phone features.', zh: '\t\n ' },
        { en: '  ', zh: '  ' },
      ]) {
        request.mockResolvedValueOnce(jsonResponse({
          current: '3.2.11',
          device_channel: 0,
          hint: badHint,
        }));
        await expect(probeDeviceChannelVersion(request)).resolves.toEqual({
          kind: 'indeterminate',
          retryAfterMs: null,
          switched: true,
        });
      }

      request.mockResolvedValueOnce(jsonResponse({
        current: '3.2.11',
        device_channel: 0,
        hint: {
          en: '  Restart Avibe once to use phone features.  ',
          zh: ' \n重启一次 Avibe，手机功能就能用了。\t ',
        },
      }));
      await expect(probeDeviceChannelVersion(request)).resolves.toEqual({
        kind: 'indeterminate',
        retryAfterMs: null,
        switched: true,
        restartHint: {
          en: 'Restart Avibe once to use phone features.',
          zh: '重启一次 Avibe，手机功能就能用了。',
        },
      });
    });

    it('delegates to released legacy reportNativeDevice (with reactivation retry) on positive legacy evidence', async () => {
      let allowDescribe = false;
      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') {
          if (!allowDescribe) throw { code: 'forbidden', message: 'settling account' };
          return { ...described, health_binding_ticket: TICKET_1 };
        }
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.10' });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      // Refused while App settled account: no v1 calls, no window.avibeDevice, nothing posted yet.
      expect(window.avibeDevice).toBeUndefined();
      expect(call).toHaveBeenCalledWith('device.describe', { health_binding: true });
      expect(call).not.toHaveBeenCalledWith('device.linkChallenge', expect.anything());
      expect(request.mock.calls.filter(([url]) => url === '/api/devices/self')).toHaveLength(0);

      // Reactivation retries the released reportNativeDevice flow without re-probing /api/version.
      allowDescribe = true;
      triggerPageReactivation();
      await flushMicrotasks();

      expect(request.mock.calls.filter(([url]) => url === '/api/version')).toHaveLength(1);
      const selfPosts = request.mock.calls.filter(([url]) => url === '/api/devices/self');
      expect(selfPosts).toHaveLength(1);
      expect(JSON.parse(String(selfPosts[0]?.[1]?.body))).toEqual({
        ...described,
        health_binding_ticket: TICKET_1,
      });
      expect(window.avibeDevice).toBeUndefined();
    });

    it('pins v1 per bridge object across remounts without persistence and never falls back after failure', async () => {
      vi.useFakeTimers();
      const setItemSpy = vi.spyOn(Storage.prototype, 'setItem');
      let challengeAttempts = 0;
      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          challengeAttempts += 1;
          if (challengeAttempts === 1) return { state: 'unavailable', reason: 'keychain_locked' };
          return { state: 'linked', device_id: 'dev_1' };
        }
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        throw new Error(`unexpected ${url}`);
      });

      // First mount: probes /api/version once, pins v1, challenge fails with unavailable.
      const stop1 = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      await flushMicrotasks();
      expect(request.mock.calls.filter(([u]) => u === '/api/version')).toHaveLength(1);
      expect(window.avibeDevice).toBeDefined();
      expect(setItemSpy).not.toHaveBeenCalled();

      // Unmount (e.g. setupShell -> AppShell remount): removes window.avibeDevice.
      stop1();
      expect(window.avibeDevice).toBeUndefined();

      // Remount on same bridge object: restores window.avibeDevice immediately, does NOT re-probe /api/version,
      // never falls back to health_binding, and completes when backoff timer fires.
      const stop2 = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop2);
      expect(window.avibeDevice).toBeDefined();
      await vi.advanceTimersByTimeAsync(2_000);
      await flushMicrotasks();

      expect(request.mock.calls.filter(([u]) => u === '/api/version')).toHaveLength(1);
      expect(call).not.toHaveBeenCalledWith('device.describe', { health_binding: true });
      expect(challengeAttempts).toBe(2);
      expect(setItemSpy).not.toHaveBeenCalled();
    });
  });

  describe('Rows 3 & 4: self-report gate, challenge, issue, and redeem', () => {
    it('requires actual 200 {ok:true} from POST /api/devices/self before calling device.linkChallenge', async () => {
      vi.useFakeTimers();
      let selfCalls = 0;
      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') return { state: 'linked', device_id: 'dev_1' };
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') {
          selfCalls += 1;
          return selfCalls === 1
            ? jsonResponse({ ok: false }, 200)
            : jsonResponse({ ok: true }, 200);
        }
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      expect(selfCalls).toBe(1);
      expect(call).not.toHaveBeenCalledWith('device.linkChallenge', expect.anything());

      // Backoff retry succeeds with 200 {ok:true}, then runs linkChallenge({}).
      await vi.advanceTimersByTimeAsync(2_000);
      await flushMicrotasks();
      expect(selfCalls).toBe(2);
      expect(call).toHaveBeenCalledWith('device.linkChallenge', {});
    });

    it('finishes with no issue call when device.linkChallenge answers linked', async () => {
      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') return { state: 'linked', device_id: 'dev_1' };
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      expect(request.mock.calls.filter(([u]) => u === '/api/devices/self/link')).toHaveLength(0);
      expect(call).not.toHaveBeenCalledWith('device.linkRedeem', expect.anything());

      // Reactivation after linked does not issue another challenge.
      triggerPageReactivation();
      await flushMicrotasks();
      expect(call.mock.calls.filter(([m]) => m === 'device.linkChallenge')).toHaveLength(1);
    });

    it('forwards only {challenge} without mode on initial link and redeems exact attempt/code', async () => {
      const { call } = installIosBridge(async (method, params) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 };
        }
        if (method === 'device.linkRedeem') {
          expect(params).toEqual({ attempt: ATTEMPT_1, code: CODE_1 });
          return { state: 'linked', device_id: 'dev_1' };
        }
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url, init) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') {
          expect(init?.credentials).toBe('same-origin');
          expect(init?.cache).toBe('no-store');
          expect(init?.redirect).toBe('manual');
          expect(JSON.parse(String(init?.body))).toEqual({ challenge: CHALLENGE_1 });
          return jsonResponse({ code: CODE_1, expires_at: EXPIRES_AT });
        }
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      expect(call).toHaveBeenCalledWith('device.linkRedeem', { attempt: ATTEMPT_1, code: CODE_1 });
    });

    it('forwards {challenge, mode: "rotate"} only when native supplies mode: "rotate"', async () => {
      const issueBodies: unknown[] = [];
      installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1, mode: 'rotate' };
        }
        if (method === 'device.linkRedeem') return { state: 'linked', device_id: 'dev_1' };
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url, init) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') {
          issueBodies.push(JSON.parse(String(init?.body)));
          return jsonResponse({ code: CODE_1, expires_at: EXPIRES_AT });
        }
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      expect(issueBodies).toEqual([{ challenge: CHALLENGE_1, mode: 'rotate' }]);
    });

    it('rejects malformed challenge or issue response and never calls device.linkRedeem', async () => {
      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 };
        }
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') {
          // Malformed code (not 43 chars)
          return jsonResponse({ code: 'short', expires_at: EXPIRES_AT });
        }
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      expect(call).not.toHaveBeenCalledWith('device.linkRedeem', expect.anything());
    });
  });

  describe('Row 5: link_exists, document-wide link_changed counter, and backend failure/backoff shapes', () => {
    it('stops terminally on 409 link_exists from issue (no redeem, no backoff retry, no reactivation retry)', async () => {
      vi.useFakeTimers();
      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 };
        }
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') return jsonResponse({ ok: false, code: 'link_exists' }, 409);
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      expect(call).not.toHaveBeenCalledWith('device.linkRedeem', expect.anything());
      await vi.advanceTimersByTimeAsync(60_000);
      triggerPageReactivation();
      await flushMicrotasks();

      expect(call.mock.calls.filter(([m]) => m === 'device.linkChallenge')).toHaveLength(1);
    });

    it('stops terminally on native failed/link_exists from redeem (no retry on reactivation)', async () => {
      vi.useFakeTimers();
      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 };
        }
        if (method === 'device.linkRedeem') return { state: 'failed', reason: 'link_exists' };
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') return jsonResponse({ code: CODE_1, expires_at: EXPIRES_AT });
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      await vi.advanceTimersByTimeAsync(60_000);
      triggerPageReactivation();
      await flushMicrotasks();

      expect(call.mock.calls.filter(([m]) => m === 'device.linkChallenge')).toHaveLength(1);
      expect(call.mock.calls.filter(([m]) => m === 'device.linkRedeem')).toHaveLength(1);
    });

    it('retries once immediately on first link_changed, backs off on second, keeps document-wide counter across retries, and resets only on non-link_changed', async () => {
      vi.useFakeTimers();
      let challengeIdx = 0;
      const challenges = [
        { attempt: ATTEMPT_1, challenge: CHALLENGE_1, code: CODE_1 },
        { attempt: ATTEMPT_2, challenge: CHALLENGE_2, code: CODE_2 },
        { attempt: ATTEMPT_3, challenge: CHALLENGE_3, code: CODE_3 },
        { attempt: ATTEMPT_1, challenge: CHALLENGE_1, code: CODE_1 },
        { attempt: ATTEMPT_2, challenge: CHALLENGE_2, code: CODE_2 },
        { attempt: ATTEMPT_3, challenge: CHALLENGE_3, code: CODE_3 },
      ];
      // Sequence of redeem outcomes:
      // #1 link_changed -> immediate retry (#2)
      // #2 link_changed -> stops (no immediate #3), backs off 2s
      // #3 (after 2s backoff) link_changed -> STILL no immediate retry (consecutiveLinkChanged === 3)!
      // #4 (after 5s backoff) unavailable -> non-link_changed outcome resets consecutiveLinkChanged to 0!
      // #5 (after 15s backoff) link_changed -> consecutiveLinkChanged becomes 1 -> gets 1 immediate retry (#6)!
      // #6 linked -> done!
      const redeemOutcomes = [
        { state: 'failed', reason: 'link_changed' },
        { state: 'failed', reason: 'link_changed' },
        { state: 'failed', reason: 'link_changed' },
        { state: 'failed', reason: 'unavailable' },
        { state: 'failed', reason: 'link_changed' },
        { state: 'linked', device_id: 'dev_1' },
      ];
      let redeemIdx = 0;

      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          const item = challenges[challengeIdx++]!;
          return { state: 'challenge', attempt: item.attempt, challenge: item.challenge };
        }
        if (method === 'device.linkRedeem') {
          return redeemOutcomes[redeemIdx++]!;
        }
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') {
          const item = challenges[challengeIdx - 1]!;
          return jsonResponse({ code: item.code, expires_at: EXPIRES_AT });
        }
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      // #1 -> immediate #2 -> stops after 2 consecutive link_changed (no immediate #3!).
      expect(challengeIdx).toBe(2);
      expect(redeemIdx).toBe(2);
      expect(call).toHaveBeenNthCalledWith(3, 'device.linkRedeem', { attempt: ATTEMPT_1, code: CODE_1 });
      expect(call).toHaveBeenNthCalledWith(5, 'device.linkRedeem', { attempt: ATTEMPT_2, code: CODE_2 });

      // Backoff retry #1 (2s): gets #3 link_changed -> MUST NOT do an immediate re-challenge!
      await vi.advanceTimersByTimeAsync(2_000);
      await flushMicrotasks();
      expect(challengeIdx).toBe(3);
      expect(redeemIdx).toBe(3);

      // Backoff retry #2 (5s): gets #4 unavailable -> resets consecutiveLinkChanged to 0.
      await vi.advanceTimersByTimeAsync(5_000);
      await flushMicrotasks();
      expect(challengeIdx).toBe(4);
      expect(redeemIdx).toBe(4);

      // Backoff retry #3 (15s): gets #5 link_changed -> now gets 1 immediate fresh challenge (#6) -> linked!
      await vi.advanceTimersByTimeAsync(15_000);
      await flushMicrotasks();
      expect(challengeIdx).toBe(6);
      expect(redeemIdx).toBe(6);
    });

    it('handles backend failure shapes: 503 Retry-After: 30, 429 without Retry-After, 409 credential_reused, and native retry_after', async () => {
      vi.useFakeTimers();
      let issueCalls = 0;
      let redeemCalls = 0;
      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 };
        }
        if (method === 'device.linkRedeem') {
          redeemCalls += 1;
          if (redeemCalls === 1) return { state: 'failed', reason: 'throttled', retry_after: 45 };
          return { state: 'linked', device_id: 'dev_1' };
        }
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') {
          issueCalls += 1;
          if (issueCalls === 1) {
            return jsonResponse({ ok: false, code: 'registry_unavailable' }, 503, { 'Retry-After': '30' });
          }
          if (issueCalls === 2) {
            return jsonResponse({ ok: false, code: 'link_rate_limited' }, 429);
          }
          if (issueCalls === 3) {
            return jsonResponse({ ok: false, code: 'credential_reused' }, 409);
          }
          return jsonResponse({ code: CODE_1, expires_at: EXPIRES_AT });
        }
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      // 1) 503 with Retry-After: 30 -> waits full 30s.
      expect(issueCalls).toBe(1);
      await vi.advanceTimersByTimeAsync(29_000);
      expect(issueCalls).toBe(1);
      await vi.advanceTimersByTimeAsync(1_000);
      await flushMicrotasks();

      // 2) 429 link_rate_limited without Retry-After -> waits throttle backoff (15s).
      expect(issueCalls).toBe(2);
      await vi.advanceTimersByTimeAsync(14_000);
      expect(issueCalls).toBe(2);
      await vi.advanceTimersByTimeAsync(1_000);
      await flushMicrotasks();

      // 3) 409 credential_reused -> ordinary failure under backoff (15s for 3rd auto retry), not terminal.
      expect(issueCalls).toBe(3);
      await vi.advanceTimersByTimeAsync(15_000);
      await flushMicrotasks();

      // 4) Redeem throttled with native retry_after: 45 -> automatic retries exhausted (3),
      // reactivation before 45s is ignored, reactivation at 45s starts fresh challenge and links!
      expect(issueCalls).toBe(4);
      expect(redeemCalls).toBe(1);
      await vi.advanceTimersByTimeAsync(44_000);
      triggerPageReactivation();
      await flushMicrotasks();
      expect(redeemCalls).toBe(1);

      await vi.advanceTimersByTimeAsync(1_000);
      triggerPageReactivation();
      await flushMicrotasks();
      expect(redeemCalls).toBe(2);
      // Fresh challenge was called for the reactivation attempt (never reusing a spent attempt).
      expect(call.mock.calls.filter(([m]) => m === 'device.linkChallenge')).toHaveLength(5);
    });
  });

  describe('Row 6: Health approval bridge (window.avibeDevice.healthApproval)', () => {
    it('does NOT expose window.avibeDevice when capabilities.deviceHealthApproval !== 1', async () => {
      installIosBridge(
        async (method) => (method === 'device.describe' ? described : { state: 'linked', device_id: 'dev_1' }),
        { device: 1, deviceLink: 1 }, // no deviceHealthApproval
      );
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      expect(window.avibeDevice).toBeUndefined();
    });

    it('installs non-writable non-enumerable window.avibeDevice, forwards verbatim metrics, handles 200 / 409 source_changed / others, and tears down safely', async () => {
      installIosBridge(async (method) => (
        method === 'device.describe' ? described : { state: 'linked', device_id: 'dev_1' }
      ));
      const approvalBodies: unknown[] = [];
      const request = vi.fn<DeviceLinkRequestFn>(async (url, init) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/health-approval') {
          expect(init?.credentials).toBe('same-origin');
          expect(init?.cache).toBe('no-store');
          expect(init?.redirect).toBe('manual');
          approvalBodies.push(JSON.parse(String(init?.body)));
          const n = approvalBodies.length;
          if (n === 1) return jsonResponse({ approval: APPROVAL_1, expires_at: EXPIRES_AT }, 200);
          if (n === 2) return jsonResponse({ ok: false, code: 'source_changed' }, 409);
          if (n === 3) return jsonResponse({ ok: false, code: 'link_exists' }, 409);
          if (n === 4) return jsonResponse({ code: 'source_changed' }, 409); // missing ok:false
          if (n === 5) return jsonResponse({ approval: APPROVAL_1, expires_at: EXPIRES_AT, extra: 1 }, 200);
          return jsonResponse({ ok: false, code: 'instance_not_eligible' }, 403);
        }
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      await flushMicrotasks();

      const desc = Object.getOwnPropertyDescriptor(window, 'avibeDevice');
      expect(desc?.configurable).toBe(true);
      expect(desc?.enumerable).toBe(false);
      expect(desc?.writable).toBe(false);
      expect(Object.isFrozen(window.avibeDevice)).toBe(true);

      const api = window.avibeDevice!;
      // Verbatim metrics order + duplicates preserved (no dedupe, no normalisation).
      const verbatimMetrics = ['sleep', 'steps', 'sleep', 'Heart_Rate'];
      await expect(api.healthApproval({
        id: 'dreq_0123456789abcdef0123456789abcdef',
        metrics: verbatimMetrics,
        display_id: DISPLAY_ID_1,
      })).resolves.toEqual({ approval: APPROVAL_1, expires_at: EXPIRES_AT });
      expect(approvalBodies[0]).toEqual({
        id: 'dreq_0123456789abcdef0123456789abcdef',
        metrics: ['sleep', 'steps', 'sleep', 'Heart_Rate'],
        display_id: DISPLAY_ID_1,
      });

      // Exact 409 {ok:false, code:"source_changed"} -> exact {error:"source_changed"}.
      await expect(api.healthApproval({
        id: 'dreq_0123456789abcdef0123456789abcdef',
        metrics: ['steps'],
        display_id: DISPLAY_ID_1,
      })).resolves.toEqual({ error: 'source_changed' });

      // Other 409 / missing ok:false / 200 with extra key / 403 -> null.
      for (let i = 0; i < 4; i += 1) {
        await expect(api.healthApproval({
          id: 'dreq_0123456789abcdef0123456789abcdef',
          metrics: ['steps'],
          display_id: DISPLAY_ID_1,
        })).resolves.toBeNull();
      }

      // Rejects extra fields (lease_token, device_id, name), bad display_id, empty metrics without hitting network.
      const beforeInvalid = approvalBodies.length;
      for (const bad of [
        { id: 'dreq_1', metrics: ['steps'], display_id: DISPLAY_ID_1, lease_token: 'secret' },
        { id: 'dreq_1', metrics: ['steps'], display_id: DISPLAY_ID_1, device_id: 'dev_1' },
        { id: 'dreq_1', metrics: ['steps'], display_id: 'NOT-32-HEX' },
        { id: 'dreq_1', metrics: [], display_id: DISPLAY_ID_1 },
        null,
      ]) {
        await expect(api.healthApproval(bad)).resolves.toBeNull();
      }
      expect(approvalBodies).toHaveLength(beforeInvalid);

      // Teardown deletes window.avibeDevice when it is still the installed object.
      stop();
      expect(window.avibeDevice).toBeUndefined();

      // Teardown does NOT delete window.avibeDevice if another object replaced it.
      const stop2 = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      const foreign = Object.freeze({ healthApproval: async () => null });
      Object.defineProperty(window, 'avibeDevice', {
        value: foreign,
        configurable: true,
        enumerable: false,
        writable: false,
      });
      stop2();
      expect(window.avibeDevice).toBe(foreign);
    });
  });

  describe('Secrets, navigation, bfcache, native deadlines, and sign-out fencing', () => {
    it('never logs, stores, or puts challenges, codes, or approvals in URLs or history state', async () => {
      const logSpy = vi.spyOn(console, 'log').mockImplementation(() => undefined);
      const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
      const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => undefined);
      const infoSpy = vi.spyOn(console, 'info').mockImplementation(() => undefined);
      const debugSpy = vi.spyOn(console, 'debug').mockImplementation(() => undefined);
      const storageSetSpy = vi.spyOn(Storage.prototype, 'setItem');

      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 };
        }
        if (method === 'device.linkRedeem') return { state: 'linked', device_id: 'dev_1' };
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') return jsonResponse({ code: CODE_1, expires_at: EXPIRES_AT });
        if (url === '/api/devices/self/health-approval') {
          return jsonResponse({ approval: APPROVAL_1, expires_at: EXPIRES_AT });
        }
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      expect(call).toHaveBeenCalledWith('device.linkRedeem', { attempt: ATTEMPT_1, code: CODE_1 });
      const approvalAnswer = await window.avibeDevice!.healthApproval({
        id: 'dreq_0123456789abcdef0123456789abcdef',
        metrics: ['steps'],
        display_id: DISPLAY_ID_1,
      });
      expect(approvalAnswer).toEqual({ approval: APPROVAL_1, expires_at: EXPIRES_AT });

      for (const spy of [logSpy, warnSpy, errorSpy, infoSpy, debugSpy, storageSetSpy]) {
        expect(spy).not.toHaveBeenCalled();
      }
      const secrets = [CHALLENGE_1, CODE_1, APPROVAL_1];
      const requestedUrls = request.mock.calls.map(([url]) => String(url));
      const historyState = JSON.stringify(window.history.state ?? null);
      for (const secret of secrets) {
        expect(window.location.href).not.toContain(secret);
        expect(historyState).not.toContain(secret);
        for (const url of requestedUrls) {
          expect(url).not.toContain(secret);
        }
      }
    });

    it('keeps the session alive on beforeunload (downloads / cancelled unloads)', async () => {
      installIosBridge(async (method) => (
        method === 'device.describe' ? described : { state: 'linked', device_id: 'dev_1' }
      ));
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/health-approval') {
          return jsonResponse({ approval: APPROVAL_1, expires_at: EXPIRES_AT });
        }
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();
      expect(window.avibeDevice).toBeDefined();

      window.dispatchEvent(new Event('beforeunload'));
      expect(window.avibeDevice).toBeDefined();
      await expect(window.avibeDevice!.healthApproval({
        id: 'dreq_0123456789abcdef0123456789abcdef',
        metrics: ['steps'],
        display_id: DISPLAY_ID_1,
      })).resolves.toEqual({ approval: APPROVAL_1, expires_at: EXPIRES_AT });
    });

    it('fences on pagehide and starts a fresh fenced session on bfcache pageshow(persisted), unless signed out', async () => {
      let resolveIssue!: (response: Response) => void;
      let resolveApproval!: (response: Response) => void;
      let challengeCount = 0;
      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          challengeCount += 1;
          if (challengeCount === 1) {
            return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 };
          }
          return { state: 'challenge', attempt: ATTEMPT_2, challenge: CHALLENGE_2 };
        }
        if (method === 'device.linkRedeem') {
          return { state: 'linked', device_id: 'dev_1' };
        }
        throw new Error(`unexpected ${method}`);
      });
      let issueCalls = 0;
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') {
          issueCalls += 1;
          if (issueCalls === 1) {
            return new Promise<Response>((resolve) => { resolveIssue = resolve; });
          }
          return jsonResponse({ code: CODE_2, expires_at: EXPIRES_AT });
        }
        if (url === '/api/devices/self/health-approval') {
          return new Promise<Response>((resolve) => { resolveApproval = resolve; });
        }
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      const pendingApproval = window.avibeDevice!.healthApproval({
        id: 'dreq_0123456789abcdef0123456789abcdef',
        metrics: ['steps'],
        display_id: DISPLAY_ID_1,
      });
      await flushMicrotasks();

      // Navigation away via pagehide immediately removes window.avibeDevice and fences in-flight awaits.
      window.dispatchEvent(new Event('pagehide'));
      expect(window.avibeDevice).toBeUndefined();

      // Late responses arrive after pagehide: neither redeem nor approval may answer the old document.
      resolveIssue(jsonResponse({ code: CODE_1, expires_at: EXPIRES_AT }));
      resolveApproval(jsonResponse({ approval: APPROVAL_1, expires_at: EXPIRES_AT }));
      await flushMicrotasks();

      expect(call).not.toHaveBeenCalledWith('device.linkRedeem', expect.anything());
      await expect(pendingApproval).resolves.toBeNull();

      // Non-persisted pageshow does nothing.
      const nonPersisted = new Event('pageshow') as PageTransitionEvent;
      Object.defineProperty(nonPersisted, 'persisted', { value: false });
      window.dispatchEvent(nonPersisted);
      expect(window.avibeDevice).toBeUndefined();

      // Back-forward cache restore (pageshow with persisted: true) starts a fresh fenced session
      // without re-probing /api/version, restores window.avibeDevice, and completes linking.
      const persisted = new Event('pageshow') as PageTransitionEvent;
      Object.defineProperty(persisted, 'persisted', { value: true });
      window.dispatchEvent(persisted);
      expect(window.avibeDevice).toBeDefined();
      await flushMicrotasks();

      expect(request.mock.calls.filter(([u]) => u === '/api/version')).toHaveLength(1);
      expect(call).toHaveBeenCalledWith('device.linkRedeem', { attempt: ATTEMPT_2, code: CODE_2 });

      // If sign-out happens while suspended in bfcache, pageshow(persisted) must NOT revive the session.
      window.dispatchEvent(new Event('pagehide'));
      expect(window.avibeDevice).toBeUndefined();
      bumpSignOutGeneration();
      window.dispatchEvent(persisted);
      expect(window.avibeDevice).toBeUndefined();
    });

    it('ignores late native device.linkChallenge and device.linkRedeem answers after dispose / sign-out', async () => {
      let resolveChallenge!: (value: unknown) => void;
      const { call: call1 } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          return new Promise((resolve) => { resolveChallenge = resolve; });
        }
        throw new Error(`unexpected ${method}`);
      });
      const request1 = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') return jsonResponse({ code: CODE_1, expires_at: EXPIRES_AT });
        throw new Error(`unexpected ${url}`);
      });

      const stop1 = startDeviceLinkSession({ request: request1, principal: 'remote:sub_1' });
      cleanups.push(stop1);
      await flushMicrotasks();
      expect(call1).toHaveBeenCalledWith('device.linkChallenge', {});

      // Dispose via sign-out before native answers linkChallenge; late resolution must NOT POST /api/devices/self/link.
      window.dispatchEvent(new CustomEvent('avibe.remote-auth-state', {
        detail: { state: 'login_required' },
      }));
      resolveChallenge({ state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 });
      await flushMicrotasks();
      expect(request1.mock.calls.filter(([u]) => u === '/api/devices/self/link')).toHaveLength(0);

      // Late device.linkRedeem answer after sign-out must not mark a new session linked or trigger follow-up challenges.
      stop1();
      removeIosBridge();
      let resolveRedeem!: (value: unknown) => void;
      let challengeCalls = 0;
      installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          challengeCalls += 1;
          return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 };
        }
        if (method === 'device.linkRedeem') {
          return new Promise((resolve) => { resolveRedeem = resolve; });
        }
        throw new Error(`unexpected ${method}`);
      });
      const request2 = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') return jsonResponse({ code: CODE_1, expires_at: EXPIRES_AT });
        throw new Error(`unexpected ${url}`);
      });

      const stop2 = startDeviceLinkSession({ request: request2, principal: 'remote:sub_1' });
      cleanups.push(stop2);
      await flushMicrotasks();
      expect(challengeCalls).toBe(1);

      window.dispatchEvent(new Event('pagehide'));
      resolveRedeem({ state: 'failed', reason: 'link_changed' });
      await flushMicrotasks();
      // Must NOT trigger an immediate retry challenge after pagehide!
      expect(challengeCalls).toBe(1);
    });

    it('bounds silent native awaits at 30s and retries with a fresh challenge without reusing the timed-out attempt', async () => {
      vi.useFakeTimers();
      let challengeCalls = 0;
      let redeemCalls = 0;
      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          challengeCalls += 1;
          if (challengeCalls === 1) {
            return new Promise(() => undefined); // hung challenge
          }
          if (challengeCalls === 2) {
            return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 };
          }
          // After redeem timed out (may have been spent by native), fresh challenge answers linked.
          return { state: 'linked', device_id: 'dev_1' };
        }
        if (method === 'device.linkRedeem') {
          redeemCalls += 1;
          return new Promise(() => undefined); // hung redeem
        }
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') return jsonResponse({ code: CODE_1, expires_at: EXPIRES_AT });
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();
      expect(challengeCalls).toBe(1);

      // 30s native deadline ends hung challenge, then 2s backoff starts challenge #2 -> hung redeem.
      await vi.advanceTimersByTimeAsync(30_000);
      await flushMicrotasks();
      await vi.advanceTimersByTimeAsync(2_000);
      await flushMicrotasks();
      expect(challengeCalls).toBe(2);
      expect(redeemCalls).toBe(1);

      // 30s native deadline ends hung redeem, then 5s backoff starts fresh challenge #3 (never reuses ATTEMPT_1/CODE_1).
      await vi.advanceTimersByTimeAsync(30_000);
      await flushMicrotasks();
      await vi.advanceTimersByTimeAsync(5_000);
      await flushMicrotasks();
      expect(challengeCalls).toBe(3);
      expect(redeemCalls).toBe(1);
      expect(call.mock.calls.filter(([m]) => m === 'device.linkRedeem')).toHaveLength(1);
    });

    it('tears down immediately on principal change, sign-out generation change (storage event), and remote auth loss', async () => {
      installIosBridge(async (method) => (
        method === 'device.describe' ? described : { state: 'linked', device_id: 'dev_1' }
      ));
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        throw new Error(`unexpected ${url}`);
      });

      // Principal change via subscribeLocalSnapshotPrincipal immediately tears down and removes window.avibeDevice.
      const stopPrincipal = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stopPrincipal);
      await flushMicrotasks();
      expect(window.avibeDevice).toBeDefined();

      // Composite homeMark\0principal for the SAME principal keeps device-link alive.
      setLocalSnapshotPrincipal('hm1.homeA\u0000remote:sub_1');
      expect(window.avibeDevice).toBeDefined();

      // Switching homes for the same principal tears down immediately.
      setLocalSnapshotPrincipal('hm1.homeB\u0000remote:sub_1');
      expect(window.avibeDevice).toBeUndefined();

      // Switching principals on the same home also tears down immediately.
      const stopSameHome = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stopSameHome);
      await flushMicrotasks();
      expect(window.avibeDevice).toBeDefined();

      setLocalSnapshotPrincipal('hm1.homeB\u0000remote:sub_2');
      expect(window.avibeDevice).toBeUndefined();

      // Cross-tab sign-out bumps sign-out generation and dispatches storage event.
      setLocalSnapshotPrincipal('remote:sub_2');
      const stop1 = startDeviceLinkSession({ request, principal: 'remote:sub_2' });
      cleanups.push(stop1);
      await flushMicrotasks();
      expect(window.avibeDevice).toBeDefined();

      bumpSignOutGeneration();
      window.dispatchEvent(new StorageEvent('storage', { key: SIGN_OUT_GENERATION_KEY }));
      expect(window.avibeDevice).toBeUndefined();

      // Remote auth state 'login_required' also tears down immediately.
      const stop2 = startDeviceLinkSession({ request, principal: 'remote:sub_2' });
      cleanups.push(stop2);
      await flushMicrotasks();
      expect(window.avibeDevice).toBeDefined();

      window.dispatchEvent(new CustomEvent('avibe.remote-auth-state', {
        detail: { state: 'login_required' },
      }));
      expect(window.avibeDevice).toBeUndefined();
    });
  });

  describe('Slow retry tail and non-retryable native refusals', () => {
    it.each([
      [
        'native forbidden rejection',
        () => Promise.reject({ code: 'forbidden', message: 'settling account' }),
      ],
      [
        'native unavailable (keychain_locked) answer',
        () => Promise.resolve({ state: 'unavailable', reason: 'keychain_locked' }),
      ],
      [
        'native busy rejection',
        () => Promise.reject({ code: 'busy', message: 'link in progress' }),
      ],
    ])(
      'redeems without reactivation after 60s of %s and makes no instance calls while refused',
      async (_label, makeRefusal) => {
        vi.useFakeTimers();
        const startedAt = Date.now();
        let challengeCalls = 0;
        const { call } = installIosBridge(async (method) => {
          if (method === 'device.describe') return described;
          if (method === 'device.linkChallenge') {
            challengeCalls += 1;
            if (Date.now() - startedAt < 60_000) {
              return makeRefusal();
            }
            return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 };
          }
          if (method === 'device.linkRedeem') {
            return { state: 'linked', device_id: 'dev_1' };
          }
          throw new Error(`unexpected ${method}`);
        });
        const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
          if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
          if (url === '/api/devices/self') return jsonResponse({ ok: true });
          if (url === '/api/devices/self/link') return jsonResponse({ code: CODE_1, expires_at: EXPIRES_AT });
          throw new Error(`unexpected ${url}`);
        });

        const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
        cleanups.push(stop);
        await flushMicrotasks();

        // Initial version + self report only; challenge refusal stops before /api/devices/self/link.
        expect(challengeCalls).toBe(1);
        expect(request).toHaveBeenCalledTimes(2);
        expect(request.mock.calls.filter(([u]) => u === '/api/devices/self/link')).toHaveLength(0);

        // Quick retries at 2s, 5s, 15s (t=22s) and first 30s tail retry (t=52s) are still < 60s:
        // still refused, and zero additional requests reach the instance.
        await vi.advanceTimersByTimeAsync(52_000);
        await flushMicrotasks();
        expect(challengeCalls).toBe(5);
        expect(request).toHaveBeenCalledTimes(2);
        expect(call).not.toHaveBeenCalledWith('device.linkRedeem', expect.anything());

        // Second 30s tail retry at t=82s (>= 60s): shell answers challenge and link redeems with no reactivation.
        await vi.advanceTimersByTimeAsync(30_000);
        await flushMicrotasks();
        expect(challengeCalls).toBe(6);
        expect(request.mock.calls.filter(([u]) => u === '/api/devices/self/link')).toHaveLength(1);
        expect(call).toHaveBeenCalledWith('device.linkRedeem', { attempt: ATTEMPT_1, code: CODE_1 });

        // Once linked, advancing 10 minutes triggers no further attempts.
        await vi.advanceTimersByTimeAsync(600_000);
        await flushMicrotasks();
        expect(challengeCalls).toBe(6);
      },
    );

    it('keeps quick back-off delays at 2s, 5s, 15s and runs fourth and later retries every 30s with no instance traffic while refused', async () => {
      vi.useFakeTimers();
      let challengeCalls = 0;
      installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          challengeCalls += 1;
          throw { code: 'forbidden', message: 'not ready' };
        }
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();
      expect(challengeCalls).toBe(1);
      expect(request).toHaveBeenCalledTimes(2);

      // Quick delays: 2s, 5s, 15s, then 30s tail indefinitely.
      for (const [delayMs, expectedCount] of [
        [2_000, 2],
        [5_000, 3],
        [15_000, 4],
        [30_000, 5],
        [30_000, 6],
        [30_000, 7],
      ] as const) {
        await vi.advanceTimersByTimeAsync(delayMs - 1);
        await flushMicrotasks();
        expect(challengeCalls).toBe(expectedCount - 1);

        await vi.advanceTimersByTimeAsync(1);
        await flushMicrotasks();
        expect(challengeCalls).toBe(expectedCount);
      }

      // No instance calls occurred during any of the refused retries.
      expect(request).toHaveBeenCalledTimes(2);
    });

    it('makes no attempts while hidden and resumes on reactivation (continuing the tail if still refused)', async () => {
      vi.useFakeTimers();
      let allowChallenge = false;
      let challengeCalls = 0;
      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          challengeCalls += 1;
          if (!allowChallenge) throw { code: 'forbidden', message: 'not ready' };
          return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 };
        }
        if (method === 'device.linkRedeem') return { state: 'linked', device_id: 'dev_1' };
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') return jsonResponse({ code: CODE_1, expires_at: EXPIRES_AT });
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      // Advance through quick retries into the slow tail (4 calls at t=22s, 30s timer armed for t=52s).
      await vi.advanceTimersByTimeAsync(22_000);
      await flushMicrotasks();
      expect(challengeCalls).toBe(4);

      // Hide document: armed timer skips when it fires, and 5 minutes pass with zero attempts.
      Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true });
      document.dispatchEvent(new Event('visibilitychange'));
      await vi.advanceTimersByTimeAsync(300_000);
      await flushMicrotasks();
      expect(challengeCalls).toBe(4);

      // Become visible again: reactivation runs the next attempt immediately.
      Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true });
      document.dispatchEvent(new Event('visibilitychange'));
      await flushMicrotasks();
      expect(challengeCalls).toBe(5);

      // Because that attempt was still refused, the 30s tail re-arms and links on the next tick.
      allowChallenge = true;
      await vi.advanceTimersByTimeAsync(29_999);
      await flushMicrotasks();
      expect(challengeCalls).toBe(5);

      await vi.advanceTimersByTimeAsync(1);
      await flushMicrotasks();
      expect(challengeCalls).toBe(6);
      expect(call).toHaveBeenCalledWith('device.linkRedeem', { attempt: ATTEMPT_1, code: CODE_1 });
    });

    it.each([
      ['unmount', (stop: () => void) => stop()],
      ['pagehide', () => window.dispatchEvent(new Event('pagehide'))],
      ['auth (remote-auth-required)', () => window.dispatchEvent(new Event('avibe.remote-auth-required'))],
      [
        'auth (remote-auth-state login_required)',
        () => window.dispatchEvent(new CustomEvent('avibe.remote-auth-state', { detail: { state: 'login_required' } })),
      ],
      [
        'auth (remote-auth-state revoked)',
        () => window.dispatchEvent(new CustomEvent('avibe.remote-auth-state', { detail: { state: 'revoked' } })),
      ],
      ['auth (address-retired)', () => window.dispatchEvent(new Event('instance.address-retired'))],
      [
        'sign-out generation change (storage event)',
        () => {
          bumpSignOutGeneration();
          window.dispatchEvent(new StorageEvent('storage', { key: SIGN_OUT_GENERATION_KEY }));
        },
      ],
      ['sign-out generation change (fence check)', () => bumpSignOutGeneration()],
      ['principal change', () => setLocalSnapshotPrincipal('remote:sub_2')],
    ])('makes no further attempts for 10 minutes after %s', async (_label, tearDown) => {
      vi.useFakeTimers();
      let challengeCalls = 0;
      installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          challengeCalls += 1;
          throw { code: 'forbidden', message: 'not ready' };
        }
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      // Reach the slow tail (4 calls at t=22s, 30s tail timer armed).
      await vi.advanceTimersByTimeAsync(22_000);
      await flushMicrotasks();
      expect(challengeCalls).toBe(4);

      tearDown(stop);

      // Advance 10 minutes: zero additional attempts.
      await vi.advanceTimersByTimeAsync(600_000);
      await flushMicrotasks();
      expect(challengeCalls).toBe(4);
    });

    it('honours Retry-After longer than the 30s tail interval', async () => {
      vi.useFakeTimers();
      let versionCalls = 0;
      const { call } = installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 };
        }
        if (method === 'device.linkRedeem') return { state: 'linked', device_id: 'dev_1' };
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') {
          versionCalls += 1;
          if (versionCalls <= 3) return jsonResponse({ ok: false }, 503);
          if (versionCalls === 4) {
            return jsonResponse({ ok: false, code: 'registry_unavailable' }, 503, { 'Retry-After': '90' });
          }
          return jsonResponse({ current: '3.2.11', device_channel: 1 });
        }
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') return jsonResponse({ code: CODE_1, expires_at: EXPIRES_AT });
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      // Quick retries (2s, 5s, 15s) reach the 4th attempt, which returns Retry-After: 90 (> 30s tail).
      await vi.advanceTimersByTimeAsync(22_000);
      await flushMicrotasks();
      expect(versionCalls).toBe(4);

      // Must not retry at 30s, 60s, or 89.999s.
      await vi.advanceTimersByTimeAsync(89_999);
      await flushMicrotasks();
      expect(versionCalls).toBe(4);

      // Retries at 90s and links.
      await vi.advanceTimersByTimeAsync(1);
      await flushMicrotasks();
      expect(versionCalls).toBe(5);
      expect(call).toHaveBeenCalledWith('device.linkRedeem', { attempt: ATTEMPT_1, code: CODE_1 });
    });

    it('keeps link-issue failures bounded to 3 quick retries (no tail over 10 minutes; reactivation gives one attempt)', async () => {
      vi.useFakeTimers();
      let issueCalls = 0;
      installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 };
        }
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') {
          issueCalls += 1;
          return jsonResponse({ ok: false, code: 'registry_unavailable' }, 503);
        }
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();
      expect(issueCalls).toBe(1);

      // 3 quick retries (2s, 5s, 15s) -> 4 issue attempts total (+ 1 /api/version + 1 /api/devices/self = 6 requests).
      await vi.advanceTimersByTimeAsync(22_000);
      await flushMicrotasks();
      expect(issueCalls).toBe(4);
      expect(request).toHaveBeenCalledTimes(6);

      // Visible for 10 minutes: no tail retries hit the instance.
      await vi.advanceTimersByTimeAsync(600_000);
      await flushMicrotasks();
      expect(issueCalls).toBe(4);
      expect(request).toHaveBeenCalledTimes(6);

      // Reactivation gives one fresh attempt and arms no further automatic timers.
      triggerPageReactivation();
      await flushMicrotasks();
      expect(issueCalls).toBe(5);
      expect(request).toHaveBeenCalledTimes(7);

      await vi.advanceTimersByTimeAsync(600_000);
      await flushMicrotasks();
      expect(issueCalls).toBe(5);
      expect(request).toHaveBeenCalledTimes(7);
    });

    it('keeps post-issue redeem failures (busy rejection) bounded to 3 quick retries (no tail over 10 minutes; reactivation gives one attempt)', async () => {
      vi.useFakeTimers();
      let issueCalls = 0;
      let redeemCalls = 0;
      installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 };
        }
        if (method === 'device.linkRedeem') {
          redeemCalls += 1;
          throw { code: 'busy', message: 'The same call is already running.' };
        }
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') {
          issueCalls += 1;
          return jsonResponse({ code: CODE_1, expires_at: EXPIRES_AT });
        }
        throw new Error(`unexpected ${url}`);
      });

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();
      expect(issueCalls).toBe(1);
      expect(redeemCalls).toBe(1);

      // 3 quick retries (2s, 5s, 15s) -> 4 issue + 4 redeem calls total (6 instance requests total).
      await vi.advanceTimersByTimeAsync(22_000);
      await flushMicrotasks();
      expect(issueCalls).toBe(4);
      expect(redeemCalls).toBe(4);
      expect(request).toHaveBeenCalledTimes(6);

      // Visible for 10 minutes: no tail retries issue another link code.
      await vi.advanceTimersByTimeAsync(600_000);
      await flushMicrotasks();
      expect(issueCalls).toBe(4);
      expect(redeemCalls).toBe(4);
      expect(request).toHaveBeenCalledTimes(6);

      // Reactivation gives one fresh attempt and arms no further automatic timers.
      triggerPageReactivation();
      await flushMicrotasks();
      expect(issueCalls).toBe(5);
      expect(redeemCalls).toBe(5);
      expect(request).toHaveBeenCalledTimes(7);

      await vi.advanceTimersByTimeAsync(600_000);
      await flushMicrotasks();
      expect(issueCalls).toBe(5);
      expect(redeemCalls).toBe(5);
      expect(request).toHaveBeenCalledTimes(7);
    });

    it('shows the restart hint exactly once at the fourth attempt and does not re-emit on tail retries', async () => {
      vi.useFakeTimers();
      let ready = false;
      installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') return { state: 'linked', device_id: 'dev_1' };
        throw new Error(`unexpected ${method}`);
      });
      const restartHint = {
        en: 'Restart Avibe once to use phone features.',
        zh: '重启一次 Avibe，手机功能就能用了。',
      };
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') {
          if (ready) return jsonResponse({ current: '3.2.11', device_channel: 1 });
          return jsonResponse({
            current: '3.2.11',
            device_channel: 0,
            hint: { ...restartHint },
          });
        }
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        throw new Error(`unexpected ${url}`);
      });

      const hintEvents: Array<ReturnType<typeof getDeviceChannelRestartHint>> = [];
      cleanups.push(subscribeDeviceChannelRestartHint(() => {
        hintEvents.push(getDeviceChannelRestartHint());
      }));

      const stop = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop);
      await flushMicrotasks();

      // Attempts 1-3: no hint yet.
      await vi.advanceTimersByTimeAsync(7_000);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(3);
      expect(hintEvents).toEqual([]);

      // Attempt 4 (after 15s): hint turns on once.
      await vi.advanceTimersByTimeAsync(15_000);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(4);
      expect(hintEvents).toEqual([restartHint]);

      // Subsequent 30s tail attempts do not emit the hint again (value-equality guard).
      await vi.advanceTimersByTimeAsync(90_000);
      await flushMicrotasks();
      expect(request).toHaveBeenCalledTimes(7);
      expect(hintEvents).toEqual([restartHint]);

      // When the instance becomes ready, the next tail retry links and clears the hint once.
      ready = true;
      await vi.advanceTimersByTimeAsync(30_000);
      await flushMicrotasks();
      expect(hintEvents).toEqual([restartHint, null]);
    });

    it.each([
      ['unsupported', 'device.linkChallenge', { code: 'unsupported', message: 'The native bridge method is not supported by this shell.' }],
      ['invalid_argument', 'device.linkChallenge', { code: 'invalid_argument', message: 'device.linkChallenge does not accept parameters.' }],
      ['unsupported', 'device.linkRedeem', { code: 'unsupported', message: 'The native bridge method is not supported by this shell.' }],
      ['invalid_argument', 'device.linkRedeem', { code: 'invalid_argument', message: 'device.linkRedeem requires exactly attempt and code from the link answer.' }],
    ])('stops trying for this document on native %s rejection from %s (no timer, no reactivation, no remount retry)', async (_label, failingMethod, error) => {
      vi.useFakeTimers();
      let challengeCalls = 0;
      let redeemCalls = 0;
      installIosBridge(async (method) => {
        if (method === 'device.describe') return described;
        if (method === 'device.linkChallenge') {
          challengeCalls += 1;
          if (failingMethod === 'device.linkChallenge') throw error;
          return { state: 'challenge', attempt: ATTEMPT_1, challenge: CHALLENGE_1 };
        }
        if (method === 'device.linkRedeem') {
          redeemCalls += 1;
          throw error;
        }
        throw new Error(`unexpected ${method}`);
      });
      const request = vi.fn<DeviceLinkRequestFn>(async (url) => {
        if (url === '/api/version') return jsonResponse({ current: '3.2.11', device_channel: 1 });
        if (url === '/api/devices/self') return jsonResponse({ ok: true });
        if (url === '/api/devices/self/link') return jsonResponse({ code: CODE_1, expires_at: EXPIRES_AT });
        throw new Error(`unexpected ${url}`);
      });

      const stop1 = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      await flushMicrotasks();
      expect(challengeCalls).toBe(1);
      expect(redeemCalls).toBe(failingMethod === 'device.linkRedeem' ? 1 : 0);

      // No automatic retry over 10 minutes and no retry on reactivation.
      await vi.advanceTimersByTimeAsync(600_000);
      triggerPageReactivation();
      await flushMicrotasks();
      expect(challengeCalls).toBe(1);
      expect(redeemCalls).toBe(failingMethod === 'device.linkRedeem' ? 1 : 0);

      // Remounting on the same document + principal still does not retry.
      stop1();
      const stop2 = startDeviceLinkSession({ request, principal: 'remote:sub_1' });
      cleanups.push(stop2);
      await vi.advanceTimersByTimeAsync(60_000);
      await flushMicrotasks();
      expect(challengeCalls).toBe(1);
      expect(redeemCalls).toBe(failingMethod === 'device.linkRedeem' ? 1 : 0);
    });
  });
});
