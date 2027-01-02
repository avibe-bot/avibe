// @vitest-environment jsdom
import { Component, Suspense, useState } from 'react';
import type { ReactNode } from 'react';
import { createRoot } from 'react-dom/client';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ErrorBoundary } from '@/components/ui/error-boundary';
import { lazyPage, routePage } from './lazyPage';
import { setLocalSnapshotPrincipal } from './localSnapshots';

// Routed pages and the chat composer's editor load on demand (lazyPage). What
// the reader must not see from it: a page whose code is already here flashing
// its fallback, a page remounting (and dropping its state) when its code
// arrives, or a failed download retried in a loop instead of reported.

class Boundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    return this.state.failed ? <p>failed</p> : this.props.children;
  }
}

function Counter({ label }: { label: string }) {
  const [count, setCount] = useState(0);
  return <button onClick={() => setCount((value) => value + 1)}>{`${label} ${count}`}</button>;
}

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
};

// A suspended render only retries inside an awaited act.
const mount = async (ui: ReactNode) => {
  let view!: ReturnType<typeof render>;
  await act(async () => {
    view = render(ui);
  });
  return view;
};

afterEach(cleanup);

describe('lazyPage', () => {
  // Runs first in this module because React 19's dev conditional-use warning is one-shot per module load.
  it('suspends when not loaded, resolves without a conditional-use warning, and mounts synchronously once loaded', async () => {
    // Render through createRoot without act() so React 19's dev conditional-use check
    // runs on the real concurrent retry path (act() flushes synchronously and masks it).
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const prevActEnv = (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT;
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = false;
    const container = document.createElement('div');
    document.body.appendChild(container);
    const root = createRoot(container);
    try {
      const load = deferred<typeof Counter>();
      const Page = lazyPage(() => load.promise);
      root.render(
        <Suspense fallback={<p>loading</p>}>
          <Page label="page" />
        </Suspense>,
      );

      await waitFor(() => {
        expect(container.textContent).toBe('loading');
      });

      load.resolve(Counter);

      await waitFor(() => {
        expect(container.querySelector('button')?.textContent).toBe('page 0');
      });
      expect(errorSpy).not.toHaveBeenCalled();

      // Once loaded, a fresh mount renders synchronously without showing the fallback again.
      const secondContainer = document.createElement('div');
      document.body.appendChild(secondContainer);
      const secondRoot = createRoot(secondContainer);
      try {
        (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
        act(() => {
          secondRoot.render(
            <Suspense fallback={<p>loading</p>}>
              <Page label="second" />
            </Suspense>,
          );
        });
        expect(secondContainer.querySelector('button')?.textContent).toBe('second 0');
        expect(secondContainer.textContent).not.toContain('loading');
      } finally {
        act(() => secondRoot.unmount());
        secondContainer.remove();
      }
    } finally {
      (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = false;
      root.unmount();
      container.remove();
      (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = prevActEnv;
      errorSpy.mockRestore();
    }
  });

  it('draws a preloaded page at once, without its fallback', async () => {
    const Page = lazyPage(async () => Counter);
    await Page.preload();

    render(<Suspense fallback={<p>loading</p>}><Page label="page" /></Suspense>);

    expect(screen.getByRole('button').textContent).toBe('page 0');
    expect(screen.queryByText('loading')).toBeNull();
  });

  it('keeps the page mounted when its code arrives while it waits', async () => {
    const load = deferred<typeof Counter>();
    const Page = lazyPage(() => load.promise);
    const view = (label: string) => <Suspense fallback={<p>loading</p>}><Page label={label} /></Suspense>;
    const { rerender } = await mount(view('page'));
    expect(screen.getByText('loading')).toBeTruthy();

    await act(async () => load.resolve(Counter));
    act(() => screen.getByRole('button').click());
    rerender(view('page'));

    expect(screen.getByRole('button').textContent).toBe('page 1');
  });

  it('hands a failed download to the error boundary once, without fetching again', async () => {
    let attempts = 0;
    const failure = deferred<typeof Counter>();
    const Page = lazyPage(() => {
      attempts += 1;
      return failure.promise;
    });
    await mount(<Boundary><Suspense fallback={null}><Page label="page" /></Suspense></Boundary>);

    await act(async () => failure.reject(new Error('offline')));

    expect(screen.getByText('failed')).toBeTruthy();
    expect(attempts).toBe(1);
  });

  it('fetches a page again at its next opening once the error boundary has shown its failure', async () => {
    const load = vi.fn(async () => Counter).mockRejectedValueOnce(new Error('offline'));
    const Page = lazyPage(load);
    const opening = <ErrorBoundary fallback={() => <p>failed</p>}><Suspense fallback={null}><Page label="page" /></Suspense></ErrorBoundary>;
    vi.spyOn(console, 'error').mockImplementation(() => {});

    const first = await mount(opening);
    expect(screen.getByText('failed')).toBeTruthy();
    expect(load).toHaveBeenCalledTimes(1);
    first.unmount();
    await mount(opening);

    expect(screen.getByRole('button').textContent).toBe('page 0');
    expect(load).toHaveBeenCalledTimes(2);
    vi.restoreAllMocks();
  });

  it('forgets a prefetch that failed, so the first opening fetches the page', async () => {
    const load = vi.fn(async () => Counter).mockRejectedValueOnce(new Error('offline'));
    const Page = lazyPage(load);
    await expect(Page.preload()).rejects.toThrow('offline');

    await mount(<Boundary><Suspense fallback={null}><Page label="page" /></Suspense></Boundary>);

    expect(screen.getByRole('button').textContent).toBe('page 0');
    expect(load).toHaveBeenCalledTimes(2);
  });

  it('tries a file that did not arrive once more, and keeps trying only while the document is being left', async () => {
    vi.useFakeTimers();
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const lost = new TypeError('Importing a module script failed.');
    const open = async (load: () => Promise<typeof Counter>) => {
      const Page = lazyPage(load);
      await mount(<Boundary><Suspense fallback={<p>loading</p>}><Page label="page" /></Suspense></Boundary>);
    };
    const pass = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
    // A part of a page does not ask whether the line stands.
    const line = vi.fn(async () => { throw new TypeError('Load failed'); });
    vi.stubGlobal('fetch', line);
    try {
      const once = vi.fn<() => Promise<typeof Counter>>().mockRejectedValueOnce(lost).mockResolvedValue(Counter);
      await open(once);
      expect(screen.queryByText('failed')).toBeNull();
      await pass(1_000);
      expect(screen.getByText('page 0')).toBeTruthy();
      cleanup();

      const gone = vi.fn<() => Promise<typeof Counter>>().mockRejectedValue(lost);
      await open(gone);
      await pass(5_000);
      expect(screen.getByText('failed')).toBeTruthy();
      expect(gone).toHaveBeenCalledTimes(2);
      cleanup();

      const crashed = vi.fn<() => Promise<typeof Counter>>().mockRejectedValue(new Error('broken module'));
      await open(crashed);
      expect(screen.getByText('failed')).toBeTruthy();
      expect(crashed).toHaveBeenCalledTimes(1);
      cleanup();

      window.dispatchEvent(new Event('beforeunload'));
      const leaving = vi.fn<() => Promise<typeof Counter>>().mockRejectedValue(lost);
      await open(leaving);
      await pass(20_000);
      expect(screen.queryByText('failed')).toBeNull();
      await pass(12_000);
      expect(screen.getByText('failed')).toBeTruthy();
      expect(line).not.toHaveBeenCalled();
      cleanup();

      // The page of a route, and the line stands: the file is gone.
      vi.setSystemTime(Date.now() + 3_600_000);
      vi.stubGlobal('fetch', vi.fn(async () => Response.json({ status: 'ok' })));
      const goneForGood = vi.fn<() => Promise<typeof Counter>>().mockRejectedValue(lost);
      const Gone = routePage<{ label: string }>(goneForGood);
      await mount(<Boundary><Suspense fallback={<p>loading</p>}><Gone label="page" /></Suspense></Boundary>);
      await pass(1_000);
      expect(screen.getByText('failed')).toBeTruthy();
      expect(goneForGood).toHaveBeenCalledTimes(2);
    } finally {
      errorSpy.mockRestore();
      vi.unstubAllGlobals();
      vi.useRealTimers();
    }
  });

  it('waits for the line when its code was cut, and then opens, without asking for a reload', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(Date.now() + 3_600_000); // the document is not being left any more
    let away = true;
    vi.stubGlobal('fetch', vi.fn(async () => {
      if (away) throw new TypeError('Load failed');
      return Response.json({ status: 'ok' });
    }));
    const load = vi.fn(async () => {
      if (away) throw new TypeError('Importing a module script failed.');
      return Counter;
    });
    const Page = routePage<{ label: string }>(load);
    try {
      await mount(<Boundary><Suspense fallback={<p>loading</p>}><Page label="page" /></Suspense></Boundary>);
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      expect(screen.getByText('loading')).toBeTruthy();
      expect(load).toHaveBeenCalledTimes(1);
      away = false;
      await act(async () => { await vi.advanceTimersByTimeAsync(5_100); });
      expect(screen.getByText('page 0')).toBeTruthy();
      expect(load).toHaveBeenCalledTimes(2);
    } finally {
      vi.unstubAllGlobals();
      vi.useRealTimers();
    }
  });

  it('stops asking for the line after a sign-out, and its next opening starts anew', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(Date.now() + 7_200_000); // the document is not being left any more
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    setLocalSnapshotPrincipal('remote:alice');
    let away = true;
    const health = vi.fn(async () => {
      if (away) throw new TypeError('Load failed');
      return Response.json({ status: 'ok' });
    });
    vi.stubGlobal('fetch', health);
    const load = vi.fn(async () => {
      if (away) throw new TypeError('Importing a module script failed.');
      return Counter;
    });
    const Page = routePage<{ label: string }>(load);
    const open = () => mount(<Boundary><Suspense fallback={<p>loading</p>}><Page label="page" /></Suspense></Boundary>);
    try {
      await open();
      await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
      cleanup();
      setLocalSnapshotPrincipal(null);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      const asked = health.mock.calls.length;
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      expect(health).toHaveBeenCalledTimes(asked);
      expect(load).toHaveBeenCalledTimes(1);
      away = false;
      await open();
      expect(screen.getByText('page 0')).toBeTruthy();
    } finally {
      errorSpy.mockRestore();
      vi.unstubAllGlobals();
      vi.useRealTimers();
    }
  });
});
