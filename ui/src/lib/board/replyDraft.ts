// Armed reply state, draft persistence, and bound-send contract for replying to a 找你 ask
// from the chat composer (docs/plans/2026-12-20-live-board.md section 4.10).
import { getSafeLocalStorage } from '@/lib/safeStorage';

import type { EnvelopeRow } from './types';

export interface ArmedReplyAsk {
  sessionId: string;
  messageId: string;
  subject: string;
  revision: string;
}

export const BOARD_REPLY_STATE_KEY = 'boardReply' as const;

export interface BoardReplyLocationState {
  [BOARD_REPLY_STATE_KEY]: ArmedReplyAsk;
}

export interface AskOpenNavigation {
  to: string;
  options?: { replace?: boolean; state?: BoardReplyLocationState };
}

export const SESSION_DRAFT_REPLY_STORAGE_PREFIX = 'avibe.session-draft-reply.v1.';

type ReplyStorage = Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>
  & Partial<Pick<Storage, 'key' | 'length'>>;

type SessionDraftReplyCacheRecord = {
  version: 1;
  generation: number;
  reply: ArmedReplyAsk | null;
};

type CacheState = {
  generation: number;
  reply: ArmedReplyAsk | null;
  persistenceFailed: boolean;
};

/**
 * Only an open ask that still wants a reply (`expects === 'reply'`, not yet answered,
 * and carrying a server `revision`) arms the composer's reply chip. Rows without a
 * `revision`, `expects === 'read'`, already-answered rows, and Vault rows open the chat
 * as an ordinary navigation without a chip.
 */
export function canArmReplyForAsk(
  row: Pick<EnvelopeRow, 'session_id' | 'message_id' | 'subject' | 'expects' | 'answered_at' | 'revision'> | null | undefined,
): boolean {
  if (!row) return false;
  return (
    row.expects === 'reply'
    && !row.answered_at
    && typeof row.session_id === 'string'
    && row.session_id.length > 0
    && typeof row.message_id === 'string'
    && row.message_id.length > 0
    && typeof row.subject === 'string'
    && row.subject.trim().length > 0
    && typeof row.revision === 'string'
    && row.revision.trim().length > 0
  );
}

export function toArmedReplyAsk(row: EnvelopeRow | null | undefined): ArmedReplyAsk | null {
  if (!row || !canArmReplyForAsk(row) || typeof row.revision !== 'string') return null;
  return {
    sessionId: row.session_id,
    messageId: row.message_id,
    subject: row.subject,
    revision: row.revision,
  };
}

export function isArmedReplyAsk(value: unknown): value is ArmedReplyAsk {
  if (!value || typeof value !== 'object') return false;
  const candidate = value as Partial<ArmedReplyAsk>;
  return (
    typeof candidate.sessionId === 'string'
    && candidate.sessionId.length > 0
    && typeof candidate.messageId === 'string'
    && candidate.messageId.length > 0
    && typeof candidate.subject === 'string'
    && candidate.subject.trim().length > 0
    && typeof candidate.revision === 'string'
    && candidate.revision.trim().length > 0
  );
}

function sameArmedReply(a: ArmedReplyAsk | null, b: ArmedReplyAsk | null): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return (
    a.sessionId === b.sessionId
    && a.messageId === b.messageId
    && a.subject === b.subject
    && a.revision === b.revision
  );
}

function cloneReply(reply: ArmedReplyAsk | null): ArmedReplyAsk | null {
  return reply ? { ...reply } : null;
}

/** Build React Router `location.state` when opening a 找你 row; undefined when the row does not arm. */
export function createBoardReplyLocationState(
  row: EnvelopeRow | null | undefined,
): BoardReplyLocationState | undefined {
  const armed = toArmedReplyAsk(row);
  if (!armed) return undefined;
  return { [BOARD_REPLY_STATE_KEY]: armed };
}

/**
 * Single helper for opening any 找你 ask row (closed Glance summary line, desktop popover,
 * or phone bottom sheet): runs `openRow` (silently dismissing `expects === 'read'` rows and
 * returning `/chat/<sid>?msg=<mid>`) and attaches `boardReply` router state when eligible.
 */
export function buildAskOpenNavigation(
  row: EnvelopeRow,
  openRow: (row: EnvelopeRow) => string,
  opts?: { replace?: boolean },
): AskOpenNavigation {
  const to = openRow(row);
  const state = createBoardReplyLocationState(row);
  const replace = opts?.replace === true;
  if (!replace && !state) {
    return { to };
  }
  return {
    to,
    options: {
      ...(replace ? { replace: true } : {}),
      ...(state ? { state } : {}),
    },
  };
}

/**
 * Extract an armed reply from React Router `location.state`, keyed by `sessionId` and (when
 * present in `?msg=`) `expectedMessageId`. Returns null if absent or mismatched.
 */
export function readBoardReplyLocationState(
  state: unknown,
  sessionId: string | null | undefined,
  expectedMessageId?: string | null,
): ArmedReplyAsk | null {
  if (!sessionId || !state || typeof state !== 'object') return null;
  const candidate = (state as Record<string, unknown>)[BOARD_REPLY_STATE_KEY];
  if (!isArmedReplyAsk(candidate)) return null;
  if (candidate.sessionId !== sessionId) return null;
  if (expectedMessageId && candidate.messageId !== expectedMessageId) return null;
  return { ...candidate };
}

/** Return router `location.state` without the board-reply handoff, preserving unrelated keys. */
export function stripBoardReplyLocationState(state: unknown): unknown {
  if (!state || typeof state !== 'object') return state ?? null;
  const record = state as Record<string, unknown>;
  if (!(BOARD_REPLY_STATE_KEY in record)) return state;
  const rest: Record<string, unknown> = {};
  let hasOther = false;
  for (const [key, value] of Object.entries(record)) {
    if (key === BOARD_REPLY_STATE_KEY) continue;
    rest[key] = value;
    hasOther = true;
  }
  return hasOther ? rest : null;
}

function parseCacheRecord(
  raw: string | null,
  expectedSessionId: string,
): SessionDraftReplyCacheRecord | null {
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as Partial<SessionDraftReplyCacheRecord>;
    const generation = value.generation === undefined ? 0 : value.generation;
    const validReply =
      value.reply === null
      || (isArmedReplyAsk(value.reply) && value.reply.sessionId === expectedSessionId);
    if (
      value.version !== 1
      || typeof generation !== 'number'
      || !Number.isInteger(generation)
      || generation < 0
      || !validReply
    ) {
      return null;
    }
    return {
      version: 1,
      generation,
      reply: value.reply ? { ...value.reply } : null,
    };
  } catch {
    return null;
  }
}

/**
 * Per-session draft persistence for an armed reply chip, mirroring
 * `SessionDraftAttachmentsCache`: survives switching sessions and reloads while unsent,
 * clears on dismiss/send/archive, and seals + wipes on sign-out or account change.
 */
export class SessionDraftReplyCache {
  private readonly storage?: ReplyStorage;
  private readonly memory = new Map<string, CacheState>();
  private sealed = false;
  private highest = 0;
  private floor = 0;

  constructor(storage?: ReplyStorage) {
    this.storage = storage;
  }

  read(sessionId: string): ArmedReplyAsk | null {
    return cloneReply(this.readState(sessionId).reply);
  }

  write(sessionId: string, reply: ArmedReplyAsk): number {
    if (!isArmedReplyAsk(reply) || reply.sessionId !== sessionId) {
      return this.readState(sessionId).generation;
    }
    const current = this.readState(sessionId);
    const changed = !sameArmedReply(current.reply, reply);
    if (!changed && !current.persistenceFailed) return current.generation;
    return this.persist(sessionId, {
      generation: changed ? current.generation + 1 : current.generation,
      reply: { ...reply },
      persistenceFailed: false,
    });
  }

  clear(sessionId: string): number {
    const current = this.readState(sessionId);
    return this.persist(sessionId, {
      generation: current.generation + 1,
      reply: null,
      persistenceFailed: false,
    });
  }

  /**
   * Remove any cached reply for `sessionId` without writing a tombstone when nothing is
   * stored (e.g. routine cache cleanup on archived chats that never had a reply armed).
   */
  clearIfPresent(sessionId: string): void {
    const remembered = this.memory.get(sessionId);
    const target = getSafeLocalStorage(this.storage);
    let storedRaw: string | null = null;
    if (target) {
      try {
        storedRaw = target.getItem(this.key(sessionId));
      } catch {
        storedRaw = null;
      }
    }
    if (!remembered && storedRaw === null) return;
    this.memory.delete(sessionId);
    if (target && storedRaw !== null) {
      try {
        target.removeItem(this.key(sessionId));
      } catch {
        // Best-effort cleanup.
      }
    }
  }

  writeIfGeneration(
    sessionId: string,
    expectedGeneration: number,
    reply: ArmedReplyAsk,
  ): boolean {
    const current = this.readState(sessionId);
    if (current.generation !== expectedGeneration) return false;
    this.write(sessionId, reply);
    return true;
  }

  /** Wipe every session's armed reply and refuse further writes until `reopen` (sign-out). */
  discardAll(): void {
    this.sealed = true;
    this.floor = this.highest + 1;
    this.highest = this.floor;
    this.memory.clear();
    const target = getSafeLocalStorage(this.storage);
    if (!target) return;
    if (typeof target.length !== 'number' || typeof target.key !== 'function') return;
    try {
      const keys = Array.from({ length: target.length }, (_, index) => target.key!(index))
        .filter((key): key is string => Boolean(key?.startsWith(SESSION_DRAFT_REPLY_STORAGE_PREFIX)));
      for (const key of keys) target.removeItem(key);
    } catch {
      // Best-effort; the seal still refuses late writes.
    }
  }

  reopen(): void {
    this.sealed = false;
  }

  private readState(sessionId: string): CacheState {
    if (this.sealed) return { generation: this.floor, reply: null, persistenceFailed: false };
    const remembered = this.memory.get(sessionId);
    if (remembered?.persistenceFailed) {
      return {
        generation: remembered.generation,
        reply: cloneReply(remembered.reply),
        persistenceFailed: true,
      };
    }

    const target = getSafeLocalStorage(this.storage);
    if (!target) {
      return remembered
        ? {
            generation: remembered.generation,
            reply: cloneReply(remembered.reply),
            persistenceFailed: true,
          }
        : { generation: this.floor, reply: null, persistenceFailed: true };
    }
    try {
      const key = this.key(sessionId);
      const record = parseCacheRecord(target.getItem(key), sessionId);
      if (!record) {
        this.memory.delete(sessionId);
        try {
          target.removeItem(key);
        } catch {
          // Best-effort cleanup of malformed records.
        }
        return { generation: this.floor, reply: null, persistenceFailed: false };
      }
      this.highest = Math.max(this.highest, record.generation);
      const state: CacheState = {
        generation: record.generation,
        reply: record.reply,
        persistenceFailed: false,
      };
      this.memory.set(sessionId, state);
      return {
        generation: state.generation,
        reply: cloneReply(state.reply),
        persistenceFailed: false,
      };
    } catch {
      return remembered
        ? {
            generation: remembered.generation,
            reply: cloneReply(remembered.reply),
            persistenceFailed: true,
          }
        : { generation: this.floor, reply: null, persistenceFailed: true };
    }
  }

  private persist(sessionId: string, state: CacheState): number {
    if (this.sealed) return state.generation;
    this.highest = Math.max(this.highest, state.generation);
    const next: CacheState = {
      generation: state.generation,
      reply: cloneReply(state.reply),
      persistenceFailed: state.persistenceFailed,
    };
    this.memory.set(sessionId, next);
    const target = getSafeLocalStorage(this.storage);
    if (!target) {
      next.persistenceFailed = true;
      this.memory.set(sessionId, next);
      return next.generation;
    }
    try {
      target.setItem(
        this.key(sessionId),
        JSON.stringify({
          version: 1,
          generation: next.generation,
          reply: next.reply,
        } satisfies SessionDraftReplyCacheRecord),
      );
      next.persistenceFailed = false;
    } catch {
      if (next.reply === null) {
        try {
          target.removeItem(this.key(sessionId));
          next.persistenceFailed = false;
        } catch {
          next.persistenceFailed = true;
        }
      } else {
        next.persistenceFailed = true;
      }
    }
    this.memory.set(sessionId, next);
    return next.generation;
  }

  private key(sessionId: string): string {
    return `${SESSION_DRAFT_REPLY_STORAGE_PREFIX}${encodeURIComponent(sessionId)}`;
  }
}

export const sessionDraftReplyCache = new SessionDraftReplyCache();

/** Generate a fresh UUID for a bound-reply `operation_id`. */
export function newReplyOperationId(): string {
  if (typeof globalThis.crypto?.randomUUID === 'function') {
    return globalThis.crypto.randomUUID();
  }
  const rand = (n: number) => Math.floor(Math.random() * n).toString(16);
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = Math.floor(Math.random() * 16);
    const v = c === 'x' ? r : (r & 0x3) | 0x8;
    return v.toString(16) || rand(16);
  });
}

export interface BoundReplyOperationKey {
  sessionId: string;
  messageId: string;
  revision: string;
  text: string;
  attachmentTokens?: readonly string[];
}

function sameTokenOrder(
  left: readonly string[] | undefined,
  right: readonly string[] | undefined,
): boolean {
  const a = left ?? [];
  const b = right ?? [];
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

/**
 * Generates a fresh `operation_id` per distinct send, reusing the same id ONLY when
 * retrying the exact same `(sessionId, messageId, revision, text, attachmentTokens)` after a retryable failure.
 */
export class BoundReplyOperationTracker {
  private readonly createId: () => string;
  private current: (BoundReplyOperationKey & { operationId: string }) | null = null;

  constructor(createId: () => string = newReplyOperationId) {
    this.createId = createId;
  }

  operationIdFor(key: BoundReplyOperationKey): string {
    if (
      this.current
      && this.current.sessionId === key.sessionId
      && this.current.messageId === key.messageId
      && this.current.revision === key.revision
      && this.current.text === key.text
      && sameTokenOrder(this.current.attachmentTokens, key.attachmentTokens)
    ) {
      return this.current.operationId;
    }
    const operationId = this.createId();
    this.current = {
      ...key,
      attachmentTokens: key.attachmentTokens ? [...key.attachmentTokens] : undefined,
      operationId,
    };
    return operationId;
  }

  /** Restore a persisted in-flight operation id so retrying an unacknowledged send reuses it. */
  seed(entry: BoundReplyOperationKey & { operationId: string }): void {
    this.current = {
      ...entry,
      attachmentTokens: entry.attachmentTokens ? [...entry.attachmentTokens] : undefined,
    };
  }

  clear(): void {
    this.current = null;
  }
}

export interface BoundReplyRequestBody {
  text: string;
  in_reply_to: string;
  operation_id: string;
  revision: string;
  content?: Record<string, unknown>;
  metadata: Record<string, unknown>;
}

/**
 * Build the exact POST `/api/sessions/<id>/messages` body for a bound reply.
 * Enforces: non-empty text OR at least one attachment in `content.attachments`,
 * never `metadata.quick_reply_for`, and `metadata.input_surface = 'board'`.
 */
export function buildBoundReplyPayload(params: {
  text: string;
  reply: ArmedReplyAsk;
  operationId: string;
  content?: Record<string, unknown>;
  metadata?: Record<string, unknown>;
}): BoundReplyRequestBody {
  const { text, reply, operationId, content, metadata } = params;
  const hasAttachments = Array.isArray(content?.attachments) && content.attachments.length > 0;
  if (!text.trim() && !hasAttachments) {
    throw new Error('Bound reply requires non-empty text or at least one attachment');
  }

  const sanitizedMetadata: Record<string, unknown> = {};
  if (metadata) {
    for (const [key, value] of Object.entries(metadata)) {
      if (key === 'quick_reply_for') continue;
      sanitizedMetadata[key] = value;
    }
  }
  sanitizedMetadata.input_surface = 'board';

  return {
    text,
    in_reply_to: reply.messageId,
    operation_id: operationId,
    revision: reply.revision,
    ...(content ? { content } : {}),
    metadata: sanitizedMetadata,
  };
}

export type BoundReplyResponseOutcome =
  | 'ok'
  | 'duplicate_accepted'
  | 'duplicate_pending'
  | 'duplicate_failed'
  | 'stale'
  | 'operation_conflict'
  | 'other_error';

function readErrorCode(body: unknown): string | null {
  if (!body || typeof body !== 'object') return null;
  const obj = body as Record<string, unknown>;
  if (typeof obj.code === 'string' && obj.code) return obj.code;
  if (typeof obj.error === 'string' && obj.error) return obj.error;
  if (obj.error && typeof obj.error === 'object') {
    const nested = (obj.error as Record<string, unknown>).code;
    if (typeof nested === 'string' && nested) return nested;
  }
  return null;
}

/**
 * Classify a server response to a bound reply POST across both `core/message_answers.py`
 * (`{ answer: { outcome } }`, `{ error: { code } }`) and flat `{ code }` / `{ error }` shapes.
 */
export function classifyBoundReplyResponse(
  status: number,
  body: unknown,
): BoundReplyResponseOutcome {
  const obj = body && typeof body === 'object' ? (body as Record<string, unknown>) : null;
  const answer = obj?.answer && typeof obj.answer === 'object'
    ? (obj.answer as Record<string, unknown>)
    : null;
  const outcome = typeof answer?.outcome === 'string' ? answer.outcome : null;
  const originalOutcome = typeof answer?.original_outcome === 'string'
    ? answer.original_outcome
    : null;
  const answerDispatchError = typeof answer?.dispatch_error === 'string' && answer.dispatch_error
    ? answer.dispatch_error
    : null;
  const topDispatchError = typeof obj?.dispatch_error === 'string' && obj.dispatch_error
    ? obj.dispatch_error
    : null;
  const code = readErrorCode(body);

  if (status >= 200 && status < 300) {
    if (outcome === 'duplicate') {
      if (originalOutcome === 'accepted') {
        return 'duplicate_accepted';
      }
      if (
        originalOutcome === 'stale'
        || originalOutcome === 'already_handled'
        || originalOutcome === 'not_found'
      ) {
        return 'stale';
      }
      if (answerDispatchError) {
        return 'duplicate_failed';
      }
      if (topDispatchError === 'dispatch_pending' || originalOutcome === null) {
        return 'duplicate_pending';
      }
      return 'duplicate_failed';
    }
    if (obj?.already_answered === true || outcome === 'already_handled') {
      return 'stale';
    }
    return 'ok';
  }

  if (status === 409) {
    if (code === 'operation_conflict') return 'operation_conflict';
    if (
      code === 'stale'
      || outcome === 'stale'
      || outcome === 'already_handled'
      || obj?.already_answered === true
    ) {
      return 'stale';
    }
  }

  if (status === 404 && outcome === 'not_found') {
    return 'stale';
  }

  return 'other_error';
}
