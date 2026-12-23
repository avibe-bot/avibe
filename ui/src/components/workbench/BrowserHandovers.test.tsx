/** @vitest-environment jsdom */

import { Profiler } from 'react';
import { act, cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  showToast: vi.fn(),
}));

vi.mock('react-i18next', () => {
  const stableT = (key: string) => key;
  const stableTranslation = { t: stableT };
  return {
    useTranslation: () => stableTranslation,
  };
});

vi.mock('../../context/ToastContext', () => {
  const stableToast = { showToast: mocks.showToast };
  return {
    useToast: () => stableToast,
  };
});

vi.mock('../../lib/apiFetch', () => ({
  apiFetch: mocks.apiFetch,
}));

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });

const setVisibility = (state: 'visible' | 'hidden') => {
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    value: state,
  });
  document.dispatchEvent(new Event('visibilitychange'));
};

const loadComponent = async () => {
  vi.resetModules();
  const mod = await import('./BrowserHandovers');
  return mod.BrowserHandovers;
};

describe('BrowserHandovers', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      value: 'visible',
    });
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    Reflect.deleteProperty(document, 'visibilityState');
  });

  it('avoids redundant re-renders when repeated polls return structurally unchanged handovers', async () => {
    const BrowserHandovers = await loadComponent();
    mocks.apiFetch.mockImplementation(() => Promise.resolve(jsonResponse({ handovers: [] })));

    let commits = 0;
    render(
      <Profiler
        id="BrowserHandovers"
        onRender={() => {
          commits += 1;
        }}
      >
        <BrowserHandovers sessionId="ses_1" active />
      </Profiler>,
    );

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);
    const commitsAfterInitial = commits;

    // Two more 5s polls returning [] -> [] must trigger 0 extra React commits.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(mocks.apiFetch).toHaveBeenCalledTimes(3);
    expect(commits).toBe(commitsAfterInitial);
  });

  it('pauses polling while hidden and immediately re-fetches when returning to visible', async () => {
    const BrowserHandovers = await loadComponent();
    mocks.apiFetch.mockImplementation(() => Promise.resolve(jsonResponse({ handovers: [] })));

    render(<BrowserHandovers sessionId="ses_vis" active />);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);

    act(() => {
      setVisibility('hidden');
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);

    await act(async () => {
      setVisibility('visible');
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(mocks.apiFetch).toHaveBeenCalledTimes(2);
  });

  it('stops polling on 404 and skips requests across subsequent sessions when feature is disabled', async () => {
    const BrowserHandovers = await loadComponent();
    mocks.apiFetch.mockImplementation(() => Promise.resolve(jsonResponse({ code: 'not_found' }, 404)));

    const first = render(<BrowserHandovers sessionId="ses_a" active />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);

    first.unmount();

    // Subsequent session switches issue 0 wasted 404 requests.
    render(<BrowserHandovers sessionId="ses_b" active />);
    await act(async () => {
      await Promise.resolve();
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);
  });

  it('stops polling on 403 for the current session without globally disabling subsequent sessions', async () => {
    const BrowserHandovers = await loadComponent();
    mocks.apiFetch
      .mockResolvedValueOnce(jsonResponse({ code: 'forbidden' }, 403))
      .mockResolvedValueOnce(jsonResponse({ handovers: [] }, 200));

    const first = render(<BrowserHandovers sessionId="ses_denied" active />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);

    first.unmount();

    render(<BrowserHandovers sessionId="ses_allowed" active />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(mocks.apiFetch).toHaveBeenCalledTimes(2);
  });
});
