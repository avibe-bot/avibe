// One letter of 「垃圾箱」 or of 「陌生人的来信」, read-only (`spec-contacts.md`: quiet-letter 1-5, 8;
// `kit/abilities.tsx` QuietLetter adapted to M2c blocked-friend letters).
// The letter itself is drawn by `LetterPaper`.
// Guards against late answers after leaving the letter (`AbortController` + monotonic `reqSeqRef`),
// preserves loaded content on a failed retry, and re-reads the letter after `changed` or no answer
// on 「交给」 to report truthfully whether it is still waiting or already gone.
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Ban, ChevronLeft, Forward, MailCheck, UserPlus } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { LETTERS_POST_DEADLINE_MS } from '@/components/workbench/letters/lettersWire';
import type { QuietBoxKind, QuietLetter } from '@/components/workbench/letters/quietMailApi';
import type { FriendsActionResult } from '@/components/workbench/letters/useFriends';
import type { QuietActionResult, QuietLetterResult } from '@/components/workbench/letters/useQuietMail';
import { withApiDeadline } from '@/lib/apiFetch';
import { cn } from '@/lib/utils';

import { formatRelativeTimestamp } from './contactsModel';
import { CARD_BUTTON, PartnerCardBodySkeleton } from './contactsPrimitives';
import {
  daysUntilExpiry,
  formatFriendsRefusal,
  formatShortLocalDate,
  isJudgedJunk,
  NO_SENDER,
  outsideFactsKey,
  resolvePartnerDisplayName,
  sanitizeStrangerName,
} from './friendsModel';
import { LetterPaper } from './LetterPaper';
import { TalkButton } from './TalkButton';

export interface QuietLetterViewProps {
  box?: QuietBoxKind;
  letterId: string;
  /** Optional already-loaded letter (used by design frames; bypasses live fetch when provided). */
  initialLetter?: QuietLetter | null;
  now: number;
  /** Whether the local partner roster has loaded (used to pre-disable removed recipients). */
  botsListed: boolean;
  isPartnerActive: (handle: string) => boolean;
  resolveBotName: (handle: string) => string;
  onLoadLetter?: (id: string, signal?: AbortSignal) => Promise<QuietLetterResult>;
  onHandOver?: (id: string, nextOlderId?: string | null) => Promise<QuietActionResult<void>>;
  /** 「不是垃圾」 for everything this sender wrote, for what was judged junk. */
  onHandOverAll?: (letterId: string) => Promise<QuietActionResult<void>>;
  /** A stranger's letter: the two things the owner can do about its writer. */
  onAddFriend?: (address: string) => void;
  onAddPerson?: (address: string) => Promise<FriendsActionResult<unknown>>;
  onBlockStranger?: (letterId: string) => Promise<FriendsActionResult<void>>;
  onOpenSender?: (address: string) => void;
  /** Whom he may talk with about this letter, or nothing: then no button. */
  onTalk?: (bot: string, letterId: string) => (() => void) | undefined;
  /** All that the same address wrote, as a list. `null` when that is the list he came from. */
  onOpenSame?: (() => void) | null;
  /** Where Back leads, when that is not the box the letter lies in. */
  backLabel?: string;
  onOpenQuietBox?: () => void;
  onBack?: () => void;
}

type LetterFetchState = {
  id: string;
  letter: QuietLetter | null;
  status: 'loading' | 'ready' | 'gone' | 'failed';
};

export function QuietLetterView({
  box = 'quiet',
  letterId,
  initialLetter,
  now,
  botsListed,
  isPartnerActive,
  resolveBotName,
  onLoadLetter,
  onHandOver,
  onHandOverAll,
  onAddFriend,
  onAddPerson,
  onBlockStranger,
  onOpenSender,
  onTalk,
  onOpenSame,
  backLabel,
  onOpenQuietBox,
  onBack,
}: QuietLetterViewProps) {
  const { t, i18n } = useTranslation();
  const [state, setState] = useState<LetterFetchState>(() =>
    initialLetter
      ? { id: letterId, letter: initialLetter, status: 'ready' }
      : { id: letterId, letter: null, status: 'loading' },
  );
  const [reloadNonce, setReloadNonce] = useState(0);
  // One reading at a time: whoever looks again and again must not cut off the one under way.
  const reading = useRef(false);
  const readAgain = useCallback(() => {
    if (reading.current) return;
    reading.current = true;
    setReloadNonce((n) => n + 1);
  }, []);
  const [blocking, setBlocking] = useState(false);
  const blockingRef = useRef(false);
  const [handingOverId, setHandingOverId] = useState<string | null>(null);
  const [handedOverId, setHandedOverId] = useState<string | null>(null);
  const [letterGoneId, setLetterGoneId] = useState<string | null>(null);
  const [noPartnerId, setNoPartnerId] = useState<string | null>(null);
  const [actionErrorState, setActionErrorState] = useState<{ id: string; message: string } | null>(null);

  const reqSeqRef = useRef(0);
  const recheckAbortRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(true);
  const onLoadRef = useRef(onLoadLetter);
  useEffect(() => {
    onLoadRef.current = onLoadLetter;
  }, [onLoadLetter]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      reqSeqRef.current += 1;
      recheckAbortRef.current?.abort();
      recheckAbortRef.current = null;
    };
  }, []);

  useEffect(() => {
    if (initialLetter !== undefined) return;
    const loader = onLoadRef.current;
    if (!loader) return;

    const seq = ++reqSeqRef.current;
    const controller = new AbortController();
    reading.current = true;
    queueMicrotask(() => {
      if (!mountedRef.current || seq !== reqSeqRef.current) return;
      // Preserve an already-loaded letter for this same id during a retry ("a failed retry forgets nothing").
      setState((prev) =>
        prev.id === letterId && prev.letter !== null
          ? prev
          : { id: letterId, letter: null, status: 'loading' },
      );
      void loader(letterId, controller.signal)
        .then((res) => {
          if (!mountedRef.current || seq !== reqSeqRef.current || controller.signal.aborted) return;
          if (res.ok) {
            setState({ id: letterId, letter: res.data, status: 'ready' });
            return;
          }
          if (res.refusal.error === 'changed') {
            setState({ id: letterId, letter: null, status: 'gone' });
            return;
          }
          setState((prev) =>
            prev.id === letterId && prev.letter !== null
              ? prev
              : { id: letterId, letter: null, status: 'failed' },
          );
        })
        .catch(() => {
          if (!mountedRef.current || seq !== reqSeqRef.current || controller.signal.aborted) return;
          setState((prev) =>
            prev.id === letterId && prev.letter !== null
              ? prev
              : { id: letterId, letter: null, status: 'failed' },
          );
        })
        .finally(() => {
          if (seq === reqSeqRef.current) reading.current = false;
        });
    });

    return () => {
      reqSeqRef.current += 1;
      controller.abort();
      recheckAbortRef.current?.abort();
      recheckAbortRef.current = null;
    };
  }, [initialLetter, letterId, reloadNonce]);

  const activeState: LetterFetchState =
    initialLetter !== undefined
      ? { id: letterId, letter: initialLetter, status: initialLetter ? 'ready' : 'gone' }
      : state.id === letterId
        ? state
        : { id: letterId, letter: null, status: 'loading' };

  const backButton = onBack ? (
    <button
      type="button"
      onClick={onBack}
      className="-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground"
    >
      <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
      <span>{backLabel ?? t(box === 'quiet' ? 'contacts.mailFriends.quiet.letter.backToQuiet' : 'contacts.mailFriends.strangers.title')}</span>
    </button>
  ) : null;

  if (activeState.status === 'loading') {
    return (
      <div className="flex w-full flex-col gap-4">
        {backButton}
        <PartnerCardBodySkeleton label={t('common.loading')} />
      </div>
    );
  }

  if (activeState.status === 'gone' || !activeState.letter) {
    return (
      <div className="flex w-full flex-col gap-4">
        {backButton}
        <div className="flex flex-col gap-3 rounded-xl border border-dashed border-border-strong px-4 py-5 text-sm leading-relaxed text-muted">
          <span>
            {activeState.status === 'gone'
              ? t('contacts.mailFriends.quiet.letter.notFound')
              : t('contacts.mailFriends.quiet.letter.loadFailed')}
          </span>
          {activeState.status === 'failed' && onLoadLetter ? (
            <Button
              type="button"
              variant="secondary"
              size="xs"
              className="self-start"
              onClick={() => setReloadNonce((n) => n + 1)}
            >
              {t('contacts.mailFriends.quiet.retry')}
            </Button>
          ) : null}
        </div>
      </div>
    );
  }

  const letter = activeState.letter;
  const partnerLabel = letter.to.bot
    ? resolvePartnerDisplayName(letter.to.bot, letter.to.name, resolveBotName)
    : t('contacts.mailFriends.quiet.nobody', { address: letter.to.name });
  const rel = formatRelativeTimestamp(letter.at, t, now);
  const partnerRemoved = (botsListed && !isPartnerActive(letter.to.bot)) || noPartnerId === letter.id;
  const isHandingOver = handingOverId === letter.id;
  const isHandedOver = handedOverId === letter.id;
  const isLetterGone = letterGoneId === letter.id;
  const actionError = actionErrorState?.id === letter.id ? actionErrorState.message : null;

  const { outside } = letter;
  const mayBlock = outside?.blockable !== false;
  const domain = letter.address.split('@').pop() ?? '';
  const senderName = (letter.name && sanitizeStrangerName(letter.name).trim()) || letter.address;
  const factsLine = outside
    ? t(letter.reason === 'virus' && !letter.to.bot ? 'contacts.mailFriends.quiet.letter.factsVirusNoName' : outsideFactsKey(letter), { partner: partnerLabel, domain, name: letter.to.bot ? senderName : letter.to.name.split('@')[0] })
    : letter.reason === 'avibe' || letter.reason === 'new_key'
    ? t(`contacts.mailFriends.strangers.facts.${letter.reason}`, { partner: partnerLabel, avibe: letter.address.split('@')[1] ?? '' })
    : letter.reason === 'no_name'
    ? t('contacts.mailFriends.quiet.letter.factsNoName', { name: letter.to.name.split('@')[0] })
    : !letter.friend
    ? t('contacts.mailFriends.quiet.letter.factsBlockedStranger')
    : letter.verified
    ? letter.first
      ? t('contacts.mailFriends.quiet.letter.factsBlockedFirstVerified')
      : t('contacts.mailFriends.quiet.letter.factsBlockedVerified')
    : letter.first
      ? t('contacts.mailFriends.quiet.letter.factsBlockedFirstUnverified')
      : t('contacts.mailFriends.quiet.letter.factsBlockedUnverified');

  const daysLeft = daysUntilExpiry(letter.gone_at, letter.gone_on, now);
  const goneDate = formatShortLocalDate(letter.gone_at ?? letter.gone_on, i18n.language, now) ?? letter.gone_on;
  const autoDeleteLine =
    daysLeft !== null
      ? t('contacts.mailFriends.quiet.letter.autoDeleteDays', { count: daysLeft })
      : t('contacts.mailFriends.quiet.letter.autoDeleteDate', { date: goneDate });

  const recheckAfterUncertainHandOver = async (targetId: string) => {
    const loader = onLoadRef.current;
    if (!loader) {
      setActionErrorState({
        id: targetId,
        message: t('contacts.mailFriends.quiet.letter.handOverUncertain', { partner: partnerLabel }),
      });
      return;
    }
    const checkSeq = reqSeqRef.current;
    recheckAbortRef.current?.abort();
    const controller = new AbortController();
    recheckAbortRef.current = controller;
    try {
      const checkRes = await withApiDeadline(
        LETTERS_POST_DEADLINE_MS,
        controller.signal,
        (signal) => loader(targetId, signal),
      );
      if (!mountedRef.current || checkSeq !== reqSeqRef.current) return;
      if (checkRes.ok) {
        setState({ id: targetId, letter: checkRes.data, status: 'ready' });
        setActionErrorState({
          id: targetId,
          message: t('contacts.mailFriends.quiet.letter.notHandedOverYet', { partner: partnerLabel }),
        });
        return;
      }
      if (checkRes.refusal.error === 'changed') {
        setLetterGoneId(targetId);
        setActionErrorState({
          id: targetId,
          message: t('contacts.mailFriends.quiet.letter.goneFromQuiet'),
        });
        return;
      }
    } catch {
      if (!mountedRef.current || checkSeq !== reqSeqRef.current) return;
    } finally {
      if (recheckAbortRef.current === controller) {
        recheckAbortRef.current = null;
      }
    }
    setActionErrorState({
      id: targetId,
      message: t('contacts.mailFriends.quiet.letter.handOverUncertain', { partner: partnerLabel }),
    });
  };

  const handleHandOver = async () => {
    if (!onHandOver || isHandingOver || isHandedOver || partnerRemoved || isLetterGone) return;
    const targetId = letter.id;
    const nextOlderId = letter.older;
    setActionErrorState(null);
    setHandingOverId(targetId);
    try {
      const res = await onHandOver(targetId, nextOlderId);
      if (!mountedRef.current) return;
      if (res.ok) {
        setHandedOverId(targetId);
        return;
      }
      if (res.refusal.error === 'no_partner') {
        setNoPartnerId(targetId);
        return;
      }
      if (res.refusal.error === 'changed' || res.timedOut) {
        await recheckAfterUncertainHandOver(targetId);
        return;
      }
      setActionErrorState({
        id: targetId,
        message: t('contacts.mailFriends.quiet.letter.handOverFailed', { partner: partnerLabel }),
      });
    } finally {
      if (mountedRef.current) {
        setHandingOverId((cur) => (cur === targetId ? null : cur));
      }
    }
  };

  const handOverAll = async () => {
    if (!onHandOverAll || blockingRef.current) return;
    blockingRef.current = true;
    const targetId = letter.id;
    setActionErrorState(null);
    setBlocking(true);
    try {
      const res = await onHandOverAll(targetId);
      if (!mountedRef.current) return;
      if (res.ok) {
        onOpenQuietBox?.();
        return;
      }
      setActionErrorState({ id: targetId, message: t('contacts.mailFriends.quiet.letter.handOverFailed', { partner: partnerLabel }) });
    } finally {
      blockingRef.current = false;
      if (mountedRef.current) setBlocking(false);
    }
  };

  const decide = async (context: 'block' | 'add', act?: () => Promise<FriendsActionResult<unknown> | FriendsActionResult<void>>) => {
    // Two taps before the next render would leave this letter twice.
    if (!act || blockingRef.current) return;
    blockingRef.current = true;
    const targetId = letter.id;
    setActionErrorState(null);
    setBlocking(true);
    try {
      const res = await act();
      if (!mountedRef.current) return;
      if (res.ok) {
        onOpenQuietBox?.();
        return;
      }
      setActionErrorState({ id: targetId, message: formatFriendsRefusal(res.refusal, t, { context, timedOut: res.timedOut }) });
    } finally {
      blockingRef.current = false;
      if (mountedRef.current) setBlocking(false);
    }
  };

  // What can be done about this letter stands in one place, under its head. The act he comes for is a plain
  // button; the rare one (拉黑) is a quiet one at the row's end.
  const talk = letter.to.bot ? onTalk?.(letter.to.bot, letter.id) : undefined;
  const talkButton = talk ? <TalkButton partner={partnerLabel} onTalk={talk} /> : null;
  const fate = <p className="px-1 text-xs leading-relaxed text-muted">{autoDeleteLine}</p>;
  let actions: ReactNode = null;
  let foot: ReactNode = fate;
  if (box === 'strangers' && (outside?.known || letter.address === NO_SENDER)) {
    // Somebody he knows, somebody posing as him, or nobody: neither to be added nor to be blocked from here.
    actions = talkButton;
    foot = (
      <div className="flex flex-col gap-1 px-1 text-xs leading-relaxed text-muted">
        {outside?.known ? <p>{t('contacts.mailFriends.strangers.askElsewhere')}</p> : null}
        <p>{autoDeleteLine}</p>
      </div>
    );
  } else if (box === 'strangers') {
    actions = (
      <div className="flex flex-col gap-2">
        {talkButton}
        <div className="flex flex-wrap items-center gap-2">
          {outside ? (
            <Button
              type="button"
              variant="secondary"
              size="sm"
              className={CARD_BUTTON}
              disabled={!onAddPerson || blocking}
              onClick={() => void decide('add', onAddPerson && (() => onAddPerson(letter.address)))}
            >
              <UserPlus aria-hidden="true" />
              {t('contacts.mailFriends.strangers.addOutside')}
            </Button>
          ) : (
            <Button type="button" variant="secondary" size="sm" className={CARD_BUTTON} disabled={!onAddFriend} onClick={() => onAddFriend?.(letter.address)}>
              <UserPlus aria-hidden="true" />
              {t('contacts.mailFriends.strangers.add')}
            </Button>
          )}
          {mayBlock ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className={cn('ml-auto text-muted', CARD_BUTTON)}
              disabled={!onBlockStranger || blocking}
              onClick={() => void decide('block', onBlockStranger && (() => onBlockStranger(letter.id)))}
            >
              <Ban aria-hidden="true" />
              {t('contacts.mailFriends.strangers.block')}
            </Button>
          ) : null}
        </div>
        {actionError ? (
          <p role="alert" className="px-1 text-xs leading-relaxed text-destructive-ink">{actionError}</p>
        ) : null}
      </div>
    );
    // One opens a letter to read it: what the acts do is said at the foot, with what happens if he does nothing.
    foot = (
      <div className="flex flex-col gap-1 px-1 text-xs leading-relaxed text-muted">
        {outside && !onAddPerson ? null : (
          <p>{t(outside ? 'contacts.mailFriends.strangers.addOutsideHint' : 'contacts.mailFriends.strangers.addHint', { partner: partnerLabel })}</p>
        )}
        {mayBlock ? <p>{t('contacts.mailFriends.strangers.blockHint')}</p> : null}
        <p>{autoDeleteLine}</p>
      </div>
    );
  } else if (isHandedOver) {
    foot = null;
    actions = (
      <div
        role="status"
        className="flex flex-col gap-2.5 rounded-xl border border-mint/40 bg-surface px-4 py-3.5 text-sm leading-relaxed text-foreground shadow-elevation-0"
      >
        <p>{t('contacts.mailFriends.quiet.letter.handedOver', { partner: partnerLabel })}</p>
        {onOpenQuietBox ? (
          <Button type="button" variant="secondary" size="xs" className="self-start" onClick={onOpenQuietBox}>
            {t('contacts.mailFriends.quiet.letter.backToQuiet')}
          </Button>
        ) : null}
      </div>
    );
  } else if (onHandOver && letter.to.bot) {
    foot = isLetterGone ? null : fate;
    actions = (
      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center gap-2">
        <Button
          type="button"
          variant="secondary"
          size="sm"
          className={CARD_BUTTON}
          disabled={isHandingOver || partnerRemoved || isLetterGone || blocking}
          onClick={() => void handleHandOver()}
        >
          <Forward aria-hidden="true" />
          {isHandingOver
            ? t('contacts.mailFriends.quiet.letter.handingOver')
            : t(
                isJudgedJunk(letter.reason)
                  ? 'contacts.mailFriends.quiet.letter.notJunkHandOver'
                  : 'contacts.mailFriends.quiet.letter.handOver',
                { partner: partnerLabel },
              )}
        </Button>
        {onHandOverAll && isJudgedJunk(letter.reason) ? (
          // The same for everything this sender wrote, the quiet one beside it. Others of his letters may be for a partner who is still here.
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className={cn('ml-auto text-muted', CARD_BUTTON)}
            disabled={isHandingOver || isLetterGone || blocking}
            onClick={() => void handOverAll()}
          >
            <MailCheck aria-hidden="true" />
            {t('contacts.mail.notJunkAll')}
          </Button>
        ) : null}
        </div>
        {partnerRemoved ? (
          <p role="status" className="px-1 text-xs leading-relaxed text-muted">
            {t('contacts.mailFriends.quiet.letter.noPartner', { partner: partnerLabel })}
          </p>
        ) : null}
        {actionError ? (
          <p role="alert" className="px-1 text-xs leading-relaxed text-destructive-ink">
            {actionError}
          </p>
        ) : null}
      </div>
    );
  }

  return (
    <div className="flex w-full flex-col gap-4">
      {backButton}

      <LetterPaper
        address={letter.address}
        name={senderName}
        onOpenAddress={onOpenSender ? () => onOpenSender(letter.address) : undefined}
        time={rel}
        to={partnerLabel}
        facts={factsLine}
        warning={letter.reason === 'new_key' || letter.reason === 'outside_posing'}
        subject={letter.subject}
        text={letter.text}
        attachments={outside}
        veiled={box === 'quiet'}
        letterId={letter.id}
        onChanged={readAgain}
        more={onOpenSame === null ? 0 : letter.more}
        onOpenMore={onOpenSame ?? onOpenQuietBox}
        actions={actions}
      />

      {foot}
    </div>
  );
}
