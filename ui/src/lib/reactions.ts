// Emojis on a message, or on some of its words (ui/design: chat/reactions): one of each person on each, a second tap
// takes it back.
import type { MessageMark, MessageReaction, WorkbenchMessage } from '../context/ApiContext';
import { bare, type Passage } from './letters';

/** What stands on a message, and by which count of the instance. */
export type Stands = Pick<WorkbenchMessage, 'reactions' | 'marks' | 'reactions_count'>;
type Row = Pick<WorkbenchMessage, 'reactions' | 'marks'>;

/** Which words, however spaces are written. */
export const keyOf = ({ text, nth }: Passage) => `${nth}:${bare(text)}`;
const isOn = (words: Passage) => (each: MessageMark) => Boolean(each.mine) && keyOf(each) === keyOf(words);

/** His own on the message, or on these words of it. */
export const myReaction = (message: Row, words: Passage | null = null): string | null => (
  (words ? message.marks?.find(isOn(words)) : message.reactions?.find((each) => each.mine))?.emoji ?? null
);

/** What stands there once he has tapped `emoji`: his own goes, changes, or comes last. */
export function afterMyTap(message: Row, emoji: string, words: Passage | null = null): { mine: string | null; stands: Row } {
  const mine = myReaction(message, words) === emoji ? null : emoji;
  const his: MessageReaction[] = mine ? [{ emoji: mine, by: 'user', mine: true }] : [];
  const { reactions = [], marks = [] } = message;
  return {
    mine,
    stands: words
      ? { reactions, marks: [...marks.filter((each) => !isOn(words)(each)), ...his.map((each) => ({ ...each, ...words }))] }
      : { reactions: [...reactions.filter((each) => !each.mine), ...his], marks },
  };
}

/** His taps on the way to the instance. An emoji stands there with the tap; for each message one request is under way at
 *  a time, and of what he taps meanwhile on the same thing, the message or some words, only the last goes out: so the
 *  last tap is also the last one saved. The row itself holds only what the instance told: what he tapped lies over it
 *  until every answer is in. */
export class ReactionTaps {
  private readonly open = new Map<string, { taps: number; last: Map<string, number>; line: Promise<void> }>();

  /** `message` as he sees it. `show(null)`: what lay over the row goes. */
  put(message: Pick<WorkbenchMessage, 'id'> & Row, emoji: string, words: Passage | null, { send, show, saved, failed }: {
    send: (mine: string | null) => Promise<Stands>;
    show: (stands: Row | null) => void;
    saved: (stands: Stands) => void;
    failed: (error: unknown) => void;
  }): void {
    const { mine, stands: seen } = afterMyTap(message, emoji, words);
    const one = this.open.get(message.id) ?? { taps: 0, last: new Map<string, number>(), line: Promise.resolve() };
    this.open.set(message.id, one);
    const tap = one.taps += 1;
    const on = words ? keyOf(words) : '';
    one.last.set(on, tap);
    show(seen);
    one.line = one.line.then(async () => {
      if (one.last.get(on) !== tap) return;
      const [stands, error] = await send(mine).then((answer) => [answer, null], (reason: unknown) => [null, reason ?? new Error('reaction_not_saved')]);
      if (stands) saved(stands);
      if (one.last.get(on) !== tap) return;
      one.last.delete(on);
      if (!one.last.size) {
        this.open.delete(message.id);
        show(null);
      }
      if (error) failed(error);
    });
  }
}

export type ReactionCount = { emoji: string; count: number; mine: boolean };

/** Each emoji once, in the order they came. */
export function counted(reactions: readonly MessageReaction[] | undefined): ReactionCount[] {
  const items = new Map<string, ReactionCount>();
  for (const { emoji, mine = false } of reactions ?? []) {
    const had = items.get(emoji);
    items.set(emoji, { emoji, count: (had?.count ?? 0) + 1, mine: mine || (had?.mine ?? false) });
  }
  return [...items.values()];
}
