/* @vitest-environment jsdom */

import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ApiContext } from './apiContextInstance';
import type { ApiContextType, SessionInfo, WorkbenchEventHandlers } from './ApiContext';
import { useInstanceAuthorization } from './InstanceAuthorizationContext';
import { InstanceAuthorizationProvider } from './InstanceAuthorizationProvider';
import { OWNER_INSTANCE_CAPABILITIES } from '../lib/sessionInfo';
import { capabilitiesFor } from '../lib/testing/instanceRoleCapabilities';

afterEach(cleanup);

describe('InstanceAuthorizationProvider live mailbox gate refresh on mail.state.updated', () => {
  it('flips mailboxEnabled live in an already-open owner window when mail.state.updated fires', async () => {
    let handlers: WorkbenchEventHandlers | null = null;
    const getAuthSession = vi.fn<() => Promise<SessionInfo>>();
    const connectWorkbenchEvents = vi.fn((h: WorkbenchEventHandlers) => {
      handlers = h;
      return () => {};
    });
    const fakeApi = {
      connectWorkbenchEvents,
      getAuthSession,
    } as unknown as ApiContextType;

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

    getAuthSession.mockResolvedValueOnce({ ...initialSession, mailbox: true });
    act(() => {
      handlers?.onMailStateUpdated?.();
    });
    await waitFor(() => expect(result.current.mailboxEnabled).toBe(true));

    getAuthSession.mockResolvedValueOnce({ ...initialSession, mailbox: false });
    act(() => {
      handlers?.onMailStateUpdated?.();
    });
    await waitFor(() => expect(result.current.mailboxEnabled).toBe(false));
  });

  it('does not subscribe or refresh /api/session for a non-owner window', () => {
    const getAuthSession = vi.fn<() => Promise<SessionInfo>>();
    const connectWorkbenchEvents = vi.fn(() => () => {});
    const fakeApi = {
      connectWorkbenchEvents,
      getAuthSession,
    } as unknown as ApiContextType;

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
    expect(getAuthSession).not.toHaveBeenCalled();
  });
});
