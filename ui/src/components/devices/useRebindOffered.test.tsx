/** @vitest-environment jsdom */

import { cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  InstanceAuthorizationContext,
  type InstanceAuthorizationValue,
} from '../../context/InstanceAuthorizationContext';
import i18n from '../../i18n';
import { DENIED_INSTANCE_CAPABILITIES, OWNER_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
import { SetupRemoteAccess } from '../onboarding/SetupRemoteAccess';
import { DevicesApiError, devicesApi } from './api';
import { DevicesPage } from './DevicesPage';
import { said } from './testText';
import type { DevicesSnapshot } from './wire';
import { useRebindOffered } from './useRebindOffered';

vi.mock('../Wizard', () => ({ SetupHeader: () => null }));
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));

const makeAuth = (over: Partial<InstanceAuthorizationValue> = {}): InstanceAuthorizationValue => ({
  remote: false,
  provisional: false,
  instanceKind: 'personal',
  instanceRole: 'owner',
  capabilities: OWNER_INSTANCE_CAPABILITIES,
  ...over,
});

beforeEach(async () => {
  await i18n.changeLanguage('zh');
  window.sessionStorage.clear();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('useRebindOffered', () => {
  it('does not call /api/remote-access/rebind when the browser is remote', async () => {
    const spy = vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(true);
    const { result } = renderHook(() => useRebindOffered(), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <InstanceAuthorizationContext.Provider value={makeAuth({ remote: true })}>
          {children}
        </InstanceAuthorizationContext.Provider>
      ),
    });

    await Promise.resolve();
    expect(spy).not.toHaveBeenCalled();
    expect(result.current).toBe(false);
  });

  it('waits while authorization is provisional, then asks only if local and drops back to false if remote', async () => {
    const spy = vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(true);
    let auth = makeAuth({ remote: false, provisional: true });
    const { result, rerender } = renderHook(() => useRebindOffered(), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <InstanceAuthorizationContext.Provider value={auth}>
          {children}
        </InstanceAuthorizationContext.Provider>
      ),
    });

    await Promise.resolve();
    expect(spy).not.toHaveBeenCalled();
    expect(result.current).toBe(false);

    auth = makeAuth({ remote: false, provisional: false });
    rerender();
    await waitFor(() => expect(result.current).toBe(true));
    expect(spy).toHaveBeenCalledTimes(1);

    auth = makeAuth({ remote: true, provisional: false });
    rerender();
    expect(result.current).toBe(false);
  });

  it('keeps both DevicesPage and SetupRemoteAccess on their plain "no" copy without calling rebindOffered when remote', async () => {
    const snapshot: DevicesSnapshot = {
      devices: [],
      unlinkedHealth: [],
      signedOut: [],
      bulk: null,
    };
    const rebindSpy = vi.spyOn(devicesApi, 'rebindOffered').mockResolvedValue(true);
    vi.spyOn(devicesApi, 'devices').mockResolvedValue(snapshot);
    vi.spyOn(devicesApi, 'status').mockResolvedValue({ ok: true, enabled: false, paired: false, running: false } as never);
    vi.spyOn(devicesApi, 'activity').mockResolvedValue({ items: [], nextCursor: null });
    vi.spyOn(devicesApi, 'address').mockResolvedValue({
      hostname: 'sam-app.avibe.bot',
      eligible: true,
      retired: [],
      healthConnected: false,
      unrecognizedChange: { previousHostname: 'old.avibe.bot', hostname: 'sam-app.avibe.bot' },
    });
    vi.spyOn(devicesApi, 'startClaim').mockRejectedValue(
      new DevicesApiError(409, 'link_required', { state: 'error', code: 'link_required' }),
    );

    const remoteOwner = makeAuth({ remote: true, capabilities: { ...DENIED_INSTANCE_CAPABILITIES, is_instance_owner: true, can_manage_instance: true } });

    const devicesView = render(
      <InstanceAuthorizationContext.Provider value={remoteOwner}>
        <MemoryRouter initialEntries={['/settings/remote-access']}>
          <Routes>
            <Route path="/settings/remote-access" element={<DevicesPage />} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );
    expect(await screen.findByText('这个 Avibe 的地址在别处被改了')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '去重新绑定' })).toBeNull();
    expect(rebindSpy).not.toHaveBeenCalled();
    devicesView.unmount();

    render(
      <InstanceAuthorizationContext.Provider value={remoteOwner}>
        <MemoryRouter initialEntries={['/setup/remote-access']}>
          <Routes>
            <Route path="/setup/remote-access" element={<SetupRemoteAccess />} />
          </Routes>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );
    fireEvent.click(screen.getByRole('button', { name: '开启远程访问' }));
    expect(
      await screen.findByText(said('从这个地址开不了远程访问。请在运行 Avibe 的那台电脑上打开 Avibe 再开启。')),
    ).toBeTruthy();
    expect(document.body.textContent).not.toContain('vibe remote');
    expect(rebindSpy).not.toHaveBeenCalled();
  });
});
