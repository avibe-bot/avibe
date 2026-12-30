// In which chats the eyes stand now, for the rows of the lists. It is the fact of the open chat (`useSeenSign`): the last
// message of his that the instance has, until it is answered, given an emoji, or its Turn is over. The instance tells it
// whole with every read of the Inbox, the events an open chat gets keep it so in between, and an open chat says its own.
import { useSyncExternalStore } from 'react';

import type { WorkbenchMessage } from '../context/ApiContext';
import { isTranscriptMessage } from './chatMessageTypes';
import { chatRowKind } from './chatRowKind';
import { getLocalSnapshotEpoch, registerLocalSnapshotClearHook } from './localSnapshots';
import { inPlaceOf } from './messageRevision';
import { timestampOrderTimeMs } from './transcriptOrder';

/** Chat -> since when the eyes stand. */
const standing = new Map<string, string>();
/** Those of them whose message has not been taken in yet: no words of the partner are an answer to it. */
const waiting = new Set<string>();
/** How long they stand in a row for a message that waits where nobody is at work. In the chat itself they stay. */
const ROW_MS = 60 * 60 * 1000;
/** Chat -> the last message an event showed the eyes on, by the later of its copies, as in the transcript. */
const pointed = new Map<string, WorkbenchMessage>();
/** Chat -> through when nothing stands any more: an answer, or the end of a Turn. An older copy does not bring it back. */
const closed = new Map<string, number>();
/** Chat -> when an event last spoke of it, by this device's clock. A read that was asked for before that is older. */
const heard = new Map<string, number>();
/** When the newest read that was taken had been asked for, and the answers that were: a shared one is handed out for a while. */
let newest = 0;
let taken = new WeakSet<object>();
const listeners = new Set<() => void>();

const changed = () => listeners.forEach((listener) => listener());
const put = (chat: string, at: string | null, waits = false) => {
  if (at && waits) waiting.add(chat);
  else waiting.delete(chat);
  if ((standing.get(chat) ?? null) === at) return;
  if (at) standing.set(chat, at);
  else standing.delete(chat);
  changed();
};

/** What of a transcript has a face: the words that take the eyes in. What the partner thinks and does on the way has none. */
export const hasFace = (message: WorkbenchMessage) => isTranscriptMessage(message) && ['agent', 'boundary', 'agentNotice'].includes(chatRowKind(message).kind);

export const seenChats = {
  /** The whole map of a read whose request went out at `asked`. */
  read(map: Record<string, string> | undefined, asked: number, epoch = getLocalSnapshotEpoch(), notTakenIn: readonly string[] = []) {
    if (!map || taken.has(map)) return;
    taken.add(map); // Also one that comes too late: handed out again, it would look new.
    if (asked < newest || epoch !== getLocalSnapshotEpoch()) return;
    newest = asked;
    for (const chat of new Set([...standing.keys(), ...Object.keys(map)])) {
      if ((heard.get(chat) ?? 0) >= asked) continue;
      const at = map[chat];
      const waits = notTakenIn.includes(chat);
      put(chat, at && (waits || timestampOrderTimeMs(at) > (closed.get(chat) ?? 0)) ? at : null, waits);
    }
  },
  /** How the chat that is open stands, to the end of it. `working`: a Turn runs. Where none does, nobody is at a message that
   *  was taken in (a crash took the Turn with it), and one that waits is shown for a while. */
  shown(chat: string, at: string | null, waits: boolean, working: boolean) {
    heard.set(chat, Date.now());
    put(chat, at && !working && (!waits || Date.now() - timestampOrderTimeMs(at) > ROW_MS) ? null : at, waits);
  },
  /** A message came, or changed. */
  hear(message: WorkbenchMessage) {
    const chat = message.session_id;
    if (!chat) return;
    if (message.author === 'user') {
      if (!message.seen_at) return;
      heard.set(chat, Date.now());
      if (message.seen_over) closed.set(chat, Math.max(timestampOrderTimeMs(message.seen_at), closed.get(chat) ?? 0));
      const held = pointed.get(chat);
      const row = held?.id === message.id ? inPlaceOf(held, message) : message;
      const at = row.seen_at ?? message.seen_at;
      const time = timestampOrderTimeMs(at);
      // Of two messages the one that went out later has the eyes.
      if ([held?.seen_at, standing.get(chat)].some((had) => had && timestampOrderTimeMs(had) > time)) return;
      pointed.set(chat, row);
      const waits = Boolean(row.seen_waits && !row.seen_over);
      put(chat, (waits || (closed.get(chat) ?? 0) < time) && !row.reactions?.some((each) => each.by === 'agent') ? at : null, waits);
    } else if (hasFace(message)) {
      heard.set(chat, Date.now());
      const time = timestampOrderTimeMs(message.created_at);
      closed.set(chat, Math.max(time, closed.get(chat) ?? 0));
      const at = standing.get(chat);
      if (at && !waiting.has(chat) && time >= timestampOrderTimeMs(at)) put(chat, null);
    }
  },
  clear() {
    newest = 0;
    taken = new WeakSet();
    pointed.clear();
    closed.clear();
    heard.clear();
    waiting.clear();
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
