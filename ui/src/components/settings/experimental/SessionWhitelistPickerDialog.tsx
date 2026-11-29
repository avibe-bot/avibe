// Searchable multi-select session picker for Settings › Experimental › Information cocoon
// (ui/design: settings/source-filter-whitelist/*; docs/plans/vibey-source-filter-session-whitelist.md).
//
// Contract invariants:
// - Draft selection lives in an independent Map keyed by immutable `session_id` so search queries,
//   background-toggle switches, and pagination never drop or rebuild saved/checked IDs.
// - Non-Vibey/ineligible entries are disabled and cannot be checked; previously saved entries that
//   became archived/unavailable/inactive remain uncheckable so the user can remove them.
// - Cancel/close discards draft changes without sending any PUT; Save sends only `session_ids`.
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Loader2, Search, X } from 'lucide-react';
import clsx from 'clsx';

import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Switch } from '@/components/ui/switch';
import { SearchField } from '../SettingsPrimitives';
import {
  sourceFilterApi,
  type SourceFilterSessionEntry,
} from './sourceFilterApi';
import {
  buildPickerSections,
  mergeUniqueSessionEntries,
  sessionDisplayTitle,
  summarizeDraftSelection,
} from './sourceFilterSelection';
import { SessionMetaLine, SourceFilterSessionBadges } from './SourceFilterScopePanel';

const SEARCH_DEBOUNCE_MS = 200;
const PAGE_LIMIT = 50;
const EMPTY_SESSIONS: SourceFilterSessionEntry[] = [];

type CandidateResults = {
  filterKey: string | null;
  sessions: SourceFilterSessionEntry[];
  nextPage: number | null;
  error: boolean;
};

const EMPTY_RESULTS: CandidateResults = {
  filterKey: null,
  sessions: EMPTY_SESSIONS,
  nextPage: null,
  error: false,
};

const filterKeyOf = (q: string, includeBg: boolean): string => `${q.trim()}\0${includeBg ? '1' : '0'}`;

const PickerSessionRow: React.FC<{
  entry: SourceFilterSessionEntry;
  checked: boolean;
  /** Already-saved inactive items can still be unchecked to remove them. */
  allowUncheck?: boolean;
  disabled?: boolean;
  onToggle: (entry: SourceFilterSessionEntry) => void;
}> = ({ entry, checked, allowUncheck = false, disabled = false, onToggle }) => {
  const { t } = useTranslation();
  const title = sessionDisplayTitle(entry, t);
  const canInteract = !disabled && (entry.selectable || (checked && allowUncheck));
  const unsupported = !entry.selectable && !checked;

  return (
    <button
      type="button"
      role="checkbox"
      aria-checked={checked}
      disabled={!canInteract}
      onClick={() => { if (canInteract) onToggle(entry); }}
      data-picker-session={entry.id}
      className={clsx(
        'flex min-h-13 w-full items-start gap-3 rounded-lg border px-3 py-2.5 text-left transition-colors',
        unsupported
          ? 'cursor-not-allowed border-transparent bg-surface-wash/40 opacity-65'
          : checked
            ? 'border-mint/40 bg-mint-soft'
            : 'border-transparent hover:bg-surface-wash',
      )}
    >
      <Checkbox presentational checked={checked} disabled={!canInteract} className="mt-0.5" />
      <div className="flex min-w-0 flex-1 flex-col gap-0.5">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className={clsx('min-w-0 truncate text-[13px] font-medium', unsupported ? 'text-muted' : 'text-foreground')}>
            {title}
          </span>
          <SourceFilterSessionBadges entry={entry} surface={checked && !entry.selectable ? 'summary' : 'picker'} />
        </div>
        <SessionMetaLine entry={entry} />
      </div>
    </button>
  );
};

export type SessionWhitelistPickerDialogProps = {
  open: boolean;
  initialSelected: readonly SourceFilterSessionEntry[];
  saving?: boolean;
  saveError?: string | null;
  /** Incremented by the parent when a save rejection invalidates the visible candidate list. */
  reloadNonce?: number;
  onCancel: () => void;
  onSave: (sessionIds: string[]) => Promise<void> | void;
};

export const SessionWhitelistPickerDialog: React.FC<SessionWhitelistPickerDialogProps> = ({
  open,
  initialSelected,
  saving = false,
  saveError = null,
  reloadNonce = 0,
  onCancel,
  onSave,
}) => {
  const { t } = useTranslation();
  const [query, setQuery] = useState('');
  const [includeBackground, setIncludeBackground] = useState(false);
  const [draft, setDraft] = useState<Map<string, SourceFilterSessionEntry>>(() => new Map());
  const [results, setResults] = useState<CandidateResults>(EMPTY_RESULTS);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);

  const requestCounter = useRef(0);
  const abortRef = useRef<AbortController | null>(null);
  const initialSelectedRef = useRef(initialSelected);
  useEffect(() => { initialSelectedRef.current = initialSelected; }, [initialSelected]);

  // Seed fresh draft state only on open transitions so live status refreshes or parent
  // re-renders never wipe in-progress checks or the current search query.
  const wasOpen = useRef(false);
  useEffect(() => {
    if (open && !wasOpen.current) {
      setDraft(new Map(initialSelectedRef.current.map((entry) => [entry.id, entry])));
      setQuery('');
      setIncludeBackground(false);
      setResults(EMPTY_RESULTS);
    }
    if (!open && wasOpen.current) {
      requestCounter.current += 1;
      abortRef.current?.abort();
      abortRef.current = null;
      setQuery('');
      setIncludeBackground(false);
      setResults(EMPTY_RESULTS);
      setLoading(false);
      setLoadingMore(false);
    }
    wasOpen.current = open;
  }, [open]);

  const loadPage = useCallback(async (page: number, append: boolean, q: string, includeBg: boolean) => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const reqId = ++requestCounter.current;
    const key = filterKeyOf(q, includeBg);

    if (append) {
      setLoadingMore(true);
    } else {
      setLoading(true);
      setLoadingMore(false);
    }

    try {
      const result = await sourceFilterApi.listSessions({
        q,
        includeBackground: includeBg,
        page,
        limit: PAGE_LIMIT,
        signal: controller.signal,
      });
      if (reqId !== requestCounter.current || controller.signal.aborted) return;
      setResults((prev) => ({
        filterKey: key,
        sessions: append && prev.filterKey === key
          ? mergeUniqueSessionEntries(prev.sessions, result.sessions)
          : result.sessions,
        nextPage: result.next_page,
        error: false,
      }));
    } catch {
      if (reqId !== requestCounter.current || controller.signal.aborted) return;
      setResults((prev) => ({
        filterKey: key,
        sessions: append && prev.filterKey === key ? prev.sessions : EMPTY_SESSIONS,
        nextPage: append && prev.filterKey === key ? prev.nextPage : null,
        error: true,
      }));
    } finally {
      if (reqId === requestCounter.current) {
        setLoading(false);
        setLoadingMore(false);
      }
    }
  }, []);

  const lastReloadNonce = useRef(reloadNonce);
  useEffect(() => {
    if (!open) {
      lastReloadNonce.current = reloadNonce;
      return undefined;
    }
    const forcedReload = reloadNonce !== lastReloadNonce.current;
    lastReloadNonce.current = reloadNonce;
    // Immediately invalidate any in-flight request when filters change so an older response
    // resolving during the debounce window can never populate the new query.
    requestCounter.current += 1;
    abortRef.current?.abort();
    abortRef.current = null;

    const delay = !forcedReload && query.trim().length > 0 ? SEARCH_DEBOUNCE_MS : 0;
    const timer = window.setTimeout(() => {
      void loadPage(1, false, query, includeBackground);
    }, delay);
    return () => {
      window.clearTimeout(timer);
    };
  }, [open, query, includeBackground, reloadNonce, loadPage]);

  useEffect(() => () => {
    requestCounter.current += 1;
    abortRef.current?.abort();
  }, []);

  const toggle = useCallback((entry: SourceFilterSessionEntry) => {
    setDraft((prev) => {
      const next = new Map(prev);
      if (next.has(entry.id)) {
        next.delete(entry.id);
      } else if (entry.selectable) {
        next.set(entry.id, entry);
      }
      return next;
    });
  }, []);

  const clearAll = useCallback(() => {
    setDraft(new Map());
  }, []);

  const currentFilterKey = filterKeyOf(query, includeBackground);
  const resultsAreFresh = results.filterKey === currentFilterKey;
  const candidates = resultsAreFresh ? results.sessions : EMPTY_SESSIONS;
  const nextPage = resultsAreFresh ? results.nextPage : null;
  const loadError = resultsAreFresh && results.error;
  const isLoading = loading || !resultsAreFresh;

  const sections = useMemo(
    () => buildPickerSections(candidates, draft, query),
    [candidates, draft, query],
  );
  const { selectedCount, eligibleCount } = useMemo(
    () => summarizeDraftSelection(draft),
    [draft],
  );

  const trimmedQuery = query.trim();
  const searching = trimmedQuery.length > 0;
  const footerCountText = selectedCount === 0
    ? t('settings.experimental.sourceFilter.picker.countZero')
    : selectedCount === eligibleCount
      ? t('settings.experimental.sourceFilter.picker.countSelected', { count: selectedCount })
      : t('settings.experimental.sourceFilter.picker.countSelectedWithActive', {
          total: selectedCount,
          active: eligibleCount,
        });

  return (
    <Dialog open={open} onOpenChange={(nextOpen) => { if (!nextOpen && !saving) onCancel(); }}>
      <DialogContent
        keepOnOutsideClick
        mobileSheetHeight="tall"
        closeLabel={t('common.close')}
        className="flex max-w-xl flex-col gap-0 overflow-hidden p-0 sm:h-160 max-md:h-[90dvh] max-md:w-full max-md:max-w-none max-md:p-0 max-md:pt-2"
      >
        <DialogHeader className="shrink-0 space-y-1 border-b border-border px-5 pb-3.5 pt-4 text-left max-md:px-4 max-md:pt-2.5">
          <DialogTitle className="pr-8 text-[15px] font-semibold text-foreground">
            {t('settings.experimental.sourceFilter.picker.title')}
          </DialogTitle>
          <DialogDescription className="text-[12px] leading-relaxed text-muted">
            {t('settings.experimental.sourceFilter.picker.description')}
          </DialogDescription>
        </DialogHeader>

        {/* Sticky search field */}
        <div className="shrink-0 border-b border-border bg-surface px-4 py-3 md:px-5">
          <div className="relative">
            <SearchField
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              maxLength={200}
              placeholder={t('settings.experimental.sourceFilter.picker.searchPlaceholder')}
              aria-label={t('settings.experimental.sourceFilter.picker.searchLabel')}
              className={clsx(
                '[&::-webkit-search-cancel-button]:hidden [&::-webkit-search-decoration]:hidden',
                searching && 'pr-9',
              )}
            />
            {searching && (
              <button
                type="button"
                aria-label={t('settings.experimental.sourceFilter.picker.clearSearch')}
                onClick={() => setQuery('')}
                className="absolute right-2.5 top-1/2 -translate-y-1/2 rounded p-1 text-muted hover:text-foreground"
              >
                <X className="size-3.5" />
              </button>
            )}
          </div>
        </div>

        {/* Scrollable results list */}
        <div className="min-h-0 flex-1 overflow-y-auto px-3 py-3 md:px-4">
          {saveError && (
            <p role="alert" className="mb-3 rounded-lg border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink">
              {saveError}
            </p>
          )}
          {loadError ? (
            <div className="flex flex-col items-center justify-center gap-2.5 px-4 py-12 text-center">
              <p role="alert" className="text-[13px] text-destructive">
                {t('settings.experimental.sourceFilter.picker.loadFailed')}
              </p>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => void loadPage(1, false, query, includeBackground)}
              >
                {t('settings.experimental.sourceFilter.picker.retry')}
              </Button>
            </div>
          ) : isLoading && candidates.length === 0 && sections.pinnedSelected.length === 0 ? (
            <div className="flex items-center justify-center gap-2 py-12 text-[13px] text-muted">
              <Loader2 className="size-4 animate-spin" aria-hidden />
              <span>{t('common.loading')}</span>
            </div>
          ) : sections.noResults ? (
            <div className="flex flex-col items-center justify-center gap-2.5 px-4 py-12 text-center">
              <span className="grid size-10 place-items-center rounded-xl border border-edge bg-field text-muted">
                <Search className="size-4" />
              </span>
              <p className="text-[13.5px] font-medium text-foreground">
                {t('settings.experimental.sourceFilter.picker.noResultsTitle', { query: trimmedQuery })}
              </p>
              <p className="max-w-sm text-[12px] leading-relaxed text-muted">
                {t('settings.experimental.sourceFilter.picker.noResultsHint')}
              </p>
              <Button type="button" variant="outline" size="sm" className="mt-1" onClick={() => setQuery('')}>
                {t('settings.experimental.sourceFilter.picker.clearSearch')}
              </Button>
            </div>
          ) : (
            <div className="flex flex-col gap-4">
              {sections.pinnedSelected.length > 0 && (
                <section
                  aria-label={t('settings.experimental.sourceFilter.picker.selectedGroup', { count: sections.pinnedSelected.length })}
                  className="flex flex-col gap-1"
                >
                  <div className="flex items-center justify-between px-2 py-1">
                    <span className="text-[11px] font-semibold tracking-wide text-muted">
                      {t('settings.experimental.sourceFilter.picker.selectedGroup', { count: sections.pinnedSelected.length })}
                    </span>
                    <button
                      type="button"
                      disabled={saving}
                      onClick={clearAll}
                      className="text-[11px] font-medium text-muted hover:text-foreground disabled:opacity-50"
                    >
                      {t('settings.experimental.sourceFilter.picker.clearAll')}
                    </button>
                  </div>
                  <div className="flex flex-col gap-1">
                    {sections.pinnedSelected.map((entry) => (
                      <PickerSessionRow
                        key={entry.id}
                        entry={entry}
                        checked
                        allowUncheck
                        disabled={saving}
                        onToggle={toggle}
                      />
                    ))}
                  </div>
                </section>
              )}

              {sections.supportedRows.length > 0 ? (
                <section
                  aria-label={searching
                    ? t('settings.experimental.sourceFilter.picker.matchingGroup', { count: sections.supportedRows.length })
                    : t('settings.experimental.sourceFilter.picker.recentGroup')}
                  className="flex flex-col gap-1"
                >
                  <div className="flex items-center justify-between px-2 py-1">
                    <span className="text-[11px] font-semibold tracking-wide text-muted">
                      {searching
                        ? t('settings.experimental.sourceFilter.picker.matchingGroup', { count: sections.supportedRows.length })
                        : t('settings.experimental.sourceFilter.picker.recentGroup')}
                    </span>
                    {isLoading && <Loader2 className="size-3.5 animate-spin text-muted" aria-hidden />}
                  </div>
                  <div className="flex flex-col gap-1">
                    {sections.supportedRows.map((entry) => (
                      <PickerSessionRow
                        key={entry.id}
                        entry={entry}
                        checked={draft.has(entry.id)}
                        allowUncheck
                        disabled={saving}
                        onToggle={toggle}
                      />
                    ))}
                  </div>
                </section>
              ) : !searching && isLoading ? (
                <div className="flex items-center justify-center gap-2 py-6 text-[12px] text-muted">
                  <Loader2 className="size-3.5 animate-spin" aria-hidden />
                  <span>{t('common.loading')}</span>
                </div>
              ) : !searching && !isLoading && sections.pinnedSelected.length === 0 ? (
                <div className="px-4 py-10 text-center text-[13px] text-muted">
                  {t('settings.experimental.sourceFilter.picker.emptyRecent')}
                </div>
              ) : null}

              {sections.unsupportedRows.length > 0 && (
                <section
                  aria-label={t('settings.experimental.sourceFilter.picker.unsupportedGroup', { count: sections.unsupportedRows.length })}
                  className="flex flex-col gap-1 border-t border-border pt-3"
                >
                  <div className="flex items-center justify-between px-2 py-1">
                    <span className="text-[11px] font-semibold tracking-wide text-muted">
                      {t('settings.experimental.sourceFilter.picker.unsupportedGroup', { count: sections.unsupportedRows.length })}
                    </span>
                  </div>
                  <div className="flex flex-col gap-1">
                    {sections.unsupportedRows.map((entry) => (
                      <PickerSessionRow
                        key={entry.id}
                        entry={entry}
                        checked={false}
                        disabled={saving}
                        onToggle={toggle}
                      />
                    ))}
                  </div>
                </section>
              )}

              {nextPage !== null && (
                <div className="flex justify-center pt-1">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={loadingMore || isLoading}
                    onClick={() => void loadPage(nextPage, true, query, includeBackground)}
                  >
                    {loadingMore && <Loader2 className="size-3.5 animate-spin" aria-hidden />}
                    {t('settings.experimental.sourceFilter.picker.loadMore')}
                  </Button>
                </div>
              )}
            </div>
          )}
        </div>

        {/* Footer: background opt-in + live selection summary + Cancel / Save */}
        <DialogFooter className="shrink-0 flex-col gap-3 border-t border-border bg-surface px-4 py-3 sm:flex-row sm:items-center sm:justify-between md:px-5 max-md:pb-[calc(1rem+env(safe-area-inset-bottom))]">
          <label className="flex cursor-pointer items-center gap-2 text-[12px] text-muted">
            <Switch
              checked={includeBackground}
              onCheckedChange={setIncludeBackground}
              disabled={saving}
              label={t('settings.experimental.sourceFilter.picker.includeBackground')}
              size="sm"
            />
            <span>{t('settings.experimental.sourceFilter.picker.includeBackground')}</span>
          </label>
          <div className="flex w-full items-center justify-between gap-2 sm:w-auto sm:justify-end">
            <span className="text-[12px] text-muted sm:mr-1" data-testid="source-filter-picker-count">
              {footerCountText}
            </span>
            <div className="flex items-center gap-2">
              <Button type="button" variant="outline" size="sm" disabled={saving} onClick={onCancel}>
                {t('common.cancel')}
              </Button>
              <Button
                type="button"
                variant="brand"
                size="sm"
                disabled={saving}
                onClick={() => void onSave(Array.from(draft.keys()))}
              >
                {saving && <Loader2 className="size-3.5 animate-spin" aria-hidden />}
                {t('common.save')}
              </Button>
            </div>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};
