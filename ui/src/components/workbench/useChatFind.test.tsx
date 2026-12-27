// @vitest-environment jsdom
import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError, type WorkbenchMessage } from '@/context/ApiContext';

import { loadRestoredLatestWindow, useChatFind } from './useChatFind';

const mocks = vi.hoisted(() => ({
  api: {
    findSessionMessages: vi.fn(),
    listSessionMessages: vi.fn(),
  },
}));

vi.mock('@/context/ApiContext', async (original) => ({
  ...(await original<typeof import('@/context/ApiContext')>()),
  useApi: () => mocks.api,
}));

function makeMsg(id: string, text: string): WorkbenchMessage {
  return {
    id,
    scope_id: 'avibe::project::p1',
    session_id: 'ses_a',
    platform: 'avibe',
    author: 'agent',
    type: 'result',
    source: 'agent',
    author_id: null,
    author_name: null,
    native_message_id: null,
    parent_native_message_id: null,
    text,
    content: {},
    metadata: {},
    created_at: '2026-11-29T10:00:00Z',
    updated_at: '2026-11-29T10:00:00Z',
    delivered_at: '2026-11-29T10:00:00Z',
    read_at: null,
  };
}

describe('useChatFind', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    mocks.api.findSessionMessages.mockResolvedValue({ matches: [], total: 0 });
    mocks.api.listSessionMessages.mockResolvedValue({
      messages: [],
      next_before_id: null,
      next_after_id: null,
    });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('preserves active anchor when server matches arrive and drops stale around_id responses', async () => {
    const m1 = makeMsg('m1', 'release one');
    const m2 = makeMsg('m2', 'release two');
    const older1 = makeMsg('m_old_1', 'older release 1');
    const older2 = makeMsg('m_old_2', 'older release 2');

    let resolveOlder1!: (v: unknown) => void;
    let resolveOlder2!: (v: unknown) => void;
    mocks.api.findSessionMessages.mockResolvedValue({
      matches: [
        { message_id: 'm_old_2', count: 1 },
        { message_id: 'm_old_1', count: 1 },
        { message_id: 'm1', count: 1 },
        { message_id: 'm2', count: 1 },
      ],
      total: 4,
    });
    mocks.api.listSessionMessages
      .mockImplementationOnce(() => new Promise((r) => { resolveOlder1 = r; }))
      .mockImplementationOnce(() => new Promise((r) => { resolveOlder2 = r; }));

    const onLoadAroundWindow = vi.fn();
    const onReloadLatest = vi.fn().mockResolvedValue(true);
    const followingTailRef = { current: true };
    const transcriptScrollRef = { current: null };

    const { result } = renderHook(
      ({ sessionId, messages, showPageActive }) =>
        useChatFind({
          sessionId,
          messages,
          olderCursor: 'm_old_1',
          showHarnessMessages: true,
          showPageActive,
          historicalWindow: false,
          followingTailRef,
          transcriptScrollRef,
          onLoadAroundWindow,
          onReloadLatest,
        }),
      { initialProps: { sessionId: 'ses_a', messages: [m1, m2], showPageActive: false } },
    );

    act(() => result.current.openFind());
    act(() => result.current.setQuery('release'));
    // Instant local feedback before server settles: newest loaded match (m2) is active.
    expect(result.current.totalMatches).toBe(2);
    expect(result.current.activeMatch).toEqual({ messageId: 'm2', occurrenceInMessage: 0, globalIndex: 2 });
    expect(Array.from(result.current.matchedMessageIds)).toEqual(['m1', 'm2']);

    // Server responds with 2 older hits; anchor stays on m2 (now 4 / 4) without drifting!
    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });
    expect(result.current.totalMatches).toBe(4);
    expect(result.current.activeMatch).toEqual({ messageId: 'm2', occurrenceInMessage: 0, globalIndex: 4 });

    // Step back to m1 (loaded), then m_old_1 (triggers around_id #1), then immediately m_old_2 (#2).
    act(() => result.current.step(-1));
    expect(result.current.activeMatch?.messageId).toBe('m1');
    act(() => result.current.step(-1));
    expect(result.current.activeMatch?.messageId).toBe('m_old_1');
    expect(result.current.loadingOlder).toBe(true);
    act(() => result.current.step(-1));
    expect(result.current.activeMatch?.messageId).toBe('m_old_2');

    // Stale response #1 resolves late and MUST be ignored.
    await act(async () => {
      resolveOlder1({ messages: [older1], next_before_id: null, next_after_id: 'm1' });
      await Promise.resolve();
    });
    expect(onLoadAroundWindow).not.toHaveBeenCalled();

    // Fresh response #2 resolves and loads older2 window.
    await act(async () => {
      resolveOlder2({ messages: [older2], next_before_id: null, next_after_id: 'm_old_1' });
      await Promise.resolve();
    });
    expect(onLoadAroundWindow).toHaveBeenCalledTimes(1);
    expect(onLoadAroundWindow).toHaveBeenCalledWith({
      messages: [older2],
      nextBeforeId: null,
      historicalWindow: true,
    });
  });

  it('closes Find permanently on session switch A -> B -> A and Show Page toggle', () => {
    const m1 = makeMsg('m1', 'release');
    const { result, rerender } = renderHook(
      ({ sessionId, showPageActive }) =>
        useChatFind({
          sessionId,
          messages: [m1],
          olderCursor: null,
          showHarnessMessages: true,
          showPageActive,
          historicalWindow: false,
          followingTailRef: { current: true },
          transcriptScrollRef: { current: null },
          onLoadAroundWindow: vi.fn(),
          onReloadLatest: vi.fn().mockResolvedValue(true),
        }),
      { initialProps: { sessionId: 'ses_a', showPageActive: false } },
    );

    act(() => {
      result.current.openFind();
      result.current.setQuery('release');
    });
    expect(result.current.open).toBe(true);

    // Switch A -> B -> A: Find must stay closed when returning to A.
    rerender({ sessionId: 'ses_b', showPageActive: false });
    expect(result.current.open).toBe(false);
    rerender({ sessionId: 'ses_a', showPageActive: false });
    expect(result.current.open).toBe(false);
    expect(result.current.query).toBe('');

    // Reopen, toggle Show Page on then off: Find must stay closed.
    act(() => {
      result.current.openFind();
      result.current.setQuery('release');
    });
    expect(result.current.open).toBe(true);
    rerender({ sessionId: 'ses_a', showPageActive: true });
    expect(result.current.open).toBe(false);
    rerender({ sessionId: 'ses_a', showPageActive: false });
    expect(result.current.open).toBe(false);
  });

  it('restores original historical window and previous focus when Find closes', async () => {
    const histMsg = makeMsg('m_hist', 'original historical window');
    const jumpMsg = makeMsg('m_other', 'release jump');
    mocks.api.findSessionMessages.mockResolvedValue({
      matches: [{ message_id: 'm_other', count: 1 }],
      total: 1,
    });
    mocks.api.listSessionMessages.mockResolvedValue({
      messages: [jumpMsg],
      next_before_id: 'm_before_jump',
      next_after_id: 'm_after_jump',
    });

    const onLoadAroundWindow = vi.fn();
    const onReloadLatest = vi.fn().mockResolvedValue(true);
    const focusTarget = document.createElement('textarea');
    document.body.appendChild(focusTarget);
    focusTarget.focus();

    const { result } = renderHook(() =>
      useChatFind({
        sessionId: 'ses_a',
        messages: [histMsg],
        olderCursor: 'm_before_hist',
        showHarnessMessages: true,
        showPageActive: false,
        historicalWindow: true,
        followingTailRef: { current: false },
        transcriptScrollRef: { current: null },
        onLoadAroundWindow,
        onReloadLatest,
      }),
    );

    act(() => result.current.openFind());
    act(() => result.current.setQuery('release'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });
    expect(onLoadAroundWindow).toHaveBeenCalledTimes(1);

    // Move focus away (as if Find input had focus), then close Find.
    focusTarget.blur();
    act(() => result.current.closeFind());
    await act(async () => {
      await vi.runAllTimersAsync();
    });

    // Must restore the original historical slice & cursor instead of calling onReloadLatest!
    expect(onReloadLatest).not.toHaveBeenCalled();
    expect(onLoadAroundWindow).toHaveBeenLastCalledWith({
      messages: [histMsg],
      nextBeforeId: 'm_before_hist',
      historicalWindow: true,
    });
    expect(document.activeElement).toBe(focusTarget);
    focusTarget.remove();
  });

  it('reloads live tail instead of restoring stale snapshot when scrolled up in latest window, and drops in-flight around_id when abandoned', async () => {
    const m1 = makeMsg('m1', 'release one');
    const pendingRow = makeMsg('pending_1', 'pending send');
    const olderMsg = makeMsg('m_old', 'older release');

    let resolveOlder!: (v: unknown) => void;
    mocks.api.findSessionMessages.mockResolvedValue({
      matches: [
        { message_id: 'm_old', count: 1 },
        { message_id: 'm1', count: 1 },
      ],
      total: 2,
    });
    mocks.api.listSessionMessages.mockImplementationOnce(
      () => new Promise((r) => { resolveOlder = r; }),
    );

    const onLoadAroundWindow = vi.fn();
    const onReloadLatest = vi.fn().mockResolvedValue(true);

    const { result, rerender } = renderHook(
      ({ showPageActive }) =>
        useChatFind({
          sessionId: 'ses_a',
          messages: [m1, pendingRow],
          storedMessages: [m1],
          olderCursor: 'm_old',
          showHarnessMessages: true,
          showPageActive,
          historicalWindow: false,
          followingTailRef: { current: false },
          transcriptScrollRef: { current: null },
          onLoadAroundWindow,
          onReloadLatest,
        }),
      { initialProps: { showPageActive: false } },
    );

    act(() => result.current.openFind());
    act(() => result.current.setQuery('release'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });

    // Step to unloaded older match -> starts around_id load; then immediately switch to Show Page.
    act(() => result.current.step(-1));
    expect(result.current.loadingOlder).toBe(true);
    rerender({ showPageActive: true });

    // Switching to Show Page restores live tail and invalidates the in-flight around_id response.
    expect(onReloadLatest).toHaveBeenCalledTimes(1);
    await act(async () => {
      resolveOlder({ messages: [olderMsg], next_before_id: null, next_after_id: 'm1' });
      await Promise.resolve();
    });
    expect(onLoadAroundWindow).not.toHaveBeenCalled();

    // Return from Show Page, open Find again while scrolled up in latest window, jump to m_old, then close.
    mocks.api.listSessionMessages.mockResolvedValueOnce({
      messages: [olderMsg],
      next_before_id: null,
      next_after_id: 'm1',
    });
    rerender({ showPageActive: false });
    act(() => result.current.openFind());
    act(() => result.current.setQuery('release'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });
    act(() => result.current.step(-1));
    await act(async () => {
      await Promise.resolve();
    });
    expect(onLoadAroundWindow).toHaveBeenCalledTimes(1);

    // Closing Find from a latest-window scrolled-up jump MUST call onReloadLatest (never put back pendingRow).
    act(() => result.current.closeFind());
    await act(async () => {
      await vi.runAllTimersAsync();
    });
    expect(onReloadLatest).toHaveBeenCalledTimes(2);
    expect(onLoadAroundWindow).toHaveBeenCalledTimes(1);
  });

  it('does not restart an in-flight around_id request when live messages arrive', async () => {
    const m1 = makeMsg('m1', 'release one');
    const m2 = makeMsg('m2', 'live streamed arrival');
    const olderMsg = makeMsg('m_old', 'older release');

    let resolveOlder!: (v: unknown) => void;
    mocks.api.findSessionMessages.mockResolvedValue({
      matches: [
        { message_id: 'm_old', count: 1 },
        { message_id: 'm1', count: 1 },
      ],
      total: 2,
    });
    mocks.api.listSessionMessages.mockImplementationOnce(
      () => new Promise((r) => { resolveOlder = r; }),
    );

    const onLoadAroundWindow = vi.fn();
    const { result, rerender } = renderHook(
      ({ messages }) =>
        useChatFind({
          sessionId: 'ses_a',
          messages,
          storedMessages: messages,
          olderCursor: 'm_old',
          showHarnessMessages: true,
          showPageActive: false,
          historicalWindow: false,
          followingTailRef: { current: true },
          transcriptScrollRef: { current: null },
          onLoadAroundWindow,
          onReloadLatest: vi.fn().mockResolvedValue(true),
        }),
      { initialProps: { messages: [m1] } },
    );

    act(() => result.current.openFind());
    act(() => result.current.setQuery('release'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });
    act(() => result.current.step(-1));
    expect(mocks.api.listSessionMessages).toHaveBeenCalledTimes(1);

    // Live message arrives while around_id is still in flight -> must NOT cancel or refetch!
    rerender({ messages: [m1, m2] });
    expect(mocks.api.listSessionMessages).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveOlder({ messages: [olderMsg], next_before_id: null, next_after_id: 'm1' });
      await Promise.resolve();
    });
    expect(onLoadAroundWindow).toHaveBeenCalledTimes(1);
    expect(onLoadAroundWindow).toHaveBeenCalledWith({
      messages: [olderMsg],
      nextBeforeId: null,
      historicalWindow: true,
    });
  });

  it('still restores scroll position and focus when closed while an around_id load is pending', async () => {
    const m1 = makeMsg('m1', 'release one');
    mocks.api.findSessionMessages.mockResolvedValue({
      matches: [
        { message_id: 'm_old', count: 1 },
        { message_id: 'm1', count: 1 },
      ],
      total: 2,
    });
    // Keep around_id unresolved while user presses Esc / close.
    mocks.api.listSessionMessages.mockReturnValue(new Promise(() => {}));

    const onReloadLatest = vi.fn().mockResolvedValue(true);
    const focusTarget = document.createElement('textarea');
    document.body.appendChild(focusTarget);
    focusTarget.focus();

    const scrollEl = document.createElement('div');
    Object.defineProperty(scrollEl, 'scrollHeight', { value: 1200, configurable: true });
    scrollEl.scrollTop = 320;
    const transcriptScrollRef = { current: scrollEl };
    const followingTailRef = { current: false };

    const { result } = renderHook(() =>
      useChatFind({
        sessionId: 'ses_a',
        messages: [m1],
        storedMessages: [m1],
        olderCursor: 'm_old',
        showHarnessMessages: true,
        showPageActive: false,
        historicalWindow: false,
        followingTailRef,
        transcriptScrollRef,
        onLoadAroundWindow: vi.fn(),
        onReloadLatest,
      }),
    );

    act(() => result.current.openFind());
    act(() => result.current.setQuery('release'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });
    act(() => result.current.step(-1));
    expect(result.current.loadingOlder).toBe(true);

    // Move focus to Find input (blur composer) and close while loadingOlder is still true.
    focusTarget.blur();
    scrollEl.scrollTop = 0;
    act(() => result.current.closeFind());
    await act(async () => {
      await vi.runAllTimersAsync();
    });

    expect(onReloadLatest).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(focusTarget);
    expect(scrollEl.scrollTop).toBe(1200);
    focusTarget.remove();
  });

  it('cancels pending around_id navigation and closes Find when composer submits', async () => {
    const m1 = makeMsg('m1', 'release one');
    const olderMsg = makeMsg('m_old', 'older release');
    let resolveOlder!: (v: unknown) => void;
    mocks.api.findSessionMessages.mockResolvedValue({
      matches: [
        { message_id: 'm_old', count: 1 },
        { message_id: 'm1', count: 1 },
      ],
      total: 2,
    });
    mocks.api.listSessionMessages.mockImplementationOnce(
      () => new Promise((r) => { resolveOlder = r; }),
    );

    const onLoadAroundWindow = vi.fn();
    const { result } = renderHook(() =>
      useChatFind({
        sessionId: 'ses_a',
        messages: [m1],
        storedMessages: [m1],
        olderCursor: 'm_old',
        showHarnessMessages: true,
        showPageActive: false,
        historicalWindow: false,
        followingTailRef: { current: true },
        transcriptScrollRef: { current: null },
        onLoadAroundWindow,
        onReloadLatest: vi.fn().mockResolvedValue(true),
      }),
    );

    act(() => result.current.openFind());
    act(() => result.current.setQuery('release'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });
    act(() => result.current.step(-1));
    expect(result.current.loadingOlder).toBe(true);

    // User sends a message from the composer while around_id is still in flight.
    act(() => result.current.clearSavedReadingPosition());
    expect(result.current.open).toBe(false);

    // Late around_id response MUST be dropped instead of overwriting the live conversation.
    await act(async () => {
      resolveOlder({ messages: [olderMsg], next_before_id: null, next_after_id: 'm1' });
      await Promise.resolve();
    });
    expect(onLoadAroundWindow).not.toHaveBeenCalled();
  });

  it('passes the pre-Find paginated latest slice to onReloadLatest so scrolled-up anchors survive close', async () => {
    const m1 = makeMsg('m1', 'paginated anchor row');
    const m2 = makeMsg('m2', 'latest release');
    const olderMsg = makeMsg('m_old', 'older release');

    mocks.api.findSessionMessages.mockResolvedValue({
      matches: [
        { message_id: 'm_old', count: 1 },
        { message_id: 'm2', count: 1 },
      ],
      total: 2,
    });
    mocks.api.listSessionMessages.mockResolvedValueOnce({
      messages: [olderMsg],
      next_before_id: null,
      next_after_id: 'm1',
    });

    const scrollEl = document.createElement('div');
    const rowEl = document.createElement('div');
    rowEl.setAttribute('data-message-id', 'm1');
    scrollEl.appendChild(rowEl);
    vi.spyOn(scrollEl, 'getBoundingClientRect').mockReturnValue({
      top: 0, bottom: 500, left: 0, right: 400, width: 400, height: 500, x: 0, y: 0, toJSON: () => ({}),
    });
    vi.spyOn(rowEl, 'getBoundingClientRect').mockReturnValue({
      top: 24, bottom: 80, left: 0, right: 400, width: 400, height: 56, x: 0, y: 24, toJSON: () => ({}),
    });

    const onReloadLatest = vi.fn().mockResolvedValue(true);
    const { result } = renderHook(() =>
      useChatFind({
        sessionId: 'ses_a',
        messages: [m1, m2],
        storedMessages: [m1, m2],
        olderCursor: 'm_old',
        showHarnessMessages: true,
        showPageActive: false,
        historicalWindow: false,
        followingTailRef: { current: false },
        transcriptScrollRef: { current: scrollEl },
        onLoadAroundWindow: vi.fn(),
        onReloadLatest,
      }),
    );

    act(() => result.current.openFind());
    act(() => result.current.setQuery('release'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });
    act(() => result.current.step(-1));
    await act(async () => {
      await Promise.resolve();
    });

    act(() => result.current.closeFind());
    await act(async () => {
      await vi.runAllTimersAsync();
    });

    expect(onReloadLatest).toHaveBeenCalledTimes(1);
    const callArg = onReloadLatest.mock.calls[0][0];
    expect(callArg.preserveWindow).toEqual({
      messages: [m1, m2],
      nextBeforeId: 'm_old',
      anchorMessageId: 'm1',
    });
    expect(callArg.isCancelled()).toBe(false);
    // Sending after close retires the in-flight close-time reload immediately via isCancelled().
    act(() => result.current.clearSavedReadingPosition());
    expect(callArg.isCancelled()).toBe(true);
  });

  it('loadRestoredLatestWindow falls back to camelCase aroundId and next_after_id when >50 new messages arrive', async () => {
    const saved = [makeMsg('m1', 'old 1'), makeMsg('m2', 'saved anchor')];
    const freshTail = [makeMsg('m100', 'latest 100')];
    const aroundSlice = [makeMsg('m1', 'old 1'), makeMsg('m2', 'saved anchor'), makeMsg('m3', 'old 3')];

    const listSessionMessages = vi
      .fn()
      .mockResolvedValueOnce({ messages: freshTail, next_before_id: 'm99', next_after_id: null })
      .mockResolvedValueOnce({ messages: aroundSlice, next_before_id: 'm0', next_after_id: 'm4' });

    const restored = await loadRestoredLatestWindow(
      { listSessionMessages },
      'ses_a',
      { messages: saved, nextBeforeId: 'm0', anchorMessageId: 'm2' },
      300,
    );

    expect(listSessionMessages).toHaveBeenNthCalledWith(1, 'ses_a', { limit: 50, tail: true, cache: false });
    expect(listSessionMessages).toHaveBeenNthCalledWith(2, 'ses_a', {
      aroundId: 'm2',
      limit: 50,
      cache: false,
    });
    expect(restored).toEqual({
      messages: aroundSlice,
      nextBeforeId: 'm0',
      historicalWindow: true,
    });

    // If aroundId fails (e.g. deleted anchor), gracefully fall back to the fresh live tail.
    const listWithError = vi
      .fn()
      .mockResolvedValueOnce({ messages: freshTail, next_before_id: 'm99', next_after_id: null })
      .mockRejectedValueOnce(new Error('not found'));
    const fallback = await loadRestoredLatestWindow(
      { listSessionMessages: listWithError },
      'ses_a',
      { messages: saved, nextBeforeId: 'm0', anchorMessageId: 'm2' },
      300,
    );
    expect(fallback).toEqual({
      messages: freshTail,
      nextBeforeId: 'm99',
      historicalWindow: false,
    });
  });

  it('loadRestoredLatestWindow preserves paginated anchors, handles cap/detachment, and falls back to camelCase aroundId', async () => {
    const saved = Array.from({ length: 8 }, (_, i) => makeMsg(`m${i + 1}`, `old ${i + 1}`));
    const freshTail = [
      makeMsg('m6', 'updated 6'),
      makeMsg('m7', 'old 7'),
      makeMsg('m8', 'old 8'),
      makeMsg('m9', 'new reply 9'),
    ];

    // 1. Overlapping paginated latest window keeps older prefix + fresh tail + olderCursor.
    const merged = await loadRestoredLatestWindow(
      {
        listSessionMessages: vi.fn().mockResolvedValueOnce({
          messages: freshTail,
          next_before_id: 'm6',
          next_after_id: null,
        }),
      },
      'ses_a',
      { messages: saved, nextBeforeId: 'm0', anchorMessageId: 'm2' },
      300,
    );
    expect(merged).toEqual({
      messages: [...saved.slice(0, 5), ...freshTail],
      nextBeforeId: 'm0',
      historicalWindow: false,
    });

    // 2. Over retention cap while anchor stays in newest slice -> trims oldest, updates nextBeforeId.
    const trimmed = await loadRestoredLatestWindow(
      {
        listSessionMessages: vi.fn().mockResolvedValueOnce({
          messages: freshTail,
          next_before_id: 'm6',
          next_after_id: null,
        }),
      },
      'ses_a',
      { messages: saved, nextBeforeId: 'm0', anchorMessageId: 'm6' },
      6,
    );
    expect(trimmed?.messages.map((m) => m.id)).toEqual(['m4', 'm5', 'm6', 'm7', 'm8', 'm9']);
    expect(trimmed?.nextBeforeId).toBe('m4');
    expect(trimmed?.historicalWindow).toBe(false);

    // 3. Over retention cap and tail trim would drop anchor -> detaches as historical window keeping anchor.
    const detached = await loadRestoredLatestWindow(
      {
        listSessionMessages: vi.fn().mockResolvedValueOnce({
          messages: freshTail,
          next_before_id: 'm6',
          next_after_id: null,
        }),
      },
      'ses_a',
      { messages: saved, nextBeforeId: 'm0', anchorMessageId: 'm2' },
      6,
    );
    expect(detached?.messages.map((m) => m.id)).toEqual(['m1', 'm2', 'm3', 'm4', 'm5', 'm6']);
    expect(detached?.nextBeforeId).toBe('m0');
    expect(detached?.historicalWindow).toBe(true);
  });

  it('retains live matching replies in the session index when jumping away to an older window', async () => {
    const m1 = makeMsg('m1', 'release one');
    const m2Live = makeMsg('m2_live', 'fresh streaming release');
    const olderMsg = makeMsg('m_old', 'older release');

    mocks.api.findSessionMessages.mockResolvedValue({
      matches: [
        { message_id: 'm_old', count: 1 },
        { message_id: 'm1', count: 1 },
      ],
      total: 2,
    });
    mocks.api.listSessionMessages.mockResolvedValueOnce({
      messages: [olderMsg],
      next_before_id: null,
      next_after_id: 'm1',
    });

    const onLoadAroundWindow = vi.fn();
    const { result, rerender } = renderHook(
      ({ messages }) =>
        useChatFind({
          sessionId: 'ses_a',
          messages,
          storedMessages: messages,
          olderCursor: 'm_old',
          showHarnessMessages: true,
          showPageActive: false,
          historicalWindow: false,
          followingTailRef: { current: true },
          transcriptScrollRef: { current: null },
          onLoadAroundWindow,
          onReloadLatest: vi.fn().mockResolvedValue(true),
        }),
      { initialProps: { messages: [m1] } },
    );

    act(() => result.current.openFind());
    act(() => result.current.setQuery('release'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });
    expect(result.current.totalMatches).toBe(2);

    // Live matching reply arrives after server search settled.
    rerender({ messages: [m1, m2Live] });
    expect(result.current.totalMatches).toBe(3);

    // Jump to unloaded older match m_old (which replaces the loaded window with [olderMsg]).
    act(() => result.current.step(-1));
    await act(async () => {
      await Promise.resolve();
    });
    rerender({ messages: [olderMsg] });

    // Live reply m2_live MUST remain in the session-wide match list even though it left the window!
    expect(result.current.totalMatches).toBe(3);
    act(() => result.current.step(1));
    expect(result.current.activeMatch?.messageId).toBe('m1');
    act(() => result.current.step(1));
    expect(result.current.activeMatch?.messageId).toBe('m2_live');
  });

  it('surfaces searchError on server failure without losing the typed query and recovers on retryFind', async () => {
    const m1 = makeMsg('m1', 'hello world');
    mocks.api.findSessionMessages
      .mockRejectedValueOnce(new ApiError('bad request', 400, 'bad_request'))
      .mockResolvedValueOnce({
        matches: [{ message_id: 'm_old', count: 1 }],
        total: 1,
      });

    const { result } = renderHook(() =>
      useChatFind({
        sessionId: 'ses_a',
        messages: [m1],
        storedMessages: [m1],
        olderCursor: 'm_old',
        showHarnessMessages: true,
        showPageActive: false,
        historicalWindow: false,
        followingTailRef: { current: true },
        transcriptScrollRef: { current: null },
        onLoadAroundWindow: vi.fn(),
        onReloadLatest: vi.fn().mockResolvedValue(true),
      }),
    );

    act(() => result.current.openFind());
    act(() => result.current.setQuery('missing-here'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });

    expect(result.current.searchError).toBe(true);
    expect(result.current.query).toBe('missing-here');
    expect(result.current.totalMatches).toBe(0);

    act(() => result.current.retryFind());
    expect(result.current.searchError).toBe(false);
    expect(result.current.searching).toBe(true);
    expect(result.current.query).toBe('missing-here');

    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });
    expect(result.current.searchError).toBe(false);
    expect(result.current.totalMatches).toBe(1);
    expect(result.current.activeMatch?.messageId).toBe('m_old');
  });

  it('clears matches on 401 or 403 refusal instead of keeping stale hits', async () => {
    const m1 = makeMsg('m1', 'secret token');
    mocks.api.findSessionMessages.mockRejectedValueOnce(new ApiError('forbidden', 403, 'forbidden'));

    const { result } = renderHook(() =>
      useChatFind({
        sessionId: 'ses_a',
        messages: [m1],
        storedMessages: [m1],
        olderCursor: null,
        showHarnessMessages: true,
        showPageActive: false,
        historicalWindow: false,
        followingTailRef: { current: true },
        transcriptScrollRef: { current: null },
        onLoadAroundWindow: vi.fn(),
        onReloadLatest: vi.fn().mockResolvedValue(true),
      }),
    );

    act(() => result.current.openFind());
    act(() => result.current.setQuery('secret'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });

    expect(result.current.searchError).toBe(true);
    expect(result.current.totalMatches).toBe(0);
    expect(result.current.matchedMessageIds.size).toBe(0);
  });
});
