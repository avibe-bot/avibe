/* @vitest-environment jsdom */

import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { APP_SHELL_SCROLL_ID } from '../../lib/mobileProjectsListMemory';
import { useIncrementalList } from './useIncrementalList';

function Harness({ total, resetKey, minVisibleCount = 0 }: { total: number; resetKey: string; minVisibleCount?: number }) {
  const { visibleCount, hasMore, loadMore, sentinelRef } = useIncrementalList(total, resetKey, {
    initialCount: 60,
    batchSize: 60,
    minVisibleCount,
  });
  return (
    <div>
      <output data-testid="count">{visibleCount}</output>
      <output data-testid="has-more">{String(hasMore)}</output>
      {hasMore ? (
        <div ref={sentinelRef}>
          <button type="button" onClick={loadMore}>
            Load more
          </button>
        </div>
      ) : null}
    </div>
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('useIncrementalList', () => {
  it('expands when IntersectionObserver fires and resets when resetKey changes', () => {
    let callback: IntersectionObserverCallback | null = null;
    const observe = vi.fn();
    const disconnect = vi.fn();
    class MockObserver {
      constructor(cb: IntersectionObserverCallback) {
        callback = cb;
      }
      observe = observe;
      disconnect = disconnect;
      unobserve = vi.fn();
      takeRecords = vi.fn(() => []);
      root = null;
      rootMargin = '';
      thresholds = [];
    }
    vi.stubGlobal('IntersectionObserver', MockObserver);

    const view = render(<Harness total={200} resetKey="all|" />);
    expect(screen.getByTestId('count').textContent).toBe('60');
    expect(observe).toHaveBeenCalledTimes(1);

    act(() => {
      callback?.([{ isIntersecting: true } as IntersectionObserverEntry], {} as IntersectionObserver);
    });
    expect(screen.getByTestId('count').textContent).toBe('120');

    // Changing resetKey resets synchronously back to the initial slice.
    view.rerender(<Harness total={200} resetKey="public|foo" />);
    expect(screen.getByTestId('count').textContent).toBe('60');

    // minVisibleCount expands immediately to include a deep-linked index.
    view.rerender(<Harness total={200} resetKey="public|foo" minVisibleCount={135} />);
    expect(screen.getByTestId('count').textContent).toBe('135');
    expect(screen.getByTestId('has-more').textContent).toBe('true');

    // Dropping minVisibleCount back to 0 (e.g. closing a menu or collapsing a row)
    // keeps the latched high-water mark so the row does not snap away and unmount.
    view.rerender(<Harness total={200} resetKey="public|foo" minVisibleCount={0} />);
    expect(screen.getByTestId('count').textContent).toBe('135');

    // Changing resetKey clears the high-water mark cleanly back to initialCount.
    view.rerender(<Harness total={200} resetKey="private|bar" minVisibleCount={0} />);
    expect(screen.getByTestId('count').textContent).toBe('60');
  });

  it('uses #app-shell-scroll as IntersectionObserver root when it scrolls, else null', () => {
    const recordedOptions: (IntersectionObserverInit | undefined)[] = [];
    class RecordingObserver {
      constructor(_cb: IntersectionObserverCallback, options?: IntersectionObserverInit) {
        recordedOptions.push(options);
      }
      observe = vi.fn();
      disconnect = vi.fn();
      unobserve = vi.fn();
      takeRecords = vi.fn(() => []);
      root = null;
      rootMargin = '';
      thresholds = [];
    }
    vi.stubGlobal('IntersectionObserver', RecordingObserver);

    const shell = document.createElement('main');
    shell.id = APP_SHELL_SCROLL_ID;
    shell.style.overflowY = 'auto';
    const host1 = document.createElement('div');
    const host2 = document.createElement('div');
    shell.append(host1, host2);
    document.body.appendChild(shell);

    try {
      const view = render(<Harness total={200} resetKey="vaults|1" />, { container: host1 });
      expect(recordedOptions.at(-1)?.root).toBe(shell);
      expect(recordedOptions.at(-1)?.rootMargin).toBe('240px 0px');

      view.unmount();
      shell.style.overflowY = 'visible';
      render(<Harness total={200} resetKey="vaults|2" />, { container: host2 });
      expect(recordedOptions.at(-1)?.root).toBeNull();
      expect(recordedOptions.at(-1)?.rootMargin).toBe('240px 0px');
    } finally {
      shell.remove();
    }
  });
});
