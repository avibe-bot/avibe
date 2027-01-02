/** @vitest-environment jsdom */
// An open chat says that Avibe cannot be reached after ten seconds, not before, not for a cut stream alone, and not
// in the moment a page wakes up.
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import type { ServiceReadinessState } from '../../lib/useServiceReadiness';
import { ChatAwayNotice } from './ChatOfflineState';

const probe = vi.hoisted(() => vi.fn());
vi.mock('../../lib/useServiceReadiness', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../lib/useServiceReadiness')>(),
  probeServiceReadiness: probe,
}));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

let visible: DocumentVisibilityState = 'visible';
const turn = (to: DocumentVisibilityState) => act(() => { visible = to; document.dispatchEvent(new Event('visibilitychange')); });
const pass = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
const answers = (state: ServiceReadinessState) => probe.mockResolvedValue({ state });
const shown = () => screen.queryByText('chat.offline.notice') !== null;

beforeEach(() => {
  vi.useFakeTimers();
  visible = 'visible';
  vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visible);
  probe.mockReset();
  answers('unreachable');
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); });

it('comes after ten seconds, lies over the page, and goes when the connection is back', async () => {
  const view = render(<ChatAwayNotice connected={false} />);
  await pass(9_900);
  expect(shown()).toBe(false);
  expect(probe).not.toHaveBeenCalled();
  await pass(200);
  expect(shown()).toBe(true);
  expect(view.container.firstElementChild?.className).toContain('h-0');
  view.rerender(<ChatAwayNotice connected />);
  expect(shown()).toBe(false);
  // The next time it counts anew.
  view.rerender(<ChatAwayNotice connected={false} />);
  await pass(9_000);
  expect(shown()).toBe(false);
});

it('says nothing while Avibe answers and only the stream is cut, and looks again', async () => {
  answers('ready');
  render(<ChatAwayNotice connected={false} />);
  await pass(10_100);
  expect(shown()).toBe(false);
  answers('restarting');
  await pass(10_100);
  expect(shown()).toBe(true);
  answers('ready');
  await pass(10_100);
  expect(shown()).toBe(false);
  // Its page server alone is still there.
  answers('stopped');
  await pass(10_100);
  expect(shown()).toBe(true);
});

it('takes a question that hangs for an answer', async () => {
  const signals: AbortSignal[] = [];
  probe.mockImplementation(({ signal }: { signal: AbortSignal }) => new Promise((resolve) => {
    signals.push(signal);
    signal.addEventListener('abort', () => resolve({ state: 'unreachable' }));
  }));
  render(<ChatAwayNotice connected={false} />);
  await pass(10_100);
  expect(shown()).toBe(false);
  await pass(5_000);
  expect(shown()).toBe(true);
  // Given up, so that hanging ones do not pile up.
  expect(signals.map(({ aborted }) => aborted)).toEqual([true]);
});

it('stays silent when a page wakes up, and asks nothing in the background', async () => {
  render(<ChatAwayNotice connected={false} />);
  await pass(8_000);
  turn('hidden');
  await pass(60_000);
  expect(probe).not.toHaveBeenCalled();
  turn('visible');
  await pass(9_000);
  expect(shown()).toBe(false);
  await pass(1_100);
  expect(shown()).toBe(true);
});
