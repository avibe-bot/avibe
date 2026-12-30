// Settings › Experimental › Information cocoon › Context rewrite editor
// Route: /settings/experimental/source-filter/context/:sessionId
// Desktop renders the nodded 2-pane split (header + meter + 380px block list + open block).
// Phone renders single-column list -> full-pane detail/edit/insert with sticky save bar.
// Never logs, persists, or caches block bodies across sessions or page navigations.
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  AlertCircle,
  ArrowLeft,
  Info,
  Loader2,
  RefreshCw,
  TriangleAlert,
} from 'lucide-react';

import { useAppLaunch } from '@/apps/useAppLaunch';
import { Button } from '@/components/ui/button';
import { useApi } from '@/context/ApiContext';
import { useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { resolveSessionDisplayTitle } from '@/lib/bots';
import { isAuthorizationRefusal } from '@/lib/apiClient/authRefusal';
import { FilesApiError, fileBrowserErrorMessage, fileMeta } from '@/lib/filesApi';
import { useIosKeyboardInset } from '@/lib/useIosKeyboardInset';
import { useIsDesktop } from '@/lib/useIsDesktop';
import {
  contextRewriteApi,
  ContextRewriteApiError,
  type ContextRewriteBlock,
  type ContextRewriteDetailResponse,
  type ContextRewritePreviewResponse,
} from './contextRewriteApi';
import {
  formatBlockRoleLabel,
  formatContextCostLine,
  formatContextError,
  formatContextTokens,
  formatValidationError,
} from './contextRewriteFormat';
import {
  addInsert,
  buildBackendChanges,
  classifySystemBlock,
  computeMeterChangeAt,
  EMPTY_EDIT_PLAN,
  isBlockDeleted,
  isInsertFirstPosition,
  markBlocksDeleted,
  planCounts,
  planReferencedBlockIds,
  projectConversation,
  reconcilePlanAfterRefresh,
  removeInsert,
  resolveInsertAnchor,
  setPartEdit,
  toggleBlockDelete,
  updateInsertText,
  validatePlan,
  type ContextEditPlan,
  type SystemGroupKey,
} from './contextRewritePlan';
import {
  ContextRewriteList,
  type ContextListFilter,
  type SystemBlockGroup,
} from './ContextRewriteList';
import {
  ContextRewriteMeter,
  type ContextMeterSegment,
} from './ContextRewriteMeter';
import {
  ContextEditPane,
  ContextEmptyPane,
  ContextErrorPane,
  ContextInsertEditPane,
  ContextInsertPane,
  ContextLoadingPane,
  ContextLockedPane,
  ContextToolPairPane,
} from './ContextRewritePanes';
import {
  ContextRewriteSaveDialog,
  type SaveSummaryItem,
} from './ContextRewriteSaveDialog';
import {
  PhoneContextHead,
  PhoneContextList,
  PhoneDetailErrorSheet,
  PhoneDetailLoadingSheet,
  PhoneEditSheet,
  PhoneInsertEditSheet,
  PhoneInsertSheet,
  PhoneRowMenuSheet,
  PhoneSaveBar,
  PhoneSystemSheet,
  PhoneToolPairSheet,
} from './ContextRewritePhone';
import { usePhoneKeyboardViewport } from './usePhoneKeyboardViewport';

const PAGE_LIMIT = 50;
const RECONCILE_PAGE_LIMIT = 100;
const SEARCH_DEBOUNCE_MS = 220;
const PREVIEW_DEBOUNCE_MS = 250;
const LARGE_BLOCK_THRESHOLD_TOKENS = 1000;

const SYSTEM_GROUP_ORDER: readonly SystemGroupKey[] = [
  'builtin',
  'agents_md',
  'skills',
  'mcp',
  'custom',
];

export interface ContextRewritePageProps {
  /** Optional initial UI states used exclusively by design frames and focused tests. */
  defaultSelectedId?: string | null;
  defaultMobileRowMenuId?: string | null;
  defaultExpandedGroups?: Readonly<Record<string, boolean>>;
  defaultPlan?: ContextEditPlan;
  defaultCheckedIds?: readonly string[];
  defaultInsertAfterId?: string | null;
  defaultInsertRole?: 'user' | 'assistant';
  defaultInsertText?: string;
  defaultSaveConfirmOpen?: boolean;
  defaultStale?: boolean;
  defaultAutoPointPreviewName?: string;
}

export const ContextRewritePage: React.FC<ContextRewritePageProps> = ({
  defaultSelectedId = null,
  defaultMobileRowMenuId = null,
  defaultExpandedGroups,
  defaultPlan,
  defaultCheckedIds,
  defaultInsertAfterId = null,
  defaultInsertRole = 'user',
  defaultInsertText = '',
  defaultSaveConfirmOpen = false,
  defaultStale = false,
  defaultAutoPointPreviewName,
}) => {
  const { t, i18n } = useTranslation();
  const api = useApi();
  const { botForSession, botForHandle, displayName: botDisplayName } = useBots();
  const isDesktop = useIsDesktop();
  const { remote } = useInstanceAuthorization();
  const launchApp = useAppLaunch('deep-link');
  const { sessionId = '' } = useParams<{ sessionId: string }>();
  const [openFileError, setOpenFileError] = useState<string | null>(null);
  const openFileRequestRef = useRef(0);
  const phoneRootRef = useRef<HTMLDivElement | null>(null);
  const phoneKeyboard = usePhoneKeyboardViewport();
  useIosKeyboardInset(phoneRootRef);
  const canOpenLocalFile = isDesktop && !remote;

  const handleOpenOwnedFile = async (filePath: string) => {
    const request = ++openFileRequestRef.current;
    setOpenFileError(null);
    const normalized = filePath.replace(/\\/g, '/');
    const slash = normalized.lastIndexOf('/');
    const filename = slash >= 0 ? normalized.slice(slash + 1) : normalized;
    const rootDir = slash > 0 ? normalized.slice(0, slash) : undefined;
    try {
      let mtime: number | null = null;
      try {
        mtime = (await fileMeta(filePath)).mtime;
      } catch (cause) {
        if (!(cause instanceof FilesApiError) || cause.code !== 'not_found') throw cause;
      }
      if (request !== openFileRequestRef.current) return;
      await launchApp({
        appId: 'editor',
        title: filename,
        params: { path: filePath, filename, ...(rootDir ? { rootDir } : {}), mtime },
      });
    } catch (cause) {
      if (request === openFileRequestRef.current) {
        setOpenFileError(fileBrowserErrorMessage(cause, t, t('apps.fileBrowser.errors.loadFailed')));
      }
    }
  };

  const [sessionTitle, setSessionTitle] = useState<string>('');
  const [topicPartner, setTopicPartner] = useState<string | null>(null);
  // Canonical unfiltered context blocks — source of truth for plan serialization,
  // validation, meter, and insertion anchoring even while search is active.
  const [blocks, setBlocks] = useState<ContextRewriteBlock[]>([]);
  const [totalCount, setTotalCount] = useState<number>(0);
  const [nextOffset, setNextOffset] = useState<number | null>(null);
  const [baseHead, setBaseHead] = useState<string>('');
  const [restorePointsEnabled, setRestorePointsEnabled] = useState<boolean>(true);
  const [saveEnabled, setSaveEnabled] = useState<boolean>(false);

  // Separate search-result state so searching never replaces the canonical conversation.
  const [searchRetryNonce, setSearchRetryNonce] = useState<number>(0);
  const [searchState, setSearchState] = useState<{
    query: string;
    baseHead: string;
    attempt: number;
    blocks: ContextRewriteBlock[];
    nextOffset: number | null;
    failed: boolean;
  } | null>(null);
  // Extra conversation block metadata discovered via search (for pages beyond canonical load).
  const [discoveredBlocksById, setDiscoveredBlocksById] = useState<
    Record<string, ContextRewriteBlock>
  >({});

  const [loadingMoreKey, setLoadingMoreKey] = useState<string | null>(null);
  const [loadedCanonicalKey, setLoadedCanonicalKey] = useState<string | null>(null);
  const [refreshRequest, setRefreshRequest] = useState<{ nonce: number; preservePlan: boolean }>({
    nonce: 0,
    preservePlan: false,
  });
  const [loadErrorCode, setLoadErrorCode] = useState<string | null>(null);
  const [runningReadOnly, setRunningReadOnly] = useState<boolean>(false);
  const [staleHead, setStaleHead] = useState<boolean>(defaultStale);

  const [query, setQuery] = useState<string>('');
  const [debouncedQuery, setDebouncedQuery] = useState<string>('');
  const [filter, setFilter] = useState<ContextListFilter>('all');
  const [expandedGroups, setExpandedGroups] = useState<Record<string, boolean>>(
    () => ({ ...(defaultExpandedGroups ?? {}) }),
  );

  const [plan, setPlan] = useState<ContextEditPlan>(() => defaultPlan ?? EMPTY_EDIT_PLAN);
  const [selectedId, setSelectedId] = useState<string | null>(defaultSelectedId);
  const [mobileRowMenuId, setMobileRowMenuId] = useState<string | null>(defaultMobileRowMenuId);
  const [checkedIds, setCheckedIds] = useState<string[]>(() => [...(defaultCheckedIds ?? [])]);
  const lastClickedConvIdRef = useRef<string | null>(null);
  const insertCounterRef = useRef<number>(1);
  const planRef = useRef<ContextEditPlan>(plan);
  const canonicalCountRef = useRef<number>(0);
  const isDesktopRef = useRef<boolean>(isDesktop);

  const [insertDraft, setInsertDraft] = useState<{
    afterId: string;
    before: string | null;
    afterInsertTempId: string | null;
    role: 'user' | 'assistant';
    text: string;
  } | null>(() =>
    defaultInsertAfterId
      ? {
          afterId: defaultInsertAfterId,
          before: null,
          afterInsertTempId: null,
          role: defaultInsertRole,
          text: defaultInsertText,
        }
      : null,
  );

  // Active block detail only (never cached across blocks).
  const [detailState, setDetailState] = useState<{
    id: string;
    baseHead: string;
    detail: ContextRewriteDetailResponse | null;
    errorCode: string | null;
  } | null>(null);

  const [previewState, setPreviewState] = useState<{
    key: string;
    preview: ContextRewritePreviewResponse | null;
    errorCode: string | null;
  } | null>(null);

  const [saveConfirmOpen, setSaveConfirmOpen] = useState<boolean>(defaultSaveConfirmOpen);
  const [saving, setSaving] = useState<boolean>(false);
  const [saveErrorCode, setSaveErrorCode] = useState<string | null>(null);
  const [savedNotice, setSavedNotice] = useState<boolean>(false);

  const listControllerRef = useRef<AbortController | null>(null);
  const loadMoreControllerRef = useRef<AbortController | null>(null);
  const insertAnchorControllerRef = useRef<AbortController | null>(null);
  const searchControllerRef = useRef<AbortController | null>(null);
  const detailControllerRef = useRef<AbortController | null>(null);
  const previewControllerRef = useRef<AbortController | null>(null);
  const mountedRef = useRef<boolean>(true);
  const hasLoadedOnceRef = useRef<boolean>(false);

  const currentCanonicalKey = `${sessionId}::${refreshRequest.nonce}`;
  const canonicalKeyRef = useRef<string>(currentCanonicalKey);
  const loadingMore = loadingMoreKey === currentCanonicalKey;
  const isSearchActive = debouncedQuery.length > 0;
  const currentSearchMatches =
    isSearchActive
    && searchState !== null
    && searchState.query === debouncedQuery
    && searchState.baseHead === baseHead
    && searchState.attempt === searchRetryNonce;
  const searchFailed = currentSearchMatches && searchState.failed;
  const loading = loadedCanonicalKey === null;
  const searching =
    (loadedCanonicalKey !== null && loadedCanonicalKey !== currentCanonicalKey)
    || (isSearchActive && Boolean(baseHead) && !currentSearchMatches);

  useEffect(() => {
    planRef.current = plan;
  }, [plan]);

  useEffect(() => {
    canonicalCountRef.current = blocks.length;
  }, [blocks.length]);

  useEffect(() => {
    isDesktopRef.current = isDesktop;
  }, [isDesktop]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      listControllerRef.current?.abort();
      loadMoreControllerRef.current?.abort();
      insertAnchorControllerRef.current?.abort();
      searchControllerRef.current?.abort();
      detailControllerRef.current?.abort();
      previewControllerRef.current?.abort();
    };
  }, []);

  // Load human-readable session title.
  useEffect(() => {
    if (!sessionId) return;
    let active = true;
    api
      .getSession(sessionId)
      .then((res) => {
        if (!active) return;
        const title = res?.title?.trim();
        setSessionTitle(title || '');
        setTopicPartner(res?.partner ?? null);
      })
      .catch(() => {
        if (active) setSessionTitle('');
      });
    return () => {
      active = false;
    };
  }, [api, sessionId]);

  // Debounce server-side query.
  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedQuery(query.trim()), SEARCH_DEBOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [query]);

  // Load canonical unfiltered blocks. When refreshing with preserved edits, page
  // through enough of the refreshed snapshot to verify every pending block ID
  // (or until the end of the conversation) so edits beyond page 1 are never dropped.
  useEffect(() => {
    if (!sessionId) return;
    canonicalKeyRef.current = currentCanonicalKey;
    listControllerRef.current?.abort();
    loadMoreControllerRef.current?.abort();
    insertAnchorControllerRef.current?.abort();
    const controller = new AbortController();
    listControllerRef.current = controller;
    const isFirstLoad = !hasLoadedOnceRef.current;

    const run = async () => {
      try {
        const firstPage = await contextRewriteApi.list(
          sessionId,
          { offset: 0, limit: PAGE_LIMIT },
          controller.signal,
        );
        if (controller.signal.aborted || !mountedRef.current) return;

        let collected = [...firstPage.blocks];
        let next = firstPage.next_offset;
        const head = firstPage.base_head;

        if (refreshRequest.preservePlan) {
          const neededIds = planReferencedBlockIds(planRef.current);
          const targetLoaded = Math.max(PAGE_LIMIT, canonicalCountRef.current);
          const seen = new Set(collected.map((block) => block.id));
          const hasAllNeeded = () => {
            for (const id of neededIds) {
              if (!seen.has(id)) return false;
            }
            return true;
          };
          while (next !== null && (!hasAllNeeded() || collected.length < targetLoaded)) {
            const page = await contextRewriteApi.list(
              sessionId,
              { offset: next, limit: RECONCILE_PAGE_LIMIT, base_head: head },
              controller.signal,
            );
            if (controller.signal.aborted || !mountedRef.current) return;
            for (const block of page.blocks) {
              if (!seen.has(block.id)) {
                seen.add(block.id);
                collected = [...collected, block];
              }
            }
            next = page.next_offset;
          }
        }

        hasLoadedOnceRef.current = true;
        setBlocks(collected);
        setTotalCount(firstPage.count);
        setNextOffset(next);
        setBaseHead(head);
        setRestorePointsEnabled(firstPage.restore_points_enabled);
        setSaveEnabled(firstPage.save_enabled);
        setRunningReadOnly(false);
        setLoadErrorCode(null);
        setStaleHead(defaultStale && isFirstLoad);
        if (refreshRequest.preservePlan) {
          const seenAfter = new Set(collected.map((block) => block.id));
          const neededIds = planReferencedBlockIds(planRef.current);
          const allFound = [...neededIds].every((id) => seenAfter.has(id));
          setPlan((prev) => reconcilePlanAfterRefresh(prev, collected, next === null || allFound));
        }
        setSelectedId((prev) => {
          if (prev) return prev;
          if (!isDesktopRef.current) return null;
          const firstConv = collected.find((block) => block.kind !== 'system');
          return firstConv?.id ?? collected[0]?.id ?? null;
        });
        setLoadedCanonicalKey(currentCanonicalKey);
      } catch (cause) {
        if (controller.signal.aborted || !mountedRef.current) return;
        const code = cause instanceof ContextRewriteApiError ? cause.code : 'unavailable';
        if (code === 'busy') {
          setRunningReadOnly(true);
          setLoadErrorCode(null);
        } else if (code === 'stale_head') {
          setStaleHead(true);
        } else {
          setLoadErrorCode(code);
        }
        setLoadedCanonicalKey(currentCanonicalKey);
      }
    };

    void run();
    return () => controller.abort();
  }, [currentCanonicalKey, defaultStale, refreshRequest.preservePlan, sessionId]);

  // Separate server-side search query pinned to baseHead; never mutates canonical blocks.
  useEffect(() => {
    searchControllerRef.current?.abort();
    if (!sessionId || !debouncedQuery || !baseHead) return;
    const controller = new AbortController();
    searchControllerRef.current = controller;
    const attempt = searchRetryNonce;

    contextRewriteApi
      .list(
        sessionId,
        { offset: 0, limit: PAGE_LIMIT, query: debouncedQuery, base_head: baseHead },
        controller.signal,
      )
      .then((res) => {
        if (controller.signal.aborted || !mountedRef.current) return;
        setRestorePointsEnabled(res.restore_points_enabled);
        setSaveEnabled(res.save_enabled);
        setSearchState({
          query: debouncedQuery,
          baseHead,
          attempt,
          blocks: res.blocks,
          nextOffset: res.next_offset,
          failed: false,
        });
        setDiscoveredBlocksById((prev) => {
          const nextMap = { ...prev };
          for (const block of res.blocks) {
            nextMap[block.id] = block;
          }
          return nextMap;
        });
      })
      .catch((cause) => {
        if (controller.signal.aborted || !mountedRef.current) return;
        const code = cause instanceof ContextRewriteApiError ? cause.code : 'unavailable';
        if (code === 'stale_head') setStaleHead(true);
        else if (code === 'busy') setRunningReadOnly(true);
        const refused =
          isAuthorizationRefusal(cause)
          || (cause instanceof ContextRewriteApiError && (cause.status === 401 || cause.status === 403));
        setSearchState((prev) => {
          const retain =
            !refused
            && prev !== null
            && prev.query === debouncedQuery
            && prev.baseHead === baseHead
            && !prev.failed;
          return {
            query: debouncedQuery,
            baseHead,
            attempt,
            blocks: retain ? prev.blocks : [],
            nextOffset: retain ? prev.nextOffset : null,
            failed: true,
          };
        });
      });

    return () => controller.abort();
  }, [baseHead, debouncedQuery, searchRetryNonce, sessionId]);

  const handleLoadMore = async () => {
    if (!sessionId || loadingMore) return;
    const requestCanonicalKey = currentCanonicalKey;
    const requestBaseHead = baseHead;
    if (isSearchActive) {
      if (!currentSearchMatches || searchState.failed) return;
      const requestSearchAttempt = searchRetryNonce;
      const currentSearchNext = searchState.nextOffset;
      if (currentSearchNext === null) return;
      loadMoreControllerRef.current?.abort();
      const controller = new AbortController();
      loadMoreControllerRef.current = controller;
      setLoadingMoreKey(requestCanonicalKey);
      try {
        const res = await contextRewriteApi.list(
          sessionId,
          {
            offset: currentSearchNext,
            limit: PAGE_LIMIT,
            query: debouncedQuery,
            base_head: requestBaseHead || undefined,
          },
          controller.signal,
        );
        if (
          controller.signal.aborted
          || !mountedRef.current
          || canonicalKeyRef.current !== requestCanonicalKey
          || (requestBaseHead && res.base_head !== requestBaseHead)
        ) {
          return;
        }
        setRestorePointsEnabled(res.restore_points_enabled);
        setSaveEnabled(res.save_enabled);
        setSearchState((prev) => {
          if (
            !prev
            || prev.query !== debouncedQuery
            || prev.baseHead !== requestBaseHead
            || prev.attempt !== requestSearchAttempt
            || prev.failed
          ) {
            return prev;
          }
          const seen = new Set(prev.blocks.map((block) => block.id));
          return {
            ...prev,
            blocks: [...prev.blocks, ...res.blocks.filter((block) => !seen.has(block.id))],
            nextOffset: res.next_offset,
          };
        });
        setDiscoveredBlocksById((prev) => {
          const nextMap = { ...prev };
          for (const block of res.blocks) nextMap[block.id] = block;
          return nextMap;
        });
      } catch (cause) {
        if (
          controller.signal.aborted
          || !mountedRef.current
          || canonicalKeyRef.current !== requestCanonicalKey
        ) {
          return;
        }
        const code = cause instanceof ContextRewriteApiError ? cause.code : 'unavailable';
        const refused =
          isAuthorizationRefusal(cause)
          || (cause instanceof ContextRewriteApiError && (cause.status === 401 || cause.status === 403));
        if (refused) {
          setSearchState({
            query: debouncedQuery,
            baseHead: requestBaseHead,
            attempt: requestSearchAttempt,
            blocks: [],
            nextOffset: null,
            failed: true,
          });
        }
        if (code === 'stale_head') setStaleHead(true);
        else if (code === 'busy') setRunningReadOnly(true);
        else setLoadErrorCode(code);
      } finally {
        if (mountedRef.current) {
          setLoadingMoreKey((prev) => (prev === requestCanonicalKey ? null : prev));
        }
      }
      return;
    }

    if (nextOffset === null) return;
    loadMoreControllerRef.current?.abort();
    const controller = new AbortController();
    loadMoreControllerRef.current = controller;
    setLoadingMoreKey(requestCanonicalKey);
    try {
      const res = await contextRewriteApi.list(
        sessionId,
        {
          offset: nextOffset,
          limit: PAGE_LIMIT,
          base_head: requestBaseHead || undefined,
        },
        controller.signal,
      );
      if (
        controller.signal.aborted
        || !mountedRef.current
        || canonicalKeyRef.current !== requestCanonicalKey
        || (requestBaseHead && res.base_head !== requestBaseHead)
      ) {
        return;
      }
      setRestorePointsEnabled(res.restore_points_enabled);
      setSaveEnabled(res.save_enabled);
      setBlocks((prev) => {
        const seen = new Set(prev.map((block) => block.id));
        return [...prev, ...res.blocks.filter((block) => !seen.has(block.id))];
      });
      setTotalCount(res.count);
      setNextOffset(res.next_offset);
    } catch (cause) {
      if (
        controller.signal.aborted
        || !mountedRef.current
        || canonicalKeyRef.current !== requestCanonicalKey
      ) {
        return;
      }
      const code = cause instanceof ContextRewriteApiError ? cause.code : 'unavailable';
      if (code === 'stale_head') setStaleHead(true);
      else if (code === 'busy') setRunningReadOnly(true);
      else setLoadErrorCode(code);
    } finally {
      if (mountedRef.current) {
        setLoadingMoreKey((prev) => (prev === requestCanonicalKey ? null : prev));
      }
    }
  };

  const systemBlocks = useMemo(
    () => blocks.filter((block) => block.kind === 'system'),
    [blocks],
  );
  const conversationBlocks = useMemo(
    () => blocks.filter((block) => block.kind !== 'system'),
    [blocks],
  );

  const activeSearchBlocks = useMemo(
    () => (currentSearchMatches && !searchState.failed ? searchState.blocks : null),
    [currentSearchMatches, searchState],
  );

  const listSystemBlocks = useMemo(
    () => (activeSearchBlocks ? activeSearchBlocks.filter((block) => block.kind === 'system') : systemBlocks),
    [activeSearchBlocks, systemBlocks],
  );
  const listConversationBlocks = useMemo(
    () =>
      activeSearchBlocks
        ? activeSearchBlocks.filter((block) => block.kind !== 'system')
        : conversationBlocks,
    [activeSearchBlocks, conversationBlocks],
  );

  const buildSystemGroups = (source: readonly ContextRewriteBlock[]): SystemBlockGroup[] => {
    const buckets = new Map<SystemGroupKey, ContextRewriteBlock[]>();
    for (const block of source) {
      const key = classifySystemBlock(block);
      const list = buckets.get(key) ?? [];
      list.push(block);
      buckets.set(key, list);
    }
    return SYSTEM_GROUP_ORDER.flatMap((key) => {
      const groupBlocks = buckets.get(key);
      if (!groupBlocks || groupBlocks.length === 0) return [];
      const totalTokens = groupBlocks.reduce((sum, block) => sum + Math.max(0, block.estimated_tokens), 0);
      return [{ key, blocks: groupBlocks, totalTokens }];
    });
  };

  const canonicalSystemGroups = useMemo(() => buildSystemGroups(systemBlocks), [systemBlocks]);
  const listSystemGroups = useMemo(() => buildSystemGroups(listSystemBlocks), [listSystemBlocks]);

  const projectedCanonicalRows = useMemo(
    () => projectConversation(conversationBlocks, plan),
    [conversationBlocks, plan],
  );
  const projectedListRows = useMemo(() => {
    if (!activeSearchBlocks) return projectedCanonicalRows;
    // Overlay pending edit/delete status on search hits without dropping unrelated canonical edits.
    const matched = projectConversation(listConversationBlocks, {
      deletedIds: plan.deletedIds,
      edits: plan.edits,
      inserts: [],
    });
    const lowered = debouncedQuery.toLowerCase();
    const matchingInserts = plan.inserts
      .filter((ins) => ins.text.toLowerCase().includes(lowered))
      .map((ins) => ({
        kind: 'insert' as const,
        id: ins.tempId,
        insert: ins,
        change: 'inserted' as const,
        preview: ins.text.slice(0, 160),
        estimatedTokens: Math.max(1, Math.ceil(ins.text.trim().length / 3)),
      }));
    return [...matched, ...matchingInserts];
  }, [activeSearchBlocks, debouncedQuery, listConversationBlocks, plan, projectedCanonicalRows]);

  const filteredConversationRows = useMemo(() => {
    if (filter === 'large') {
      return projectedListRows.filter((row) => row.estimatedTokens >= LARGE_BLOCK_THRESHOLD_TOKENS);
    }
    if (filter === 'changed') {
      return projectedListRows.filter((row) => row.change !== null);
    }
    return projectedListRows;
  }, [filter, projectedListRows]);

  const extraKnownConversationIds = useMemo(
    () =>
      new Set(
        Object.values(discoveredBlocksById)
          .filter((block) => block.kind !== 'system')
          .map((block) => block.id),
      ),
    [discoveredBlocksById],
  );

  const counts = useMemo(() => planCounts(plan), [plan]);
  const backendChanges = useMemo(
    () => buildBackendChanges(conversationBlocks, plan, extraKnownConversationIds),
    [conversationBlocks, extraKnownConversationIds, plan],
  );
  const validationError = useMemo(
    () => (counts.total > 0 ? validatePlan(conversationBlocks, plan, nextOffset !== null) : null),
    [conversationBlocks, counts.total, nextOffset, plan],
  );

  // Fetch active block detail (never cached across blocks).
  const activeBlock = useMemo(() => {
    if (!selectedId) return null;
    return (
      blocks.find((block) => block.id === selectedId)
      ?? activeSearchBlocks?.find((block) => block.id === selectedId)
      ?? discoveredBlocksById[selectedId]
      ?? null
    );
  }, [activeSearchBlocks, blocks, discoveredBlocksById, selectedId]);
  const activeInsert = useMemo(
    () => (selectedId ? plan.inserts.find((ins) => ins.tempId === selectedId) ?? null : null),
    [plan.inserts, selectedId],
  );

  useEffect(() => {
    detailControllerRef.current?.abort();
    if (!sessionId || !activeBlock || insertDraft) {
      return;
    }
    const controller = new AbortController();
    detailControllerRef.current = controller;

    contextRewriteApi
      .detail(sessionId, activeBlock.id, baseHead || undefined, controller.signal)
      .then((res) => {
        if (controller.signal.aborted || !mountedRef.current) return;
        setDetailState({ id: activeBlock.id, baseHead, detail: res, errorCode: null });
        setRestorePointsEnabled(res.restore_points_enabled);
        setSaveEnabled(res.save_enabled);
      })
      .catch((cause) => {
        if (controller.signal.aborted || !mountedRef.current) return;
        const code = cause instanceof ContextRewriteApiError ? cause.code : 'unavailable';
        if (code === 'stale_head') setStaleHead(true);
        if (code === 'busy') setRunningReadOnly(true);
        setDetailState({ id: activeBlock.id, baseHead, detail: null, errorCode: code });
      });

    return () => controller.abort();
  }, [activeBlock, baseHead, insertDraft, sessionId]);

  const activeDetailState =
    activeBlock && !insertDraft && detailState?.id === activeBlock.id && detailState.baseHead === baseHead
      ? detailState
      : null;

  const previewRequestKey = useMemo(
    () =>
      sessionId && backendChanges.length > 0 && !validationError && baseHead && !runningReadOnly
        ? `${sessionId}::${baseHead}::${JSON.stringify(backendChanges)}`
        : null,
    [backendChanges, baseHead, runningReadOnly, sessionId, validationError],
  );

  // Debounced preview-edit whenever pending changes are valid.
  useEffect(() => {
    previewControllerRef.current?.abort();
    if (!previewRequestKey) {
      return;
    }
    const controller = new AbortController();
    previewControllerRef.current = controller;
    const timer = window.setTimeout(() => {
      contextRewriteApi
        .previewEdit(sessionId, backendChanges, baseHead, controller.signal)
        .then((res) => {
          if (controller.signal.aborted || !mountedRef.current) return;
          setPreviewState({ key: previewRequestKey, preview: res, errorCode: null });
          setRestorePointsEnabled(res.restore_points_enabled);
          setSaveEnabled(res.save_enabled);
        })
        .catch((cause) => {
          if (controller.signal.aborted || !mountedRef.current) return;
          const code = cause instanceof ContextRewriteApiError ? cause.code : 'unavailable';
          if (code === 'stale_head') setStaleHead(true);
          if (code === 'busy') setRunningReadOnly(true);
          if (code === 'needs_restore_points') {
            setRestorePointsEnabled(false);
            setSaveEnabled(false);
          }
          setPreviewState({ key: previewRequestKey, preview: null, errorCode: code });
        });
    }, PREVIEW_DEBOUNCE_MS);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [backendChanges, baseHead, previewRequestKey, sessionId]);

  const preview =
    previewRequestKey && previewState?.key === previewRequestKey ? previewState.preview : null;
  const previewErrorCode =
    previewRequestKey && previewState?.key === previewRequestKey ? previewState.errorCode : null;

  const builtinTokens = useMemo(
    () =>
      canonicalSystemGroups
        .filter((group) => group.key === 'builtin')
        .reduce((sum, group) => sum + group.totalTokens, 0),
    [canonicalSystemGroups],
  );
  const ownedSystemTokens = useMemo(
    () =>
      canonicalSystemGroups
        .filter((group) => group.key !== 'builtin')
        .reduce((sum, group) => sum + group.totalTokens, 0),
    [canonicalSystemGroups],
  );
  const conversationTokens = useMemo(
    () => conversationBlocks.reduce((sum, block) => sum + Math.max(0, block.estimated_tokens), 0),
    [conversationBlocks],
  );
  const totalTokens = builtinTokens + ownedSystemTokens + conversationTokens;

  const meterSegments = useMemo<ContextMeterSegment[]>(() => {
    const items: ContextMeterSegment[] = [];
    if (builtinTokens > 0) {
      items.push({
        id: 'locked',
        label: t('settings.experimental.contextRewrite.meterLocked'),
        tokens: builtinTokens,
        tone: 'locked',
      });
    }
    if (ownedSystemTokens > 0) {
      items.push({
        id: 'system',
        label: t('settings.experimental.contextRewrite.meterOwnedSystem'),
        tokens: ownedSystemTokens,
        tone: 'system',
      });
    }
    items.push({
      id: 'conversation',
      label: t('settings.experimental.contextRewrite.meterConversation'),
      tokens: Math.max(1, conversationTokens),
      tone: 'conversation',
    });
    return items;
  }, [builtinTokens, conversationTokens, ownedSystemTokens, t]);

  const changeAt = useMemo(
    () => computeMeterChangeAt(builtinTokens + ownedSystemTokens, conversationBlocks, plan),
    [builtinTokens, conversationBlocks, ownedSystemTokens, plan],
  );

  const costLine = useMemo(() => {
    if (counts.total === 0) return undefined;
    if (preview) {
      return formatContextCostLine(preview.tokens, preview.cost_usd, t, i18n.language);
    }
    if (validationError) {
      return formatValidationError(validationError, t);
    }
    if (previewErrorCode) {
      return formatContextError(previewErrorCode, t);
    }
    return t('settings.experimental.contextRewrite.costEstimating');
  }, [counts.total, i18n.language, preview, previewErrorCode, t, validationError]);

  const summaryMeta =
    nextOffset !== null
      ? t('settings.experimental.contextRewrite.headerMetaPartial', {
          loaded: blocks.length,
          count: totalCount || blocks.length,
          tokens: formatContextTokens(totalTokens, t, i18n.language),
        })
      : t('settings.experimental.contextRewrite.headerMeta', {
          count: totalCount || blocks.length,
          tokens: formatContextTokens(totalTokens, t, i18n.language),
        });

  const handleToggleGroup = (key: SystemGroupKey) => {
    setExpandedGroups((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const handleSelectConversationRow = (id: string, event: React.MouseEvent<HTMLButtonElement>) => {
    const isOriginalBlock =
      conversationBlocks.some((block) => block.id === id)
      || listConversationBlocks.some((block) => block.id === id);
    if (!runningReadOnly && isOriginalBlock && (event.metaKey || event.ctrlKey || event.shiftKey)) {
      event.preventDefault();
      if (event.shiftKey && lastClickedConvIdRef.current) {
        const orderedIds = filteredConversationRows
          .filter((row) => row.kind === 'block')
          .map((row) => row.id);
        const start = orderedIds.indexOf(lastClickedConvIdRef.current);
        const end = orderedIds.indexOf(id);
        if (start >= 0 && end >= 0) {
          const [from, to] = start <= end ? [start, end] : [end, start];
          const range = orderedIds.slice(from, to + 1);
          setCheckedIds((prev) => Array.from(new Set([...prev, ...range])));
          return;
        }
      }
      lastClickedConvIdRef.current = id;
      setCheckedIds((prev) =>
        prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id],
      );
      return;
    }

    lastClickedConvIdRef.current = isOriginalBlock ? id : null;
    setInsertDraft(null);
    setSelectedId(id);
  };

  const handleSelectSystemBlock = (id: string) => {
    setInsertDraft(null);
    setSelectedId(id);
  };

  const handleDeleteSelected = () => {
    if (checkedIds.length === 0) return;
    setPlan((prev) => markBlocksDeleted(prev, checkedIds));
    setCheckedIds([]);
    setSavedNotice(false);
  };

  const handleStartInsertAfter = async (afterId: string) => {
    const requestCanonicalKey = currentCanonicalKey;
    const requestBaseHead = baseHead;
    let workingBlocks = blocks;
    let workingConv = conversationBlocks;
    let workingNext = nextOffset;
    let anchor = resolveInsertAnchor(workingConv, workingNext !== null, plan, afterId);

    // If inserting after the last loaded block while more canonical pages exist,
    // or after a search hit whose canonical page hasn't been loaded yet, fetch
    // canonical pages until the true immediate successor (or end) is known.
    if (!anchor.known && workingNext !== null && sessionId) {
      insertAnchorControllerRef.current?.abort();
      const controller = new AbortController();
      insertAnchorControllerRef.current = controller;
      while (!anchor.known && workingNext !== null) {
        try {
          const page = await contextRewriteApi.list(
            sessionId,
            {
              offset: workingNext,
              limit: RECONCILE_PAGE_LIMIT,
              base_head: requestBaseHead || undefined,
            },
            controller.signal,
          );
          if (
            controller.signal.aborted
            || !mountedRef.current
            || canonicalKeyRef.current !== requestCanonicalKey
            || (requestBaseHead && page.base_head !== requestBaseHead)
          ) {
            return;
          }
          const seen = new Set(workingBlocks.map((block) => block.id));
          workingBlocks = [
            ...workingBlocks,
            ...page.blocks.filter((block) => !seen.has(block.id)),
          ];
          workingConv = workingBlocks.filter((block) => block.kind !== 'system');
          workingNext = page.next_offset;
          setBlocks(workingBlocks);
          setTotalCount(page.count);
          setNextOffset(workingNext);
          anchor = resolveInsertAnchor(workingConv, workingNext !== null, plan, afterId);
        } catch (cause) {
          if (
            controller.signal.aborted
            || !mountedRef.current
            || canonicalKeyRef.current !== requestCanonicalKey
          ) {
            return;
          }
          const code = cause instanceof ContextRewriteApiError ? cause.code : 'unavailable';
          if (code === 'stale_head') setStaleHead(true);
          else if (code === 'busy') setRunningReadOnly(true);
          else setLoadErrorCode(code);
          return;
        }
      }
    }

    if (canonicalKeyRef.current !== requestCanonicalKey || !anchor.known) return;
    setInsertDraft({
      afterId,
      before: anchor.before,
      afterInsertTempId: anchor.afterInsertTempId,
      role: 'user',
      text: '',
    });
    setSelectedId(afterId);
  };

  const handleConfirmInsert = () => {
    if (!insertDraft || !insertDraft.text.trim()) return;
    const anchor =
      insertDraft.before !== null || insertDraft.afterInsertTempId !== null
        ? { known: true as const, before: insertDraft.before, afterInsertTempId: insertDraft.afterInsertTempId }
        : resolveInsertAnchor(conversationBlocks, nextOffset !== null, plan, insertDraft.afterId);
    if (!anchor.known) return;
    const firstPos = isInsertFirstPosition(conversationBlocks, plan, insertDraft.afterId);
    const tempId = `ins_${insertCounterRef.current++}`;
    const role: 'user' | 'assistant' = firstPos ? 'user' : insertDraft.role;
    setPlan((prev) =>
      addInsert(prev, { tempId, before: anchor.before, role, text: insertDraft.text }, anchor.afterInsertTempId),
    );
    setInsertDraft(null);
    setSelectedId(isDesktop ? tempId : null);
    setSavedNotice(false);
  };

  const handleDiscard = () => {
    setPlan(EMPTY_EDIT_PLAN);
    setCheckedIds([]);
    setInsertDraft(null);
    setMobileRowMenuId(null);
    setSaveErrorCode(null);
    setSavedNotice(false);
    setSelectedId((prev) => (prev && blocks.some((block) => block.id === prev) ? prev : null));
  };

  const handleRefresh = () => {
    setStaleHead(false);
    setSaveErrorCode(null);
    setRefreshRequest((prev) => ({ nonce: prev.nonce + 1, preservePlan: true }));
  };

  const handleConfirmSave = async () => {
    if (!sessionId || !baseHead || backendChanges.length === 0 || !saveEnabled || !restorePointsEnabled) {
      return;
    }
    setSaving(true);
    setSaveErrorCode(null);
    try {
      await contextRewriteApi.save(sessionId, baseHead, backendChanges);
      if (!mountedRef.current) return;
      setSaveConfirmOpen(false);
      setPlan(EMPTY_EDIT_PLAN);
      setCheckedIds([]);
      setInsertDraft(null);
      setSavedNotice(true);
      setRefreshRequest((prev) => ({ nonce: prev.nonce + 1, preservePlan: false }));
    } catch (cause) {
      if (!mountedRef.current) return;
      const code = cause instanceof ContextRewriteApiError ? cause.code : 'unavailable';
      if (code === 'stale_head') {
        setStaleHead(true);
        setSaveConfirmOpen(false);
      } else if (code === 'busy') {
        setRunningReadOnly(true);
        setSaveConfirmOpen(false);
      } else if (code === 'needs_restore_points') {
        setRestorePointsEnabled(false);
        setSaveEnabled(false);
        setSaveErrorCode(null);
      } else {
        setSaveErrorCode(code);
      }
    } finally {
      if (mountedRef.current) setSaving(false);
    }
  };

  const saveSummaryItems = useMemo<SaveSummaryItem[]>(() => {
    const items: SaveSummaryItem[] = [];
    const seen = new Set<string>();
    for (const row of projectedCanonicalRows) {
      if (!row.change) continue;
      seen.add(row.id);
      items.push({
        id: row.id,
        kind: row.kind === 'insert' ? row.insert.role : row.block.kind,
        change: row.change,
        preview: row.preview,
      });
    }
    // Include pending deletes/edits on blocks discovered via search outside loaded canonical pages.
    for (const id of plan.deletedIds) {
      if (seen.has(id)) continue;
      const discovered = discoveredBlocksById[id];
      if (!discovered) continue;
      seen.add(id);
      items.push({
        id,
        kind: discovered.kind,
        change: 'deleted',
        preview: discovered.preview,
      });
    }
    for (const [id, parts] of Object.entries(plan.edits)) {
      if (seen.has(id) || Object.keys(parts).length === 0) continue;
      const discovered = discoveredBlocksById[id];
      if (!discovered) continue;
      seen.add(id);
      const firstReplacement = Object.values(parts)[0];
      items.push({
        id,
        kind: discovered.kind,
        change: 'edited',
        preview: typeof firstReplacement === 'string' ? firstReplacement.slice(0, 160) : discovered.preview,
      });
    }
    return items;
  }, [discoveredBlocksById, plan.deletedIds, plan.edits, projectedCanonicalRows]);

  // Compute neighbours for the currently selected conversation row or insert slot from canonical order.
  const activeProjectedIndex = useMemo(() => {
    const targetId = insertDraft?.afterId ?? selectedId;
    if (!targetId) return -1;
    return projectedCanonicalRows.findIndex((row) => row.id === targetId);
  }, [insertDraft?.afterId, projectedCanonicalRows, selectedId]);

  const prevNeighbour = activeProjectedIndex > 0 ? projectedCanonicalRows[activeProjectedIndex - 1] : null;
  const nextNeighbour =
    activeProjectedIndex >= 0 && activeProjectedIndex < projectedCanonicalRows.length - 1
      ? projectedCanonicalRows[activeProjectedIndex + 1]
      : null;

  const insertPrevNeighbour = activeProjectedIndex >= 0 ? projectedCanonicalRows[activeProjectedIndex] : null;
  const insertNextNeighbour = nextNeighbour;

  const insertAfterLabel = useMemo(() => {
    if (!insertPrevNeighbour) return '';
    if (insertPrevNeighbour.kind === 'block' && insertPrevNeighbour.block.kind === 'memo') {
      return formatBlockRoleLabel('memo', t);
    }
    return (
      insertPrevNeighbour.preview.slice(0, 24)
      || formatBlockRoleLabel(
        insertPrevNeighbour.kind === 'insert'
          ? insertPrevNeighbour.insert.role
          : insertPrevNeighbour.block.kind,
        t,
      )
    );
  }, [insertPrevNeighbour, t]);

  const saveDormant = restorePointsEnabled && !saveEnabled;
  const canOpenSave =
    restorePointsEnabled && saveEnabled && counts.total > 0 && !validationError && !staleHead && !runningReadOnly && !loading;

  const resolvedTitle = resolveSessionDisplayTitle({
    sessionId,
    title: sessionTitle,
    // The context is the partner's, also when opened from a topic.
    botForSession: (id) => (topicPartner ? botForHandle(topicPartner) : botForSession(id)),
    botDisplayName,
    fallback: t('settings.experimental.contextRewrite.sessionFallbackTitle', {
      suffix: sessionId.slice(-6),
    }),
  });

  const mobileRowMenuRow = useMemo(
    () => (mobileRowMenuId ? projectedCanonicalRows.find((row) => row.id === mobileRowMenuId) ?? null : null),
    [mobileRowMenuId, projectedCanonicalRows],
  );

  const activeSystemGroup = useMemo(() => {
    if (!activeBlock || activeBlock.kind !== 'system') return null;
    const groupKey = classifySystemBlock(activeBlock);
    return canonicalSystemGroups.find((group) => group.key === groupKey) ?? null;
  }, [activeBlock, canonicalSystemGroups]);

  const closePhoneSheet = () => {
    setInsertDraft(null);
    setSelectedId(null);
    setMobileRowMenuId(null);
  };

  const renderPhoneSheet = () => {
    if (saveConfirmOpen) return null;

    if (mobileRowMenuRow) {
      return (
        <PhoneRowMenuSheet
          row={mobileRowMenuRow}
          onInsertAfter={() => void handleStartInsertAfter(mobileRowMenuRow.id)}
          onToggleDeleteOrRemove={() => {
            if (mobileRowMenuRow.kind === 'insert') {
              setPlan((prev) => removeInsert(prev, mobileRowMenuRow.id));
              if (selectedId === mobileRowMenuRow.id) setSelectedId(null);
            } else {
              setPlan((prev) => toggleBlockDelete(prev, mobileRowMenuRow.id));
            }
            setSavedNotice(false);
          }}
          onClose={() => setMobileRowMenuId(null)}
        />
      );
    }

    if (insertDraft) {
      const firstPos = isInsertFirstPosition(conversationBlocks, plan, insertDraft.afterId);
      return (
        <PhoneInsertSheet
          afterLabel={insertAfterLabel}
          role={insertDraft.role}
          firstPosition={firstPos}
          text={insertDraft.text}
          prev={insertPrevNeighbour}
          next={insertNextNeighbour}
          onRoleChange={(role) => setInsertDraft((prev) => (prev ? { ...prev, role } : null))}
          onTextChange={(text) => setInsertDraft((prev) => (prev ? { ...prev, text } : null))}
          onCancel={closePhoneSheet}
          onAdd={handleConfirmInsert}
        />
      );
    }

    if (activeInsert) {
      return (
        <PhoneInsertEditSheet
          insert={activeInsert}
          readOnly={runningReadOnly}
          restorePointsEnabled={restorePointsEnabled}
          saveEnabled={saveEnabled}
          onChangeText={(text) => {
            setPlan((prev) => updateInsertText(prev, activeInsert.tempId, text));
            setSavedNotice(false);
          }}
          onRemove={() => {
            setPlan((prev) => removeInsert(prev, activeInsert.tempId));
            setSelectedId(null);
            setSavedNotice(false);
          }}
          onStartInsertAfter={() => void handleStartInsertAfter(activeInsert.tempId)}
          onClose={closePhoneSheet}
        />
      );
    }

    if (!activeBlock) return null;

    if (activeBlock.kind === 'system') {
      const detailLoading =
        !activeDetailState || (!activeDetailState.detail && !activeDetailState.errorCode);
      return (
        <PhoneSystemSheet
          block={activeBlock}
          groupBlocks={activeSystemGroup?.blocks ?? [activeBlock]}
          text={activeDetailState?.detail?.text ?? activeBlock.preview}
          loading={detailLoading}
          errorMessage={
            activeDetailState?.errorCode ? formatContextError(activeDetailState.errorCode, t) : null
          }
          canOpenFile={canOpenLocalFile}
          openFileError={openFileError}
          onSelectBlock={(id) => setSelectedId(id)}
          onOpenFile={(path) => void handleOpenOwnedFile(path)}
          onRetry={handleRefresh}
          onClose={closePhoneSheet}
        />
      );
    }

    if (!activeDetailState || (!activeDetailState.detail && !activeDetailState.errorCode)) {
      return <PhoneDetailLoadingSheet onClose={closePhoneSheet} />;
    }

    if (activeDetailState.errorCode) {
      return (
        <PhoneDetailErrorSheet
          message={formatContextError(activeDetailState.errorCode, t)}
          onRetry={handleRefresh}
          onClose={closePhoneSheet}
        />
      );
    }

    const detail = activeDetailState.detail!;
    const parts = detail.parts ?? [];
    const blockDeleted = isBlockDeleted(plan, activeBlock.id);
    const blockEdits = plan.edits[activeBlock.id] ?? {};

    if (activeBlock.kind === 'tool') {
      return (
        <PhoneToolPairSheet
          block={activeBlock}
          parts={parts}
          partEdits={blockEdits}
          deleted={blockDeleted}
          readOnly={runningReadOnly}
          onEditPart={(partIndex, nextText, originalText) => {
            setPlan((prev) => setPartEdit(prev, activeBlock.id, partIndex, nextText, originalText));
            setSavedNotice(false);
          }}
          onToggleDelete={() => {
            setPlan((prev) => toggleBlockDelete(prev, activeBlock.id));
            setSavedNotice(false);
          }}
          onStartInsertAfter={() => void handleStartInsertAfter(activeBlock.id)}
          onClose={closePhoneSheet}
        />
      );
    }

    return (
      <PhoneEditSheet
        block={activeBlock}
        parts={parts}
        partEdits={blockEdits}
        deleted={blockDeleted}
        readOnly={runningReadOnly}
        restorePointsEnabled={restorePointsEnabled}
        saveEnabled={saveEnabled}
        onEditPart={(partIndex, nextText, originalText) => {
          setPlan((prev) => setPartEdit(prev, activeBlock.id, partIndex, nextText, originalText));
          setSavedNotice(false);
        }}
        onClose={closePhoneSheet}
      />
    );
  };

  const renderRightPane = () => {
    const onBack = undefined;
    const paneCostHint = staleHead
      ? ''
      : !restorePointsEnabled
        ? t('settings.experimental.contextRewrite.paneCostHintNeedsRestorePoints')
        : saveDormant
          ? t('settings.experimental.contextRewrite.paneCostHintDormant')
          : t('settings.experimental.contextRewrite.paneCostHint');

    if (insertDraft) {
      const firstPos = isInsertFirstPosition(conversationBlocks, plan, insertDraft.afterId);
      return (
        <ContextInsertPane
          afterLabel={insertAfterLabel}
          role={insertDraft.role}
          firstPosition={firstPos}
          text={insertDraft.text}
          prev={insertPrevNeighbour}
          next={insertNextNeighbour}
          onRoleChange={(role) => setInsertDraft((prev) => (prev ? { ...prev, role } : null))}
          onTextChange={(text) => setInsertDraft((prev) => (prev ? { ...prev, text } : null))}
          onCancel={() => setInsertDraft(null)}
          onAdd={handleConfirmInsert}
          onBack={onBack}
        />
      );
    }

    if (activeInsert) {
      return (
        <ContextInsertEditPane
          insert={activeInsert}
          readOnly={runningReadOnly}
          prev={prevNeighbour}
          next={nextNeighbour}
          costHint={paneCostHint}
          onChangeText={(text) => {
            setPlan((prev) => updateInsertText(prev, activeInsert.tempId, text));
            setSavedNotice(false);
          }}
          onRemove={() => {
            setPlan((prev) => removeInsert(prev, activeInsert.tempId));
            setSelectedId(null);
            setSavedNotice(false);
          }}
          onStartInsertAfter={() => void handleStartInsertAfter(activeInsert.tempId)}
          onBack={onBack}
        />
      );
    }

    if (!activeBlock) {
      return <ContextEmptyPane />;
    }

    if (!activeDetailState || (!activeDetailState.detail && !activeDetailState.errorCode)) {
      return <ContextLoadingPane onBack={onBack} />;
    }

    if (activeDetailState.errorCode) {
      return (
        <ContextErrorPane
          message={formatContextError(activeDetailState.errorCode, t)}
          onRetry={handleRefresh}
          onBack={onBack}
        />
      );
    }

    const detail = activeDetailState.detail!;
    if (activeBlock.kind === 'system') {
      return (
        <ContextLockedPane
          block={activeBlock}
          text={detail.text ?? activeBlock.preview}
          canOpenFile={canOpenLocalFile}
          onOpenFile={(path) => void handleOpenOwnedFile(path)}
          openFileError={openFileError}
          onBack={onBack}
        />
      );
    }

    const parts = detail.parts ?? [];
    const blockDeleted = isBlockDeleted(plan, activeBlock.id);
    const blockEdits = plan.edits[activeBlock.id] ?? {};

    if (activeBlock.kind === 'tool') {
      return (
        <ContextToolPairPane
          block={activeBlock}
          parts={parts}
          partEdits={blockEdits}
          deleted={blockDeleted}
          readOnly={runningReadOnly}
          costHint={paneCostHint}
          onEditPart={(partIndex, nextText, originalText) => {
            setPlan((prev) => setPartEdit(prev, activeBlock.id, partIndex, nextText, originalText));
            setSavedNotice(false);
          }}
          onToggleDelete={() => {
            setPlan((prev) => toggleBlockDelete(prev, activeBlock.id));
            setSavedNotice(false);
          }}
          onStartInsertAfter={() => void handleStartInsertAfter(activeBlock.id)}
          onBack={onBack}
        />
      );
    }

    return (
      <ContextEditPane
        block={activeBlock}
        parts={parts}
        partEdits={blockEdits}
        deleted={blockDeleted}
        readOnly={runningReadOnly}
        prev={prevNeighbour}
        next={nextNeighbour}
        costHint={paneCostHint}
        onEditPart={(partIndex, nextText, originalText) => {
          setPlan((prev) => setPartEdit(prev, activeBlock.id, partIndex, nextText, originalText));
          setSavedNotice(false);
        }}
        onToggleDelete={() => {
          setPlan((prev) => toggleBlockDelete(prev, activeBlock.id));
          setSavedNotice(false);
        }}
        onStartInsertAfter={() => handleStartInsertAfter(activeBlock.id)}
        onBack={onBack}
      />
    );
  };

  if (!isDesktop) {
    const phoneRootStyle: React.CSSProperties | undefined =
      phoneKeyboard.visibleHeight !== null
        ? {
            height: `${phoneKeyboard.visibleHeight}px`,
            maxHeight: `${phoneKeyboard.visibleHeight}px`,
          }
        : undefined;

    return (
      <div
        ref={phoneRootRef}
        data-context-rewrite-page=""
        style={phoneRootStyle}
        className="page-glow-settings flex h-full max-h-[var(--app-vvh,100dvh)] min-h-0 flex-1 flex-col"
      >
        <PhoneContextHead
          title={resolvedTitle}
          meta={!loading && !loadErrorCode ? summaryMeta : ''}
          segments={meterSegments}
          changeAt={runningReadOnly ? null : changeAt}
        />

        <div className="min-h-0 flex-1 overflow-y-auto">
          {runningReadOnly && (
            <div
              role="alert"
              data-context-running-banner=""
              className="mx-3 mt-3 flex flex-col gap-2.5 rounded-xl border border-gold/40 bg-gold/10 px-3.5 py-2.5 text-[13px] leading-relaxed text-gold-ink"
            >
              <span className="flex items-start gap-2">
                <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
                <span>{t('settings.experimental.contextRewrite.phoneRunningBanner')}</span>
              </span>
              <Button
                type="button"
                variant="outline"
                size="xs"
                className="w-fit"
                onClick={handleRefresh}
              >
                <RefreshCw className="size-3.5" aria-hidden="true" />
                {t('settings.experimental.contextRewrite.refresh')}
              </Button>
            </div>
          )}

          {!loading && !loadErrorCode && !restorePointsEnabled && (
            <div
              role="status"
              data-context-needs-restore-points=""
              className="mx-3 mt-3 flex flex-col gap-1.5 rounded-xl border border-gold/40 bg-gold/10 px-3.5 py-2.5 text-[12.5px] text-gold-ink"
            >
              <span className="flex items-start gap-2">
                <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
                <span>{t('settings.experimental.contextRewrite.errors.needsRestorePoints')}</span>
              </span>
              <Link
                to="/settings/experimental"
                className="w-fit font-medium text-cyan-ink hover:underline"
              >
                {t('settings.experimental.contextRewrite.openExperimentalSettings')}
              </Link>
            </div>
          )}

          {validationError && (
            <div
              role="alert"
              className="mx-3 mt-3 flex items-start gap-2 rounded-xl border border-destructive/35 bg-destructive/10 px-3.5 py-2.5 text-[12.5px] text-destructive-ink"
            >
              <AlertCircle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
              <span>{formatValidationError(validationError, t)}</span>
            </div>
          )}

          {savedNotice && (
            <div
              role="status"
              className="mx-3 mt-3 flex items-center gap-2 rounded-xl border border-mint/35 bg-mint-soft/60 px-3.5 py-2 text-[12.5px] text-mint-ink"
            >
              <Info className="size-4 shrink-0" aria-hidden="true" />
              <span>{t('settings.experimental.contextRewrite.savedNotice')}</span>
            </div>
          )}

          {loading ? (
            <div className="flex items-center justify-center gap-2 py-16 text-[13px] text-muted">
              <Loader2 className="size-4 animate-spin" aria-hidden="true" />
              <span>{t('settings.experimental.contextRewrite.loadingList')}</span>
            </div>
          ) : loadErrorCode ? (
            <div
              role="alert"
              className="mx-3 mt-3 flex flex-col items-start gap-3 rounded-xl border border-destructive/35 bg-destructive/10 p-4 text-[13px] text-destructive-ink"
            >
              <span className="flex items-center gap-2 font-medium">
                <AlertCircle className="size-4 shrink-0" aria-hidden="true" />
                <span>{formatContextError(loadErrorCode, t)}</span>
              </span>
              <div className="flex items-center gap-3">
                <Button type="button" variant="outline" size="xs" onClick={handleRefresh}>
                  <RefreshCw className="size-3.5" aria-hidden="true" />
                  {t('settings.experimental.contextRewrite.refresh')}
                </Button>
                {loadErrorCode === 'feature_off' && (
                  <Link
                    to="/settings/experimental"
                    className="text-[12.5px] font-medium text-cyan-ink hover:underline"
                  >
                    {t('settings.experimental.contextRewrite.openExperimentalSettings')}
                  </Link>
                )}
              </div>
            </div>
          ) : runningReadOnly && blocks.length === 0 ? null : (
            <>
              <PhoneContextList
                systemGroups={canonicalSystemGroups}
                conversationRows={projectedCanonicalRows}
                activeId={mobileRowMenuId ?? selectedId}
                activeSystemGroupKey={activeSystemGroup?.key ?? null}
                readOnly={runningReadOnly}
                hasMore={nextOffset !== null}
                loadingMore={loadingMore}
                onSelectSystemGroup={(group) => {
                  const first = group.blocks[0];
                  if (!first) return;
                  setMobileRowMenuId(null);
                  setInsertDraft(null);
                  setSelectedId(first.id);
                }}
                onSelectRow={(id) => {
                  setMobileRowMenuId(null);
                  setInsertDraft(null);
                  setSelectedId(id);
                }}
                onOpenRowMenu={(row) => {
                  setInsertDraft(null);
                  setMobileRowMenuId(row.id);
                }}
                onLoadMore={() => void handleLoadMore()}
              />
              {!runningReadOnly && counts.total === 0 && !staleHead && saveDormant && (
                <p className="px-5 pb-4 text-[12px] leading-relaxed text-muted">
                  {t('settings.experimental.contextRewrite.saveDormantNote')}
                </p>
              )}
            </>
          )}
        </div>

        {!loading && !loadErrorCode && !runningReadOnly && (counts.total > 0 || staleHead) && (
          <PhoneSaveBar
            pendingCount={counts.total}
            counts={counts}
            costLine={costLine ?? t('settings.experimental.contextRewrite.costMinimal')}
            stale={staleHead}
            canSave={canOpenSave}
            restorePointsEnabled={restorePointsEnabled}
            saveEnabled={saveEnabled}
            onDiscard={handleDiscard}
            onRefresh={handleRefresh}
            onOpenSave={() => {
              setSaveErrorCode(null);
              setSaveConfirmOpen(true);
            }}
          />
        )}

        {renderPhoneSheet()}

        <ContextRewriteSaveDialog
          open={saveConfirmOpen}
          onOpenChange={setSaveConfirmOpen}
          items={saveSummaryItems}
          costLine={costLine ?? t('settings.experimental.contextRewrite.costMinimal')}
          warnings={preview?.warnings ?? []}
          restorePointsEnabled={restorePointsEnabled}
          saveEnabled={saveEnabled}
          saving={saving}
          errorMessage={saveErrorCode ? formatContextError(saveErrorCode, t) : null}
          autoPointPreviewName={defaultAutoPointPreviewName}
          onConfirm={() => void handleConfirmSave()}
        />
      </div>
    );
  }

  return (
    <div
      data-context-rewrite-page=""
      className="relative isolate flex h-full min-h-0 flex-1 flex-col gap-3 overflow-clip px-6 pb-5 pt-5"
    >
      {/* Align the settings gradient to full viewport coordinates without
          `background-attachment: fixed`: the desktop editor pane ends at the
          viewport's bottom-right edge, so a `w-screen h-screen` layer anchored
          at `bottom-0 right-0` keeps identical gradient geometry behind the
          rail and header while staying clipped inside the pane. */}
      <div
        aria-hidden="true"
        data-context-rewrite-glow=""
        className="pointer-events-none absolute bottom-0 right-0 -z-10 h-screen w-screen page-glow-settings"
      />
      {/* Header */}
      <div className="flex shrink-0 flex-wrap items-end justify-between gap-4">
        <div className="flex min-w-0 flex-col gap-1">
          <Link
            to="/settings/experimental/source-filter/context"
            className="inline-flex w-fit items-center gap-1 text-[12px] font-medium text-muted hover:text-foreground"
          >
            <ArrowLeft className="size-3.5" aria-hidden="true" />
            {t('settings.experimental.sourceFilter.title')}
          </Link>
          <div className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-1">
            <h1 className="truncate text-[22px] font-bold leading-tight tracking-[-0.3px] text-foreground md:text-[24px]">
              {resolvedTitle}
            </h1>
            {!loading && !loadErrorCode && (
              <span className="shrink-0 text-[13px] tabular-nums text-muted">{summaryMeta}</span>
            )}
          </div>
        </div>

        <div className="hidden shrink-0 items-center gap-2 md:flex">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            data-context-discard=""
            disabled={counts.total === 0}
            onClick={handleDiscard}
          >
            {t('settings.experimental.contextRewrite.discard')}
          </Button>
          <Button
            type="button"
            variant="brand"
            size="sm"
            data-context-save-trigger=""
            disabled={!canOpenSave}
            className="px-5"
            onClick={() => {
              setSaveErrorCode(null);
              setSaveConfirmOpen(true);
            }}
          >
            {t('settings.experimental.contextRewrite.saveAndApply')}
          </Button>
        </div>
      </div>

      {/* Stale strip */}
      {staleHead && (
        <div
          role="alert"
          data-context-stale-strip=""
          className="flex shrink-0 flex-wrap items-center justify-between gap-3 rounded-xl border border-destructive/35 bg-destructive/10 px-4 py-2.5 text-[12.5px] text-destructive-ink shadow-elevation-1 md:px-5"
        >
          <span className="flex flex-wrap items-center gap-2 font-medium">
            <TriangleAlert className="size-4 shrink-0" aria-hidden="true" />
            <span>{t('settings.experimental.contextRewrite.staleBannerTitle')}</span>
            {counts.total > 0 && (
              <span className="font-normal text-muted">
                {t('settings.experimental.contextRewrite.staleBannerKeepEdits', {
                  count: counts.total,
                })}
              </span>
            )}
          </span>
          <Button
            type="button"
            variant="destructive"
            size="xs"
            data-context-stale-refresh=""
            className="shrink-0"
            onClick={handleRefresh}
          >
            <RefreshCw className="size-3.5" aria-hidden="true" />
            {t('settings.experimental.contextRewrite.refresh')}
          </Button>
        </div>
      )}

      {/* Running read-only banner */}
      {runningReadOnly && (
        <div
          role="status"
          data-context-running-banner=""
          className="flex shrink-0 flex-wrap items-center justify-between gap-3 rounded-xl border border-gold/40 bg-gold/10 px-4 py-2.5 text-[12.5px] text-gold-ink"
        >
          <span className="flex items-center gap-2 font-medium">
            <Info className="size-4 shrink-0" aria-hidden="true" />
            <span>{t('settings.experimental.contextRewrite.errors.busy')}</span>
          </span>
          <Button type="button" variant="outline" size="xs" onClick={handleRefresh}>
            <RefreshCw className="size-3.5" aria-hidden="true" />
            {t('settings.experimental.contextRewrite.refresh')}
          </Button>
        </div>
      )}

      {/* Needs restore points banner */}
      {!loading && !loadErrorCode && !restorePointsEnabled && (
        <div
          role="status"
          data-context-needs-restore-points=""
          className="flex shrink-0 flex-wrap items-center justify-between gap-3 rounded-xl border border-gold/40 bg-gold/10 px-4 py-2.5 text-[12.5px] text-gold-ink"
        >
          <span className="flex items-center gap-2">
            <TriangleAlert className="size-4 shrink-0" aria-hidden="true" />
            <span>{t('settings.experimental.contextRewrite.errors.needsRestorePoints')}</span>
          </span>
          <Link
            to="/settings/experimental"
            className="shrink-0 font-medium text-cyan-ink hover:underline"
          >
            {t('settings.experimental.contextRewrite.openExperimentalSettings')}
          </Link>
        </div>
      )}

      {/* Saved notice */}
      {savedNotice && (
        <div
          role="status"
          className="flex shrink-0 items-center gap-2 rounded-xl border border-mint/35 bg-mint-soft/60 px-4 py-2 text-[12.5px] text-mint-ink"
        >
          <Info className="size-4 shrink-0" aria-hidden="true" />
          <span>{t('settings.experimental.contextRewrite.savedNotice')}</span>
        </div>
      )}

      {/* Main body */}
      {loading ? (
        <div className="flex flex-1 items-center justify-center gap-2 py-16 text-[13px] text-muted">
          <Loader2 className="size-4 animate-spin" aria-hidden="true" />
          <span>{t('settings.experimental.contextRewrite.loadingList')}</span>
        </div>
      ) : loadErrorCode ? (
        <div
          role="alert"
          className="flex flex-col items-start gap-3 rounded-xl border border-destructive/35 bg-destructive/10 p-5 text-[13px] text-destructive-ink"
        >
          <span className="flex items-center gap-2 font-medium">
            <AlertCircle className="size-4 shrink-0" aria-hidden="true" />
            <span>{formatContextError(loadErrorCode, t)}</span>
          </span>
          <div className="flex items-center gap-3">
            <Button type="button" variant="outline" size="xs" onClick={handleRefresh}>
              <RefreshCw className="size-3.5" aria-hidden="true" />
              {t('settings.experimental.contextRewrite.refresh')}
            </Button>
            {loadErrorCode === 'feature_off' && (
              <Link
                to="/settings/experimental"
                className="text-[12.5px] font-medium text-cyan-ink hover:underline"
              >
                {t('settings.experimental.contextRewrite.openExperimentalSettings')}
              </Link>
            )}
          </div>
        </div>
      ) : (
        <>
          <ContextRewriteMeter
            segments={meterSegments}
            changeAt={changeAt}
            pendingCount={counts.total}
            counts={counts}
            costLine={costLine}
            idleLine={
              saveDormant
                ? t('settings.experimental.contextRewrite.saveDormantMeterNote')
                : t('settings.experimental.contextRewrite.meterIdle')
            }
            dormantNote={
              saveDormant
                ? t('settings.experimental.contextRewrite.saveDormantNote')
                : undefined
            }
            stale={staleHead}
            totalLabel={
              nextOffset !== null
                ? t('settings.experimental.contextRewrite.meterLoadedTotal', {
                    tokens: formatContextTokens(totalTokens, t, i18n.language),
                  })
                : t('settings.experimental.contextRewrite.meterTotal', {
                    tokens: formatContextTokens(totalTokens, t, i18n.language),
                  })
            }
          />

          <div className="grid min-h-0 flex-1 grid-cols-[380px_minmax(0,1fr)] gap-3">
            <ContextRewriteList
              query={query}
              onQueryChange={setQuery}
              filter={filter}
              onFilterChange={setFilter}
              systemGroups={listSystemGroups}
              expandedGroups={expandedGroups}
              onToggleGroup={handleToggleGroup}
              conversationRows={filteredConversationRows}
              activeId={selectedId}
              checkedIds={checkedIds}
              readOnly={runningReadOnly}
              onSelectBlock={handleSelectConversationRow}
              onSelectSystemBlock={handleSelectSystemBlock}
              onDeleteSelected={handleDeleteSelected}
              onClearSelected={() => setCheckedIds([])}
              ghostAfterId={insertDraft?.afterId ?? null}
              ghostDraft={insertDraft ? { role: insertDraft.role, text: insertDraft.text } : null}
              hasMore={
                isSearchActive
                  ? (currentSearchMatches && !searchState.failed ? searchState.nextOffset !== null : false)
                  : nextOffset !== null
              }
              loadingMore={loadingMore}
              onLoadMore={() => void handleLoadMore()}
              searching={searching}
              searchFailed={searchFailed}
              onRetrySearch={() => setSearchRetryNonce((n) => n + 1)}
            />
            {renderRightPane()}
          </div>
        </>
      )}

      <ContextRewriteSaveDialog
        open={saveConfirmOpen}
        onOpenChange={setSaveConfirmOpen}
        items={saveSummaryItems}
        costLine={costLine ?? t('settings.experimental.contextRewrite.costMinimal')}
        warnings={preview?.warnings ?? []}
        restorePointsEnabled={restorePointsEnabled}
        saveEnabled={saveEnabled}
        saving={saving}
        errorMessage={saveErrorCode ? formatContextError(saveErrorCode, t) : null}
        autoPointPreviewName={defaultAutoPointPreviewName}
        onConfirm={() => void handleConfirmSave()}
      />
    </div>
  );
};
