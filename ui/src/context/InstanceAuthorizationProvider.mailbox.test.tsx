/* @vitest-environment jsdom */

import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn() }));
vi.mock('../lib/apiFetch', () => ({ apiFetch }));

import { ApiContext } from './apiContextInstance';
import type { ApiContextType, SessionInfo, WorkbenchEventHandlers } from './ApiContext';
import { useInstanceAuthorization } from './InstanceAuthorizationContext';
import { InstanceAuthorizationProvider } from './InstanceAuthorizationProvider';
import { OWNER_INSTANCE_CAPABILITIES } from '../lib/sessionInfo';
import { capabilitiesFor } from '../lib/testing/instanceRoleCapabilities';

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
  vi.useRealTimers();
});

describe('InstanceAuthorizationProvider live mailbox gate refresh on mail.state.updated & stream reconnect', () => {
  it('refreshes quietly on mail.state.updated and onConnected, aborts superseded reads on quick off->on, and retries once on failure', async () => {
    let handlers: WorkbenchEventHandlers | null = null;
    const connectWorkbenchEvents = vi.fn((h: WorkbenchEventHandlers) => {
      handlers = h;
      return () => {};
    });
    const fakeApi = { connectWorkbenchEvents } as unknown as ApiContextType;

    const initialSession: SessionInfo = {
      remote: false,
      instance_kind: 'personal',
      instance_role: 'owner',
      capabilities: OWNER_INSTANCE_CAPABILITIES,
      mailbox: false,
    };

    const wrapper = ({ children }: { children: ReactNode }) => (
      <ApiContext.Provider value={fakeApi}>
        <InstanceAuthorizationProvider session={initialSession}>{children}</InstanceAuthorizationProvider>
      </ApiContext.Provider>
    );

    const { result } = renderHook(() => useInstanceAuthorization(), { wrapper });
    expect(result.current.mailboxEnabled).toBe(false);
    expect(connectWorkbenchEvents).toHaveBeenCalledTimes(1);

    // Quick off -> on: second event aborts the in-flight read and installs `mailbox: true`.
    let firstSignal: AbortSignal | undefined;
    let resolveFirst!: (res: Response) => void;
    apiFetch.mockImplementationOnce((_path: string, init?: RequestInit) => {
      firstSignal = init?.signal ?? undefined;
      return new Promise<Response>((resolve) => { resolveFirst = resolve; });
    });
    apiFetch.mockResolvedValueOnce(json({ remote: false, mailbox: true }));

    act(() => handlers?.onMailStateUpdated?.());
    act(() => handlers?.onMailStateUpdated?.());
    expect(firstSignal?.aborted).toBe(true);
    await waitFor(() => expect(result.current.mailboxEnabled).toBe(true));

    // Late resolution of the superseded read must NOT flip back to false.
    await act(async () => {
      resolveFirst(json({ remote: false, mailbox: false }));
      await Promise.resolve();
    });
    expect(result.current.mailboxEnabled).toBe(true);

    // Failed read keeps what is known quietly, retries once after 3s, and recovers.
    vi.useFakeTimers();
    apiFetch.mockRejectedValueOnce(new TypeError('network down'));
    apiFetch.mockResolvedValueOnce(json({ remote: false, mailbox: false }));
    act(() => handlers?.onMailStateUpdated?.());
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(result.current.mailboxEnabled).toBe(true);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3100);
    });
    vi.useRealTimers();
    await waitFor(() => expect(result.current.mailboxEnabled).toBe(false));

    // Stream reconnect (`onConnected`) recovers missed changes from while the tab slept.
    apiFetch.mockResolvedValueOnce(json({ remote: false, mailbox: true }));
    act(() => handlers?.onConnected?.());
    await waitFor(() => expect(result.current.mailboxEnabled).toBe(true));
  });

  it('does not subscribe or refresh /api/session for a non-owner window', () => {
    const connectWorkbenchEvents = vi.fn(() => () => {});
    const fakeApi = { connectWorkbenchEvents } as unknown as ApiContextType;

    const memberSession: SessionInfo = {
      remote: true,
      authenticated: true,
      authorization_state: 'current',
      instance_kind: 'organization',
      instance_role: 'member',
      capabilities: capabilitiesFor('member'),
      mailbox: true,
    };

    const wrapper = ({ children }: { children: ReactNode }) => (
      <ApiContext.Provider value={fakeApi}>
        <InstanceAuthorizationProvider session={memberSession}>{children}</InstanceAuthorizationProvider>
      </ApiContext.Provider>
    );

    const { result } = renderHook(() => useInstanceAuthorization(), { wrapper });
    expect(result.current.mailboxEnabled).toBe(false);
    expect(connectWorkbenchEvents).not.toHaveBeenCalled();
    expect(apiFetch).not.toHaveBeenCalled();
  });
});
