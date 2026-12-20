// Props-only view of the 找你 list (ui/design: board/asks-list/*).
// Rows are grouped by urgency (停着等 / 今天 / 不急), then 看一眼, then 你回过.
// The undo line is pinned at the list's foot (outside the scrolling rows).
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import { BotFace } from '@/components/workbench/bots/BotFace';
import type { TranslationKey } from '@/i18n/types';
import {
  formatAskAuthor,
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

const isPressingTier = (tier: AskTier): tier is 'blocked' | 'today' =>
  tier === 'blocked' || tier === 'today';

export interface AsksListBot {
  handle: string;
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
  /** Phone layout puts each group name above its rows; desktop puts it in the left gutter. */
  phone?: boolean;
  /** Reference epoch (ms) for relative timestamps. */
  now?: number;
  exitingIds?: ReadonlySet<string>;
  answeringIds?: ReadonlySet<string>;
  onOpen?: (row: EnvelopeRow) => void;
  onAnswer?: (messageId: string, choice: string) => void;
  onDismiss?: (messageId: string) => void;
  onUndo?: () => void;
  className?: string;
}

export function AsksList({
  groups,
  bot = null,
  botNameFor,
  lastDismissed = null,
  phone = false,
  now,
  exitingIds,
  answeringIds,
  onOpen,
  onAnswer,
  onDismiss,
  onUndo,
  className,
}: AsksListProps) {
  const { t, i18n } = useTranslation();
  const isZh = (i18n.resolvedLanguage ?? i18n.language ?? '').toLowerCase().startsWith('zh');
  const visibleGroups = groups.filter((group) => group.rows.length > 0);

  return (
    <div className={clsx('flex min-h-0 flex-col', className)} data-asks-list="">
      <header className={clsx('flex shrink-0 items-center gap-2.5 pb-3 pt-4', phone ? 'px-5' : 'px-5.5')}>
        {bot && <BotFace avatar={bot.avatar} name={bot.name} size={24} />}
        <h2 className="min-w-0 truncate text-base font-bold tracking-tight text-foreground">
          {bot ? t('live.asks.of', { name: bot.name }) : t('live.asks.title')}
        </h2>
      </header>

      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto overscroll-contain">
        {visibleGroups.length === 0 ? (
          <p className={clsx('pb-6 text-scope-lead text-muted', phone ? 'px-5' : 'px-5.5')}>
            {t('live.clear')}
          </p>
        ) : (
          visibleGroups.map(({ tier, rows }) => (
            <section
              key={tier}
              data-tier={tier}
              className={clsx('flex border-t border-border', phone && 'flex-col')}
            >
              <h3
                className={clsx(
                  'flex shrink-0 items-center gap-1.75 whitespace-nowrap text-scope-sentence leading-5',
                  isPressingTier(tier) ? 'font-semibold text-foreground' : 'font-medium text-muted',
                  phone ? 'px-5 pt-3.5' : clsx(isZh ? 'w-23' : 'w-30', 'self-start pl-5.5 pr-3 pt-4'),
                )}
              >
                {isPressingTier(tier) && <WhenMark when={tier} decorative />}
                {t(TIER_LABEL_KEY[tier])}
              </h3>
              <div className="flex min-w-0 flex-1 flex-col divide-y divide-border/70">
                {rows.map((row) => (
                  <AsksRow
                    key={row.message_id}
                    row={row}
                    tier={tier}
                    who={formatAskAuthor(row, {
                      scopedBotHandle: bot?.handle ?? null,
                      botNameFor,
                    })}
                    phone={phone}
                    now={now}
                    exiting={exitingIds?.has(row.message_id) ?? false}
                    answering={answeringIds?.has(row.message_id) ?? false}
                    onOpen={onOpen}
                    onAnswer={onAnswer}
                    onDismiss={onDismiss}
                  />
                ))}
              </div>
            </section>
          ))
        )}
      </div>

      {lastDismissed && (
        <div
          role="status"
          aria-live="polite"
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
            onClick={onUndo}
            className="ml-auto -mr-1 shrink-0 rounded-md px-1 py-0.5 font-semibold text-foreground transition-colors hover:bg-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {t('live.asks.undo')}
          </button>
        </div>
      )}
    </div>
  );
}
