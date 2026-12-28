import { useCallback, useContext, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import { ChevronDown, ChevronLeft, Loader2, RotateCw } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { SkeletonShimmer } from '@/components/ui/skeleton';
import { useApi, type ArchivedChatRow } from '@/context/ApiContext';
import { useBots } from '@/context/BotsContext';
import { ToastContext } from '@/context/ToastContext';
import {
  appShellIntersectionRoot,
  appShellScrollElement,
  holdArchivedForChatReturn,
  markArchivedRestored,
  readAppShellScrollTop,
  readArchivedLoadedCount,
  readArchivedScroll,
  rememberArchivedLoadedCount,
  rememberArchivedScroll,
  writeAppShellScrollTop,
} from '@/lib/mobileProjectsListMemory';
import { formatRelativeTime } from '@/lib/relativeTime';

import { BotFace } from './bots/BotFace';
import { TextLine } from './mobileProjectCardsSkeleton';

const PAGE_SIZE = 30;
const TITLE_WIDTHS = ['w-[68%]', 'w-[54%]', 'w-[62%]', 'w-[46%]', 'w-[58%]'];
const PROJECT_WIDTHS = ['w-[34%]', 'w-[28%]', 'w-[40%]', 'w-[24%]', 'w-[32%]'];

function ArchivedRowsSkeleton({ rows }: { rows: number }) {
  const { t } = useTranslation();
  return (
    <SkeletonShimmer label={t('common.loading')} className="flex flex-col gap-0.5 rounded-lg">
      {Array.from({ length: rows }, (_, index) => (
        <div key={index} className="flex min-h-[3.375rem] flex-col justify-center gap-1 px-3 py-2">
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
      ))}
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

/**
 * The `/archived` page: newest archived chats first, each row styled like the
 * main list with its Project as the secondary label (and partner face + name
 * for a partner's topic). Tapping a row opens the archived chat; scrolling near
 * the bottom fetches the next cursor page.
 */
export function ArchivedChatsPage() {
  const { t, i18n } = useTranslation();
  const idPrefix = useId();
  const api = useApi();
  const { botForHandle, displayName, listed: botsListed } = useBots();
  const toast = useContext(ToastContext);
  const navigate = useNavigate();

  const [rows, setRows] = useState<ArchivedChatRow[] | null>(null);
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
  const headingRef = useRef<HTMLHeadingElement>(null);
  const pendingFocusRef = useRef<{ rowId: string; candidates: string[] } | null>(null);

  useLayoutEffect(() => {
    rowsRef.current = rows ?? [];
  }, [rows]);

  const generationRef = useRef(0);
  const loadMoreGenRef = useRef(0);
  const reloadingRef = useRef(false);
  const loadingMoreRef = useRef(false);
  const autoPagingPausedRef = useRef(false);
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  // Track how many rows the reader already loaded so live reloads (archive /
  // reconnect) and Back from chat preserve their window instead of collapsing back to 30 rows.
  const loadedCountRef = useRef(0);
  // Monotonic read sequence + per-session restore sequence: a page read begun
  // BEFORE a `restored` event never brings that restored row back when it lands.
  const readSeqRef = useRef(0);
  const restoredAtSeqRef = useRef(new Map<string, number>());

  const filterRestoredBeforeRead = useCallback(
    (incoming: ArchivedChatRow[], startedAtSeq: number) =>
      incoming.filter((row) => (restoredAtSeqRef.current.get(row.id) ?? 0) < startedAtSeq),
    [],
  );

  // Read one page on initial load (``minRows <= 0``), or enough pages to cover
  // ``minRows`` on live refreshes and chat returns so reloads never truncate a
  // multi-page list. Voids any in-flight ``loadMore`` and blocks new ones until
  // the re-read lands. Performs state updates only asynchronously so initial
  // mount effects never call setState synchronously.
  const requestPages = useCallback(
    (minRows: number) => {
      const generation = ++generationRef.current;
      loadMoreGenRef.current += 1;
      const startedAtSeq = ++readSeqRef.current;
      reloadingRef.current = true;
      loadingMoreRef.current = false;
      autoPagingPausedRef.current = false;

      const run = async () => {
        let collected: ArchivedChatRow[] = [];
        let cursor: string | null = null;
        while (true) {
          const page = await api.listArchivedChats({
            limit: PAGE_SIZE,
            ...(cursor ? { cursor } : {}),
            cache: false,
            handleError: false,
          });
          if (generation !== generationRef.current) return;
          if (!page || !Array.isArray(page.rows)) {
            throw new Error('Invalid archived chats response');
          }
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
        setError(true);
        setLoading(false);
        setReloading(false);
        setLoadingMore(false);
      });
    },
    [api, filterRestoredBeforeRead],
  );

  const reloadPages = useCallback(
    (minRows: number) => {
      setReloading(true);
      setLoadingMore(false);
      requestPages(minRows);
    },
    [requestPages],
  );

  const retryFirstPage = useCallback(() => {
    setLoading(true);
    setLoadingMore(false);
    setError(false);
    setLoadMoreError(false);
    reloadPages(loadedCountRef.current);
  }, [reloadPages]);

  const loadMore = useCallback(
    (source: 'auto' | 'manual') => {
      if (!nextCursor || loadingMoreRef.current || reloadingRef.current) return;
      if (source === 'auto' && autoPagingPausedRef.current) return;
      const generation = generationRef.current;
      const loadMoreGen = ++loadMoreGenRef.current;
      const startedAtSeq = ++readSeqRef.current;
      loadingMoreRef.current = true;
      autoPagingPausedRef.current = false;
      setLoadingMore(true);
      setLoadMoreError(false);

      void api
        .listArchivedChats({ limit: PAGE_SIZE, cursor: nextCursor, cache: false, handleError: false })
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

  // Initial load (honouring the remembered row count when returning from a chat)
  // + live updates via SSE.
  useEffect(() => {
    requestPages(readArchivedLoadedCount());
    if (typeof api.connectWorkbenchEvents !== 'function') return;
    const disconnect = api.connectWorkbenchEvents({
      onAuthorizationChanged: () => {
        generationRef.current += 1;
        loadMoreGenRef.current += 1;
        loadedCountRef.current = 0;
        rememberArchivedLoadedCount(0);
        restoredAtSeqRef.current.clear();
        setRows(null);
        setNextCursor(null);
        retryFirstPage();
      },
      onProjectsChanged: () => {
        reloadPages(loadedCountRef.current);
      },
      onSessionActivity: (data) => {
        if (data.event === 'restored') {
          restoredAtSeqRef.current.set(data.session_id, readSeqRef.current);
          setRows((prev) => {
            if (!prev) return prev;
            const next = prev.filter((row) => row.id !== data.session_id);
            loadedCountRef.current = next.length;
            rememberArchivedLoadedCount(next.length);
            return next;
          });
        } else if (data.event === 'archived') {
          restoredAtSeqRef.current.delete(data.session_id);
          reloadPages(loadedCountRef.current);
        }
      },
      onConnected: () => {
        reloadPages(loadedCountRef.current);
      },
    });
    return () => {
      generationRef.current += 1;
      loadMoreGenRef.current += 1;
      reloadingRef.current = false;
      disconnect();
    };
  }, [api, reloadPages, requestPages, retryFirstPage]);

  // Restore scroll position ONLY after rows have landed (not while six skeleton
  // rows clamp the scroller to 0 and overwrite the saved offset). Use a layout
  // effect so scrollTop is written synchronously after DOM commit, before the
  // browser paints a frame at 0 (matching ProjectsPage, TopicsHome, and ContactsPage).
  const hasLoadedRows = rows !== null;
  useLayoutEffect(() => {
    if (!hasLoadedRows) return;
    const top = readArchivedScroll();
    const restore = () => writeAppShellScrollTop(appShellScrollElement(), top);
    restore();
    const frame = requestAnimationFrame(() => {
      restore();
      markArchivedRestored();
    });
    const scrollEl = appShellScrollElement();
    const onScroll = () => rememberArchivedScroll(readAppShellScrollTop(scrollEl));
    scrollEl?.addEventListener?.('scroll', onScroll, { passive: true });
    return () => {
      cancelAnimationFrame(frame);
      scrollEl?.removeEventListener?.('scroll', onScroll);
    };
  }, [hasLoadedRows]);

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
    holdArchivedForChatReturn(readAppShellScrollTop(appShellScrollElement()), loadedCountRef.current);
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
        setRows((prev) => {
          if (!prev) return prev;
          const next = prev.filter((item) => item.id !== row.id);
          loadedCountRef.current = next.length;
          rememberArchivedLoadedCount(next.length);
          return next.length === prev.length ? prev : next;
        });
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
        if (terminalRefusal) reloadPages(loadedCountRef.current);
      } finally {
        restoringIdsRef.current.delete(row.id);
        setRestoringIds(new Set(restoringIdsRef.current));
      }
    },
    [api, reloadPages, t, toast],
  );

  // Move keyboard focus smoothly after a user-initiated row restore unmounts its
  // button (even if SSE `restored` removed the row before the POST returned):
  // focus the first surviving neighbour without scrolling, or the heading when
  // the list empties — and leave focus alone if the user moved elsewhere.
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
  const listFormatter = new Intl.ListFormat(i18n?.resolvedLanguage ?? i18n?.language ?? 'en', {
    style: 'narrow',
    type: 'unit',
  });

  return (
    <div data-archived-page="" className="mx-auto flex max-w-xl flex-col gap-2">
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

      <div className="overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
        <div className="flex flex-col gap-0.5 px-2 py-2">
          {showSkeleton && <ArchivedRowsSkeleton rows={6} />}

          {error && listRows.length === 0 && !showSkeleton && (
            <button
              type="button"
              onClick={retryFirstPage}
              className="flex items-center justify-center gap-2 rounded-lg px-3 py-6 text-[13px] text-muted transition hover:text-foreground"
            >
              <RotateCw className="size-3.5" />
              {t('projects.loadFailed')}
            </button>
          )}

          {rows !== null && listRows.length === 0 && !loading && !error && (
            <div className="px-3 py-6 text-center text-[13px] text-muted">
              {t('archived.empty')}
            </div>
          )}

          {listRows.map((row) => {
            const displayTitle = row.title?.trim() || t('workbench.untitledSession');
            const projectName = row.project_name?.trim() || null;
            const partnerHandle = row.partner?.trim() || null;
            const partnerBot = partnerHandle ? botForHandle(partnerHandle) : undefined;
            const partnerName = partnerBot ? displayName(partnerBot) : null;
            // For a partner's topic whose partner is still in the roster, show
            // its face + partner name (with Project behind it). If the roster
            // is not known yet (`!botsListed`), keep the Project as the small
            // word rather than treating unknown as removed; once `botsListed`
            // confirms the partner is gone, render title alone with nothing invented.
            const secondary = partnerName
              ? (projectName ? t('archived.partnerInProject', { partner: partnerName, project: projectName }) : partnerName)
              : partnerHandle && botsListed
                ? null
                : projectName;
            const relativeTime = formatRelativeTime(row.archived_at, t);
            const ariaLabel = listFormatter.format(
              [displayTitle, secondary, relativeTime].filter(
                (part): part is string => Boolean(part),
              ),
            );
            const restoring = restoringIds.has(row.id);
            const canRestore = row.restorable === true;
            const titleId = `${idPrefix}-title-${row.id}`;
            const restoreId = `${idPrefix}-restore-${row.id}`;
            return (
              <div
                key={row.id}
                className="flex min-w-0 items-center gap-1 rounded-lg transition-colors hover:bg-wash"
              >
                <Link
                  to={`/chat/${encodeURIComponent(row.id)}`}
                  state={{ archivedChat: row }}
                  data-archived-row={row.id}
                  aria-label={ariaLabel}
                  onClick={captureForChatReturn}
                  className="press press-surface flex min-h-[3.375rem] min-w-0 flex-1 items-center gap-2.5 rounded-lg px-3 py-2 text-left active:bg-wash-press"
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
                      <span className="shrink-0 text-scope-meta leading-4 text-muted">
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
                    onClick={() => void handleRestoreRow(row)}
                    className="mr-2 shrink-0"
                  >
                    {restoring ? <Loader2 className="size-3 animate-spin" aria-hidden="true" /> : null}
                    {t('chat.archived.restore')}
                  </Button>
                ) : null}
              </div>
            );
          })}

          {nextCursor && loadingMore && <ArchivedRowsSkeleton rows={2} />}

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
