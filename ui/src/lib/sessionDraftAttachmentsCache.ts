import {
  getConfirmedHomeIdentity,
  hasDocumentBeenAnswered,
  isDocumentHomeMismatched,
  isLiveSessionConfirmed,
  isRemoteHostContext,
  isValidHomeIdentity,
  LOCAL_HOME_MARK,
  parseOwnerKey,
  type HomeIdentity,
} from './homeIdentity';
import { getLocalSnapshotPrincipal } from './localSnapshots';
import { getSafeLocalStorage } from './safeStorage';

export type SessionDraftAttachment = {
  token: string;
  name: string;
  mime: string;
  size: number;
  kind: 'image' | 'file';
  url: string;
  width?: number;
  height?: number;
};

type SessionDraftAttachmentsCacheRecord = {
  version: 1;
  generation: number;
  attachments: SessionDraftAttachment[];
  homeMark?: string;
  principal?: string;
};

type AttachmentsStorage = Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>
  & Partial<Pick<Storage, 'key' | 'length'>>;

type CacheState = {
  generation: number;
  attachments: SessionDraftAttachment[];
  persistenceFailed: boolean;
};

export const SESSION_DRAFT_ATTACHMENTS_STORAGE_PREFIX = 'avibe.session-draft-attachments.v1.';
export const SESSION_DRAFT_ATTACHMENTS_MARKED_PREFIX = 'avibe.session-draft-attachments.v2.';

function isAttachment(value: unknown): value is SessionDraftAttachment {
  if (!value || typeof value !== 'object') return false;
  const attachment = value as Partial<SessionDraftAttachment>;
  return (
    typeof attachment.token === 'string'
    && attachment.token.length > 0
    && typeof attachment.name === 'string'
    && typeof attachment.mime === 'string'
    && typeof attachment.size === 'number'
    && Number.isFinite(attachment.size)
    && (attachment.kind === 'image' || attachment.kind === 'file')
    && typeof attachment.url === 'string'
    && attachment.url.length > 0
    && (attachment.width === undefined
      || (typeof attachment.width === 'number' && Number.isFinite(attachment.width)))
    && (attachment.height === undefined
      || (typeof attachment.height === 'number' && Number.isFinite(attachment.height)))
  );
}

function cloneAttachments(attachments: readonly SessionDraftAttachment[]): SessionDraftAttachment[] {
  return attachments.map((attachment) => ({ ...attachment }));
}

function cloneState(state: CacheState): CacheState {
  return {
    generation: state.generation,
    attachments: cloneAttachments(state.attachments),
    persistenceFailed: state.persistenceFailed,
  };
}

function sameAttachmentTokens(
  left: readonly SessionDraftAttachment[],
  right: readonly SessionDraftAttachment[],
): boolean {
  return left.length === right.length
    && left.every((attachment, index) => attachment.token === right[index]?.token);
}

function parseRecord(
  raw: string | null,
  expectedScope: HomeIdentity | null,
): SessionDraftAttachmentsCacheRecord | null {
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as Partial<SessionDraftAttachmentsCacheRecord>;
    const generation = value.generation === undefined ? 0 : value.generation;
    if (
      value.version !== 1
      || typeof generation !== 'number'
      || !Number.isInteger(generation)
      || generation < 0
      || !Array.isArray(value.attachments)
      || !value.attachments.every(isAttachment)
    ) {
      return null;
    }
    if (expectedScope) {
      if (value.homeMark !== expectedScope.homeMark || value.principal !== expectedScope.principal) {
        return null;
      }
    } else if (value.homeMark !== undefined || value.principal !== undefined) {
      return null;
    }
    return {
      version: 1,
      generation,
      attachments: cloneAttachments(value.attachments),
      ...(expectedScope ? { homeMark: expectedScope.homeMark, principal: expectedScope.principal } : {}),
    };
  } catch {
    return null;
  }
}

export class SessionDraftAttachmentsCache {
  private readonly storage?: AttachmentsStorage;
  private readonly memory = new Map<string, CacheState>();
  // Set when the reader is forgotten: an upload that finishes afterwards must
  // not put its attachment back. Cleared once another reader is known.
  private sealed = false;
  // Generations restart from nothing when a discard removes the records. They
  // restart above every one already handed out, so a restore captured before the
  // discard can never match a generation of a later reader.
  private highest = 0;
  private floor = 0;

  constructor(storage?: AttachmentsStorage) {
    this.storage = storage;
  }

  private activeRemoteScope(): HomeIdentity | null {
    const confirmed = getConfirmedHomeIdentity();
    if (confirmed && confirmed.homeMark !== LOCAL_HOME_MARK) return confirmed;
    const display = parseOwnerKey(getLocalSnapshotPrincipal());
    if (display && display.homeMark !== LOCAL_HOME_MARK) return display;
    return null;
  }

  private writeScope(): { scope: HomeIdentity | null; blocked: boolean } {
    const confirmed = getConfirmedHomeIdentity();
    if (confirmed) {
      return { scope: confirmed.homeMark === LOCAL_HOME_MARK ? null : confirmed, blocked: false };
    }
    const display = parseOwnerKey(getLocalSnapshotPrincipal());
    if (display) {
      return { scope: display.homeMark === LOCAL_HOME_MARK ? null : display, blocked: false };
    }
    if (isRemoteHostContext()) {
      return { scope: null, blocked: true };
    }
    return { scope: null, blocked: false };
  }

  private memoryKey(sessionId: string, scope: HomeIdentity | null): string {
    return scope
      ? `${scope.homeMark}\u0000${scope.principal}\u0000${sessionId}`
      : sessionId;
  }

  private scopePrefix(scope: HomeIdentity): string {
    return `${SESSION_DRAFT_ATTACHMENTS_MARKED_PREFIX}${encodeURIComponent(scope.homeMark)}:${encodeURIComponent(scope.principal)}:`;
  }

  private key(sessionId: string, scope: HomeIdentity | null): string {
    if (scope) return `${this.scopePrefix(scope)}${encodeURIComponent(sessionId)}`;
    return `${SESSION_DRAFT_ATTACHMENTS_STORAGE_PREFIX}${encodeURIComponent(sessionId)}`;
  }

  read(sessionId: string): SessionDraftAttachment[] {
    return cloneAttachments(this.readState(sessionId).attachments);
  }

  /** Session IDs with locally staged draft attachments for the active home+person. */
  listNonEmptySessionIds(): string[] {
    if (this.sealed || isDocumentHomeMismatched()) return [];
    const remoteScope = this.activeRemoteScope();
    if (!remoteScope && isRemoteHostContext() && isLiveSessionConfirmed()) {
      return [];
    }
    const candidates = new Set<string>();
    const memPrefix = remoteScope ? `${remoteScope.homeMark}\u0000${remoteScope.principal}\u0000` : null;
    for (const key of this.memory.keys()) {
      if (memPrefix) {
        if (key.startsWith(memPrefix)) candidates.add(key.slice(memPrefix.length));
      } else if (!key.includes('\u0000')) {
        candidates.add(key);
      }
    }
    const target = getSafeLocalStorage(this.storage);
    if (target && typeof target.length === 'number' && typeof target.key === 'function') {
      try {
        const markedPrefix = remoteScope ? this.scopePrefix(remoteScope) : null;
        for (let i = 0; i < target.length; i += 1) {
          const key = target.key(i);
          if (!key) continue;
          if (markedPrefix && key.startsWith(markedPrefix)) {
            const encoded = key.slice(markedPrefix.length);
            if (encoded) candidates.add(decodeURIComponent(encoded));
          } else if (key.startsWith(SESSION_DRAFT_ATTACHMENTS_STORAGE_PREFIX)) {
            const encoded = key.slice(SESSION_DRAFT_ATTACHMENTS_STORAGE_PREFIX.length);
            if (encoded) candidates.add(decodeURIComponent(encoded));
          }
        }
      } catch {
        // Best-effort storage enumeration.
      }
    }
    const result: string[] = [];
    for (const sid of candidates) {
      if (this.read(sid).length > 0) result.push(sid);
    }
    return result;
  }

  write(sessionId: string, attachments: readonly SessionDraftAttachment[]): number {
    const next = cloneAttachments(attachments.filter(isAttachment));
    const current = this.readState(sessionId);
    const changed = !sameAttachmentTokens(current.attachments, next);
    if (!changed && !current.persistenceFailed) return current.generation;

    return this.persist(sessionId, {
      generation: changed ? current.generation + 1 : current.generation,
      attachments: next,
      persistenceFailed: false,
    });
  }

  clear(sessionId: string): number {
    const current = this.readState(sessionId);
    return this.persist(sessionId, {
      generation: current.generation + 1,
      attachments: [],
      persistenceFailed: false,
    });
  }

  writeIfGeneration(
    sessionId: string,
    expectedGeneration: number,
    attachments: readonly SessionDraftAttachment[],
  ): boolean {
    const current = this.readState(sessionId);
    if (current.generation !== expectedGeneration) return false;
    this.write(sessionId, attachments);
    return true;
  }

  /** Remove the departing owner's staged attachments (never deleting another
   *  home's marked v2 records) and refuse further writes until ``reopen``. */
  discardAll(departingOwnerKey?: string | null): void {
    this.sealed = true;
    this.floor = this.highest + 1;
    this.highest = this.floor;
    this.memory.clear();
    const target = getSafeLocalStorage(this.storage);
    if (!target) return;
    if (typeof target.length !== 'number' || typeof target.key !== 'function') return;
    const departingParsed = parseOwnerKey(departingOwnerKey);
    const activeScope = (departingParsed && departingParsed.homeMark !== LOCAL_HOME_MARK ? departingParsed : null)
      ?? this.activeRemoteScope();
    const markedPrefix = activeScope ? this.scopePrefix(activeScope) : null;
    try {
      const keys = Array.from({ length: target.length }, (_, index) => target.key!(index))
        .filter((key): key is string => {
          if (!key) return false;
          if (markedPrefix && key.startsWith(markedPrefix)) return true;
          return key.startsWith(SESSION_DRAFT_ATTACHMENTS_STORAGE_PREFIX);
        });
      for (const key of keys) target.removeItem(key);
    } catch {
      // Best-effort; the seal still refuses what a late writer would add.
    }
  }

  dropInMemoryForIdentityChange(): void {
    this.memory.clear();
  }

  /** When a pre-update unmarked draft's text is edited after the update, stamp
   *  any waiting v1 attachments for the same session to the live home+person
   *  so draft text and its attachments stay one unit. */
  stampLegacyIfPresent(
    sessionId: string,
    origin: HomeIdentity | null | undefined,
  ): void {
    if (this.sealed) return;
    if (!origin || origin.homeMark === LOCAL_HOME_MARK || !isValidHomeIdentity(origin)) return;
    const target = getSafeLocalStorage(this.storage);
    if (!target) return;
    try {
      const markedKey = this.key(sessionId, origin);
      if (parseRecord(target.getItem(markedKey), origin)) return;
      const legacyKey = this.key(sessionId, null);
      const legacy = parseRecord(target.getItem(legacyKey), null);
      if (!legacy) return;
      target.setItem(
        markedKey,
        JSON.stringify({
          version: 1,
          generation: legacy.generation,
          attachments: legacy.attachments,
          homeMark: origin.homeMark,
          principal: origin.principal,
        } satisfies SessionDraftAttachmentsCacheRecord),
      );
      // Remove legacy v1 ONLY after confirming the marked v2 record persisted.
      if (target.getItem(markedKey) !== null) {
        target.removeItem(legacyKey);
      }
      this.highest = Math.max(this.highest, legacy.generation);
      this.memory.set(this.memoryKey(sessionId, origin), {
        generation: legacy.generation,
        attachments: cloneAttachments(legacy.attachments),
        persistenceFailed: false,
      });
    } catch {
      // Under QuotaExceededError, preserve the existing legacy record intact.
    }
  }

  reopen(): void {
    this.sealed = false;
  }

  private readState(sessionId: string): CacheState {
    if (this.sealed || isDocumentHomeMismatched()) {
      return { generation: this.floor, attachments: [], persistenceFailed: false };
    }
    const remoteScope = this.activeRemoteScope();
    if (!remoteScope && isRemoteHostContext() && isLiveSessionConfirmed()) {
      return { generation: this.floor, attachments: [], persistenceFailed: false };
    }
    const memKey = this.memoryKey(sessionId, remoteScope);
    const remembered = this.memory.get(memKey);
    if (remembered?.persistenceFailed) return cloneState(remembered);

    const target = getSafeLocalStorage(this.storage);
    if (!target) {
      return remembered
        ? cloneState(remembered)
        : { generation: this.floor, attachments: [], persistenceFailed: true };
    }
    try {
      const primaryKey = this.key(sessionId, remoteScope);
      let record = parseRecord(target.getItem(primaryKey), remoteScope);
      if (!record && remoteScope) {
        record = parseRecord(target.getItem(this.key(sessionId, null)), null);
      }
      if (!record) {
        this.memory.delete(memKey);
        if (target.getItem(primaryKey) !== null) {
          try {
            target.removeItem(primaryKey);
          } catch {
            // Invalid storage is still treated as empty; cleanup is best effort.
          }
        }
        return { generation: this.floor, attachments: [], persistenceFailed: false };
      }
      this.highest = Math.max(this.highest, record.generation);
      const state = {
        generation: record.generation,
        attachments: record.attachments,
        persistenceFailed: false,
      };
      this.memory.set(memKey, state);
      return cloneState(state);
    } catch {
      return remembered
        ? cloneState(remembered)
        : { generation: this.floor, attachments: [], persistenceFailed: true };
    }
  }

  private persist(
    sessionId: string,
    state: CacheState,
  ): number {
    if (this.sealed) return state.generation;
    const { scope, blocked } = this.writeScope();
    if (blocked) return state.generation;
    this.highest = Math.max(this.highest, state.generation);
    const next = cloneState(state);
    const memKey = this.memoryKey(sessionId, scope);
    this.memory.set(memKey, next);
    // Before the first /api/session answer on a remote page, keep changes in
    // memory only so actions taken on a replayed page for another reader never
    // write to or overwrite that reader's localStorage keys.
    if (isRemoteHostContext() && !hasDocumentBeenAnswered()) {
      return next.generation;
    }
    const target = getSafeLocalStorage(this.storage);
    if (!target) {
      next.persistenceFailed = true;
      this.memory.set(memKey, next);
      return next.generation;
    }
    const key = this.key(sessionId, scope);
    const validScope = scope && isValidHomeIdentity(scope) ? scope : null;
    try {
      target.setItem(
        key,
        JSON.stringify({
          version: 1,
          generation: next.generation,
          attachments: next.attachments,
          ...(validScope ? { homeMark: validScope.homeMark, principal: validScope.principal } : {}),
        } satisfies SessionDraftAttachmentsCacheRecord),
      );
      // Any post-update write or clear on a remote home supersedes any old unmarked v1 key.
      if (validScope) {
        target.removeItem(this.key(sessionId, null));
      }
      next.persistenceFailed = false;
    } catch {
      if (next.attachments.length === 0) {
        try {
          target.removeItem(key);
          if (validScope) {
            target.removeItem(this.key(sessionId, null));
          }
          next.persistenceFailed = false;
        } catch {
          next.persistenceFailed = true;
        }
      } else {
        next.persistenceFailed = true;
        // The in-memory entry remains authoritative until a later write succeeds.
      }
    }
    this.memory.set(memKey, next);
    return next.generation;
  }
}

export const sessionDraftAttachmentsCache = new SessionDraftAttachmentsCache();
