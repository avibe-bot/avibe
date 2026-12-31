/* @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.hoisted(() => {
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }),
  });
});

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('../../lib/apiFetch', () => ({ apiFetch }));

const api = vi.hoisted(() => ({
  listVibeAgents: vi.fn(),
  connectWorkbenchEvents: vi.fn(() => () => undefined),
  getWorkbenchPrefs: vi.fn(async () => ({ fast_mode_default: false })),
  setFastModeDefault: vi.fn(async () => ({ ok: true })),
}));
vi.mock('../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../../context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsTree: () => ({
    projects: [
      {
        id: 'proj-alpha',
        display_name: 'Alpha',
        folder_path: '/tmp/alpha',
        created_at: '2026-10-01T00:00:00Z',
        last_active_at: '2026-10-02T00:00:00Z',
        capabilities: { can_chat: true },
      },
      {
        id: 'proj-beta',
        display_name: 'Beta',
        folder_path: '/tmp/beta',
        created_at: '2026-10-01T00:00:00Z',
        last_active_at: '2026-10-01T00:00:00Z',
        capabilities: { can_chat: true },
      },
    ],
    projectsLoaded: true,
    projectsError: null,
    createSessionForProject: vi.fn(),
  }),
}));
vi.mock('../../context/useUnsavedChangesActionGuard', () => ({
  useUnsavedChangesActionGuard: () => () => ({ runNavigation: (fn: () => void) => fn() }),
}));

import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { ToastProvider } from '../../context/ToastProvider';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { capabilitiesFor } from '../../lib/testing/instanceRoleCapabilities';
import { NewSessionSheet } from './NewSessionSheet';

beforeEach(() => {
  vi.clearAllMocks();
  api.listVibeAgents.mockResolvedValue({
    agents: [{ id: 'agt-1', name: 'vibey', display_name: 'Vibey', backend: 'vibey', enabled: true, archived: false }],
    default_agent_name: 'vibey',
  });
  apiFetch.mockResolvedValue({
    ok: true,
    json: async () => ({ available: false, max_file_bytes: 10_000_000 }),
  });
});

afterEach(() => {
  cleanup();
});

async function renderSheet(lng: 'en' | 'zh') {
  const i18n = createInstance();
  await i18n.use(initReactI18next).init({
    lng,
    fallbackLng: 'en',
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return render(
    <I18nextProvider i18n={i18n}>
      <MemoryRouter>
        <InstanceAuthorizationContext.Provider
          value={{
            remote: false,
            instanceKind: 'personal',
            instanceRole: 'owner',
            capabilities: capabilitiesFor('owner'),
          }}
        >
          <ToastProvider>
            <NewSessionSheet open onClose={vi.fn()} onOpen={vi.fn()} />
          </ToastProvider>
        </InstanceAuthorizationContext.Provider>
      </MemoryRouter>
    </I18nextProvider>,
  );
}

describe('NewSessionSheet accessibility and localization', () => {
  it.each([
    { lng: 'zh' as const, closeName: zh.common.close, promptName: zh.newSession.placeholder, groupName: zh.newSession.project },
    { lng: 'en' as const, closeName: en.common.close, promptName: en.newSession.placeholder, groupName: en.newSession.project },
  ])('localizes Close, names the prompt field, and exposes the chosen Project chip ($lng)', async ({
    lng,
    closeName,
    promptName,
    groupName,
  }) => {
    await renderSheet(lng);
    await waitFor(() => expect(api.listVibeAgents).toHaveBeenCalled());

    expect(screen.getByRole('button', { name: closeName })).toBeTruthy();
    if (lng === 'zh') {
      expect(screen.queryByRole('button', { name: 'Close' })).toBeNull();
    }

    expect(screen.getByRole('textbox', { name: promptName })).toBeTruthy();

    expect(screen.getByRole('group', { name: groupName })).toBeTruthy();
    const alpha = screen.getByRole('button', { name: 'Alpha' });
    const beta = screen.getByRole('button', { name: 'Beta' });
    expect(alpha.getAttribute('aria-pressed')).toBe('true');
    expect(beta.getAttribute('aria-pressed')).toBe('false');

    fireEvent.click(beta);
    expect(alpha.getAttribute('aria-pressed')).toBe('false');
    expect(beta.getAttribute('aria-pressed')).toBe('true');
  });
});
