/* @vitest-environment jsdom */

import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useStatus, type RuntimeStatus } from './StatusContext';
import { StatusProvider } from './StatusProvider';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('../lib/apiFetch', () => ({ apiFetch }));

const Consumer = ({ onControl }: { onControl?: (fn: ReturnType<typeof useStatus>['control']) => void }) => {
  const { status, control, controlPending } = useStatus();
  onControl?.(control);
  return (
    <>
      <pre data-testid="status-json">{JSON.stringify(status)}</pre>
      <span data-testid="control-pending">{controlPending ?? 'idle'}</span>
    </>
  );
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe('StatusProvider startup_refusal handling', () => {
  it('exposes startup_refusal from GET /status and clears it when absent', async () => {
    const refusal = {
      kind: 'insufficient_disk_space' as const,
      need_bytes: 2_100_000_001,
      path: '/Volumes/Data/Avibe/state',
      nothing_changed: true,
    };
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(JSON.stringify({ state: 'stopped', startup_refusal: refusal }), { status: 200 }),
    );

    render(
      <StatusProvider>
        <Consumer />
      </StatusProvider>,
    );

    await waitFor(() => {
      const parsed = JSON.parse(screen.getByTestId('status-json').textContent || '{}') as RuntimeStatus;
      expect(parsed.state).toBe('stopped');
      expect(parsed.startup_refusal).toEqual(refusal);
    });
    expect(fetchMock).toHaveBeenCalledWith('/status');
  });

  it('applies nested status from POST /api/control immediately when a start is refused', async () => {
    const refusal = {
      kind: 'insufficient_disk_space' as const,
      need_bytes: 100_000_000,
      path: '/Volumes/Data/Avibe/state',
      nothing_changed: false,
    };
    vi.spyOn(globalThis, 'fetch').mockImplementation(
      async () => new Response(JSON.stringify({ state: 'stopped' }), { status: 200 }),
    );
    vi.spyOn(console, 'error').mockImplementation(() => {});
    apiFetch.mockResolvedValue(
      new Response(
        JSON.stringify({
          ok: false,
          code: 'insufficient_disk_space',
          status: { state: 'stopped', startup_refusal: refusal },
        }),
        { status: 507 },
      ),
    );

    let controlFn: ReturnType<typeof useStatus>['control'] | undefined;
    render(
      <StatusProvider>
        <Consumer onControl={(fn) => { controlFn = fn; }} />
      </StatusProvider>,
    );

    await waitFor(() => {
      const parsed = JSON.parse(screen.getByTestId('status-json').textContent || '{}') as RuntimeStatus;
      expect(parsed.state).toBe('stopped');
    });

    await act(async () => {
      await expect(controlFn?.('start')).rejects.toMatchObject({ code: 'insufficient_disk_space' });
    });

    const parsed = JSON.parse(screen.getByTestId('status-json').textContent || '{}') as RuntimeStatus;
    expect(parsed.startup_refusal).toEqual(refusal);
    expect(screen.getByTestId('control-pending').textContent).toBe('idle');
  });

  it('tracks controlPending while a control action is in flight and clears it on settle', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(
      async () => new Response(JSON.stringify({ state: 'stopped' }), { status: 200 }),
    );
    let resolveControl: ((response: Response) => void) | null = null;
    apiFetch.mockImplementation(
      () => new Promise<Response>((resolve) => { resolveControl = resolve; }),
    );

    let controlFn: ReturnType<typeof useStatus>['control'] | undefined;
    render(
      <StatusProvider>
        <Consumer onControl={(fn) => { controlFn = fn; }} />
      </StatusProvider>,
    );
    await waitFor(() => expect(screen.getByTestId('control-pending').textContent).toBe('idle'));

    let pendingPromise: Promise<unknown> | undefined;
    act(() => {
      pendingPromise = controlFn?.('start');
    });
    expect(screen.getByTestId('control-pending').textContent).toBe('start');

    // Overlapping control calls reject so other callers (e.g. VersionBadge restart) never treat a skipped call as success.
    await expect(controlFn?.('restart')).rejects.toMatchObject({ code: 'control_in_progress' });
    expect(apiFetch).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveControl?.(new Response(JSON.stringify({ ok: true, status: { state: 'running' } }), { status: 200 }));
      await pendingPromise;
    });
    expect(screen.getByTestId('control-pending').textContent).toBe('idle');
  });
});
