import { useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { MessageSquarePlus } from 'lucide-react';
import clsx from 'clsx';

import { BotAvatar } from '@/components/ui/bot-avatar';
import type { Bot } from '@/lib/bots';

/** Who a new topic is with: a partner, or a fresh Agent. */
export type NewTopicWith = { kind: 'partner'; handle: string } | { kind: 'fresh' };

const isSame = (a: NewTopicWith, b: NewTopicWith) =>
  a.kind === 'partner' ? b.kind === 'partner' && a.handle === b.handle : b.kind === 'fresh';

/** The partner the user wrote to last: the one a new topic is with unless he says otherwise. */
export function lastSpokenBot(bots: readonly Bot[]): Bot | null {
  return bots.reduce<Bot | null>(
    (last, bot) => (!last || (bot.last_user_message_at ?? '') > (last.last_user_message_at ?? '') ? bot : last),
    null,
  );
}

/**
 * On top of the new-topic page: with whom. The partners' faces in one row, one of them
 * already chosen; the last place is a fresh Agent. One choice of a group, so the arrow
 * keys move it and a screen reader says which one it is.
 */
export function NewTopicWho({
  bots,
  displayName,
  value,
  onChange,
  disabled = false,
}: {
  bots: readonly Bot[];
  displayName: (bot: Bot) => string;
  value: NewTopicWith;
  onChange: (next: NewTopicWith) => void;
  disabled?: boolean;
}) {
  const { t } = useTranslation();
  const itemsRef = useRef<Array<HTMLButtonElement | null>>([]);
  const choices: Array<{ with: NewTopicWith; name: string; bot: Bot | null }> = [
    ...bots.map((bot) => ({ with: { kind: 'partner' as const, handle: bot.handle }, name: displayName(bot), bot })),
    { with: { kind: 'fresh' as const }, name: t('topics.new.fresh'), bot: null },
  ];

  const step = (from: number, delta: number) => {
    const next = (from + delta + choices.length) % choices.length;
    itemsRef.current[next]?.focus();
    onChange(choices[next].with);
  };

  return (
    <div className="mx-auto flex w-full max-w-[780px] flex-col gap-2 px-4 pt-4 md:px-0">
      <h2 id="new-topic-with" className="text-xs font-semibold text-muted">
        {t('topics.new.withWhom')}
      </h2>
      <div
        role="radiogroup"
        aria-labelledby="new-topic-with"
        data-new-topic-with=""
        className="-mx-4 flex gap-1 overflow-x-auto px-4 pb-1 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
      >
        {choices.map((choice, index) => {
          const selected = isSame(choice.with, value);
          return (
            <button
              key={choice.with.kind === 'partner' ? choice.with.handle : 'fresh:'}
              ref={(node) => {
                itemsRef.current[index] = node;
              }}
              type="button"
              role="radio"
              aria-checked={selected}
              tabIndex={selected ? 0 : -1}
              disabled={disabled}
              data-new-topic-choice={choice.with.kind === 'partner' ? choice.with.handle : 'fresh'}
              onClick={() => onChange(choice.with)}
              onKeyDown={(event) => {
                if (event.key === 'ArrowRight' || event.key === 'ArrowDown') {
                  event.preventDefault();
                  step(index, 1);
                } else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') {
                  event.preventDefault();
                  step(index, -1);
                }
              }}
              className={clsx(
                'flex w-[4.5rem] shrink-0 flex-col items-center gap-1.5 rounded-xl border px-1 py-2 transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-60',
                selected ? 'border-mint/40 bg-mint-soft' : 'border-transparent hover:bg-wash',
              )}
            >
              {choice.bot ? (
                <BotAvatar avatar={choice.bot.avatar} name={choice.name} size={44} inList />
              ) : (
                <span className="grid size-11 place-items-center rounded-full border border-dashed border-border-strong text-muted">
                  <MessageSquarePlus className="size-5" aria-hidden="true" />
                </span>
              )}
              <span
                className={clsx(
                  'w-full truncate text-center text-xs',
                  selected ? 'font-semibold text-foreground' : 'text-muted',
                )}
              >
                {choice.name}
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
}
