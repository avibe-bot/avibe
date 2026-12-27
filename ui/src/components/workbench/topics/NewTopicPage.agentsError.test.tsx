/* @vitest-environment jsdom */

import * as React from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { VibeAgentBrief } from '@/context/ApiContext';
import type { Bot } from '@/lib/bots';
import { NewTopicPage } from './NewTopicPage';

const mocks = vi.hoisted(() => ({
  listVibeAgents: vi.fn(),
  onAuthorizationChanged: null as (() => void) | null,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    topicList: true,
    capabilities: {
      can_chat: true,
      can_manage_projects: true,
      can_use_files: true,
      can_manage_instance: true,
      can_manage_workspace: true,
    },
  }),
}));

vi.mock('@/context/BotsContext', () => ({
  useBots: () => {
    const bots: Bot[] = [
      { handle: 'helper', display_name: 'Helper Partner', agent_name: 'bot_helper', builtin: false } as Bot,
    ];
    return {
      canManage: true,
      loaded: true,
      listed: true,
      bots,
      displayName: (bot: Bot) => bot.display_name,
      botForHandle: (handle: string) => bots.find((bot) => bot.handle === handle),
    };
  },
}));

vi.mock('@/context/useUnsavedChangesActionGuard', () => ({
  useUnsavedChangesActionGuard: () => () => ({
    runNavigation: (fn: () => void) => fn(),
  }),
}));

const stableApi = {
  getSession: vi.fn(async () => ({ id: 'ses-1', agent_name: 'helper', agent_backend: 'vibey' })),
  listVibeAgents: (...args: unknown[]) => mocks.listVibeAgents(...args),
  connectWorkbenchEvents: vi.fn((handlers?: { onAuthorizationChanged?: () => void }) => {
    mocks.onAuthorizationChanged = handlers?.onAuthorizationChanged ?? null;
    return () => {
      mocks.onAuthorizationChanged = null;
    };
  }),
  getWorkbenchPrefs: vi.fn(async () => ({ fast_mode_default: false })),
  setFastModeDefault: vi.fn(async () => undefined),
};

vi.mock('@/context/ApiContext', () => ({
  useApi: () => stableApi,
}));

vi.mock('@/context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsTree: () => ({
    projects: [],
    projectsLoaded: true,
    projectsError: null,
    createSessionForProject: vi.fn(),
  }),
}));

vi.mock('@/lib/routeSurfaceActivity', () => ({
  useRouteSurfaceActive: () => true,
}));

vi.mock('@/lib/useIsDesktop', () => ({
  useIsDesktop: () => false,
}));

vi.mock('@/lib/useIosKeyboardInset', () => ({
  useIosKeyboardInset: vi.fn(),
}));

vi.mock('../AgentRoutePicker', () => ({
  AgentRoutePicker: () => <div data-testid="mock-route-picker" />,
}));

vi.mock('../Composer', () => ({
  Composer: React.forwardRef(function MockComposer(
    props: { actions?: React.ReactNode; disabled?: boolean; sendDisabled?: boolean },
    _ref,
  ) {
    return (
      <div
        data-testid="mock-composer"
        data-disabled={String(Boolean(props.disabled))}
        data-send-disabled={String(Boolean(props.sendDisabled))}
      >
        {props.actions}
      </div>
    );
  }),
}));

const AGENT: VibeAgentBrief = {
  id: 'agt-1',
  name: 'vibey',
  display_name: 'Vibey',
  backend: 'vibey',
  enabled: true,
  archived: false,
} as VibeAgentBrief;

beforeEach(() => {
  vi.clearAllMocks();
  mocks.onAuthorizationChanged = null;
});

afterEach(() => {
  cleanup();
});

describe('NewTopicPage Agents read failure and retry', () => {
  it('shows waits.loadErrorInitial + Retry for a non-partner topic, disables Retry while loading, and unlocks on recovery', async () => {
    let resolveRetry!: (res: { ok: boolean; agents: VibeAgentBrief[]; default_agent_name: string }) => void;
    mocks.listVibeAgents
      .mockRejectedValueOnce(new Error('agents down'))
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveRetry = resolve;
          }),
      );

    render(
      <MemoryRouter initialEntries={['/topics/new']}>
        <Routes>
          <Route path="/topics/new" element={<NewTopicPage />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByText('waits.loadErrorInitial')).toBeTruthy();
    expect(screen.queryByText('newSession.loadError')).toBeNull();
    expect(screen.getByTestId('mock-composer').getAttribute('data-disabled')).toBe('false');
    expect(screen.getByTestId('mock-composer').getAttribute('data-send-disabled')).toBe('true');

    const retryButton = screen.getByRole('button', { name: 'common.retry' }) as HTMLButtonElement;
    expect(retryButton.disabled).toBe(false);
    fireEvent.click(retryButton);
    await waitFor(() => expect(retryButton.disabled).toBe(true));

    await act(async () => {
      resolveRetry({ ok: true, agents: [AGENT], default_agent_name: 'vibey' });
    });

    await waitFor(() => {
      expect(screen.queryByText('waits.loadErrorInitial')).toBeNull();
      expect(screen.getByTestId('mock-composer').getAttribute('data-disabled')).toBe('false');
      expect(screen.getByTestId('mock-composer').getAttribute('data-send-disabled')).toBe('false');
    });
  });

  it('does not show the Agents retry alert for a partner topic', async () => {
    mocks.listVibeAgents.mockRejectedValueOnce(new Error('agents down'));

    render(
      <MemoryRouter initialEntries={['/topics/new?with=helper']}>
        <Routes>
          <Route path="/topics/new" element={<NewTopicPage />} />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByTestId('mock-composer').getAttribute('data-disabled')).toBe('false');
      expect(screen.getByTestId('mock-composer').getAttribute('data-send-disabled')).toBe('false');
    });
    expect(screen.queryByText('waits.loadErrorInitial')).toBeNull();
    expect(screen.queryByRole('button', { name: 'common.retry' })).toBeNull();
  });
});
