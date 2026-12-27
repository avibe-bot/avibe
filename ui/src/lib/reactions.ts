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

/** His own on the message or on some words, not yet with the instance. `null`: taken back. `gone`: which of his other
 *  passages give way to it. */
export type Tapped = { words: Passage | null; emoji: string | null; gone?: readonly string[] };

/** What stands there with his own as he tapped it: gone, or the last. */
export function withTapped<Of extends Row>(row: Of, { words, emoji, gone = [] }: Tapped): Of {
  const his: MessageReaction[] = emoji ? [{ emoji, by: 'user', mine: true }] : [];
  return words
    ? { ...row, marks: [...(row.marks ?? []).filter((each) => !isOn(words)(each) && !(each.mine && gone.includes(keyOf(each)))), ...his.map((each) => ({ ...each, ...words }))] }
    : { ...row, reactions: [...(row.reactions ?? []).filter((each) => !each.mine), ...his] };
}

/** What a tap on `emoji` does to his own: the same once more takes it back. */
export const afterMyTap = (message: Row, emoji: string, words: Passage | null = null): string | null => (
  myReaction(message, words) === emoji ? null : emoji
);

/** His taps on the way to the instance. An emoji stands there with the tap; for each message one request is under way at
 *  a time, and of what he taps meanwhile on the same thing, the message or some words, only the last goes out: so the
 *  last tap is also the last one saved. The row itself holds only what the instance told; what he tapped lies over it,
 *  each until its own answer is in, and whatever else comes in between is seen beside it. */
export class ReactionTaps {
  private readonly open = new Map<string, { taps: number; last: Map<string, Tapped & { tap: number }>; line: Promise<void> }>();

  /** `message` as he sees it. `gone`: which of his passages give way. `show`: what lies over the row now. */
  put(message: Pick<WorkbenchMessage, 'id'> & Row, emoji: string, words: Passage | null, { gone, send, show, saved, failed }: {
    gone?: readonly string[];
    send: (mine: string | null) => Promise<Stands>;
    show: (tapped: readonly Tapped[]) => void;
    saved: (stands: Stands) => void;
    failed: (error: unknown) => void;
  }): void {
    const mine = afterMyTap(message, emoji, words);
    const one = this.open.get(message.id) ?? { taps: 0, last: new Map<string, Tapped & { tap: number }>(), line: Promise.resolve() };
    this.open.set(message.id, one);
    const tap = one.taps += 1;
    const on = words ? keyOf(words) : '';
    one.last.delete(on);
    one.last.set(on, { tap, words, emoji: mine, gone: mine ? gone : [] });
    show([...one.last.values()]);
    one.line = one.line.then(async () => {
      if (one.last.get(on)?.tap !== tap) return;
      const [stands, error] = await send(mine).then((answer) => [answer, null], (reason: unknown) => [null, reason ?? new Error('reaction_not_saved')]);
      if (stands) saved(stands);
      if (one.last.get(on)?.tap !== tap) return;
      one.last.delete(on);
      if (!one.last.size) this.open.delete(message.id);
      show([...one.last.values()]);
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
