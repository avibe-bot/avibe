/** @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import type { ReactElement } from 'react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiFetch = vi.hoisted(() => vi.fn());
const showToast = vi.hoisted(() => vi.fn());

vi.mock('../../lib/apiFetch', () => ({ apiFetch }));
vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast }) }));

vi.stubGlobal('ResizeObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
});

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { ApiProvider } from '../../context/ApiContext';
import type { AgentGraphNode } from '../../lib/agentGraph';
import { AgentGraphDetail } from './AgentGraphDetail';

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });

function renderWithRealTransport(lng: 'en' | 'zh', ui: ReactElement) {
  const i18n = createInstance();
  void i18n.use(initReactI18next).init({
    lng,
    fallbackLng: false,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return render(
    <I18nextProvider i18n={i18n}>
      <MemoryRouter>
        <ApiProvider>{ui}</ApiProvider>
      </MemoryRouter>
    </I18nextProvider>,
  );
}

const EXPECTED = {
  en: {
    endFailed: "It didn't stop. Try again.",
    stopUnconfirmed: "Couldn't confirm that it stopped. You can press again.",
    visibilityFailed: "That didn't change. Try again.",
    stop: 'Stop',
    confirm: 'Confirm',
    toForeground: 'Move to foreground',
    toBackground: 'Hide',
  },
  zh: {
    endFailed: '没有停下，再试一次。',
    stopUnconfirmed: '没能确认它已停下，可以再点一次。',
    visibilityFailed: '没有改成，再试一次。',
    stop: '停止',
    confirm: '确认',
    toForeground: '移到前台',
    toBackground: '隐藏',
  },
} as const;

const makeNode = (over: Partial<AgentGraphNode> = {}): AgentGraphNode => ({
  session_id: 'sesreal01',
  title: 'Real transport session',
  agent_name: 'codex',
  agent_display_name: 'codex',
  agent_backend: 'codex',
  backend_display_name: null,
  model: null,
  reasoning_effort: null,
  status: 'active',
  live: true,
  visibility: 'background',
  scope_id: null,
  project_id: null,
  scope_label: 'avibe',
  platform: 'avibe',
  workdir: '/tmp',
  openable_in_chat: true,
  created_at: '2026-12-24T08:00:00Z',
  last_active_at: '2026-12-24T08:05:00Z',
  elapsed_seconds: 12,
  run_counts: { total: 1, running: 1 },
  ...over,
});

describe('AgentGraphDetail error toasts through real ApiProvider transport', () => {
  const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
  const originalExecCommand = Object.getOwnPropertyDescriptor(document, 'execCommand');
  let warnSpy: ReturnType<typeof vi.spyOn>;
  let errorSpy: ReturnType<typeof vi.spyOn>;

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
    apiFetch.mockReset();
    showToast.mockReset();
    warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
  });

  afterEach(() => {
    cleanup();
    warnSpy.mockRestore();
    errorSpy.mockRestore();
    window.localStorage.clear();
    if (originalClipboard) Object.defineProperty(navigator, 'clipboard', originalClipboard);
    else delete (navigator as { clipboard?: unknown }).clipboard;
    if (originalExecCommand) Object.defineProperty(document, 'execCommand', originalExecCommand);
    else delete (document as { execCommand?: unknown }).execCommand;
  });

  describe.each(['en', 'zh'] as const)('locale %s', (lng) => {
    it('shows exactly one endFailedToast and no shared transport toast when GET /api/running-agents returns 500 before Stop', async () => {
      const node = makeNode({ status: 'active' });
      apiFetch.mockResolvedValueOnce(jsonResponse({ ok: false, error: 'internal_snapshot_error' }, 500));

      const view = renderWithRealTransport(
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

      await waitFor(() => expect(showToast).toHaveBeenCalledTimes(1));
      expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].endFailed, 'error');
      expect(showToast.mock.calls[0][0]).not.toContain('/api/running-agents');
      expect(showToast.mock.calls[0][0]).not.toContain('500');
      expect(apiFetch).toHaveBeenCalledTimes(1);
      expect(apiFetch).toHaveBeenCalledWith('/api/running-agents');
      expect(errorSpy).not.toHaveBeenCalled();
      expect(warnSpy).toHaveBeenCalledTimes(1);

      view.unmount();
    });

    it('shows exactly one stopUnconfirmedToast through real transport when POST /api/running-agents/end returns a failure code', async () => {
      const node = makeNode({ status: 'active' });
      apiFetch
        .mockResolvedValueOnce(
          jsonResponse({
            ok: true,
            agents: [
              {
                backend: 'codex',
                state: 'active',
                session_id: node.session_id,
                composite_key: null,
                base_session_id: node.session_id,
                pid: 321,
              },
            ],
            counts: { total: 1, active: 1, idle: 0, orphan: 0, by_backend: { codex: 1 } },
          }),
        )
        .mockResolvedValueOnce(jsonResponse({ ok: false, error: 'process_not_alive', process_killed: true }, 409));

      const view = renderWithRealTransport(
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

      await waitFor(() => expect(showToast).toHaveBeenCalledTimes(1));
      expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].stopUnconfirmed, 'error');
      expect(showToast.mock.calls[0][0]).not.toContain('process_not_alive');
      expect(errorSpy).not.toHaveBeenCalled();
      expect(warnSpy).toHaveBeenCalledWith(expect.any(String), 'process_not_alive');

      view.unmount();
    });

    it.each([
      ['background', 'toForeground'],
      ['foreground', 'toBackground'],
    ] as const)('shows exactly one visibilityChangeFailed toast and no shared transport toast when PATCH visibility returns 500 (%s)', async (visibility, labelKey) => {
      const node = makeNode({ status: 'idle', visibility });
      apiFetch.mockResolvedValueOnce(jsonResponse({ ok: false, error: 'db_write_error' }, 500));

      const view = renderWithRealTransport(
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

      fireEvent.click(screen.getByRole('button', { name: EXPECTED[lng][labelKey] }));

      await waitFor(() => expect(showToast).toHaveBeenCalledTimes(1));
      expect(showToast).toHaveBeenCalledWith(EXPECTED[lng].visibilityFailed, 'error');
      expect(showToast.mock.calls[0][0]).not.toContain('db_write_error');
      expect(showToast.mock.calls[0][0]).not.toContain('500');
      expect(errorSpy).not.toHaveBeenCalled();
      expect(warnSpy).toHaveBeenCalledTimes(1);

      view.unmount();
    });
  });
});
