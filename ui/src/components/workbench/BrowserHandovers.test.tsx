/** @vitest-environment jsdom */

import { Profiler } from 'react';
import { act, cleanup, render, screen } from '@testing-library/react';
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

import { BrowserHandovers } from './BrowserHandovers';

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
    vi.resetAllMocks();
    Reflect.deleteProperty(document, 'visibilityState');
  });

  it('avoids redundant re-renders when repeated polls return structurally unchanged handovers', async () => {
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

  it.each([
    { status: 404, code: 'not_found' },
    { status: 403, code: 'forbidden' },
  ])('stops polling on $status for the current session without blocking subsequent sessions', async ({ status, code }) => {
    mocks.apiFetch
      .mockResolvedValueOnce(jsonResponse({ code }, status))
      .mockResolvedValueOnce(jsonResponse({ handovers: [] }, 200));

    const first = render(<BrowserHandovers sessionId={`ses_stopped_${status}`} active />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);

    // No further 5s polls for the stopped session (including across visibility changes).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
      setVisibility('hidden');
      setVisibility('visible');
      await Promise.resolve();
    });
    expect(mocks.apiFetch).toHaveBeenCalledTimes(1);

    first.unmount();

    // Switching to another session still fetches handovers cleanly (no cross-session poisoning).
    render(<BrowserHandovers sessionId={`ses_next_${status}`} active />);
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(mocks.apiFetch).toHaveBeenCalledTimes(2);
    expect(mocks.apiFetch).toHaveBeenLastCalledWith(
      `/api/sessions/ses_next_${status}/browser-handovers`,
      expect.objectContaining({ cache: 'no-store' }),
    );
  });

  it.each([403, 404, 503])('keeps a recoverable handover on temporary 503, then clears it on definitive %i', async (status) => {
    const code = status === 503 ? 'browser_access_disabled' : 'browser_handover_request_refused';
    mocks.apiFetch
      .mockResolvedValueOnce(jsonResponse({ handovers: [{ hold_id: 'hold', online: false }] }))
      .mockResolvedValueOnce(jsonResponse({ code: 'authorization_unavailable' }, 503))
      .mockResolvedValueOnce(jsonResponse({ code }, status));
    render(<BrowserHandovers sessionId="example" active />);

    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByRole('button', { name: 'chat.browserHandover.takeBack' })).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(screen.getByRole('button', { name: 'chat.browserHandover.takeBack' })).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(screen.queryByRole('button', { name: 'chat.browserHandover.takeBack' })).toBeNull();
  });

  it('can show a new handover without remounting the chat after the previous one disappeared', async () => {
    mocks.apiFetch
      .mockResolvedValueOnce(jsonResponse({ handovers: [{ hold_id: 'old', online: false }] }))
      .mockResolvedValueOnce(jsonResponse({ code: 'not_found' }, 404))
      .mockResolvedValueOnce(jsonResponse({ handovers: [{ hold_id: 'new', online: true }] }));
    render(<BrowserHandovers sessionId="example" active />);

    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByText('chat.browserHandover.offline')).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(screen.queryByRole('button', { name: 'chat.browserHandover.takeBack' })).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(screen.getByText('chat.browserHandover.online')).toBeTruthy();
  });
});
