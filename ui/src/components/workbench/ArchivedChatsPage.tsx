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
import { useRouteSurfaceWindowEvent } from '@/lib/routeSurfaceActivity';
import { useIsDesktop } from '@/lib/useIsDesktop';

import { BotFace } from './bots/BotFace';
import { TextLine } from './mobileProjectCardsSkeleton';
import { WorkbenchPageHeader } from './WorkbenchPageHeader';

const PAGE_SIZE = 30;
const RELOAD_BATCH_LIMIT = 200;
const SEARCH_DEBOUNCE_MS = 200;
const SSE_RELOAD_COALESCE_MS = 250;
// Fixed row strides (outer row height including vertical breathing room) so
// spacer offsets stay pixel-exact on both wide (1-line) and compact (2-line) rows.
const WIDE_ROW_STRIDE = 50;
const COMPACT_ROW_STRIDE = 58;
// Minimum content width (px) before folding from two-line compact rows into the
// four-column single-line desktop layout so titles always keep real room.
const WIDE_ROW_MIN_WIDTH = 680;
const WINDOW_THRESHOLD = 48;
const WINDOW_OVERSCAN = 12;

const TITLE_WIDTHS = ['w-[68%]', 'w-[54%]', 'w-[62%]', 'w-[46%]', 'w-[58%]'];
const PROJECT_WIDTHS = ['w-[34%]', 'w-[28%]', 'w-[40%]', 'w-[24%]', 'w-[32%]'];

function ArchivedRowsSkeleton({ rows, wideRows }: { rows: number; wideRows: boolean }) {
  const { t } = useTranslation();
  return (
    <SkeletonShimmer label={t('common.loading')} className="flex flex-col rounded-lg">
      {Array.from({ length: rows }, (_, index) =>
        wideRows ? (
          <div key={index} className="flex h-[50px] items-center gap-4 px-3 py-2">
            <TextLine
              textClass="flex-1 text-scope-row leading-5"
              barClass={clsx('h-2.5', TITLE_WIDTHS[index % TITLE_WIDTHS.length])}
            />
            <TextLine
              textClass="w-40 shrink-0 text-scope-body leading-4 lg:w-64"
              barClass={clsx('h-2', PROJECT_WIDTHS[index % PROJECT_WIDTHS.length])}
            />
            <TextLine textClass="w-22 shrink-0 text-scope-meta leading-4 lg:w-28" barClass="ml-auto h-2 w-12" />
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
  if (target.closest('[contenteditable]:not([contenteditable="false"])')) return true;
  return target.matches('input, textarea, select');
}

function rowIdFromTarget(target: EventTarget | null): string | null {
  if (!(target instanceof Element)) return null;
  const link = target.closest<HTMLElement>('[data-archived-row]');
  if (link?.dataset.archivedRow) return link.dataset.archivedRow;
  const restore = target.closest<HTMLElement>('[data-archived-restore]');
  if (restore?.dataset.archivedRestore) return restore.dataset.archivedRestore;
  return null;
}

/** Decide single-line 4-column rows from the actual content container width rather
 *  than the 768px viewport breakpoint, so narrow desktop and tablet windows with the
 *  sidebar open keep two-line rows instead of crushing titles to zero. */
function useWideArchivedRows(
  containerRef: React.RefObject<HTMLDivElement | null>,
  isDesktop: boolean,
): boolean {
  const [measuredWidth, setMeasuredWidth] = useState<number | null>(null);

  useLayoutEffect(() => {
    const node = containerRef.current;
    if (!node) return;
    const readWidth = () => {
      const width = node.clientWidth;
      setMeasuredWidth(width > 0 ? width : null);
    };
    readWidth();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(readWidth);
    observer.observe(node);
    return () => observer.disconnect();
  }, [containerRef, isDesktop]);

  if (measuredWidth !== null) {
    return measuredWidth >= WIDE_ROW_MIN_WIDTH;
  }
  return isDesktop;
}

interface ArchivedRowProps {
  row: ArchivedChatRow;
  wideRows: boolean;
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
  wideRows,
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
  // partner name (with Project behind it). If the partner was removed but its
  // display name is still known (`row.partner_name`), show that quiet name
  // without a face rather than leaving a hole; never invent a raw handle.
  const formerPartnerName = !partnerName && partnerHandle && botsListed
    ? (row.partner_name?.trim() || null)
    : null;
  const shownPartnerName = partnerName ?? formerPartnerName;
  const secondary = shownPartnerName
    ? projectName
      ? t('archived.partnerInProject', { partner: shownPartnerName, project: projectName })
      : shownPartnerName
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

  if (wideRows) {
    return (
      <div className="h-[50px] py-[1px]">
        <div className="flex h-12 min-w-0 items-center gap-2 rounded-lg transition-colors hover:bg-wash">
          <Link
            to={`/chat/${encodeURIComponent(row.id)}`}
            state={{ archivedChat: row }}
            data-archived-row={row.id}
            aria-label={ariaLabel}
            onClick={onOpen}
            className="press press-surface grid h-full min-w-0 flex-1 grid-cols-[minmax(0,1fr)_minmax(8rem,12rem)_5.5rem] items-center gap-4 rounded-lg px-3 text-left active:bg-wash-press lg:grid-cols-[minmax(0,1fr)_minmax(10rem,16rem)_6.5rem]"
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
 *  scrolling) and phone (`#app-shell-scroll`) without unmounting rows on activation. */
function useArchivedRowWindow(
  listRef: React.RefObject<HTMLDivElement | null>,
  totalRows: number,
  stride: number,
  active: boolean,
): { start: number; end: number } {
  const windowed = active && totalRows > WINDOW_THRESHOLD;
  // Initialize to a full non-empty window so transitioning from 30 -> 60 rows
  // keeps rows 0..WINDOW_THRESHOLD mounted in the same render (preserving focus).
  const [range, setRange] = useState<{ start: number; end: number }>({
    start: 0,
    end: WINDOW_THRESHOLD,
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
    return { start: 0, end: totalRows };
  }
  const start = Math.min(range.start, totalRows);
  const rawEnd = range.end > range.start ? range.end : Math.min(totalRows, start + WINDOW_THRESHOLD);
  const end = Math.min(Math.max(rawEnd, start), totalRows);
  return { start, end };
}

type RenderSegment =
  | { kind: 'spacer'; key: string; height: number; position: 'top' | 'bottom' | 'mid' }
  | { kind: 'row'; row: ArchivedChatRow };

function buildWindowSegments(
  listRows: readonly ArchivedChatRow[],
  start: number,
  end: number,
  stride: number,
  focusedRowId: string | null,
): RenderSegment[] {
  const total = listRows.length;
  if (total === 0) return [];
  const focusedIdx = focusedRowId ? listRows.findIndex((item) => item.id === focusedRowId) : -1;
  const keepFocusedAbove = focusedIdx >= 0 && focusedIdx < start;
  const keepFocusedBelow = focusedIdx >= end && focusedIdx < total;

  const segments: RenderSegment[] = [];
  if (keepFocusedAbove) {
    if (focusedIdx > 0) {
      segments.push({ kind: 'spacer', key: 'top-before-focus', height: focusedIdx * stride, position: 'top' });
    }
    segments.push({ kind: 'row', row: listRows[focusedIdx] });
    const gap = start - focusedIdx - 1;
    if (gap > 0) {
      segments.push({ kind: 'spacer', key: 'top-after-focus', height: gap * stride, position: 'mid' });
    }
  } else if (start > 0) {
    segments.push({ kind: 'spacer', key: 'top', height: start * stride, position: 'top' });
  }

  for (let i = start; i < end; i += 1) {
    segments.push({ kind: 'row', row: listRows[i] });
  }

  if (keepFocusedBelow) {
    const gap = focusedIdx - end;
    if (gap > 0) {
      segments.push({ kind: 'spacer', key: 'bottom-before-focus', height: gap * stride, position: 'mid' });
    }
    segments.push({ kind: 'row', row: listRows[focusedIdx] });
    const tail = total - focusedIdx - 1;
    if (tail > 0) {
      segments.push({ kind: 'spacer', key: 'bottom-after-focus', height: tail * stride, position: 'bottom' });
    }
  } else if (end < total) {
    segments.push({ kind: 'spacer', key: 'bottom', height: (total - end) * stride, position: 'bottom' });
  }

  return segments;
}

/**
 * The `/archived` page: newest ended/archived sessions first, wide desktop frame
 * (`max-w-[1200px]`, matching Vaults & Skills) with server-paged search over title,
 * partner, and Project; folds into compact two-line rows when content width is
 * narrow or on phone. Fixed-stride windowing keeps mounted DOM nodes bounded.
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
  const pageRef = useRef<HTMLDivElement>(null);
  const wideRows = useWideArchivedRows(pageRef, isDesktop);

  const initialQuery = searchParams.get('q') ?? readArchivedSearchQuery();
  const [query, setQuery] = useState(initialQuery);
  const [appliedQuery, setAppliedQuery] = useState(() => initialQuery.trim());
  // Tracks which query the currently rendered `rows` & `total` actually belong to,
  // so count wording never drifts while a newer search request is in flight.
  const [resultsQuery, setResultsQuery] = useState(() => initialQuery.trim());
  const [rows, setRows] = useState<ArchivedChatRow[] | null>(null);
  const [total, setTotal] = useState<number | null>(null);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [reloading, setReloading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState(false);
  const [loadMoreError, setLoadMoreError] = useState(false);
  const [restoringIds, setRestoringIds] = useState<ReadonlySet<string>>(() => new Set());
  const [focusedRowId, setFocusedRowId] = useState<string | null>(null);
  const [focusTick, setFocusTick] = useState(0);

  const restoringIdsRef = useRef(new Set<string>());
  const rowsRef = useRef<ArchivedChatRow[]>([]);
  const queryRef = useRef(query);
  const appliedQueryRef = useRef(appliedQuery);
  const resultsQueryRef = useRef(resultsQuery);
  const urlQueryParam = (searchParams.get('q') ?? '').trim();
  const prevUrlQueryRef = useRef(urlQueryParam);
  const pendingSelfUrlQRef = useRef<string | null>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const listBodyRef = useRef<HTMLDivElement>(null);
  const pendingFocusRef = useRef<{ rowId: string; candidates: string[] } | null>(null);

  useLayoutEffect(() => {
    rowsRef.current = rows ?? [];
    appliedQueryRef.current = appliedQuery;
    resultsQueryRef.current = resultsQuery;
  }, [rows, appliedQuery, resultsQuery]);

  const generationRef = useRef(0);
  const loadMoreGenRef = useRef(0);
  const reloadingRef = useRef(false);
  const loadingMoreRef = useRef(false);
  const autoPagingPausedRef = useRef(false);
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  const loadedCountRef = useRef(0);
  const readSeqRef = useRef(0);
  const restoredAtSeqRef = useRef(new Map<string, number>());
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
          const current = (prev.get('q') ?? '').trim();
          if (current === trimmed) return prev;
          pendingSelfUrlQRef.current = trimmed;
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

  const removeRowLocally = useCallback((sessionId: string) => {
    if (!rowsRef.current.some((item) => item.id === sessionId)) return;
    const next = rowsRef.current.filter((item) => item.id !== sessionId);
    rowsRef.current = next;
    loadedCountRef.current = next.length;
    rememberArchivedLoadedCount(next.length);
    setRows(next);
    setTotal((prev) => (prev !== null ? Math.max(0, prev - 1) : prev));
  }, []);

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
        rowsRef.current = collected;
        loadedCountRef.current = collected.length;
        rememberArchivedLoadedCount(collected.length);
        resultsQueryRef.current = trimmedQuery;
        setRows(collected);
        setTotal(Math.max(collected.length, reportedTotal));
        setResultsQuery(trimmedQuery);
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
        const shouldReset = options?.resetOnError || resultsQueryRef.current !== trimmedQuery;
        if (shouldReset) {
          rowsRef.current = [];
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
      requestPages(minRows, searchQuery, {
        resetOnError: options?.resetOnError ?? resultsQueryRef.current !== searchQuery.trim(),
      });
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
    (nextRaw: string, options?: { syncUrl?: boolean }) => {
      if (searchDebounceRef.current !== null) {
        window.clearTimeout(searchDebounceRef.current);
        searchDebounceRef.current = null;
      }
      const trimmed = nextRaw.trim();
      rememberArchivedSearchQuery(trimmed);
      if (options?.syncUrl !== false) {
        syncQueryToUrl(trimmed);
      }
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

  // Clicking the sidebar's Archived link from `/archived?q=x` drops `?q=` from the
  // URL; sync external URL query changes back into the field and list without
  // reacting to our own `syncQueryToUrl` updates.
  useEffect(() => {
    if (urlQueryParam === prevUrlQueryRef.current) return;
    prevUrlQueryRef.current = urlQueryParam;
    if (pendingSelfUrlQRef.current === urlQueryParam) {
      pendingSelfUrlQRef.current = null;
      return;
    }
    pendingSelfUrlQRef.current = null;
    queryRef.current = urlQueryParam;
    setQuery(urlQueryParam);
    commitSearch(urlQueryParam, { syncUrl: false });
  }, [commitSearch, urlQueryParam]);

  const handleQueryChange = useCallback(
    (nextRaw: string) => {
      // Update ref synchronously so a same-event blur after IME composition end
      // never commits the stale previous query.
      queryRef.current = nextRaw;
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
    queryRef.current = '';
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

  // Desktop `/` shortcut focuses the search box (matching VaultsPage: withdraws
  // while hidden behind Settings and ignores modal dialogs, not non-modal AppWindows).
  useRouteSurfaceWindowEvent(
    'keydown',
    (event) => {
      if (event.key !== '/' || event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
      if (isEditableElement(document.activeElement) || isEditableElement(event.target)) return;
      if (document.querySelector('[role="dialog"][aria-modal="true"]')) return;
      event.preventDefault();
      searchInputRef.current?.focus();
      searchInputRef.current?.select();
    },
    isDesktop,
  );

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
          const merged = mergeArchivedRows(rowsRef.current, incoming);
          rowsRef.current = merged;
          loadedCountRef.current = merged.length;
          rememberArchivedLoadedCount(merged.length);
          setRows(merged);
          if (typeof page.total === 'number' && Number.isFinite(page.total)) {
            setTotal(Math.max(merged.length, page.total));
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
  // from a chat) + live updates via SSE. Suppress only the initial cold-load
  // `onConnected` (when the shared stream was still connecting on mount); if
  // the stream was already connected, the next `onConnected` is a real gap.
  useEffect(() => {
    let seenConnectionState = false;
    let suppressFirstConnect = false;
    requestPages(readArchivedLoadedCount(), appliedQueryRef.current);
    if (typeof api.connectWorkbenchEvents !== 'function') return;
    const disconnect = api.connectWorkbenchEvents({
      onConnectionState: (state) => {
        if (!seenConnectionState) {
          seenConnectionState = true;
          suppressFirstConnect = state !== 'connected';
        }
      },
      onAuthorizationChanged: () => {
        generationRef.current += 1;
        loadMoreGenRef.current += 1;
        rowsRef.current = [];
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
          removeRowLocally(data.session_id);
        } else if (data.event === 'archived') {
          restoredAtSeqRef.current.delete(data.session_id);
          scheduleSseReload();
        }
      },
      onConnected: () => {
        if (suppressFirstConnect) {
          suppressFirstConnect = false;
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
  }, [api, clearScheduledSseReload, reloadPages, removeRowLocally, requestPages, retryFirstPage, scheduleSseReload]);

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
        removeRowLocally(row.id);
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
    [api, reloadPages, removeRowLocally, t, toast],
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
  const showSkeleton = (loading || reloading) && listRows.length === 0;
  const resultsHaveQuery = resultsQuery.length > 0;
  const stride = wideRows ? WIDE_ROW_STRIDE : COMPACT_ROW_STRIDE;
  const windowSlice = useArchivedRowWindow(listBodyRef, listRows.length, stride, hasLoadedRows && !showSkeleton);
  const renderSegments = useMemo(
    () => buildWindowSegments(listRows, windowSlice.start, windowSlice.end, stride, focusedRowId),
    [listRows, windowSlice.start, windowSlice.end, stride, focusedRowId],
  );

  const locale = i18n?.resolvedLanguage ?? i18n?.language ?? 'en';
  const listFormatter = useMemo(
    () => new Intl.ListFormat(locale, { style: 'narrow', type: 'unit' }),
    [locale],
  );

  const settledCountText =
    total === null || (error && listRows.length === 0)
      ? undefined
      : resultsHaveQuery
        ? t('archived.searchCount', { count: total })
        : t('archived.headerCount', { count: total });

  const searchBusy = reloading && (hasLoadedRows || appliedQuery.length > 0);
  const showEmptyState = rows !== null && listRows.length === 0 && !loading && !reloading && !error;

  return (
    <div ref={pageRef} data-archived-page="" className="mx-auto flex w-full max-w-[1200px] flex-col gap-3 md:gap-5 md:py-2">
      {isDesktop ? (
        <WorkbenchPageHeader
          icon={<Archive className="size-5" />}
          title={t('archived.title')}
          subtitle={settledCountText}
          subtitleRole="status"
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
          <span role="status" className="ml-auto shrink-0 text-xs text-muted tabular-nums">
            {settledCountText ?? ''}
          </span>
        </div>
      )}

      <SearchBox
        ref={searchInputRef}
        value={query}
        onValueChange={handleQueryChange}
        onClear={handleClearSearch}
        onBlur={(event) => {
          if (searchDebounceRef.current !== null) {
            commitSearch(event.currentTarget.value);
          }
        }}
        onKeyDown={(event) => {
          if (event.key === 'Enter' && !event.nativeEvent.isComposing) {
            commitSearch(event.currentTarget.value);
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
          <span>{t('archived.refreshFailed')}</span>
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
          data-archived-layout={wideRows ? 'wide' : 'compact'}
          onFocusCapture={(event) => {
            const id = rowIdFromTarget(event.target);
            if (id) setFocusedRowId(id);
          }}
          onBlurCapture={(event) => {
            const nextId = rowIdFromTarget(event.relatedTarget);
            setFocusedRowId(nextId);
          }}
          className="flex flex-col px-2 py-2"
        >
          {showSkeleton && <ArchivedRowsSkeleton rows={6} wideRows={wideRows} />}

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

          {showEmptyState && (
            <div className="flex flex-col items-center gap-2 px-3 py-8 text-center text-[13px] text-muted">
              <span>{resultsHaveQuery ? t('archived.searchEmpty') : t('archived.empty')}</span>
              {resultsHaveQuery ? (
                <Button type="button" variant="ghost" size="xs" onClick={handleClearSearch}>
                  {t('archived.searchClear')}
                </Button>
              ) : null}
            </div>
          )}

          {renderSegments.map((segment) => {
            if (segment.kind === 'spacer') {
              return (
                <div
                  key={segment.key}
                  aria-hidden="true"
                  data-archived-spacer={segment.position}
                  style={{ height: segment.height }}
                />
              );
            }
            const row = segment.row;
            const partnerHandle = row.partner?.trim() || null;
            const partnerBot = partnerHandle ? botForHandle(partnerHandle) : undefined;
            const partnerName = partnerBot ? displayName(partnerBot) : null;
            return (
              <ArchivedRow
                key={row.id}
                row={row}
                wideRows={wideRows}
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

          {nextCursor && loadingMore && <ArchivedRowsSkeleton rows={2} wideRows={wideRows} />}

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
