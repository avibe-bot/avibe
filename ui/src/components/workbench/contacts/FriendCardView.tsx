// Outside friend card (`spec-contacts.md`: friend 1-7, 9-10 without labels/block;
// `partner-elsewhere` without offline/block/remove; `friends-words.md` for `state: "stopped"`).
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { Ban, Check, ChevronLeft, Copy, Ellipsis, Mail, Pencil, UserMinus, UserPlus, X } from 'lucide-react';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { Button } from '@/components/ui/button';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { PageSectionTitle } from '@/components/workbench/PageSectionTitle';
import type {
  FriendsEditOutcome,
  LetterFriend,
} from '@/components/workbench/letters/friendsApi';
import type { FriendsActionResult } from '@/components/workbench/letters/useFriends';
import { useCopyAddressFeedback } from '@/components/workbench/letters/usePartnerMailbox';
import type { Bot } from '@/lib/bots';
import { cn } from '@/lib/utils';

import { ContactAvatar } from './ContactAvatar';
import { CardLabels } from './ContactLabels';
import { formatRelativeTimestamp } from './contactsModel';
import { CARD_BUTTON, CARD_MENU_ITEM, ContactsGroup, ContactsRow, PartnerCardBodySkeleton } from './contactsPrimitives';
import { EditFriendDialog } from './EditFriendDialog';
import { OwnAccountWarning } from './OwnAccountWarning';
import {
  blockQuestion,
  cleanFriendName,
  formatFriendsRefusal,
  formatShortLocalDate,
  resolveActorPartnerName,
  resolvePartnerDisplayName,
} from './friendsModel';

// Product ruling (12-25 04:29 & 07:27): on his own second Avibe, offer 「移出通讯录」
// only when its key changed and traffic is stopped (one condition, easy to widen).
function canRemoveOwnAvibeFriend(friend: LetterFriend): boolean {
  return friend.state === 'stopped';
}

export interface FriendCardViewProps {
  /** His labels for this one, under the name; `onEditLabels` opens their sheet. */
  labels?: readonly string[];
  onEditLabels?: () => void;
  friend: LetterFriend | null;
  pending?: boolean;
  /** True while the first friends read is still in flight. */
  loading?: boolean;
  /** True when the friends list has never loaded and failed to read (never claim "not found"). */
  unreadError?: boolean;
  now: number;
  resolveBotName: (handle: string) => string;
  botForHandle?: (handle: string) => Bot | undefined;
  /** Opens the letters between this friend and that partner. */
  onOpenLetters?: (bot: string) => void;
  /** Opens 「邮件」 narrowed to this friend: every letter with it, whichever partner. */
  onOpenAllLetters?: () => void;
  onEditFriend?: (input: {
    id: string;
    name?: string;
    remark?: string;
  }) => Promise<FriendsActionResult<FriendsEditOutcome>>;
  onRemoveFriend?: (id: string) => Promise<FriendsActionResult<void>>;
  /** Where its key changed: opens the window for adding with this address. The question about the key is asked there. */
  onAddAgain?: (address: string) => void;
  onBlockFriend?: (id: string) => Promise<FriendsActionResult<void>>;
  /** A partner on another Avibe of his own, from 「我的实例」: it has no 「移出通讯录」 and no 「拉黑」. Its one way out is about the whole Avibe: 「不是我的」.
   *  Where that Avibe's key changed (`state: "stopped"`), the card asks again: 「是我的」 goes by `onMine`. */
  own?: {
    avibe: string;
    /** He had added it himself: 「不是我的」 makes it that friend again, and nothing leaves. */
    friend?: boolean;
    onNotMine?: () => Promise<FriendsActionResult<void>>;
    onMine?: () => Promise<FriendsActionResult<void>>;
  } | null;
  /** He was asked whether this friend's Avibe is his and said 「不是我的」: it stays the friend it was, the card
   *  says so, and says what an Avibe in his account that is not his may mean. */
  keptAsFriend?: { accountHref?: string | null } | null;
  /** Everybody in Contacts: a block takes one address or a whole Avibe, by who else of it stands there. */
  friends?: readonly LetterFriend[];
  onBack?: () => void;
  backLabel?: string;
}

export function FriendCardView({
  labels = [],
  onEditLabels,
  friend,
  pending = false,
  loading = false,
  unreadError = false,
  now,
  resolveBotName,
  botForHandle,
  onOpenLetters,
  onOpenAllLetters,
  onEditFriend,
  onRemoveFriend,
  onAddAgain,
  onBlockFriend,
  own = null,
  keptAsFriend = null,
  friends = [],
  onBack,
  backLabel,
}: FriendCardViewProps) {
  const { t, i18n } = useTranslation();
  // To another manager it is the owner's other Avibe, not his own.
  const isOwner = useInstanceAuthorization().capabilities.is_instance_owner;
  const copyFeedback = useCopyAddressFeedback();
  const addressRef = useRef<HTMLSpanElement | null>(null);
  const blockBtnRef = useRef<HTMLButtonElement | null>(null);
  const cancelBlockBtnRef = useRef<HTMLButtonElement | null>(null);
  const focusHandedOnRef = useRef(false);
  const mountedRef = useRef(true);
  const [actionErrorState, setActionErrorState] = useState<{ id: string; message: string } | null>(null);
  const [editOpenForId, setEditOpenForId] = useState<string | null>(null);
  const [removingId, setRemovingId] = useState<string | null>(null);
  const [blockingId, setBlockingId] = useState<string | null>(null);
  const [confirmBlockForId, setConfirmBlockForId] = useState<string | null>(null);
  const [menuOpenForId, setMenuOpenForId] = useState<string | null>(null);
  const [disowningId, setDisowningId] = useState<string | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const askingBlockForCurrent = Boolean(friend && confirmBlockForId === friend.id);
  useEffect(() => {
    if (!askingBlockForCurrent) return;
    cancelBlockBtnRef.current?.focus();
  }, [askingBlockForCurrent]);

  if (!friend) {
    return (
      <div className="flex w-full flex-col gap-5">
        {onBack ? <BackButton onBack={onBack} label={backLabel} /> : null}
        {loading ? (
          <PartnerCardBodySkeleton label={t('common.loading')} />
        ) : (
          <div className="rounded-xl border border-dashed border-border-strong px-4 py-5 text-sm leading-relaxed text-muted">
            {unreadError
              ? t('contacts.mailFriends.card.loadFailed')
              : t('contacts.mailFriends.card.notFound')}
          </div>
        )}
      </div>
    );
  }

  const cleanName = cleanFriendName(friend);
  const displayName = cleanName || friend.address;
  // Never let a name stand alone in the block confirmation without the verified address beside it.
  const blockConfirmTarget = cleanName ? `${cleanName} (${friend.address})` : friend.address;
  // An ordinary address is a person, whatever its domain.
  const blockPrompt = friend.outside
    ? t('contacts.mailFriends.card.blockConfirmPrompt', { target: blockConfirmTarget })
    : blockQuestion(t, i18n.language, { address: friend.address, avibe: friend.avibe, target: blockConfirmTarget }, friends);
  const monoTitle = !cleanName;
  const isOwnOtherAvibe = friend.same_owner === true;
  const { outside } = friend;

  // 「我的另一台」 ONLY when `same_owner === true`; `null` never guesses ownership.
  const kindLine = own
    ? t(isOwner ? 'contacts.own.card.kind' : 'contacts.own.card.kindManager', { avibe: own.avibe })
    : outside
    ? t('contacts.mailFriends.card.kindOutside')
    : friend.same_owner === true
      ? t(isOwner ? 'contacts.mailFriends.card.kindOwn' : 'contacts.mailFriends.card.kindOwnManager')
      : friend.same_owner === false
        ? t('contacts.mailFriends.card.kindOther', { avibe: friend.avibe })
        : t('contacts.mailFriends.card.kindUnknown', { avibe: friend.avibe });

  const dealings = (friend.with ?? [])
    .filter((d) => d.letters > 0)
    .slice()
    .sort((a, b) => {
      const aMs = a.last ? Date.parse(a.last) : Number.NEGATIVE_INFINITY;
      const bMs = b.last ? Date.parse(b.last) : Number.NEGATIVE_INFINITY;
      const aNorm = Number.isNaN(aMs) ? Number.NEGATIVE_INFINITY : aMs;
      const bNorm = Number.isNaN(bMs) ? Number.NEGATIVE_INFINITY : bMs;
      if (aNorm === bNorm) return 0;
      return bNorm > aNorm ? 1 : -1;
    });

  const keySinceDate = formatShortLocalDate(friend.key_since, i18n.language, now);
  const showKeyRow = !outside && (friend.state === 'stopped' || Boolean(keySinceDate));

  const sinceDate = formatShortLocalDate(friend.since, i18n.language, now);
  let sinceLine: string;
  if (friend.added_by.kind === 'bot' && friend.added_by.bot) {
    const botLabel = resolveActorPartnerName(friend.added_by, resolveBotName);
    sinceLine = sinceDate
      ? t('contacts.mailFriends.card.addedByBot', { date: sinceDate, bot: botLabel })
      : t('contacts.mailFriends.card.addedByBotNoDate', { bot: botLabel });
  } else if (friend.added_by.kind === 'them') {
    sinceLine = sinceDate
      ? t('contacts.mailFriends.card.addedByThem', { date: sinceDate })
      : t('contacts.mailFriends.card.addedByThemNoDate');
  } else {
    sinceLine = sinceDate
      ? t('contacts.mailFriends.card.addedByOwner', { date: sinceDate })
      : t('contacts.mailFriends.card.addedByOwnerNoDate');
  }

  const canRemoveFriend = !own && (!isOwnOtherAvibe || canRemoveOwnAvibeFriend(friend));
  const canBlockFriend = !own && !isOwnOtherAvibe && Boolean(onBlockFriend);
  // Where the key changed, 「移出通讯录」 is the other answer to the notice: there it stands with it, at hand, and
  // not behind ⋯. Everywhere else it is a rare act.
  const removeAtNotice = Boolean(onRemoveFriend) && canRemoveFriend && friend.state === 'stopped';
  const removeInMenu = Boolean(onRemoveFriend) && canRemoveFriend && !removeAtNotice;
  const isCopied = copyFeedback.copiedKey === friend.id;
  const actionError = actionErrorState?.id === friend.id ? actionErrorState.message : null;
  const editOpen = editOpenForId === friend.id;
  const isRemoving = removingId === friend.id;
  const isBlocking = blockingId === friend.id;
  const isDisowning = disowningId === friend.id;
  const askingBlock = confirmBlockForId === friend.id;
  const busy = pending || isRemoving || isBlocking || isDisowning;

  const handleNotMine = async (answer: 'mine' | 'not_mine' = 'not_mine') => {
    const act = answer === 'mine' ? own?.onMine : own?.onNotMine;
    if (!act || busy) return;
    const targetId = friend.id;
    setActionErrorState(null);
    setDisowningId(targetId);
    try {
      const res = await act();
      if (!mountedRef.current) return;
      if (!res.ok) {
        setActionErrorState({
          id: targetId,
          message: formatFriendsRefusal(res.refusal, t, { context: 'remove', timedOut: res.timedOut }),
        });
      }
    } finally {
      if (mountedRef.current) setDisowningId((cur) => (cur === targetId ? null : cur));
    }
  };

  const handleRemove = async () => {
    if (!onRemoveFriend || busy) return;
    const targetId = friend.id;
    setActionErrorState(null);
    setConfirmBlockForId(null);
    setRemovingId(targetId);
    try {
      const res = await onRemoveFriend(targetId);
      if (!mountedRef.current) return;
      if (!res.ok) {
        setActionErrorState({
          id: targetId,
          message: formatFriendsRefusal(res.refusal, t, {
            context: 'remove',
            timedOut: res.timedOut,
          }),
        });
      }
    } finally {
      if (mountedRef.current) setRemovingId((cur) => (cur === targetId ? null : cur));
    }
  };

  const handleBlock = async () => {
    if (!onBlockFriend || busy) return;
    const targetId = friend.id;
    setActionErrorState(null);
    setBlockingId(targetId);
    try {
      const res = await onBlockFriend(targetId);
      if (!mountedRef.current) return;
      if (res.ok) {
        setConfirmBlockForId((cur) => (cur === targetId ? null : cur));
        return;
      }
      setActionErrorState({
        id: targetId,
        message: formatFriendsRefusal(res.refusal, t, {
          context: 'block',
          timedOut: res.timedOut,
        }),
      });
    } finally {
      if (mountedRef.current) setBlockingId((cur) => (cur === targetId ? null : cur));
    }
  };

  return (
    <div className="flex w-full flex-col gap-5">
      {onBack ? <BackButton onBack={onBack} label={backLabel} /> : null}

      <div className="flex items-center gap-3.5 md:gap-3">
        <ContactAvatar name={displayName} address={friend.address} avatar={friend.avatar} size={56} className={cn('md:!size-10', friend.avatar ? 'md:!text-[19px]' : 'md:!text-[17px]')} />
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <h2
            className={cn(
              'truncate font-bold leading-tight text-foreground md:font-semibold',
              monoTitle ? 'font-mono text-lg md:text-sm' : 'text-xl md:text-base',
            )}
          >
            {displayName}
          </h2>
          <span className="truncate text-sm text-muted md:text-xs">{kindLine}</span>
          <CardLabels labels={labels} onEdit={onEditLabels} />
        </div>
        {removeInMenu || canBlockFriend ? (
          // The rare acts: behind ⋯ at the right end of the head, the menu a chat's head has. Under the head
          // stands only what one does often.
          <Popover
            open={menuOpenForId === friend.id}
            onOpenChange={(next) => setMenuOpenForId(next ? friend.id : null)}
          >
            <PopoverTrigger asChild>
              <Button
                ref={blockBtnRef}
                type="button"
                variant="ghost"
                size="icon"
                data-friend-menu=""
                aria-label={t('contacts.mailFriends.card.moreActions')}
                className="size-8 shrink-0 text-muted"
                disabled={busy}
              >
                <Ellipsis aria-hidden="true" className="size-4" />
              </Button>
            </PopoverTrigger>
            <PopoverContent
              align="end"
              className="w-[200px] p-1"
              onCloseAutoFocus={(event) => {
                // 拉黑 hands the focus to the question under the head: leave it there.
                if (!focusHandedOnRef.current) return;
                focusHandedOnRef.current = false;
                event.preventDefault();
              }}
            >
              <div role="group" aria-label={t('contacts.mailFriends.card.moreActions')} className="flex flex-col">
                {removeInMenu ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className={cn(CARD_MENU_ITEM, 'text-foreground hover:bg-wash')}
                    onClick={() => {
                      setMenuOpenForId(null);
                      void handleRemove();
                    }}
                  >
                    <UserMinus aria-hidden="true" className="size-3.5 shrink-0 text-muted" />
                    {t('contacts.mailFriends.card.remove')}
                  </Button>
                ) : null}
                {canBlockFriend ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className={cn(CARD_MENU_ITEM, 'text-pink-ink hover:bg-pink/[0.08] hover:text-pink-ink')}
                    onClick={() => {
                      focusHandedOnRef.current = true;
                      setMenuOpenForId(null);
                      setActionErrorState(null);
                      setConfirmBlockForId(friend.id);
                    }}
                  >
                    <Ban aria-hidden="true" className="size-3.5 shrink-0" />
                    {t('contacts.mailFriends.card.block')}
                  </Button>
                ) : null}
              </div>
            </PopoverContent>
          </Popover>
        ) : null}
      </div>

      {/* What can be done here stands in one place, under the head, as on a partner's card and on a letter. */}
      {askingBlock ? (
        <div
          role="region"
          aria-label={blockPrompt}
          onKeyDown={(event) => {
            if (event.key === 'Escape') {
              event.stopPropagation();
              setConfirmBlockForId(null);
              requestAnimationFrame(() => blockBtnRef.current?.focus());
            }
          }}
          className="flex flex-col gap-2.5 rounded-xl border border-pink/40 bg-field px-3.5 py-3"
        >
          <p className="text-xs leading-relaxed text-foreground">
            {blockPrompt}
          </p>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              variant="destructive"
              size="xs"
              disabled={busy}
              onClick={() => void handleBlock()}
            >
              {isBlocking ? t('contacts.mailFriends.card.blocking') : t('contacts.mailFriends.card.block')}
            </Button>
            <Button
              ref={cancelBlockBtnRef}
              type="button"
              variant="secondary"
              size="xs"
              disabled={busy}
              onClick={() => {
                setConfirmBlockForId(null);
                requestAnimationFrame(() => blockBtnRef.current?.focus());
              }}
            >
              {t('common.cancel')}
            </Button>
          </div>
        </div>
      ) : onOpenAllLetters || onEditFriend || (isRemoving && removeInMenu) ? (
        <div className="flex flex-wrap items-center gap-2">
          {onOpenAllLetters ? (
            <Button type="button" variant="secondary" size="sm" className={CARD_BUTTON} onClick={onOpenAllLetters}>
              <Mail aria-hidden="true" />
              {t('contacts.mail.title')}
            </Button>
          ) : null}
          {onEditFriend ? (
            <Button
              type="button"
              variant="secondary"
              size="sm"
              className={CARD_BUTTON}
              disabled={busy}
              onClick={() => setEditOpenForId(friend.id)}
            >
              <Pencil aria-hidden="true" />
              {t('contacts.mailFriends.card.edit')}
            </Button>
          ) : null}
          {/* The menu has closed behind the tap: what it started says so here, at the row's end. */}
          {isRemoving && removeInMenu ? (
            <span role="status" className="px-1 text-xs text-muted">
              {t('contacts.mailFriends.card.removing')}
            </span>
          ) : null}
        </div>
      ) : null}

      {actionError && (!own || friend.state === 'stopped') ? (
        <p role="alert" className="px-1 text-xs leading-relaxed text-destructive-ink">
          {actionError}
        </p>
      ) : null}

      {keptAsFriend ? (
        <div
          data-kept-as-friend=""
          className="flex flex-col items-start gap-3 rounded-xl border border-gold/40 bg-surface px-4 py-3.5 text-sm leading-relaxed text-foreground shadow-elevation-0"
        >
          <p role="status">{t('contacts.own.kept')}</p>
          <OwnAccountWarning accountHref={keptAsFriend.accountHref} isOwner={isOwner} />
        </div>
      ) : null}

      {friend.remark ? (
        <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-foreground">
          {friend.remark}
        </p>
      ) : null}

      {friend.state === 'stopped' ? (
        <div className="flex flex-col items-start gap-3 rounded-xl border border-gold/40 bg-surface px-4 py-3.5 shadow-elevation-0">
          <p role="alert" className="text-sm leading-relaxed text-gold-ink">
            {t(
              own
                ? (isOwner ? 'contacts.own.card.keyChanged' : 'contacts.own.card.keyChangedManager')
                : 'contacts.mailFriends.card.stoppedNotice',
            )}
          </p>
          {own ? (
            isOwner && own.onNotMine ? (
              // The same question as when it first appeared, and under a warning both answers are plain.
              <div className="flex flex-wrap items-center gap-2">
                {own.onMine ? (
                  <Button type="button" variant="secondary" size="sm" className={CARD_BUTTON} disabled={busy} onClick={() => void handleNotMine('mine')}>
                    <Check aria-hidden="true" />
                    {t('contacts.own.mine')}
                  </Button>
                ) : null}
                <Button type="button" variant="secondary" size="sm" className={CARD_BUTTON} disabled={busy} onClick={() => void handleNotMine()}>
                  <X aria-hidden="true" />
                  {t('contacts.own.notMine')}
                </Button>
              </div>
            ) : (
              <p className="text-sm leading-relaxed text-foreground">{t('contacts.own.ask.ownerOnly')}</p>
            )
          ) : null}
          {!own && (onAddAgain || removeAtNotice) ? (
            <div className="flex flex-wrap items-center gap-2">
              {onAddAgain ? (
                <Button type="button" variant="secondary" size="sm" className={CARD_BUTTON} disabled={busy} onClick={() => onAddAgain(friend.address)}>
                  <UserPlus aria-hidden="true" />
                  {t('contacts.mailFriends.card.addAgain')}
                </Button>
              ) : null}
              {removeAtNotice ? (
                <Button type="button" variant="secondary" size="sm" className={CARD_BUTTON} disabled={busy} onClick={() => void handleRemove()}>
                  <UserMinus aria-hidden="true" />
                  {isRemoving ? t('contacts.mailFriends.card.removing') : t('contacts.mailFriends.card.remove')}
                </Button>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}

      <section className="flex flex-col gap-1.5">
        <PageSectionTitle title={t('contacts.mailFriends.card.dealingsTitle')} />
        {dealings.length > 0 ? (
          <ContactsGroup>
            {dealings.map((dealing) => {
              const localBot = botForHandle?.(dealing.bot);
              const partnerLabel = resolvePartnerDisplayName(dealing.bot, dealing.name, resolveBotName);
              const rel = formatRelativeTimestamp(dealing.last, t, now);
              const line = rel
                ? t('contacts.mailFriends.card.dealingLettersWithTime', {
                    count: dealing.letters,
                    time: rel,
                  })
                : t('contacts.mailFriends.card.dealingLetters', {
                    count: dealing.letters,
                  });
              const lateLine =
                dealing.late && dealing.late > 0
                  ? t('contacts.mailFriends.card.dealingNotArrived', {
                      count: dealing.late,
                    })
                  : null;
              return (
                <ContactsRow
                  key={dealing.bot}
                  dataHandle={`dealing:${dealing.bot}`}
                  lead={<BotAvatar avatar={localBot?.avatar ?? null} name={partnerLabel} size={40} inList />}
                  title={partnerLabel}
                  line={line}
                  subline={lateLine}
                  onSelect={onOpenLetters ? () => onOpenLetters(dealing.bot) : undefined}
                  hideChevron={!onOpenLetters}
                />
              );
            })}
          </ContactsGroup>
        ) : (
          <div className="rounded-xl border border-dashed border-border-strong px-4 py-4 text-sm leading-relaxed text-muted">
            {t('contacts.mailFriends.card.noDealings')}
          </div>
        )}
      </section>

      <ContactsGroup>
        <div className="flex items-center gap-3 px-3.5 py-2.5">
          <span className="w-20 shrink-0 text-xs text-muted">
            {t('contacts.mailFriends.card.addressLabel')}
          </span>
          <span
            ref={addressRef}
            className="min-w-0 flex-1 break-all font-mono text-sm leading-relaxed text-foreground"
          >
            {friend.address}
          </span>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className={cn('size-8 shrink-0 text-muted hover:text-foreground', isCopied && 'text-mint-ink')}
            aria-label={
              isCopied
                ? t('letters.mailbox.card.copiedAddressAria', { address: friend.address })
                : t('letters.mailbox.card.copyAddressAria', { address: friend.address })
            }
            onClick={() => void copyFeedback.copy(friend.address, friend.id, addressRef.current)}
          >
            {isCopied ? <Check aria-hidden="true" className="size-4" /> : <Copy aria-hidden="true" className="size-4" />}
          </Button>
        </div>

        {showKeyRow ? (
          <div className="flex items-center gap-3 px-3.5 py-2.5">
            <span className="w-20 shrink-0 text-xs text-muted">
              {t('contacts.mailFriends.card.keyLabel')}
            </span>
            <span
              className={cn(
                'min-w-0 flex-1 text-sm leading-relaxed',
                friend.state === 'stopped' ? 'text-gold-ink' : 'text-foreground',
              )}
            >
              {friend.state === 'stopped'
                ? t('contacts.mailFriends.card.keyStoppedShort')
                : t('contacts.mailFriends.card.keySince', { date: keySinceDate! })}
            </span>
          </div>
        ) : null}

        {outside ? (
          <div className="flex items-center gap-3 px-3.5 py-2.5">
            <span className="w-20 shrink-0 text-xs text-muted">{t('contacts.mailFriends.card.proofLabel')}</span>
            <span className="min-w-0 flex-1 text-sm leading-relaxed text-foreground">
              {t(
                outside.proof === 'domain'
                  ? 'contacts.mailFriends.card.proofDomain'
                  : outside.proof === 'no_rule'
                    ? 'contacts.mailFriends.card.proofNoRule'
                    : 'contacts.mailFriends.card.proofNone',
                { domain: friend.avibe },
              )}
            </span>
          </div>
        ) : null}

        <div className="flex items-center gap-3 px-3.5 py-2.5">
          <span className="w-20 shrink-0 text-xs text-muted">
            {t('contacts.own.card.sinceLabel')}
          </span>
          <span className="min-w-0 flex-1 text-sm leading-relaxed text-foreground">
            {own ? sinceDate ?? sinceLine : sinceLine}
          </span>
        </div>
      </ContactsGroup>

      {copyFeedback.selectFallback ? (
        <p role="status" className="px-1 text-xs text-muted">
          {t('letters.mailbox.card.selectToCopy')}
        </p>
      ) : null}

      {isOwnOtherAvibe && !own ? (
        <p className="px-1 text-xs leading-relaxed text-muted">
          {t('contacts.mailFriends.card.ownUnknown')}
        </p>
      ) : null}

      {own && isOwner && own.onNotMine && friend.state !== 'stopped' ? (
        // The one way out of 「我的实例」, at the card's foot with what it does: it is about the whole Avibe,
        // and 「弄错了，是我的」 on the card that follows takes it back. Where the key changed, the notice
        // above already asks, so it stands there once.
        <div className="flex flex-col items-start gap-2">
          <Button
            type="button"
            variant="ghost"
            size="sm"
            data-own-not-mine=""
            className={cn(CARD_BUTTON, 'text-destructive-ink hover:text-destructive-ink')}
            disabled={busy}
            onClick={() => void handleNotMine()}
          >
            <UserMinus aria-hidden="true" />
            {t('contacts.own.card.notMine', { avibe: own.avibe })}
          </Button>
          <p className="px-1 text-xs leading-relaxed text-muted">{t(own.friend ? 'contacts.own.card.notMineFriendHint' : 'contacts.own.card.notMineHint')}</p>
          {actionError ? (
            <p role="alert" className="px-1 text-xs leading-relaxed text-destructive-ink">
              {actionError}
            </p>
          ) : null}
        </div>
      ) : null}

      {onEditFriend ? (
        <EditFriendDialog
          open={editOpen}
          onOpenChange={(next) => setEditOpenForId(next ? friend.id : null)}
          friend={friend}
          saving={pending && !isRemoving && !isBlocking}
          onSave={onEditFriend}
        />
      ) : null}
    </div>
  );
}

function BackButton({ onBack, label }: { onBack: () => void; label?: string }) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      data-card-back=""
      onClick={onBack}
      className="-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground"
    >
      <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
      <span>{label ?? t('contacts.title')}</span>
    </button>
  );
}
