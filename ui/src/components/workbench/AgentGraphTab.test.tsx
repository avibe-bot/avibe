/** @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { BotsContext, type BotsState } from '../../context/BotsContext';
import { AgentGraphTab } from './AgentGraphTab';
import { AgentGraphDetail } from './AgentGraphDetail';
import type { AgentGraphNode } from '../../lib/agentGraph';

const api = {
  getAgentsGraph: vi.fn(),
  getRunningAgents: vi.fn(),
  listProjects: vi.fn(),
  connectWorkbenchEvents: vi.fn(),
  endRunningAgent: vi.fn(),
};

vi.mock('../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

vi.stubGlobal('ResizeObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
});

function renderTab() {
  return render(
    <MemoryRouter>
      <AgentGraphTab />
    </MemoryRouter>,
  );
}

const modeRadio = (key: 'active' | 'withHistory') =>
  screen.getByRole('radio', { name: `agents.graph.filters.${key}` });

describe('AgentGraphTab 活跃/含历史 mode', () => {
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

  it('opens on 活跃 every visit, even after choosing 含历史 or with an older stored choice', async () => {
    // What earlier builds stored when the user left the tab on 含历史.
    window.localStorage.setItem('avibe.agents.graph-mode.v1', 'history');

    const first = renderTab();
    expect(modeRadio('active').getAttribute('aria-checked')).toBe('true');
    await waitFor(() =>
      expect(api.getAgentsGraph).toHaveBeenLastCalledWith(expect.objectContaining({ includeEnded: false })),
    );

    fireEvent.click(modeRadio('withHistory'));
    expect(modeRadio('withHistory').getAttribute('aria-checked')).toBe('true');
    await waitFor(() =>
      expect(api.getAgentsGraph).toHaveBeenLastCalledWith(expect.objectContaining({ includeEnded: true })),
    );

    // Leave the tab and come back.
    first.unmount();
    api.getAgentsGraph.mockClear();
    renderTab();

    expect(modeRadio('active').getAttribute('aria-checked')).toBe('true');
    await waitFor(() => expect(api.getAgentsGraph).toHaveBeenCalled());
    expect(api.getAgentsGraph).toHaveBeenLastCalledWith(expect.objectContaining({ includeEnded: false }));
  });

  it('opens with disabled triggers hidden every visit, even after showing them or with an older stored choice', () => {
    // What earlier builds stored when the user turned 显示已禁用 on.
    window.localStorage.setItem('vibe-remote:graph-show-disabled', '1');
    const showDisabled = () => screen.getByRole('switch', { name: 'agents.graph.legend.showDisabled' });

    const first = renderTab();
    expect(showDisabled().getAttribute('aria-checked')).toBe('false');
    fireEvent.click(showDisabled());
    expect(showDisabled().getAttribute('aria-checked')).toBe('true');
    // The choice is not stored.
    expect(window.localStorage.getItem('vibe-remote:graph-show-disabled')).toBe('1');

    // Leave the tab and come back.
    first.unmount();
    renderTab();
    expect(showDisabled().getAttribute('aria-checked')).toBe('false');
  });
});

describe('AgentGraphDetail backend badge deduplication scope', () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  const makeNode = (over: Partial<AgentGraphNode>): AgentGraphNode => ({
    session_id: 'sesdetail01',
    title: 'Detail check',
    agent_name: 'claude',
    agent_display_name: 'claude',
    agent_backend: 'claude',
    backend_display_name: null,
    model: null,
    reasoning_effort: null,
    status: 'succeeded',
    live: false,
    scope_id: null,
    project_id: null,
    scope_label: 'avibe',
    platform: 'avibe',
    workdir: null,
    openable_in_chat: true,
    created_at: '2026-12-05T08:00:00Z',
    last_active_at: '2026-12-05T08:05:00Z',
    elapsed_seconds: null,
    run_counts: { total: 1, running: 0 },
    ...over,
  });

  it('keeps the backend badge for built-in backends even when equal to the Agent name, and deduplicates configured backends', () => {
    const builtinNode = makeNode({ agent_name: 'claude', agent_display_name: 'claude', agent_backend: 'claude' });
    const builtinView = render(
      <MemoryRouter>
        <AgentGraphDetail
          node={builtinNode}
          nodesById={new Map([[builtinNode.session_id, builtinNode]])}
          edges={[]}
          triggersById={new Map()}
          onClose={vi.fn()}
          onSelectNode={vi.fn()}
          onRefresh={vi.fn()}
        />
      </MemoryRouter>,
    );
    expect(builtinView.getAllByText('claude')).toHaveLength(2);
    builtinView.unmount();

    const rawId = 'assistant-0123456789abcdef';
    const configuredNode = makeNode({
      agent_name: rawId,
      agent_display_name: 'Kimi 编程助手',
      agent_backend: rawId,
      backend_display_name: 'Kimi 编程助手',
    });
    const configuredView = render(
      <MemoryRouter>
        <AgentGraphDetail
          node={configuredNode}
          nodesById={new Map([[configuredNode.session_id, configuredNode]])}
          edges={[]}
          triggersById={new Map()}
          onClose={vi.fn()}
          onSelectNode={vi.fn()}
          onRefresh={vi.fn()}
        />
      </MemoryRouter>,
    );
    expect(configuredView.getAllByText('Kimi 编程助手')).toHaveLength(1);
    expect(configuredView.container.textContent).not.toContain(rawId);
  });
});

describe('AgentGraphTab SSE refresh coalescing', () => {
  beforeEach(() => {
    api.getAgentsGraph.mockResolvedValue({ ok: true, nodes: [], edges: [], triggers: [] });
    api.getRunningAgents.mockResolvedValue({ ok: true, agents: [] });
    api.listProjects.mockResolvedValue({ projects: [] });
  });

  afterEach(() => {
    vi.useRealTimers();
    cleanup();
    vi.clearAllMocks();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
  });

  it('coalesces a burst of SSE events into one background refresh and defers while hidden', async () => {
    vi.useFakeTimers();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    let handlers: Record<string, (() => void) | undefined> = {};
    api.connectWorkbenchEvents.mockImplementation((h: Record<string, (() => void) | undefined>) => {
      handlers = h;
      return () => {};
    });

    const view = renderTab();
    await vi.advanceTimersByTimeAsync(0);
    expect(api.getAgentsGraph).toHaveBeenCalledTimes(1);
    api.getAgentsGraph.mockClear();

    // Burst of 10 events across concurrent agents should collapse into a single trailing fetch.
    for (let i = 0; i < 2; i += 1) {
      handlers.onRunsUpdated?.();
      handlers.onTurnStart?.();
      handlers.onTurnEnd?.();
      handlers.onSessionStatus?.();
      handlers.onSessionActivity?.();
    }
    await vi.advanceTimersByTimeAsync(300);
    expect(api.getAgentsGraph).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(350);
    expect(api.getAgentsGraph).toHaveBeenCalledTimes(1);

    // Events arriving while hidden must wait until the tab becomes visible again.
    api.getAgentsGraph.mockClear();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    handlers.onRunsUpdated?.();
    handlers.onSessionActivity?.();
    await vi.advanceTimersByTimeAsync(2000);
    expect(api.getAgentsGraph).not.toHaveBeenCalled();

    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(0);
    expect(api.getAgentsGraph).toHaveBeenCalledTimes(1);

    // Quick visible -> event -> hide -> event -> visible within 600ms clears the
    // pending coalesce timer so it fires only one catch-up fetch, not two.
    api.getAgentsGraph.mockClear();
    handlers.onTurnStart?.();
    await vi.advanceTimersByTimeAsync(200);
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    handlers.onTurnEnd?.();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(1000);
    expect(api.getAgentsGraph).toHaveBeenCalledTimes(1);

    view.unmount();
  });
});

describe('what one partner started', () => {
  afterEach(() => { cleanup(); vi.clearAllMocks(); });

  it('is found also while the partner itself is at rest, and leaves nothing to filter', async () => {
    const node = (session_id: string, title: string, status: AgentGraphNode['status']) => ({
      session_id, title, status, live: status === 'active', agent_name: 'vibey', agent_backend: 'vibey', model: null, reasoning_effort: null,
      scope_id: null, project_id: null, scope_label: null, platform: null, workdir: null, openable_in_chat: true,
      created_at: '2026-12-26T00:00:00Z', last_active_at: null, elapsed_seconds: 5, run_counts: { total: 1, running: 1 },
    });
    // As the server: an edge comes only with both its ends, and an ended Session only where ended ones do.
    api.getAgentsGraph.mockImplementation(async (params: { includeEnded?: boolean }) => ({
      ok: true, triggers: [], trigger_nodes: [],
      nodes: [...(params.includeEnded ? [node('ses_cso', 'Security', 'succeeded')] : []), node('ses_child', 'Audit the tokens', 'active'), node('ses_other', 'Somebody else', 'active')],
      edges: params.includeEnded ? [{ kind: 'spawn', from: 'ses_cso', to: 'ses_child' }] : [],
    }));
    api.getRunningAgents.mockResolvedValue({ ok: true, agents: [] });
    api.listProjects.mockResolvedValue({ projects: [] });
    api.connectWorkbenchEvents.mockReturnValue(() => {});
    const cso = { handle: 'cso', display_name: 'Security', agent_name: 'cso', session_id: 'ses_cso', role: '', avatar: null, builtin: false, hide_details: true };
    render(
      <BotsContext.Provider value={{ bots: [cso], displayName: () => 'Security' } as unknown as BotsState}>
        <MemoryRouter><AgentGraphTab fromHandle="cso" onClearFrom={vi.fn()} /></MemoryRouter>
      </BotsContext.Provider>,
    );
    expect(await screen.findByText('Audit the tokens')).toBeTruthy();
    expect(screen.queryByText('Somebody else')).toBeNull();
    expect(screen.queryByRole('radio')).toBeNull();
    expect(screen.queryByRole('switch')).toBeNull();
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(screen.getByRole('button', { name: 'agents.graph.filters.clearFrom' })).toBeTruthy();
  });
});
