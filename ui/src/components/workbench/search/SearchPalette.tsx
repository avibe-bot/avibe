import { useEffect, useInsertionEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';
import * as DialogPrimitive from '@radix-ui/react-dialog';
import { AlertCircle, Loader2, Search } from 'lucide-react';

import { appTabHref, tabModifierLabel, type LaunchModifiers } from '../../../apps/appLaunch';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { isComposingKey } from '@/lib/imeComposition';
import { useMessageSearch } from '../../../lib/useMessageSearch';
import { Dialog, DialogOverlay, DialogPortal, DialogTitle } from '../../ui/dialog';
import { Input } from '../../ui/input';
import { Switch } from '../../ui/switch';
import { AppSearchResultSection } from './AppSearchResults';
import { ArchiveUnavailableNotice } from '../ArchiveUnavailableNotice';
import { SearchResultGroup } from './SearchResultGroup';
import { useAppSearchResults, useOpenSearchApp } from './useAppSearch';
import type { KeepItem } from '../../../context/ApiContext';
import { lightWhenThere } from '../todo/lightWhenThere';
import { KeptList } from '../todo/TodoTab';
import { useTodos } from '../todo/TodosContext';

type SearchPaletteProps = {
  open: boolean;
  onClose: () => void;
};

// One footer keyboard hint: a key-cap pill + its label (↑↓ Navigate, etc.).
// Key cornerRadius 5 / #FFFFFF0F / border, mono key + Inter muted label.
const FooterHint: React.FC<{ keyLabel: string; label: string }> = ({ keyLabel, label }) => (
  <span className="flex items-center gap-1.5">
    <kbd className="flex items-center justify-center rounded-[5px] border border-edge bg-foreground/[0.06] px-1.5 py-0.5 font-mono text-[10px] font-bold text-muted shadow-elevation-0">
      {keyLabel}
    </kbd>
    <span className="text-[11px] text-muted">{label}</span>
  </span>
);

// Desktop ⌘K command palette for global app + message-content search
// (ui/design: search/search-palette/open).
// A centered 720px modal: a query row (mint search glyph + text input + an Esc
// pill), a scrollable results area grouped by session via the shared
// <SearchResultGroup>, and a footer of keyboard hints. Message hits stay
// server-driven; the Apps section filters the built-in registry + Show Pages
// inventory client-side. Selecting a message routes to /chat/<session>?msg=<message>.
export const SearchPalette: React.FC<SearchPaletteProps> = ({ open, onClose }) => {
  const active = useRouteSurfaceActive();
  const current = useRef({ active, open, onClose });
  useLayoutEffect(() => { current.current = { active, open, onClose }; }, [active, open, onClose]);
  // A genuine close retires this search. Suspension keeps its input owner but
  // unmounts the presentation and its data/focus effects.
  return open ? <SearchSession
    active={active}
    onClose={() => {
      if (current.current.active && current.current.open) current.current.onClose();
    }}
    onCloseAutoFocus={(event) => {
      if (!current.current.active || current.current.open) event.preventDefault();
    }}
  /> : null;
};

const SearchSession = ({ active, onClose, onCloseAutoFocus }: {
  active: boolean;
  onClose: () => void;
  onCloseAutoFocus: (event: Event) => void;
}) => {
  const live = useRef(true);
  useLayoutEffect(() => {
    live.current = true;
    return () => { live.current = false; };
  }, []);
  const [query, setQuery] = useState('');
  const [includeArchived, setIncludeArchived] = useState(false);
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  return active ? <SearchPresentation
    query={query} setQuery={setQuery}
    includeArchived={includeArchived} setIncludeArchived={setIncludeArchived}
    selectedKey={selectedKey} setSelectedKey={setSelectedKey}
    onClose={() => { if (live.current) onClose(); }} onCloseAutoFocus={onCloseAutoFocus}
  /> : null;
};

const SearchPresentation = ({ query, setQuery, includeArchived, setIncludeArchived,
  selectedKey, setSelectedKey, onClose, onCloseAutoFocus }: {
  query: string;
  setQuery: (value: string) => void;
  includeArchived: boolean;
  setIncludeArchived: (value: boolean) => void;
  selectedKey: string | null;
  setSelectedKey: (value: string | null) => void;
  onClose: () => void;
  onCloseAutoFocus: (event: Event) => void;
}) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const presented = useRef(false);
  useInsertionEffect(() => {
    presented.current = true;
    return () => { presented.current = false; };
  }, []);
  const { results, loading, error } = useMessageSearch(query, { includeArchived });
  const { results: appResults, loading: appsLoading } = useAppSearchResults(query);
  const { keeps, keepsStatus, keepsLoadedOnce, keepsRefreshFailed, keepsArchiveUnavailable } = useTodos();
  const openSearchApp = useOpenSearchApp();
  const inputRef = useRef<HTMLInputElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);

  const showKept = keeps.length > 0 || keepsRefreshFailed || Boolean(keepsArchiveUnavailable?.affected_session_ids?.length) || (!keepsLoadedOnce && keepsStatus === 'failed');
  const trimmed = query.trim();
  const visibleSessions = useMemo(
    () => (results?.sessions ?? []).filter((s) => !(s.archive_unavailable && s.matches.length === 0)),
    [results?.sessions],
  );
  const hasMessageResults = visibleSessions.length > 0 || Boolean(results?.archive_unavailable?.affected_session_ids?.length);
  const hasResults = appResults.length > 0 || hasMessageResults;
  const showError = trimmed.length > 0 && !loading && !!error;
  const showEmpty = trimmed.length > 0 && !loading && !appsLoading && results !== null && !hasResults;
  const showHint = trimmed.length === 0;

  // One flat navigation order: saved items under an empty query, or Apps then message groups.
  const flatTargets = useMemo(
    () => (showHint
      ? keeps
          .filter((keep) => !keep.not_found && Boolean(keep.session_id))
          .map((keep) => ({ kind: 'keep' as const, key: `keep:${keep.id}`, keep }))
      : [
          ...appResults.map((result) => ({ kind: 'app' as const, key: `app:${result.key}`, result })),
          ...(results?.sessions ?? []).flatMap((session) =>
            session.matches.map((match) => ({
              kind: 'message' as const,
              key: `message:${session.session_id}:${match.id}`,
              sessionId: session.session_id,
              messageId: match.id,
            })),
          ),
        ]),
    [appResults, keeps, results, showHint],
  );

  // A changed result set falls back to its first row without a state-sync
  // effect. Arrow navigation only stores an explicit key while it stays valid.
  const selectedTarget = flatTargets.find((target) => target.key === selectedKey) ?? flatTargets[0];
  // Whether the highlighted row actually HAS a browser-tab surface: the ⌘↵ hint below
  // must not promise a tab for a message hit, nor for a window-only app such as the
  // Library, where `openSearchApp` falls back to a workbench window (§7.1m).
  const selectedTabHref =
    selectedTarget?.kind === 'app'
      ? appTabHref({
          appId: selectedTarget.result.appId,
          sessionId: selectedTarget.result.kind === 'showpage' ? selectedTarget.result.sessionId : null,
        })
      : null;

  const handleSelect = (sessionId: string, messageId: string) => {
    if (!presented.current) return;
    navigate(`/chat/${encodeURIComponent(sessionId)}?msg=${encodeURIComponent(messageId)}`);
    onClose();
  };

  const handleKeepSelect = (keep: KeepItem) => {
    if (!presented.current || keep.not_found || !keep.session_id) return;
    if (keep.words && keep.words.stands !== false) {
      lightWhenThere(keep.message_id, keep.words.text, { text: keep.words.text, nth: keep.words.nth });
    }
    navigate(`/chat/${encodeURIComponent(keep.session_id)}?msg=${encodeURIComponent(keep.message_id)}`);
    onClose();
  };

  // `launch` carries the activating event's modifiers, so ⌘/Ctrl+click AND
  // ⌘/Ctrl+Enter open the app in a browser tab (§7.1m).
  const handleAppSelect = (result: (typeof appResults)[number], launch?: LaunchModifiers) => {
    if (!presented.current) return;
    openSearchApp(result, launch);
    onClose();
  };

  const moveSelection = (delta: number) => {
    if (flatTargets.length === 0) return;
    const idx = flatTargets.findIndex((target) => target.key === selectedTarget?.key);
    const next = idx < 0 ? 0 : (idx + delta + flatTargets.length) % flatTargets.length;
    setSelectedKey(flatTargets[next].key);
  };

  const onKeyDown = (e: React.KeyboardEvent) => {
    // While an IME composition is active (Chinese/Japanese/Korean candidate
    // selection), ArrowUp/Down/Enter belong to the IME — navigating candidates
    // and committing the chosen one. Intercepting them would steal those keys
    // from the input. The two signals a browser may announce this through are
    // read by the shared guard.
    if (isComposingKey(e)) return;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      moveSelection(1);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      moveSelection(-1);
    } else if (e.key === 'Enter') {
      // Result rows are real <Button>s now (focusable via Tab). Only treat Enter
      // as "open the arrow-selected hit" while the SEARCH INPUT holds focus; when
      // a row Button is focused, let its native Enter→click fire so the FOCUSED
      // row activates instead of the (possibly different) arrow-selected one.
      if (document.activeElement !== inputRef.current) return;
      e.preventDefault();
      if (selectedTarget?.kind === 'app') handleAppSelect(selectedTarget.result, e);
      else if (selectedTarget?.kind === 'keep') handleKeepSelect(selectedTarget.keep);
      else if (selectedTarget) handleSelect(selectedTarget.sessionId, selectedTarget.messageId);
    }
  };

  // Scroll the highlighted row into view only when the selected key actually changes,
  // so updating/unsaving another saved item never jumps a scrolled list back to the top.
  const selectedTargetKey = selectedTarget?.key ?? null;
  useEffect(() => {
    if (!selectedTargetKey || !listRef.current) return;
    const el = listRef.current.querySelector<HTMLElement>('[aria-current="true"]');
    el?.scrollIntoView({ block: 'nearest' });
  }, [selectedTargetKey]);

  return (
    <Dialog open onOpenChange={(next) => { if (!next && presented.current) onClose(); }}>
      <DialogPortal>
        {/* Dark in every theme, and declared so for the iOS status bar. */}
        <DialogOverlay className="bg-[#05050B]/85 scheme-dark" />
        <DialogPrimitive.Content
          onKeyDown={onKeyDown}
          onOpenAutoFocus={(e) => {
            // Focus the query field rather than the first row, so typing flows
            // straight into the search input.
            e.preventDefault();
            if (presented.current) inputRef.current?.focus();
          }}
          onCloseAutoFocus={onCloseAutoFocus}
          onPointerDownOutside={(event) => {
            const target = (event.detail?.originalEvent?.target ?? event.target);
            if (target instanceof Element && target.closest('[data-toast-region]')) {
              event.preventDefault();
            }
          }}
          onInteractOutside={(event) => {
            const target = (event.detail?.originalEvent?.target ?? event.target);
            if (target instanceof Element && target.closest('[data-toast-region]')) {
              event.preventDefault();
            }
          }}
          aria-describedby={undefined}
          className="fixed left-1/2 top-[120px] z-50 flex max-h-[min(640px,calc(100dvh-160px))] w-[720px] max-w-[calc(100vw-2rem)] -translate-x-1/2 flex-col overflow-hidden rounded-2xl border border-edge bg-popover shadow-elevation-3 data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=open]:fade-in-0 data-[state=closed]:fade-out-0 data-[state=open]:zoom-in-95 data-[state=closed]:zoom-out-95"
        >
          <DialogTitle className="sr-only">{t('workbench.search.title')}</DialogTitle>

          {/* Query row — mint search glyph + input + Esc pill. */}
          <div className="flex shrink-0 items-center gap-3 border-b border-border px-[18px] py-4">
            <Search className="size-[18px] shrink-0 text-mint-ink" />
            <Input
              ref={inputRef}
              variant="bare"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                setSelectedKey(null);
              }}
              placeholder={t('workbench.search.placeholder')}
              className="min-w-0 flex-1 text-[17px]"
              aria-label={t('workbench.search.placeholder')}
              spellCheck={false}
              autoComplete="off"
            />
            {(loading || appsLoading) && <Loader2 className="size-4 shrink-0 animate-spin text-muted" />}
            <kbd className="shrink-0 rounded-md border border-edge bg-foreground/[0.06] px-2 py-[3px] font-mono text-[11px] text-muted shadow-elevation-0">
              {t('workbench.search.kbdEsc')}
            </kbd>
          </div>

          {/* Results / states. */}
          <div ref={listRef} className="min-h-0 flex-1 overflow-y-auto px-2.5 py-2">
            {showHint && showKept && (
              <KeptList
                selectedId={selectedTarget?.kind === 'keep' ? selectedTarget.keep.id : undefined}
                onOpen={onClose}
                onFocusSearch={() => inputRef.current?.focus()}
              />
            )}
            {showHint && !showKept && (
              <div className="px-2.5 py-10 text-center text-[13px] text-muted">
                {t('workbench.search.hint')}
              </div>
            )}
            {showEmpty && (
              <div className="px-2.5 py-10 text-center text-[13px] text-muted">
                {t('workbench.search.empty')}
              </div>
            )}
            {showError && (
              <div className="px-2.5 py-10">
                <div className="mx-auto flex max-w-sm items-center gap-2 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[13px] text-destructive-ink">
                  <AlertCircle className="size-4 shrink-0" />
                  <span>{t('workbench.search.error')}</span>
                </div>
              </div>
            )}
            {hasResults && (
              <div className="flex flex-col gap-1.5">
                <ArchiveUnavailableNotice summary={results?.archive_unavailable} />
                <AppSearchResultSection
                  results={appResults}
                  selectedKey={selectedTarget?.kind === 'app' ? selectedTarget.result.key : undefined}
                  onSelect={handleAppSelect}
                />
                {visibleSessions.map((session) => (
                  <SearchResultGroup
                    key={session.session_id}
                    session={session}
                    selectedId={
                      selectedTarget?.kind === 'message' && selectedTarget.sessionId === session.session_id
                        ? selectedTarget.messageId
                        : undefined
                    }
                    onSelect={(match) => handleSelect(session.session_id, match.id)}
                  />
                ))}
              </div>
            )}
          </div>

          {/* Footer keyboard hints. */}
          <div className="flex shrink-0 items-center gap-4 border-t border-border bg-foreground/[0.02] px-4 py-[11px]">
            <FooterHint keyLabel="↑↓" label={t('workbench.search.kbdNavigate')} />
            <FooterHint keyLabel="↵" label={t('workbench.search.kbdOpen')} />
            {/* Only while an app WITH a tab surface is highlighted: ⌘↵ opens it as a
                browser tab (§7.1m), which a message hit has no equivalent of — so the
                hint appears with the target it applies to instead of always sitting in
                the footer. */}
            {selectedTabHref && (
              <FooterHint
                keyLabel={`${tabModifierLabel()}↵`}
                label={t('workbench.search.kbdNewTab')}
              />
            )}
            <FooterHint keyLabel={t('workbench.search.kbdEsc')} label={t('workbench.search.kbdClose')} />
            {/* Archived opt-in — off on every open; archived hits open read-only. */}
            <label className="flex items-center gap-1.5 text-[11px] text-muted">
              <Switch
                checked={includeArchived}
                onCheckedChange={setIncludeArchived}
                label={t('workbench.search.includeArchived')}
                size="sm"
              />
              {t('workbench.search.includeArchived')}
            </label>
            <span className="flex-1" />
            <span className="truncate text-[11px] text-muted">{t('workbench.search.footerNote')}</span>
          </div>
        </DialogPrimitive.Content>
      </DialogPortal>
    </Dialog>
  );
};
