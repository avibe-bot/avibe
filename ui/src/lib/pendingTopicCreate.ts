/**
 * Immediate topic creation handoff for `+` -> `/chat/<id>`.
 *
 * When a user picks a partner or temporary Agent from `+`, we navigate straight to
 * `ChatPage` at `/chat/__new_<n>` at 0 ms while `POST /api/sessions` runs in flight.
 * Once the server returns the real session id, `ChatPage` replaces the URL with
 * `/chat/<id>` while keeping the exact same Composer mount key (`adoptedComposerKey`)
 * so zero typed characters, IME compositions, attachments, voice holds, or carried
 * phone keyboards are lost.
 *
 * If creation fails, typed text stays in `ChatPage`'s Composer and the user can retry.
 * If the user leaves untouched while creation is still in flight, the resolved empty
 * topic is silently discarded via `DELETE /api/sessions/<id>/empty`.
 */
import type { ApiContextType, WorkbenchSession, WorkbenchSessionCreate } from '@/context/ApiContext';
import { parseServerLocalizedRejection, serverLocalizedRejectionMessage } from '@/context/apiErrorParse';

export const PENDING_TOPIC_PREFIX = '__new_';

export type PendingTopicStatus = 'creating' | 'resolved' | 'failed';

export interface PendingTopicEntry {
  id: string;
  partner: string | null;
  projectId: string | null;
  initialDraft: string | null;
  status: PendingTopicStatus;
  session: WorkbenchSession | null;
  error: string | null;
  discarded: boolean;
  adopted: boolean;
  promise: Promise<WorkbenchSession | null>;
}

interface StartOptions {
  api: Pick<ApiContextType, 'createSession' | 'discardEmptySession'>;
  partner: string | null;
  projectId: string | null;
  initialDraft?: string | null;
  fallbackError?: string;
}

let seq = 0;
let version = 0;
const entries = new Map<string, PendingTopicEntry>();
const adoptedKeyBySessionId = new Map<string, string>();
const adoptedSessionBySessionId = new Map<string, WorkbenchSession>();
const initialDraftBySessionId = new Map<string, string>();
const listeners = new Set<() => void>();

function notify(): void {
  version += 1;
  for (const listener of listeners) listener();
}

export function subscribePendingTopic(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function pendingTopicVersion(): number {
  return version;
}

export function isPendingTopicId(sessionId: string | undefined | null): sessionId is string {
  return typeof sessionId === 'string' && sessionId.startsWith(PENDING_TOPIC_PREFIX);
}

export function readPendingTopic(pendingId: string | undefined | null): PendingTopicEntry | null {
  if (!isPendingTopicId(pendingId)) return null;
  return entries.get(pendingId) ?? null;
}

/** Stable React key for `<Compose>` so `/chat/__new_1` -> `/chat/<realId>` never remounts Composer. */
export function composerKeyForSession(sessionId: string | undefined | null): string {
  if (!sessionId) return '';
  return adoptedKeyBySessionId.get(sessionId) ?? sessionId;
}

export function takeAdoptedInitialDraft(sessionId: string): string | null {
  const draft = initialDraftBySessionId.get(sessionId) ?? null;
  if (draft !== null) initialDraftBySessionId.delete(sessionId);
  return draft;
}

export function takeAdoptedSession(sessionId: string): WorkbenchSession | null {
  const session = adoptedSessionBySessionId.get(sessionId) ?? null;
  if (session !== null) adoptedSessionBySessionId.delete(sessionId);
  return session;
}

function buildPayload(partner: string | null, projectId: string | null): WorkbenchSessionCreate {
  if (partner !== null) {
    return { partner, project_id: projectId, reuse_empty: true };
  }
  return { project_id: projectId, reuse_empty: true };
}

function runCreate(
  entry: PendingTopicEntry,
  api: Pick<ApiContextType, 'createSession' | 'discardEmptySession'>,
  fallbackError: string,
): Promise<WorkbenchSession | null> {
  const payload = buildPayload(entry.partner, entry.projectId);
  const promise = api
    .createSession(payload)
    .then((session) => {
      if (entry.discarded) {
        void api.discardEmptySession(session.id, { keepalive: true });
        entries.delete(entry.id);
        notify();
        return null;
      }
      entry.status = 'resolved';
      entry.session = session;
      entry.error = null;
      adoptedKeyBySessionId.set(session.id, entry.id);
      adoptedSessionBySessionId.set(session.id, session);
      if (entry.initialDraft) {
        initialDraftBySessionId.set(session.id, entry.initialDraft);
      }
      notify();
      return session;
    })
    .catch((err: unknown) => {
      if (entry.discarded) {
        entries.delete(entry.id);
        notify();
        return null;
      }
      const serverMessage = serverLocalizedRejectionMessage(parseServerLocalizedRejection(err));
      const message =
        serverMessage
        ?? (err instanceof Error && err.message.trim() ? err.message : fallbackError);
      entry.status = 'failed';
      entry.error = message;
      notify();
      return null;
    });
  entry.promise = promise;
  return promise;
}

export function startPendingTopicCreate({
  api,
  partner,
  projectId,
  initialDraft = null,
  fallbackError = 'Failed to start chat',
}: StartOptions): PendingTopicEntry {
  const id = `${PENDING_TOPIC_PREFIX}${++seq}`;
  const entry: PendingTopicEntry = {
    id,
    partner,
    projectId,
    initialDraft: initialDraft && initialDraft.length > 0 ? initialDraft : null,
    status: 'creating',
    session: null,
    error: null,
    discarded: false,
    adopted: false,
    promise: Promise.resolve(null),
  };
  entries.set(id, entry);
  runCreate(entry, api, fallbackError);
  notify();
  return entry;
}

export function retryPendingTopicCreate(
  pendingId: string,
  api: Pick<ApiContextType, 'createSession' | 'discardEmptySession'>,
  fallbackError = 'Failed to start chat',
): Promise<WorkbenchSession | null> {
  const entry = entries.get(pendingId);
  if (!entry || entry.discarded) return Promise.resolve(null);
  if (entry.status === 'resolved' && entry.session) return Promise.resolve(entry.session);
  if (entry.status === 'creating') return entry.promise;
  entry.status = 'creating';
  entry.error = null;
  notify();
  return runCreate(entry, api, fallbackError);
}

export function markPendingTopicAdopted(pendingId: string): void {
  const entry = entries.get(pendingId);
  if (!entry) return;
  entry.adopted = true;
}

export function discardPendingTopic(
  pendingId: string,
  api: Pick<ApiContextType, 'discardEmptySession'>,
  expectedEntry?: PendingTopicEntry | null,
): void {
  const entry = entries.get(pendingId);
  if (!entry || entry.adopted) return;
  if (expectedEntry && entry !== expectedEntry) return;
  entry.discarded = true;
  if (entry.status === 'resolved' && entry.session) {
    adoptedKeyBySessionId.delete(entry.session.id);
    adoptedSessionBySessionId.delete(entry.session.id);
    initialDraftBySessionId.delete(entry.session.id);
    void api.discardEmptySession(entry.session.id, { keepalive: true });
    entries.delete(pendingId);
  } else if (entry.status === 'failed') {
    entries.delete(pendingId);
  }
  notify();
}

export function resetPendingTopicsForTests(): void {
  entries.clear();
  adoptedKeyBySessionId.clear();
  adoptedSessionBySessionId.clear();
  initialDraftBySessionId.clear();
  notify();
}
