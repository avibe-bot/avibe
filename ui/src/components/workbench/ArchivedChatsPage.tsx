import {
  memo,
  useCallback,
  useContext,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import clsx from 'clsx';
import { Archive, ChevronDown, ChevronLeft, Loader2, RotateCw } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { SearchBox } from '@/components/ui/search-box';
import { SkeletonShimmer } from '@/components/ui/skeleton';
import { useApi, type ArchivedChatRow } from '@/context/ApiContext';
import { useBots } from '@/context/BotsContext';
import { ToastContext } from '@/context/ToastContext';
import type { Bot } from '@/lib/bots';
import {
  appShellIntersectionRoot,
  holdArchivedForChatReturn,
  markArchivedRestored,
  readArchivedLoadedCount,
  readArchivedScroll,
  readArchivedSearchQuery,
  readScrollSurfaceTop,
  readScrollSurfaceViewport,
  rememberArchivedLoadedCount,
  rememberArchivedScroll,
  rememberArchivedSearchQuery,
  resolveAppShellScrollSurface,
  subscribeScrollSurface,
  writeScrollSurfaceTop,
} from '@/lib/mobileProjectsListMemory';
import { formatLocalDateTime, formatRelativeTime } from '@/lib/relativeTime';
import { useIsDesktop } from '@/lib/useIsDesktop';

import { BotFace } from './bots/BotFace';
import { TextLine } from './mobileProjectCardsSkeleton';
import { WorkbenchPageHeader } from './WorkbenchPageHeader';

const PAGE_SIZE = 30;
const RELOAD_BATCH_LIMIT = 200;
const SEARCH_DEBOUNCE_MS = 200;
const SSE_RELOAD_COALESCE_MS = 250;
// Fixed row strides (outer row height including vertical breathing room) so
// spacer offsets stay pixel-exact on both desktop (1-line) and phone (2-line).
const DESKTOP_ROW_STRIDE = 50;
const PHONE_ROW_STRIDE = 58;
const WINDOW_THRESHOLD = 48;
const WINDOW_OVERSCAN = 12;

const TITLE_WIDTHS = ['w-[68%]', 'w-[54%]', 'w-[62%]', 'w-[46%]', 'w-[58%]'];
const PROJECT_WIDTHS = ['w-[34%]', 'w-[28%]', 'w-[40%]', 'w-[24%]', 'w-[32%]'];

function ArchivedRowsSkeleton({ rows, isDesktop }: { rows: number; isDesktop: boolean }) {
  const { t } = useTranslation();
  return (
    <SkeletonShimmer label={t('common.loading')} className="flex flex-col rounded-lg">
      {Array.from({ length: rows }, (_, index) =>
        isDesktop ? (
          <div key={index} className="flex h-[50px] items-center gap-4 px-3 py-2">
            <TextLine
              textClass="flex-1 text-scope-row leading-5"
              barClass={clsx('h-2.5', TITLE_WIDTHS[index % TITLE_WIDTHS.length])}
            />
            <TextLine
              textClass="w-56 shrink-0 text-scope-body leading-4 lg:w-64"
              barClass={clsx('h-2', PROJECT_WIDTHS[index % PROJECT_WIDTHS.length])}
            />
            <TextLine textClass="w-24 shrink-0 text-scope-meta leading-4 lg:w-28" barClass="ml-auto h-2 w-12" />
            <span className="mr-2 w-[5.5rem] shrink-0" aria-hidden="true" />
          </div>
        ) : (
          <div key={index} className="flex h-[58px] flex-col justify-center gap-1 px-3 py-2">
            <div className="flex items-center gap-2">
              <TextLine
                textClass="flex-1 text-scope-row leading-5"
                barClass={clsx('h-2.5', TITLE_WIDTHS[index % TITLE_WIDTHS.length])}
              />
              <TextLine textClass="text-scope-meta leading-4" barClass="h-2 w-7" />
            </div>
            <TextLine
              textClass="text-scope-body leading-4"
              barClass={clsx('h-2', PROJECT_WIDTHS[index % PROJECT_WIDTHS.length])}
            />
          </div>
        ),
      )}
    </SkeletonShimmer>
  );
}

function mergeArchivedRows(existing: ArchivedChatRow[], incoming: ArchivedChatRow[]): ArchivedChatRow[] {
  const seen = new Set(existing.map((row) => row.id));
  const merged = [...existing];
  for (const row of incoming) {
    if (seen.has(row.id)) continue;
    seen.add(row.id);
    merged.push(row);
  }
  return merged;
}

function isEditableElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  const tag = target.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
}

interface ArchivedRowProps {
  row: ArchivedChatRow;
  isDesktop: boolean;
  idPrefix: string;
  partnerBot: Bot | undefined;
  partnerName: string | null;
  botsListed: boolean;
  restoring: boolean;
  listFormatter: Intl.ListFormat;
  t: TFunction;
  onOpen: () => void;
  onRestore: (row: ArchivedChatRow) => void;
}

const ArchivedRow = memo(function ArchivedRow({
  row,
  isDesktop,
  idPrefix,
  partnerBot,
  partnerName,
  botsListed,
  restoring,
  listFormatter,
  t,
  onOpen,
  onRestore,
}: ArchivedRowProps) {
  const displayTitle = row.title?.trim() || t('workbench.untitledSession');
  const projectName = row.project_name?.trim() || null;
  const partnerHandle = row.partner?.trim() || null;
  // For a partner's topic whose partner is still in the roster, show its face +
  // partner name (with Project behind it). If the roster is not known yet
  // (`!botsListed`), keep the Project as the small word rather than treating
  // unknown as removed; once `botsListed` confirms the partner is gone, render
  // title alone with nothing invented.
  const secondary = partnerName
    ? projectName
      ? t('archived.partnerInProject', { partner: partnerName, project: projectName })
      : partnerName
    : partnerHandle && botsListed
      ? null
      : projectName;
  const relativeTime = formatRelativeTime(row.archived_at, t);
  const absoluteTime = formatLocalDateTime(row.archived_at);
  const ariaLabel = listFormatter.format(
    [displayTitle, secondary, relativeTime].filter((part): part is string => Boolean(part)),
  );
  const canRestore = row.restorable === true;
  const titleId = `${idPrefix}-title-${row.id}`;
  const restoreId = `${idPrefix}-restore-${row.id}`;
  const handleRestoreClick = useCallback(() => {
    onRestore(row);
  }, [onRestore, row]);

  if (isDesktop) {
    return (
      <div className="h-[50px] py-[1px]">
        <div className="flex h-12 min-w-0 items-center gap-2 rounded-lg transition-colors hover:bg-wash">
          <Link
            to={`/chat/${encodeURIComponent(row.id)}`}
            state={{ archivedChat: row }}
            data-archived-row={row.id}
            aria-label={ariaLabel}
            onClick={onOpen}
            className="press press-surface grid h-full min-w-0 flex-1 grid-cols-[minmax(0,1fr)_14rem_6rem] items-center gap-4 rounded-lg px-3 text-left active:bg-wash-press lg:grid-cols-[minmax(0,1fr)_16rem_7rem]"
          >
            <span id={titleId} className="min-w-0 truncate text-scope-row font-medium leading-5 text-foreground">
              {displayTitle}
            </span>
            <span className="flex min-w-0 items-center gap-2 text-scope-body leading-4 text-muted">
              {partnerBot && partnerName ? (
                <span aria-hidden="true" className="inline-grid size-5 shrink-0 place-items-center">
                  <BotFace avatar={partnerBot.avatar} name={partnerName} size={20} inList />
                </span>
              ) : null}
              {secondary ? <span className="min-w-0 truncate">{secondary}</span> : null}
            </span>
            <span
              title={absoluteTime || undefined}
              className="truncate text-right text-scope-meta leading-4 text-muted tabular-nums"
            >
              {relativeTime}
            </span>
          </Link>
          <div className="mr-2 flex w-[5.5rem] shrink-0 justify-end">
            {canRestore ? (
              <Button
                id={restoreId}
                type="button"
                variant="outline"
                size="xs"
                data-archived-restore={row.id}
                aria-labelledby={`${restoreId} ${titleId}`}
                disabled={restoring}
                onClick={handleRestoreClick}
              >
                {restoring ? <Loader2 className="size-3 animate-spin" aria-hidden="true" /> : null}
                {t('chat.archived.restore')}
              </Button>
            ) : null}
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="h-[58px] py-[1px]">
      <div className="flex h-14 min-w-0 items-center gap-1 rounded-lg transition-colors hover:bg-wash">
        <Link
          to={`/chat/${encodeURIComponent(row.id)}`}
          state={{ archivedChat: row }}
          data-archived-row={row.id}
          aria-label={ariaLabel}
          onClick={onOpen}
          className="press press-surface flex h-full min-w-0 flex-1 items-center gap-2.5 rounded-lg px-3 py-2 text-left active:bg-wash-press"
        >
          {partnerBot && partnerName ? (
            <span aria-hidden="true" className="inline-grid size-6 shrink-0 place-items-center">
              <BotFace avatar={partnerBot.avatar} name={partnerName} size={24} inList />
            </span>
          ) : null}
          <span className="flex min-w-0 flex-1 flex-col gap-0.5">
            <span className="flex items-center gap-2">
              <span id={titleId} className="min-w-0 flex-1 truncate text-scope-row font-medium leading-5 text-foreground">
                {displayTitle}
              </span>
              <span
                title={absoluteTime || undefined}
                className="shrink-0 text-scope-meta leading-4 text-muted tabular-nums"
              >
                {relativeTime}
              </span>
            </span>
            {secondary ? (
              <span className="truncate text-scope-body leading-4 text-muted">
                {secondary}
              </span>
            ) : null}
          </span>
        </Link>
        {canRestore ? (
          <Button
            id={restoreId}
            type="button"
            variant="outline"
            size="xs"
            data-archived-restore={row.id}
            aria-labelledby={`${restoreId} ${titleId}`}
            disabled={restoring}
            onClick={handleRestoreClick}
            className="mr-2 shrink-0"
          >
            {restoring ? <Loader2 className="size-3 animate-spin" aria-hidden="true" /> : null}
            {t('chat.archived.restore')}
          </Button>
        ) : null}
      </div>
    </div>
  );
});

/** Lightweight fixed-stride windowing for `/archived` once loaded rows grow past
 *  `WINDOW_THRESHOLD`, keeping mounted DOM nodes bounded on both desktop (`window`
 *  scrolling) and phone (`#app-shell-scroll`). */
function useArchivedRowWindow(
  listRef: React.RefObject<HTMLDivElement | null>,
  totalRows: number,
  stride: number,
  active: boolean,
): { start: number; end: number; topPad: number; bottomPad: number } {
  const windowed = active && totalRows > WINDOW_THRESHOLD;
  const [range, setRange] = useState<{ start: number; end: number }>({
    start: 0,
    end: Math.min(totalRows, WINDOW_THRESHOLD),
  });

  const computeRange = useCallback((): { start: number; end: number } => {
    if (!windowed) return { start: 0, end: totalRows };
    const surface = resolveAppShellScrollSurface();
    const viewport = readScrollSurfaceViewport(surface);
    const listEl = listRef.current;
    let visibleTop: number;
    if (listEl) {
      const rect = listEl.getBoundingClientRect();
      // In real browsers rect.height > 0 so viewport.top - rect.top gives exact
      // scrolled offset past the list's top edge (independent of header height).
      // In jsdom (no layout engine, rect.height === 0), fall back to scrollTop.
      visibleTop = rect.height > 0
        ? Math.max(0, viewport.top - rect.top)
        : readScrollSurfaceTop(surface);
    } else {
      visibleTop = readScrollSurfaceTop(surface);
    }
    const start = Math.max(0, Math.floor(visibleTop / stride) - WINDOW_OVERSCAN);
    const end = Math.min(totalRows, Math.ceil((visibleTop + viewport.height) / stride) + WINDOW_OVERSCAN);
    return { start, end: Math.max(start, end) };
  }, [listRef, stride, totalRows, windowed]);

  useLayoutEffect(() => {
    if (!windowed) return;
    const sync = () => {
      const next = computeRange();
      setRange((prev) => (prev.start === next.start && prev.end === next.end ? prev : next));
    };
    sync();
    const surface = resolveAppShellScrollSurface();
    let rafId: number | null = null;
    const onScrollOrResize = () => {
      if (rafId !== null) return;
      rafId = window.requestAnimationFrame(() => {
        rafId = null;
        sync();
      });
    };
    const unsubscribe = subscribeScrollSurface(surface, onScrollOrResize);
    window.addEventListener('resize', onScrollOrResize, { passive: true });
    return () => {
      unsubscribe();
      window.removeEventListener('resize', onScrollOrResize);
      if (rafId !== null) window.cancelAnimationFrame(rafId);
    };
  }, [computeRange, windowed]);

  if (!windowed) {
    return { start: 0, end: totalRows, topPad: 0, bottomPad: 0 };
  }
  const start = Math.min(range.start, totalRows);
  const end = Math.min(Math.max(range.end, start), totalRows);
  return {
    start,
    end,
    topPad: start * stride,
    bottomPad: Math.max(0, totalRows - end) * stride,
  };
}

/**
 * The `/archived` page: newest archived chats first, wide columnar desktop frame
 * (`max-w-[1200px]`, matching Vaults & Skills) with server-paged search over title,
 * partner, and Project; folds into the compact two-line phone layout below `md`.
 * Fixed-height windowing keeps mounted DOM nodes bounded as pages load.
 */
export function ArchivedChatsPage() {
  const { t, i18n } = useTranslation();
  const idPrefix = useId();
  const api = useApi();
  const { botForHandle, displayName, listed: botsListed } = useBots();
  const toast = useContext(ToastContext);
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const isDesktop = useIsDesktop();

  const initialQuery = searchParams.get('q') ?? readArchivedSearchQuery();
  const [query, setQuery] = useState(initialQuery);
  const [appliedQuery, setAppliedQuery] = useState(() => initialQuery.trim());
  const [rows, setRows] = useState<ArchivedChatRow[] | null>(null);
  const [total, setTotal] = useState<number | null>(null);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [reloading, setReloading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState(false);
  const [loadMoreError, setLoadMoreError] = useState(false);
  const [restoringIds, setRestoringIds] = useState<ReadonlySet<string>>(() => new Set());
  const [focusTick, setFocusTick] = useState(0);

  const restoringIdsRef = useRef(new Set<string>());
  const rowsRef = useRef<ArchivedChatRow[]>([]);
  const queryRef = useRef(query);
  const appliedQueryRef = useRef(appliedQuery);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const listBodyRef = useRef<HTMLDivElement>(null);
  const pendingFocusRef = useRef<{ rowId: string; candidates: string[] } | null>(null);

  useLayoutEffect(() => {
    rowsRef.current = rows ?? [];
    queryRef.current = query;
    appliedQueryRef.current = appliedQuery;
  }, [rows, query, appliedQuery]);

  const generationRef = useRef(0);
  const loadMoreGenRef = useRef(0);
  const reloadingRef = useRef(false);
  const loadingMoreRef = useRef(false);
  const autoPagingPausedRef = useRef(false);
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  const loadedCountRef = useRef(0);
  const readSeqRef = useRef(0);
  const restoredAtSeqRef = useRef(new Map<string, number>());
  const hasConnectedOnceRef = useRef(false);
  const sseReloadTimerRef = useRef<number | null>(null);
  const searchDebounceRef = useRef<number | null>(null);

  const clearScheduledSseReload = useCallback(() => {
    if (sseReloadTimerRef.current !== null) {
      window.clearTimeout(sseReloadTimerRef.current);
      sseReloadTimerRef.current = null;
    }
  }, []);

  const syncQueryToUrl = useCallback(
    (nextRaw: string) => {
      const trimmed = nextRaw.trim();
      setSearchParams(
        (prev) => {
          const current = prev.get('q') ?? '';
          if (current === trimmed) return prev;
          const params = new URLSearchParams(prev);
          if (trimmed) params.set('q', trimmed);
          else params.delete('q');
          return params;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  // If returning from chat restored a remembered search query that wasn't on the
  // bare `/archived` URL, mirror it back to `?q=` in place once on mount.
  const didSyncInitialUrlRef = useRef(false);
  useEffect(() => {
    if (didSyncInitialUrlRef.current) return;
    didSyncInitialUrlRef.current = true;
    const trimmed = initialQuery.trim();
    if (trimmed && searchParams.get('q') !== trimmed) {
      syncQueryToUrl(trimmed);
    }
  }, [initialQuery, searchParams, syncQueryToUrl]);

  const filterRestoredBeforeRead = useCallback(
    (incoming: ArchivedChatRow[], startedAtSeq: number) =>
      incoming.filter((row) => (restoredAtSeqRef.current.get(row.id) ?? 0) < startedAtSeq),
    [],
  );

  // Read one page on initial load (``minRows <= 0``), or enough pages to cover
  // ``minRows`` on live refreshes and chat returns (using up to 200 rows/request
  // to avoid serial 30-row reload storms). Performs state updates only asynchronously.
  const requestPages = useCallback(
    (
      minRows: number,
      searchQuery: string,
      options?: { resetOnError?: boolean },
    ) => {
      clearScheduledSseReload();
      const generation = ++generationRef.current;
      loadMoreGenRef.current += 1;
      const startedAtSeq = ++readSeqRef.current;
      reloadingRef.current = true;
      loadingMoreRef.current = false;
      autoPagingPausedRef.current = false;
      const trimmedQuery = searchQuery.trim();

      const run = async () => {
        let collected: ArchivedChatRow[] = [];
        let cursor: string | null = null;
        let reportedTotal: number;
        while (true) {
          const remainingNeed = minRows > 0 ? minRows - collected.length : PAGE_SIZE;
          const batchLimit = minRows > PAGE_SIZE
            ? Math.min(RELOAD_BATCH_LIMIT, Math.max(PAGE_SIZE, remainingNeed))
            : PAGE_SIZE;
          const page = await api.listArchivedChats({
            limit: batchLimit,
            ...(cursor ? { cursor } : {}),
            ...(trimmedQuery ? { q: trimmedQuery } : {}),
            cache: false,
            handleError: false,
          });
          if (generation !== generationRef.current) return;
          if (!page || !Array.isArray(page.rows)) {
            throw new Error('Invalid archived chats response');
          }
          reportedTotal = typeof page.total === 'number' && Number.isFinite(page.total)
            ? Math.max(0, page.total)
            : collected.length + page.rows.length;
          const filtered = filterRestoredBeforeRead(page.rows, startedAtSeq);
          collected = mergeArchivedRows(collected, filtered);
          cursor = typeof page.next === 'string' && page.next ? page.next : null;
          if (minRows <= 0 || !cursor || collected.length >= minRows || page.rows.length === 0) break;
        }
        if (generation !== generationRef.current) return;
        loadMoreGenRef.current += 1;
        reloadingRef.current = false;
        loadedCountRef.current = collected.length;
        rememberArchivedLoadedCount(collected.length);
        setRows(collected);
        setTotal(Math.max(collected.length, reportedTotal));
        setNextCursor(cursor);
        setLoading(false);
        setReloading(false);
        setLoadingMore(false);
        setError(false);
        setLoadMoreError(false);
      };

      void run().catch(() => {
        if (generation !== generationRef.current) return;
        reloadingRef.current = false;
        if (options?.resetOnError) {
          loadedCountRef.current = 0;
          rememberArchivedLoadedCount(0);
          setRows(null);
          setTotal(null);
          setNextCursor(null);
        }
        setError(true);
        setLoading(false);
        setReloading(false);
        setLoadingMore(false);
      });
    },
    [api, clearScheduledSseReload, filterRestoredBeforeRead],
  );

  const reloadPages = useCallback(
    (minRows: number, searchQuery: string = appliedQueryRef.current, options?: { resetOnError?: boolean }) => {
      setReloading(true);
      setLoadingMore(false);
      requestPages(minRows, searchQuery, options);
    },
    [requestPages],
  );

  const scheduleSseReload = useCallback(() => {
    if (sseReloadTimerRef.current !== null) return;
    sseReloadTimerRef.current = window.setTimeout(() => {
      sseReloadTimerRef.current = null;
      reloadPages(loadedCountRef.current, appliedQueryRef.current);
    }, SSE_RELOAD_COALESCE_MS);
  }, [reloadPages]);

  const retryFirstPage = useCallback(() => {
    setLoading(true);
    setLoadingMore(false);
    setError(false);
    setLoadMoreError(false);
    reloadPages(loadedCountRef.current, appliedQueryRef.current);
  }, [reloadPages]);

  const commitSearch = useCallback(
    (nextRaw: string) => {
      if (searchDebounceRef.current !== null) {
        window.clearTimeout(searchDebounceRef.current);
        searchDebounceRef.current = null;
      }
      const trimmed = nextRaw.trim();
      rememberArchivedSearchQuery(trimmed);
      syncQueryToUrl(trimmed);
      if (trimmed === appliedQueryRef.current) return;
      appliedQueryRef.current = trimmed;
      setAppliedQuery(trimmed);
      loadedCountRef.current = 0;
      rememberArchivedLoadedCount(0);
      rememberArchivedScroll(0);
      writeScrollSurfaceTop(resolveAppShellScrollSurface(), 0);
      setError(false);
      setLoadMoreError(false);
      setReloading(true);
      setLoadingMore(false);
      requestPages(0, trimmed, { resetOnError: true });
    },
    [requestPages, syncQueryToUrl],
  );

  const handleQueryChange = useCallback(
    (nextRaw: string) => {
      setQuery(nextRaw);
      rememberArchivedSearchQuery(nextRaw.trim());
      if (searchDebounceRef.current !== null) {
        window.clearTimeout(searchDebounceRef.current);
        searchDebounceRef.current = null;
      }
      if (!nextRaw.trim()) {
        commitSearch('');
        return;
      }
      searchDebounceRef.current = window.setTimeout(() => {
        searchDebounceRef.current = null;
        commitSearch(nextRaw);
      }, SEARCH_DEBOUNCE_MS);
    },
    [commitSearch],
  );

  const handleClearSearch = useCallback(() => {
    setQuery('');
    commitSearch('');
    searchInputRef.current?.focus();
  }, [commitSearch]);

  useEffect(
    () => () => {
      if (searchDebounceRef.current !== null) {
        window.clearTimeout(searchDebounceRef.current);
        searchDebounceRef.current = null;
      }
      clearScheduledSseReload();
    },
    [clearScheduledSseReload],
  );

  // Desktop `/` shortcut focuses the search box (matching VaultsPage).
  useEffect(() => {
    if (!isDesktop) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== '/' || event.metaKey || event.ctrlKey || event.altKey) return;
      if (isEditableElement(event.target)) return;
      if (document.querySelector('[role="dialog"]')) return;
      event.preventDefault();
      searchInputRef.current?.focus();
      searchInputRef.current?.select();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [isDesktop]);

  const loadMore = useCallback(
    (source: 'auto' | 'manual') => {
      if (!nextCursor || loadingMoreRef.current || reloadingRef.current) return;
      if (source === 'auto' && autoPagingPausedRef.current) return;
      const generation = generationRef.current;
      const loadMoreGen = ++loadMoreGenRef.current;
      const startedAtSeq = ++readSeqRef.current;
      const queryForRead = appliedQueryRef.current;
      loadingMoreRef.current = true;
      autoPagingPausedRef.current = false;
      setLoadingMore(true);
      setLoadMoreError(false);

      void api
        .listArchivedChats({
          limit: PAGE_SIZE,
          cursor: nextCursor,
          ...(queryForRead ? { q: queryForRead } : {}),
          cache: false,
          handleError: false,
        })
        .then((page) => {
          if (
            generation !== generationRef.current ||
            loadMoreGen !== loadMoreGenRef.current ||
            reloadingRef.current
          ) {
            return;
          }
          if (!page || !Array.isArray(page.rows)) {
            setLoadMoreError(true);
            autoPagingPausedRef.current = true;
            return;
          }
          const incoming = filterRestoredBeforeRead(page.rows, startedAtSeq);
          setRows((prev) => {
            const merged = mergeArchivedRows(prev ?? [], incoming);
            loadedCountRef.current = merged.length;
            rememberArchivedLoadedCount(merged.length);
            return merged;
          });
          if (typeof page.total === 'number' && Number.isFinite(page.total)) {
            setTotal(Math.max(0, page.total));
          }
          const next = typeof page.next === 'string' && page.next ? page.next : null;
          setNextCursor(next);
          if (source === 'auto' && incoming.length === 0 && next) {
            autoPagingPausedRef.current = true;
          }
        })
        .catch(() => {
          if (
            generation !== generationRef.current ||
            loadMoreGen !== loadMoreGenRef.current ||
            reloadingRef.current
          ) {
            return;
          }
          setLoadMoreError(true);
          autoPagingPausedRef.current = true;
        })
        .finally(() => {
          if (generation === generationRef.current && loadMoreGen === loadMoreGenRef.current) {
            loadingMoreRef.current = false;
            setLoadingMore(false);
          }
        });
    },
    [api, nextCursor, filterRestoredBeforeRead],
  );

  // Initial load (honouring remembered row count + search query when returning
  // from a chat) + live updates via SSE. Skip the initial SSE open `onConnected`
  // so opening `/archived` never fires a duplicate page fetch.
  useEffect(() => {
    hasConnectedOnceRef.current = false;
    requestPages(readArchivedLoadedCount(), appliedQueryRef.current);
    if (typeof api.connectWorkbenchEvents !== 'function') return;
    const disconnect = api.connectWorkbenchEvents({
      onAuthorizationChanged: () => {
        generationRef.current += 1;
        loadMoreGenRef.current += 1;
        loadedCountRef.current = 0;
        rememberArchivedLoadedCount(0);
        restoredAtSeqRef.current.clear();
        setRows(null);
        setTotal(null);
        setNextCursor(null);
        retryFirstPage();
      },
      onProjectsChanged: () => {
        scheduleSseReload();
      },
      onSessionActivity: (data) => {
        if (data.event === 'restored') {
          restoredAtSeqRef.current.set(data.session_id, readSeqRef.current);
          let removed = false;
          setRows((prev) => {
            if (!prev) return prev;
            const next = prev.filter((row) => row.id !== data.session_id);
            if (next.length === prev.length) return prev;
            removed = true;
            loadedCountRef.current = next.length;
            rememberArchivedLoadedCount(next.length);
            return next;
          });
          if (removed) {
            setTotal((prev) => (prev !== null ? Math.max(0, prev - 1) : prev));
          }
        } else if (data.event === 'archived') {
          restoredAtSeqRef.current.delete(data.session_id);
          scheduleSseReload();
        }
      },
      onConnected: () => {
        if (!hasConnectedOnceRef.current) {
          hasConnectedOnceRef.current = true;
          return;
        }
        reloadPages(loadedCountRef.current, appliedQueryRef.current);
      },
    });
    return () => {
      generationRef.current += 1;
      loadMoreGenRef.current += 1;
      reloadingRef.current = false;
      clearScheduledSseReload();
      disconnect();
    };
  }, [api, clearScheduledSseReload, reloadPages, requestPages, retryFirstPage, scheduleSseReload]);

  // Restore scroll position ONLY after rows have landed (not while skeleton rows
  // clamp the scroller to 0 and overwrite the saved offset). Tracks whichever
  // surface actually scrolls: `#app-shell-scroll` on phone, `window` on desktop.
  // On a fresh visit (`top === 0`), never overwrite a user scroll in a delayed rAF.
  const hasLoadedRows = rows !== null;
  useLayoutEffect(() => {
    if (!hasLoadedRows) return;
    const surface = resolveAppShellScrollSurface();
    const top = readArchivedScroll();
    let frame: number | null = null;
    let userScrolled = false;
    if (top > 0) {
      writeScrollSurfaceTop(surface, top);
      frame = requestAnimationFrame(() => {
        frame = null;
        if (!userScrolled) writeScrollSurfaceTop(surface, top);
        markArchivedRestored();
      });
    } else {
      markArchivedRestored();
    }
    const unsubscribe = subscribeScrollSurface(surface, () => {
      userScrolled = true;
      if (frame !== null) {
        cancelAnimationFrame(frame);
        frame = null;
        markArchivedRestored();
      }
      rememberArchivedScroll(readScrollSurfaceTop(surface));
    });
    return () => {
      if (frame !== null) cancelAnimationFrame(frame);
      unsubscribe();
    };
  }, [hasLoadedRows, isDesktop]);

  // Auto-page on scrolling near the bottom, paused while a re-read is in flight
  // or after a failed/empty read until manual retry.
  useEffect(() => {
    const sentinel = sentinelRef.current;
    if (!sentinel || !nextCursor || loadingMore || reloading || loadMoreError) return;
    if (typeof IntersectionObserver === 'undefined') return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          loadMore('auto');
        }
      },
      { root: appShellIntersectionRoot(), rootMargin: '200px 0px' },
    );
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [nextCursor, loadingMore, reloading, loadMoreError, loadMore]);

  const handleBack = () => {
    const idx = (window.history.state as { idx?: number } | null)?.idx;
    if (typeof idx === 'number' && idx > 0) {
      navigate(-1);
    } else {
      navigate('/projects');
    }
  };

  const captureForChatReturn = useCallback(() => {
    const surface = resolveAppShellScrollSurface();
    const trimmed = queryRef.current.trim();
    holdArchivedForChatReturn(readScrollSurfaceTop(surface), loadedCountRef.current, trimmed);
  }, []);

  const handleRestoreRow = useCallback(
    async (row: ArchivedChatRow) => {
      if (typeof api.restoreSession !== 'function' || restoringIdsRef.current.has(row.id)) return;
      const snapshot = rowsRef.current;
      const clickedIndex = snapshot.findIndex((item) => item.id === row.id);
      const candidates =
        clickedIndex >= 0
          ? [
              ...snapshot.slice(clickedIndex + 1).map((item) => item.id),
              ...snapshot.slice(0, clickedIndex).reverse().map((item) => item.id),
            ]
          : [];
      restoringIdsRef.current.add(row.id);
      setRestoringIds(new Set(restoringIdsRef.current));
      try {
        await api.restoreSession(row.id);
        restoredAtSeqRef.current.set(row.id, readSeqRef.current);
        pendingFocusRef.current = { rowId: row.id, candidates };
        let removed = false;
        setRows((prev) => {
          if (!prev) return prev;
          const next = prev.filter((item) => item.id !== row.id);
          if (next.length === prev.length) return prev;
          removed = true;
          loadedCountRef.current = next.length;
          rememberArchivedLoadedCount(next.length);
          return next;
        });
        if (removed) {
          setTotal((prev) => (prev !== null ? Math.max(0, prev - 1) : prev));
        }
        setFocusTick((n) => n + 1);
      } catch (err) {
        const code = (err as { code?: unknown } | null | undefined)?.code;
        const status = (err as { status?: unknown } | null | undefined)?.status;
        const projectName = row.project_name?.trim() || null;
        const terminalRefusal =
          code === 'project_archived'
          || code === 'not_found'
          || code === 'forbidden'
          || code === 'not_chat'
          || code === 'reserved_session'
          || status === 404;
        const message =
          code === 'project_archived'
            ? projectName
              ? t('chat.archived.projectArchived', { name: projectName })
              : t('chat.archived.projectArchivedUnnamed')
            : code === 'archive_unfinished'
              ? t('chat.archived.archiveUnfinished')
              : code === 'forbidden' || code === 'not_chat' || code === 'reserved_session'
                ? t('chat.archived.cannotRestore')
                : code === 'not_found' || status === 404
                  ? t('chat.archived.notFound')
                  : t('chat.archived.restoreFailed');
        toast?.showToast(message, 'error');
        if (terminalRefusal) reloadPages(loadedCountRef.current, appliedQueryRef.current);
      } finally {
        restoringIdsRef.current.delete(row.id);
        setRestoringIds(new Set(restoringIdsRef.current));
      }
    },
    [api, reloadPages, t, toast],
  );

  // Move keyboard focus smoothly after a user-initiated row restore unmounts its
  // button (even if SSE `restored` removed the row before the POST returned).
  useEffect(() => {
    const target = pendingFocusRef.current;
    if (!target) return;
    pendingFocusRef.current = null;
    const active = document.activeElement;
    const shouldMoveFocus =
      !active
      || active === document.body
      || (active instanceof HTMLElement && active.dataset.archivedRestore === target.rowId);
    if (!shouldMoveFocus) return;
    const links = [...document.querySelectorAll<HTMLElement>('[data-archived-row]')];
    const byId = new Map(links.map((el) => [el.dataset.archivedRow, el]));
    for (const candidateId of target.candidates) {
      const nextLink = byId.get(candidateId);
      if (nextLink) {
        nextLink.focus({ preventScroll: true });
        return;
      }
    }
    if (links.length === 0) headingRef.current?.focus({ preventScroll: true });
  }, [rows, focusTick]);

  const listRows = rows ?? [];
  const showSkeleton = loading && listRows.length === 0;
  const hasQuery = appliedQuery.length > 0;
  const stride = isDesktop ? DESKTOP_ROW_STRIDE : PHONE_ROW_STRIDE;
  const windowSlice = useArchivedRowWindow(listBodyRef, listRows.length, stride, hasLoadedRows && !showSkeleton);
  const visibleRows = useMemo(
    () => listRows.slice(windowSlice.start, windowSlice.end),
    [listRows, windowSlice.start, windowSlice.end],
  );

  const locale = i18n?.resolvedLanguage ?? i18n?.language ?? 'en';
  const listFormatter = useMemo(
    () => new Intl.ListFormat(locale, { style: 'narrow', type: 'unit' }),
    [locale],
  );

  const headerSubtitle =
    total === null || (error && listRows.length === 0)
      ? undefined
      : hasQuery
        ? t('archived.searchCount', { count: total })
        : t('archived.headerCount', { count: total });

  const searchBusy = reloading && (hasLoadedRows || hasQuery);

  return (
    <div data-archived-page="" className="mx-auto flex w-full max-w-[1200px] flex-col gap-3 md:gap-5 md:py-2">
      {isDesktop ? (
        <WorkbenchPageHeader
          icon={<Archive className="size-5" />}
          title={t('archived.title')}
          subtitle={headerSubtitle}
          headingRef={headingRef}
        />
      ) : (
        <div className="flex h-8 items-center gap-1">
          <button
            type="button"
            onClick={handleBack}
            aria-label={t('common.back')}
            className="-ml-1 grid size-8 place-items-center rounded-lg text-muted transition-colors hover:bg-wash hover:text-foreground"
          >
            <ChevronLeft className="size-[18px]" />
          </button>
          <h2 ref={headingRef} tabIndex={-1} className="min-w-0 truncate text-sm font-semibold text-foreground outline-none">
            {t('archived.title')}
          </h2>
        </div>
      )}

      <SearchBox
        ref={searchInputRef}
        value={query}
        onValueChange={handleQueryChange}
        onClear={handleClearSearch}
        onBlur={() => {
          if (searchDebounceRef.current !== null) commitSearch(queryRef.current);
        }}
        onKeyDown={(event) => {
          if (event.key === 'Enter' && !event.nativeEvent.isComposing) {
            commitSearch(queryRef.current);
          }
        }}
        clearOnEscape
        clearLabel={t('archived.searchClear')}
        shortcut={isDesktop ? '/' : undefined}
        aria-label={t('archived.searchLabel')}
        placeholder={t('archived.searchPlaceholder')}
        trailing={searchBusy ? <Loader2 className="size-3.5 animate-spin text-muted" aria-hidden="true" /> : undefined}
      />

      {error && listRows.length > 0 ? (
        <div
          role="alert"
          className="flex items-center justify-between gap-2 rounded-lg border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-xs text-destructive-ink"
        >
          <span>{t('projects.loadFailed')}</span>
          <Button type="button" variant="ghost" size="xs" onClick={retryFirstPage} className="h-6 px-2 text-xs">
            <RotateCw className="size-3" />
            {t('common.retry')}
          </Button>
        </div>
      ) : null}

      <div className="rounded-xl border border-edge bg-surface shadow-elevation-0">
        <div
          ref={listBodyRef}
          data-archived-loaded={listRows.length}
          className="flex flex-col px-2 py-2"
        >
          {showSkeleton && <ArchivedRowsSkeleton rows={6} isDesktop={isDesktop} />}

          {error && listRows.length === 0 && !showSkeleton && (
            <button
              type="button"
              onClick={retryFirstPage}
              className="flex items-center justify-center gap-2 rounded-lg px-3 py-8 text-[13px] text-muted transition hover:text-foreground"
            >
              <RotateCw className="size-3.5" />
              {t('projects.loadFailed')}
            </button>
          )}

          {rows !== null && listRows.length === 0 && !loading && !error && (
            <div className="flex flex-col items-center gap-2 px-3 py-8 text-center text-[13px] text-muted">
              <span>{hasQuery ? t('archived.searchEmpty') : t('archived.empty')}</span>
              {hasQuery ? (
                <Button type="button" variant="ghost" size="xs" onClick={handleClearSearch}>
                  {t('archived.searchClear')}
                </Button>
              ) : null}
            </div>
          )}

          {windowSlice.topPad > 0 ? (
            <div aria-hidden="true" data-archived-spacer="top" style={{ height: windowSlice.topPad }} />
          ) : null}

          {visibleRows.map((row) => {
            const partnerHandle = row.partner?.trim() || null;
            const partnerBot = partnerHandle ? botForHandle(partnerHandle) : undefined;
            const partnerName = partnerBot ? displayName(partnerBot) : null;
            return (
              <ArchivedRow
                key={row.id}
                row={row}
                isDesktop={isDesktop}
                idPrefix={idPrefix}
                partnerBot={partnerBot}
                partnerName={partnerName}
                botsListed={botsListed}
                restoring={restoringIds.has(row.id)}
                listFormatter={listFormatter}
                t={t}
                onOpen={captureForChatReturn}
                onRestore={handleRestoreRow}
              />
            );
          })}

          {windowSlice.bottomPad > 0 ? (
            <div aria-hidden="true" data-archived-spacer="bottom" style={{ height: windowSlice.bottomPad }} />
          ) : null}

          {nextCursor && loadingMore && <ArchivedRowsSkeleton rows={2} isDesktop={isDesktop} />}

          {nextCursor && !loadingMore && (
            <div ref={sentinelRef} className="flex flex-col items-center gap-1">
              {loadMoreError && (
                <p role="alert" className="pt-1 text-center text-[12px] text-muted">
                  {t('projects.loadFailed')}
                </p>
              )}
              <button
                type="button"
                disabled={reloading}
                onClick={() => loadMore('manual')}
                className="flex w-full items-center justify-center gap-1.5 rounded-lg px-3 py-2.5 text-[12px] font-medium text-cyan-ink transition hover:bg-cyan/[0.06] disabled:pointer-events-none disabled:opacity-50"
              >
                <ChevronDown className="pointer-events-none size-3.5" />
                <span className="pointer-events-none">{t('projects.loadMore')}</span>
              </button>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
