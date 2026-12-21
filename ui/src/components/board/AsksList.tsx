// Props-only view of the 找你 list (ui/design: board/asks-list/*).
// Rows are grouped by urgency (停着等 / 今天 / 不急), then 看一眼, then 你回过.
// The undo line and any action error sit pinned at the list's foot (outside the scrolling rows).
import { useCallback, useEffect, useId, useMemo, useRef } from 'react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import { BotFace } from '@/components/workbench/bots/BotFace';
import type { TranslationKey } from '@/i18n/types';
import {
  formatAskAuthor,
  type AskActionError,
  type AskActionKind,
  type AskGroup,
  type AskTier,
  type EnvelopeRow,
} from '@/lib/board';
import type { BotAvatar } from '@/lib/bots';

import { AsksRow } from './AsksRow';
import { WhenMark } from './WhenMark';

const TIER_LABEL_KEY: Record<AskTier, TranslationKey> = {
  blocked: 'live.when.blocked',
  today: 'live.when.today',
  whenever: 'live.when.whenever',
  read: 'live.tier.read',
  answered: 'live.tier.answered',
};

const ACTION_ERROR_KEY: Record<AskActionKind, TranslationKey> = {
  answer: 'live.asks.failed.answer',
  dismiss: 'live.asks.failed.dismiss',
  undo: 'live.asks.failed.undo',
};

const isPressingTier = (tier: AskTier): tier is 'blocked' | 'today' =>
  tier === 'blocked' || tier === 'today';

export interface AsksListBot {
  /** Bot handle, or `null` for 「其他会话」 (renders title without a Bot face). */
  handle: string | null;
  name: string;
  avatar: BotAvatar | null;
}

export interface AsksListProps {
  groups: readonly AskGroup[];
  /** When scoped to one Bot, its face and name lead the header. Omit for an all-Bots list. */
  bot?: AsksListBot | null;
  /** Resolve a Bot handle to its display name in an all-Bots list. */
  botNameFor?: (handle: string | null) => string | null;
  /** Most recently cleared row; renders the pinned undo line at the foot when set. */
  lastDismissed?: EnvelopeRow | null;
  /** Latest failed action (`answer`, `dismiss`, or `undo`); renders an inline alert line at the foot. */
  actionError?: AskActionError | null;
  /** True when the envelope read was truncated; renders a muted notice at the end of the rows. */
  truncated?: boolean;
  /** Phone layout puts each group name above its rows; desktop puts it in the left gutter. */
  phone?: boolean;
  /** Reference epoch (ms) for relative timestamps. */
  now?: number;
  exitingIds?: ReadonlySet<string>;
  onOpen?: (row: EnvelopeRow) => void;
  onAnswer?: (messageId: string, choice: string) => void;
  onDismiss?: (messageId: string) => void;
  onUndo?: () => void;
  className?: string;
}

type PendingFocusTarget =
  | { kind: 'row'; messageId: string }
  | { kind: 'choice'; messageId: string; choice: string }
  | { kind: 'list' };

function findRowMainButton(container: HTMLElement | null, messageId: string): HTMLElement | null {
  if (!container) return null;
  for (const el of container.querySelectorAll<HTMLElement>('[data-ask-main]')) {
    if (el.dataset.askMain === messageId && !el.closest('[inert]')) return el;
  }
  return null;
}

function findChoiceButton(
  container: HTMLElement | null,
  messageId: string,
  choice: string,
): HTMLElement | null {
  if (!container) return null;
  for (const rowEl of container.querySelectorAll<HTMLElement>('[data-ask-id]')) {
    if (rowEl.dataset.askId !== messageId || rowEl.closest('[inert]')) continue;
    for (const btn of rowEl.querySelectorAll<HTMLElement>('[data-ask-choice]')) {
      if (btn.dataset.askChoice === choice) return btn;
    }
  }
  return null;
}

export function AsksList({
  groups,
  bot = null,
  botNameFor,
  lastDismissed = null,
  actionError = null,
  truncated = false,
  phone = false,
  now,
  exitingIds,
  onOpen,
  onAnswer,
  onDismiss,
  onUndo,
  className,
}: AsksListProps) {
  const { t, i18n } = useTranslation();
  const listId = useId();
  const listRef = useRef<HTMLDivElement | null>(null);
  const pendingFocusRef = useRef<PendingFocusTarget | null>(null);
  const lastTappedRef = useRef<{ messageId: string; choice: string } | null>(null);

  const isZh = (i18n.resolvedLanguage ?? i18n.language ?? '').toLowerCase().startsWith('zh');
  const visibleGroups = useMemo(
    () => groups.filter((group) => group.rows.length > 0),
    [groups],
  );
  const activeIds = useMemo(
    () =>
      visibleGroups.flatMap((group) =>
        group.rows
          .filter((row) => !exitingIds?.has(row.message_id))
          .map((row) => row.message_id),
      ),
    [exitingIds, visibleGroups],
  );

  // Move focus cleanly when an action removes a button/row or restores a row.
  useEffect(() => {
    const target = pendingFocusRef.current;
    if (!target) return;
    const container = listRef.current;
    if (!container) return;

    if (target.kind === 'choice') {
      const choiceBtn = findChoiceButton(container, target.messageId, target.choice);
      if (choiceBtn) {
        choiceBtn.focus();
        pendingFocusRef.current = null;
        return;
      }
    }
    if (target.kind === 'row') {
      const mainBtn = findRowMainButton(container, target.messageId);
      if (mainBtn) {
        mainBtn.focus();
        pendingFocusRef.current = null;
        return;
      }
    }
    if (target.kind === 'list') {
      container.focus();
      pendingFocusRef.current = null;
      return;
    }
    // Target row did not appear in this commit: fall back to list container if active element was lost.
    if (!container.contains(document.activeElement) || document.activeElement?.closest('[inert]')) {
      container.focus();
      pendingFocusRef.current = null;
    }
  }, [activeIds, visibleGroups, lastDismissed]);

  // If a quick-reply send fails, the row rolls back to its buttons: return focus to the tapped button.
  useEffect(() => {
    if (actionError?.action !== 'answer') return;
    const tapped = lastTappedRef.current;
    if (!tapped || tapped.messageId !== actionError.messageId) return;
    const choiceBtn = findChoiceButton(listRef.current, tapped.messageId, tapped.choice);
    if (choiceBtn) {
      choiceBtn.focus();
      pendingFocusRef.current = null;
    }
  }, [actionError, visibleGroups]);

  const handleDismiss = useCallback(
    (messageId: string) => {
      const idx = activeIds.indexOf(messageId);
      const nextId =
        idx >= 0
          ? (activeIds[idx + 1] ?? activeIds[idx - 1] ?? null)
          : (activeIds[0] ?? null);
      pendingFocusRef.current = nextId ? { kind: 'row', messageId: nextId } : { kind: 'list' };
      onDismiss?.(messageId);
    },
    [activeIds, onDismiss],
  );

  const handleAnswer = useCallback(
    (messageId: string, choice: string) => {
      lastTappedRef.current = { messageId, choice };
      pendingFocusRef.current = { kind: 'row', messageId };
      onAnswer?.(messageId, choice);
    },
    [onAnswer],
  );

  const handleUndo = useCallback(() => {
    if (lastDismissed) {
      pendingFocusRef.current = { kind: 'row', messageId: lastDismissed.message_id };
    } else {
      pendingFocusRef.current = { kind: 'list' };
    }
    onUndo?.();
  }, [lastDismissed, onUndo]);

  return (
    <div
      ref={listRef}
      tabIndex={-1}
      className={clsx('flex min-h-0 flex-col outline-none', className)}
      data-asks-list=""
    >
      <header className={clsx('flex shrink-0 items-center gap-2.5 pb-3 pt-4', phone ? 'px-5' : 'px-5.5')}>
        {bot && bot.handle !== null && <BotFace avatar={bot.avatar} name={bot.name} size={24} />}
        <h2 className="min-w-0 truncate text-base font-bold tracking-tight text-foreground">
          {bot ? t('live.asks.of', { name: bot.name }) : t('live.asks.title')}
        </h2>
      </header>

      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto overscroll-contain">
        {visibleGroups.length === 0 ? (
          <p
            data-asks-truncated={truncated ? '' : undefined}
            className={clsx('pb-6 text-scope-lead text-muted', phone ? 'px-5' : 'px-5.5')}
          >
            {truncated ? t('live.asks.truncated') : t('live.clear')}
          </p>
        ) : (
          <>
            {visibleGroups.map(({ tier, rows }) => {
              const headingId = `${listId}-tier-${tier}`;
              return (
                <section
                  key={tier}
                  data-tier={tier}
                  className={clsx('flex border-t border-border', phone && 'flex-col')}
                >
                  <h3
                    id={headingId}
                    className={clsx(
                      'flex shrink-0 items-center gap-1.75 whitespace-nowrap text-scope-sentence leading-5',
                      isPressingTier(tier) ? 'font-semibold text-foreground' : 'font-medium text-muted',
                      phone ? 'px-5 pt-3.5' : clsx(isZh ? 'w-23' : 'w-30', 'self-start pl-5.5 pr-3 pt-4'),
                    )}
                  >
                    {isPressingTier(tier) && <WhenMark when={tier} decorative />}
                    {t(TIER_LABEL_KEY[tier])}
                  </h3>
                  <ul
                    aria-labelledby={headingId}
                    className="flex min-w-0 flex-1 flex-col divide-y divide-border/70"
                  >
                    {rows.map((row) => (
                      <li key={row.message_id}>
                        <AsksRow
                          row={row}
                          tier={tier}
                          who={formatAskAuthor(row, {
                            scopedBotHandle: bot ? bot.handle : undefined,
                            botNameFor,
                          })}
                          phone={phone}
                          now={now}
                          exiting={exitingIds?.has(row.message_id) ?? false}
                          onOpen={onOpen}
                          onAnswer={handleAnswer}
                          onDismiss={handleDismiss}
                        />
                      </li>
                    ))}
                  </ul>
                </section>
              );
            })}
            {truncated && (
              <p
                data-asks-truncated=""
                className={clsx(
                  'border-t border-border py-3 text-scope-row text-muted',
                  phone ? 'px-5' : 'px-5.5',
                )}
              >
                {t('live.asks.truncated')}
              </p>
            )}
          </>
        )}
      </div>

      {/* Always-mounted live region so screen readers reliably announce the first clear. */}
      <div role="status" aria-live="polite" aria-atomic="true" className="sr-only">
        {lastDismissed ? t('live.asks.cleared', { subject: lastDismissed.subject }) : ''}
      </div>

      {actionError && (
        <div
          role="alert"
          data-asks-error=""
          className={clsx(
            'shrink-0 border-t border-border py-2.5 text-scope-row text-destructive-ink',
            phone ? 'px-5' : 'px-5.5',
          )}
        >
          {t(ACTION_ERROR_KEY[actionError.action])}
        </div>
      )}

      {lastDismissed && (
        <div
          data-asks-undo=""
          className={clsx(
            'flex shrink-0 items-center gap-3 border-t border-border py-3 text-scope-row text-muted',
            phone ? 'px-5' : 'px-5.5',
          )}
        >
          <span className="min-w-0 flex-1 truncate">
            {t('live.asks.cleared', { subject: lastDismissed.subject })}
          </span>
          <button
            type="button"
            onClick={handleUndo}
            className={clsx(
              'press relative ml-auto -mr-1 shrink-0 rounded-md px-1 py-0.5 font-semibold text-foreground hover:bg-wash active:bg-wash-press focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
              phone && "before:absolute before:-inset-x-2 before:-inset-y-2.5 before:content-['']",
            )}
          >
            {t('live.asks.undo')}
          </button>
        </div>
      )}
    </div>
  );
}
