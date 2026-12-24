// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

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

import '@/i18n';
import i18n from '@/i18n';
import type { VibeAgentBrief, WorkbenchProject, WorkbenchSession } from '@/context/ApiContext';
import { ToastProvider } from '@/context/ToastProvider';
import { setLocalSnapshotPrincipal } from '@/lib/localSnapshots';
import { clearNewTopicDraft, readNewTopicDraft } from './newTopicDraft';
import { NewTopicPage } from './NewTopicPage';

const mocks = vi.hoisted(() => ({
  projects: [] as WorkbenchProject[],
  agents: [] as VibeAgentBrief[],
  createSessionForProject: vi.fn(),
  apiFetch: vi.fn(),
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
  useBots: () => ({ listed: true, bots: [] }),
}));

vi.mock('@/context/useUnsavedChangesActionGuard', () => ({
  useUnsavedChangesActionGuard: () => () => ({ runNavigation: (fn: () => void) => fn() }),
}));

const stableApi = {
  listVibeAgents: vi.fn(async () => ({
    agents: mocks.agents,
    default_agent_name: 'vibey',
  })),
  connectWorkbenchEvents: vi.fn(() => () => undefined),
  getWorkbenchPrefs: vi.fn(async () => ({ fast_mode_default: false })),
  setFastModeDefault: vi.fn(async () => undefined),
};

vi.mock('@/context/ApiContext', () => ({
  useApi: () => stableApi,
}));

vi.mock('@/context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsTree: () => ({
    projects: mocks.projects,
    projectsLoaded: true,
    projectsError: null,
    createSessionForProject: mocks.createSessionForProject,
  }),
}));

vi.mock('@/lib/apiFetch', () => ({
  apiFetch: (...args: unknown[]) => mocks.apiFetch(...args),
}));

vi.mock('@/lib/useIsDesktop', () => ({
  useIsDesktop: () => false,
}));

vi.mock('@/lib/useIosKeyboardInset', () => ({
  useIosKeyboardInset: () => undefined,
}));

vi.mock('../AgentRoutePicker', () => ({
  AgentRoutePicker: () => <button type="button">model-alpha</button>,
}));

function renderRealComposerPage() {
  return render(
    <ToastProvider>
      <MemoryRouter initialEntries={['/projects', '/topics/new']} initialIndex={1}>
        <Routes>
          <Route path="/projects" element={<div>Projects</div>} />
          <Route path="/topics/new" element={<NewTopicPage />} />
          <Route path="/chat/:sessionId" element={<div data-testid="chat-page">Chat</div>} />
        </Routes>
      </MemoryRouter>
    </ToastProvider>,
  );
}

describe('NewTopicPage with real Composer', () => {
  beforeEach(async () => {
    vi.clearAllMocks();
    setLocalSnapshotPrincipal('reader-real');
    clearNewTopicDraft(null);
    mocks.projects = [
      {
        id: 'proj_real',
        scope_id: 'avibe::project::proj_real',
        display_name: 'Real Studio',
        folder_path: '/tmp/proj_real',
        created_at: '2026-12-20T00:00:00Z',
        last_active_at: '2026-12-23T12:00:00Z',
        archived: false,
        default_agent: null,
        capabilities: { can_chat: true, has_folder: true },
      },
    ];
    mocks.agents = [
      {
        id: 'agent_vibey',
        name: 'vibey',
        display_name: 'vibey',
        backend: 'vibey',
        enabled: true,
        archived: false,
        source: 'builtin',
        model: 'model-alpha',
        reasoning_effort: 'medium',
        description: '',
        bot: null,
      } as VibeAgentBrief,
    ];
    mocks.apiFetch.mockResolvedValue({ ok: true, status: 200 });
    await i18n.changeLanguage('en');
  });

  afterEach(() => {
    cleanup();
    clearNewTopicDraft(null);
  });

  it('clears the real Composer on a reopened visit once an earlier background send succeeds so Send sends nothing', async () => {
    let resolveCreate!: (session: WorkbenchSession) => void;
    mocks.createSessionForProject.mockImplementationOnce(
      () => new Promise<WorkbenchSession>((resolve) => { resolveCreate = resolve; }),
    );

    const firstVisit = renderRealComposerPage();
    const firstBox = (await screen.findByRole('textbox')) as HTMLTextAreaElement;
    await waitFor(() => expect(firstBox.disabled).toBe(false));

    fireEvent.change(firstBox, { target: { value: 'Ship the real composer check' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));

    // User leaves /topics/new while createSession is in flight, then comes right back.
    firstVisit.unmount();
    renderRealComposerPage();

    const reopenedBox = (await screen.findByRole('textbox')) as HTMLTextAreaElement;
    expect(reopenedBox.value).toBe('Ship the real composer check');
    expect(reopenedBox.disabled).toBe(true);
    expect(document.querySelector('[data-new-topic-sending]')?.textContent).toContain('Sending…');

    // Original background send finishes and POST succeeds.
    await act(async () => {
      resolveCreate({
        id: 'ses_real_bg',
        scope_id: 'avibe::project::proj_real',
        project_id: 'proj_real',
        title: null,
        agent_id: 'agent_vibey',
        agent_name: 'vibey',
        agent_backend: 'vibey',
        agent_variant: 'vibey',
        model: 'model-alpha',
        reasoning_effort: 'medium',
        status: 'active',
        visibility: 'foreground',
        pinned: false,
        agent_status: 'idle',
        workdir: '/tmp/proj_real',
        native_session_id: null,
        created_at: '2026-12-23T12:00:00Z',
        updated_at: '2026-12-23T12:00:00Z',
        last_active_at: '2026-12-23T12:00:00Z',
        metadata: {},
      });
    });

    const messagePosts = () =>
      mocks.apiFetch.mock.calls.filter(([url]) => String(url).includes('/messages'));

    await waitFor(() => expect(messagePosts()).toHaveLength(1));
    await waitFor(() => {
      const box = screen.getByRole('textbox') as HTMLTextAreaElement;
      expect(box.disabled).toBe(false);
      expect(box.value).toBe('');
    });
    expect(readNewTopicDraft(null)).toBe('');
    expect(document.querySelector('[data-new-topic-sending]')).toBeNull();

    // Clicking Send on the now-empty real Composer sends nothing.
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    expect(mocks.createSessionForProject).toHaveBeenCalledTimes(1);
    expect(messagePosts()).toHaveLength(1);
  });
});
