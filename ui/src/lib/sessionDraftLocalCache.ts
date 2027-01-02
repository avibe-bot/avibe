import { readStoredDraft, storedDraft, type QuoteTarget } from './draftWithQuote';
import {
  getConfirmedHomeIdentity,
  isDocumentHomeMismatched,
  isLiveSessionConfirmed,
  isRemoteHostContext,
  isValidHomeIdentity,
  LOCAL_HOME_MARK,
  parseOwnerKey,
  unmarkedWorkDisposition,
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
  /** Fixed-label digest of the Avibe home this draft was written for (absent on legacy unmarked/local records). */
  homeMark?: string;
  /** Reader principal this draft was written for (absent on legacy unmarked/local records). */
  principal?: string;
};

type DraftStorage = Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>
  & Partial<Pick<Storage, 'key' | 'length'>>;
type CreateId = () => string;
type Now = () => number;

// Legacy v1 prefixes (unmarked pre-update work, and unchanged 127.0.0.1 loopback drafts).
export const SESSION_DRAFT_STORAGE_PREFIX = 'avibe.session-draft.v1.';
export const SESSION_DRAFT_MUTATION_PREFIX = 'avibe.session-draft-mutation.v1.';
export const SESSION_DRAFT_INVALIDATION_PREFIX = 'avibe.session-draft-invalidation.v1.';

// Marked v2 prefixes for remote home+person-bound drafts. Every prefix still starts with
// ``avibe.session-draft`` so Desktop WebView carry-over (UNSENT) preserves them unchanged.
export const SESSION_DRAFT_MARKED_STORAGE_PREFIX = 'avibe.session-draft.v2.';
export const SESSION_DRAFT_MARKED_MUTATION_PREFIX = 'avibe.session-draft-mutation.v2.';
export const SESSION_DRAFT_MARKED_INVALIDATION_PREFIX = 'avibe.session-draft-invalidation.v2.';

function defaultId(): string {
  return globalThis.crypto?.randomUUID?.()
    ?? `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

export function originOfDraftRecord(record: SessionDraftCacheRecord | null | undefined): HomeIdentity | null {
  if (!record) return null;
  if (typeof record.homeMark === 'string' && record.homeMark && typeof record.principal === 'string' && record.principal) {
    return { homeMark: record.homeMark, principal: record.principal };
  }
  return null;
}

function parseRecord(raw: string | null): SessionDraftCacheRecord | null {
  if (!raw) return null;
  try {
    const value = JSON.parse(raw) as Partial<SessionDraftCacheRecord>;
    const hasHome = value.homeMark !== undefined;
    const hasPrincipal = value.principal !== undefined;
    // Either BOTH provenance fields are present non-empty strings (marked) or BOTH are absent (legacy).
    if (hasHome !== hasPrincipal) return null;
    if (hasHome && (typeof value.homeMark !== 'string' || !value.homeMark)) return null;
    if (hasPrincipal && (typeof value.principal !== 'string' || !value.principal)) return null;
    if (
      value.version !== 1
      || typeof value.text !== 'string'
      || (value.serverUpdatedAt !== null && typeof value.serverUpdatedAt !== 'string')
      || typeof value.dirty !== 'boolean'
      || typeof value.mutationId !== 'string'
      || !value.mutationId
      || typeof value.savedAt !== 'number'
      || !Number.isFinite(value.savedAt)
      || (value.rebaseOnConflict !== undefined && typeof value.rebaseOnConflict !== 'boolean')
      || (
        value.rebaseOnConflictServerText !== undefined
        && (
          typeof value.rebaseOnConflictServerText !== 'string'
          || value.rebaseOnConflict !== true
        )
      )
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

  constructor(
    storage?: DraftStorage,
    createId: CreateId = defaultId,
    now: Now = Date.now,
  ) {
    this.storage = storage;
    this.createId = createId;
    this.now = now;
  }

  /** Active remote home+person scope (confirmed or early-vetoed display owner), or null for loopback/unknown. */
  private activeRemoteScope(): HomeIdentity | null {
    const confirmed = getConfirmedHomeIdentity();
    if (confirmed && confirmed.homeMark !== LOCAL_HOME_MARK) return confirmed;
    const display = parseOwnerKey(getLocalSnapshotPrincipal());
    if (display && display.homeMark !== LOCAL_HOME_MARK) return display;
    return null;
  }

  /** Scope for writing new drafts: uses a confirmed identity, a verified v3
   *  display owner (matching the document home mark), or loopback. */
  private writeScope(explicit?: HomeIdentity | null): { scope: HomeIdentity | null; blocked: boolean } {
    if (explicit !== undefined) {
      if (explicit === null) return { scope: null, blocked: false };
      if (!isValidHomeIdentity(explicit)) return { scope: null, blocked: true };
      return { scope: explicit.homeMark === LOCAL_HOME_MARK ? null : explicit, blocked: false };
    }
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

  private legacyFallbackAllowed(): boolean {
    return unmarkedWorkDisposition() === 'legacy-passthrough';
  }

  private readForScope(target: DraftStorage, sessionId: string, scope: HomeIdentity | null): SessionDraftCacheRecord | null {
    const dirty = this.readDirtyMutations(target, sessionId, scope);
    const stored = this.readRecord(target, this.key(sessionId, scope), scope);
    if (stored?.dirty) dirty.push(stored); // Legacy single-record cache.
    if (dirty.length) {
      return dirty.reduce((latest, record) => (
        this.compareMutationOrder(record, latest) > 0
          ? record
          : latest
      ));
    }
    return stored;
  }

  read(sessionId: string): SessionDraftCacheRecord | null {
    if (isDocumentHomeMismatched()) return null;
    const target = getSafeLocalStorage(this.storage);
    if (!target) return null;
    try {
      const remoteScope = this.activeRemoteScope();
      if (remoteScope) {
        const marked = this.readForScope(target, sessionId, remoteScope);
        if (marked) return marked;
        return this.legacyFallbackAllowed() ? this.readForScope(target, sessionId, null) : null;
      }
      if (isRemoteHostContext()) {
        // Before live /api/session has answered, read pre-update / local v1 drafts
        // on every address (including LAN addresses without a named person and the
        // first load after update) so an empty server draft cannot overwrite unsaved words.
        if (!isLiveSessionConfirmed() && this.legacyFallbackAllowed()) {
          return this.readForScope(target, sessionId, null);
        }
        return null;
      }
      return this.readForScope(target, sessionId, null);
    } catch {
      return null;
    }
  }

  /** Remove any superseded pre-update v1 keys for ``sessionId`` ONLY after
   *  confirming the replacement marked v2 mutation actually persisted in
   *  storage (protecting unsaved words when localStorage hits quota).
   *  Returns true once legacy keys have been retired (or no upgrade applied),
   *  and false when retirement must be retried on a later persisted write. */
  clearLegacySessionIfPersisted(
    sessionId: string,
    mutationId: string,
    origin: HomeIdentity | null | undefined,
  ): boolean {
    if (!origin || origin.homeMark === LOCAL_HOME_MARK) return true;
    const target = getSafeLocalStorage(this.storage);
    if (!target) return false;
    try {
      const replacement = target.getItem(this.mutationKey(sessionId, mutationId, origin));
      if (!replacement) return false;
      target.removeItem(this.key(sessionId, null));
      const mutPrefix = this.mutationPrefix(sessionId, null);
      for (const key of this.keys(target)) {
        if (key.startsWith(mutPrefix)) target.removeItem(key);
      }
      return true;
    } catch {
      return false;
    }
  }

  /** Remove superseded pre-update v1 keys for ``sessionId`` once the server
   *  has durably acknowledged the migrated draft (freeing quota even if
   *  localStorage rejected the earlier v2 dirty write). */
  retireLegacySession(
    sessionId: string,
    origin: HomeIdentity | null | undefined,
  ): void {
    if (!origin || origin.homeMark === LOCAL_HOME_MARK) return;
    const target = getSafeLocalStorage(this.storage);
    if (!target) return;
    try {
      target.removeItem(this.key(sessionId, null));
      const mutPrefix = this.mutationPrefix(sessionId, null);
      for (const key of this.keys(target)) {
        if (key.startsWith(mutPrefix)) target.removeItem(key);
      }
    } catch {
      // Best-effort cleanup.
    }
  }

  /** Session IDs in local storage whose latest cached draft is non-empty for the active home+person. */
  listNonEmptySessionIds(): string[] {
    const target = getSafeLocalStorage(this.storage);
    if (!target) return [];
    const remoteScope = this.activeRemoteScope();
    if (!remoteScope && isRemoteHostContext()) return [];
    const candidates = new Set<string>();
    try {
      const keys = this.keys(target);
      if (remoteScope) {
        this.collectSessionIds(keys, remoteScope, candidates);
        if (this.legacyFallbackAllowed()) this.collectSessionIds(keys, null, candidates);
      } else {
        this.collectSessionIds(keys, null, candidates);
      }
    } catch {
      return [];
    }
    const result: string[] = [];
    for (const sessionId of candidates) {
      if ((this.read(sessionId)?.text ?? '').trim().length > 0) {
        result.push(sessionId);
      }
    }
    return result;
  }

  readInvalidation(sessionId: string): string | null {
    const remoteScope = this.activeRemoteScope();
    const memKey = this.invalidationKey(sessionId, remoteScope);
    const memory = this.memoryInvalidations.get(memKey);
    if (memory && !memory.persisted) return memory.token;
    const target = getSafeLocalStorage(this.storage);
    if (!target) return memory?.token ?? null;
    try {
      const stored = target.getItem(memKey);
      return stored || memory?.token || null;
    } catch {
      return memory?.token ?? null;
    }
  }

  invalidate(sessionId: string): string {
    const remoteScope = this.activeRemoteScope();
    const memKey = this.invalidationKey(sessionId, remoteScope);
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
      if (remoteScope) {
        this.collectDirtySessionIds(target, keys, remoteScope, sessionIds);
        if (this.legacyFallbackAllowed()) this.collectDirtySessionIds(target, keys, null, sessionIds);
      } else {
        this.collectDirtySessionIds(target, keys, null, sessionIds);
      }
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
      ...(rebaseOnConflict && rebaseOnConflictServerText !== undefined
        ? { rebaseOnConflictServerText }
        : {}),
      ...(scope ? { homeMark: scope.homeMark, principal: scope.principal } : {}),
    };
    if (blocked) return record;
    try {
      const target = getSafeLocalStorage(this.storage);
      target?.setItem(this.mutationKey(sessionId, record.mutationId, scope), JSON.stringify(storedDraft(record)));
      if (target && previousMutationId) {
        target.removeItem(this.mutationKey(sessionId, previousMutationId, scope));
      }
    } catch {
      // The in-memory persistence layer still protects this tab when storage is unavailable.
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
      try {
        getSafeLocalStorage(this.storage)?.removeItem(this.key(sessionId, scope));
      } catch {
        // Concurrent dirty mutations use separate keys and remain recoverable.
      }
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

  rebaseDirty(
    sessionId: string,
    mutationId: string,
    serverUpdatedAt: string | null,
    rebaseOnConflict = false,
    rebaseOnConflictServerText?: string,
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
        target.setItem(mutationKey, JSON.stringify(storedDraft({
          ...mutation,
          serverUpdatedAt,
          rebaseOnConflict: rebaseOnConflict || undefined,
          rebaseOnConflictServerText: rebaseOnConflict
            ? rebaseOnConflictServerText
            : undefined,
        })));
        return;
      }
      const legacy = this.readRecord(target, this.key(sessionId, scope), scope);
      if (!legacy?.dirty || legacy.mutationId !== mutationId) return;
      target.setItem(this.key(sessionId, scope), JSON.stringify(storedDraft({
        ...legacy,
        serverUpdatedAt,
        rebaseOnConflict: rebaseOnConflict || undefined,
        rebaseOnConflictServerText: rebaseOnConflict
          ? rebaseOnConflictServerText
          : undefined,
      })));
    } catch {
      // Best-effort cache metadata; the live in-memory entry remains authoritative.
    }
  }

  markRebaseOnConflict(
    sessionId: string,
    mutationId: string,
    serverText?: string,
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
        target.setItem(mutationKey, JSON.stringify(storedDraft({
          ...mutation,
          rebaseOnConflict: true,
          rebaseOnConflictServerText: serverText,
        })));
        return;
      }
      const legacy = this.readRecord(target, this.key(sessionId, scope), scope);
      if (!legacy?.dirty || legacy.mutationId !== mutationId) return;
      target.setItem(this.key(sessionId, scope), JSON.stringify(storedDraft({
        ...legacy,
        rebaseOnConflict: true,
        rebaseOnConflictServerText: serverText,
      })));
    } catch {
      // The live entry still carries the recovery marker in this tab.
    }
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
        if (!text) {
          target.removeItem(this.key(sessionId, scope));
          return;
        }
        this.write(sessionId, {
          ...mutation,
          text,
          serverUpdatedAt,
          dirty: false,
          savedAt: this.now(),
          rebaseOnConflict: undefined,
          rebaseOnConflictServerText: undefined,
        }, scope);
        return;
      }

      const legacy = this.readRecord(target, this.key(sessionId, scope), scope);
      if (!legacy || legacy.mutationId !== mutationId) return;
      if (!text) {
        target.removeItem(this.key(sessionId, scope));
        return;
      }
      this.write(sessionId, {
        ...legacy,
        text,
        serverUpdatedAt,
        dirty: false,
        savedAt: this.now(),
        rebaseOnConflict: undefined,
        rebaseOnConflictServerText: undefined,
      }, scope);
    } catch {
      // The cloud acknowledgement succeeded; a blocked cache is non-fatal.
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
      // Draft caching is best-effort when storage is blocked or full.
    }
  }

  /** Remove every draft record of the active/departing reader being forgotten (explicit sign-out/revocation).
   *  Never removes marked records belonging to a different home. */
  clearAll(departingOwner?: string | null): void {
    this.memoryInvalidations.clear();
    try {
      const target = getSafeLocalStorage(this.storage);
      if (!target) return;
      const parsedDeparting = parseOwnerKey(departingOwner);
      const remoteScope = (parsedDeparting && parsedDeparting.homeMark !== LOCAL_HOME_MARK ? parsedDeparting : null)
        ?? this.activeRemoteScope();
      const scopePrefix = remoteScope ? this.scopeSegment(remoteScope) : null;
      for (const key of this.keys(target)) {
        if (
          key.startsWith(SESSION_DRAFT_STORAGE_PREFIX)
          || key.startsWith(SESSION_DRAFT_MUTATION_PREFIX)
          || key.startsWith(SESSION_DRAFT_INVALIDATION_PREFIX)
        ) {
          // Only clear legacy unmarked v1 keys when not quarantined.
          if (!remoteScope || this.legacyFallbackAllowed()) {
            target.removeItem(key);
          }
          continue;
        }
        if (
          scopePrefix
          && (
            key.startsWith(`${SESSION_DRAFT_MARKED_STORAGE_PREFIX}${scopePrefix}`)
            || key.startsWith(`${SESSION_DRAFT_MARKED_MUTATION_PREFIX}${scopePrefix}`)
            || key.startsWith(`${SESSION_DRAFT_MARKED_INVALIDATION_PREFIX}${scopePrefix}`)
          )
        ) {
          target.removeItem(key);
        }
      }
    } catch {
      // Best-effort, like every other operation on this cache.
    }
  }

  private scopeSegment(scope: HomeIdentity): string {
    return `${encodeURIComponent(scope.homeMark)}:${encodeURIComponent(scope.principal)}:`;
  }

  private write(
    sessionId: string,
    record: SessionDraftCacheRecord,
    scope: HomeIdentity | null,
  ): SessionDraftCacheRecord {
    try {
      getSafeLocalStorage(this.storage)?.setItem(this.key(sessionId, scope), JSON.stringify(storedDraft(record)));
    } catch {
      // The in-memory persistence layer still protects this tab when storage is unavailable.
    }
    return record;
  }

  private key(sessionId: string, scope: HomeIdentity | null): string {
    if (scope) {
      return `${SESSION_DRAFT_MARKED_STORAGE_PREFIX}${this.scopeSegment(scope)}${encodeURIComponent(sessionId)}`;
    }
    return `${SESSION_DRAFT_STORAGE_PREFIX}${encodeURIComponent(sessionId)}`;
  }

  private mutationPrefix(sessionId: string, scope: HomeIdentity | null): string {
    if (scope) {
      return `${SESSION_DRAFT_MARKED_MUTATION_PREFIX}${this.scopeSegment(scope)}${encodeURIComponent(sessionId)}:`;
    }
    return `${SESSION_DRAFT_MUTATION_PREFIX}${encodeURIComponent(sessionId)}:`;
  }

  private mutationKey(sessionId: string, mutationId: string, scope: HomeIdentity | null): string {
    return `${this.mutationPrefix(sessionId, scope)}${encodeURIComponent(mutationId)}`;
  }

  private invalidationKey(sessionId: string, scope: HomeIdentity | null): string {
    if (scope) {
      return `${SESSION_DRAFT_MARKED_INVALIDATION_PREFIX}${this.scopeSegment(scope)}${encodeURIComponent(sessionId)}`;
    }
    return `${SESSION_DRAFT_INVALIDATION_PREFIX}${encodeURIComponent(sessionId)}`;
  }

  private collectSessionIds(keys: string[], scope: HomeIdentity | null, out: Set<string>): void {
    const storagePrefix = scope
      ? `${SESSION_DRAFT_MARKED_STORAGE_PREFIX}${this.scopeSegment(scope)}`
      : SESSION_DRAFT_STORAGE_PREFIX;
    const mutPrefix = scope
      ? `${SESSION_DRAFT_MARKED_MUTATION_PREFIX}${this.scopeSegment(scope)}`
      : SESSION_DRAFT_MUTATION_PREFIX;
    for (const key of keys) {
      if (key.startsWith(storagePrefix)) {
        const encoded = key.slice(storagePrefix.length);
        if (encoded) {
          try { out.add(decodeURIComponent(encoded)); } catch { /* ignore malformed */ }
        }
      } else if (key.startsWith(mutPrefix)) {
        const rest = key.slice(mutPrefix.length);
        const sep = rest.indexOf(':');
        if (sep > 0) {
          try { out.add(decodeURIComponent(rest.slice(0, sep))); } catch { /* ignore malformed */ }
        }
      }
    }
  }

  private collectDirtySessionIds(
    target: DraftStorage,
    keys: string[],
    scope: HomeIdentity | null,
    out: Set<string>,
  ): void {
    const storagePrefix = scope
      ? `${SESSION_DRAFT_MARKED_STORAGE_PREFIX}${this.scopeSegment(scope)}`
      : SESSION_DRAFT_STORAGE_PREFIX;
    const mutPrefix = scope
      ? `${SESSION_DRAFT_MARKED_MUTATION_PREFIX}${this.scopeSegment(scope)}`
      : SESSION_DRAFT_MUTATION_PREFIX;
    for (const key of keys) {
      if (key.startsWith(mutPrefix)) {
        const separator = key.indexOf(':', mutPrefix.length);
        if (separator < 0) continue;
        const record = this.readRecord(target, key, scope);
        if (!record?.dirty) continue;
        try {
          out.add(decodeURIComponent(key.slice(mutPrefix.length, separator)));
        } catch {
          // Ignore malformed keys that were not written by this cache.
        }
        continue;
      }
      if (!key.startsWith(storagePrefix)) continue;
      const record = this.readRecord(target, key, scope);
      if (!record?.dirty) continue;
      try {
        out.add(decodeURIComponent(key.slice(storagePrefix.length)));
      } catch {
        // Ignore malformed keys that were not written by this cache.
      }
    }
  }

  private keys(target: DraftStorage): string[] {
    if (typeof target.length !== 'number' || typeof target.key !== 'function') return [];
    return Array.from({ length: target.length }, (_, index) => target.key!(index))
      .filter((key): key is string => Boolean(key));
  }

  private readRecord(
    target: DraftStorage,
    key: string,
    scope: HomeIdentity | null,
  ): SessionDraftCacheRecord | null {
    const raw = target.getItem(key);
    const record = parseRecord(raw);
    if (raw && !record) {
      target.removeItem(key);
      return null;
    }
    if (!record) return null;
    if (!recordMatchesScope(record, scope)) return null;
    return record;
  }

  private readDirtyMutations(
    target: DraftStorage,
    sessionId: string,
    scope: HomeIdentity | null,
  ): SessionDraftCacheRecord[] {
    const prefix = this.mutationPrefix(sessionId, scope);
    return this.keys(target)
      .filter((key) => key.startsWith(prefix))
      .map((key) => this.readRecord(target, key, scope))
      .filter((record): record is SessionDraftCacheRecord => Boolean(record?.dirty));
  }

  private compareMutationOrder(
    left: SessionDraftCacheRecord,
    right: SessionDraftCacheRecord,
  ): number {
    if (left.savedAt !== right.savedAt) return left.savedAt - right.savedAt;
    if (left.mutationId === right.mutationId) return 0;
    return left.mutationId > right.mutationId ? 1 : -1;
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
      if (
        record?.dirty
        && this.compareMutationOrder(record, acknowledged) < 0
      ) {
        target.removeItem(key);
      }
    }
  }
}
