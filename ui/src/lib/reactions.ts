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
