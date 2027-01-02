import { useCallback, useEffect, useMemo, useState } from 'react';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { isSameReaderOwner } from '../../lib/homeIdentity';
import {
  getLocalSnapshotPrincipal,
  subscribeLocalSnapshotEpoch,
  subscribeLocalSnapshotPrincipal,
} from '../../lib/localSnapshots';

// A message the reader sent, on screen from the moment they send it until the
// server answers (docs/plans/web-ui-local-cache.md, section 4.2). The rules:
//
//  * A pending send is page-local state beside the transcript and the queue,
//    never a row of either: it is not in ``messages``, so it is never stored in
//    the chat snapshot, never a paging cursor, and no live window or snapshot
//    release touches it.
//  * It is drawn where the message is going, decided before it is drawn so it
//    never visibly moves (owner, 2026-11-12): in the transcript, or, sent while
//    the agent is known to be busy, in the queue strip (the server queues it
//    then). While the page does not yet know whether a turn runs (a chat just
//    opened, its turn state not read yet), it is "undecided": drawn as a neutral
//    sending line by the composer until the server's answer says where it went.
//  * In a Bot's conversation the user's message is P1: a running Turn takes it
//    in (steer). While it is being steered its queue row is drawn in the
//    transcript, where it is going, not in the queue strip.
//  * It carries a client id the POST sends as ``metadata.client_message_id``;
//    the server keeps that metadata on the Delivery it answers with, on its
//    queue row, and on the Message the stream publishes. Once any of them is on
//    screen (a transcript row or a queue row with that id), the pending one
//    stops showing in the same render, wherever it was drawn: never both,
//    never neither.
//  * The transcript and the queue strip key a row by that client id, so the
//    server row takes the pending row's place without remounting it.
//  * The send settles its pending entry at the POST's outcome, whatever it is.
//  * It belongs to the reader who sent it: a different reader or a cleared store
//    drops it, as it drops everything else the page showed for them.
//  * Its words outlive the page only as an unanswered composer send
//    (lib/unacknowledgedSends): a later page gives them back as a draft.

const CLIENT_MESSAGE_ID = 'client_message_id';

/** Where a pending send is drawn until the server's row replaces it. */
export type PendingSendPlace = 'transcript' | 'queue' | 'undecided';

/** Delivery states of a message the server is steering into the running turn. A steer whose
 *  receipt is unknown (`reconciling_steer`) stays out of the transcript, in the sending row above the
 *  composer: drawn in the transcript it would look accepted. */
export const STEERING_STATES: ReadonlySet<string> = new Set(['pending_steer', 'steering']);
const isUserSteering = (row: WorkbenchMessage) => (
  STEERING_STATES.has(String(row.state ?? '')) && (row.source ?? row.author) === 'user'
);

/** `answered`: the instance has it, and the row that takes this one's place is on its way. */
type PendingSend = { message: WorkbenchMessage; principal: string | null; place: PendingSendPlace; answered?: boolean };

const EMPTY_PENDING_SENDS: PendingSend[] = [];
const EMPTY_MESSAGES: WorkbenchMessage[] = [];
const EMPTY_STRING_ARRAY: string[] = [];
const EMPTY_STRING_SET: ReadonlySet<string> = new Set();

/** A fresh client id for one send. */
export const newClientMessageId = (): string => (
  globalThis.crypto?.randomUUID?.()
  ?? `${Date.now()}-${Math.random().toString(36).slice(2, 14)}`
);

/** The metadata a send carries so its server row can be recognised. */
export const clientMessageMetadata = (clientId: string): Record<string, string> => ({
  [CLIENT_MESSAGE_ID]: clientId,
});

const appendShown = (live: WorkbenchMessage[], shown: PendingSend[], place: PendingSendPlace) => {
  const here = shown.filter((entry) => entry.place === place);
  return here.length > 0 ? [...live, ...here.map((entry) => entry.message)] : live;
};

/** The client id a server row carries for the send it came from, if any. */
export const clientMessageIdOf = (message: WorkbenchMessage): string | null => {
  const value = message.metadata?.[CLIENT_MESSAGE_ID];
  return typeof value === 'string' && value ? value : null;
};

/** The ids of the sends a transcript row shows: its own, and each of those a Turn took together as one message. */
const sendIdsOf = (row: WorkbenchMessage): string[] => {
  const merged = row.metadata?.merged_delivery_ids;
  const clientId = clientMessageIdOf(row);
  return [
    row.id,
    ...(clientId ? [clientId] : []),
    // Stored as the partner holds them; a topic's page names them without that mark.
    ...(Array.isArray(merged) ? merged.map((id) => String(id).replace(/^topic:/, '')) : []),
  ];
};

/** The key a transcript or queue row keeps from its pending render to its
 *  server row. */
export const transcriptRowKey = (message: WorkbenchMessage): string => clientMessageIdOf(message) ?? message.id;

export function usePendingSends(
  sessionId: string | undefined,
  liveMessages: WorkbenchMessage[],
  serverQueue: WorkbenchMessage[],
  { steeringInTranscript = false, waiting = EMPTY_MESSAGES }: { steeringInTranscript?: boolean; waiting?: WorkbenchMessage[] } = {},
) {
  const [pending, setPending] = useState<PendingSend[]>([]);

  // A send made before the reader was named belongs to the reader named next;
  // upgrading a bare pre-update principal to homeMark\0principal is the same
  // reader; any other change of reader drops what the last one sent.
  useEffect(() => subscribeLocalSnapshotPrincipal((next) => {
    setPending((current) => {
      if (current.length === 0) return current;
      return current.flatMap((entry) => {
        if (entry.principal === null || isSameReaderOwner(entry.principal, next)) {
          return [{ ...entry, principal: next }];
        }
        return [];
      });
    });
  }), []);
  useEffect(() => subscribeLocalSnapshotEpoch(() => setPending([])), []);

  const add = useCallback((message: WorkbenchMessage, place: PendingSendPlace) => {
    const nextEntry: PendingSend = { message, principal: getLocalSnapshotPrincipal(), place };
    setPending((current) => (
      current.some((entry) => entry.message.id === message.id)
        ? current.map((entry) => (entry.message.id === message.id ? nextEntry : entry))
        : [...current, nextEntry]
    ));
  }, []);
  /** The server has it: drawn in its now-known place until the server's row is here, with the eyes that row has. */
  const answer = useCallback((clientId: string, place: PendingSendPlace, row: Partial<WorkbenchMessage> | null) => {
    const { seen_at, seen_waits, seen_read } = row ?? {};
    setPending((current) => current.map((entry) => (
      entry.message.id === clientId ? { ...entry, place, answered: true, message: { ...entry.message, seen_at, seen_waits, seen_read } } : entry
    )));
  }, []);
  const settle = useCallback((clientId: string) => {
    setPending((current) => (
      current.some((entry) => entry.message.id === clientId)
        ? current.filter((entry) => entry.message.id !== clientId)
        : current
    ));
  }, []);

  // A queued message a turn has taken is in the transcript before the next queue read drops its row:
  // drawn in one place, never both (a slow queue read showed it twice for over a second).
  const liveQueue = useMemo(() => {
    if (serverQueue.length === 0) return serverQueue;
    const inTranscript = new Set<string>();
    for (const row of liveMessages) {
      if (row.type === 'queued') continue;
      for (const id of sendIdsOf(row)) inTranscript.add(id);
    }
    const kept = serverQueue.filter((row) => !inTranscript.has(row.id) && !inTranscript.has(clientMessageIdOf(row) ?? ''));
    return kept.length === serverQueue.length ? serverQueue : kept;
  }, [serverQueue, liveMessages]);
  // A Bot conversation's user rows being steered in are drawn in the transcript, not in the strip. So are messages the
  // server holds until it can hand them over: all of them where they were sent, which is where they stay once the partner
  // has them, and once, not where the Message they become is already shown.
  const { messages, queue, heldIds } = useMemo(() => {
    const steering = steeringInTranscript ? liveQueue.filter(isUserSteering) : EMPTY_MESSAGES;
    const left = steering.length > 0 ? liveQueue.filter((row) => !isUserSteering(row)) : liveQueue;
    if (waiting.length === 0 && steering.length === 0) return { messages: liveMessages, queue: left, heldIds: EMPTY_STRING_ARRAY };
    const shownIds = new Set<string>();
    for (const row of liveMessages) {
      for (const id of sendIdsOf(row)) shownIds.add(id);
    }
    const held = [...waiting, ...steering].filter((row) => !shownIds.has(row.id) && !shownIds.has(clientMessageIdOf(row) ?? ''));
    const placed = [...liveMessages];
    for (const row of held) {
      const at = Date.parse(row.created_at);
      let index = placed.length;
      while (index > 0 && Date.parse(placed[index - 1]!.created_at) > at) index -= 1;
      placed.splice(index, 0, { ...row, type: 'user', author: 'user', delivery_pending: true } as WorkbenchMessage);
    }
    return { messages: held.length > 0 ? placed : liveMessages, queue: left, heldIds: held.map((row) => row.id) };
  }, [steeringInTranscript, liveMessages, liveQueue, waiting]);
  const shown = useMemo(() => {
    if (pending.length === 0) return EMPTY_PENDING_SENDS;
    const confirmed = new Set<string>();
    for (const row of messages) {
      const clientId = clientMessageIdOf(row);
      if (clientId) confirmed.add(clientId);
    }
    for (const row of queue) {
      const clientId = clientMessageIdOf(row);
      if (clientId) confirmed.add(clientId);
    }
    const next = pending.filter(
      (entry) => entry.message.session_id === sessionId && !confirmed.has(entry.message.id),
    );
    return next.length === 0 ? EMPTY_PENDING_SENDS : next;
  }, [pending, sessionId, messages, queue]);
  const rows = useMemo(() => appendShown(messages, shown, 'transcript'), [messages, shown]);
  // The strip draws `stripRows`; its controls (the head, whether it is fenced, Send now) read the
  // whole queue, steering rows included, which is what the server holds.
  const queueRows = useMemo(() => appendShown(liveQueue, shown, 'queue'), [liveQueue, shown]);
  const stripRows = useMemo(() => appendShown(queue, shown, 'queue'), [queue, shown]);
  const undecidedRows = useMemo(() => {
    if (shown.length === 0) return EMPTY_MESSAGES;
    const next = shown.filter((entry) => entry.place === 'undecided').map((entry) => entry.message);
    return next.length === 0 ? EMPTY_MESSAGES : next;
  }, [shown]);
  const pendingIds = useMemo(() => (
    shown.length === 0 && heldIds.length === 0 ? EMPTY_STRING_SET : new Set([...shown.map((entry) => entry.message.id), ...heldIds])
  ), [heldIds, shown]);
  const sendingIds = useMemo(() => {
    const sending = shown.filter((entry) => !entry.answered);
    return sending.length === 0 ? EMPTY_STRING_SET : new Set(sending.map((entry) => entry.message.id));
  }, [shown]);

  const sendingSpoken = useMemo(() => shown.some((entry) => !entry.answered && entry.message.metadata?.input === 'voice'), [shown]);

  return {
    /** The transcript as rendered: the live rows, then the sends still pending there. */
    rows,
    /** The queue as the server holds it, then the sends pending there: the strip's controls read it. */
    queueRows,
    /** The queue strip's rows as drawn: `queueRows` without the steers drawn in the transcript. */
    stripRows,
    /** Sends whose place the server has not answered yet, drawn as a neutral sending line. */
    undecidedRows,
    /** The rendered rows that are no Message yet: pending sends, in either place, and what the server holds for the partner. */
    pendingIds,
    /** Those of them the server has not answered yet: they alone are drawn as sending. */
    sendingIds,
    /** A spoken message of this chat is among them. */
    sendingSpoken,
    add,
    answer,
    settle,
  };
}
