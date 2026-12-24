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
    waiting: 'Disconnected. It continues by itself when the quota returns.',
    stopUnconfirmed: "Couldn't confirm that it stopped. You can press again.",
    endFailed: "It didn't stop. Try again.",
    disconnect: 'Disconnect',
    stop: 'Stop',
    kill: 'Kill process',
    confirm: 'Confirm',
  },
  zh: {
    plain: '已结束',
    waiting: '已断开。额度恢复后会自动继续。',
    stopUnconfirmed: '没能确认它已停下，可以再点一次。',
    endFailed: '没有停下，再试一次。',
    disconnect: '断开',
    stop: '停止',
    kill: '杀进程',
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

describe('Workbench agent graph end/disconnect/stop toasts', () => {
  const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
  const originalExecCommand = Object.getOwnPropertyDescriptor(document, 'execCommand');
  let warnSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    // Stub both native and fallback clipboard paths so tests never touch host clipboard.
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: vi.fn().mockResolvedValue(undefined),
        readText: vi.fn().mockResolvedValue(''),
      },
    });
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      writable: true,
      value: vi.fn().mockReturnValue(true),
    });
    warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    api.getAgentsGraph.mockResolvedValue({ ok: true, nodes: [], edges: [], triggers: [] });
    api.getRunningAgents.mockResolvedValue({ ok: true, agents: [] });
    api.listProjects.mockResolvedValue({ projects: [] });
    api.connectWorkbenchEvents.mockReturnValue(() => {});
  });

  afterEach(() => {
    cleanup();
    warnSpy.mockRestore();
    vi.clearAllMocks();
    window.localStorage.clear();
    if (originalClipboard) Object.defineProperty(navigator, 'clipboard', originalClipboard);
    else delete (navigator as { clipboard?: unknown }).clipboard;
    if (originalExecCommand) Object.defineProperty(document, 'execCommand', originalExecCommand);
    else delete (document as { execCommand?: unknown }).execCommand;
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

    it('maps stop_failed, unknown error codes, unreachable snapshots, and network errors without showing raw codes in AgentGraphDetail', async () => {
      const node = makeNode({ status: 'active' });
      const activeSnap = {
        ok: true as const,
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
      };
      api.getRunningAgents.mockResolvedValue(activeSnap);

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

      const triggerStop = () => {
        fireEvent.click(screen.getByRole('button', { name: EXPECTED[lng].stop }));
        fireEvent.click(screen.getByRole('button', { name: EXPECTED[lng].confirm }));
      };

      // 1. stop_failed -> specific unconfirmed message; code goes to console only.
      api.endRunningAgent.mockResolvedValueOnce({ ok: false, error: 'stop_failed' });
      triggerStop();
      await waitFor(() => expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].stopUnconfirmed, 'error'));
      expect(showToast.mock.calls[0][0]).not.toContain('stop_failed');
      expect(warnSpy).toHaveBeenCalledWith(expect.any(String), 'stop_failed');

      // 2. unknown code -> generic failure message; raw code goes to console only.
      showToast.mockClear();
      warnSpy.mockClear();
      api.endRunningAgent.mockResolvedValueOnce({ ok: false, error: 'mystery_backend_error_42' });
      triggerStop();
      await waitFor(() => expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].endFailed, 'error'));
      expect(showToast.mock.calls[0][0]).not.toContain('mystery_backend_error_42');
      expect(warnSpy).toHaveBeenCalledWith(expect.any(String), 'mystery_backend_error_42');

      // 3. network failure on endRunningAgent -> generic failure message; raw error goes to console only.
      showToast.mockClear();
      warnSpy.mockClear();
      const networkError = new Error('Failed to fetch: ECONNREFUSED');
      api.endRunningAgent.mockRejectedValueOnce(networkError);
      triggerStop();
      await waitFor(() => expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].endFailed, 'error'));
      expect(showToast.mock.calls[0][0]).not.toContain('Failed to fetch');
      expect(showToast.mock.calls[0][0]).not.toContain('ECONNREFUSED');
      expect(warnSpy).toHaveBeenCalledWith(expect.any(String), networkError);

      // 4. controller unreachable on snapshot lookup -> generic failure message (not "already ended").
      showToast.mockClear();
      warnSpy.mockClear();
      api.getRunningAgents.mockResolvedValueOnce({ ok: false, unreachable: true, agents: [], counts: {} });
      triggerStop();
      await waitFor(() => expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].endFailed, 'error'));
      expect(warnSpy).toHaveBeenCalledWith(expect.any(String), 'unreachable');

      // 5. network failure on snapshot lookup -> generic failure message; raw error goes to console only.
      showToast.mockClear();
      warnSpy.mockClear();
      const snapErr = new Error('Network down');
      api.getRunningAgents.mockRejectedValueOnce(snapErr);
      triggerStop();
      await waitFor(() => expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].endFailed, 'error'));
      expect(showToast.mock.calls[0][0]).not.toContain('Network down');
      expect(warnSpy).toHaveBeenCalledWith(expect.any(String), snapErr);

      view.unmount();
    });

    it('maps stop_failed, unknown error codes, and network errors without showing raw codes in AgentGraphTab orphan strip', async () => {
      api.getRunningAgents.mockResolvedValue({
        ok: true,
        agents: [
          {
            backend: 'codex',
            state: 'orphan',
            session_id: null,
            composite_key: null,
            base_session_id: 'orphan-base',
            pid: 789,
            pid_shared: false,
            workdir: '/tmp',
            elapsed_seconds: 12,
          },
        ],
      });

      const view = renderWithLocale(lng, <AgentGraphTab />);
      await screen.findByRole('button', { name: EXPECTED[lng].kill });

      const triggerKill = () => {
        fireEvent.click(screen.getByRole('button', { name: EXPECTED[lng].kill }));
        fireEvent.click(screen.getByRole('button', { name: EXPECTED[lng].confirm }));
      };

      // 1. stop_failed
      api.endRunningAgent.mockResolvedValueOnce({ ok: false, error: 'stop_failed' });
      triggerKill();
      await waitFor(() => expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].stopUnconfirmed, 'error'));
      expect(showToast.mock.calls[0][0]).not.toContain('stop_failed');
      expect(warnSpy).toHaveBeenCalledWith(expect.any(String), 'stop_failed');

      // 2. unknown error code
      showToast.mockClear();
      warnSpy.mockClear();
      api.endRunningAgent.mockResolvedValueOnce({ ok: false, error: 'not_an_owned_process' });
      triggerKill();
      await waitFor(() => expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].endFailed, 'error'));
      expect(showToast.mock.calls[0][0]).not.toContain('not_an_owned_process');
      expect(warnSpy).toHaveBeenCalledWith(expect.any(String), 'not_an_owned_process');

      // 3. network failure
      showToast.mockClear();
      warnSpy.mockClear();
      const networkError = new Error('socket hang up');
      api.endRunningAgent.mockRejectedValueOnce(networkError);
      triggerKill();
      await waitFor(() => expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].endFailed, 'error'));
      expect(showToast.mock.calls[0][0]).not.toContain('socket hang up');
      expect(warnSpy).toHaveBeenCalledWith(expect.any(String), networkError);

      view.unmount();
    });
  });
});
