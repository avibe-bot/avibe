import {
  canSendWorkForOrigin,
  getConfirmedHomeIdentity,
  isDocumentHomeMismatched,
  isRemoteHostContext,
  LOCAL_HOME_MARK,
  parseOwnerKey,
  sameHomeIdentity,
  subscribeConfirmedHomeIdentity,
  type HomeIdentity,
} from './homeIdentity';
import { getLocalSnapshotPrincipal } from './localSnapshots';
import { sessionDraftAttachmentsCache } from './sessionDraftAttachmentsCache';
import { originOfDraftRecord, SessionDraftLocalCache } from './sessionDraftLocalCache';

export type SessionDraftServerState = {
  text: string;
  updatedAt: string | null;
};

export type SessionDraftWrite = {
  text: string;
  expectedUpdatedAt: string | null;
  /** Originating home+person stored with this draft, or null for an unmarked legacy/local draft. */
  origin?: HomeIdentity | null;
};

export type SessionDraftSaveResult = {
  ok: boolean;
  conflict?: boolean;
  server?: SessionDraftServerState;
  /** Retry one successor conflict only when the server contains this timed-out
   *  predecessor, never when an unrelated device wrote instead. */
  retryConflictIfServerText?: string;
};

export type SessionDraftRead = {
  revision: number;
  pending: boolean;
  generation: string | null;
  /** The reader epoch this read began in (see ``discardAll``). */
  epoch: number;
};

type DraftEntry = {
  revision: number;
  text: string;
  localId: string;
  baseUpdatedAt: string | null;
  pending: Promise<SessionDraftSaveResult> | null;
  pendingRevision: number | null;
  dirty: boolean;
  conflict: boolean;
  localOwned: boolean;
  localWritePending: boolean;
  rebaseOnConflict: boolean;
  rebaseOnConflictServerText?: string;
  serverEpoch: number;
  /** Originating home+person recorded when this draft was created, or null for unmarked legacy/local work. */
  origin: HomeIdentity | null;
  /** True when a first legacy v1 -> marked v2 migration hit quota and must
   *  retire v1 once a later marked write is confirmed persisted. */
  pendingLegacyRetire?: boolean;
  /** Bare principal observed when an edit was held in memory before live
   *  `/api/session` named the home (e.g. legacy v2 boot replay). Used so the
   *  deferred flush stamps only if the same person confirms. */
  provisionalPrincipal?: string | null;
};

const LOCAL_CACHE_COALESCE_MS = 150;

type DraftSave = (draft: SessionDraftWrite) => Promise<SessionDraftSaveResult>;
type SessionDraftSave = (
  sessionId: string,
  draft: SessionDraftWrite,
) => Promise<SessionDraftSaveResult>;

/**
 * Keeps the latest draft available synchronously, serializes cloud writes per
 * session, and reconciles reads against the server revision each local edit was
 * based on. A real version conflict preserves the local text without silently
 * overwriting the other device's newer cloud draft.
 */
export class SessionDraftPersistence {
  private readonly entries = new Map<string, DraftEntry>();
  private readonly activeReads = new Map<string, Set<SessionDraftRead>>();
  private readonly serverVersions = new Map<string, string | null>();
  private readonly observedServerVersions = new Map<string, Set<string>>();
  private readonly serverEpochs = new Map<string, number>();
  private readonly invalidations = new Map<string, string | null>();
  private readonly localCache: SessionDraftLocalCache;
  private readonly flushTimers = new Map<string, ReturnType<typeof setTimeout>>();
  private lifecycleAttached = false;
  private stopConfirmedHomeListener: (() => void) | null = null;
  // Advanced when the reader is forgotten. Everything started under an earlier
  // epoch (a write, a read, a retry) is void when it settles: it must not touch
  // what a later reader holds, even for the same session id.
  private epoch = 0;
  private sealed = false;

  private readonly onPageHide = (): void => {
    this.flushAllLocalCache();
  };

  private readonly onVisibilityChange = (): void => {
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
      this.flushAllLocalCache();
    }
  };

  constructor(localCache = new SessionDraftLocalCache()) {
    this.localCache = localCache;
  }

  /** The reader was forgotten (sign-out): drop every draft, queued write and
   *  in-flight read, in memory and in storage, and refuse new ones until
   *  ``reopen``. Writes already on the wire cannot be recalled, but whatever
   *  they answer is ignored. */
  discardAll(departingOwner?: string | null): void {
    this.epoch += 1;
    this.sealed = true;
    this.cancelAllLocalFlushes();
    this.detachLifecycleListeners();
    this.entries.clear();
    this.activeReads.clear();
    this.serverVersions.clear();
    this.observedServerVersions.clear();
    this.serverEpochs.clear();
    this.invalidations.clear();
    this.localCache.clearAll(departingOwner);
  }

  /** Another reader is known: drafts are accepted again. */
  reopen(): void {
    this.sealed = false;
  }

  /** Drop in-memory draft state when the active home or person changes without
   *  losing coalesced local edits or deleting any other home's stored records. */
  dropInMemoryForIdentityChange(): void {
    // Persist any coalesced edits under their OWN stored originating scope
    // before clearing in-memory entries (local storage only, zero network).
    this.flushAllLocalCache();
    this.epoch += 1;
    this.cancelAllLocalFlushes();
    this.entries.clear();
    this.activeReads.clear();
    this.serverVersions.clear();
    this.observedServerVersions.clear();
    this.serverEpochs.clear();
    this.invalidations.clear();
  }

  /** Flush and drop provisional in-memory entries whose originating owner does
   *  not match `expected` (e.g. boot snapshot displayed Alice before first live
   *  /api/session confirmed Bob on the same home). */
  reconcileInMemoryForIdentity(expected: HomeIdentity): void {
    for (const entry of this.entries.values()) {
      if (
        (entry.origin && !sameHomeIdentity(entry.origin, expected))
        || (entry.provisionalPrincipal && entry.provisionalPrincipal !== expected.principal)
      ) {
        this.dropInMemoryForIdentityChange();
        return;
      }
    }
  }

  /** Synchronously flush any coalesced localStorage write for one session (or all). */
  flushLocalCache(sessionId?: string): void {
    if (sessionId !== undefined) {
      this.flushSessionLocalCache(sessionId);
      return;
    }
    this.flushAllLocalCache();
  }

  cache(sessionId: string, text: string): void {
    if (this.sealed || isDocumentHomeMismatched()) return;
    this.observeInvalidation(sessionId);
    // Flush any other session's pending coalesced write on session switch so
    // switching away commits the previous session's draft immediately.
    if (this.flushTimers.size > 0) {
      for (const otherId of [...this.flushTimers.keys()]) {
        if (otherId !== sessionId) this.flushSessionLocalCache(otherId);
      }
    }
    const current = this.entries.get(sessionId);
    const cached = !current ? this.localCache.read(sessionId) : null;
    const confirmedOrigin = getConfirmedHomeIdentity();
    const displayOrigin = parseOwnerKey(getLocalSnapshotPrincipal());
    // Anything typed after the update is NEW work: if a person edits an
    // unmarked pre-update draft while on a confirmed (or display-bound) remote
    // home, stamp that draft with the live home and person and retire the old
    // unmarked v1 record so it can never reach another home. Untouched pre-update
    // drafts that nobody edits stay untouched on v1.
    const remoteStamp =
      (confirmedOrigin && confirmedOrigin.homeMark !== LOCAL_HOME_MARK ? confirmedOrigin : null)
      ?? (displayOrigin && displayOrigin.homeMark !== LOCAL_HOME_MARK ? displayOrigin : null);
    const upgradingLegacyDraft = Boolean(
      remoteStamp
      && ((current && current.origin === null) || (cached && originOfDraftRecord(cached) === null)),
    );
    const entryOrigin: HomeIdentity | null | undefined =
      remoteStamp
      ?? current?.origin
      ?? originOfDraftRecord(cached)
      ?? confirmedOrigin
      ?? displayOrigin
      ?? (!isRemoteHostContext() ? null : undefined);
    const resolvesConflict = Boolean(current?.conflict && current.text !== text);
    const baseUpdatedAt = resolvesConflict && this.serverVersions.has(sessionId)
      ? this.serverVersions.get(sessionId)!
      : current?.baseUpdatedAt
        ?? cached?.serverUpdatedAt
        ?? this.serverVersions.get(sessionId)
        ?? null;
    const rebaseOnConflict = current?.rebaseOnConflict ?? false;
    const rebaseOnConflictServerText = current?.rebaseOnConflictServerText;

    // Fast path for subsequent edits in the same tab: avoid per-keystroke
    // localStorage scans/writes by coalescing storage persistence (150 ms) and
    // rotating the mutation identity once on flush (so another tab's in-flight
    // acknowledgement for an earlier mutation can never delete a newer edit).
    // When upgrading an unmarked legacy draft to a marked remote scope, take
    // the full write path so the new v2 mutation is written and v1 retired.
    if (current?.localOwned && current.localId && !upgradingLegacyDraft) {
      const nextEntry: DraftEntry = {
        revision: current.revision + 1,
        text,
        localId: current.localId,
        baseUpdatedAt,
        pending: current.pending,
        pendingRevision: current.pendingRevision,
        dirty: true,
        conflict: resolvesConflict ? false : current.conflict,
        localOwned: true,
        localWritePending: true,
        rebaseOnConflict,
        rebaseOnConflictServerText,
        serverEpoch: current.serverEpoch,
        origin: current.origin,
        ...(current.pendingLegacyRetire ? { pendingLegacyRetire: true } : {}),
        ...(current.provisionalPrincipal !== undefined && isRemoteHostContext()
          ? { provisionalPrincipal: current.provisionalPrincipal }
          : {}),
      };
      this.entries.set(sessionId, nextEntry);
      if (!text || resolvesConflict) {
        this.flushSessionLocalCache(sessionId);
      } else {
        this.scheduleSessionLocalFlush(sessionId);
      }
      return;
    }

    const writeBlockedUntilConfirmed = entryOrigin === undefined && isRemoteHostContext();
    const local = this.localCache.writeDirty(
      sessionId,
      text,
      baseUpdatedAt,
      undefined,
      rebaseOnConflict,
      rebaseOnConflictServerText,
      entryOrigin,
    );
    let pendingLegacyRetire = current?.pendingLegacyRetire ?? false;
    if (upgradingLegacyDraft || pendingLegacyRetire) {
      pendingLegacyRetire = !this.localCache.clearLegacySessionIfPersisted(
        sessionId,
        local.mutationId,
        entryOrigin,
      );
    }
    if (remoteStamp) {
      sessionDraftAttachmentsCache.stampLegacyIfPresent(sessionId, remoteStamp);
    }
    this.cancelSessionLocalFlush(sessionId);
    if (writeBlockedUntilConfirmed) {
      this.attachLifecycleListeners();
    }
    const bareProvisionalPrincipal = writeBlockedUntilConfirmed
      ? (parseOwnerKey(getLocalSnapshotPrincipal())?.principal ?? getLocalSnapshotPrincipal())
      : undefined;
    this.entries.set(sessionId, {
      revision: (current?.revision ?? 0) + 1,
      text,
      localId: local.mutationId,
      baseUpdatedAt,
      pending: current?.pending ?? null,
      pendingRevision: current?.pendingRevision ?? null,
      dirty: true,
      // A new keystroke after a conflict is explicit user intent. Rebase that
      // edit onto the revision returned by the conflict and resume CAS writes.
      conflict: resolvesConflict ? false : current?.conflict ?? false,
      localOwned: true,
      localWritePending: writeBlockedUntilConfirmed,
      rebaseOnConflict,
      rebaseOnConflictServerText,
      serverEpoch: current?.serverEpoch ?? this.serverEpochs.get(sessionId) ?? 0,
      origin: entryOrigin === undefined ? null : originOfDraftRecord(local),
      ...(pendingLegacyRetire ? { pendingLegacyRetire: true } : {}),
      ...(bareProvisionalPrincipal !== undefined ? { provisionalPrincipal: bareProvisionalPrincipal } : {}),
    });
  }

  peek(sessionId: string): string | null {
    if (this.sealed) return null;
    this.observeInvalidation(sessionId);
    const current = this.entries.get(sessionId);
    if (current?.dirty) {
      const confirmed = getConfirmedHomeIdentity();
      if (current.origin && confirmed && !sameHomeIdentity(current.origin, confirmed)) {
        return null;
      }
      return current.text;
    }
    return this.localCache.read(sessionId)?.text ?? null;
  }

  /** Session IDs with a non-empty browser-local draft (including unsynced non-owner drafts). */
  listNonEmptySessionIds(): string[] {
    if (this.sealed) return [];
    const candidates = new Set<string>(this.entries.keys());
    for (const sid of this.localCache.listNonEmptySessionIds()) {
      candidates.add(sid);
    }
    const result: string[] = [];
    for (const sid of candidates) {
      if ((this.peek(sid) ?? '').trim().length > 0) {
        result.push(sid);
      }
    }
    return result;
  }

  save(sessionId: string, text: string, write: DraftSave): Promise<SessionDraftSaveResult> {
    if (this.sealed) return Promise.resolve({ ok: false });
    this.observeInvalidation(sessionId);
    let current = this.entries.get(sessionId);
    if (!current || current.text !== text || !current.dirty) {
      this.cache(sessionId, text);
      current = this.entries.get(sessionId)!;
    }
    this.flushSessionLocalCache(sessionId);
    return this.startSync(sessionId, current, write);
  }

  retry(sessionId: string, write: DraftSave): Promise<SessionDraftSaveResult> {
    this.flushSessionLocalCache(sessionId);
    const current = this.hydrateDirty(sessionId);
    if (!current || !current.dirty) return Promise.resolve({ ok: true });
    return this.startSync(sessionId, current, write);
  }

  retryAll(write: SessionDraftSave): Promise<SessionDraftSaveResult[]> {
    if (this.sealed) return Promise.resolve([]);
    this.flushAllLocalCache();
    const sessionIds = new Set(this.localCache.dirtySessionIds());
    for (const [sessionId, entry] of this.entries) {
      if (entry.dirty) sessionIds.add(sessionId);
    }
    return Promise.all(
      [...sessionIds].map((sessionId) => this.retry(
        sessionId,
        (draft) => write(sessionId, draft),
      )),
    );
  }

  beginRead(sessionId: string): SessionDraftRead {
    this.flushSessionLocalCache(sessionId);
    const current = this.hydrateDirty(sessionId);
    const read: SessionDraftRead = {
      revision: current?.revision ?? 0,
      pending: Boolean(current?.pending),
      generation: this.localCache.readInvalidation(sessionId),
      epoch: this.epoch,
    };
    const reads = this.activeReads.get(sessionId) ?? new Set<SessionDraftRead>();
    reads.add(read);
    this.activeReads.set(sessionId, reads);
    return read;
  }

  releaseRead(sessionId: string, read: SessionDraftRead): void {
    this.finishRead(sessionId, read);
    this.cleanupSuccessfulEntry(sessionId);
  }

  revision(sessionId: string): number {
    return this.entries.get(sessionId)?.revision ?? 0;
  }

  reconcileRead(
    sessionId: string,
    read: SessionDraftRead,
    server: SessionDraftServerState,
  ): string {
    this.finishRead(sessionId, read);
    // An answer to a read begun for a reader who has since been forgotten says
    // nothing the next reader may see, and is never stored.
    if (read.epoch !== this.epoch || this.sealed) return '';
    const invalidation = this.localCache.readInvalidation(sessionId);
    if (read.generation !== invalidation) {
      this.discardInvalidatedSession(sessionId, invalidation);
      return '';
    }
    this.invalidations.set(sessionId, invalidation);
    this.flushSessionLocalCache(sessionId);
    const current = this.entries.get(sessionId);

    // A write that finished after this read started is newer than the read's
    // response even though both have server revisions. Preserve that result
    // until every racing read has reconciled.
    if (current && (read.pending || current.revision > read.revision || current.pending)) {
      this.cleanupSuccessfulEntry(sessionId);
      return current.text;
    }

    const cached = this.localCache.read(sessionId);
    const dirty = current?.dirty ? current : cached?.dirty ? this.hydrateDirty(sessionId) : null;
    if (dirty) {
      if (dirty.text === server.text) {
        this.acceptServer(sessionId, server, dirty.localId, dirty.origin);
        return server.text;
      }

      this.recordServerVersion(sessionId, server.updatedAt);
      if (dirty.baseUpdatedAt !== server.updatedAt) {
        dirty.conflict = true;
      }
      return dirty.text;
    }

    if (current && this.hasOlderRead(sessionId, current.revision)) {
      // A read that began after this successful write may settle before a read
      // from the older revision. Keep one retained value as a read barrier so
      // every older response returns the newest value instead of deleting the
      // only stale-response guard.
      this.localCache.acknowledge(
        sessionId,
        current.localId,
        server.text,
        server.updatedAt,
        current.origin,
      );
      current.text = server.text;
      current.baseUpdatedAt = server.updatedAt;
      this.recordServerVersion(sessionId, server.updatedAt);
      return current.text;
    }

    this.acceptServer(sessionId, server, undefined, cached ? originOfDraftRecord(cached) : undefined);
    this.cleanupSuccessfulEntry(sessionId);
    return server.text;
  }

  /** Preserve any non-empty unsent local draft when a session is archived.
   *  The server deletes its own draft row on archive, so rebase the retained
   *  local copy onto ``serverUpdatedAt = null`` and flush it synchronously to
   *  localStorage: it survives a reload in this browser and syncs cleanly
   *  without a CAS conflict once the session is brought back. */
  preserveForArchive(sessionId: string): void {
    if (this.sealed) return;
    this.flushSessionLocalCache(sessionId);
    const current = this.entries.get(sessionId);
    const cached = this.localCache.read(sessionId);
    const text = current?.text ?? cached?.text ?? '';
    if (!text) {
      this.entries.delete(sessionId);
      this.activeReads.delete(sessionId);
      this.serverVersions.delete(sessionId);
      this.observedServerVersions.delete(sessionId);
      this.localCache.clear(sessionId);
      return;
    }
    const preserveOrigin = current?.origin ?? originOfDraftRecord(cached);
    const local = this.localCache.writeDirty(sessionId, text, null, undefined, false, undefined, preserveOrigin);
    this.cancelSessionLocalFlush(sessionId);
    const nextEpoch = (this.serverEpochs.get(sessionId) ?? 0) + 1;
    this.serverEpochs.set(sessionId, nextEpoch);
    this.activeReads.delete(sessionId);
    this.serverVersions.delete(sessionId);
    this.observedServerVersions.delete(sessionId);
    this.entries.set(sessionId, {
      revision: (current?.revision ?? 0) + 1,
      text,
      localId: local.mutationId,
      baseUpdatedAt: null,
      pending: null,
      pendingRevision: null,
      dirty: true,
      conflict: false,
      localOwned: true,
      localWritePending: false,
      rebaseOnConflict: false,
      serverEpoch: nextEpoch,
      origin: originOfDraftRecord(local),
    });
  }

  clearSession(sessionId: string): void {
    this.cancelSessionLocalFlush(sessionId);
    const invalidation = this.localCache.invalidate(sessionId);
    this.invalidations.set(sessionId, invalidation);
    this.serverEpochs.set(sessionId, (this.serverEpochs.get(sessionId) ?? 0) + 1);
    this.entries.delete(sessionId);
    this.activeReads.delete(sessionId);
    this.serverVersions.delete(sessionId);
    this.observedServerVersions.delete(sessionId);
    this.localCache.clear(sessionId);
  }

  rebase(sessionId: string, server: SessionDraftServerState): void {
    if (this.sealed) return;
    if (this.isStaleServerVersion(sessionId, server.updatedAt)) return;
    this.flushSessionLocalCache(sessionId);
    const current = this.hydrateDirty(sessionId);
    if (!current) {
      const cached = this.localCache.read(sessionId);
      // A clean local draft with different text (such as a follow-up autosaved
      // before a delayed send response arrives) must not be wiped or have its
      // newer server revision regressed to the older blank send draft.
      if (cached && cached.text !== server.text) return;
      this.recordServerVersion(sessionId, server.updatedAt);
      if (cached) {
        this.localCache.writeClean(sessionId, server.text, server.updatedAt, originOfDraftRecord(cached));
      }
      if (this.activeReads.has(sessionId)) {
        const nextEpoch = (this.serverEpochs.get(sessionId) ?? 0) + 1;
        this.serverEpochs.set(sessionId, nextEpoch);
        this.entries.set(sessionId, {
          revision: 1,
          text: server.text,
          localId: cached?.mutationId ?? '',
          baseUpdatedAt: server.updatedAt,
          pending: null,
          pendingRevision: null,
          dirty: false,
          conflict: false,
          localOwned: false,
          localWritePending: false,
          rebaseOnConflict: false,
          serverEpoch: nextEpoch,
          origin: originOfDraftRecord(cached),
        });
      }
      return;
    }
    if (!current.dirty) {
      if (current.text !== server.text) return;
      this.recordServerVersion(sessionId, server.updatedAt);
      if (current.baseUpdatedAt !== server.updatedAt) {
        current.revision += 1;
        current.baseUpdatedAt = server.updatedAt;
      }
      const cached = this.localCache.read(sessionId);
      if (cached?.text === server.text) {
        this.localCache.writeClean(sessionId, server.text, server.updatedAt, originOfDraftRecord(cached));
      }
      this.cleanupSuccessfulEntry(sessionId);
      return;
    }
    this.recordServerVersion(sessionId, server.updatedAt);
    const nextEpoch = (this.serverEpochs.get(sessionId) ?? 0) + 1;
    this.serverEpochs.set(sessionId, nextEpoch);
    // Advance the entry's revision whenever an authoritative server state is
    // applied so any read that started before this rebase (even after the
    // optimistic blank was cached with pending: false) is treated as stale.
    current.revision += 1;
    current.baseUpdatedAt = server.updatedAt;
    current.conflict = false;
    current.rebaseOnConflict = false;
    current.rebaseOnConflictServerText = undefined;
    current.serverEpoch = nextEpoch;
    // The external revision is causally newer than every write already in
    // flight. Detach that promise chain; its eventual result is ignored by the
    // epoch guard below, while retry() starts from this exact server revision.
    current.pending = null;
    current.pendingRevision = null;
    if (current.text === server.text) {
      // The local draft already matches the authoritative server state (such as
      // the blank draft cleared by an accepted send). Acknowledge it as clean
      // instead of issuing a redundant PUT for the same text.
      current.dirty = false;
      this.localCache.acknowledge(
        sessionId,
        current.localId,
        server.text,
        server.updatedAt,
        current.origin,
      );
      this.cleanupSuccessfulEntry(sessionId);
      return;
    }
    this.localCache.rebaseDirty(sessionId, current.localId, server.updatedAt, false, undefined, current.origin);
  }

  markRejectedSend(sessionId: string): void {
    this.flushSessionLocalCache(sessionId);
    const current = this.hydrateDirty(sessionId);
    if (!current || !current.dirty) return;
    current.rebaseOnConflict = true;
    current.rebaseOnConflictServerText = undefined;
    this.localCache.markRebaseOnConflict(sessionId, current.localId, undefined, current.origin);
  }

  private startSync(
    sessionId: string,
    entry: DraftEntry,
    write: DraftSave,
  ): Promise<SessionDraftSaveResult> {
    if (entry.conflict) return Promise.resolve({ ok: false, conflict: true });
    if (entry.provisionalPrincipal !== undefined) return Promise.resolve({ ok: false });
    if (!canSendWorkForOrigin(entry.origin)) {
      return Promise.resolve({ ok: false });
    }
    if (entry.pending && entry.pendingRevision === entry.revision) return entry.pending;

    const predecessor = entry.pending;
    const epoch = this.epoch;
    const revision = entry.revision;
    const serverEpoch = entry.serverEpoch;
    const text = entry.text;
    const entryOrigin = entry.origin;
    const pending = (async (): Promise<SessionDraftSaveResult> => {
      const predecessorResult: SessionDraftSaveResult | undefined = await predecessor?.catch(
        (): SessionDraftSaveResult => ({ ok: false }),
      );
      if (epoch !== this.epoch) return { ok: false };
      const beforeWrite = this.entries.get(sessionId);
      if (!beforeWrite || beforeWrite.revision !== revision) return { ok: true };
      if (beforeWrite.serverEpoch !== serverEpoch) return { ok: false };
      if (predecessorResult?.server) {
        beforeWrite.baseUpdatedAt = predecessorResult.server.updatedAt;
        beforeWrite.conflict = false;
        beforeWrite.rebaseOnConflict = (
          predecessorResult.retryConflictIfServerText !== undefined
        );
        beforeWrite.rebaseOnConflictServerText = (
          predecessorResult.retryConflictIfServerText
        );
        this.flushSessionLocalCache(sessionId);
        if (this.entries.get(sessionId) !== beforeWrite) return { ok: false };
        this.localCache.rebaseDirty(
          sessionId,
          beforeWrite.localId,
          predecessorResult.server.updatedAt,
          beforeWrite.rebaseOnConflict,
          beforeWrite.rebaseOnConflictServerText,
          beforeWrite.origin,
        );
      }
      if (predecessorResult?.conflict && !predecessorResult.server) {
        beforeWrite.pending = null;
        beforeWrite.pendingRevision = null;
        beforeWrite.conflict = true;
        return { ok: false, conflict: true };
      }
      if (beforeWrite.conflict) {
        beforeWrite.pending = null;
        beforeWrite.pendingRevision = null;
        beforeWrite.conflict = true;
        return { ok: false, conflict: true };
      }
      // Recheck right before the body leaves the browser.
      if (!canSendWorkForOrigin(entryOrigin)) {
        beforeWrite.pending = null;
        beforeWrite.pendingRevision = null;
        return { ok: false };
      }

      let result: SessionDraftSaveResult;
      try {
        result = await write({
          text,
          expectedUpdatedAt: beforeWrite.baseUpdatedAt,
          ...(entryOrigin ? { origin: entryOrigin } : {}),
        });
      } catch {
        result = { ok: false };
      }
      // Answered after the reader was forgotten: not applied, not retried.
      if (epoch !== this.epoch) return { ok: false };

      // The cloud may already contain this exact text because another write
      // (notably the send transaction clearing a draft) won the race. That is
      // convergence, not a user-visible conflict.
      if (result.conflict && result.server?.text === text) {
        result = { ok: true, server: result.server };
      }
      const shouldRetryRecoveredConflict = Boolean(
        result.conflict
        && result.server
        && beforeWrite.revision === revision
        && beforeWrite.serverEpoch === serverEpoch
        && this.matchesConflictRecovery(beforeWrite, result)
      );
      this.applyWriteResult(sessionId, revision, serverEpoch, result);
      if (shouldRetryRecoveredConflict) {
        const retry = this.entries.get(sessionId);
        if (retry?.dirty && !retry.conflict && !retry.pending) {
          return this.startSync(sessionId, retry, write);
        }
      }
      return result;
    })();

    entry.pending = pending;
    entry.pendingRevision = revision;
    return pending;
  }

  private applyWriteResult(
    sessionId: string,
    revision: number,
    serverEpoch: number,
    result: SessionDraftSaveResult,
  ): void {
    const current = this.entries.get(sessionId);
    if (!current || current.serverEpoch !== serverEpoch) return;

    if (result.ok) {
      const server = result.server ?? {
        text: current.text,
        updatedAt: current.baseUpdatedAt,
      };
      this.recordServerVersion(sessionId, server.updatedAt);
      if (current.revision === revision) {
        current.pending = null;
        current.pendingRevision = null;
        current.dirty = false;
        // As the instance holds it, which may name a quote more exactly or without it: a read still on its way is
        // answered with this.
        current.text = server.text;
        current.conflict = false;
        current.rebaseOnConflict = false;
        current.rebaseOnConflictServerText = undefined;
        current.baseUpdatedAt = server.updatedAt;
        this.cancelSessionLocalFlush(sessionId);
        current.localWritePending = false;
        const hadPendingLegacyRetire = Boolean(current.pendingLegacyRetire);
        if (hadPendingLegacyRetire) {
          this.localCache.retireLegacySession(sessionId, current.origin);
          current.pendingLegacyRetire = false;
        }
        this.localCache.acknowledge(
          sessionId,
          current.localId,
          server.text,
          server.updatedAt,
          current.origin,
        );
        if (hadPendingLegacyRetire) {
          this.localCache.writeClean(sessionId, server.text, server.updatedAt, current.origin);
        }
        this.cleanupSuccessfulEntry(sessionId);
      } else if (current.dirty && !current.conflict) {
        // A newer edit was made while this request was in flight. Advance only
        // that exact local mutation's cloud base before its serialized write.
        current.baseUpdatedAt = server.updatedAt;
        this.flushSessionLocalCache(sessionId);
        if (this.entries.get(sessionId) !== current) return;
        this.localCache.rebaseDirty(sessionId, current.localId, server.updatedAt, false, undefined, current.origin);
      }
      return;
    }

    if (current.revision === revision) {
      current.pending = null;
      current.pendingRevision = null;
    }
    if (result.retryConflictIfServerText !== undefined && result.server) {
      // No successor has to exist yet. Preserve this uncertainty on the current
      // mutation so a later edit or a reload can recognize the timed-out write
      // if it eventually commits and becomes the next conflict response.
      current.baseUpdatedAt = result.server.updatedAt;
      current.rebaseOnConflict = true;
      current.rebaseOnConflictServerText = result.retryConflictIfServerText;
      this.flushSessionLocalCache(sessionId);
      if (this.entries.get(sessionId) !== current) return;
      this.localCache.rebaseDirty(
        sessionId,
        current.localId,
        result.server.updatedAt,
        true,
        result.retryConflictIfServerText,
        current.origin,
      );
    }
    if (result.conflict) {
      if (result.server) this.recordServerVersion(sessionId, result.server.updatedAt);
      if (current.revision !== revision && result.server) {
        current.baseUpdatedAt = result.server.updatedAt;
        current.conflict = false;
        current.rebaseOnConflict = false;
        current.rebaseOnConflictServerText = undefined;
        this.flushSessionLocalCache(sessionId);
        if (this.entries.get(sessionId) !== current) return;
        this.localCache.rebaseDirty(sessionId, current.localId, result.server.updatedAt, false, undefined, current.origin);
      } else if (
        this.matchesConflictRecovery(current, result)
        && result.server
      ) {
        current.baseUpdatedAt = result.server.updatedAt;
        current.conflict = false;
        current.rebaseOnConflict = false;
        current.rebaseOnConflictServerText = undefined;
        this.flushSessionLocalCache(sessionId);
        if (this.entries.get(sessionId) !== current) return;
        this.localCache.rebaseDirty(sessionId, current.localId, result.server.updatedAt, false, undefined, current.origin);
      } else {
        current.conflict = true;
        current.rebaseOnConflict = false;
        current.rebaseOnConflictServerText = undefined;
        this.flushSessionLocalCache(sessionId);
        if (this.entries.get(sessionId) !== current) return;
        this.localCache.rebaseDirty(
          sessionId,
          current.localId,
          current.baseUpdatedAt,
          false,
          undefined,
          current.origin,
        );
      }
    }
  }

  private matchesConflictRecovery(
    entry: DraftEntry,
    result: SessionDraftSaveResult,
  ): boolean {
    return Boolean(
      entry.rebaseOnConflict
      && result.server
      && (
        entry.rebaseOnConflictServerText === undefined
        || result.server.text === entry.rebaseOnConflictServerText
      )
    );
  }

  private hydrateDirty(sessionId: string): DraftEntry | null {
    if (this.sealed) return null;
    this.observeInvalidation(sessionId);
    const current = this.entries.get(sessionId);
    const cached = this.localCache.read(sessionId);
    // A live tab owns its unsynced mutation. Shared localStorage is recovery
    // state for reloads and inactive tabs, not permission for one tab to replace
    // another tab's composer while navigating.
    if (current?.dirty) return current;
    if (current && (!cached || cached.mutationId === current.localId)) return current;
    if (current && cached && !cached.dirty) {
      if (current.pending) return current;
      this.entries.delete(sessionId);
      return null;
    }
    if (!cached?.dirty) return null;
    const hydrated: DraftEntry = {
      revision: (current?.revision ?? 0) + 1,
      text: cached.text,
      localId: cached.mutationId,
      baseUpdatedAt: cached.serverUpdatedAt,
      pending: current?.pending ?? null,
      pendingRevision: current?.pendingRevision ?? null,
      dirty: true,
      conflict: false,
      localOwned: false,
      localWritePending: false,
      rebaseOnConflict: cached.rebaseOnConflict ?? false,
      rebaseOnConflictServerText: cached.rebaseOnConflictServerText,
      serverEpoch: current?.serverEpoch ?? this.serverEpochs.get(sessionId) ?? 0,
      // Preserve the record's OWN provenance (null if unmarked legacy; NEVER relabel from current session).
      origin: originOfDraftRecord(cached),
    };
    this.entries.set(sessionId, hydrated);
    return hydrated;
  }

  private acceptServer(
    sessionId: string,
    server: SessionDraftServerState,
    mutationId?: string,
    originOverride?: HomeIdentity | null,
  ): void {
    this.recordServerVersion(sessionId, server.updatedAt);
    this.entries.delete(sessionId);
    if (mutationId) {
      this.localCache.acknowledge(sessionId, mutationId, server.text, server.updatedAt, originOverride);
    } else {
      this.localCache.writeClean(sessionId, server.text, server.updatedAt, originOverride);
    }
  }

  private recordServerVersion(sessionId: string, updatedAt: string | null): void {
    this.serverVersions.set(sessionId, updatedAt);
    if (updatedAt === null) return;
    let seen = this.observedServerVersions.get(sessionId);
    if (!seen) {
      seen = new Set<string>();
      this.observedServerVersions.set(sessionId, seen);
    }
    seen.add(updatedAt);
  }

  private isStaleServerVersion(sessionId: string, updatedAt: string | null): boolean {
    const currentVersion = this.serverVersions.get(sessionId);
    if (currentVersion === undefined || currentVersion === updatedAt) return false;
    if (updatedAt === null) return currentVersion !== null;
    return this.observedServerVersions.get(sessionId)?.has(updatedAt) === true;
  }

  private observeInvalidation(sessionId: string): void {
    const invalidation = this.localCache.readInvalidation(sessionId);
    if (!this.invalidations.has(sessionId)) {
      this.invalidations.set(sessionId, invalidation);
      return;
    }
    if (this.invalidations.get(sessionId) === invalidation) return;
    this.discardInvalidatedSession(sessionId, invalidation);
  }

  private discardInvalidatedSession(sessionId: string, invalidation: string | null): void {
    this.cancelSessionLocalFlush(sessionId);
    this.invalidations.set(sessionId, invalidation);
    this.serverEpochs.set(sessionId, (this.serverEpochs.get(sessionId) ?? 0) + 1);
    this.entries.delete(sessionId);
    this.activeReads.delete(sessionId);
    this.serverVersions.delete(sessionId);
    this.observedServerVersions.delete(sessionId);
    this.localCache.clear(sessionId);
  }

  private finishRead(sessionId: string, read: SessionDraftRead): void {
    const reads = this.activeReads.get(sessionId);
    if (!reads) return;
    reads.delete(read);
    if (!reads.size) this.activeReads.delete(sessionId);
  }

  private cleanupSuccessfulEntry(sessionId: string): void {
    const current = this.entries.get(sessionId);
    if (current && !current.pending && !current.dirty && !this.activeReads.has(sessionId)) {
      this.entries.delete(sessionId);
    }
  }

  private hasOlderRead(sessionId: string, revision: number): boolean {
    const reads = this.activeReads.get(sessionId);
    return Boolean(reads && [...reads].some((read) => read.revision < revision));
  }

  private scheduleSessionLocalFlush(sessionId: string): void {
    this.attachLifecycleListeners();
    const existing = this.flushTimers.get(sessionId);
    if (existing !== undefined) clearTimeout(existing);
    const timer = setTimeout(() => {
      this.flushTimers.delete(sessionId);
      this.flushSessionLocalCache(sessionId);
    }, LOCAL_CACHE_COALESCE_MS);
    this.flushTimers.set(sessionId, timer);
  }

  private cancelSessionLocalFlush(sessionId: string): void {
    const existing = this.flushTimers.get(sessionId);
    if (existing !== undefined) {
      clearTimeout(existing);
      this.flushTimers.delete(sessionId);
    }
    const entry = this.entries.get(sessionId);
    if (entry) entry.localWritePending = false;
  }

  private cancelAllLocalFlushes(): void {
    for (const timer of this.flushTimers.values()) clearTimeout(timer);
    this.flushTimers.clear();
  }

  private flushSessionLocalCache(sessionId: string): void {
    const existing = this.flushTimers.get(sessionId);
    if (existing !== undefined) {
      clearTimeout(existing);
      this.flushTimers.delete(sessionId);
    }
    if (this.sealed) return;
    const before = this.entries.get(sessionId);
    if (!before || !before.localWritePending || !before.dirty) return;
    // Observe cross-tab archive/clear invalidation before persisting a delayed
    // write so a cleared session's text can never be written back to storage.
    this.observeInvalidation(sessionId);
    const entry = this.entries.get(sessionId);
    if (!entry || !entry.localWritePending || !entry.dirty || !entry.localId) return;
    let upgradingHeldEdit = false;
    if (entry.provisionalPrincipal !== undefined && !isRemoteHostContext()) {
      // A non-remote (LAN/local) session confirmed: release the provisional hold
      // so the draft persists locally and resumes autosaving normally.
      entry.provisionalPrincipal = undefined;
    }
    if (entry.origin === null && isRemoteHostContext()) {
      const confirmed = getConfirmedHomeIdentity();
      const display = parseOwnerKey(getLocalSnapshotPrincipal());
      const remoteStamp =
        (confirmed && confirmed.homeMark !== LOCAL_HOME_MARK ? confirmed : null)
        ?? (display && display.homeMark !== LOCAL_HOME_MARK ? display : null);
      if (!remoteStamp) {
        // Still awaiting live /api/session home confirmation on a legacy v2 boot
        // replay: retain localWritePending so confirmation flushes it promptly.
        return;
      }
      if (entry.provisionalPrincipal && entry.provisionalPrincipal !== remoteStamp.principal) {
        // Confirmed reader differs from the provisional v2 replay reader:
        // remove the mismatched provisional entry from active sync so it is
        // never treated as legacy work or uploaded under the new reader.
        this.entries.delete(sessionId);
        return;
      }
      entry.origin = remoteStamp;
      entry.provisionalPrincipal = undefined;
      upgradingHeldEdit = true;
    }
    entry.localWritePending = false;
    const local = this.localCache.writeDirty(
      sessionId,
      entry.text,
      entry.baseUpdatedAt,
      entry.localId,
      entry.rebaseOnConflict,
      entry.rebaseOnConflictServerText,
      entry.origin,
    );
    entry.localId = local.mutationId;
    if (entry.pendingLegacyRetire || upgradingHeldEdit) {
      if (this.localCache.clearLegacySessionIfPersisted(sessionId, local.mutationId, entry.origin)) {
        entry.pendingLegacyRetire = false;
      } else {
        entry.pendingLegacyRetire = true;
      }
    }
    if (upgradingHeldEdit && entry.origin) {
      sessionDraftAttachmentsCache.stampLegacyIfPresent(sessionId, entry.origin);
    }
  }

  private flushAllLocalCache(): void {
    for (const sessionId of [...this.flushTimers.keys()]) {
      this.flushSessionLocalCache(sessionId);
    }
    for (const [sessionId, entry] of this.entries) {
      if (entry.localWritePending) this.flushSessionLocalCache(sessionId);
    }
  }

  private attachLifecycleListeners(): void {
    if (this.lifecycleAttached || typeof window === 'undefined') return;
    this.lifecycleAttached = true;
    window.addEventListener('pagehide', this.onPageHide);
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', this.onVisibilityChange);
    }
    this.stopConfirmedHomeListener = subscribeConfirmedHomeIdentity((next) => {
      if (next && !this.sealed) this.flushAllLocalCache();
    });
  }

  private detachLifecycleListeners(): void {
    if (!this.lifecycleAttached || typeof window === 'undefined') return;
    this.lifecycleAttached = false;
    window.removeEventListener('pagehide', this.onPageHide);
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', this.onVisibilityChange);
    }
    this.stopConfirmedHomeListener?.();
    this.stopConfirmedHomeListener = null;
  }
}
