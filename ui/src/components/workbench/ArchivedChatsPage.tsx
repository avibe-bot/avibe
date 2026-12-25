import { useCallback, useEffect, useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import { ChevronDown, ChevronLeft, RotateCw } from 'lucide-react';

import { SkeletonShimmer } from '@/components/ui/skeleton';
import { useApi, type ArchivedChatRow } from '@/context/ApiContext';
import { useBots } from '@/context/BotsContext';
import {
  appShellScrollElement,
  holdArchivedForChatReturn,
  markArchivedRestored,
  readAppShellScrollTop,
  readArchivedScroll,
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
 * main list with its Project as the secondary label. Tapping a row opens the
 * archived chat; scrolling near the bottom fetches the next cursor page.
 */
export function ArchivedChatsPage() {
  const { t, i18n } = useTranslation();
  const api = useApi();
  const { botForHandle, displayName } = useBots();
  const navigate = useNavigate();

  const [rows, setRows] = useState<ArchivedChatRow[] | null>(null);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState(false);

  const generationRef = useRef(0);
  const loadingMoreRef = useRef(false);
  const autoPagingPausedRef = useRef(false);
  const sentinelRef = useRef<HTMLDivElement | null>(null);

  const requestFirstPage = useCallback(() => {
    const generation = ++generationRef.current;
    loadingMoreRef.current = false;
    autoPagingPausedRef.current = false;

    void api
      .listArchivedChats({ limit: PAGE_SIZE, cache: false, handleError: false })
      .then((page) => {
        if (generation !== generationRef.current) return;
        if (!page || !Array.isArray(page.rows)) {
          setError(true);
          setLoading(false);
          setLoadingMore(false);
          return;
        }
        setRows(page.rows);
        setNextCursor(page.next ?? null);
        setLoading(false);
        setLoadingMore(false);
        setError(false);
      })
      .catch(() => {
        if (generation !== generationRef.current) return;
        setError(true);
        setLoading(false);
        setLoadingMore(false);
      });
  }, [api]);

  const retryFirstPage = useCallback(() => {
    setLoading(true);
    setLoadingMore(false);
    setError(false);
    requestFirstPage();
  }, [requestFirstPage]);

  const loadMore = useCallback(
    (source: 'auto' | 'manual') => {
      if (!nextCursor || loadingMoreRef.current) return;
      if (source === 'auto' && autoPagingPausedRef.current) return;
      const generation = generationRef.current;
      loadingMoreRef.current = true;
      autoPagingPausedRef.current = false;
      setLoadingMore(true);

      void api
        .listArchivedChats({ limit: PAGE_SIZE, cursor: nextCursor, cache: false, handleError: false })
        .then((page) => {
          if (generation !== generationRef.current) return;
          const incoming = page.rows ?? [];
          setRows((prev) => mergeArchivedRows(prev ?? [], incoming));
          setNextCursor(page.next ?? null);
          if (source === 'auto' && incoming.length === 0 && page.next) {
            autoPagingPausedRef.current = true;
          }
        })
        .catch(() => {
          if (generation !== generationRef.current) return;
          if (source === 'auto') autoPagingPausedRef.current = true;
        })
        .finally(() => {
          if (generation === generationRef.current) {
            loadingMoreRef.current = false;
            setLoadingMore(false);
          }
        });
    },
    [api, nextCursor],
  );

  // Initial load + live updates via SSE.
  useEffect(() => {
    requestFirstPage();
    if (typeof api.connectWorkbenchEvents !== 'function') return;
    const disconnect = api.connectWorkbenchEvents({
      onAuthorizationChanged: () => {
        generationRef.current += 1;
        setRows(null);
        setNextCursor(null);
        retryFirstPage();
      },
      onProjectsChanged: () => {
        requestFirstPage();
      },
      onSessionActivity: (data) => {
        if (data.event === 'restored') {
          setRows((prev) => (prev ? prev.filter((row) => row.id !== data.session_id) : prev));
        } else if (data.event === 'archived') {
          requestFirstPage();
        }
      },
      onConnected: () => {
        requestFirstPage();
      },
    });
    return () => {
      generationRef.current += 1;
      disconnect();
    };
  }, [api, requestFirstPage, retryFirstPage]);

  // Restore scroll position when returning from an archived chat.
  useEffect(() => {
    const top = readArchivedScroll();
    const restore = () => writeAppShellScrollTop(appShellScrollElement(), top);
    restore();
    const frame = requestAnimationFrame(restore);
    markArchivedRestored();
    const scrollEl = appShellScrollElement();
    const onScroll = () => rememberArchivedScroll(readAppShellScrollTop(scrollEl));
    scrollEl?.addEventListener?.('scroll', onScroll, { passive: true });
    return () => {
      cancelAnimationFrame(frame);
      scrollEl?.removeEventListener?.('scroll', onScroll);
    };
  }, []);

  // Auto-page on scrolling near the bottom, paused on failed/empty read until manual retry.
  useEffect(() => {
    const sentinel = sentinelRef.current;
    if (!sentinel || !nextCursor || loadingMore) return;
    if (typeof IntersectionObserver === 'undefined') return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          loadMore('auto');
        }
      },
      { root: appShellScrollElement() as Element | null, rootMargin: '200px 0px' },
    );
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [nextCursor, loadingMore, loadMore]);

  const handleBack = () => {
    const idx = (window.history.state as { idx?: number } | null)?.idx;
    if (typeof idx === 'number' && idx > 0) {
      navigate(-1);
    } else {
      navigate('/projects');
    }
  };

  const captureForChatReturn = useCallback(() => {
    holdArchivedForChatReturn(readAppShellScrollTop(appShellScrollElement()));
  }, []);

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
        <h2 className="min-w-0 truncate text-sm font-semibold text-foreground">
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
            // its face + partner name (with Project behind it). If the partner
            // was removed meanwhile, invent nothing: no face and no handle, only
            // the title (and Project if present on an ordinary chat; for a
            // removed partner topic with no Project, literally the title alone).
            const secondary = partnerName
              ? (projectName ? t('archived.partnerInProject', { partner: partnerName, project: projectName }) : partnerName)
              : partnerHandle
                ? null
                : projectName;
            const relativeTime = formatRelativeTime(row.archived_at, t);
            const ariaLabel = listFormatter.format(
              [displayTitle, secondary, relativeTime].filter(
                (part): part is string => Boolean(part),
              ),
            );
            return (
              <Link
                key={row.id}
                to={`/chat/${encodeURIComponent(row.id)}`}
                state={{ archivedChat: row }}
                data-archived-row={row.id}
                aria-label={ariaLabel}
                onClick={captureForChatReturn}
                className="press press-surface flex min-h-[3.375rem] min-w-0 items-center gap-2.5 rounded-lg px-3 py-2 text-left transition-colors hover:bg-wash active:bg-wash-press"
              >
                {partnerBot && partnerName ? (
                  <span aria-hidden="true" className="inline-grid size-6 shrink-0 place-items-center">
                    <BotFace avatar={partnerBot.avatar} name={partnerName} size={24} inList />
                  </span>
                ) : null}
                <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                  <span className="flex items-center gap-2">
                    <span className="min-w-0 flex-1 truncate text-scope-row font-medium leading-5 text-foreground">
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
            );
          })}

          {nextCursor && loadingMore && <ArchivedRowsSkeleton rows={2} />}

          {nextCursor && !loadingMore && (
            <div ref={sentinelRef}>
              <button
                type="button"
                onClick={() => loadMore('manual')}
                className="flex w-full items-center justify-center gap-1.5 rounded-lg px-3 py-2.5 text-[12px] font-medium text-cyan-ink transition hover:bg-cyan/[0.06]"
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
