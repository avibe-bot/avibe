import {
  getConfirmedHomeIdentity,
  isRemoteHostContext,
  LOCAL_HOME_MARK,
  parseOwnerKey,
  unmarkedWorkDisposition,
  type HomeIdentity,
} from './homeIdentity';
import {
  getLocalSnapshotPrincipal,
  registerLocalSnapshotClearHook,
  subscribeLocalSnapshotForget,
  subscribeLocalSnapshotPrincipal,
} from './localSnapshots';
import { getSafeLocalStorage } from './safeStorage';
import type { MessageQuote } from '../context/ApiContext';
import type { QuotedPassage } from './passages';
import type { SessionDraftAttachment } from './sessionDraftAttachmentsCache';

// A message the reader sent from a chat's composer, kept on the device until the
// instance answers the send. The composer empties at Send, so without this a page
// torn down before the answer (an iPhone App switched away, a reload, the App
// leaving the instance) loses a message the instance may never have received.
//
//  * The send writes it, in the same task that empties the composer, and the
//    send's settlement deletes it, whatever the answer: an accepted or queued
//    message is the instance's, and a refused one goes back to the composer by the
//    failed-send path, which needs no record. Unless the reader has begun another
//    message there, or has left the chat and is in it again, where that composer is
//    gone: then the record stays (``releaseSend``) and the open page gives it back.
//  * Else only a page that never saw the answer leaves one. The next page to open that
//    chat compares it with what the instance holds: a row carrying its client id
//    (``metadata.client_message_id``) in the transcript or the queue means the
//    instance received it, so the record goes; otherwise its text and attachments
//    go back to the composer as a draft. It is never sent again by itself: the
//    instance does not deduplicate by client id, and a message twice is worse than
//    a draft the reader sends again.
//  * Remote sends are bound to BOTH homeMark and principal under ``v2`` (still
//    starting with ``avibe.unacknowledged-send.v`` so Desktop WebView carry-over
//    preserves them). Unmarked legacy ``v1`` records follow ``unmarkedWorkDisposition()``
//    and are never stamped or deleted across homes. At 127.0.0.1 nothing changes.

export const UNACKNOWLEDGED_SEND_PREFIX = 'avibe.unacknowledged-send.v1.';
export const UNACKNOWLEDGED_SEND_MARKED_PREFIX = 'avibe.unacknowledged-send.v2.';

export type UnacknowledgedSend = {
  version: 1 | 2;
  sessionId: string;
  clientId: string;
  principal: string;
  /** Fixed-label home digest for remote marked sends; absent on legacy v1 / loopback records. */
  homeMark?: string;
  text: string;
  attachments: SessionDraftAttachment[];
  quote?: MessageQuote;
  passages?: QuotedPassage[];
  sentAt: number;
  /** True when explicitly persisted during a reader-switched send refusal so
   *  ordinary reader publication does not delete the originating reader's record. */
  preservedRefusal?: boolean;
};

type SendStorage = Pick<Storage, 'getItem' | 'setItem' | 'removeItem' | 'key' | 'length'>;

const inFlight = new Map<string, () => Promise<unknown>>();
const LOCK_PREFIX = 'avibe.unacknowledged-send:';

type Locks = Pick<LockManager, 'request' | 'query'>;
function locks(): Locks | undefined {
  try {
    return typeof navigator !== 'undefined' ? navigator.locks : undefined;
  } catch {
    return undefined;
  }
}

function activeRemoteScope(): HomeIdentity | null {
  const confirmed = getConfirmedHomeIdentity();
  if (confirmed && confirmed.homeMark !== LOCAL_HOME_MARK) return confirmed;
  const display = parseOwnerKey(getLocalSnapshotPrincipal());
  if (display && display.homeMark !== LOCAL_HOME_MARK) return display;
  return null;
}

const scopeSegment = (scope: HomeIdentity) =>
  `${encodeURIComponent(scope.homeMark)}:${encodeURIComponent(scope.principal)}:`;

const sessionPrefix = (sessionId: string, scope: HomeIdentity | null = null) =>
  scope
    ? `${UNACKNOWLEDGED_SEND_MARKED_PREFIX}${scopeSegment(scope)}${encodeURIComponent(sessionId)}:`
    : `${UNACKNOWLEDGED_SEND_PREFIX}${encodeURIComponent(sessionId)}:`;

const keyOf = (sessionId: string, clientId: string, scope: HomeIdentity | null = null) =>
  `${sessionPrefix(sessionId, scope)}${encodeURIComponent(clientId)}`;

function keys(target: SendStorage, prefix: string): string[] {
  const found: string[] = [];
  for (let index = 0; index < target.length; index += 1) {
    const key = target.key(index);
    if (key?.startsWith(prefix)) found.push(key);
  }
  return found;
}

function parse(raw: string | null): UnacknowledgedSend | null {
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as Partial<UnacknowledgedSend>;
    const isV1 = value.version === 1 && value.homeMark === undefined;
    const isV2 = value.version === 2 && typeof value.homeMark === 'string' && value.homeMark.length > 0;
    if (
      (!isV1 && !isV2)
      || typeof value.sessionId !== 'string'
      || typeof value.clientId !== 'string'
      || !value.clientId
      || typeof value.principal !== 'string'
      || !value.principal
      || typeof value.text !== 'string'
      || !Array.isArray(value.attachments)
      || typeof value.sentAt !== 'number'
    ) return null;
    return {
      version: value.version as 1 | 2,
      sessionId: value.sessionId,
      clientId: value.clientId,
      principal: value.principal,
      ...(isV2 ? { homeMark: value.homeMark } : {}),
      text: value.text,
      attachments: value.attachments,
      ...(value.quote && typeof value.quote.message_id === 'string' ? { quote: value.quote } : {}),
      ...(Array.isArray(value.passages) ? { passages: value.passages } : {}),
      sentAt: value.sentAt,
      ...(value.preservedRefusal === true ? { preservedRefusal: true } : {}),
    };
  } catch {
    return null;
  }
}

/** Keep a send on the device until its answer settles it (``settleSend``). */
export function rememberSend(send: Omit<UnacknowledgedSend, 'version' | 'principal' | 'homeMark' | 'sentAt'>): void {
  // Use activeRemoteScope() (confirmed identity OR verified display owner while
  // resuming) so a remote Send pressed before /api/session finishes still
  // persists a marked v2 recovery record under its originating home+person.
  const remoteScope = activeRemoteScope();
  const rawOwner = getLocalSnapshotPrincipal();
  const parsedOwner = parseOwnerKey(rawOwner);
  const principal = remoteScope?.principal ?? parsedOwner?.principal ?? rawOwner;
  if (!principal) return;
  if (isRemoteHostContext() && !remoteScope) return;

  let release = () => {};
  const held = new Promise<void>((resolve) => { release = resolve; });
  const lock = locks()?.request(`${LOCK_PREFIX}${send.clientId}`, () => held).catch(() => {});
  inFlight.set(send.clientId, () => {
    release();
    return Promise.resolve(lock);
  });
  try {
    const record: UnacknowledgedSend = remoteScope
      ? {
          version: 2,
          sessionId: send.sessionId,
          clientId: send.clientId,
          homeMark: remoteScope.homeMark,
          principal: remoteScope.principal,
          text: send.text,
          attachments: send.attachments,
          ...(send.quote ? { quote: send.quote } : {}),
          ...(send.passages?.length ? { passages: send.passages } : {}),
          sentAt: Date.now(),
        }
      : {
          version: 1,
          sessionId: send.sessionId,
          clientId: send.clientId,
          principal,
          text: send.text,
          attachments: send.attachments,
          ...(send.quote ? { quote: send.quote } : {}),
          ...(send.passages?.length ? { passages: send.passages } : {}),
          sentAt: Date.now(),
        };
    getSafeLocalStorage()?.setItem(keyOf(send.sessionId, send.clientId, remoteScope), JSON.stringify(record));
  } catch {
    // Storage full or denied: the send goes on as before, unprotected.
  }
}

/** Persist a marked v2 recovery record explicitly under ``scope`` (used when a
 *  provisional bare-principal v2 boot send was refused after a different reader
 *  confirmed on the same home so the originating reader's words stay saved
 *  under their own home+person without leaking to the new reader). */
export function rememberSendForScope(
  send: Omit<UnacknowledgedSend, 'version' | 'principal' | 'homeMark' | 'sentAt'>,
  scope: HomeIdentity,
): boolean {
  if (!scope.homeMark || scope.homeMark === LOCAL_HOME_MARK || !scope.principal) return false;
  try {
    const storage = getSafeLocalStorage();
    if (!storage) return false;
    const record: UnacknowledgedSend = {
      version: 2,
      sessionId: send.sessionId,
      clientId: send.clientId,
      homeMark: scope.homeMark,
      principal: scope.principal,
      text: send.text,
      attachments: send.attachments,
      ...(send.quote ? { quote: send.quote } : {}),
      ...(send.passages?.length ? { passages: send.passages } : {}),
      sentAt: Date.now(),
      preservedRefusal: true,
    };
    storage.setItem(keyOf(send.sessionId, send.clientId, scope), JSON.stringify(record));
    return true;
  } catch {
    return false;
  }
}

/** The send's answer arrived (or this page withdrew it): nothing is left to recover. */
export function settleSend(sessionId: string, clientId: string): void {
  forgetUnacknowledgedSend(sessionId, clientId);
  void inFlight.get(clientId)?.();
  inFlight.delete(clientId);
}

const releaseListeners = new Map<string, Set<() => void>>();

/** The page that shows this chat is told of each released send of it, once a check no longer takes it for one still out. */
export function onSendReleased(sessionId: string, listener: () => void): () => void {
  const listeners = releaseListeners.get(sessionId) ?? new Set<() => void>();
  releaseListeners.set(sessionId, listeners.add(listener));
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0 && releaseListeners.get(sessionId) === listeners) releaseListeners.delete(sessionId);
  };
}

/** Whether a page of this document shows the chat now and would take a released send back. */
export const isChatOpen = (sessionId: string): boolean => releaseListeners.has(sessionId);

/** The send did not go and the composer cannot take it back now: its record stays for the next check.
 *  False when there is none. */
export function releaseSend(sessionId: string, clientId: string): boolean {
  if (!storedSends(sessionId).some((send) => send.clientId === clientId)) return false;
  const released = inFlight.get(clientId)?.() ?? Promise.resolve();
  inFlight.delete(clientId);
  void released.then(() => { for (const listener of [...releaseListeners.get(sessionId) ?? []]) listener(); });
  return true;
}

export function forgetUnacknowledgedSend(sessionId: string, clientId: string): void {
  try {
    const target = getSafeLocalStorage();
    if (!target) return;
    const remoteScope = activeRemoteScope();
    if (remoteScope) {
      target.removeItem(keyOf(sessionId, clientId, remoteScope));
      if (unmarkedWorkDisposition() === 'legacy-passthrough') {
        target.removeItem(keyOf(sessionId, clientId, null));
      }
      return;
    }
    target.removeItem(keyOf(sessionId, clientId, null));
  } catch {
    // Best effort: a record that stays is matched against the chat again.
  }
}

/** Every record of this chat, oldest first, except sends whose page is still
 *  waiting for the answer: this one's, or another tab's (its lock is held). */
export async function unacknowledgedSends(sessionId: string): Promise<UnacknowledgedSend[]> {
  const records = storedSends(sessionId);
  if (records.length === 0) return records;
  let live = new Set<string>();
  try {
    const state = await locks()?.query();
    // A lock just asked for and not yet granted is as live as a held one.
    live = new Set([...(state?.held ?? []), ...(state?.pending ?? [])].map((lock) => lock.name ?? ''));
  } catch {
    // Without Web Locks only this document's own sends are known to be out.
  }
  return records.filter((record) => !inFlight.has(record.clientId) && !live.has(`${LOCK_PREFIX}${record.clientId}`));
}

const CLAIM_PREFIX = 'avibe.unacknowledged-send-claim:';
const TAKEN_PREFIX = 'avibe.unacknowledged-send-taken:';
/** Longer than another page can still read a record this one has deleted. Not for good: a page
 *  that holds a lock cannot be kept for Back. */
const TAKEN_MS = 10_000;

/** Take one record for this page: what lets it go again, or null when another page has it. */
function take(manager: Locks, clientId: string): Promise<(() => void) | null> {
  return new Promise((resolve) => {
    manager.request(`${TAKEN_PREFIX}${clientId}`, { ifAvailable: true }, (lock) => {
      if (!lock) return resolve(null);
      return new Promise<void>((release) => resolve(release));
    }).catch(() => resolve(() => {}));
  });
}

export async function claimUnacknowledgedSends(
  sessionId: string,
  decide: (send: UnacknowledgedSend) => boolean,
): Promise<void> {
  const manager = locks();
  const run = async () => {
    for (const send of storedSends(sessionId)) {
      const release = manager ? await take(manager, send.clientId) : () => {};
      if (!release) continue;
      let decided = false;
      try {
        decided = decide(send);
        if (decided) forgetUnacknowledgedSend(sessionId, send.clientId);
      } finally {
        if (decided) setTimeout(release, TAKEN_MS);
        else release();
      }
    }
  };
  if (!manager) return run();
  await manager.request(`${CLAIM_PREFIX}${sessionId}`, run);
}

function readPrefixSends(
  target: SendStorage,
  sessionId: string,
  scope: HomeIdentity | null,
  out: UnacknowledgedSend[],
): void {
  for (const key of keys(target, sessionPrefix(sessionId, scope))) {
    const record = parse(target.getItem(key));
    if (!record || record.sessionId !== sessionId) {
      target.removeItem(key);
      continue;
    }
    if (scope) {
      if (record.homeMark !== scope.homeMark || record.principal !== scope.principal) continue;
    } else if (record.homeMark !== undefined) {
      continue;
    }
    out.push(record);
  }
}

function storedSends(sessionId: string): UnacknowledgedSend[] {
  const target = getSafeLocalStorage();
  if (!target) return [];
  const remoteScope = activeRemoteScope();
  if (!remoteScope && isRemoteHostContext()) return [];
  try {
    const found: UnacknowledgedSend[] = [];
    if (remoteScope) {
      readPrefixSends(target, sessionId, remoteScope, found);
      if (unmarkedWorkDisposition() === 'legacy-passthrough') {
        readPrefixSends(target, sessionId, null, found);
      }
    } else {
      readPrefixSends(target, sessionId, null, found);
    }
    return found.sort((left, right) => left.sentAt - right.sentAt);
  } catch {
    return [];
  }
}

function forgetWhere(prefix: string, keep: (record: UnacknowledgedSend) => boolean): void {
  const target = getSafeLocalStorage();
  if (!target) return;
  try {
    for (const key of keys(target, prefix)) {
      const record = parse(target.getItem(key));
      if (!record || !keep(record)) target.removeItem(key);
    }
  } catch {
    // Best effort; a record of another reader is still never restored.
  }
}

export function forgetSessionUnacknowledgedSends(sessionId: string): void {
  const remoteScope = activeRemoteScope();
  if (remoteScope) {
    forgetWhere(sessionPrefix(sessionId, remoteScope), () => false);
    if (unmarkedWorkDisposition() === 'legacy-passthrough') {
      forgetWhere(sessionPrefix(sessionId, null), () => false);
    }
    return;
  }
  forgetWhere(sessionPrefix(sessionId, null), () => false);
}

// A reader named, or this reader's local data cleared: delete only another
// person's sends inside THIS SAME home; never delete another home's sends or
// unmarked pre-update sends on a home switch.
const keepOnly = (rawOwner: string | null) => {
  const parsed = parseOwnerKey(rawOwner);
  if (parsed) {
    forgetWhere(
      UNACKNOWLEDGED_SEND_MARKED_PREFIX,
      (record) => (
        record.preservedRefusal === true
        || record.homeMark !== parsed.homeMark
        || record.principal === parsed.principal
      ),
    );
    return;
  }
  if (rawOwner === null) {
    // Explicit sign-out / forget: clear active legacy v1 records if allowed, never other homes' v2 records.
    if (unmarkedWorkDisposition() === 'legacy-passthrough' || !isRemoteHostContext()) {
      forgetWhere(UNACKNOWLEDGED_SEND_PREFIX, () => false);
    }
    return;
  }
  forgetWhere(UNACKNOWLEDGED_SEND_PREFIX, (record) => record.principal === rawOwner);
};
subscribeLocalSnapshotForget((departingOwner) => {
  const parsed = parseOwnerKey(departingOwner);
  if (parsed && parsed.homeMark !== LOCAL_HOME_MARK) {
    // Explicit sign-out / revocation: clear ONLY this departing reader's v2 sends
    // (preserving every other home's v2 records intact).
    forgetWhere(
      UNACKNOWLEDGED_SEND_MARKED_PREFIX,
      (record) => !(record.homeMark === parsed.homeMark && record.principal === parsed.principal),
    );
  }
  if (unmarkedWorkDisposition() === 'legacy-passthrough' || !isRemoteHostContext()) {
    forgetWhere(UNACKNOWLEDGED_SEND_PREFIX, () => false);
  }
});
subscribeLocalSnapshotPrincipal((next) => {
  if (next) keepOnly(next);
});
registerLocalSnapshotClearHook(async () => keepOnly(getLocalSnapshotPrincipal()));
