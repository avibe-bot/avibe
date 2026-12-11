// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ToastProvider } from '@/context/ToastProvider';
import i18n from '@/i18n';
import * as supplyRelations from './supplyRelations';
import { modelsApi } from './modelsApi';
import { CONTRACT_VERSION, type AgentSupply, type RuntimeDependency, type Source } from './types';

vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    capabilities: { can_manage_agents: true, can_use_model_hub_reset_cards: false },
  }),
}));

import { SettingsModelsPage } from './SettingsModelsPage';

const sampleSources: Source[] = [
  {
    id: 'src_1',
    kind: 'api_key',
    vendor: 'openai',
    display_name: 'OpenAI Key',
    protocol: 'openai_chat',
    supply_channel: 'hub',
    billing: 'metered',
    state: { status: 'active' },
    last_discovered_at: '2026-10-30T10:00:00Z',
    models: [{ id: 'gpt-5', display_name: 'GPT-5', origin: 'discovered', reasoning_efforts: [], reasoning_efforts_source: null }],
    base_url: null,
    credential_ref: 'vault:1',
    masked_credential: 'sk-•••1',
  },
];

const sampleAgents: AgentSupply[] = [
  {
    backend: 'vibey',
    mode: 'hub',
    cli_present: true,
    backend_enabled: true,
    menu_kind: 'managed',
    default_order: ['src_1'],
    models: ['gpt-5'],
  } as unknown as AgentSupply,
];

const sampleRuntime: RuntimeDependency = {
  contract_version: CONTRACT_VERSION,
  enabled: true,
  manifest: { resolution: 'ready' },
  status: { health: 'ok', listening: { host: '127.0.0.1', port: 19999 } },
} as unknown as RuntimeDependency;

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('SettingsModelsPage derivation & dialog mount performance', () => {
  it('keeps supplyRelations memoized across unrelated UI state changes like toggling the subscription picker', async () => {
    vi.spyOn(modelsApi, 'listSources').mockResolvedValue(sampleSources);
    vi.spyOn(modelsApi, 'listAgents').mockResolvedValue(sampleAgents);
    vi.spyOn(modelsApi, 'getRuntimeStatus').mockResolvedValue(sampleRuntime);
    vi.spyOn(modelsApi, 'getAgentChains').mockResolvedValue([]);
    vi.spyOn(modelsApi, 'getHostedTools').mockResolvedValue({ tools: [] });
    vi.spyOn(modelsApi, 'scanMigration').mockResolvedValue({ items: [] });

    const supplySpy = vi.spyOn(supplyRelations, 'buildSupplyRelations');

    render(
      <MemoryRouter>
        <I18nextProvider i18n={i18n}>
          <ToastProvider>
            <SettingsModelsPage />
          </ToastProvider>
        </I18nextProvider>
      </MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('OpenAI Key')).toBeTruthy());

    // Wait for initial async presence/tools/migration reads to settle.
    await waitFor(() => expect(modelsApi.scanMigration).toHaveBeenCalled());
    supplySpy.mockClear();

    const addSubscriptionButton = screen.getByRole('button', { name: /add subscription/i });
    // Toggle the subscription picker open and closed 4 times.
    for (let i = 0; i < 4; i += 1) {
      fireEvent.click(addSubscriptionButton);
      fireEvent.keyDown(document, { key: 'Escape' });
    }

    // Before optimization: liveAgents was a new array on every render, invalidating useMemo
    // and recomputing buildSupplyRelations on every state toggle (8+ times).
    // After optimization: buildSupplyRelations is called 0 times when sources/agents/chains/runtime are unchanged.
    expect(supplySpy).toHaveBeenCalledTimes(0);
  });
});
