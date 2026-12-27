// In which chats the eyes stand now, for the rows of the lists. It is the fact of the open chat (`useSeenSign`): the last
// message that was read, until it is answered, given an emoji, or its Turn is over. The instance tells it whole with
// every read of the Inbox, and the events an open chat gets keep it so in between.
import { useSyncExternalStore } from 'react';

import type { WorkbenchMessage } from '../context/ApiContext';
import { chatRowKind } from './chatRowKind';
import { getLocalSnapshotEpoch, registerLocalSnapshotClearHook } from './localSnapshots';
import { timestampOrderTimeMs } from './transcriptOrder';

/** Chat -> when the message with the eyes went out. */
const standing = new Map<string, string>();
/** Chat -> through when nothing stands any more: an answer, or the end of a Turn. An older copy does not bring it back. */
const closed = new Map<string, number>();
/** Chat -> when an event last spoke of it, by this device's clock. A read that was asked for before that is older. */
const heard = new Map<string, number>();
/** When the newest read that was taken had been asked for, and the answers that were: a shared one is handed out for a while. */
let newest = 0;
let taken = new WeakSet<object>();
const listeners = new Set<() => void>();

const changed = () => listeners.forEach((listener) => listener());
const put = (chat: string, at: string | null) => {
  if ((standing.get(chat) ?? null) === at) return;
  if (at) standing.set(chat, at);
  else standing.delete(chat);
  changed();
};

/** What of a transcript has a face: the words that take the eyes in. */
export const hasFace = (message: WorkbenchMessage) => ['agent', 'boundary', 'agentNotice'].includes(chatRowKind(message).kind);

export const seenChats = {
  /** The whole map of a read whose request went out at `asked`. */
  read(map: Record<string, string> | undefined, asked: number, epoch = getLocalSnapshotEpoch()) {
    if (!map || taken.has(map) || asked < newest || epoch !== getLocalSnapshotEpoch()) return;
    newest = asked;
    taken.add(map);
    for (const chat of new Set([...standing.keys(), ...Object.keys(map)])) {
      if ((heard.get(chat) ?? 0) >= asked) continue;
      const at = map[chat];
      put(chat, at && timestampOrderTimeMs(at) > (closed.get(chat) ?? 0) ? at : null);
    }
  },
  /** A message came, or changed. */
  hear(message: WorkbenchMessage) {
    const chat = message.session_id;
    if (!chat) return;
    if (message.author === 'user') {
      const at = message.seen_at;
      if (!at) return;
      heard.set(chat, Date.now());
      const time = timestampOrderTimeMs(at);
      if (message.seen_over) closed.set(chat, Math.max(time, closed.get(chat) ?? 0));
      // A copy from before the eyes went on says nothing about where they are.
      if (time < timestampOrderTimeMs(standing.get(chat) ?? at)) return;
      put(chat, (closed.get(chat) ?? 0) < time && !message.reactions?.some((each) => each.by === 'agent') ? at : null);
    } else if (hasFace(message)) {
      heard.set(chat, Date.now());
      const time = timestampOrderTimeMs(message.created_at);
      closed.set(chat, Math.max(time, closed.get(chat) ?? 0));
      const at = standing.get(chat);
      if (at && time >= timestampOrderTimeMs(at)) put(chat, null);
    }
  },
  clear() {
    newest = 0;
    taken = new WeakSet();
    closed.clear();
    heard.clear();
    if (!standing.size) return;
    standing.clear();
    changed();
  },
};
registerLocalSnapshotClearHook(async () => seenChats.clear());

const subscribe = (listener: () => void) => {
  listeners.add(listener);
  return () => void listeners.delete(listener);
};
export const useSeenChat = (chat: string): boolean => useSyncExternalStore(subscribe, () => standing.has(chat));
