/** @vitest-environment jsdom */

import { act, cleanup, renderHook } from '@testing-library/react';
import { createInstance } from 'i18next';
import { createElement, type ReactNode } from 'react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ModelRecoveryState } from '../context/ApiContext';
import en from '../i18n/en.json';
import zh from '../i18n/zh.json';
import { useModelHubRecovery } from './modelHubRecovery';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  resources: { en: { translation: en }, zh: { translation: zh } },
  interpolation: { escapeValue: false },
});
const wrapper = ({ children }: { children: ReactNode }) => createElement(I18nextProvider, { i18n }, children);
const start = Date.parse('2026-09-09T04:00:00Z');
const progress = (overrides: Partial<ModelRecoveryState> = {}): ModelRecoveryState => ({
  request_id: 'request-1',
  phase: 'waiting',
  attempt_count: 1,
  started_at: new Date(start).toISOString(),
  window_end: new Date(start + 120_000).toISOString(),
  source_id: 'private-source',
  reason: 'https://private-host.invalid/diagnostic',
  next_eligible_at: new Date(start + 30_000).toISOString(),
  ...overrides,
});
const mount = (snapshot: unknown = [progress()], working = true) => renderHook(
  ({ snapshot, working }) => useModelHubRecovery(snapshot, working),
  { initialProps: { snapshot, working }, wrapper },
);

beforeEach(async () => {
  vi.useFakeTimers();
  vi.setSystemTime(start);
  await i18n.changeLanguage('en');
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('quiet Model Hub recovery label', () => {
  it('keeps the generic indicator for five seconds and clears a short recovery silently', () => {
    const { result, rerender } = mount();
    expect(result.current).toEqual({ active: true, label: null });
    act(() => vi.advanceTimersByTime(4999));
    expect(result.current.label).toBeNull();
    rerender({ snapshot: [], working: true });
    act(() => vi.advanceTimersByTime(1000));
    expect(result.current).toEqual({ active: false, label: null });
  });

  it('says that the first engine is still being fetched, and switches at ten minutes while still waiting', async () => {
    const { result } = mount([progress({ reason: 'engine_missing', next_eligible_at: null })]);
    act(() => vi.advanceTimersByTime(5000));
    expect(result.current.label).toBe('What the models need is still downloading. This message is answered by itself afterwards.');
    await act(async () => { await i18n.changeLanguage('zh'); });
    expect(result.current.label).toBe('模型要用的组件还在下载，下载好以后会自动回复这条消息。');

    // Just before 10 minutes: still the initial downloading wording.
    await act(async () => { await i18n.changeLanguage('en'); });
    act(() => vi.advanceTimersByTime(10 * 60 * 1000 - 6000));
    expect(result.current).toEqual({
      active: true,
      label: 'What the models need is still downloading. This message is answered by itself afterwards.',
    });

    // At 10 minutes: switches automatically to the long-wait wording while keeping active=true.
    act(() => vi.advanceTimersByTime(1000));
    expect(result.current).toEqual({
      active: true,
      label: 'The download is taking longer than usual and is still being retried. You can check your connection, or stop this message.',
    });
    await act(async () => { await i18n.changeLanguage('zh'); });
    expect(result.current).toEqual({
      active: true,
      label: '下载比平时久，还在自动重试。可以检查一下网络，也可以先停止这条消息。',
    });
  });

  it('says that the engine is being replaced, and that it takes longer once it does', async () => {
    const { result } = mount([progress({ reason: 'engine_is_replaced', next_eligible_at: null })]);
    act(() => vi.advanceTimersByTime(5000));
    expect(result.current.label).toBe('Avibe is replacing a component the models need. This usually takes a few minutes, and your message is answered by itself afterwards.');
    await act(async () => { await i18n.changeLanguage('zh'); });
    expect(result.current.label).toBe('正在更换模型要用的组件，一般几分钟，换好以后会自动回复这条消息。');
    act(() => vi.advanceTimersByTime(10 * 60 * 1000));
    expect(result.current.label).toBe('下载比平时久，还在自动重试。可以检查一下网络，也可以先停止这条消息。');
  });

  it('names a full disk from the first word on, and the download again once there is room', async () => {
    const { result, rerender } = mount([progress({ reason: 'engine_has_no_room', next_eligible_at: null })]);
    act(() => vi.advanceTimersByTime(5000));
    expect(result.current.label).toBe("This computer's disk is full, so what the models need does not fit. Free some space and the answer goes on by itself.");
    await act(async () => { await i18n.changeLanguage('zh'); });
    act(() => vi.advanceTimersByTime(11 * 60 * 1000));
    expect(result.current.label).toBe('这台电脑的磁盘满了，模型要用的组件装不下。腾出一些空间，会自动接着回答。');
    rerender({ snapshot: [progress({ reason: 'engine_missing', next_eligible_at: null })], working: true });
    expect(result.current.label).toBe('下载比平时久，还在自动重试。可以检查一下网络，也可以先停止这条消息。');
  });

  it('says when an engine that does not start is tried again, and that the message goes by itself', () => {
    const { result, rerender } = mount([progress({ reason: 'engine_does_not_start', next_eligible_at: new Date(start + 20 * 60_000).toISOString() })]);
    expect(result.current).toEqual({ active: true, label: null });
    act(() => vi.advanceTimersByTime(5000));
    expect(result.current).toEqual({
      active: true, engineDoesNotStart: true,
      label: 'Model Hub did not start. It is tried again in 20 min, and this message is answered by itself once it runs.',
    });
    rerender({ snapshot: [progress({ reason: 'engine_does_not_start', next_eligible_at: new Date(start + 24 * 3600_000).toISOString() })], working: true });
    expect(result.current.label).toContain('within 24 hours');
    rerender({ snapshot: [progress({ reason: 'engine_does_not_start', next_eligible_at: new Date(start).toISOString() })], working: true });
    expect(result.current.label).toContain('tried again soon');
  });

  it('reveals at server start + 5s when a reload lands between display ticks', () => {
    vi.setSystemTime(start + 3250);
    const { result } = mount();
    act(() => vi.advanceTimersByTime(1749));
    expect(result.current.label).toBeNull();
    act(() => vi.advanceTimersByTime(1));
    expect(result.current.label).toBe('Waiting to retry in about 25s');
  });

  it('restores a mature wait immediately on reload and keeps its debounce through updates', () => {
    vi.setSystemTime(start + 6000);
    const { result, rerender } = mount();
    expect(result.current.label).toBe('Waiting to retry in about 24s');
    rerender({
      snapshot: [progress({ attempt_count: 2, next_eligible_at: new Date(start + 40_000).toISOString() })],
      working: true,
    });
    expect(result.current.label).toBe('Waiting to retry in about 34s');
  });

  it('MH-RETRY-WEB-001: never infers an attempt, recovery, or end from either deadline expiring', () => {
    vi.setSystemTime(start + 29_000);
    const { result, rerender } = mount();
    expect(result.current.label).toBe('Waiting to retry in about 1s');
    act(() => vi.advanceTimersByTime(1000));
    expect(result.current.label).toBe('Waiting to retry…');
    act(() => vi.advanceTimersByTime(100_000));
    expect(result.current).toEqual({ active: true, label: 'Waiting to retry…' });
    rerender({ snapshot: [progress({ phase: 'attempting' })], working: true });
    expect(result.current.label).toBe('Trying again…');
    act(() => vi.advanceTimersByTime(120_000));
    expect(result.current.label).toBe('Trying again…');
  });

  it.each([
    [0, 'Waiting to retry…', '等待重试…'],
    [89, 'Waiting to retry in about 89s', '等待重试，预计 89 秒'],
    [90, 'Waiting to retry in about 2 minutes', '等待重试，预计 2 分钟'],
    [91, 'Waiting to retry in about 2 minutes', '等待重试，预计 2 分钟'],
    [840, 'Waiting to retry in about 14 minutes', '等待重试，预计 14 分钟'],
  ])('says minutes from 90 seconds on and never too early: %i', async (seconds, inEnglish, inChinese) => {
    vi.setSystemTime(start + 6000);
    const { result, rerender } = mount([progress({ next_eligible_at: new Date(start + 6000 + seconds * 1000).toISOString() })]);
    expect(result.current.label).toBe(inEnglish);
    await act(async () => { await i18n.changeLanguage('zh'); });
    rerender({ snapshot: [progress({ next_eligible_at: new Date(start + 6000 + seconds * 1000).toISOString() })], working: true });
    expect(result.current.label).toBe(inChinese);
  });

  it('clears immediately on server clear or idle and debounces a new request from its own start', () => {
    vi.setSystemTime(start + 6000);
    const { result, rerender } = mount();
    rerender({ snapshot: [], working: true });
    expect(result.current.label).toBeNull();
    rerender({ snapshot: [progress()], working: false });
    expect(result.current).toEqual({ active: false, label: null });
    rerender({ snapshot: [progress({ request_id: 'new', started_at: new Date(Date.now()).toISOString() })], working: true });
    expect(result.current).toEqual({ active: true, label: null });
    act(() => vi.advanceTimersByTime(5000));
    expect(result.current.label).toBe('Waiting to retry in about 19s');
  });

  it('keeps one stable oldest-request label while peer requests are added, reordered, and removed', () => {
    vi.setSystemTime(start + 10_000);
    const oldest = progress();
    const peer = progress({ request_id: 'peer', phase: 'attempting', started_at: new Date(start + 1000).toISOString() });
    const { result, rerender } = mount([peer, oldest]);
    expect(result.current.label).toBe('Waiting to retry in about 20s');
    rerender({ snapshot: [oldest, peer], working: true });
    expect(result.current.label).toBe('Waiting to retry in about 20s');
    rerender({ snapshot: [peer], working: true });
    expect(result.current.label).toBe('Trying again…');
  });

  it.each([
    undefined, null, {}, [null], ['waiting'],
    [{ request_id: 'incomplete' }],
    [progress({ phase: 'recovered' as 'waiting' })],
    [progress({ request_id: '' })],
    [progress({ attempt_count: -1 })],
    [progress({ attempt_count: 1.5 })],
    [progress({ attempt_count: '2' as unknown as number })],
    [progress({ started_at: 'bad' })],
    [progress({ started_at: '2026-02-30T00:00:00Z' })],
    [progress({ started_at: '2026-09-09T04:00:00' })],
    [progress({ window_end: 'bad' })],
    [progress({ window_end: new Date(start - 1000).toISOString() })],
  ])('leaves malformed recovery to the existing generic indicator: %j', (snapshot) => {
    vi.setSystemTime(start + 6000);
    const { result, rerender } = mount();
    rerender({ snapshot, working: true });
    expect(result.current).toEqual({ active: false, label: null });
  });

  it.each([null, 'invalid', '2026-09-09T04:00:00', 100, {}])(
    'uses generic waiting for unavailable/malformed advisory time: %j',
    (next_eligible_at) => {
      vi.setSystemTime(start + 6000);
      const { result } = mount([{ ...progress(), next_eligible_at }]);
      expect(result.current.label).toBe('Waiting to retry…');
    },
  );

  it('accepts UTC offsets and fractional precision from the controller, ignoring malformed peers', () => {
    vi.setSystemTime(start + 6000);
    const { result } = mount([null, progress({
      started_at: '2026-09-09T04:00:00.000000+00:00',
      window_end: '2026-09-09T04:02:00.000000+00:00',
      next_eligible_at: '2026-09-09T04:00:30.000000+00:00',
    })]);
    expect(result.current.label).toBe('Waiting to retry in about 24s');
    expect(result.current.label).not.toMatch(/private|https|2026|UTC/);
  });

  it('renders localized waiting and attempting without diagnostic fields', async () => {
    await i18n.changeLanguage('zh');
    vi.setSystemTime(start + 6000);
    const { result, rerender } = mount();
    expect(result.current.label).toBe('等待重试，预计 24 秒');
    rerender({ snapshot: [progress({ next_eligible_at: null })], working: true });
    expect(result.current.label).toBe('等待重试…');
    rerender({ snapshot: [progress({ phase: 'attempting' })], working: true });
    expect(result.current.label).toBe('正在重试…');
  });

  it('catches up after a suspended tab without restarting the debounce', () => {
    const { result } = mount();
    vi.setSystemTime(start + 8000);
    act(() => document.dispatchEvent(new Event('visibilitychange')));
    expect(result.current.label).toBe('Waiting to retry in about 22s');
  });
});
