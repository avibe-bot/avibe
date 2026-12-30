/* @vitest-environment jsdom */

import { StrictMode, useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';

import type { WorkbenchProject } from '@/context/ApiContext';
import { REMOTE_AUTH_STATE_EVENT } from '@/lib/remoteAuth';
import {
  HOLD_RELEASE_DELAY_MS,
  TopicListHoldProvider,
  useCommitOwnTopicAction,
  useHeldTopicRows,
  useHeldTopicTree,
  useHoldTopicList,
  useTopicListHoldController,
} from './heldOrder';
import type { TopicRowData } from './types';

function makeTopic(id: string, overrides: Partial<TopicRowData> = {}): TopicRowData {
  return {
    id,
    scope_id: 'avibe::project::proj_alpha',
    project_id: 'proj_alpha',
    title: `Topic ${id}`,
    agent_id: 'agent_vibey',
    agent_name: 'vibey',
    agent_backend: 'vibey',
    agent_variant: null,
    model: null,
    reasoning_effort: null,
    status: 'active',
    pinned: false,
    agent_status: 'idle',
    workdir: '/workspace/alpha',
    native_session_id: `native_${id}`,
    created_at: '2026-12-20T00:00:00Z',
    updated_at: '2026-12-20T00:00:00Z',
    last_active_at: '2026-12-20T00:00:00Z',
    partner: null,
    sentence: { text: `Sentence for ${id}`, message_id: `msg_${id}`, at: '2026-12-23T08:00:00Z' },
    sorted_at: '2026-12-23T08:00:00Z',
    capabilities: { can_chat: true, can_move: true, can_edit: true },
    ...overrides,
  };
}

const PROJECT_ALPHA: WorkbenchProject = {
  id: 'proj_alpha',
  scope_id: 'avibe::project::proj_alpha',
  display_name: 'Alpha Studio',
  folder_path: '/workspace/alpha',
  created_at: '2026-12-01T00:00:00Z',
  last_active_at: '2026-12-23T08:00:00Z',
  archived: false,
  capabilities: { can_chat: true, has_folder: true },
};

describe('heldOrder (the list stands still under his finger)', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it('keeps row 3 fixed across 20 live events in 2s under a touch, lets the tap open row 3, then reorders once after 1s', () => {
    const opened: string[] = [];
    const renderedOrders: string[][] = [];

    function Harness({ rows }: { rows: TopicRowData[] }) {
      const hold = useTopicListHoldController();
      const held = useHeldTopicRows(hold, 'proj_alpha', {
        rows,
        total: rows.length,
        hasMore: false,
        showAll: false,
      });
      const shown = held.rows ?? [];
      renderedOrders.push(shown.map((r) => r.id));
      return (
        <div data-testid="list" {...hold.bind}>
          {shown.map((row) => (
            <button
              key={row.id}
              type="button"
              data-testid={`row-${row.id}`}
              onClick={() => opened.push(row.id)}
            >
              <span>{row.title}</span>
              <span data-testid={`sentence-${row.id}`}>{row.sentence?.text}</span>
              <span data-testid={`status-${row.id}`}>{row.agent_status}</span>
            </button>
          ))}
        </div>
      );
    }

    const initial = [
      makeTopic('r1'),
      makeTopic('r2'),
      makeTopic('r3'),
      makeTopic('r4'),
      makeTopic('r5'),
    ];
    const view = render(<Harness rows={initial} />);

    // Finger goes down on row 3.
    const row3 = screen.getByTestId('row-r3');
    fireEvent.touchStart(row3, { touches: [{ clientX: 40, clientY: 120 }] });

    // 20 live events arrive over 2000ms: reshuffling order, inserting new rows, dropping r1,
    // and updating row 3's sentence + running status in place.
    for (let i = 1; i <= 20; i += 1) {
      act(() => {
        vi.advanceTimersByTime(100);
      });
      const latestRows = [
        makeTopic(`new_${i}`),
        makeTopic('r5', { sentence: { text: `Update ${i}`, message_id: `m5_${i}`, at: '2026-12-23T09:00:00Z' } }),
        makeTopic('r4'),
        makeTopic('r3', {
          agent_status: 'running',
          sentence: { text: `Live sentence ${i}`, message_id: `m3_${i}`, at: '2026-12-23T09:00:00Z' },
        }),
        makeTopic('r2'),
      ];
      view.rerender(<Harness rows={latestRows} />);
    }

    // Row 3 is STILL in slot index 2; r1 has not left and new_20 has not popped in.
    const buttonsBeforeRelease = screen.getAllByRole('button');
    expect(buttonsBeforeRelease.map((btn) => btn.getAttribute('data-testid'))).toEqual([
      'row-r1',
      'row-r2',
      'row-r3',
      'row-r4',
      'row-r5',
    ]);
    // In-row content kept updating live while frozen.
    expect(screen.getByTestId('sentence-r3').textContent).toBe('Live sentence 20');
    expect(screen.getByTestId('status-r3').textContent).toBe('running');

    // Finger lifts and completes the tap on row 3 -> opens row 3.
    fireEvent.touchEnd(row3, { touches: [] });
    fireEvent.click(row3);
    expect(opened).toEqual(['r3']);

    // Still held during the 1s cooldown after lift.
    act(() => {
      vi.advanceTimersByTime(HOLD_RELEASE_DELAY_MS - 1);
    });
    expect(screen.getAllByRole('button').map((btn) => btn.getAttribute('data-testid'))).toEqual([
      'row-r1',
      'row-r2',
      'row-r3',
      'row-r4',
      'row-r5',
    ]);

    // At 1000ms, ONE single release reorders directly to the latest live order.
    const rendersBeforeRelease = renderedOrders.length;
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(renderedOrders.length - rendersBeforeRelease).toBe(1);
    expect(screen.getAllByRole('button').map((btn) => btn.getAttribute('data-testid'))).toEqual([
      'row-new_20',
      'row-r5',
      'row-r4',
      'row-r3',
      'row-r2',
    ]);
  });

  it('holds while mouse moves or external menu is open, and never holds back own actions', () => {
    function ExternalMenu({ open }: { open: boolean }) {
      useHoldTopicList(open);
      const commitOwn = useCommitOwnTopicAction();
      return (
        <button
          type="button"
          data-testid="commit-own"
          onClick={() => commitOwn({ topic: 'root_new' })}
        >
          commit
        </button>
      );
    }

    function TreeHarness({
      rootRows,
      projectRows,
      open,
      menuOpen,
    }: {
      rootRows: TopicRowData[];
      projectRows: TopicRowData[];
      open: boolean;
      menuOpen: boolean;
    }) {
      const hold = useTopicListHoldController();
      const held = useHeldTopicTree(hold, {
        root: { rows: rootRows, total: rootRows.length, hasMore: false, showAll: false },
        projects: [
          {
            project: PROJECT_ALPHA,
            open,
            slice: {
              rows: open ? projectRows : [],
              total: projectRows.length,
              hasMore: false,
              showAll: false,
            },
          },
        ],
      });
      return (
        <TopicListHoldProvider controller={hold}>
          <div data-testid="tree" {...hold.bind}>
            <div data-testid="root-count">{held.root.rows?.length ?? 0}</div>
            <div data-testid="project-open">{String(held.projects?.[0]?.open ?? false)}</div>
            <div data-testid="project-ids">
              {(held.projects?.[0]?.slice.rows ?? []).map((r) => r.id).join(',')}
            </div>
            <ExternalMenu open={menuOpen} />
          </div>
        </TopicListHoldProvider>
      );
    }

    const baseRows = [makeTopic('a'), makeTopic('b')];
    const view = render(
      <TreeHarness rootRows={[]} projectRows={baseRows} open={false} menuOpen={true} />,
    );

    // While menu is open: a live root topic arrives -> root stays 0 so nothing above shifts height.
    view.rerender(
      <TreeHarness rootRows={[makeTopic('root_new', { project_id: null })]} projectRows={[makeTopic('b'), makeTopic('a')]} open={false} menuOpen={true} />,
    );
    expect(screen.getByTestId('root-count').textContent).toBe('0');

    // User opens the Project (own action) while still held -> opens immediately.
    view.rerender(
      <TreeHarness rootRows={[makeTopic('root_new', { project_id: null })]} projectRows={[makeTopic('b'), makeTopic('a')]} open={true} menuOpen={true} />,
    );
    expect(screen.getByTestId('project-open').textContent).toBe('true');
    expect(screen.getByTestId('project-ids').textContent).toBe('b,a');
    // Root above is STILL frozen at 0!
    expect(screen.getByTestId('root-count').textContent).toBe('0');

    // User commits their own action (e.g., move/pin/archive) -> syncs immediately even while menu hold is still active.
    fireEvent.click(screen.getByTestId('commit-own'));
    expect(screen.getByTestId('root-count').textContent).toBe('1');

    // Close menu -> holds for 1s, then releases.
    view.rerender(
      <TreeHarness rootRows={[makeTopic('root_new', { project_id: null })]} projectRows={[makeTopic('c'), makeTopic('b')]} open={true} menuOpen={false} />,
    );
    expect(screen.getByTestId('project-ids').textContent).toBe('b,a');
    act(() => {
      vi.advanceTimersByTime(HOLD_RELEASE_DELAY_MS);
    });
    expect(screen.getByTestId('project-ids').textContent).toBe('c,b');
  });

  it('appends rows immediately on commitLoadMore without reordering existing frozen rows or consuming early on background arrivals', () => {
    function PagingHarness({ rows, hasMore, loadingMore = false }: { rows: TopicRowData[]; hasMore: boolean; loadingMore?: boolean }) {
      const hold = useTopicListHoldController();
      const held = useHeldTopicRows(hold, 'proj_alpha', {
        rows,
        total: 10,
        hasMore,
        loadingMore,
        showAll: hasMore,
      });
      const [expanded, setExpanded] = useState(false);
      return (
        <div data-testid="pager" {...hold.bind}>
          <div data-testid="ids">{(held.rows ?? []).map((r) => r.id).join(',')}</div>
          <button
            type="button"
            data-testid="load-more"
            onClick={() => {
              hold.commitLoadMore('proj_alpha');
              setExpanded(true);
            }}
          >
            {expanded ? 'loading' : 'more'}
          </button>
        </div>
      );
    }

    const view = render(<PagingHarness rows={[makeTopic('r1'), makeTopic('r2')]} hasMore />);
    // Mouse moves over list -> held.
    fireEvent.pointerMove(screen.getByTestId('pager'), { pointerType: 'mouse' });
    // Background live topic arrives while held -> stays hidden.
    view.rerender(<PagingHarness rows={[makeTopic('bg_1'), makeTopic('r1'), makeTopic('r2')]} hasMore />);
    expect(screen.getByTestId('ids').textContent).toBe('r1,r2');

    // User clicks load more -> loadingMore becomes true; background bg_1 must NOT consume the pending expand.
    fireEvent.click(screen.getByTestId('load-more'));
    view.rerender(<PagingHarness rows={[makeTopic('bg_1'), makeTopic('r1'), makeTopic('r2')]} hasMore loadingMore />);
    expect(screen.getByTestId('ids').textContent).toBe('r1,r2');

    // Server responds with reordered top + newly appended r3, r4 (`loadingMore: false`).
    view.rerender(
      <PagingHarness rows={[makeTopic('bg_1'), makeTopic('r2'), makeTopic('r1'), makeTopic('r3'), makeTopic('r4')]} hasMore={false} loadingMore={false} />,
    );
    // Own load-more appended r3, r4 immediately WITHOUT reordering frozen r1, r2 or leaking bg_1!
    expect(screen.getByTestId('ids').textContent).toBe('r1,r2,r3,r4');
  });

  it('shows every row the next page brought under a held tree, also one that ranks above a row he sees, and nothing that waited before', () => {
    function Tree({ ids, hasMore, loadingMore = false, limit }: { ids: string[]; hasMore: boolean; loadingMore?: boolean; limit: number }) {
      const hold = useTopicListHoldController();
      const slice = { rows: ids.map((id) => makeTopic(id)), limit, total: 5, hasMore, loadingMore, showAll: hasMore };
      const held = useHeldTopicTree(hold, { root: { rows: [], total: 0, hasMore: false, showAll: false }, projects: [{ project: PROJECT_ALPHA, open: true, slice }] });
      const shown = held.projects?.[0]?.slice;
      return (
        <div data-testid="tree" {...hold.bind}>
          <div data-testid="ids">{(shown?.rows ?? []).map((row) => row.id).join(',')}</div>
          {shown?.showAll && <button type="button" onClick={() => hold.commitLoadMore(PROJECT_ALPHA.id)}>more</button>}
        </div>
      );
    }
    const view = render(<Tree ids={['a', 'z']} hasMore limit={2} />);
    fireEvent.pointerMove(screen.getByTestId('tree'), { pointerType: 'mouse' });
    view.rerender(<Tree ids={['new', 'a', 'z']} hasMore limit={3} />);
    fireEvent.click(screen.getByRole('button', { name: 'more' }));
    view.rerender(<Tree ids={['new', 'a', 'z']} hasMore loadingMore limit={10} />);
    expect(screen.getByTestId('ids').textContent).toBe('a,z');
    // `z` was in the first page and stands last once all are there.
    view.rerender(<Tree ids={['new', 'a', 'b', 'c', 'z']} hasMore={false} limit={10} />);
    expect(screen.getByTestId('ids').textContent).toBe('a,z,b,c');
    expect(screen.queryByRole('button', { name: 'more' })).toBeNull();
    fireEvent.pointerLeave(screen.getByTestId('tree'), { pointerType: 'mouse' });
    act(() => void vi.advanceTimersByTime(HOLD_RELEASE_DELAY_MS));
    expect(screen.getByTestId('ids').textContent).toBe('new,a,b,c,z');
  });

  it('releases mouse-button hold properly after React StrictMode effect replay', () => {
    function MouseHarness({ rows }: { rows: TopicRowData[] }) {
      const hold = useTopicListHoldController();
      const held = useHeldTopicRows(hold, 'proj_alpha', {
        rows,
        total: rows.length,
        hasMore: false,
        showAll: false,
      });
      return (
        <div data-testid="strict-list" {...hold.bind}>
          {(held.rows ?? []).map((r) => r.id).join(',')}
        </div>
      );
    }

    const view = render(
      <StrictMode>
        <MouseHarness rows={[makeTopic('a'), makeTopic('b')]} />
      </StrictMode>,
    );

    const list = screen.getByTestId('strict-list');
    fireEvent.pointerDown(list, { pointerType: 'mouse', button: 0 });
    view.rerender(
      <StrictMode>
        <MouseHarness rows={[makeTopic('b'), makeTopic('a')]} />
      </StrictMode>,
    );
    expect(list.textContent).toBe('a,b');

    // Release outside the list on window -> must release after 1s even under StrictMode.
    fireEvent.pointerUp(window, { pointerType: 'mouse', button: 0 });
    act(() => {
      vi.advanceTimersByTime(HOLD_RELEASE_DELAY_MS);
    });
    expect(list.textContent).toBe('b,a');
  });

  it('stays held under a resting finger after scroll-triggered pointercancel until touchend + 1s', () => {
    const renderedOrders: string[][] = [];

    function TouchScrollHarness({ rows }: { rows: TopicRowData[] }) {
      const hold = useTopicListHoldController();
      const held = useHeldTopicRows(hold, 'proj_alpha', {
        rows,
        total: rows.length,
        hasMore: false,
        showAll: false,
      });
      const ids = (held.rows ?? []).map((r) => r.id);
      renderedOrders.push(ids);
      return (
        <div data-testid="touch-list" {...hold.bind}>
          {ids.join(',')}
        </div>
      );
    }

    const view = render(<TouchScrollHarness rows={[makeTopic('t1'), makeTopic('t2'), makeTopic('t3')]} />);
    const list = screen.getByTestId('touch-list');

    // Touch down, scroll starts, browser takes over scroll and fires pointercancel while finger stays on glass.
    fireEvent.touchStart(list, { touches: [{ clientX: 20, clientY: 100 }] });
    fireEvent.touchMove(list, { touches: [{ clientX: 20, clientY: 80 }] });
    fireEvent.pointerCancel(window, { pointerType: 'touch' });

    // Finger rests for two seconds while live events arrive -> STILL held.
    act(() => {
      vi.advanceTimersByTime(2000);
    });
    view.rerender(<TouchScrollHarness rows={[makeTopic('t3'), makeTopic('t2'), makeTopic('t1')]} />);
    expect(list.textContent).toBe('t1,t2,t3');

    // A second finger lifting while one remains down still keeps the list held.
    fireEvent.touchEnd(window, { touches: [{ clientX: 20, clientY: 80 }] });
    act(() => {
      vi.advanceTimersByTime(HOLD_RELEASE_DELAY_MS + 500);
    });
    expect(list.textContent).toBe('t1,t2,t3');

    // Last finger lifts -> still held for 999ms, then ONE re-order at 1000ms.
    fireEvent.touchEnd(window, { touches: [] });
    act(() => {
      vi.advanceTimersByTime(HOLD_RELEASE_DELAY_MS - 1);
    });
    expect(list.textContent).toBe('t1,t2,t3');

    const beforeRelease = renderedOrders.length;
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(renderedOrders.length - beforeRelease).toBe(1);
    expect(list.textContent).toBe('t3,t2,t1');
  });

  it('does not leak an unheld commitLoadMore into a subsequent hold', () => {
    function UnheldPager({ rows }: { rows: TopicRowData[] }) {
      const hold = useTopicListHoldController();
      const held = useHeldTopicRows(hold, 'proj_alpha', {
        rows,
        total: rows.length,
        hasMore: true,
        showAll: true,
      });
      return (
        <div data-testid="unheld-pager" {...hold.bind}>
          <div data-testid="ids">{(held.rows ?? []).map((r) => r.id).join(',')}</div>
          <button type="button" data-testid="more" onClick={() => hold.commitLoadMore('proj_alpha')}>
            more
          </button>
        </div>
      );
    }

    const view = render(<UnheldPager rows={[makeTopic('a'), makeTopic('b')]} />);
    // Click load more while NOT held.
    fireEvent.click(screen.getByTestId('more'));
    // Later, finger touches the list and a foreign live row arrives -> must stay frozen!
    fireEvent.touchStart(screen.getByTestId('unheld-pager'), { touches: [{ clientX: 10, clientY: 10 }] });
    view.rerender(<UnheldPager rows={[makeTopic('foreign'), makeTopic('a'), makeTopic('b')]} />);
    expect(screen.getByTestId('ids').textContent).toBe('a,b');
  });

  it('drops cached rows and projects immediately when authorization invalidates the list even while a menu holds it', () => {
    function AuthTree({
      projects,
      rows,
    }: {
      projects: WorkbenchProject[] | null;
      rows: TopicRowData[] | null;
    }) {
      const hold = useTopicListHoldController({ externalHold: true });
      const held = useHeldTopicTree(hold, {
        root: { rows: [], total: 0, hasMore: false, showAll: false },
        projects: projects
          ? projects.map((project) => ({
              project,
              open: true,
              slice: { rows, total: rows?.length ?? 0, hasMore: false, showAll: false },
            }))
          : null,
      });
      return (
        <div data-testid="auth-tree">
          <div data-testid="project-count">{held.projects === null ? 'null' : held.projects.length}</div>
          <div data-testid="row-ids">{(held.projects?.[0]?.slice.rows ?? []).map((r) => r.id).join(',')}</div>
        </div>
      );
    }

    const view = render(<AuthTree projects={[PROJECT_ALPHA]} rows={[makeTopic('secret_1')]} />);
    expect(screen.getByTestId('row-ids').textContent).toBe('secret_1');

    // Authorization invalidates the tree (`projects -> null`) while externalHold is still active.
    view.rerender(<AuthTree projects={null} rows={null} />);
    expect(screen.getByTestId('project-count').textContent).toBe('null');
    expect(screen.getByTestId('row-ids').textContent).toBe('');

    // Replacement response excluding the revoked project arrives -> must NOT resurrect the old project.
    view.rerender(<AuthTree projects={[]} rows={[]} />);
    expect(screen.getByTestId('project-count').textContent).toBe('0');

    // Also verify REMOTE_AUTH_STATE_EVENT('changed') flushes held snapshots even without an intermediate null render.
    const projBeta: WorkbenchProject = { ...PROJECT_ALPHA, id: 'proj_beta', display_name: 'Beta' };
    view.rerender(<AuthTree projects={[PROJECT_ALPHA]} rows={[makeTopic('old_1')]} />);
    act(() => {
      window.dispatchEvent(new CustomEvent(REMOTE_AUTH_STATE_EVENT, { detail: { state: 'changed' } }));
    });
    view.rerender(<AuthTree projects={[projBeta]} rows={[makeTopic('fresh_1', { project_id: 'proj_beta' })]} />);
    expect(screen.getByTestId('row-ids').textContent).toBe('fresh_1');
  });

  it('refreshes live in-row content for a held row displaced past the preview limit', () => {
    function PreviewTree({ rows }: { rows: TopicRowData[] }) {
      const hold = useTopicListHoldController();
      const held = useHeldTopicTree(hold, {
        root: { rows: [], total: 0, hasMore: false, showAll: false },
        projects: [
          {
            project: PROJECT_ALPHA,
            open: true,
            slice: { rows, limit: 2, total: rows.length, hasMore: true, showAll: true },
          },
        ],
      });
      const shown = held.projects?.[0]?.slice.rows ?? [];
      return (
        <div data-testid="preview-tree" {...hold.bind}>
          {shown.map((row) => (
            <div key={row.id} data-testid={`item-${row.id}`}>
              {row.agent_status}:{row.sentence?.text}
            </div>
          ))}
        </div>
      );
    }

    const view = render(
      <PreviewTree rows={[makeTopic('p1'), makeTopic('p2', { agent_status: 'running' })]} />,
    );
    fireEvent.touchStart(screen.getByTestId('preview-tree'), { touches: [{ clientX: 10, clientY: 10 }] });

    // Background activity pushes p2 to index 2 (past limit: 2) AND flips p2 from running to idle.
    view.rerender(
      <PreviewTree
        rows={[
          makeTopic('p_new'),
          makeTopic('p1'),
          makeTopic('p2', {
            agent_status: 'idle',
            sentence: { text: 'Finished while displaced', message_id: 'm_done', at: '2026-12-23T09:10:00Z' },
          }),
        ]}
      />,
    );

    // Preview membership stays [p1, p2], AND p2 refreshes live to idle + new sentence!
    expect(screen.getByTestId('item-p2').textContent).toBe('idle:Finished while displaced');
    expect(screen.queryByTestId('item-p_new')).toBeNull();
  });

  it('re-places only the acted-on topic on commitOwnAction({ topic }) without moving waiting rows', () => {
    function PinHarness({ rows }: { rows: TopicRowData[] }) {
      const hold = useTopicListHoldController();
      const held = useHeldTopicRows(hold, 'proj_alpha', {
        rows,
        total: rows.length,
        hasMore: false,
        showAll: false,
      });
      return (
        <div data-testid="pin-list" {...hold.bind}>
          <div data-testid="order">{(held.rows ?? []).map((r) => r.id).join(',')}</div>
          <button
            type="button"
            data-testid="pin-b"
            onClick={() => hold.commitOwnAction({ topic: 'b' })}
          >
            pin b
          </button>
        </div>
      );
    }

    const view = render(
      <PinHarness rows={[makeTopic('a'), makeTopic('b'), makeTopic('c'), makeTopic('d')]} />,
    );
    fireEvent.touchStart(screen.getByTestId('pin-list'), { touches: [{ clientX: 10, clientY: 10 }] });

    // Background activity reverses live order to d,c,b,a -> held order stays a,b,c,d.
    view.rerender(
      <PinHarness rows={[makeTopic('d'), makeTopic('c'), makeTopic('b'), makeTopic('a')]} />,
    );
    expect(screen.getByTestId('order').textContent).toBe('a,b,c,d');

    // Pin write settles: live order is now b,d,c,a; commitOwnAction({ topic: 'b' }) moves ONLY b!
    view.rerender(
      <PinHarness rows={[makeTopic('b', { pinned: true }), makeTopic('d'), makeTopic('c'), makeTopic('a')]} />,
    );
    fireEvent.click(screen.getByTestId('pin-b'));
    expect(screen.getByTestId('order').textContent).toBe('b,a,c,d');
  });

  it('releases touch hold when the touched child unmounts before touchend, and on visibilitychange hidden', () => {
    function DetachHarness({ rows, showTime }: { rows: TopicRowData[]; showTime: boolean }) {
      const hold = useTopicListHoldController();
      const held = useHeldTopicRows(hold, 'proj_alpha', {
        rows,
        total: rows.length,
        hasMore: false,
        showAll: false,
      });
      return (
        <div data-testid="detach-list" {...hold.bind}>
          <div data-testid="order">{(held.rows ?? []).map((r) => r.id).join(',')}</div>
          {showTime ? <span data-testid="time-chip">1m</span> : <span data-testid="unread-chip">1</span>}
        </div>
      );
    }

    const view = render(<DetachHarness rows={[makeTopic('x'), makeTopic('y')]} showTime />);
    const timeChip = screen.getByTestId('time-chip');
    fireEvent.touchStart(timeChip, { touches: [{ clientX: 10, clientY: 10 }] });

    // Timestamp unmounts (replaced by unread pill) while finger is down, and live order flips.
    view.rerender(<DetachHarness rows={[makeTopic('y'), makeTopic('x')]} showTime={false} />);
    expect(screen.getByTestId('order').textContent).toBe('x,y');

    // touchend fires on the detached node (does NOT bubble to window) -> must still release after 1s!
    const touchEnd = new Event('touchend', { bubbles: true });
    Object.defineProperty(touchEnd, 'touches', { value: [] });
    act(() => {
      timeChip.dispatchEvent(touchEnd);
      vi.advanceTimersByTime(HOLD_RELEASE_DELAY_MS);
    });
    expect(screen.getByTestId('order').textContent).toBe('y,x');

    // Also verify visibilitychange -> hidden releases an active touch immediately.
    fireEvent.touchStart(screen.getByTestId('detach-list'), { touches: [{ clientX: 10, clientY: 10 }] });
    view.rerender(<DetachHarness rows={[makeTopic('x'), makeTopic('y')]} showTime={false} />);
    expect(screen.getByTestId('order').textContent).toBe('y,x');

    const origVis = Object.getOwnPropertyDescriptor(document, 'visibilityState');
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' });
    try {
      act(() => {
        document.dispatchEvent(new Event('visibilitychange'));
      });
      expect(screen.getByTestId('order').textContent).toBe('x,y');
    } finally {
      if (origVis) Object.defineProperty(document, 'visibilityState', origVis);
    }
  });

  it('continues holding after an auth changed event with unchanged Projects, and ignores mouse right-click down', () => {
    function StableAuthTree({ rows }: { rows: TopicRowData[] }) {
      const hold = useTopicListHoldController();
      const held = useHeldTopicTree(hold, {
        root: { rows: [], total: 0, hasMore: false, showAll: false },
        projects: [
          {
            project: PROJECT_ALPHA,
            open: true,
            slice: { rows, total: rows.length, hasMore: false, showAll: false },
          },
        ],
      });
      return (
        <div data-testid="stable-tree" {...hold.bind}>
          {(held.projects?.[0]?.slice.rows ?? []).map((r) => r.id).join(',')}
        </div>
      );
    }

    const view = render(<StableAuthTree rows={[makeTopic('m1'), makeTopic('m2')]} />);

    // Right mouse button down must NOT engage activeMouseButton.
    fireEvent.pointerDown(screen.getByTestId('stable-tree'), { pointerType: 'mouse', button: 2 });
    view.rerender(<StableAuthTree rows={[makeTopic('m2'), makeTopic('m1')]} />);
    expect(screen.getByTestId('stable-tree').textContent).toBe('m2,m1');

    // Auth changed event arrives while unheld with the same Projects.
    act(() => {
      window.dispatchEvent(new CustomEvent(REMOTE_AUTH_STATE_EVENT, { detail: { state: 'changed' } }));
    });
    // Subsequent touch MUST still hold normally!
    fireEvent.touchStart(screen.getByTestId('stable-tree'), { touches: [{ clientX: 10, clientY: 10 }] });
    view.rerender(<StableAuthTree rows={[makeTopic('m1'), makeTopic('m2')]} />);
    expect(screen.getByTestId('stable-tree').textContent).toBe('m2,m1');
  });

  it('trims another row (never the moved topic) when moving into a full held preview', () => {
    function FullPreview({ rows }: { rows: TopicRowData[] }) {
      const hold = useTopicListHoldController();
      const held = useHeldTopicTree(hold, {
        root: { rows: [], total: 0, hasMore: false, showAll: false },
        projects: [
          {
            project: PROJECT_ALPHA,
            open: true,
            slice: { rows, limit: 2, total: rows.length, hasMore: rows.length > 2, showAll: rows.length > 2 },
          },
        ],
      });
      return (
        <div data-testid="full-preview" {...hold.bind}>
          <div data-testid="ids">{(held.projects?.[0]?.slice.rows ?? []).map((r) => r.id).join(',')}</div>
          <button
            type="button"
            data-testid="commit-moved"
            onClick={() => hold.commitOwnAction({ topic: 'moved_in' })}
          >
            commit
          </button>
        </div>
      );
    }

    const view = render(<FullPreview rows={[makeTopic('p1'), makeTopic('p2')]} />);
    fireEvent.touchStart(screen.getByTestId('full-preview'), { touches: [{ clientX: 10, clientY: 10 }] });

    // Live has waiting order [p2, moved_in, p1] (moved_in is at liveIdx 1 < limit 2, behind p2).
    // Relative to frozen [p1, p2], moved_in inserts after p2 at index 2 -> [p1, p2, moved_in];
    // trimming must drop p2, NOT moved_in!
    view.rerender(
      <FullPreview rows={[makeTopic('p2'), makeTopic('moved_in'), makeTopic('p1')]} />,
    );
    fireEvent.click(screen.getByTestId('commit-moved'));
    expect(screen.getByTestId('ids').textContent).toBe('p1,moved_in');
  });

  it('keeps a Project archived elsewhere in its slot rather than jumping it to the end on projectOrder commit', () => {
    const mkProj = (id: string): WorkbenchProject => ({ ...PROJECT_ALPHA, id, display_name: id });
    const pA = mkProj('A');
    const pB = mkProj('B');
    const pC = mkProj('C');
    const pD = mkProj('D');

    function ReorderHarness({ projects }: { projects: WorkbenchProject[] }) {
      const hold = useTopicListHoldController();
      const held = useHeldTopicTree(hold, {
        root: { rows: [], total: 0, hasMore: false, showAll: false },
        projects: projects.map((project) => ({
          project,
          open: false,
          slice: { rows: [], total: 0, hasMore: false, showAll: false },
        })),
      });
      return (
        <div data-testid="reorder-tree" {...hold.bind}>
          <div data-testid="proj-order">
            {(held.projects ?? []).map((entry) => entry.project.id).join(',')}
          </div>
          <button
            type="button"
            data-testid="commit-order"
            onClick={() => hold.commitOwnAction({ projectOrder: true })}
          >
            commit
          </button>
        </div>
      );
    }

    const view = render(<ReorderHarness projects={[pD, pA, pB, pC]} />);
    fireEvent.touchStart(screen.getByTestId('reorder-tree'), { touches: [{ clientX: 10, clientY: 10 }] });

    // Another device archives B between drop and server answer -> live is [D, A, C].
    view.rerender(<ReorderHarness projects={[pD, pA, pC]} />);
    fireEvent.click(screen.getByTestId('commit-order'));

    // B stays at slot 2 instead of jumping to the end (D,A,C,B).
    expect(screen.getByTestId('proj-order').textContent).toBe('D,A,B,C');
  });
});
