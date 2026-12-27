// Emojis on a message (ui/design: chat/reactions): one of each person, a second tap takes it back.
import type { MessageReaction, WorkbenchMessage } from '../context/ApiContext';

export const myReaction = (message: Pick<WorkbenchMessage, 'reactions'>): string | null => (
  message.reactions?.find((each) => each.mine)?.emoji ?? null
);

/** What stands there once he has tapped `emoji`: his own goes, changes, or comes last. */
export function afterMyTap(message: Pick<WorkbenchMessage, 'reactions'>, emoji: string): { mine: string | null; reactions: MessageReaction[] } {
  const mine = myReaction(message) === emoji ? null : emoji;
  const others = (message.reactions ?? []).filter((each) => !each.mine);
  return { mine, reactions: mine ? [...others, { emoji: mine, by: 'user', mine: true }] : others };
}

/** What stands on a message, and by which count of the instance. */
export type Stands = Pick<WorkbenchMessage, 'reactions' | 'reactions_count'>;

/** His taps on the way to the instance. An emoji stands there with the tap; for each message one request is under way at
 *  a time, and of what he taps meanwhile only the last goes out, so the last tap is also the last one saved. The row
 *  itself holds only what the instance told: what he tapped lies over it until the answer is in. */
export class ReactionTaps {
  private readonly open = new Map<string, { tap: number; line: Promise<void> }>();

  /** `message` as he sees it. `show(null)`: what lay over the row goes. */
  put(message: Pick<WorkbenchMessage, 'id' | 'reactions'>, emoji: string, { send, show, saved, failed }: {
    send: (mine: string | null) => Promise<Stands>;
    show: (reactions: MessageReaction[] | null) => void;
    saved: (stands: Stands) => void;
    failed: (error: unknown) => void;
  }): void {
    const { mine, reactions } = afterMyTap(message, emoji);
    const one = this.open.get(message.id) ?? { tap: 0, line: Promise.resolve() };
    this.open.set(message.id, one);
    const tap = one.tap += 1;
    show(reactions);
    one.line = one.line.then(async () => {
      if (one.tap !== tap) return;
      const [stands, error] = await send(mine).then((answer) => [answer, null], (reason: unknown) => [null, reason ?? new Error('reaction_not_saved')]);
      if (stands) saved(stands);
      if (one.tap !== tap) return;
      this.open.delete(message.id);
      show(null);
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
