// One letter between a friend and a partner, for the owner, read only: opened by a tap on
// 「3 封信」 on either card, the newest first, then the older ones one by one.
// Same paper as a quiet letter; the partner's own read state never changes.
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronLeft } from 'lucide-react';

import { Button } from '@/components/ui/button';
import {
  defaultFriendsClient,
  FriendsApiError,
  type ExchangedLetter,
  type ExchangedLetterState,
} from '@/components/workbench/letters/friendsApi';

import { formatRelativeTimestamp } from './contactsModel';
import { PartnerCardBodySkeleton } from './contactsPrimitives';
import { resolvePartnerDisplayName, sanitizeStrangerName } from './friendsModel';
import { LetterPaper } from './LetterPaper';

const STATE_KEYS = {
  waiting: 'contacts.mailFriends.exchanged.waiting',
  uncertain: 'contacts.mailFriends.exchanged.uncertain',
  accepted: 'contacts.mailFriends.exchanged.accepted',
  taken: 'contacts.mailFriends.exchanged.taken',
  noMailbox: 'contacts.mailFriends.exchanged.noMailbox',
  full: 'contacts.mailFriends.exchanged.full',
  refused: 'contacts.mailFriends.exchanged.refused',
  unreadable: 'contacts.mailFriends.exchanged.unreadable',
  keyReplaced: 'contacts.mailFriends.exchanged.keyReplaced',
  keyChanged: 'contacts.mailFriends.exchanged.keyChanged',
  expired: 'contacts.mailFriends.exchanged.expired',
  notSent: 'contacts.mailFriends.exchanged.notSent',
  unknown: 'contacts.mailFriends.exchanged.unknown',
} as const satisfies Record<ExchangedLetterState, string>;

export interface ExchangedLetterViewProps {
  friendId: string;
  bot: string;
  /** Which letter; the newest without it. */
  at?: string | null;
  now: number;
  resolveBotName: (handle: string) => string;
  onOpenFriend?: () => void;
  onOpenPartner?: () => void;
  onOpenOlder?: (id: string) => void;
  onBack?: () => void;
}

/** Mount one per letter (`key`): a late answer for another letter can never be drawn here. */
export function ExchangedLetterView({
  friendId,
  bot,
  at = null,
  now,
  resolveBotName,
  onOpenFriend,
  onOpenPartner,
  onOpenOlder,
  onBack,
}: ExchangedLetterViewProps) {
  const { t } = useTranslation();
  const [letter, setLetter] = useState<ExchangedLetter | null>(null);
  const [problem, setProblem] = useState<'gone' | 'failed' | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    defaultFriendsClient.readLetter({ id: friendId, bot, at }, controller.signal).then(
      (next) => {
        if (controller.signal.aborted) return;
        setLetter(next);
        setProblem(null);
      },
      (err: unknown) => {
        if (controller.signal.aborted) return;
        setProblem(err instanceof FriendsApiError && err.refusal.error === 'changed' ? 'gone' : 'failed');
      },
    );
    return () => controller.abort();
  }, [friendId, bot, at, attempt]);

  const backButton = onBack ? (
    <button
      type="button"
      onClick={onBack}
      className="-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground"
    >
      <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
      <span>{t('common.back')}</span>
    </button>
  ) : null;

  if (!letter) {
    return (
      <div className="flex w-full flex-col gap-4">
        {backButton}
        {problem ? (
          <div role="status" className="flex flex-col gap-3 rounded-xl border border-dashed border-border-strong px-4 py-5 text-sm leading-relaxed text-muted">
            <span>
              {problem === 'gone'
                ? t('contacts.mailFriends.quiet.letter.notFound')
                : t('contacts.mailFriends.quiet.letter.loadFailed')}
            </span>
            {problem === 'failed' ? (
              <Button
                type="button"
                variant="secondary"
                size="xs"
                className="self-start"
                onClick={() => {
                  setProblem(null);
                  setAttempt((n) => n + 1);
                }}
              >
                {t('contacts.mailFriends.quiet.retry')}
              </Button>
            ) : null}
          </div>
        ) : (
          <PartnerCardBodySkeleton label={t('common.loading')} />
        )}
      </div>
    );
  }

  const partner = resolvePartnerDisplayName(letter.partner.bot, letter.partner.name, resolveBotName);
  const friend = (letter.friend.name && sanitizeStrangerName(letter.friend.name).trim()) || letter.friend.address;
  const { older } = letter;

  return (
    <div className="flex w-full flex-col gap-4">
      {backButton}
      <LetterPaper
        address={letter.address}
        onOpenAddress={letter.mine ? onOpenPartner : onOpenFriend}
        time={formatRelativeTimestamp(letter.at, t, now)}
        to={letter.mine ? friend : partner}
        facts={
          letter.state
            ? t(STATE_KEYS[letter.state])
            : letter.outside
              ? t(
                  letter.outside.proof === 'domain'
                    ? 'contacts.mailFriends.exchanged.fromOutside'
                    : 'contacts.mailFriends.exchanged.fromOutsideNoRule',
                  { domain: letter.address.split('@').pop() ?? '' },
                )
              : t('contacts.mailFriends.exchanged.fromFriend')
        }
        subject={letter.subject}
        text={letter.text}
        attachments={letter.outside}
        more={letter.more}
        moreLabel={t('contacts.mailFriends.exchanged.more', { count: letter.more })}
        onOpenMore={older && onOpenOlder ? () => onOpenOlder(older) : undefined}
      />
    </div>
  );
}
