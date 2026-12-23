/** @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import type { ReactElement } from 'react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import type { AgentGraphNode } from '../../lib/agentGraph';
import { AgentGraphDetail } from './AgentGraphDetail';
import { AgentGraphTab } from './AgentGraphTab';

const showToast = vi.fn();
const api = {
  getAgentsGraph: vi.fn(),
  getRunningAgents: vi.fn(),
  listProjects: vi.fn(),
  connectWorkbenchEvents: vi.fn(),
  endRunningAgent: vi.fn(),
};

vi.mock('../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast }) }));

vi.stubGlobal('ResizeObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
});

function renderWithLocale(lng: 'en' | 'zh', ui: ReactElement) {
  const i18n = createInstance();
  void i18n.use(initReactI18next).init({
    lng,
    fallbackLng: false,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return render(
    <I18nextProvider i18n={i18n}>
      <MemoryRouter>{ui}</MemoryRouter>
    </I18nextProvider>,
  );
}

const EXPECTED = {
  en: {
    plain: 'Ended',
    waiting: 'Ended. It continues by itself when the quota returns.',
    disconnect: 'Disconnect',
    stop: 'Stop',
    confirm: 'Confirm',
  },
  zh: {
    plain: '已结束',
    waiting: '已结束。额度恢复后会自动继续。',
    disconnect: '断开',
    stop: '停止',
    confirm: '确认',
  },
} as const;

const makeNode = (over: Partial<AgentGraphNode> = {}): AgentGraphNode => ({
  session_id: 'seswait01',
  title: 'Waiting session',
  agent_name: 'codex',
  agent_display_name: 'codex',
  agent_backend: 'codex',
  backend_display_name: null,
  model: null,
  reasoning_effort: null,
  status: 'idle',
  live: true,
  scope_id: null,
  project_id: null,
  scope_label: 'avibe',
  platform: 'avibe',
  workdir: '/tmp',
  openable_in_chat: true,
  created_at: '2026-12-23T08:00:00Z',
  last_active_at: '2026-12-23T08:05:00Z',
  elapsed_seconds: 12,
  run_counts: { total: 1, running: 0 },
  ...over,
});

describe('Workbench agent graph Disconnect toast with remaining quota wait', () => {
  beforeEach(() => {
    api.getAgentsGraph.mockResolvedValue({ ok: true, nodes: [], edges: [], triggers: [] });
    api.getRunningAgents.mockResolvedValue({ ok: true, agents: [] });
    api.listProjects.mockResolvedValue({ projects: [] });
    api.connectWorkbenchEvents.mockReturnValue(() => {});
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    window.localStorage.clear();
  });

  describe.each(['en', 'zh'] as const)('locale %s', (lng) => {
    it('shows the waiting toast in AgentGraphDetail when quota_wait_remains is true and plain toast without it', async () => {
      const node = makeNode({ status: 'idle' });
      api.getRunningAgents.mockResolvedValue({
        ok: true,
        agents: [
          {
            backend: 'codex',
            state: 'idle',
            session_id: node.session_id,
            composite_key: null,
            base_session_id: node.session_id,
            pid: 123,
          },
        ],
      });

      api.endRunningAgent.mockResolvedValueOnce({ ok: true, action: 'ended', quota_wait_remains: true });
      const view = renderWithLocale(
        lng,
        <AgentGraphDetail
          node={node}
          nodesById={new Map([[node.session_id, node]])}
          edges={[]}
          triggersById={new Map()}
          onClose={vi.fn()}
          onSelectNode={vi.fn()}
          onRefresh={vi.fn()}
        />,
      );

      fireEvent.click(screen.getByRole('button', { name: EXPECTED[lng].disconnect }));
      await waitFor(() => expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].waiting, 'success'));

      showToast.mockClear();
      api.endRunningAgent.mockResolvedValueOnce({ ok: true, action: 'ended' });
      fireEvent.click(screen.getByRole('button', { name: EXPECTED[lng].disconnect }));
      await waitFor(() => expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].plain, 'success'));

      view.unmount();
    });

    it('follows the server answer even when the button still reads Stop', async () => {
      const node = makeNode({ status: 'active' });
      api.getRunningAgents.mockResolvedValue({
        ok: true,
        agents: [
          {
            backend: 'codex',
            state: 'active',
            session_id: node.session_id,
            composite_key: null,
            base_session_id: node.session_id,
            pid: 123,
          },
        ],
      });
      api.endRunningAgent.mockResolvedValueOnce({ ok: true, action: 'ended', quota_wait_remains: true });

      const view = renderWithLocale(
        lng,
        <AgentGraphDetail
          node={node}
          nodesById={new Map([[node.session_id, node]])}
          edges={[]}
          triggersById={new Map()}
          onClose={vi.fn()}
          onSelectNode={vi.fn()}
          onRefresh={vi.fn()}
        />,
      );

      fireEvent.click(screen.getByRole('button', { name: EXPECTED[lng].stop }));
      fireEvent.click(screen.getByRole('button', { name: EXPECTED[lng].confirm }));
      await waitFor(() => expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].waiting, 'success'));

      view.unmount();
    });

    it('shows the waiting or plain toast from the orphan strip in AgentGraphTab', async () => {
      api.getRunningAgents.mockResolvedValue({
        ok: true,
        agents: [
          {
            backend: 'codex',
            state: 'idle',
            session_id: null,
            composite_key: null,
            base_session_id: 'orphan-base',
            pid: 456,
            pid_shared: false,
            workdir: '/tmp',
            elapsed_seconds: 5,
          },
        ],
      });

      api.endRunningAgent.mockResolvedValueOnce({ ok: true, action: 'ended', quota_wait_remains: true });
      const view = renderWithLocale(lng, <AgentGraphTab />);

      const btn = await screen.findByRole('button', { name: EXPECTED[lng].disconnect });
      fireEvent.click(btn);
      await waitFor(() => expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].waiting, 'success'));

      showToast.mockClear();
      api.endRunningAgent.mockResolvedValueOnce({ ok: true, action: 'ended' });
      fireEvent.click(screen.getByRole('button', { name: EXPECTED[lng].disconnect }));
      await waitFor(() => expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].plain, 'success'));

      view.unmount();
    });
  });
});
