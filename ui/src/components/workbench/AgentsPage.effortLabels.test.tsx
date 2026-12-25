/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type { VibeAgentBrief } from '../../context/ApiContext';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { RouteSurfaceActiveContext } from '../../lib/routeSurfaceActivity';
import { invalidateEffortMenus } from '../../lib/modelLabelMemory';
import { OWNER_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
import { modelsApi } from '../settings/models/modelsApi';
import { AgentsPage } from './AgentsPage';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'zh',
  resources: {
    en: { translation: en },
    zh: { translation: zh },
  },
  interpolation: { escapeValue: false },
});

const apiRef = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
const showToast = vi.hoisted(() => vi.fn());

vi.stubGlobal('ResizeObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
});

vi.mock('../../context/ApiContext', async () => {
  const actual = await vi.importActual<typeof import('../../context/ApiContext')>('../../context/ApiContext');
  return { ...actual, useApi: () => apiRef.current };
});

vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast }) }));
vi.mock('./CapabilityTabs', () => ({ CapabilityTabs: () => null }));

type FakeCatalog = {
  models: string[];
  reasoningOptions?: Record<string, { value: string; label: string }[]>;
  effortMenus?: Record<string, { omitted: string[]; not_on: Record<string, string[]>; aliases?: Record<string, string> }>;
};
let modelCatalog: FakeCatalog = { models: [] };

vi.mock('../../lib/backendModels', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../lib/backendModels')>()),
  loadBackendModelsWithRefresh: (_api: unknown, _backend: string, onLoaded: (payload: FakeCatalog) => void) => {
    onLoaded(modelCatalog);
    return () => {};
  },
}));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  showToast.mockReset();
  modelCatalog = { models: [] };
  invalidateEffortMenus();
});

// AgentDetailPanel loads its backend catalog in a passive useEffect; until that
// effect commits (`effortsAnswered === true`), `[data-effort-field]` already
// exists in the DOM with the backend's disabled fallback ladder. Wait for the
// catalog-backed buttons to become enabled before asserting localized choices,
// aliases, or refusal badges.
const findReadyEffortField = () => waitFor(() => {
  const node = document.querySelector('[data-effort-field]') as HTMLElement | null;
  expect(node).not.toBeNull();
  const buttons = within(node as HTMLElement).getAllByRole('button') as HTMLButtonElement[];
  expect(buttons.length).toBeGreaterThan(0);
  expect(buttons.every((button) => !button.disabled)).toBe(true);
  return node as HTMLElement;
});

function mountAgentsPage(agent: VibeAgentBrief, updateVibeAgent = vi.fn().mockResolvedValue({ ok: true })) {
  vi.spyOn(modelsApi, 'listAgents').mockResolvedValue([]);
  apiRef.current = {
    listVibeAgents: vi.fn().mockResolvedValue({ ok: true, agents: [agent], default_agent_name: agent.name }),
    getVibeAgent: vi.fn().mockResolvedValue({
      ok: true,
      default_agent_name: agent.name,
      agent: { ...agent, system_prompt: '', created_at: agent.updated_at, metadata: {} },
    }),
    getVibeAgentOnboarding: vi.fn().mockResolvedValue({ available: false }),
    onboardVibeAgents: vi.fn().mockResolvedValue({ available: false }),
    updateVibeAgent,
    removeVibeAgent: vi.fn().mockResolvedValue({ ok: true }),
    getRunningAgents: vi.fn().mockResolvedValue({ ok: true, counts: { total: 0 } }),
    listProjects: vi.fn().mockResolvedValue({ projects: [] }),
    createSession: vi.fn().mockResolvedValue({ id: 'ses_created' }),
    connectWorkbenchEvents: vi.fn(() => vi.fn()),
    readModelHubAgentCatalogForModelPicker: vi.fn().mockResolvedValue(null),
    removeBot: vi.fn().mockResolvedValue(undefined),
    getBotRemovalCounts: vi.fn().mockResolvedValue({ waits: 0, stoppedCommands: 0, groups: 0, direct: 0 }),
  };

  render(
    <I18nextProvider i18n={i18n}>
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: null,
          instanceRole: 'owner',
          capabilities: { ...OWNER_INSTANCE_CAPABILITIES, can_manage_agents: true },
        }}
      >
        <RouteSurfaceActiveContext.Provider value={true}>
          <MemoryRouter initialEntries={['/agents']}>
            <AgentsPage />
          </MemoryRouter>
        </RouteSurfaceActiveContext.Provider>
      </InstanceAuthorizationContext.Provider>
    </I18nextProvider>,
  );

  return { updateVibeAgent };
}

const sampleAgent: VibeAgentBrief = {
  id: 'agt_effort_i18n',
  name: 'reviewer',
  display_name: 'reviewer',
  description: 'Effort label test',
  backend: 'codex',
  model: 'gemini-4-carbon',
  reasoning_effort: 'high',
  enabled: true,
  archived: false,
  archived_at: null,
  source: 'user',
  updated_at: '2026-12-13T00:00:00Z',
};

describe('AgentsPage reasoning-effort labels', () => {
  it.each([
    {
      lng: 'zh' as const,
      expectedButtons: ['关闭', '低', '中', '高', '极高', 'custom'],
      clickLabel: '极高',
      refusedLabel: '极简',
    },
    {
      lng: 'en' as const,
      expectedButtons: ['Off', 'Low', 'Medium', 'High', 'Extra High', 'custom'],
      clickLabel: 'Extra High',
      refusedLabel: 'Minimal',
    },
  ])(
    'renders localized effort choices and refused effort in $lng while keeping the list row id line raw',
    async ({ lng, expectedButtons, clickLabel, refusedLabel }) => {
      await i18n.changeLanguage(lng);
      modelCatalog = {
        models: ['gemini-4-carbon'],
        reasoningOptions: {
          'gemini-4-carbon': ['none', 'low', 'medium', 'high', 'xhigh', 'custom'].map((value) => ({
            value,
            label: value,
          })),
        },
        effortMenus: { 'gemini-4-carbon': { omitted: ['minimal'], not_on: {} } },
      };

      const { updateVibeAgent } = mountAgentsPage(sampleAgent);

      const effortField = await findReadyEffortField();

      expect(within(effortField).getAllByRole('button').map((button) => button.textContent)).toEqual(expectedButtons);
      // List row stays a monospace id line (`model · raw_effort`), not localized prose.
      expect(screen.getByText('gemini-4-carbon · high')).toBeTruthy();

      // Clicking a localized label persists the canonical effort token.
      fireEvent.click(within(effortField).getByRole('button', { name: clickLabel, exact: true }));
      await waitFor(() => expect(updateVibeAgent).toHaveBeenCalledWith('reviewer', { reasoning_effort: 'xhigh' }));

      // A refused saved effort uses the same localized label.
      cleanup();
      invalidateEffortMenus();
      mountAgentsPage({ ...sampleAgent, reasoning_effort: 'minimal' });
      const refusedField = await findReadyEffortField();
      expect(within(refusedField).getByText(refusedLabel, { exact: true }).getAttribute('title')).toBeTruthy();
    },
  );

  it.each([
    { lng: 'zh' as const, activeLabel: '高', aliasLabel: '极高' },
    { lng: 'en' as const, activeLabel: 'High', aliasLabel: 'Extra High' },
  ])(
    'localizes canonical aliased effort and truly refused alias in $lng while keeping raw id summary',
    async ({ lng, activeLabel, aliasLabel }) => {
      await i18n.changeLanguage(lng);
      modelCatalog = {
        models: ['gemini-4-carbon'],
        reasoningOptions: {
          'gemini-4-carbon': ['low', 'medium', 'high'].map((value) => ({ value, label: value })),
        },
        effortMenus: { 'gemini-4-carbon': { omitted: [], not_on: {}, aliases: { xhigh: 'high' } } },
      };

      mountAgentsPage({ ...sampleAgent, reasoning_effort: 'xhigh' });
      const effortField = await findReadyEffortField();
      expect(within(effortField).getByRole('button', { name: activeLabel, exact: true }).className).toContain('bg-mint-soft');
      expect(within(effortField).queryByRole('button', { name: aliasLabel, exact: true })).toBeNull();
      expect(screen.getByText('gemini-4-carbon · high')).toBeTruthy();

      // When both alias and target are omitted, the refused badge uses the localized saved alias label.
      cleanup();
      invalidateEffortMenus();
      modelCatalog = {
        models: ['gemini-4-carbon'],
        reasoningOptions: {
          'gemini-4-carbon': ['low', 'medium'].map((value) => ({ value, label: value })),
        },
        effortMenus: { 'gemini-4-carbon': { omitted: ['high', 'xhigh'], not_on: {}, aliases: { xhigh: 'high' } } },
      };
      mountAgentsPage({ ...sampleAgent, reasoning_effort: 'xhigh' });
      const refusedField = await findReadyEffortField();
      expect(within(refusedField).getByText(aliasLabel, { exact: true }).getAttribute('title')).toBeTruthy();
      expect(screen.getByText('gemini-4-carbon · xhigh')).toBeTruthy();
    },
  );
});
