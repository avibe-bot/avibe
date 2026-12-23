/** @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key === 'chat.agentActivity.dayShort' ? 'd' : key,
  }),
}));

import { ActivityCard, ActivityChip } from './AgentActivityGroup';
import { createLiveActivityStore } from '../../lib/agentActivity';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('shell tool-call display', () => {
  it.each(['live', 'history'])('shows the command body and preserves the original in %s details', (surface) => {
    const command = "/bin/zsh -lc 'npm test'";
    const rows = [{
      id: 'shell-command',
      kind: 'tool_call' as const,
      text: `🔧 \`bash\` \`${JSON.stringify({ command, exit_code: 0, output: 'passed' })}\``,
      created_at: '2026-09-05T02:00:00Z',
    }];
    render(surface === 'live' ? (
      <ActivityCard
        rows={rows}
        startedAtMs={Date.now()}
        expanded
        onToggleExpanded={vi.fn()}
        showToolCalls
        onToggleTools={vi.fn()}
      />
    ) : (
      <ActivityChip
        group={{
          id: 'completed-turn', anchorMessageId: 'reply', anchorPosition: 'before',
          open: false, status: 'done', steps: 1, durationMs: 1000, rows,
        }}
        expanded
        loading={false}
        onToggleGroup={vi.fn()}
        showToolCalls
        onToggleTools={vi.fn()}
      />
    ));

    const tool = screen.getByRole('button', { name: /^bash\s*npm test$/ });
    expect(tool.textContent).toBe('bashnpm test');
    expect(screen.queryByText(command)).toBeNull();

    fireEvent.click(tool);
    expect(screen.getByText(command)).toBeTruthy();
    expect(screen.getByText('passed')).toBeTruthy();
    expect(tool.textContent).toBe('bashnpm test');
  });
});

describe('narration citations', () => {
  it.each(['live', 'history'])('renders a cited narration row as a source badge in %s', (surface) => {
    // The sidecar reaches Markdown only if the row carries it; without one the
    // same link must stay an ordinary link rather than claim a source badge.
    const rows = [
      {
        id: 'cited',
        kind: 'assistant' as const,
        text: 'Found it. [example.com](https://example.com/x)',
        created_at: '2026-09-21T02:00:00Z',
        citations: [{ index: 1, ref_id: 'turn0view0', title: 'Example page', url: 'https://example.com/x', label: 'example.com' }],
      },
      {
        id: 'plain',
        kind: 'assistant' as const,
        text: 'Also see [example.org](https://example.org/y)',
        created_at: '2026-09-21T02:00:01Z',
      },
    ];
    const { container } = render(surface === 'live' ? (
      <ActivityCard
        rows={rows}
        startedAtMs={Date.now()}
        expanded
        onToggleExpanded={vi.fn()}
        showToolCalls
        onToggleTools={vi.fn()}
      />
    ) : (
      <ActivityChip
        group={{
          id: 'completed-turn', anchorMessageId: 'reply', anchorPosition: 'before',
          open: false, status: 'done', steps: 2, durationMs: 1000, rows,
        }}
        expanded
        loading={false}
        onToggleGroup={vi.fn()}
        showToolCalls
        onToggleTools={vi.fn()}
      />
    ));

    const badges = Array.from(container.querySelectorAll<HTMLAnchorElement>('a[data-citation-index]'));
    expect(badges).toHaveLength(1);
    expect(badges[0].getAttribute('href')).toBe('https://example.com/x');
    expect(badges[0].textContent).toBe('1');
    const plain = container.querySelector<HTMLAnchorElement>('a[href="https://example.org/y"]');
    expect(plain?.hasAttribute('data-citation-index')).toBe(false);
    expect(plain?.textContent).toBe('example.org');
  });
});

describe('ActivityCard display shortcut', () => {
  it('shows hour and day units when a live run crosses those boundaries', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-08-26T02:00:00Z'));
    const elapsedMs = (24 + 14) * 3_600_000 + 33 * 60_000 + 11_000;

    render(
      <ActivityCard
        rows={[]}
        startedAtMs={Date.now() - elapsedMs}
        expanded
        onToggleExpanded={vi.fn()}
        showToolCalls
        onToggleTools={vi.fn()}
      />,
    );

    expect(screen.getByText('1d 14:33:11')).toBeTruthy();
  });

  it('renders a compact neutral close control beside the existing header controls', () => {
    const onDisableActivity = vi.fn();
    render(
      <ActivityCard
        rows={[]}
        startedAtMs={Date.now()}
        expanded
        onToggleExpanded={vi.fn()}
        showToolCalls
        onToggleTools={vi.fn()}
        onDisableActivity={onDisableActivity}
      />,
    );

    const tools = screen.getByTitle('chat.agentActivity.hideTools');
    const close = screen.getByRole('button', { name: 'chat.agentActivity.disable' });
    const collapse = screen.getByRole('button', { name: 'chat.agentActivity.collapse' });
    expect(close.className).toContain('size-6');
    for (const sharedClass of ['border-edge', 'bg-field', 'text-foreground/80']) {
      expect(tools.className).toContain(sharedClass);
      expect(close.className).toContain(sharedClass);
    }
    expect(close.nextElementSibling).toBe(collapse);

    fireEvent.click(close);
    expect(onDisableActivity).toHaveBeenCalledOnce();
  });
});

describe('ActivityChip close control', () => {
  const group = {
    id: 'completed-turn', anchorMessageId: 'reply', anchorPosition: 'before' as const,
    open: false, status: 'done' as const, steps: 1, durationMs: 1000, rows: [],
  };

  it("offers the running card's close control on the opened panel, between the eye pill and the chevron", () => {
    const onDisableActivity = vi.fn();
    render(
      <ActivityChip group={group} expanded loading={false} onToggleGroup={vi.fn()} showToolCalls onToggleTools={vi.fn()} onDisableActivity={onDisableActivity} />,
    );
    const tools = screen.getByTitle('chat.agentActivity.hideTools');
    const close = screen.getByRole('button', { name: 'chat.agentActivity.disable' });
    expect(tools.nextElementSibling).toBe(close);
    expect(close.nextElementSibling).toBe(screen.getByRole('button', { name: 'chat.agentActivity.collapse' }));
    fireEvent.click(close);
    expect(onDisableActivity).toHaveBeenCalledOnce();
  });

  it('keeps the closed pill one control, and offers nothing where the switch is not offered', () => {
    const { rerender } = render(
      <ActivityChip group={group} expanded={false} loading={false} onToggleGroup={vi.fn()} showToolCalls onToggleTools={vi.fn()} onDisableActivity={vi.fn()} />,
    );
    expect(screen.queryByRole('button', { name: 'chat.agentActivity.disable' })).toBeNull();
    rerender(<ActivityChip group={group} expanded loading={false} onToggleGroup={vi.fn()} showToolCalls onToggleTools={vi.fn()} />);
    expect(screen.queryByRole('button', { name: 'chat.agentActivity.disable' })).toBeNull();
  });
});

describe('ActivityChip completed duration', () => {
  it.each([
    ['collapsed', false],
    ['expanded', true],
  ])('uses the long-duration clock while %s', (_state, expanded) => {
    render(
      <ActivityChip
        group={{
          id: 'completed-turn',
          anchorMessageId: 'reply',
          anchorPosition: 'before',
          open: false,
          status: 'done',
          steps: 4,
          durationMs: (24 + 14) * 3_600_000 + 33 * 60_000 + 11_000,
          rows: [],
        }}
        expanded={expanded}
        loading={false}
        onToggleGroup={vi.fn()}
        showToolCalls
        onToggleTools={vi.fn()}
      />,
    );

    // Expanded, the inert copy of the pill that closing cross-fades into says it too; the reader sees one.
    const shown = screen.getAllByText(/1d 14:33:11/).filter((el) => !el.closest('[data-transcript-summary]'));
    expect(shown).toHaveLength(1);
  });
});

describe('ActivityCard compact top fade mask', () => {
  const sampleRows = [
    { id: 'r1', kind: 'assistant' as const, text: 'Step one', created_at: '2026-11-30T00:00:00Z' },
    { id: 'r2', kind: 'assistant' as const, text: 'Step two', created_at: '2026-11-30T00:00:01Z' },
  ];

  const renderCompactCard = () => {
    const callbacks = new Set<ResizeObserverCallback>();
    const observed = new Set<Element>();
    class FakeResizeObserver implements ResizeObserver {
      private readonly cb: ResizeObserverCallback;
      constructor(cb: ResizeObserverCallback) {
        this.cb = cb;
        callbacks.add(cb);
      }
      observe(target: Element) {
        observed.add(target);
      }
      unobserve(target: Element) {
        observed.delete(target);
      }
      disconnect() {
        callbacks.delete(this.cb);
      }
    }
    vi.stubGlobal('ResizeObserver', FakeResizeObserver);

    const utils = render(
      <ActivityCard
        rows={sampleRows}
        startedAtMs={Date.now()}
        expanded={false}
        onToggleExpanded={vi.fn()}
        showToolCalls
        onToggleTools={vi.fn()}
      />,
    );
    const body = utils.container.querySelector<HTMLElement>('[data-transcript-key="activity-live"] > div > div:nth-child(2)')!;
    const content = body.firstElementChild as HTMLElement;
    const triggerResize = () => {
      act(() => {
        for (const cb of callbacks) cb([], {} as ResizeObserver);
      });
    };
    return { ...utils, body, content, observed, triggerResize };
  };

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('applies a non-repeating alpha fade mask only when content is actually clipped, with no opaque overlay div', () => {
    const { body, content, observed, triggerResize } = renderCompactCard();
    expect(observed.has(body)).toBe(true);
    expect(observed.has(content)).toBe(true);

    let clientHeight = 110;
    let scrollHeight = 110;
    let contentHeight = 98;
    Object.defineProperty(body, 'offsetHeight', { configurable: true, get: () => clientHeight });
    Object.defineProperty(body, 'clientHeight', { configurable: true, get: () => clientHeight });
    Object.defineProperty(body, 'scrollHeight', { configurable: true, get: () => scrollHeight });
    Object.defineProperty(content, 'offsetHeight', { configurable: true, get: () => contentHeight });
    body.style.paddingTop = '6px';
    body.style.paddingBottom = '6px';

    // Exactly at COMPACT_CAP_PX without clipping: mask must stay off.
    triggerResize();
    expect(body.style.maskImage).toBe('');
    expect(body.style.webkitMaskImage).toBe('');
    expect(body.querySelector('.bg-gradient-to-b')).toBeNull();

    // Clipped at the top under flex-col justify-end (even when scrollHeight === clientHeight):
    // true alpha fade mask turns on with no-repeat and WebKit equivalents, and zero gradient overlay div.
    contentHeight = 150;
    triggerResize();
    const expectedMask = /^linear-gradient\((to bottom,\s*)?transparent 0px,\s*black 28px\)$/;
    expect(body.style.maskImage).toMatch(expectedMask);
    expect(body.style.maskRepeat).toBe('no-repeat');
    expect(body.style.webkitMaskImage).toMatch(expectedMask);
    expect(body.style.webkitMaskRepeat).toBe('no-repeat');
    expect(body.querySelector('.bg-gradient-to-b')).toBeNull();

    // Also responds to scrollHeight > clientHeight + 1 when content shrinks back.
    contentHeight = 80;
    scrollHeight = 140;
    triggerResize();
    expect(body.style.maskImage).toMatch(expectedMask);

    // Once content no longer overflows, the mask clears cleanly.
    scrollHeight = 92;
    clientHeight = 92;
    triggerResize();
    expect(body.style.maskImage).toBe('');
    expect(body.style.webkitMaskImage).toBe('');
  });

  it('bounds compact DOM to the trailing 12 visible rows, reveals all when expanded, and reuses ResizeObserver across new rows', () => {
    let observerConstructions = 0;
    class CountingResizeObserver implements ResizeObserver {
      constructor() { observerConstructions += 1; }
      observe() {}
      unobserve() {}
      disconnect() {}
    }
    vi.stubGlobal('ResizeObserver', CountingResizeObserver);

    const makeRows = (count: number) =>
      Array.from({ length: count }, (_, i) => ({
        id: `row-${i}`,
        kind: 'assistant' as const,
        text: `step-marker-${i}`,
        created_at: `2026-11-30T00:00:${String(i).padStart(2, '0')}Z`,
      }));

    const rows20 = makeRows(20);
    const { rerender } = render(
      <ActivityCard
        rows={rows20}
        startedAtMs={Date.now()}
        expanded={false}
        onToggleExpanded={vi.fn()}
        showToolCalls
        onToggleTools={vi.fn()}
      />,
    );
    expect(observerConstructions).toBe(1);
    expect(screen.getAllByText(/^step-marker-\d+$/)).toHaveLength(12);
    expect(screen.queryByText('step-marker-0')).toBeNull();
    expect(screen.getByText('step-marker-19')).toBeTruthy();

    // Appending a new live row must NOT tear down & recreate ResizeObserver.
    const rows21 = makeRows(21);
    rerender(
      <ActivityCard
        rows={rows21}
        startedAtMs={Date.now()}
        expanded={false}
        onToggleExpanded={vi.fn()}
        showToolCalls
        onToggleTools={vi.fn()}
      />,
    );
    expect(observerConstructions).toBe(1);
    expect(screen.getAllByText(/^step-marker-\d+$/)).toHaveLength(12);
    expect(screen.getByText('step-marker-20')).toBeTruthy();

    // Expanding mounts all 21 rows in the scrollable panel.
    rerender(
      <ActivityCard
        rows={rows21}
        startedAtMs={Date.now()}
        expanded
        onToggleExpanded={vi.fn()}
        showToolCalls
        onToggleTools={vi.fn()}
      />,
    );
    expect(screen.getAllByText(/^step-marker-\d+$/)).toHaveLength(21);
    expect(screen.getByText('step-marker-0')).toBeTruthy();
  });

  it('bounds expanded ActivityCard panel DOM to the trailing 80 rows initially and reveals earlier rows on upward scroll', () => {
    const rows120 = Array.from({ length: 120 }, (_, i) => ({
      id: `panel-row-${i}`,
      kind: 'assistant' as const,
      text: `panel-marker-${i}`,
      created_at: `2026-11-30T00:${String(Math.floor(i / 60)).padStart(2, '0')}:${String(i % 60).padStart(2, '0')}Z`,
    }));

    const { container } = render(
      <ActivityCard
        rows={rows120}
        startedAtMs={Date.now()}
        expanded
        onToggleExpanded={vi.fn()}
        showToolCalls
        onToggleTools={vi.fn()}
      />,
    );

    expect(screen.getAllByText(/^panel-marker-\d+$/)).toHaveLength(80);
    expect(screen.queryByText('panel-marker-0')).toBeNull();
    expect(screen.getByText('panel-marker-40')).toBeTruthy();
    expect(screen.getByText('panel-marker-119')).toBeTruthy();

    // Scrolling near the top progressively reveals the remaining earlier rows.
    const scroller = container.querySelector<HTMLElement>('.overflow-y-auto')!;
    Object.defineProperty(scroller, 'scrollTop', { configurable: true, writable: true, value: 40 });
    Object.defineProperty(scroller, 'scrollHeight', { configurable: true, value: 2400 });
    Object.defineProperty(scroller, 'clientHeight', { configurable: true, value: 300 });
    fireEvent.scroll(scroller);

    expect(screen.getAllByText(/^panel-marker-\d+$/)).toHaveLength(120);
    expect(screen.getByText('panel-marker-0')).toBeTruthy();
  });

  it('updates live from an external LiveActivityStore without requiring parent prop updates', () => {
    const store = createLiveActivityStore();
    const initial = [
      { id: 's-1', kind: 'assistant' as const, text: 'store-step-1', created_at: '2026-11-30T00:00:00Z' },
    ];
    store.update(initial, Date.now());

    render(
      <ActivityCard
        liveStore={store}
        expanded
        onToggleExpanded={vi.fn()}
        showToolCalls
        onToggleTools={vi.fn()}
      />,
    );
    expect(screen.getByText('store-step-1')).toBeTruthy();

    act(() => {
      store.update(
        [
          ...initial,
          { id: 's-2', kind: 'assistant' as const, text: 'store-step-2', created_at: '2026-11-30T00:00:01Z' },
        ],
        Date.now(),
      );
    });
    expect(screen.getByText('store-step-2')).toBeTruthy();
  });
});
