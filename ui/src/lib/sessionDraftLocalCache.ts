import { readStoredDraft, storedDraft, type QuoteTarget } from './draftWithQuote';
import {
  getConfirmedHomeIdentity,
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

export type SessionDraftCacheRecord = {
  version: 1;
  text: string;
  serverUpdatedAt: string | null;
  dirty: boolean;
  mutationId: string;
  savedAt: number;
  rebaseOnConflict?: boolean;
  rebaseOnConflictServerText?: string;
  homeMark?: string;
  principal?: string;
};

type DraftStorage = Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>
  & Partial<Pick<Storage, 'key' | 'length'>>;
type CreateId = () => string;
type Now = () => number;

export const SESSION_DRAFT_STORAGE_PREFIX = 'avibe.session-draft.v1.';
export const SESSION_DRAFT_MUTATION_PREFIX = 'avibe.session-draft-mutation.v1.';
export const SESSION_DRAFT_INVALIDATION_PREFIX = 'avibe.session-draft-invalidation.v1.';
export const SESSION_DRAFT_MARKED_STORAGE_PREFIX = 'avibe.session-draft.v2.';
export const SESSION_DRAFT_MARKED_MUTATION_PREFIX = 'avibe.session-draft-mutation.v2.';
export const SESSION_DRAFT_MARKED_INVALIDATION_PREFIX = 'avibe.session-draft-invalidation.v2.';

const PREFIXES = {
  storage: [SESSION_DRAFT_STORAGE_PREFIX, SESSION_DRAFT_MARKED_STORAGE_PREFIX],
  mutation: [SESSION_DRAFT_MUTATION_PREFIX, SESSION_DRAFT_MARKED_MUTATION_PREFIX],
  invalidation: [SESSION_DRAFT_INVALIDATION_PREFIX, SESSION_DRAFT_MARKED_INVALIDATION_PREFIX],
} as const;

function defaultId(): string {
  return globalThis.crypto?.randomUUID?.()
    ?? `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

export function originOfDraftRecord(record: SessionDraftCacheRecord | null | undefined): HomeIdentity | null {
  return record && typeof record.homeMark === 'string' && record.homeMark && typeof record.principal === 'string' && record.principal
    ? { homeMark: record.homeMark, principal: record.principal }
    : null;
}

function parseRecord(raw: string | null): SessionDraftCacheRecord | null {
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as Partial<SessionDraftCacheRecord>;
    const hasHome = value.homeMark !== undefined;
    if (hasHome !== (value.principal !== undefined)) return null;
    if (hasHome && (typeof value.homeMark !== 'string' || !value.homeMark || typeof value.principal !== 'string' || !value.principal)) return null;
    if (
      value.version !== 1
      || typeof value.text !== 'string'
      || (value.serverUpdatedAt !== null && typeof value.serverUpdatedAt !== 'string')
      || typeof value.dirty !== 'boolean'
      || typeof value.mutationId !== 'string' || !value.mutationId
      || typeof value.savedAt !== 'number' || !Number.isFinite(value.savedAt)
      || (value.rebaseOnConflict !== undefined && typeof value.rebaseOnConflict !== 'boolean')
      || (value.rebaseOnConflictServerText !== undefined && (typeof value.rebaseOnConflictServerText !== 'string' || value.rebaseOnConflict !== true))
    ) {
      return null;
    }
    return readStoredDraft(value as SessionDraftCacheRecord & { quote?: QuoteTarget });
  } catch {
    return null;
  }
}

function recordMatchesScope(record: SessionDraftCacheRecord, scope: HomeIdentity | null): boolean {
  const origin = originOfDraftRecord(record);
  if (scope === null) return origin === null;
  return origin !== null && origin.homeMark === scope.homeMark && origin.principal === scope.principal;
}

export class SessionDraftLocalCache {
  private readonly storage?: DraftStorage;
  private readonly createId: CreateId;
  private readonly now: Now;
  private readonly memoryInvalidations = new Map<string, { token: string; persisted: boolean }>();

  constructor(storage?: DraftStorage, createId: CreateId = defaultId, now: Now = Date.now) {
    this.storage = storage;
    this.createId = createId;
    this.now = now;
  }

  private activeRemoteScope(): HomeIdentity | null {
    const confirmed = getConfirmedHomeIdentity();
    if (confirmed && confirmed.homeMark !== LOCAL_HOME_MARK) return confirmed;
    const display = parseOwnerKey(getLocalSnapshotPrincipal());
    return display && display.homeMark !== LOCAL_HOME_MARK ? display : null;
  }

  private writeScope(explicit?: HomeIdentity | null): { scope: HomeIdentity | null; blocked: boolean } {
    if (explicit !== undefined) {
      if (explicit === null) return { scope: null, blocked: false };
      if (!isValidHomeIdentity(explicit)) return { scope: null, blocked: true };
      return { scope: explicit.homeMark === LOCAL_HOME_MARK ? null : explicit, blocked: false };
    }
    const active = getConfirmedHomeIdentity() ?? parseOwnerKey(getLocalSnapshotPrincipal());
    if (active) return { scope: active.homeMark === LOCAL_HOME_MARK ? null : active, blocked: false };
    return { scope: null, blocked: isRemoteHostContext() };
  }

  private readForScope(target: DraftStorage, sessionId: string, scope: HomeIdentity | null): SessionDraftCacheRecord | null {
    const dirty = this.readDirtyMutations(target, sessionId, scope);
    const stored = this.readRecord(target, this.key(sessionId, scope), scope);
    if (stored?.dirty) dirty.push(stored);
    return dirty.length
      ? dirty.reduce((latest, record) => (this.compareMutationOrder(record, latest) > 0 ? record : latest))
      : stored;
  }

  read(sessionId: string): SessionDraftCacheRecord | null {
    if (isDocumentHomeMismatched()) return null;
    const target = getSafeLocalStorage(this.storage);
    if (!target) return null;
    try {
      const remoteScope = this.activeRemoteScope();
      if (remoteScope) {
        return this.readForScope(target, sessionId, remoteScope) ?? this.readForScope(target, sessionId, null);
      }
      if (isRemoteHostContext() && isLiveSessionConfirmed()) return null;
      return this.readForScope(target, sessionId, null);
    } catch {
      return null;
    }
  }

  /** Remove superseded v1 keys only after the replacement marked v2 mutation persisted. */
  clearLegacySessionIfPersisted(
    sessionId: string,
    mutationId: string,
    origin: HomeIdentity | null | undefined,
  ): void {
    if (!origin || origin.homeMark === LOCAL_HOME_MARK) return;
    const target = getSafeLocalStorage(this.storage);
    if (!target) return;
    try {
      if (!target.getItem(this.mutationKey(sessionId, mutationId, origin))) return;
      target.removeItem(this.key(sessionId, null));
      const mutPrefix = this.mutationPrefix(sessionId, null);
      for (const key of this.keys(target)) {
        if (key.startsWith(mutPrefix)) target.removeItem(key);
      }
    } catch {
      // Best-effort cleanup.
    }
  }

  listNonEmptySessionIds(): string[] {
    const target = getSafeLocalStorage(this.storage);
    if (!target) return [];
    const remoteScope = this.activeRemoteScope();
    if (!remoteScope && isRemoteHostContext()) return [];
    const candidates = new Set<string>();
    try {
      const keys = this.keys(target);
      if (remoteScope) this.collectSessions(target, keys, remoteScope, false, candidates);
      this.collectSessions(target, keys, null, false, candidates);
    } catch {
      return [];
    }
    return [...candidates].filter((sid) => (this.read(sid)?.text ?? '').trim().length > 0);
  }

  readInvalidation(sessionId: string): string | null {
    const memKey = this.invalidationKey(sessionId, this.activeRemoteScope());
    const memory = this.memoryInvalidations.get(memKey);
    if (memory && !memory.persisted) return memory.token;
    const target = getSafeLocalStorage(this.storage);
    if (!target) return memory?.token ?? null;
    try {
      return target.getItem(memKey) || memory?.token || null;
    } catch {
      return memory?.token ?? null;
    }
  }

  invalidate(sessionId: string): string {
    const memKey = this.invalidationKey(sessionId, this.activeRemoteScope());
    const token = this.createId();
    let persisted = false;
    try {
      const target = getSafeLocalStorage(this.storage);
      target?.setItem(memKey, token);
      persisted = Boolean(target);
    } catch {
      // Recorded below so this token remains newer than stale stored state.
    }
    this.memoryInvalidations.set(memKey, { token, persisted });
    return token;
  }

  dirtySessionIds(): string[] {
    const target = getSafeLocalStorage(this.storage);
    if (!target || typeof target.length !== 'number' || typeof target.key !== 'function') return [];
    const remoteScope = this.activeRemoteScope();
    if (!remoteScope && isRemoteHostContext()) return [];
    const sessionIds = new Set<string>();
    try {
      const keys = this.keys(target);
      if (remoteScope) this.collectSessions(target, keys, remoteScope, true, sessionIds);
      this.collectSessions(target, keys, null, true, sessionIds);
    } catch {
      return [];
    }
    return [...sessionIds];
  }

  writeDirty(
    sessionId: string,
    text: string,
    serverUpdatedAt: string | null,
    previousMutationId?: string,
    rebaseOnConflict = false,
    rebaseOnConflictServerText?: string,
    originOverride?: HomeIdentity | null,
    memoryOnly = false,
  ): SessionDraftCacheRecord {
    const { scope, blocked } = this.writeScope(originOverride);
    const record: SessionDraftCacheRecord = {
      version: 1,
      text,
      serverUpdatedAt,
      dirty: true,
      mutationId: this.createId(),
      savedAt: this.now(),
      ...(rebaseOnConflict ? { rebaseOnConflict: true } : {}),
      ...(rebaseOnConflict && rebaseOnConflictServerText !== undefined ? { rebaseOnConflictServerText } : {}),
      ...(scope ? { homeMark: scope.homeMark, principal: scope.principal } : {}),
    };
    if (blocked || memoryOnly) return record;
    try {
      const target = getSafeLocalStorage(this.storage);
      target?.setItem(this.mutationKey(sessionId, record.mutationId, scope), JSON.stringify(storedDraft(record)));
      if (target && previousMutationId) target.removeItem(this.mutationKey(sessionId, previousMutationId, scope));
    } catch {
      // In-memory persistence still protects this tab when storage is unavailable.
    }
    return record;
  }

  writeClean(
    sessionId: string,
    text: string,
    serverUpdatedAt: string | null,
    originOverride?: HomeIdentity | null,
  ): SessionDraftCacheRecord | null {
    const { scope, blocked } = this.writeScope(originOverride);
    if (blocked) return null;
    if (!text) {
      try { getSafeLocalStorage(this.storage)?.removeItem(this.key(sessionId, scope)); } catch { /* best-effort */ }
      return null;
    }
    return this.write(sessionId, {
      version: 1,
      text,
      serverUpdatedAt,
      dirty: false,
      mutationId: this.createId(),
      savedAt: this.now(),
      ...(scope ? { homeMark: scope.homeMark, principal: scope.principal } : {}),
    }, scope);
  }

  private patchDirty(
    sessionId: string,
    mutationId: string,
    originOverride: HomeIdentity | null | undefined,
    patch: (record: SessionDraftCacheRecord) => SessionDraftCacheRecord,
  ): void {
    const target = getSafeLocalStorage(this.storage);
    if (!target) return;
    const { scope, blocked } = this.writeScope(originOverride);
    if (blocked) return;
    try {
      for (const candidateKey of [this.mutationKey(sessionId, mutationId, scope), this.key(sessionId, scope)]) {
        const existing = this.readRecord(target, candidateKey, scope);
        if (existing?.dirty && existing.mutationId === mutationId) {
          target.setItem(candidateKey, JSON.stringify(storedDraft(patch(existing))));
          return;
        }
      }
    } catch {
      // Best-effort cache metadata; live in-memory entry remains authoritative.
    }
  }

  rebaseDirty(
    sessionId: string,
    mutationId: string,
    serverUpdatedAt: string | null,
    rebaseOnConflict = false,
    rebaseOnConflictServerText?: string,
    originOverride?: HomeIdentity | null,
  ): void {
    this.patchDirty(sessionId, mutationId, originOverride, (record) => ({
      ...record,
      serverUpdatedAt,
      rebaseOnConflict: rebaseOnConflict || undefined,
      rebaseOnConflictServerText: rebaseOnConflict ? rebaseOnConflictServerText : undefined,
    }));
  }

  markRebaseOnConflict(
    sessionId: string,
    mutationId: string,
    serverText?: string,
    originOverride?: HomeIdentity | null,
  ): void {
    this.patchDirty(sessionId, mutationId, originOverride, (record) => ({
      ...record,
      rebaseOnConflict: true,
      rebaseOnConflictServerText: serverText,
    }));
  }

  acknowledge(
    sessionId: string,
    mutationId: string,
    text: string,
    serverUpdatedAt: string | null,
    originOverride?: HomeIdentity | null,
  ): void {
    const target = getSafeLocalStorage(this.storage);
    if (!target) return;
    const { scope, blocked } = this.writeScope(originOverride);
    if (blocked) return;
    try {
      const mutationKey = this.mutationKey(sessionId, mutationId, scope);
      const mutation = this.readRecord(target, mutationKey, scope);
      if (mutation?.dirty && mutation.mutationId === mutationId) {
        this.retireMutationsBefore(target, sessionId, mutation, scope);
        target.removeItem(mutationKey);
        if (!text) { target.removeItem(this.key(sessionId, scope)); return; }
        this.write(sessionId, { ...mutation, text, serverUpdatedAt, dirty: false, savedAt: this.now(), rebaseOnConflict: undefined, rebaseOnConflictServerText: undefined }, scope);
        return;
      }
      const legacy = this.readRecord(target, this.key(sessionId, scope), scope);
      if (!legacy || legacy.mutationId !== mutationId) return;
      if (!text) { target.removeItem(this.key(sessionId, scope)); return; }
      this.write(sessionId, { ...legacy, text, serverUpdatedAt, dirty: false, savedAt: this.now(), rebaseOnConflict: undefined, rebaseOnConflictServerText: undefined }, scope);
    } catch {
      // Cloud acknowledgement succeeded; blocked cache is non-fatal.
    }
  }

  clear(sessionId: string, originOverride?: HomeIdentity | null): void {
    try {
      const target = getSafeLocalStorage(this.storage);
      if (!target) return;
      const scope = originOverride !== undefined
        ? (originOverride && originOverride.homeMark !== LOCAL_HOME_MARK ? originOverride : null)
        : this.activeRemoteScope();
      target.removeItem(this.key(sessionId, scope));
      const mutPrefix = this.mutationPrefix(sessionId, scope);
      for (const key of this.keys(target)) {
        if (key.startsWith(mutPrefix)) target.removeItem(key);
      }
    } catch {
      // Best-effort when storage is blocked or full.
    }
  }

  /** Remove every draft of the departing reader on sign-out without touching other homes. */
  clearAll(departingOwner?: string | null): void {
    this.memoryInvalidations.clear();
    try {
      const target = getSafeLocalStorage(this.storage);
      if (!target) return;
      const parsedDeparting = parseOwnerKey(departingOwner);
      const remoteScope = (parsedDeparting && parsedDeparting.homeMark !== LOCAL_HOME_MARK ? parsedDeparting : null)
        ?? this.activeRemoteScope();
      const markedPrefixes = remoteScope
        ? (['storage', 'mutation', 'invalidation'] as const).map((kind) => this.prefixFor(kind, remoteScope))
        : [];
      for (const key of this.keys(target)) {
        if (
          key.startsWith(SESSION_DRAFT_STORAGE_PREFIX)
          || key.startsWith(SESSION_DRAFT_MUTATION_PREFIX)
          || key.startsWith(SESSION_DRAFT_INVALIDATION_PREFIX)
          || markedPrefixes.some((prefix) => key.startsWith(prefix))
        ) {
          target.removeItem(key);
        }
      }
    } catch {
      // Best-effort cleanup.
    }
  }

  private prefixFor(kind: keyof typeof PREFIXES, scope: HomeIdentity | null): string {
    if (!scope) return PREFIXES[kind][0];
    return `${PREFIXES[kind][1]}${encodeURIComponent(scope.homeMark)}:${encodeURIComponent(scope.principal)}:`;
  }

  private write(sessionId: string, record: SessionDraftCacheRecord, scope: HomeIdentity | null): SessionDraftCacheRecord {
    try { getSafeLocalStorage(this.storage)?.setItem(this.key(sessionId, scope), JSON.stringify(storedDraft(record))); } catch { /* best-effort */ }
    return record;
  }

  private key(sessionId: string, scope: HomeIdentity | null): string {
    return `${this.prefixFor('storage', scope)}${encodeURIComponent(sessionId)}`;
  }

  private mutationPrefix(sessionId: string, scope: HomeIdentity | null): string {
    return `${this.prefixFor('mutation', scope)}${encodeURIComponent(sessionId)}:`;
  }

  private mutationKey(sessionId: string, mutationId: string, scope: HomeIdentity | null): string {
    return `${this.mutationPrefix(sessionId, scope)}${encodeURIComponent(mutationId)}`;
  }

  private invalidationKey(sessionId: string, scope: HomeIdentity | null): string {
    return `${this.prefixFor('invalidation', scope)}${encodeURIComponent(sessionId)}`;
  }

  private collectSessions(
    target: DraftStorage,
    keys: string[],
    scope: HomeIdentity | null,
    dirtyOnly: boolean,
    out: Set<string>,
  ): void {
    const storagePrefix = this.prefixFor('storage', scope);
    const mutPrefix = this.prefixFor('mutation', scope);
    for (const key of keys) {
      let encoded: string | null = null;
      if (key.startsWith(mutPrefix)) {
        const sep = key.indexOf(':', mutPrefix.length);
        if (sep > mutPrefix.length) encoded = key.slice(mutPrefix.length, sep);
      } else if (key.startsWith(storagePrefix)) {
        encoded = key.slice(storagePrefix.length) || null;
      }
      if (!encoded) continue;
      if (dirtyOnly && !this.readRecord(target, key, scope)?.dirty) continue;
      try { out.add(decodeURIComponent(encoded)); } catch { /* ignore malformed */ }
    }
  }

  private keys(target: DraftStorage): string[] {
    if (typeof target.length !== 'number' || typeof target.key !== 'function') return [];
    return Array.from({ length: target.length }, (_, i) => target.key!(i)).filter((k): k is string => Boolean(k));
  }

  private readRecord(target: DraftStorage, key: string, scope: HomeIdentity | null): SessionDraftCacheRecord | null {
    const raw = target.getItem(key);
    const record = parseRecord(raw);
    if (raw && !record) { target.removeItem(key); return null; }
    return record && recordMatchesScope(record, scope) ? record : null;
  }

  private readDirtyMutations(target: DraftStorage, sessionId: string, scope: HomeIdentity | null): SessionDraftCacheRecord[] {
    const prefix = this.mutationPrefix(sessionId, scope);
    return this.keys(target)
      .filter((k) => k.startsWith(prefix))
      .map((k) => this.readRecord(target, k, scope))
      .filter((r): r is SessionDraftCacheRecord => Boolean(r?.dirty));
  }

  private compareMutationOrder(left: SessionDraftCacheRecord, right: SessionDraftCacheRecord): number {
    if (left.savedAt !== right.savedAt) return left.savedAt - right.savedAt;
    return left.mutationId === right.mutationId ? 0 : (left.mutationId > right.mutationId ? 1 : -1);
  }

  private retireMutationsBefore(
    target: DraftStorage,
    sessionId: string,
    acknowledged: SessionDraftCacheRecord,
    scope: HomeIdentity | null,
  ): void {
    const prefix = this.mutationPrefix(sessionId, scope);
    for (const key of this.keys(target)) {
      if (!key.startsWith(prefix)) continue;
      const record = this.readRecord(target, key, scope);
      if (record?.dirty && this.compareMutationOrder(record, acknowledged) < 0) target.removeItem(key);
    }
  }
}
