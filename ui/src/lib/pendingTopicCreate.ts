/**
 * Immediate topic creation handoff for `+` -> `/chat/<id>`.
 *
 * When a user picks a partner or temporary Agent from `+`, we navigate straight to
 * `ChatPage` at `/chat/__new_<n>` at 0 ms while `POST /api/sessions` runs in flight.
 * Once the server returns the real session id, `ChatPage` replaces the URL with
 * `/chat/<id>` while reading the adopted session synchronously during render and
 * keeping the exact same Composer mount key (`composerKeyForSession`) so `<Compose>`
 * never unmounts and zero typed characters, IME compositions, staged files, voice
 * recordings, or carried phone keyboards are lost.
 *
 * Live unsent state (draftText, hasStagedFiles, room title/pinned edits, temporary
 * Agent route overrides, sending lock) is tracked on the entry itself so passive
 * unmount cleanup never drops user work when `composerRef.current` is already null.
 */
import type { ApiContextType, WorkbenchSession, WorkbenchSessionCreate, WorkbenchSessionUpdate } from '@/context/ApiContext';
import { ApiError } from '@/lib/apiClient/transport';
import { parseServerLocalizedRejection, serverLocalizedRejectionMessage } from '@/context/apiErrorParse';
import {
  getLocalSnapshotPrincipal,
  subscribeLocalSnapshotForget,
  subscribeLocalSnapshotPrincipal,
} from '@/lib/localSnapshots';
import {
  sessionDraftAttachmentsCache,
  type SessionDraftAttachment,
} from '@/lib/sessionDraftAttachmentsCache';
import { uploadWorkbenchAttachment } from '@/lib/workbenchUpload';

const PENDING_TOPIC_PREFIX = '__new_';
const LEGACY_DRAFT_KEY_PREFIX = 'avibe:new-topic-draft:v1:';
const LEGACY_UNCERTAIN_KEY_PREFIX = 'avibe:new-topic-uncertain:v1:';
const LEGACY_ADDRESSEE_MARK = '::with:';

function scopeKeyFor(partner: string | null, projectId: string | null): string {
  const who = projectId === null ? partner : `${partner ?? ''}@${projectId}`;
  const principal = getLocalSnapshotPrincipal() ?? '__anon__';
  return who === null ? principal : `${principal}${LEGACY_ADDRESSEE_MARK}${who}`;
}

function draftStorageKeyFor(partner: string | null, projectId: string | null): string {
  return `${LEGACY_DRAFT_KEY_PREFIX}${scopeKeyFor(partner, projectId)}`;
}

function uncertainStorageKeyFor(partner: string | null, projectId: string | null): string {
  return `${LEGACY_UNCERTAIN_KEY_PREFIX}${scopeKeyFor(partner, projectId)}`;
}

export interface PendingLegacyUncertain {
  sessionId: string;
  error: string;
}

/**
 * Reads persisted uncertain-send state left by the retired NewTopicPage
 * (`avibe:new-topic-uncertain:v1:<principal>[::with:<addressee>]`) so a user who
 * upgraded after an uncertain first send can inspect the original session and never
 * accidentally resend duplicate words into a new topic.
 */
function readLegacyNewTopicUncertain(
  partner: string | null,
  projectId: string | null,
): PendingLegacyUncertain | null {
  try {
    if (typeof window === 'undefined' || !window.sessionStorage) return null;
    const raw = window.sessionStorage.getItem(uncertainStorageKeyFor(partner, projectId));
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<PendingLegacyUncertain>;
    if (typeof parsed.sessionId === 'string' && parsed.sessionId.length > 0 && typeof parsed.error === 'string') {
      return { sessionId: parsed.sessionId, error: parsed.error };
    }
  } catch {
    // Restricted storage or malformed JSON carries no uncertain state to migrate.
  }
  return null;
}

function clearLegacyNewTopicUncertain(partner: string | null, projectId: string | null): void {
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) {
      window.sessionStorage.removeItem(uncertainStorageKeyFor(partner, projectId));
    }
  } catch {
    // Ignore restricted/private storage errors.
  }
}

/**
 * Reads unsent drafts left in sessionStorage by the retired NewTopicPage
 * (`avibe:new-topic-draft:v1:<principal>[::with:<addressee>]`), or persisted when a failed
 * pending creation was left before retrying. Never deletes on read so reloading mid-POST or
 * after failure keeps the durable copy until adoption transfers it into the real session.
 */
function readLegacyNewTopicDraft(
  partner: string | null,
  projectId: string | null,
): string | null {
  try {
    if (typeof window === 'undefined' || !window.sessionStorage) return null;
    const saved = window.sessionStorage.getItem(draftStorageKeyFor(partner, projectId));
    if (typeof saved === 'string' && saved.length > 0) {
      return saved;
    }
  } catch {
    // Restricted storage environments carry no draft to migrate.
  }
  return null;
}

function savePendingDraftForRecovery(partner: string | null, projectId: string | null, text: string): void {
  try {
    if (typeof window === 'undefined' || !window.sessionStorage) return;
    const key = draftStorageKeyFor(partner, projectId);
    if (!text.trim()) {
      window.sessionStorage.removeItem(key);
    } else {
      window.sessionStorage.setItem(key, text);
    }
  } catch {
    // Ignore restricted/private storage errors.
  }
}

function clearPendingDraftRecovery(partner: string | null, projectId: string | null): void {
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) {
      window.sessionStorage.removeItem(draftStorageKeyFor(partner, projectId));
    }
  } catch {
    // Ignore restricted/private storage errors.
  }
}

export type PendingTopicStatus = 'creating' | 'resolved' | 'failed';

export type PendingRoomMeta = {
  title?: string | null;
  pinned?: boolean;
};

export interface PendingTopicEntry {
  id: string;
  /** Sign-out / principal-switch epoch at creation; late callbacks from an older epoch are ignored. */
  epoch: number;
  partner: string | null;
  projectId: string | null;
  initialDraft: string | null;
  /** Live unsent composer text while on `/chat/__new_<n>`. */
  draftText: string;
  /** Whether the composer currently holds any staged attachment. */
  hasStagedFiles: boolean;
  /** Local files staged before creation resolved; uploaded & cached if the user leaves mid-POST. */
  stagedFiles: File[];
  /** Room-owned edits made before creation resolved (never forwarded to partner main session). */
  pendingMeta: PendingRoomMeta | null;
  /** Temporary-Agent route edits made before creation resolved. */
  pendingRoute: Partial<WorkbenchSession> | null;
  /** True while `handleComposerSend` is retrying/uploading/sending on this pending id. */
  sending: boolean;
  status: PendingTopicStatus;
  session: WorkbenchSession | null;
  error: string | null;
  /** Migrated uncertain-send state from retired NewTopicPage; blocks creation/send until dismissed. */
  legacyUncertain: PendingLegacyUncertain | null;
  partnerGoneError: string | null;
  discarded: boolean;
  /** Recorded when leaving with unsent input (e.g. voice-only take) so async completion keeps the session. */
  preserve: boolean;
  adopted: boolean;
  promise: Promise<WorkbenchSession | null>;
}

type PendingCreateApi = Pick<
  ApiContextType,
  'createSession' | 'discardEmptySession'
> &
  Partial<Pick<ApiContextType, 'cacheSessionDraft' | 'getCachedSessionDraft' | 'setSessionDraft' | 'updateSession'>>;

interface StartOptions {
  api: PendingCreateApi;
  partner: string | null;
  projectId: string | null;
  initialDraft?: string | null;
  fallbackError?: string;
  partnerGoneError?: string | null;
}

let seq = 0;
let version = 0;
let readerEpoch = 0;
let lastKnownPrincipal: string | null = getLocalSnapshotPrincipal();
const entries = new Map<string, PendingTopicEntry>();
const adoptedKeyBySessionId = new Map<string, string>();
const adoptedSessionBySessionId = new Map<string, WorkbenchSession>();
const listeners = new Set<() => void>();

function clearStoredDraftKeys(filter?: (key: string) => boolean): void {
  try {
    if (typeof window === 'undefined' || !window.sessionStorage) return;
    const toRemove: string[] = [];
    for (let i = 0; i < window.sessionStorage.length; i += 1) {
      const key = window.sessionStorage.key(i);
      if (
        key
        && (key.startsWith(LEGACY_DRAFT_KEY_PREFIX) || key.startsWith(LEGACY_UNCERTAIN_KEY_PREFIX))
        && (!filter || filter(key))
      ) {
        toRemove.push(key);
      }
    }
    for (const key of toRemove) window.sessionStorage.removeItem(key);
  } catch {
    // Ignore restricted/private storage errors.
  }
}

function resetOnReaderBoundary(clearAllKeys: boolean, previousPrincipal?: string | null): void {
  readerEpoch += 1;
  entries.clear();
  adoptedKeyBySessionId.clear();
  adoptedSessionBySessionId.clear();
  if (clearAllKeys) {
    clearStoredDraftKeys();
  } else if (previousPrincipal) {
    clearStoredDraftKeys((key) => {
      const scope = key.startsWith(LEGACY_UNCERTAIN_KEY_PREFIX)
        ? key.slice(LEGACY_UNCERTAIN_KEY_PREFIX.length)
        : key.slice(LEGACY_DRAFT_KEY_PREFIX.length);
      return scope === previousPrincipal || scope.startsWith(`${previousPrincipal}${LEGACY_ADDRESSEE_MARK}`);
    });
  }
  notify();
}

subscribeLocalSnapshotForget(() => {
  lastKnownPrincipal = getLocalSnapshotPrincipal();
  resetOnReaderBoundary(true);
});

subscribeLocalSnapshotPrincipal((next) => {
  if (next === null) return;
  if (lastKnownPrincipal !== null && next !== lastKnownPrincipal) {
    const prev = lastKnownPrincipal;
    lastKnownPrincipal = next;
    resetOnReaderBoundary(false, prev);
    return;
  }
  lastKnownPrincipal = next;
});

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

/** Monotonic sign-out / principal-switch epoch; deferred pending sends fence every await against it. */
export function pendingTopicReaderEpoch(): number {
  return readerEpoch;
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

/** Non-destructive read during render so `/chat/<realId>` paints `ready` on frame 0 without unmounting `<Compose>`. */
export function peekAdoptedSession(sessionId: string | undefined | null): WorkbenchSession | null {
  if (!sessionId) return null;
  return adoptedSessionBySessionId.get(sessionId) ?? null;
}

export function clearAdoptedSession(sessionId: string): void {
  adoptedSessionBySessionId.delete(sessionId);
  const pendingId = adoptedKeyBySessionId.get(sessionId);
  if (pendingId) {
    const entry = entries.get(pendingId);
    if (entry && entry.adopted && !entry.sending) {
      entry.stagedFiles = [];
      entry.hasStagedFiles = false;
      entries.delete(pendingId);
    }
  }
}

let pendingVoiceReader: (() => string[]) | null = null;

export function registerPendingVoiceReader(reader: () => string[]): void {
  pendingVoiceReader = reader;
}

/** Session IDs that still have active, transcribing, or retryable voice capture in memory. */
export function listPendingVoiceSessionIds(): string[] {
  return pendingVoiceReader ? pendingVoiceReader() : [];
}

/** True while a session still has active, transcribing, or retryable voice capture in memory. */
export function hasPendingVoiceForSession(sessionId: string | undefined | null): boolean {
  return Boolean(sessionId && pendingVoiceReader?.().includes(sessionId));
}

export function openedEmptyTokenOf(session: WorkbenchSession | null | undefined): string | undefined {
  const meta = session?.metadata as Record<string, unknown> | undefined;
  return typeof meta?.opened_empty_token === 'string' && meta.opened_empty_token.length > 0
    ? meta.opened_empty_token
    : undefined;
}

function hasPendingUserState(entry: PendingTopicEntry | null | undefined): boolean {
  if (!entry) return false;
  if (entry.sending || entry.preserve) return true;
  if (entry.draftText.trim().length > 0) return true;
  if (entry.hasStagedFiles) return true;
  if (entry.pendingMeta && Object.keys(entry.pendingMeta).length > 0) return true;
  if (entry.pendingRoute && Object.keys(entry.pendingRoute).length > 0) return true;
  return false;
}

export function updatePendingTopicDraft(pendingId: string, text: string): void {
  const entry = entries.get(pendingId);
  if (!entry || entry.adopted) return;
  entry.draftText = text;
  // Persist every edit immediately so a hard page reload mid-create or after a failure never loses words.
  // While an optimistic submission is in flight, ignore blank clears so the submitted words stay durable.
  if (!entry.sending || text.trim().length > 0) {
    savePendingDraftForRecovery(entry.partner, entry.projectId, text);
  }
}

export function updatePendingTopicStagedFiles(pendingId: string, files: File[]): void {
  const entry = entries.get(pendingId);
  if (!entry) return;
  entry.stagedFiles = files;
  entry.hasStagedFiles = files.length > 0;
}

function adoptedSessionIdForPending(pendingId: string): string | null {
  for (const [sessionId, mappedPendingId] of adoptedKeyBySessionId) {
    if (mappedPendingId === pendingId) return sessionId;
  }
  return null;
}

/** Preserve text buffered in the keyboard carrier when it ends before the new topic's composer
 *  takes over (Escape, Back, 3 s timeout, or navigating elsewhere). */
export function seedPendingTopicCarriedDraft(
  pendingId: string,
  text: string,
  api?: PendingCreateApi | null,
): void {
  if (text.length === 0) return;
  const entry = entries.get(pendingId);
  if (!entry) {
    // Composition can outlive adoption (`clearAdoptedSession` deletes `entry` once `/chat/<realId>`
    // mounts); fall back to the adopted session id so Back/abandon still saves the draft and
    // prevents the leave effect from discarding the topic as empty.
    if (!api) return;
    const adoptedId = adoptedSessionIdForPending(pendingId);
    if (!adoptedId) return;
    const existing = api.getCachedSessionDraft?.(adoptedId) ?? '';
    const next = existing ? `${existing}${text}` : text;
    api.cacheSessionDraft?.(adoptedId, next);
    void api.setSessionDraft?.(adoptedId, next)?.catch(() => undefined);
    return;
  }
  const next = entry.draftText ? `${entry.draftText}${text}` : text;
  entry.draftText = next;
  entry.initialDraft = next;
  savePendingDraftForRecovery(entry.partner, entry.projectId, next);
  if (entry.adopted && entry.session && api) {
    api.cacheSessionDraft?.(entry.session.id, next);
    void api.setSessionDraft?.(entry.session.id, next)?.catch(() => undefined);
  }
}

export function updatePendingTopicMeta(pendingId: string, changes: PendingRoomMeta): void {
  const entry = entries.get(pendingId);
  if (!entry) return;
  entry.pendingMeta = { ...(entry.pendingMeta ?? {}), ...changes };
  notify();
}

export function updatePendingTopicRoute(pendingId: string, changes: Partial<WorkbenchSession>): void {
  const entry = entries.get(pendingId);
  if (!entry) return;
  entry.pendingRoute = { ...(entry.pendingRoute ?? {}), ...changes };
  notify();
}

export function setPendingTopicSending(
  pendingId: string,
  sending: boolean,
  submittedText?: string,
): void {
  const entry = entries.get(pendingId);
  if (!entry) return;
  entry.sending = sending;
  if (sending && submittedText && submittedText.trim().length > 0) {
    savePendingDraftForRecovery(entry.partner, entry.projectId, submittedText);
  }
  notify();
}

export function buildPendingUpdatePayload(entry: PendingTopicEntry): Partial<WorkbenchSessionUpdate> {
  const out: Partial<WorkbenchSessionUpdate> = {};
  if (entry.pendingMeta) {
    if (entry.pendingMeta.title !== undefined) out.title = entry.pendingMeta.title;
    if (entry.pendingMeta.pinned !== undefined) out.pinned = entry.pendingMeta.pinned;
  }
  if (entry.pendingRoute && entry.partner === null) {
    const r = entry.pendingRoute;
    if (r.agent_id !== undefined) out.agent_id = r.agent_id;
    if (r.agent_name !== undefined) out.agent_name = r.agent_name;
    if (r.agent_backend !== undefined) out.agent_backend = r.agent_backend ?? undefined;
    if (r.agent_variant !== undefined) out.agent_variant = r.agent_variant ?? undefined;
    if (r.model !== undefined) out.model = r.model;
    if (r.reasoning_effort !== undefined) out.reasoning_effort = r.reasoning_effort;
    if (r.speed !== undefined) out.speed = r.speed;
  }
  return out;
}

function buildPayload(partner: string | null, projectId: string | null): WorkbenchSessionCreate {
  if (partner !== null) {
    return { partner, project_id: projectId, reuse_empty: true };
  }
  return { project_id: projectId, reuse_empty: true };
}

function formatCreateError(err: unknown, fallbackError: string, partnerGoneError: string | null): string {
  const rejection = parseServerLocalizedRejection(err);
  const code = rejection?.code ?? (err instanceof ApiError ? err.code : null);
  if ((code === 'bot_unavailable' || code === 'unknown_bot') && partnerGoneError) {
    return partnerGoneError;
  }
  const serverMessage = serverLocalizedRejectionMessage(rejection);
  if (serverMessage) return serverMessage;
  if (err instanceof Error && err.message.trim()) return err.message;
  return fallbackError;
}

function persistAbandonedEdits(entry: PendingTopicEntry, session: WorkbenchSession, api: PendingCreateApi): void {
  if (entry.draftText.trim().length > 0) {
    api.cacheSessionDraft?.(session.id, entry.draftText);
    void api.setSessionDraft?.(session.id, entry.draftText)?.catch(() => undefined);
    clearPendingDraftRecovery(entry.partner, entry.projectId);
  }
  if (entry.stagedFiles.length > 0) {
    const files = [...entry.stagedFiles];
    entry.stagedFiles = [];
    entry.hasStagedFiles = false;
    const startEpoch = entry.epoch;
    void (async () => {
      const uploaded: SessionDraftAttachment[] = [];
      for (let idx = 0; idx < files.length; idx += 1) {
        const file = files[idx];
        if (readerEpoch !== startEpoch) return;
        try {
          const json = await uploadWorkbenchAttachment(session.id, file, `abandoned-${entry.id}-${idx}`);
          if (readerEpoch !== startEpoch) return;
          uploaded.push({
            token: json.token,
            name: file.name,
            mime: json.mime || file.type || 'application/octet-stream',
            size: json.size ?? file.size,
            kind: json.kind || (file.type.startsWith('image/') ? 'image' : 'file'),
            url: json.url,
            ...(typeof json.width === 'number' ? { width: json.width } : {}),
            ...(typeof json.height === 'number' ? { height: json.height } : {}),
          });
        } catch {
          // Best-effort recovery for abandoned staged files.
        }
      }
      if (uploaded.length > 0 && readerEpoch === startEpoch) {
        const existing = sessionDraftAttachmentsCache.read(session.id);
        sessionDraftAttachmentsCache.write(session.id, [...existing, ...uploaded]);
      }
    })();
  }
  const patch = buildPendingUpdatePayload(entry);
  if (Object.keys(patch).length > 0) {
    void api.updateSession?.(session.id, patch)?.catch(() => undefined);
  }
}

function runCreate(
  entry: PendingTopicEntry,
  api: PendingCreateApi,
  fallbackError: string,
): Promise<WorkbenchSession | null> {
  const payload = buildPayload(entry.partner, entry.projectId);
  const promise = api
    .createSession(payload, { quiet: true })
    .then((session) => {
      if (entry.epoch !== readerEpoch) {
        return null;
      }
      if (entry.discarded) {
        if (hasPendingUserState(entry)) {
          persistAbandonedEdits(entry, session, api);
        } else {
          void api.discardEmptySession(session.id, { keepalive: true, token: openedEmptyTokenOf(session) });
        }
        entries.delete(entry.id);
        notify();
        return null;
      }
      entry.status = 'resolved';
      entry.session = session;
      entry.error = null;
      adoptedKeyBySessionId.set(session.id, entry.id);
      adoptedSessionBySessionId.set(session.id, session);
      notify();
      return session;
    })
    .catch((err: unknown) => {
      if (entry.epoch !== readerEpoch) {
        return null;
      }
      if (entry.discarded) {
        if (entry.draftText.trim().length > 0) {
          savePendingDraftForRecovery(entry.partner, entry.projectId, entry.draftText);
        }
        entries.delete(entry.id);
        notify();
        return null;
      }
      entry.status = 'failed';
      entry.error = formatCreateError(err, fallbackError, entry.partnerGoneError);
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
  partnerGoneError = null,
}: StartOptions): PendingTopicEntry {
  const id = `${PENDING_TOPIC_PREFIX}${++seq}`;
  const legacyUncertain = readLegacyNewTopicUncertain(partner, projectId);
  const savedDraft = readLegacyNewTopicDraft(partner, projectId);
  const migratedDraft =
    savedDraft && initialDraft && initialDraft.length > 0
      ? `${savedDraft}${savedDraft.endsWith('\n') ? '\n' : '\n\n'}${initialDraft}`
      : (initialDraft && initialDraft.length > 0 ? initialDraft : savedDraft);
  const seededDraft = migratedDraft && migratedDraft.length > 0 ? migratedDraft : null;
  const entry: PendingTopicEntry = {
    id,
    epoch: readerEpoch,
    partner,
    projectId,
    initialDraft: seededDraft,
    draftText: seededDraft ?? '',
    hasStagedFiles: false,
    stagedFiles: [],
    pendingMeta: null,
    pendingRoute: null,
    sending: false,
    status: legacyUncertain ? 'failed' : 'creating',
    session: null,
    error: legacyUncertain ? legacyUncertain.error : null,
    legacyUncertain,
    partnerGoneError,
    discarded: false,
    preserve: false,
    adopted: false,
    promise: Promise.resolve(null),
  };
  entries.set(id, entry);
  if (!legacyUncertain) {
    runCreate(entry, api, fallbackError);
  }
  notify();
  return entry;
}

export function dismissPendingTopicUncertain(
  pendingId: string,
  api: PendingCreateApi,
  fallbackError = 'Failed to start chat',
): Promise<WorkbenchSession | null> {
  const entry = entries.get(pendingId);
  if (!entry || entry.discarded || !entry.legacyUncertain) return Promise.resolve(null);
  clearLegacyNewTopicUncertain(entry.partner, entry.projectId);
  entry.legacyUncertain = null;
  entry.error = null;
  entry.status = 'creating';
  notify();
  return runCreate(entry, api, fallbackError);
}

export function retryPendingTopicCreate(
  pendingId: string,
  api: PendingCreateApi,
  fallbackError = 'Failed to start chat',
): Promise<WorkbenchSession | null> {
  const entry = entries.get(pendingId);
  if (!entry || entry.discarded) return Promise.resolve(null);
  if (entry.legacyUncertain) return Promise.resolve(null);
  if (entry.status === 'resolved' && entry.session) return Promise.resolve(entry.session);
  if (entry.status === 'creating') return entry.promise;
  entry.status = 'creating';
  entry.error = null;
  notify();
  return runCreate(entry, api, fallbackError);
}

export function markPendingTopicAdopted(pendingId: string, updatedSession?: WorkbenchSession | null): void {
  const entry = entries.get(pendingId);
  if (!entry) return;
  entry.adopted = true;
  entry.stagedFiles = [];
  entry.hasStagedFiles = false;
  if (updatedSession) {
    entry.session = updatedSession;
    adoptedSessionBySessionId.set(updatedSession.id, updatedSession);
  }
  clearPendingDraftRecovery(entry.partner, entry.projectId);
}

export function discardPendingTopic(
  pendingId: string,
  api: PendingCreateApi,
  expectedEntry?: PendingTopicEntry | null,
  options?: { preserve?: boolean },
): void {
  const entry = entries.get(pendingId);
  if (!entry || entry.adopted || entry.sending) return;
  if (expectedEntry && entry !== expectedEntry) return;
  entry.discarded = true;
  if (options?.preserve) {
    entry.preserve = true;
  }
  if (entry.preserve || hasPendingUserState(entry)) {
    if (entry.status === 'resolved' && entry.session) {
      persistAbandonedEdits(entry, entry.session, api);
      adoptedKeyBySessionId.delete(entry.session.id);
      adoptedSessionBySessionId.delete(entry.session.id);
      entries.delete(pendingId);
    }
    // If still creating, runCreate().then() will persistAbandonedEdits instead of discarding.
    // If failed, persist unsent words into sessionStorage so reopening the same place restores them.
    else if (entry.status === 'failed') {
      savePendingDraftForRecovery(entry.partner, entry.projectId, entry.draftText);
      entries.delete(pendingId);
    }
    notify();
    return;
  }
  if (entry.status === 'resolved' && entry.session) {
    adoptedKeyBySessionId.delete(entry.session.id);
    adoptedSessionBySessionId.delete(entry.session.id);
    void api.discardEmptySession(entry.session.id, {
      keepalive: true,
      token: openedEmptyTokenOf(entry.session),
    });
    entries.delete(pendingId);
  } else if (entry.status === 'failed') {
    if (entry.legacyUncertain && entry.draftText.trim().length > 0) {
      savePendingDraftForRecovery(entry.partner, entry.projectId, entry.draftText);
    }
    entries.delete(pendingId);
  }
  notify();
}
