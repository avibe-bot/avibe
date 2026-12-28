// Shipped Find bar and loading-older pill for in-conversation search (avibe-bot/avibe#4238).
// ui/design: chat/find/matches, chat/find/loading-older, chat/find/no-matches,
//            chat/find/phone-matches, chat/find/phone-loading-older, chat/find/phone-no-matches.
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronDown, ChevronUp, Loader2, Search, X } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { isComposingKey } from '@/lib/imeComposition';

import { isFindInChatChord } from './chatShortcuts';

export interface ChatFindBarProps {
  query: string;
  onQueryChange: (next: string) => void;
  /** One-based index of the active match, or 0 when there are no matches. */
  currentMatch: number;
  totalMatches: number;
  /** True while the first server check for the current query is still settling with 0 local hits. */
  searching?: boolean;
  /** True when the server search for the current query failed (never say "No matches"). */
  searchError?: boolean;
  onRetry?: () => void;
  /** Incremented whenever Cmd/Ctrl+F or the menu opens/re-focuses the bar. */
  focusNonce: number;
  onStep: (delta: 1 | -1) => void;
  onClose: () => void;
  variant: 'desktop' | 'phone';
}

export const ChatFindBar: React.FC<ChatFindBarProps> = ({
  query,
  onQueryChange,
  currentMatch,
  totalMatches,
  searching = false,
  searchError = false,
  onRetry,
  focusNonce,
  onStep,
  onClose,
  variant,
}) => {
  const { t } = useTranslation();
  const inputRef = useRef<HTMLInputElement | null>(null);
  const composingRef = useRef(false);
  const [composingValue, setComposingValue] = useState<string | null>(null);

  useEffect(() => {
    const el = inputRef.current;
    if (!el) return;
    // Only focus whichever responsive bar is actually visible (desktop vs phone).
    if (el.offsetParent === null) return;
    el.focus();
    el.select();
  }, [focusNonce]);

  const inputValue = composingValue ?? query;
  const hasQuery = query.trim().length > 0;
  const noMatches = !hasQuery || totalMatches === 0;
  const showSearchError = hasQuery && searchError && !searching;
  const showNoMatchesLabel = hasQuery && totalMatches === 0 && !searching && !searchError;

  const countNode = !hasQuery ? null : totalMatches > 0 ? (
    <span
      data-testid="chat-find-count"
      aria-live="polite"
      className="shrink-0 text-[12px] tabular-nums text-muted"
    >
      {t('chat.find.count', { current: currentMatch, total: totalMatches })}
    </span>
  ) : showNoMatchesLabel ? (
    <span
      data-testid="chat-find-count"
      aria-live="polite"
      className="shrink-0 text-[12px] text-muted"
    >
      {t('chat.find.noMatches')}
    </span>
  ) : showSearchError ? null : (
    <span data-testid="chat-find-count" aria-live="polite" className="shrink-0 text-[12px] text-muted">
      <Loader2 className="size-3 animate-spin" aria-hidden="true" />
    </span>
  );

  const errorBanner = showSearchError ? (
    <div
      role="alert"
      data-testid="chat-find-error"
      className="flex items-center justify-between gap-2 border-t border-border px-3 py-1.5 text-[11.5px] text-destructive-ink"
    >
      <span className="min-w-0 truncate">{t('workbench.search.error')}</span>
      {onRetry ? (
        <button
          type="button"
          onClick={onRetry}
          className="shrink-0 font-medium text-foreground underline underline-offset-2 transition hover:text-mint-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {t('common.retry')}
        </button>
      ) : null}
    </div>
  ) : null;

  const handleChange = (event: React.ChangeEvent<HTMLInputElement>) => {
    const next = event.target.value;
    if (composingRef.current || (event.nativeEvent as InputEvent | undefined)?.isComposing) {
      setComposingValue(next);
      return;
    }
    if (composingValue !== null) setComposingValue(null);
    onQueryChange(next);
  };

  const handleCompositionStart = () => {
    composingRef.current = true;
  };

  const handleCompositionEnd = (event: React.CompositionEvent<HTMLInputElement>) => {
    composingRef.current = false;
    setComposingValue(null);
    onQueryChange(event.currentTarget.value);
  };

  const handleKeyDown = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if (isComposingKey(event)) return;
    if (event.key === 'Enter') {
      event.preventDefault();
      if (!noMatches) onStep(event.shiftKey ? -1 : 1);
    } else if (event.key === 'Escape') {
      event.preventDefault();
      onClose();
    } else if (isFindInChatChord(event.nativeEvent)) {
      event.preventDefault();
      event.currentTarget.select();
    }
  };

  const placeholder = t('chat.find.placeholder');

  if (variant === 'phone') {
    return (
      <div
        data-chat-find-bar="phone"
        className="motion-find-in shrink-0 border-b border-border bg-background/95 px-3 py-2 backdrop-blur md:hidden"
      >
        <div className="flex items-center gap-1.5">
          <div className="flex h-9 min-w-0 flex-1 items-center gap-2 rounded-xl border border-edge bg-field px-2.5 shadow-elevation-0 focus-within:ring-2 focus-within:ring-ring/50">
            <Search className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
            <Input
              ref={inputRef}
              variant="bare"
              value={inputValue}
              onChange={handleChange}
              onCompositionStart={handleCompositionStart}
              onCompositionEnd={handleCompositionEnd}
              onKeyDown={handleKeyDown}
              placeholder={placeholder}
              aria-label={placeholder}
              spellCheck={false}
              autoComplete="off"
              autoCorrect="off"
              enterKeyHint="search"
              className="h-7 min-w-0 flex-1 px-0 text-[15px] text-foreground placeholder:text-muted"
            />
            {countNode}
          </div>
          <div className="flex shrink-0 items-center gap-0.5">
            <Button
              type="button"
              variant="ghost"
              size="icon"
              disabled={noMatches}
              onClick={() => onStep(-1)}
              aria-label={t('chat.find.previous')}
              className="size-8 text-muted hover:text-foreground disabled:opacity-35"
            >
              <ChevronUp className="size-4" />
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              disabled={noMatches}
              onClick={() => onStep(1)}
              aria-label={t('chat.find.next')}
              className="size-8 text-muted hover:text-foreground disabled:opacity-35"
            >
              <ChevronDown className="size-4" />
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              onClick={onClose}
              aria-label={t('chat.find.close')}
              className="size-8 text-muted hover:text-foreground"
            >
              <X className="size-4" />
            </Button>
          </div>
        </div>
        {errorBanner ? <div className="-mx-3 mt-2">{errorBanner}</div> : null}
      </div>
    );
  }

  return (
    <div
      data-chat-find-bar="desktop"
      className="pointer-events-none absolute inset-x-0 top-2.5 z-30 hidden px-8 md:block"
    >
      <div className="mx-auto flex w-full max-w-[1080px] justify-end">
        <div className="motion-find-in pointer-events-auto flex w-[340px] max-w-full flex-col overflow-hidden rounded-xl border border-edge bg-popover/95 shadow-elevation-2 backdrop-blur-md focus-within:ring-2 focus-within:ring-ring/45">
          <div className="flex h-10 items-center gap-1 pl-3 pr-1.5">
            <div className="flex min-w-0 flex-1 items-center gap-2">
              <Search className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
              <Input
                ref={inputRef}
                variant="bare"
                value={inputValue}
                onChange={handleChange}
                onCompositionStart={handleCompositionStart}
                onCompositionEnd={handleCompositionEnd}
                onKeyDown={handleKeyDown}
                placeholder={placeholder}
                aria-label={placeholder}
                spellCheck={false}
                autoComplete="off"
                autoCorrect="off"
                className="h-7 min-w-0 flex-1 px-0 text-[13px] text-foreground placeholder:text-muted"
              />
            </div>
            {countNode && <div className="px-1.5">{countNode}</div>}
            <span className="h-4 w-px shrink-0 bg-border" aria-hidden="true" />
            <div className="flex shrink-0 items-center">
              <Button
                type="button"
                variant="ghost"
                size="icon"
                disabled={noMatches}
                onClick={() => onStep(-1)}
                aria-label={t('chat.find.previous')}
                className="size-7 text-muted hover:text-foreground disabled:opacity-35"
              >
                <ChevronUp className="size-3.5" />
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                disabled={noMatches}
                onClick={() => onStep(1)}
                aria-label={t('chat.find.next')}
                className="size-7 text-muted hover:text-foreground disabled:opacity-35"
              >
                <ChevronDown className="size-3.5" />
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                onClick={onClose}
                aria-label={t('chat.find.close')}
                className="size-7 text-muted hover:text-foreground"
              >
                <X className="size-3.5" />
              </Button>
            </div>
          </div>
          {errorBanner}
        </div>
      </div>
    </div>
  );
};

export const ChatFindLoadingPill: React.FC = () => {
  const { t } = useTranslation();
  return (
    <div
      data-testid="chat-find-loading-older"
      className="pointer-events-none absolute inset-x-0 top-2.5 z-20 flex justify-center px-4 md:top-14"
    >
      <div
        role="status"
        className="motion-appear inline-flex items-center gap-1.5 rounded-full border border-edge bg-popover/95 px-3 py-1.5 text-[12px] text-muted shadow-elevation-1 backdrop-blur"
      >
        <Loader2 className="size-3.5 shrink-0 animate-spin text-muted" aria-hidden="true" />
        <span>{t('chat.find.loadingOlder')}</span>
      </div>
    </div>
  );
};
