/** @vitest-environment jsdom */
import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { nativeLiveActivityObserve } from './native';
import { useLiveActivityObservation } from './useLiveActivityObservation';

const observation = { sessionId: 'ses_a', agentName: '首席安全官', sessionTitle: '依赖审计 🔒', running: true };
function shell(capabilities: Record<string, number>) {
  const call = vi.fn(async (_method: string, _params?: Record<string, unknown>) => ({ ok: true }));
  vi.stubGlobal('avibeNative', { contract: 1, platform: 'ios', shellVersion: 'test', capabilities, call, on: () => () => {} });
  return call;
}
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it.each([
  {},
  { liveActivities: 1 },
  { liveActivities: 2 },
  { lockScreenProgress: 0 },
  { turnObservation: 0 },
  { lockScreenProgress: 0, turnObservation: 0 },
])('does not observe with capabilities %j', async (capabilities) => {
  const call = shell(capabilities);
  const view = renderHook(() => useLiveActivityObservation(observation));
  view.unmount();
  expect(await nativeLiveActivityObserve(observation)).toBeNull();
  expect(call).not.toHaveBeenCalled();
});

it('observes with turnObservation alone without lockScreenProgress', async () => {
  const call = shell({ turnObservation: 1 });
  const view = renderHook((props) => useLiveActivityObservation(props), { initialProps: observation });
  expect(call).toHaveBeenCalledExactlyOnceWith('liveActivity.observe', observation);
  view.rerender({ ...observation, running: false });
  expect(call).toHaveBeenLastCalledWith('liveActivity.observe', { ...observation, running: false });
  view.unmount();
  expect(call).toHaveBeenLastCalledWith('liveActivity.observe', { sessionId: null });
  expect(await nativeLiveActivityObserve(observation)).toEqual({ ok: true });
  expect(call).toHaveBeenCalledTimes(4);
});

it('observes changed fields once, preserves Unicode and clears on departure', () => {
  const call = shell({ lockScreenProgress: 1 });
  const view = renderHook((props) => useLiveActivityObservation(props), { initialProps: observation });
  expect(call).toHaveBeenCalledExactlyOnceWith('liveActivity.observe', observation);
  view.rerender({ ...observation });
  expect(call).toHaveBeenCalledTimes(1);
  for (const change of [{ running: false }, { sessionTitle: '另一个标题' }, { agentName: 'Vibey' }, { sessionId: 'ses_b' }]) {
    const next = { ...observation, ...change };
    view.rerender(next);
    expect(call).toHaveBeenLastCalledWith('liveActivity.observe', next);
    const count = call.mock.calls.length;
    view.rerender({ ...next });
    expect(call).toHaveBeenCalledTimes(count);
  }
  view.unmount();
  expect(call).toHaveBeenLastCalledWith('liveActivity.observe', { sessionId: null });
  expect(call).toHaveBeenCalledTimes(6);
});

it('deduplicates a cleared observation and accepts a Bot without a title', async () => {
  const call = shell({ lockScreenProgress: 1 });
  const view = renderHook((props: Parameters<typeof useLiveActivityObservation>[0]) => useLiveActivityObservation(props), {
    initialProps: { ...observation, sessionTitle: null },
  });
  view.rerender({ sessionId: null });
  view.rerender({ sessionId: null });
  view.unmount();
  await act(async () => {});
  expect(call.mock.calls.map((args) => args[1])).toEqual([{ ...observation, sessionTitle: null }, { sessionId: null }]);
});

it('strips partner and avatar for v1 shells and sends them with deduplication for v2 shells', async () => {
  const v1Call = shell({ lockScreenProgress: 1 });
  const partnerObs = {
    sessionId: 'top_abc',
    agentName: '歪比',
    sessionTitle: null,
    running: true,
    partner: true,
    avatar: { kind: 'mascot' as const },
  };
  const v1View = renderHook((props: Parameters<typeof useLiveActivityObservation>[0]) => useLiveActivityObservation(props), {
    initialProps: partnerObs,
  });
  expect(v1Call).toHaveBeenCalledExactlyOnceWith('liveActivity.observe', {
    sessionId: 'top_abc',
    agentName: '歪比',
    sessionTitle: null,
    running: true,
  });
  v1View.unmount();

  const v2Call = shell({ lockScreenProgress: 2 });
  const v2View = renderHook((props: Parameters<typeof useLiveActivityObservation>[0]) => useLiveActivityObservation(props), {
    initialProps: partnerObs,
  });
  expect(v2Call).toHaveBeenCalledExactlyOnceWith('liveActivity.observe', partnerObs);
  // Fresh avatar object with identical content does not trigger a duplicate bridge call.
  v2View.rerender({ ...partnerObs, avatar: { kind: 'mascot' } });
  expect(v2Call).toHaveBeenCalledTimes(1);
  // Updating the avatar sends one updated observation.
  v2View.rerender({ ...partnerObs, avatar: { kind: 'emoji', emoji: '🦊', hue: 24 } });
  expect(v2Call).toHaveBeenCalledTimes(2);
  expect(v2Call).toHaveBeenLastCalledWith('liveActivity.observe', {
    ...partnerObs,
    avatar: { kind: 'emoji', emoji: '🦊', hue: 24 },
  });
  v2View.unmount();
  await act(async () => {});
});
