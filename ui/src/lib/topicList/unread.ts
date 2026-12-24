import { keyOf, placeOf, type TopicState } from './state';
import type { TopicPlace, TopicUnread } from './types';

// THE UNREAD RULE: an unread message is counted once, at the nearest place the
// reader can see. A closed Project carries the total of its topics; an open one
// carries none and its topics carry theirs, and the line to all of them carries
// what is not among the rows shown; the folded section carries everything. All of
// it is counted here, from one map: the Inbox's own, so the numbers add up to the
// Inbox's for the chats of this list.

/** ``counts``: unread messages by chat, or null while the page does not know them. */
export function countTopicUnread(
  state: TopicState,
  counts: Readonly<Record<string, number>> | null,
): TopicUnread {
  if (!counts) return fromAnswer(state);
  const places: Record<string, number> = {};
  const counted = new Map<string, number>();
  let all = 0;
  for (const [id, count] of Object.entries(counts)) {
    if (!(count > 0)) continue;
    // Not a chat of this list (a partner's main chat), or its place has not been
    // told yet: no number here rather than one at a wrong Project.
    const place = placeOf(state, id);
    if (place === undefined) continue;
    places[keyOf(place)] = (places[keyOf(place)] ?? 0) + count;
    counted.set(id, count);
    all += count;
  }
  return numbers((id) => counted.get(id) ?? 0, state, places, all);
}

/** Before the page has its own map: what the list's answer counted. */
function fromAnswer(state: TopicState): TopicUnread {
  const rows = new Map(Object.values(state.groups).flatMap((group) => (group.sessions ?? []).map((row) => [row.id, row.unread ?? 0] as const)));
  return numbers((id) => rows.get(id) ?? 0, state, state.readUnread, Object.values(state.readUnread).reduce((sum, count) => sum + count, 0));
}

function numbers(of: (id: string) => number, state: TopicState, places: Record<string, number>, all: number): TopicUnread {
  const total = (place: TopicPlace) => places[keyOf(place)] ?? 0;
  return {
    of,
    total,
    // A row can be drawn a moment longer where its chat no longer stands (the list holds
    // still under a finger). It is counted at its new place, so it takes nothing off here.
    beyond: (place, shownIds) => Math.max(0, total(place) - [...new Set(shownIds)]
      .filter((id) => placeOf(state, id) === place)
      .reduce((sum, id) => sum + of(id), 0)),
    all: () => all,
  };
}
