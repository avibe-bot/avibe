/** @vitest-environment jsdom */

import { act, cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import { devicesApi } from './api';
import { computeDevicesTimeDisplayKey, enrichDevicesWithActivity } from './devicesPerf';
import type { Device, DeviceActivity } from './types';
import type { DevicesSnapshot } from './wire';

const counters = vi.hoisted(() => ({
  viewRenders: 0,
  reachRefs: new Set<unknown>(),
  openDeviceRefs: new Set<unknown>(),
}));

const toastMock = vi.hoisted(() => ({ showToast: vi.fn() }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => toastMock }));
vi.mock('./DevicesPageView', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./DevicesPageView')>();
  return {
    ...actual,
    DevicesPageView: (props: Parameters<typeof actual.DevicesPageView>[0]) => {
      counters.viewRenders += 1;
      counters.reachRefs.add(props.reach);
      counters.openDeviceRefs.add(props.onOpenDevice);
      return actual.DevicesPageView(props);
    },
  };
});

import { DevicesPage } from './DevicesPage';

const host = 'max-app.avibe.bot';

function makeSnapshot(deviceCount: number): DevicesSnapshot {
  const devices: Device[] = [
    {
      id: 'host',
      group: 'mine',
      kind: 'host',
      name: 'MacBook',
      client: { kind: 'runtime' },
      self: true,
      functions: [{ kind: 'computerUse', status: 'ready' }],
    },
    ...Array.from({ length: deviceCount - 1 }, (_, i) => ({
      id: `dev_${i}`,
      group: 'mine' as const,
      kind: 'browser' as const,
      name: `Device ${i}`,
      account: 'max@example.test',
      client: { kind: 'browser' as const },
      functions: [],
    })),
  ];
  return { devices, unlinkedHealth: [], signedOut: [], bulk: null, deviceClearAction: 'health' };
}

function makeActivity(count: number): DeviceActivity[] {
  return Array.from({ length: count }, (_, i) => ({
    id: `act_${i}`,
    deviceId: `dev_${i % 49}`,
    at: new Date(Date.UTC(2026, 11, 11, 12, 0, 0) - i * 60_000).toISOString(),
    device: `Device ${i % 49}`,
    event: { kind: 'signedIn' as const },
  }));
}

describe('DevicesPage scale & render isolation', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'setTimeout', 'clearTimeout', 'Date'], now: Date.UTC(2026, 11, 11, 12, 0, 0) });
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    counters.viewRenders = 0;
    counters.reachRefs.clear();
    counters.openDeviceRefs.clear();

    vi.spyOn(devicesApi, 'devices').mockImplementation(() => Promise.resolve(makeSnapshot(50)));
    vi.spyOn(devicesApi, 'status').mockImplementation(() =>
      Promise.resolve({
        ok: true,
        enabled: true,
        paired: true,
        running: true,
        public_url: `https://${host}`,
        tunnel_quality: {
          sampled_at: new Date(Date.UTC(2026, 11, 11, 12, 0, 0)).toISOString(),
          recovery: { state: 'idle' },
        },
      } as never),
    );
    vi.spyOn(devicesApi, 'activity').mockImplementation(() =>
      Promise.resolve({ items: makeActivity(200), nextCursor: null }),
    );
    vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(false);
    vi.spyOn(devicesApi, 'address').mockResolvedValue(null);
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('skips DevicesPageView re-renders across repeated 15s useNow ticks and unchanged 30s background polls', async () => {
    const capabilities = { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: true };
    render(
      <InstanceAuthorizationContext.Provider value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities }}>
        <MemoryRouter initialEntries={['/settings/remote-access']}>
          <Routes>
            <Route path="/settings/remote-access" element={<DevicesPage />} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );

    // Flush initial load microtask + promises.
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('Device 0')).toBeTruthy();

    // Reset counters after initial settle.
    counters.viewRenders = 0;
    counters.reachRefs.clear();
    counters.openDeviceRefs.clear();

    // Advance 20 × 15s = 5 minutes (10 background 30s polls + 20 useNow clock ticks).
    // Note: keep status fresh by returning current `Date.now()` in sampled_at for unchanged health state.
    vi.spyOn(devicesApi, 'status').mockImplementation(() =>
      Promise.resolve({
        ok: true,
        enabled: true,
        paired: true,
        running: true,
        public_url: `https://${host}`,
      } as never),
    );
    // Prime one poll so status matches the steady shape without sampled_at.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    counters.viewRenders = 0;

    for (let i = 0; i < 10; i += 1) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });
    }

    // Before optimization: 20 useNow ticks + 30 poll setStates = 50 full DevicesPageView renders.
    // After optimization: 0 DevicesPageView renders when server data is unchanged.
    expect(counters.viewRenders).toBe(0);
  });

  it('enriches devices with up to 3 recent activities in a single O(D + A) pass', () => {
    const { devices } = makeSnapshot(50);
    const activity = makeActivity(200);
    const enriched = enrichDevicesWithActivity(devices, activity, false);
    expect(enriched).toHaveLength(50);
    const dev0 = enriched.find((d) => d.id === 'dev_0')!;
    expect(dev0.recent).toHaveLength(3);
    expect(dev0.recent?.map((a) => a.id)).toEqual(['act_0', 'act_49', 'act_98']);
    const hostDev = enriched.find((d) => d.id === 'host')!;
    expect(hostDev.recent).toEqual([]);
  });

  it('still updates offline lastActiveAt relative labels and midnight Today/Yesterday labels when server payloads are unchanged', async () => {
    // Use local 23:57:00 so advancing 2 minutes crosses the relative-time bucket and 5 minutes crosses local midnight.
    const startLocal = new Date(2026, 11, 11, 23, 57, 0).getTime();
    vi.setSystemTime(startLocal);
    const offlineAt = new Date(startLocal - 60_000).toISOString(); // 1 minute ago
    const activityAt = new Date(startLocal - 120_000).toISOString(); // today 23:55

    const offlineDevice: Device = {
      id: 'offline_phone',
      group: 'mine',
      kind: 'iphone',
      name: 'Offline Phone',
      account: 'max@example.test',
      client: { kind: 'app' },
      lastActiveAt: offlineAt,
      functions: [],
    };
    vi.spyOn(devicesApi, 'devices').mockImplementation(() =>
      Promise.resolve({ devices: [offlineDevice], unlinkedHealth: [], signedOut: [], bulk: null, deviceClearAction: 'health' }),
    );
    vi.spyOn(devicesApi, 'status').mockImplementation(() =>
      Promise.resolve({ ok: true, enabled: true, paired: true, running: true, public_url: `https://${host}` } as never),
    );
    vi.spyOn(devicesApi, 'activity').mockImplementation(() =>
      Promise.resolve({
        items: [{ id: 'act_today', deviceId: 'offline_phone', at: activityAt, device: 'Offline Phone', event: { kind: 'signedIn' } }],
        nextCursor: null,
      }),
    );

    const capabilities = { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: true };
    render(
      <InstanceAuthorizationContext.Provider value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities }}>
        <MemoryRouter initialEntries={['/settings/remote-access']}>
          <Routes>
            <Route path="/settings/remote-access" element={<DevicesPage />} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getAllByText('1 分钟前').length).toBeGreaterThan(0);
    expect(screen.getByText(/今天 23:55/)).toBeTruthy();

    // Sub-minute useNow ticks (15 s) within the same 1-minute bucket trigger ZERO DevicesPageView renders.
    counters.viewRenders = 0;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(counters.viewRenders).toBe(0);

    // Crossing the 1-minute rounding boundary (+45 s → total +60 s) updates the offline relative label.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(45_000);
    });
    expect(counters.viewRenders).toBe(1);
    expect(screen.getAllByText('2 分钟前').length).toBeGreaterThan(0);

    // Advance past local midnight (23:58 → 00:01): activity label updates from Today to Yesterday.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3 * 60_000);
    });
    expect(screen.getByText(/昨天 23:55/)).toBeTruthy();
  });

  it('computeDevicesTimeDisplayKey tracks local calendar day when hasMeasuredAt is true', () => {
    const beforeMidnight = new Date(2026, 11, 14, 23, 59, 0).getTime();
    const afterMidnight = new Date(2026, 11, 15, 0, 1, 0).getTime();
    expect(computeDevicesTimeDisplayKey([], [], [], beforeMidnight, false)).toBe('');
    const keyBefore = computeDevicesTimeDisplayKey([], [], [], beforeMidnight, true);
    const keyAfter = computeDevicesTimeDisplayKey([], [], [], afterMidnight, true);
    expect(keyBefore).not.toBe('');
    expect(keyAfter).not.toBe('');
    expect(keyBefore).not.toBe(keyAfter);
  });

  it('hides the unbound kept-name line once the clock crosses releaseAt even when server payloads are unchanged', async () => {
    const startMs = Date.UTC(2026, 11, 11, 12, 0, 0);
    vi.setSystemTime(startMs);
    const releaseAt = new Date(startMs + 60_000).toISOString();
    vi.spyOn(devicesApi, 'devices').mockImplementation(() =>
      Promise.resolve({
        devices: [],
        unlinkedHealth: [],
        signedOut: [],
        bulk: null,
        deviceClearAction: null,
        unbind: { state: 'unbound', host, releaseAt },
      }),
    );
    vi.spyOn(devicesApi, 'status').mockImplementation(() =>
      Promise.resolve({ ok: true, enabled: false, paired: false, running: false, public_url: null } as never),
    );
    vi.spyOn(devicesApi, 'activity').mockImplementation(() => Promise.resolve({ items: [], nextCursor: null }));

    const capabilities = { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: true };
    render(
      <InstanceAuthorizationContext.Provider value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities }}>
        <MemoryRouter initialEntries={['/settings/remote-access']}>
          <Routes>
            <Route path="/settings/remote-access" element={<DevicesPage />} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText(/max-app\.avibe\.bot/)).toBeTruthy();

    // Advance 30s (still before releaseAt): banner stays and DevicesPageView skips re-rendering.
    counters.viewRenders = 0;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(counters.viewRenders).toBe(0);
    expect(screen.getByText(/max-app\.avibe\.bot/)).toBeTruthy();

    // Advance 45s more (past releaseAt): timeDisplayKey flips and the kept-name line disappears.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(45_000);
    });
    expect(counters.viewRenders).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText(/max-app\.avibe\.bot/)).toBeNull();
  });
});
