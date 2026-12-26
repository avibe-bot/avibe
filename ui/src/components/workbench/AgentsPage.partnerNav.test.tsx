/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';

import { BotsContext, type BotsState } from '@/context/BotsContext';
import { InstanceAuthorizationContext } from '@/context/InstanceAuthorizationContext';
import { WindowManagerContext, type WindowManagerValue } from '@/context/WindowManagerContext';
import type { VibeAgentFull } from '@/context/ApiContext';
import type { Bot } from '@/lib/bots';
import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

const mocks = vi.hoisted(() => ({
  desktopViewport: false,
  api: {
    getBotCard: vi.fn(),
    getConfig: vi.fn(),
    readModelHubAgentCatalogForModelPicker: vi.fn(),
    getBackendModels: vi.fn(),
    listVibeAgents: vi.fn(),
    getVibeAgent: vi.fn(),
    getHarnessSummary: vi.fn(),
    listHarnessRuns: vi.fn(),
    connectWorkbenchEvents: vi.fn(),
  },
}));

vi.mock('@/context/ApiContext', async () => {
  const actual = await vi.importActual<typeof import('@/context/ApiContext')>('@/context/ApiContext');
  return { ...actual, useApi: () => mocks.api };
});
vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('@/lib/useIsDesktop', () => ({
  isDesktopViewport: () => mocks.desktopViewport,
  useIsDesktop: () => mocks.desktopViewport,
}));
vi.mock('@/lib/workbenchEvents', () => ({
  connectWorkbenchEvents: () => ({ close: vi.fn() }),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) =>
      values ? `${key}:${JSON.stringify(values)}` : key,
    i18n: { language: 'zh' },
  }),
}));

import { AgentDetailPanel, AgentsPage } from './AgentsPage';

const csoBot: Bot = {
  handle: 'cso',
  display_name: '首席安全官',
  avatar: null,
  role: 'Security',
  agent_name: 'cso',
  session_id: 'ses_cso',
  builtin: false,
  hide_details: false,
  rooms: { groups: 1, direct: 0 },
};

const pmBot: Bot = {
  handle: 'pm',
  display_name: '产品经理',
  avatar: null,
  role: 'Product',
  agent_name: 'pm',
  session_id: 'ses_pm',
  builtin: false,
  hide_details: false,
  rooms: { groups: 0, direct: 0 },
};

const csoAgent: VibeAgentFull = {
  id: 'agent-cso',
  name: 'cso',
  display_name: 'cso',
  description: 'Security',
  backend: 'vibey',
  model: 'claude-opus-5-6',
  reasoning_effort: 'high',
  speed: null,
  enabled: true,
  archived: false,
  archived_at: null,
  source: 'user',
  updated_at: '2026-12-25T00:00:00Z',
  created_at: '2026-12-25T00:00:00Z',
  system_prompt: null,
  metadata: {},
  bot: { handle: 'cso', display_name: '首席安全官', builtin: false },
};

const pmAgent: VibeAgentFull = {
  ...csoAgent,
  id: 'agent-pm',
  name: 'pm',
  display_name: 'pm',
  description: 'Product',
  bot: { handle: 'pm', display_name: '产品经理', builtin: false },
};

const botsState: BotsState = {
  enabled: true,
  canManage: true,
  bots: [csoBot, pmBot],
  loaded: true,
  listed: true,
  rosterReadOrder: 1,
  limit: null,
  atLimit: false,
  mainBotUnavailable: null,
  mainBot: null,
  statusBySession: {},
  profileRequest: null,
  openProfile: vi.fn(),
  closeProfile: vi.fn(),
  refresh: vi.fn(),
  afterWrite: vi.fn(),
  botForHandle: (h) => [csoBot, pmBot].find((b) => b.handle === h),
  botForAgent: (name) => [csoBot, pmBot].find((b) => b.agent_name === name),
  botForSession: (sid) => [csoBot, pmBot].find((b) => b.session_id === sid),
  displayName: (b) => b.display_name || 'Vibey',
  holdOrder: () => () => {},
  setHideDetails: vi.fn().mockResolvedValue(true),
};

const LocationAndBack = () => {
  const loc = useLocation();
  const navigate = useNavigate();
  return (
    <div>
      <span data-testid="loc">{loc.pathname + loc.search}</span>
      <button type="button" onClick={() => navigate(-1)}>
        go-back
      </button>
    </div>
  );
};

beforeEach(() => {
  vi.clearAllMocks();
  mocks.desktopViewport = false;
  mocks.api.getBotCard.mockImplementation(async (handle: string) => ({
    handle,
    session_id: `ses_${handle}`,
    directory: `/Users/lin/.avibe/bots/${handle}`,
    rooms: handle === 'cso' ? { groups: 1, direct: 0 } : { groups: 0, direct: 0 },
  }));
  mocks.api.getConfig.mockResolvedValue({
    platform: 'slack',
    platforms: { enabled: ['slack'] },
    slack: { has_bot_token: true },
  });
  mocks.api.readModelHubAgentCatalogForModelPicker.mockResolvedValue({
    backend: 'vibey',
    mode: 'hub',
    catalog_models: [],
  });
  mocks.api.getBackendModels.mockResolvedValue({ models: [], reasoning_options: {} });
  mocks.api.listVibeAgents.mockResolvedValue({
    ok: true,
    agents: [csoAgent, pmAgent],
    default_agent_name: 'cso',
  });
  mocks.api.getVibeAgent.mockImplementation(async (name: string) => ({
    ok: true,
    agent: name === 'pm' ? pmAgent : csoAgent,
  }));
  mocks.api.getHarnessSummary.mockResolvedValue({ ok: true, running_runs: 0 });
  mocks.api.listHarnessRuns.mockResolvedValue({ ok: true, runs: [] });
  mocks.api.connectWorkbenchEvents.mockImplementation(() => () => {});
});

afterEach(() => cleanup());

describe('AgentDetailPanel & AgentsPage partner navigation (Decisions 5, 6, C)', () => {
  it('Decision 5 (phone): replaces current URL with ?agent=<name> before navigating to /apps/files?path= so Back returns to the partner', async () => {
    mocks.desktopViewport = false;
    const openApp = vi.fn(() => 'win-1');
    const wmValue = { openApp, announceForeground: vi.fn() } as unknown as WindowManagerValue;

    render(
      <RouteSurfaceActiveContext.Provider value={true}>
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
        >
          <WindowManagerContext.Provider value={wmValue}>
            <BotsContext.Provider value={botsState}>
              <MemoryRouter initialEntries={['/agents']}>
                <LocationAndBack />
                <Routes>
                  <Route
                    path="/agents"
                    element={
                      <AgentDetailPanel
                        agent={csoAgent}
                        isDefault={false}
                        canEdit
                        canRun
                        onChange={vi.fn().mockResolvedValue(undefined)}
                        onSetDefault={vi.fn().mockResolvedValue(undefined)}
                        onRename={vi.fn().mockResolvedValue(undefined)}
                        onDelete={vi.fn()}
                        onClose={vi.fn()}
                      />
                    }
                  />
                  <Route path="/apps/files" element={<div data-testid="files-page" />} />
                </Routes>
              </MemoryRouter>
            </BotsContext.Provider>
          </WindowManagerContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </RouteSurfaceActiveContext.Provider>,
    );

    const folderLink = await waitFor(() => {
      const row = document.querySelector('[data-partner-memory-folder]') as HTMLElement;
      return within(row).getByRole('link');
    });
    fireEvent.click(folderLink);

    await waitFor(() => expect(screen.getByTestId('files-page')).toBeTruthy());
    expect(screen.getByTestId('loc').textContent).toBe('/apps/files?path=%2FUsers%2Flin%2F.avibe%2Fbots%2Fcso');
    expect(openApp).not.toHaveBeenCalled();

    // Pressing Back lands on /agents?agent=cso (not bare /agents)
    fireEvent.click(screen.getByRole('button', { name: 'go-back' }));
    await waitFor(() => expect(screen.getByTestId('loc').textContent).toBe('/agents?agent=cso'));
  });

  it('Decision 6 (desktop): plain click opens the Files window via launchApp without leaving /agents while keeping ?path= href for new tabs', async () => {
    mocks.desktopViewport = true;
    const openApp = vi.fn(() => 'win-files');
    const wmValue = { openApp, announceForeground: vi.fn() } as unknown as WindowManagerValue;

    render(
      <RouteSurfaceActiveContext.Provider value={true}>
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
        >
          <WindowManagerContext.Provider value={wmValue}>
            <BotsContext.Provider value={botsState}>
              <MemoryRouter initialEntries={['/agents']}>
                <LocationAndBack />
                <Routes>
                  <Route
                    path="/agents"
                    element={
                      <AgentDetailPanel
                        agent={csoAgent}
                        isDefault={false}
                        canEdit
                        canRun
                        onChange={vi.fn().mockResolvedValue(undefined)}
                        onSetDefault={vi.fn().mockResolvedValue(undefined)}
                        onRename={vi.fn().mockResolvedValue(undefined)}
                        onDelete={vi.fn()}
                        onClose={vi.fn()}
                      />
                    }
                  />
                </Routes>
              </MemoryRouter>
            </BotsContext.Provider>
          </WindowManagerContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </RouteSurfaceActiveContext.Provider>,
    );

    const folderLink = await waitFor(() => {
      const row = document.querySelector('[data-partner-memory-folder]') as HTMLElement;
      return within(row).getByRole('link');
    });
    expect(folderLink.getAttribute('href')).toBe('/apps/files?standalone=1&path=%2FUsers%2Flin%2F.avibe%2Fbots%2Fcso');

    fireEvent.click(folderLink);
    await waitFor(() =>
      expect(openApp).toHaveBeenCalledWith(
        'files',
        expect.objectContaining({
          reuse: true,
          params: expect.objectContaining({ path: '/Users/lin/.avibe/bots/cso' }),
        }),
      ),
    );
    expect(screen.getByTestId('loc').textContent).toBe('/agents');
  });

  it('Decision C (phone): folder of A -> Back -> close -> open B -> 进入对话 -> Back returns to B, NOT stale A', async () => {
    mocks.desktopViewport = false;
    const openApp = vi.fn(() => 'win-1');
    const wmValue = { openApp, announceForeground: vi.fn() } as unknown as WindowManagerValue;

    render(
      <RouteSurfaceActiveContext.Provider value={true}>
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
        >
          <WindowManagerContext.Provider value={wmValue}>
            <BotsContext.Provider value={botsState}>
              <MemoryRouter initialEntries={['/agents']}>
                <LocationAndBack />
                <Routes>
                  <Route path="/agents" element={<AgentsPage />} />
                  <Route path="/apps/files" element={<div data-testid="files-page" />} />
                  <Route path="/chat/*" element={<div data-testid="chat-page" />} />
                </Routes>
              </MemoryRouter>
            </BotsContext.Provider>
          </WindowManagerContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </RouteSurfaceActiveContext.Provider>,
    );

    // 1. Open partner A (cso) and tap 记忆文件夹
    const csoRow = await waitFor(() => screen.getAllByText('首席安全官')[0]);
    fireEvent.click(csoRow);
    const folderLink = await waitFor(() => {
      const row = document.querySelector('[data-partner-memory-folder]') as HTMLElement;
      return within(row).getByRole('link');
    });
    fireEvent.click(folderLink);
    await waitFor(() => expect(screen.getByTestId('files-page')).toBeTruthy());

    // 2. Back -> lands on /agents?agent=cso and re-opens cso
    fireEvent.click(screen.getByRole('button', { name: 'go-back' }));
    await waitFor(() => expect(screen.getByTestId('loc').textContent).toBe('/agents?agent=cso'));
    const closeBtn = await waitFor(() => screen.getByRole('button', { name: 'common.close' }));

    // 3. Close cso -> strips ?agent=cso from the URL
    fireEvent.click(closeBtn);
    await waitFor(() => expect(screen.getByTestId('loc').textContent).toBe('/agents'));

    // 4. Open partner B (pm) and tap 进入对话
    const pmRow = await waitFor(() => screen.getAllByText('产品经理')[0]);
    fireEvent.click(pmRow);
    const openConvBtn = await waitFor(() => screen.getByRole('button', { name: 'bots.agents.openConversation' }));
    fireEvent.click(openConvBtn);
    await waitFor(() => expect(screen.getByTestId('chat-page')).toBeTruthy());

    // 5. Back -> lands on /agents?agent=pm (NOT ?agent=cso!)
    fireEvent.click(screen.getByRole('button', { name: 'go-back' }));
    await waitFor(() => expect(screen.getByTestId('loc').textContent).toBe('/agents?agent=pm'));
    await waitFor(() => expect(document.querySelector('[title="/Users/lin/.avibe/bots/pm"]')).toBeTruthy());
  });
});
