// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest';
import { renderHook } from '@testing-library/react';

import { createSessionsApi } from './apiClient/domains/sessionsApi';
import { atHand, useAtHand } from './atHand';
import { clearLocalSnapshots } from './localSnapshots';
import { AT_HAND } from './reactionEmojis';

describe('the five at hand', () => {
  afterEach(() => atHand.clear());
  const opened = () => renderHook(() => useAtHand()).result.current;

  it('are the usual ones until the instance has said which he uses', () => {
    expect(opened()).toEqual(AT_HAND);
    atHand.take(undefined, 1); // An instance before this one.
    expect(opened()).toEqual(AT_HAND);
    atHand.take(['🔥', '👏', '👍', '❤️', '😂'], 2);
    expect(opened()).toEqual(['🔥', '👏', '👍', '❤️', '😂']);
  });

  it('keep their order while a menu is open, and show the new one in the next', () => {
    const open = renderHook(() => useAtHand());
    atHand.take(['🔥', '👍', '❤️', '😂', '🎉'], 1);
    open.rerender();
    expect(open.result.current).toEqual(AT_HAND);
    expect(opened()[0]).toBe('🔥');
  });

  it('are five that can be drawn, whatever comes', () => {
    atHand.take(['🧭', '🔥', '🔥', 7], 1);
    expect(opened()).toEqual(['🔥', '👍', '❤️', '😂', '🎉']);
  });

  it('come with the answer to a tap, but not to whoever has signed in since', async () => {
    let answer = (_: unknown) => {};
    const requestJson = () => new Promise((resolve) => { answer = (at_hand) => resolve({ payloadJson: { reactions: [], marks: [], at_hand } }); });
    const { api } = createSessionsApi({ transport: { requestJson }, emitLocalSessionActivity: () => {} } as unknown as Parameters<typeof createSessionsApi>[0]);
    const tap = async (meanwhile?: () => Promise<void>) => {
      const done = api.reactToMessage('chat', 'one', '🔥');
      await meanwhile?.();
      answer(['🔥', '👍', '❤️', '😂', '🎉']);
      await done;
    };
    await tap(clearLocalSnapshots);
    expect(opened()).toEqual(AT_HAND);
    await tap();
    expect(opened()[0]).toBe('🔥');
  });

  it('take nothing from a read that went out before the last word on it', () => {
    atHand.take(['🔥', '👍', '❤️', '😂', '🎉'], 5);
    atHand.take([...AT_HAND], 4);
    expect(opened()[0]).toBe('🔥');
  });
});
