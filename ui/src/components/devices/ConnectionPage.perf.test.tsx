/** @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import i18n from '../../i18n';
import { devicesApi } from './api';
import { said } from './testText';
import type { AddressState, ConnectionState, Device } from './types';

const counters = vi.hoisted(() => ({
  viewRenders: 0,
  settingChangeRefs: new Set<unknown>(),
  tunnelRefs: new Set<unknown>(),
}));

vi.mock('./ConnectionPageView', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./ConnectionPageView')>();
  return {
    ...actual,
    ConnectionPageView: (props: Parameters<typeof actual.ConnectionPageView>[0]) => {
      counters.viewRenders += 1;
      counters.settingChangeRefs.add(props.onSettingChange);
      counters.tunnelRefs.add(props.tunnel);
      return actual.ConnectionPageView(props);
    },
  };
});

import { ConnectionPage } from './ConnectionPage';

const host = 'max-app.avibe.bot';
const makeConnection = (): ConnectionState => ({
  settings: {
    transport_protocol: 'auto',
    auto_recovery: true,
    optimization_profile: 'balanced',
    edge_ip_version: 'auto',
    edge_bind_address: '',
  },
  interfaces: [],
  direct: 'ready',
});

const makeAddress = (): AddressState => ({
  hostname: host,
  eligible: true,
  holdDays: 30,
  releaseAtIfChangedNow: '2026-12-23T00:00:00.000Z',
  retired: [],
  healthConnected: false,
});

const makeDevices = (count: number): Device[] =>
  Array.from({ length: count }, (_, i) => ({
    id: `dev_${i}`,
    group: 'mine',
    kind: i === 0 ? 'host' : 'browser',
    name: `Device ${i}`,
    self: i === 0,
    client: { kind: i === 0 ? 'runtime' : 'browser' },
    functions: [],
  }));

describe('ConnectionPage scale & render isolation', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval', 'setTimeout', 'clearTimeout', 'Date'], now: Date.UTC(2026, 11, 11, 12, 0, 0) });
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    counters.viewRenders = 0;
    counters.settingChangeRefs.clear();
    counters.tunnelRefs.clear();

    vi.spyOn(devicesApi, 'interfaces').mockResolvedValue([]);
    vi.spyOn(devicesApi, 'connection').mockImplementation(() => Promise.resolve(makeConnection()));
    vi.spyOn(devicesApi, 'status').mockImplementation(() =>
      Promise.resolve({ ok: true, enabled: true, paired: true, running: true, public_url: `https://${host}` } as never),
    );
    vi.spyOn(devicesApi, 'address').mockImplementation(() => Promise.resolve(makeAddress()));
    vi.spyOn(devicesApi, 'rebind').mockImplementation(() => Promise.resolve({ state: 'ready' }));
    vi.spyOn(devicesApi, 'devices').mockImplementation(() =>
      Promise.resolve({ devices: makeDevices(50), unlinkedHealth: [], signedOut: [], bulk: null }),
    );
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('skips ConnectionPageView renders across 20 useNow ticks and 10 unchanged 30s polls', async () => {
    const capabilities = { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: true };
    render(
      <InstanceAuthorizationContext.Provider value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities }}>
        <MemoryRouter initialEntries={['/settings/remote-access/connection']}>
          <Routes>
            <Route path="/settings/remote-access/connection" element={<ConnectionPage />} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText(host)).toBeTruthy();

    counters.viewRenders = 0;
    counters.settingChangeRefs.clear();
    counters.tunnelRefs.clear();

    // Advance 10 × 30s = 5 minutes (20 useNow clock ticks + 10 five-endpoint polls).
    for (let i = 0; i < 10; i += 1) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });
    }

    expect(counters.viewRenders).toBe(0);

    // Opening diagnostics must not destabilize tunnel / onSettingChange.
    fireEvent.click(screen.getByRole('button', { name: '连接诊断与网络路径' }));
    expect(counters.settingChangeRefs.size).toBe(1);
    expect(counters.tunnelRefs.size).toBe(1);
  });

  it('switches a retired row to past-due copy once the clock crosses releaseAt even when server payloads are unchanged', async () => {
    const releaseAt = new Date(Date.UTC(2026, 11, 11, 12, 1, 0)).toISOString();
    vi.spyOn(devicesApi, 'address').mockImplementation(() => Promise.resolve({
      ...makeAddress(),
      retired: [{ hostname: 'old-app.avibe.bot', releaseAt }],
    }));

    const capabilities = { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true, is_instance_owner: true };
    render(
      <InstanceAuthorizationContext.Provider value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities }}>
        <MemoryRouter initialEntries={['/settings/remote-access/connection']}>
          <Routes>
            <Route path="/settings/remote-access/connection" element={<ConnectionPage />} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText(said(/给你留到/))).toBeTruthy();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(90_000);
    });
    expect(screen.getByText(said(/30 天已经过了，随时可能通到别人那里/))).toBeTruthy();
  });
});
