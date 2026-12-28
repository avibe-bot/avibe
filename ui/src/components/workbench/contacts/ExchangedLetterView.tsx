// One letter between a friend and a partner, for the owner, read only: opened by a tap on
// 「3 封信」 on either card, the newest first, then the older ones one by one.
// Same paper as a quiet letter; the partner's own read state never changes.
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronLeft } from 'lucide-react';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { Button } from '@/components/ui/button';
import {
  defaultFriendsClient,
  FriendsApiError,
  type ExchangedLetter,
} from '@/components/workbench/letters/friendsApi';
import type { BotAvatar as BotAvatarSpec } from '@/lib/bots';

import { formatRelativeTimestamp } from './contactsModel';
import { PartnerCardBodySkeleton } from './contactsPrimitives';
import { resolvePartnerDisplayName, sanitizeStrangerName } from './friendsModel';
import { LetterPaper } from './LetterPaper';
import { TalkButton } from './TalkButton';
import { EXCHANGED_STATE_KEYS } from './lettersListModel';

export interface ExchangedLetterViewProps {
  friendId: string;
  bot: string;
  /** Which letter; the newest without it. */
  at?: string | null;
  now: number;
  resolveBotName: (handle: string) => string;
  /** The partner's avatar, for a letter it wrote. Without it, the default face drawn from its name. */
  resolveBotAvatar?: (handle: string) => BotAvatarSpec | null;
  /** Where Back leads, by name (the list 「邮件」, a card). Without it, the plain word. */
  backLabel?: string | null;
  /** Of 「我的实例」 a card has several partners: the address says which. */
  onOpenFriend?: (address: string) => void;
  onOpenPartner?: () => void;
  onOpenOlder?: (id: string) => void;
  /** Whom he may talk with about this letter, or nothing: then no button. */
  onTalk?: (bot: string, letterId: string) => (() => void) | undefined;
  onBack?: () => void;
}

/** Mount one per letter (`key`): a late answer for another letter can never be drawn here. */
export function ExchangedLetterView({
  friendId,
  bot,
  at = null,
  now,
  resolveBotName,
  resolveBotAvatar,
  backLabel = null,
  onOpenFriend,
  onOpenPartner,
  onOpenOlder,
  onTalk,
  onBack,
}: ExchangedLetterViewProps) {
  const { t } = useTranslation();
  const [letter, setLetter] = useState<ExchangedLetter | null>(null);
  const [problem, setProblem] = useState<'gone' | 'failed' | null>(null);
  const [attempt, setAttempt] = useState(0);

  // One reading at a time: whoever looks again and again must not cut off the one under way.
  const reading = useRef(false);
  useEffect(() => {
    const controller = new AbortController();
    reading.current = true;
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
    ).finally(() => {
      if (!controller.signal.aborted) reading.current = false;
    });
    return () => controller.abort();
  }, [friendId, bot, at, attempt]);

  const readAgain = useCallback(() => {
    if (reading.current) return;
    reading.current = true;
    setAttempt((n) => n + 1);
  }, []);
  const backButton = onBack ? (
    <button
      type="button"
      onClick={onBack}
      className="-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground"
    >
      <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
      <span>{backLabel ?? t('common.back')}</span>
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
  const talk = onTalk?.(letter.partner.bot, letter.id);

  return (
    <div className="flex w-full flex-col gap-4">
      {backButton}
      <LetterPaper
        address={letter.address}
        name={letter.mine ? partner : friend}
        face={letter.mine ? <BotAvatar avatar={resolveBotAvatar?.(letter.partner.bot) ?? null} name={partner} size={40} /> : undefined}
        onOpenAddress={letter.mine ? onOpenPartner : letter.stranger ? undefined : onOpenFriend && (() => onOpenFriend(letter.friend.address))}
        time={formatRelativeTimestamp(letter.at, t, now)}
        to={letter.mine ? friend : partner}
        facts={
          letter.state
            ? t(EXCHANGED_STATE_KEYS[letter.state])
            : letter.outside
              ? t(
                  letter.outside.proof === 'domain'
                    ? 'contacts.mailFriends.exchanged.fromOutside'
                    : 'contacts.mailFriends.exchanged.fromOutsideNoRule',
                  { domain: letter.address.split('@').pop() ?? '' },
                )
              : letter.stranger
                ? t('contacts.mailFriends.exchanged.fromStranger', { avibe: letter.address.split('@').pop() ?? '' })
                : t('contacts.mailFriends.exchanged.fromFriend')
        }
        actions={talk ? <TalkButton partner={partner} onTalk={talk} /> : null}
        subject={letter.subject}
        text={letter.text}
        attachments={letter.outside}
        letterId={letter.id}
        onChanged={readAgain}
        more={letter.more}
        moreLabel={t('contacts.mailFriends.exchanged.more', { count: letter.more })}
        onOpenMore={older && onOpenOlder ? () => onOpenOlder(older) : undefined}
      />
    </div>
  );
}
