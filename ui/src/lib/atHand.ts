// The five emojis in his menu: the ones he uses, as the instance counts them for the person on every device. They come
// with each read of the Inbox and with the answer to a tap.
import { useState } from 'react';

import { getLocalSnapshotEpoch, registerLocalSnapshotClearHook } from './localSnapshots';
import { AT_HAND, REACTION_EMOJIS } from './reactionEmojis';

let row: readonly string[] = AT_HAND;
/** By this device's clock: from when on the row counts. A read that went out before it is older. */
let since = 0;
/** A read of the Inbox is kept for a moment and handed out again: it counts once, from when it went out. */
let taken = new WeakSet<object>();

export const atHand = {
  now: () => row,
  /** What a request that went out at `asked` says. An instance before this one says nothing. */
  take(told: unknown, asked: number, epoch = getLocalSnapshotEpoch()) {
    if (!Array.isArray(told) || taken.has(told)) return;
    taken.add(told); // Also one that comes too late: handed out again, it would look new.
    if (asked < since || epoch !== getLocalSnapshotEpoch()) return;
    const drawn = told.filter((each): each is string => REACTION_EMOJIS.has(each));
    row = [...new Set([...drawn, ...AT_HAND])].slice(0, AT_HAND.length);
    since = asked;
  },
  clear() {
    row = AT_HAND;
    since = 0;
    taken = new WeakSet();
  },
};
registerLocalSnapshotClearHook(async () => atHand.clear());

/** For a menu that opens: the order stays as it is for as long as it is open. */
export const useAtHand = (): readonly string[] => useState(atHand.now)[0];
