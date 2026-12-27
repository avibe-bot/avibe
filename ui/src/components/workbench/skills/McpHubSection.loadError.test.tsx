/* @vitest-environment jsdom */

import type { TFunction } from 'i18next';
import { createInstance } from 'i18next';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { McpServerSummary } from '../../../context/ApiContext';
import { ToastProvider } from '../../../context/ToastProvider';
import en from '../../../i18n/en.json';
import { createBotsAgentsApi } from '../../../lib/apiClient/domains/botsAgentsApi';
import { createApiTransport } from '../../../lib/apiClient/transport';
import { OWNER_INSTANCE_CAPABILITIES } from '../../../lib/sessionInfo';
import { McpHubSection } from './McpHubSection';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('../../../lib/apiFetch', () => ({ apiFetch }));

const showToastSpy = vi.fn();
const transport = createApiTransport({
  showToast: showToastSpy,
  tRef: { current: ((key: string) => key) as TFunction },
});
const realBotsAgents = createBotsAgentsApi(transport);

const api = {
  listMcpServers: (project?: string | null) => realBotsAgents.listMcpServers(project),
  addMcp: vi.fn(),
  discoverMcp: vi.fn().mockResolvedValue({ ok: true }),
  refreshMcp: vi.fn(),
  removeMcp: vi.fn(),
  approveMcp: vi.fn(),
  configureMcp: vi.fn(),
  completeMcpLogin: vi.fn(),
  connectWorkbenchEvents: vi.fn(() => () => {}),
};

vi.mock('../../../context/ApiContext', async (original) => ({
  ...(await original<typeof import('../../../context/ApiContext')>()),
  useApi: () => api,
}));

vi.mock('../../../context/InstanceAuthorizationContext', async (original) => ({
  ...(await original<typeof import('../../../context/InstanceAuthorizationContext')>()),
  useInstanceAuthorization: () => ({ capabilities: OWNER_INSTANCE_CAPABILITIES }),
}));

vi.mock('../../../lib/desktopShell', () => ({ isDesktopShell: () => false }));

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const serverRow: McpServerSummary = {
  name: 'context7',
  source: 'avibe',
  scope: 'global',
  sourcePath: '/Users/demo/.avibe/mcp.json',
  state: 'ready',
  auth: 'none',
  transport: 'http',
  url: 'https://context7.example/mcp',
  missingVariables: [],
  placeholders: [],
  toolCount: 2,
  tools: [],
};

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });

beforeEach(() => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
  apiFetch.mockReset();
  showToastSpy.mockReset();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('McpHubSection load errors through the real transport', () => {
  it('shows loadErrorInitial on 400 without toast or empty state, keeps rows on 400 refresh, and drops them on 403 refusal', async () => {
    apiFetch
      .mockResolvedValueOnce(jsonResponse({ ok: false, error: 'bad request' }, 400))
      .mockResolvedValueOnce(jsonResponse({ ok: true, oauthMode: 'direct', servers: [serverRow] }, 200))
      .mockResolvedValueOnce(jsonResponse({ ok: false, error: 'bad request' }, 400))
      .mockResolvedValueOnce(jsonResponse({ ok: false, error: 'forbidden' }, 403));

    const hubRef = { current: null as { refresh: () => Promise<void>; openAdd: () => void } | null };
    render(
      <I18nextProvider i18n={i18n}>
        <ToastProvider>
          <MemoryRouter initialEntries={['/skills?tab=mcp']}>
            <McpHubSection ref={hubRef} searchQuery="" />
          </MemoryRouter>
        </ToastProvider>
      </I18nextProvider>,
    );

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain(en.waits.loadErrorInitial);
    expect(screen.queryByText(en.mcpHub.empty)).toBeNull();
    expect(showToastSpy).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: en.common.retry }));
    expect(await screen.findByText('context7')).toBeTruthy();

    await hubRef.current?.refresh();
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain(en.waits.loadError));
    expect(screen.getByText('context7')).toBeTruthy();
    expect(showToastSpy).not.toHaveBeenCalled();

    await hubRef.current?.refresh();
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain(en.waits.loadErrorInitial));
    expect(screen.queryByText('context7')).toBeNull();
  });
});
