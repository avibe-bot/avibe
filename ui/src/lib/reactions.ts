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

type Reactions = WorkbenchMessage['reactions'];
type Open = { tap: number; shown: Reactions; stood: Reactions; line: Promise<void> };

/** His taps on the way to the instance. An emoji stands there with the tap; for each message one request is under way at
 *  a time, and of what he taps meanwhile only the last goes out, so the last tap is also the last one saved. */
export class ReactionTaps {
  private readonly open = new Map<string, Open>();

  /** A row that comes in while a tap is under way tells of the time before it: he goes on seeing what he tapped. */
  incoming<T extends { id: string; reactions?: Reactions }>(row: T): T {
    const one = this.open.get(row.id);
    if (!one) return row;
    one.stood = row.reactions;
    return { ...row, reactions: one.shown };
  }

  /** `show` draws what stands there from now on; after a failure that is what the instance told last. */
  put(message: Pick<WorkbenchMessage, 'id' | 'reactions'>, emoji: string, { send, show, failed }: {
    send: (mine: string | null) => Promise<Reactions>; show: (reactions: Reactions) => void; failed: (error: unknown) => void;
  }): void {
    const { mine, reactions } = afterMyTap(message, emoji);
    const one = this.open.get(message.id) ?? { tap: 0, shown: reactions, stood: message.reactions, line: Promise.resolve() };
    this.open.set(message.id, one);
    const tap = one.tap += 1;
    one.shown = reactions;
    show(reactions);
    const last = () => one.tap === tap;
    one.line = one.line.then(async () => {
      if (!last()) return;
      let error: unknown = null;
      try {
        one.stood = await send(mine);
      } catch (reason) {
        error = reason ?? new Error('reaction_not_saved');
      }
      if (!last()) return;
      this.open.delete(message.id);
      show(one.stood);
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
