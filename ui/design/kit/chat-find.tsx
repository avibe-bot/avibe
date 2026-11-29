// Proposed components for Find within the current conversation (avibe-bot/avibe#4238).
// Wraps the shipped ChatPage and renders only the not-yet-shipped find surface:
// - desktop floating find bar (top-right below ChatHeaderBar, aligned to the 1080px chat column)
// - phone docked single-row find bar (directly below ChatHeaderBar)
// - session menu entry ("Find in chat" / "在对话中查找") anchored to the shipped ⋯ trigger
// - inline gold match highlighting (active vs passive) over the shipped Transcript
// - calm loading capsule when jumping to a match in older, not-yet-loaded history.
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Archive, ChevronDown, ChevronUp, EyeOff, GitFork, Loader2, Pin, Search, X } from 'lucide-react';
import clsx from 'clsx';

import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';

import { useDraft } from './draft';

export type ChatFindStatus =
  | { kind: 'matches'; current: number; total: number }
  | { kind: 'loading'; current: number; total: number }
  | { kind: 'none' };

export interface ChatFindStageProps {
  viewport: 'desktop' | 'phone';
  mode: 'closed' | 'entry' | 'open';
  query?: string;
  status?: ChatFindStatus;
  /** Zero-based occurrence index inside the loaded transcript to paint as the active match.
   *  Omit (or null) when the active match is still being fetched from older history. */
  activeOccurrence?: number | null;
  /** Scroll the loaded transcript to top (for the loading-older state) instead of centering the active match. */
  scrollTop?: boolean;
  children: ReactNode;
}

const PASSIVE_MARK_CLASS = 'rounded-xs bg-gold/25 px-0.5 text-foreground';
const ACTIVE_MARK_CLASS = 'rounded-xs bg-gold px-0.5 font-medium text-gold-foreground ring-2 ring-gold/35';

function applyTranscriptHighlights(
  root: HTMLElement,
  query: string,
  activeOccurrence: number | null,
): HTMLElement | null {
  const transcript = root.querySelector<HTMLElement>('[data-testid="chat-transcript"]');
  if (!transcript || !query) return null;

  // Idempotent: skip if already marked for this query.
  if (transcript.dataset.chatFindMarked === query) {
    return transcript.querySelector<HTMLElement>('mark[data-chat-find-mark="active"]');
  }

  const lowerQuery = query.toLowerCase();
  const bodies = transcript.querySelectorAll<HTMLElement>('[data-message-id] .vr-markdown');
  if (bodies.length === 0) return null;

  let occurrence = 0;
  let activeEl: HTMLElement | null = null;

  for (const body of bodies) {
    const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
    const textNodes: Text[] = [];
    let current = walker.nextNode();
    while (current) {
      if (current instanceof Text && current.data && !current.parentElement?.closest('mark[data-chat-find-mark]')) {
        textNodes.push(current);
      }
      current = walker.nextNode();
    }

    for (const node of textNodes) {
      const text = node.data;
      const lower = text.toLowerCase();
      let from = 0;
      let idx = lower.indexOf(lowerQuery, from);
      if (idx === -1) continue;

      const fragment = document.createDocumentFragment();
      while (idx !== -1) {
        if (idx > from) fragment.appendChild(document.createTextNode(text.slice(from, idx)));
        const mark = document.createElement('mark');
        const isActive = activeOccurrence !== null && occurrence === activeOccurrence;
        mark.dataset.chatFindMark = isActive ? 'active' : 'match';
        mark.className = isActive ? ACTIVE_MARK_CLASS : PASSIVE_MARK_CLASS;
        mark.textContent = text.slice(idx, idx + query.length);
        if (isActive) activeEl = mark;
        fragment.appendChild(mark);
        occurrence += 1;
        from = idx + query.length;
        idx = lower.indexOf(lowerQuery, from);
      }
      if (from < text.length) fragment.appendChild(document.createTextNode(text.slice(from)));
      node.parentNode?.replaceChild(fragment, node);
    }
  }

  if (occurrence > 0) {
    transcript.dataset.chatFindMarked = query;
  }
  return activeEl;
}

const ChatFindBar: React.FC<{
  viewport: 'desktop' | 'phone';
  headerBottom: number;
  query: string;
  status: ChatFindStatus;
}> = ({ viewport, headerBottom, query, status }) => {
  const d = useDraft();
  const placeholder = d('在对话中查找', 'Find in chat');
  const prevLabel = d('上一处匹配', 'Previous match');
  const nextLabel = d('下一处匹配', 'Next match');
  const closeLabel = d('关闭查找', 'Close find');
  const noMatches = status.kind === 'none';

  const countNode =
    status.kind === 'none' ? (
      <span className="shrink-0 text-[12px] text-muted">{d('无匹配', 'No matches')}</span>
    ) : (
      <span className="shrink-0 text-[12px] tabular-nums text-muted">
        {status.current} / {status.total}
      </span>
    );

  if (viewport === 'phone') {
    return (
      <div
        data-chat-find-bar="phone"
        style={{ top: headerBottom }}
        className="fixed inset-x-0 z-50 border-b border-border bg-background/95 px-3 py-2 backdrop-blur"
      >
        <div className="flex items-center gap-1.5">
          <div className="flex h-9 min-w-0 flex-1 items-center gap-2 rounded-xl border border-edge bg-field px-2.5 shadow-elevation-0 ring-2 ring-ring/50">
            <Search className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
            <Input
              variant="bare"
              readOnly
              value={query}
              placeholder={placeholder}
              aria-label={placeholder}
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
              aria-label={prevLabel}
              className="size-8 text-muted hover:text-foreground disabled:opacity-35"
            >
              <ChevronUp className="size-4" />
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              disabled={noMatches}
              aria-label={nextLabel}
              className="size-8 text-muted hover:text-foreground disabled:opacity-35"
            >
              <ChevronDown className="size-4" />
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label={closeLabel}
              className="size-8 text-muted hover:text-foreground"
            >
              <X className="size-4" />
            </Button>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div
      data-chat-find-bar="desktop"
      style={{ top: headerBottom + 10 }}
      className="pointer-events-none fixed inset-x-0 z-50 px-8"
    >
      <div className="mx-auto flex w-full max-w-[1080px] justify-end">
        <div className="pointer-events-auto flex h-10 w-[340px] max-w-full items-center gap-1 rounded-xl border border-edge bg-popover/95 pl-3 pr-1.5 shadow-elevation-2 ring-2 ring-ring/45 backdrop-blur-md">
          <div className="flex min-w-0 flex-1 items-center gap-2">
            <Search className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
            <Input
              variant="bare"
              readOnly
              value={query}
              placeholder={placeholder}
              aria-label={placeholder}
              className="h-7 min-w-0 flex-1 px-0 text-[13px] text-foreground placeholder:text-muted"
            />
          </div>
          <div className="px-1.5">{countNode}</div>
          <span className="h-4 w-px shrink-0 bg-border" aria-hidden="true" />
          <div className="flex shrink-0 items-center">
            <Button
              type="button"
              variant="ghost"
              size="icon"
              disabled={noMatches}
              aria-label={prevLabel}
              className="size-7 text-muted hover:text-foreground disabled:opacity-35"
            >
              <ChevronUp className="size-3.5" />
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              disabled={noMatches}
              aria-label={nextLabel}
              className="size-7 text-muted hover:text-foreground disabled:opacity-35"
            >
              <ChevronDown className="size-3.5" />
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label={closeLabel}
              className="size-7 text-muted hover:text-foreground"
            >
              <X className="size-3.5" />
            </Button>
          </div>
        </div>
      </div>
    </div>
  );
};

const ChatFindLoadingPill: React.FC<{ top: number }> = ({ top }) => {
  const d = useDraft();
  return (
    <div style={{ top }} className="pointer-events-none fixed inset-x-0 z-50 flex justify-center px-4">
      <div
        role="status"
        className="inline-flex items-center gap-1.5 rounded-full border border-edge bg-popover/95 px-3 py-1.5 text-[12px] text-muted shadow-elevation-1 backdrop-blur"
      >
        <Loader2 className="size-3.5 shrink-0 animate-spin text-muted" aria-hidden="true" />
        <span>{d('正在加载更早的消息…', 'Loading earlier messages…')}</span>
      </div>
    </div>
  );
};

const ChatFindEntryMenu: React.FC<{
  viewport: 'desktop' | 'phone';
  anchor: { top: number; left: number; right: number };
}> = ({ viewport, anchor }) => {
  const { t } = useTranslation();
  const d = useDraft();
  const desktop = viewport === 'desktop';

  return (
    <div
      role="dialog"
      aria-label={t('workbench.sessionActions')}
      style={
        desktop
          ? { top: anchor.top + 6, left: anchor.left }
          : { top: anchor.top + 6, right: Math.max(12, anchor.right) }
      }
      className="fixed z-50 w-[184px] rounded-md border border-edge bg-popover p-1 text-text shadow-elevation-2"
    >
      <div role="group" className="flex flex-col">
        {/* Proposed entry: sits at the top of the existing ⋯ session menu so closed chat headers stay uncluttered. */}
        <button
          type="button"
          className="flex w-full items-center gap-2 rounded bg-wash px-2 py-1.5 text-left text-[12px] text-foreground"
        >
          <Search className="size-3 shrink-0 text-foreground" aria-hidden="true" />
          <span className="flex-1 truncate font-medium">{d('在对话中查找', 'Find in chat')}</span>
          {desktop && (
            <span className="shrink-0 font-mono text-[10px] text-muted" aria-hidden="true">
              ⌘F
            </span>
          )}
        </button>

        <div className="mt-1 border-t border-border pt-1">
          <button
            type="button"
            className="flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-[12px] text-foreground"
          >
            <Pin className="size-3 shrink-0 text-muted" aria-hidden="true" />
            <span className="flex-1 truncate">{t('workbench.sessionPin')}</span>
          </button>
        </div>

        <div className="mt-1 border-t border-border pt-1">
          <button
            type="button"
            className="flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-[12px] text-foreground"
          >
            <GitFork className="size-3 shrink-0 text-muted" aria-hidden="true" />
            <span className="flex-1 truncate">{t('workbench.sessionFork')}</span>
          </button>
          <button
            type="button"
            className="flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-[12px] text-foreground"
          >
            <EyeOff className="size-3 shrink-0 text-muted" aria-hidden="true" />
            <span className="flex-1 truncate">{t('workbench.sessionHideToBackground')}</span>
          </button>
        </div>

        <div className="mt-1 border-t border-border pt-1">
          <button
            type="button"
            className={clsx(
              'flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-[12px] text-pink-ink',
            )}
          >
            <Archive className="size-3 shrink-0" aria-hidden="true" />
            <span className="flex-1 truncate">{t('workbench.sessionArchive')}</span>
            {desktop && (
              <span className="shrink-0 font-mono text-[10px] text-muted" aria-hidden="true">
                ⇧⌘D
              </span>
            )}
          </button>
        </div>
      </div>
    </div>
  );
};

export const ChatFindStage: React.FC<ChatFindStageProps> = ({
  viewport,
  mode,
  query = '',
  status,
  activeOccurrence = null,
  scrollTop = false,
  children,
}) => {
  const { t } = useTranslation();
  const rootRef = useRef<HTMLDivElement | null>(null);
  const [headerBottom, setHeaderBottom] = useState(viewport === 'phone' ? 44 : 49);
  const [menuAnchor, setMenuAnchor] = useState<{ top: number; left: number; right: number } | null>(null);

  useLayoutEffect(() => {
    const root = rootRef.current;
    if (!root) return;

    const measure = () => {
      const header = root.querySelector<HTMLElement>('[data-chat-header]');
      if (header) {
        const rect = header.getBoundingClientRect();
        if (rect.height > 0) setHeaderBottom(Math.round(rect.bottom));
      }

      if (mode === 'entry') {
        const label = t('workbench.sessionActions');
        const triggers = Array.from(root.querySelectorAll<HTMLButtonElement>('[data-chat-header] button'));
        const visibleTrigger = triggers.find((button) => {
          if (button.getAttribute('aria-label') !== label) return false;
          const rect = button.getBoundingClientRect();
          return rect.width > 0 && rect.height > 0;
        });
        if (visibleTrigger) {
          const rect = visibleTrigger.getBoundingClientRect();
          setMenuAnchor({
            top: Math.round(rect.bottom),
            left: Math.round(rect.left),
            right: Math.round(window.innerWidth - rect.right),
          });
        }
      }

      // Reserve exact vertical clearance so the find bar (and the loading pill when bringing in
      // older history) never overlaps the first message in either viewport, matching the shipped
      // flex layout on phone and the top-padded scroll area on desktop.
      if (mode === 'open') {
        const transcript = root.querySelector<HTMLElement>('[data-testid="chat-transcript"]');
        if (transcript) {
          if (viewport === 'phone') {
            if (transcript.parentElement) {
              transcript.parentElement.style.paddingTop = '53px';
            }
            if (status?.kind === 'loading') {
              transcript.style.paddingTop = '36px';
            }
          } else {
            transcript.style.paddingTop = '44px';
          }
        }
      }
    };

    measure();
    const observer = new MutationObserver(measure);
    observer.observe(root, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [mode, status?.kind, t, viewport]);

  useEffect(() => {
    const root = rootRef.current;
    if (!root || mode !== 'open') return;
    const shouldHighlight = Boolean(query) && status?.kind !== 'none';

    const sync = () => {
      const transcript = root.querySelector<HTMLElement>('[data-testid="chat-transcript"]');
      if (!transcript) return;
      if (shouldHighlight) {
        const activeMark = applyTranscriptHighlights(root, query, activeOccurrence);
        if (scrollTop) {
          transcript.scrollTop = 0;
        } else if (activeMark) {
          activeMark.scrollIntoView({ block: 'center' });
        }
      } else if (scrollTop) {
        transcript.scrollTop = 0;
      }
    };

    sync();
    const observer = new MutationObserver(sync);
    observer.observe(root, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [activeOccurrence, mode, query, scrollTop, status?.kind]);

  const phoneFindBarHeight = 53;
  const loadingPillTop =
    viewport === 'phone' ? headerBottom + phoneFindBarHeight + 10 : headerBottom + 12;

  return (
    <div ref={rootRef} className="relative h-full w-full">
      {children}
      {mode === 'entry' && menuAnchor && <ChatFindEntryMenu viewport={viewport} anchor={menuAnchor} />}
      {mode === 'open' && status && (
        <>
          <ChatFindBar viewport={viewport} headerBottom={headerBottom} query={query} status={status} />
          {status.kind === 'loading' && <ChatFindLoadingPill top={loadingPillTop} />}
        </>
      )}
    </div>
  );
};
