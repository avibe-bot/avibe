/* @vitest-environment jsdom */

import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { SessionSpeed, VibeAgentBrief, WorkbenchEventHandlers, WorkbenchSession } from '../../../context/ApiContext';
import { RouteSurfaceActiveContext } from '../../../lib/routeSurfaceActivity';
import { resetOpenSessionRowWrites } from '../sessionRowRefresh';
import { usePartnerRoute } from './usePartnerRoute';

const mocks = vi.hoisted(() => ({
  api: {
    getMainSession: vi.fn(),
    getSession: vi.fn(),
    listVibeAgents: vi.fn(),
    updateSession: vi.fn(),
    setFastModeDefault: vi.fn(),
    connectWorkbenchEvents: vi.fn(),
  },
  handlers: null as WorkbenchEventHandlers | null,
}));

vi.mock('../../../context/ApiContext', () => ({ useApi: () => mocks.api }));

const Probe = ({ of = 'ses_main' }: { of?: string | null }) => {
  const { session } = usePartnerRoute(of);
  return (
    <div
      data-testid="home-route"
      data-model={session?.model ?? ''}
      data-effort={session?.reasoning_effort ?? ''}
      data-speed={session?.speed ?? ''}
    />
  );
};

const makeMainSession = (overrides: Partial<WorkbenchSession> = {}): WorkbenchSession => ({
  id: 'ses_main',
  title: 'Vibey',
  status: 'active',
  agent_name: 'main',
  agent_backend: 'vibey',
  model: 'claude-opus-5-5',
  reasoning_effort: 'medium',
  speed: null as SessionSpeed,
  ...overrides,
} as WorkbenchSession);

beforeEach(() => {
  vi.clearAllMocks();
  resetOpenSessionRowWrites();
  mocks.handlers = null;
  mocks.api.connectWorkbenchEvents.mockImplementation((h: WorkbenchEventHandlers) => {
    mocks.handlers = h;
    return () => {
      if (mocks.handlers === h) mocks.handlers = null;
    };
  });
  mocks.api.listVibeAgents.mockResolvedValue({
    ok: true,
    agents: [{ id: 'agent-main', name: 'main', backend: 'vibey', model: 'claude-opus-5-5' } as VibeAgentBrief],
  });
});

afterEach(() => {
  cleanup();
  resetOpenSessionRowWrites();
});

describe('usePartnerRoute live updates on Home', () => {
  it('refreshes model, effort, and speed on bots.changed, session.activity updated, and reconnect onConnected with cache: false', async () => {
    let current = makeMainSession();
    mocks.api.getMainSession.mockImplementation(async () => ({ status: 200, session: current }));

    render(
      <RouteSurfaceActiveContext.Provider value={true}>
        <Probe />
      </RouteSurfaceActiveContext.Provider>,
    );

    await waitFor(() => expect(screen.getByTestId('home-route').getAttribute('data-model')).toBe('claude-opus-5-5'));
    expect(mocks.api.getMainSession).toHaveBeenCalledTimes(1);
    expect(mocks.api.listVibeAgents).toHaveBeenCalledWith({ includeDisabled: false, cache: false });

    // Change via settings -> bots.changed {handle: 'main'}
    current = { ...current, model: 'gpt-6-astra', reasoning_effort: 'high' };
    act(() => mocks.handlers?.onBotsChanged?.({ handle: 'main' }));
    await waitFor(() => {
      expect(screen.getByTestId('home-route').getAttribute('data-model')).toBe('gpt-6-astra');
      expect(screen.getByTestId('home-route').getAttribute('data-effort')).toBe('high');
    });

    // Change via chat -> session.activity {event: 'updated', session_id: 'ses_main'}
    current = { ...current, speed: 'fast' };
    act(() => mocks.handlers?.onSessionActivity?.({
      event: 'updated',
      session_id: 'ses_main',
      scope_id: null,
      title: 'Vibey',
      visibility: 'foreground',
      pinned: false,
    } as never));
    await waitFor(() => expect(screen.getByTestId('home-route').getAttribute('data-speed')).toBe('fast'));

    // Reconnect gap -> onConnected re-reads with cache: false
    current = { ...current, model: 'claude-sonnet-5-6' };
    act(() => mocks.handlers?.onConnected?.());
    await waitFor(() => expect(screen.getByTestId('home-route').getAttribute('data-model')).toBe('claude-sonnet-5-6'));
    expect(mocks.api.listVibeAgents).toHaveBeenLastCalledWith({ includeDisabled: false, cache: false });
  });

  it('does not read on ordinary session activity or unrelated partner changes', async () => {
    mocks.api.getMainSession.mockResolvedValue({ status: 200, session: makeMainSession() });

    render(
      <RouteSurfaceActiveContext.Provider value={true}>
        <Probe />
      </RouteSurfaceActiveContext.Provider>,
    );

    await waitFor(() => expect(mocks.api.getMainSession).toHaveBeenCalledTimes(1));

    act(() => {
      mocks.handlers?.onBotsChanged?.({ handle: 'cso' });
      mocks.handlers?.onBotsChanged?.({ handle: 'main', order_only: true });
      mocks.handlers?.onSessionActivity?.({ event: 'updated', session_id: 'ses_other' } as never);
      mocks.handlers?.onSessionActivity?.({ event: 'message', session_id: 'ses_main' } as never);
      mocks.handlers?.onSessionActivity?.({ event: 'model_recovery', session_id: 'ses_main' } as never);
    });
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(mocks.api.getMainSession).toHaveBeenCalledTimes(1);
    expect(mocks.api.listVibeAgents).toHaveBeenCalledTimes(1);
  });

  it('reads any other partner by its own Session, and follows its changes', async () => {
    mocks.api.getSession.mockImplementation(async (id: string) => makeMainSession({ id, agent_name: 'cso', model: `model of ${id}` }));
    const { rerender } = render(<Probe of="ses_cso" />);
    await waitFor(() => expect(screen.getByTestId('home-route').getAttribute('data-model')).toBe('model of ses_cso'));
    act(() => mocks.handlers?.onBotsChanged?.({ handle: 'main' }));
    act(() => mocks.handlers?.onBotsChanged?.({ handle: 'cso' }));
    await waitFor(() => expect(mocks.api.getSession).toHaveBeenCalledTimes(2));
    expect(mocks.api.getMainSession).not.toHaveBeenCalled();
    mocks.api.getSession.mockResolvedValue({ ok: false, code: 'internal_unavailable' });
    act(() => mocks.handlers?.onBotsChanged?.({ handle: 'cso' }));
    await waitFor(() => expect(mocks.api.getSession).toHaveBeenCalledTimes(3));
    await act(async () => {});
    expect(screen.getByTestId('home-route').getAttribute('data-model')).toBe('model of ses_cso');
    // What was read of one partner is never shown for another, nor for nobody.
    rerender(<Probe of={null} />);
    expect(screen.getByTestId('home-route').getAttribute('data-model')).toBe('');
  });

  it('follows onBotsChanged for a promoted partner with a kept ses… Session id', async () => {
    const { notePartnerSessions } = await import('../../../lib/bots');
    notePartnerSessions([
      { handle: 'designer', display_name: 'Designer', session_id: 'seskept1234567', builtin: false, avatar: null, role: '', agent_name: 'designer' },
    ]);
    try {
      let currentModel = 'model-v1';
      mocks.api.getSession.mockImplementation(async (id: string) =>
        makeMainSession({ id, agent_name: 'designer', model: currentModel }),
      );
      render(<Probe of="seskept1234567" />);
      await waitFor(() => expect(screen.getByTestId('home-route').getAttribute('data-model')).toBe('model-v1'));
      currentModel = 'model-v2';
      act(() => mocks.handlers?.onBotsChanged?.({ handle: 'designer' }));
      await waitFor(() => expect(screen.getByTestId('home-route').getAttribute('data-model')).toBe('model-v2'));
    } finally {
      notePartnerSessions([]);
    }
  });
});
