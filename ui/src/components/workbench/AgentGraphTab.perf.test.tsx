/** @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { AgentGraphNode, AgentGraphResult } from '../../lib/agentGraph';
import { AgentGraphTab } from './AgentGraphTab';

const counters = vi.hoisted(() => ({
  canvasRenders: 0,
  orphanStripRenders: 0,
  detailRenders: 0,
  openChatRefs: new Set<unknown>(),
  lastSelectNode: null as null | ((id: string) => void),
}));

const api = vi.hoisted(() => ({
  getAgentsGraph: vi.fn(),
  getRunningAgents: vi.fn(),
  listProjects: vi.fn(),
  connectWorkbenchEvents: vi.fn(),
  endRunningAgent: vi.fn(),
}));

vi.mock('../../context/ApiContext', () => ({ useApi: () => api }));
vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('../../lib/useIsDesktop', () => ({ useIsDesktop: () => true }));

vi.mock('./AgentGraphCanvas', () => ({
  AgentGraphCanvas: (props: {
    nodes: AgentGraphNode[];
    onSelectNode: (id: string) => void;
    onOpenChat: (id: string) => void;
  }) => {
    counters.canvasRenders += 1;
    counters.openChatRefs.add(props.onOpenChat);
    counters.lastSelectNode = props.onSelectNode;
    return <div data-testid="graph-canvas">{props.nodes.length}</div>;
  },
}));

vi.mock('./AgentGraphOrphanStrip', () => ({
  AgentGraphOrphanStrip: () => {
    counters.orphanStripRenders += 1;
    return null;
  },
}));

vi.mock('./AgentGraphDetail', () => ({
  AgentGraphDetail: ({ node }: { node: AgentGraphNode }) => {
    counters.detailRenders += 1;
    return <div data-testid="graph-detail">{node.session_id}</div>;
  },
}));

vi.stubGlobal('ResizeObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
});
if (typeof Element !== 'undefined' && !Element.prototype.scrollIntoView) {
  Element.prototype.scrollIntoView = vi.fn();
}

function makeGraph(nodeCount: number): AgentGraphResult {
  const nodes: AgentGraphNode[] = Array.from({ length: nodeCount }, (_, i) => ({
    session_id: `ses_${i}`,
    title: `Agent Session ${i}`,
    agent_name: 'vibey',
    agent_display_name: 'Vibey',
    agent_backend: 'vibey',
    backend_display_name: 'Vibey',
    model: 'gpt-5',
    reasoning_effort: 'high',
    status: i < 5 ? 'running' : 'succeeded',
    live: i < 5,
    scope_id: 'avibe::project::p1',
    project_id: 'p1',
    scope_label: 'avibe',
    platform: 'avibe',
    workdir: '/tmp/avibe',
    openable_in_chat: true,
    created_at: '2026-12-05T08:00:00Z',
    last_active_at: '2026-12-05T08:05:00Z',
    elapsed_seconds: 12,
    run_counts: { total: 1, running: i < 5 ? 1 : 0 },
  }));
  return {
    ok: true,
    window: '24h',
    nodes,
    trigger_nodes: [],
    edges: [],
    counts: { active: 5, queued: 0, total: nodeCount },
    truncated: false,
  };
}

describe('AgentGraphTab scale & render isolation', () => {
  let sseHandlers: Record<string, (() => void) | undefined> = {};

  beforeEach(() => {
    vi.useFakeTimers();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    counters.canvasRenders = 0;
    counters.orphanStripRenders = 0;
    counters.detailRenders = 0;
    counters.openChatRefs.clear();
    counters.lastSelectNode = null;
    sseHandlers = {};
    api.getAgentsGraph.mockImplementation(() => Promise.resolve(makeGraph(100)));
    api.getRunningAgents.mockImplementation(() => Promise.resolve({ ok: true, agents: [] }));
    api.listProjects.mockResolvedValue({ projects: [{ id: 'p1', display_name: 'avibe' }] });
    api.connectWorkbenchEvents.mockImplementation((h: Record<string, (() => void) | undefined>) => {
      sseHandlers = h;
      return () => {};
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    cleanup();
    vi.clearAllMocks();
  });

  it('isolates search typing, keeps onOpenChat stable across selection, and skips canvas renders on unchanged SSE polls', async () => {
    render(
      <MemoryRouter>
        <AgentGraphTab />
      </MemoryRouter>,
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByTestId('graph-canvas').textContent).toBe('100');

    // 1. Typing 20 keystrokes into search input must cause ZERO canvas or orphan-strip re-renders.
    counters.canvasRenders = 0;
    counters.orphanStripRenders = 0;
    const searchInput = screen.getByRole('combobox');
    fireEvent.focus(searchInput);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    let typed = '';
    for (const ch of 'Agent Session 42 xyz') {
      typed += ch;
      fireEvent.change(searchInput, { target: { value: typed } });
    }
    expect(counters.canvasRenders).toBe(0);
    expect(counters.orphanStripRenders).toBe(0);

    // 2. Selecting 10 different nodes keeps onOpenChat strictly reference-stable (never rebuilds RF nodes).
    for (let i = 0; i < 10; i += 1) {
      act(() => {
        counters.lastSelectNode?.(`ses_${i}`);
      });
    }
    expect(counters.openChatRefs.size).toBe(1);
    expect(screen.getByTestId('graph-detail').textContent).toBe('ses_9');

    // 3. 10 consecutive SSE refreshes returning structurally identical fresh JSON payloads
    // must bail out with ZERO canvas / orphan-strip / detail re-renders.
    counters.canvasRenders = 0;
    counters.orphanStripRenders = 0;
    counters.detailRenders = 0;
    for (let i = 0; i < 10; i += 1) {
      act(() => {
        sseHandlers.onRunsUpdated?.();
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(650);
      });
    }
    expect(counters.canvasRenders).toBe(0);
    expect(counters.orphanStripRenders).toBe(0);
    expect(counters.detailRenders).toBe(0);

    // 4. Switching mode filter keeps the SSE EventSource connection alive without reconnecting.
    expect(api.connectWorkbenchEvents).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('radio', { name: 'agents.graph.filters.withHistory' }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(api.connectWorkbenchEvents).toHaveBeenCalledTimes(1);
  });

  it('refreshes inactive graph nodes when a poll crosses a relative-time bucket while staying quiet within the same bucket', async () => {
    const startMs = Date.UTC(2026, 11, 11, 12, 1, 0);
    vi.setSystemTime(startMs);
    const inactiveAt = new Date(startMs - 60_000).toISOString(); // 1 minute ago
    const makeInactiveGraph = (): AgentGraphResult => ({
      ok: true,
      window: '24h',
      nodes: [
        {
          ...makeGraph(1).nodes[0],
          session_id: 'ses_inactive',
          status: 'succeeded',
          live: false,
          last_active_at: inactiveAt,
          run_counts: { total: 1, running: 0 },
        },
      ],
      trigger_nodes: [],
      edges: [],
      counts: { active: 0, queued: 0, total: 1 },
      truncated: false,
    });
    api.getAgentsGraph.mockImplementation(() => Promise.resolve(makeInactiveGraph()));

    render(
      <MemoryRouter>
        <AgentGraphTab />
      </MemoryRouter>,
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getByTestId('graph-canvas').textContent).toBe('1');

    // Within the same 1-minute bucket (+15 s), unchanged polls cause ZERO canvas renders.
    counters.canvasRenders = 0;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(counters.canvasRenders).toBe(0);

    // Crossing the 1-minute → 2-minute rounding boundary (+45 s → total +60 s) refreshes the node on poll.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(45_000);
    });
    expect(counters.canvasRenders).toBe(1);
  });
});
