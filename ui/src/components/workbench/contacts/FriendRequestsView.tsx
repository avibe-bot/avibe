// 好友申请 (Friend requests): incoming requests from other Avibes (agree or block at far right
// with confirmation) and proposals from this Avibe's own partners (`spec-mailbox.md`: request-in 1-9).
// Stranger-authored text is stripped of bidi/zero-width marks and isolated in its own `<bdi>` or
// framed plain-text block—never Markdown, never clickable links, and never cutting the verified `@avibe`.
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Ban, Check, ChevronLeft, UserCheck, X } from 'lucide-react';

import { Button } from '@/components/ui/button';
import type {
  FriendsRefusal,
  LetterFriend,
  LetterFriendProposal,
  LetterIncomingRequest,
} from '@/components/workbench/letters/friendsApi';
import type { FriendsActionResult } from '@/components/workbench/letters/useFriends';

import { formatRelativeTimestamp } from './contactsModel';
import {
  blockQuestion,
  extractAvibeFromAddress,
  formatFriendsRefusal,
  monogramInitial,
  resolvePartnerDisplayName,
  sanitizeDisplayText,
  sanitizeStrangerName,
} from './friendsModel';
import { CARD_BUTTON } from './contactsPrimitives';
import { OwnAccountWarning } from './OwnAccountWarning';
import { cn } from '@/lib/utils';

/** An Avibe that appeared in his account and waits for his one answer (`own_asks` of the friends read). */
export interface OwnAsk {
  id: string;
  avibe: string;
  at: string;
  /** Another Avibe of his on which he said 「不是我的」 of this one. */
  said_by: string | null;
  /** It was his before, and is back with another key. */
  new_key: boolean;
  /** A friend he had added himself: until he answers it stays that friend, so the card does not call it a stranger. */
  friend?: boolean;
}

export interface FriendRequestsViewProps {
  /** Avibes in his account that wait for 「是我的 / 不是我的」. They stand first and count with the requests. */
  ownAsks?: readonly OwnAsk[];
  onAnswerOwn?: (id: string, answer: 'mine' | 'not_mine') => Promise<FriendsActionResult<unknown>>;
  /** Friends of whose Avibe he just said 「不是我的」 here: each stays a friend, and the page says so in the
   *  place of its question, with what an Avibe in his account that is not his may mean. */
  keptAsFriends?: readonly { id: string; avibe: string; accountHref?: string | null }[];
  requests: readonly LetterIncomingRequest[];
  /** Everybody in Contacts: see `blockQuestion`. */
  friends?: readonly LetterFriend[];
  proposals: readonly LetterFriendProposal[];
  cannotCheck: boolean;
  /** Letters come in from Avibes that are no friends too. Then an agreement decides what wakes a partner, not what comes in.
   *  Null while that is not known: then nothing is said about it. */
  strangersWrite?: boolean | null;
  /** True once at least one full friends read succeeded; when false and `error` is set, never say "none". */
  loaded?: boolean;
  loading?: boolean;
  error?: string | null;
  now: number;
  resolveBotName: (handle: string) => string;
  isPending: (id: string) => boolean;
  onAgreeRequest: (id: string) => Promise<FriendsActionResult<unknown>>;
  onBlockRequest: (id: string) => Promise<FriendsActionResult<unknown>>;
  onAnswerProposal: (input: {
    id: string;
    answer: 'agree' | 'decline';
    confirmed?: boolean;
  }) => Promise<FriendsActionResult<unknown>>;
  onBack?: () => void;
  /** The one a notice has led to: it is brought into view, once, and what else waits stays where it is. */
  focusId?: string | null;
}

const CARDS = '[data-own-ask-id], [data-friend-request-id], [data-friend-proposal-id]';

export function FriendRequestsView({
  ownAsks = [],
  onAnswerOwn,
  keptAsFriends = [],
  requests,
  friends = [],
  proposals,
  cannotCheck,
  strangersWrite = false,
  loaded = true,
  loading = false,
  error = null,
  now,
  resolveBotName,
  isPending,
  onAgreeRequest,
  onBlockRequest,
  onAnswerProposal,
  onBack,
  focusId = null,
}: FriendRequestsViewProps) {
  const { t, i18n } = useTranslation();
  const rootRef = useRef<HTMLDivElement | null>(null);
  const shownRef = useRef<string | null>(null);
  useEffect(() => {
    if (!focusId || shownRef.current === focusId) return;
    const card = [...(rootRef.current?.querySelectorAll<HTMLElement>(CARDS) ?? [])].find((item) =>
      [item.dataset.ownAskId, item.dataset.friendRequestId, item.dataset.friendProposalId].includes(focusId),
    );
    if (!card) return; // Not read yet, or answered meanwhile: then the page says what still waits.
    shownRef.current = focusId;
    card.tabIndex = -1;
    card.scrollIntoView?.({ block: 'center' });
    card.focus({ preventScroll: true });
  });
  const [itemError, setItemError] = useState<Record<string, string | null>>({});
  const [confirmProposal, setConfirmProposal] = useState<Record<string, string | null>>({});
  const [confirmBlockId, setConfirmBlockId] = useState<string | null>(null);
  // Tracks which acted-on request/proposal returned `changed`: if the follow-up re-read removed
  // it we say it is gone; if re-read failed and it still stands on screen, we say it changed.
  const [staleChangedId, setStaleChangedId] = useState<string | null>(null);

  const staleStillPresent =
    staleChangedId !== null
    && (requests.some((r) => r.id === staleChangedId) || proposals.some((p) => p.id === staleChangedId));
  const staleNotice =
    staleChangedId === null
      ? null
      : staleStillPresent
        ? t('contacts.mailFriends.refusal.changed')
        : t('contacts.mailFriends.requests.staleChanged');

  const total = requests.length + proposals.length + ownAsks.length;
  const unreadFailure = !loaded && Boolean(error);
  const subtitle = unreadFailure
    ? null
    : total === 0
      ? t('contacts.mailFriends.requests.empty')
      : ownAsks.length > 0
        // With a question about an Avibe of his own among them, one sentence counts all that waits.
        ? t('contacts.own.ask.waiting', { count: total })
      : requests.length > 0 && proposals.length > 0
        ? t('contacts.mailFriends.requests.subtitleBoth', {
            total,
            incoming: requests.length,
            proposals: proposals.length,
          })
        : requests.length > 0
          ? strangersWrite === null
            ? null
            : t(strangersWrite ? 'contacts.mailFriends.requests.subtitleIncomingWakes' : 'contacts.mailFriends.requests.subtitleIncomingOnly', {
              count: requests.length,
            })
          : t('contacts.mailFriends.requests.subtitleProposalsOnly', { count: proposals.length });

  const handleAgreeRequest = async (id: string) => {
    setStaleChangedId(null);
    setItemError((prev) => (prev[id] ? { ...prev, [id]: null } : prev));
    if (confirmBlockId === id) setConfirmBlockId(null);
    const res = await onAgreeRequest(id);
    if (!res.ok) {
      if (res.refusal.error === 'changed') {
        setStaleChangedId(id);
        return;
      }
      setItemError((prev) => ({
        ...prev,
        [id]: formatFriendsRefusal(res.refusal, t, { context: 'agree', timedOut: res.timedOut }),
      }));
    }
  };

  const handleAnswerOwn = async (id: string, answer: 'mine' | 'not_mine') => {
    if (!onAnswerOwn) return;
    setItemError((prev) => (prev[id] ? { ...prev, [id]: null } : prev));
    const res = await onAnswerOwn(id, answer);
    if (!res.ok) {
      setItemError((prev) => ({
        ...prev,
        [id]: formatFriendsRefusal(res.refusal, t, { context: answer === 'mine' ? 'agree' : 'decline', timedOut: res.timedOut }),
      }));
    }
  };

  const handleBlockRequest = async (id: string) => {
    setStaleChangedId(null);
    setItemError((prev) => (prev[id] ? { ...prev, [id]: null } : prev));
    const res = await onBlockRequest(id);
    if (res.ok) {
      setConfirmBlockId((cur) => (cur === id ? null : cur));
      return;
    }
    if (res.refusal.error === 'changed') {
      setConfirmBlockId((cur) => (cur === id ? null : cur));
      setStaleChangedId(id);
      return;
    }
    setItemError((prev) => ({
      ...prev,
      [id]: formatFriendsRefusal(res.refusal, t, { context: 'block', timedOut: res.timedOut }),
    }));
  };

  const handleProposalAction = async (
    id: string,
    answer: 'agree' | 'decline',
    confirmed = false,
  ) => {
    setStaleChangedId(null);
    setItemError((prev) => (prev[id] ? { ...prev, [id]: null } : prev));
    const res = await onAnswerProposal({ id, answer, ...(confirmed ? { confirmed: true } : {}) });
    if (res.ok) {
      setConfirmProposal((prev) => (prev[id] ? { ...prev, [id]: null } : prev));
      return;
    }
    const refusal: FriendsRefusal = res.refusal;
    if (refusal.error === 'confirm' && answer === 'agree') {
      setConfirmProposal((prev) => ({ ...prev, [id]: formatFriendsRefusal(refusal, t, { context: 'agree' }) }));
      return;
    }
    if (refusal.error === 'changed') {
      setConfirmProposal((prev) => (prev[id] ? { ...prev, [id]: null } : prev));
      setStaleChangedId(id);
      return;
    }
    setItemError((prev) => ({
      ...prev,
      [id]: formatFriendsRefusal(refusal, t, {
        context: answer === 'decline' ? 'decline' : 'agree',
        timedOut: res.timedOut,
      }),
    }));
  };

  return (
    <div ref={rootRef} className="flex w-full flex-col gap-4">
      {onBack ? (
        <button
          type="button"
          onClick={onBack}
          className="-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground"
        >
          <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
          <span>{t('contacts.title')}</span>
        </button>
      ) : null}

      <div className="flex flex-col gap-1">
        <h2 className="text-xl font-bold leading-tight text-foreground md:text-base md:font-semibold">
          {t('contacts.mailFriends.requests.title')}
        </h2>
        {!loading && subtitle ? (
          <p className="text-xs leading-relaxed text-muted">{subtitle}</p>
        ) : null}
      </div>

      {staleNotice ? (
        <p role="alert" className="rounded-lg border border-edge bg-field px-3 py-2 text-xs leading-relaxed text-muted">
          {staleNotice}
        </p>
      ) : null}

      {unreadFailure && error ? (
        <div
          role="status"
          className="rounded-xl border border-dashed border-border-strong px-4 py-5 text-sm leading-relaxed text-muted"
        >
          {error}
        </div>
      ) : null}

      {keptAsFriends.map((kept) => (
        <div
          key={kept.id}
          data-kept-as-friend={kept.id}
          className="flex flex-col items-start gap-3 rounded-xl border border-gold/40 bg-surface px-3.5 py-3.5 text-sm leading-relaxed text-foreground shadow-elevation-0"
        >
          <div className="flex items-center gap-3">
            <span aria-hidden="true" className="grid size-10 shrink-0 place-items-center rounded-full bg-field text-base font-semibold text-muted">
              {monogramInitial(kept.avibe)}
            </span>
            <span className="flex min-w-0 flex-1 flex-col gap-0.5">
              <span className="min-w-0 break-all font-mono text-sm font-semibold text-foreground">{kept.avibe}</span>
              <span role="status" className="text-sm text-foreground">{t('contacts.own.kept')}</span>
            </span>
          </div>
          <OwnAccountWarning accountHref={kept.accountHref} />
        </div>
      ))}

      {/* An Avibe in his account that nothing let in by itself: the shape of a request, two answers and no third. */}
      {ownAsks.map((ask) => {
        const busy = isPending(ask.id);
        const rel = formatRelativeTimestamp(ask.at, t, now);
        const appeared = t(ask.friend ? 'contacts.own.ask.friendAppeared' : 'contacts.own.ask.appeared');
        const rowError = itemError[ask.id];
        // A card that warns does not push "mine": under a gold line both answers are plain.
        const warned = Boolean(ask.said_by) || ask.new_key;
        return (
          <div
            key={ask.id}
            data-own-ask-id={ask.id}
            className="flex flex-col gap-3 rounded-xl border border-edge bg-surface px-3.5 py-3.5 shadow-elevation-0"
          >
            <div className="flex items-center gap-3">
              <span
                aria-hidden="true"
                className="grid size-10 shrink-0 place-items-center rounded-full bg-field text-base font-semibold text-muted"
              >
                {monogramInitial(ask.avibe)}
              </span>
              <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                <span className="min-w-0 break-all font-mono text-sm font-semibold text-foreground">{ask.avibe}</span>
                <span className="text-xs text-muted">
                  {rel ? t('contacts.mailFriends.requests.metaJoin', { first: appeared, second: rel }) : appeared}
                </span>
              </span>
            </div>
            {ask.said_by ? (
              <p className="text-xs leading-relaxed text-gold-ink">{t('contacts.own.ask.saidElsewhere', { avibe: ask.said_by })}</p>
            ) : null}
            {ask.new_key ? (
              <p className="text-xs leading-relaxed text-gold-ink">{t('contacts.own.ask.newKey')}</p>
            ) : null}
            <p className="text-sm leading-relaxed text-foreground">
              {t(ask.friend ? 'contacts.own.ask.friendQuestion' : 'contacts.own.ask.question')}
            </p>
            {onAnswerOwn ? (
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  type="button"
                  variant={warned ? 'secondary' : 'brand'}
                  size="sm"
                  className={CARD_BUTTON}
                  disabled={busy}
                  onClick={() => void handleAnswerOwn(ask.id, 'mine')}
                >
                  <Check aria-hidden="true" />
                  {t('contacts.own.mine')}
                </Button>
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  className={CARD_BUTTON}
                  disabled={busy}
                  onClick={() => void handleAnswerOwn(ask.id, 'not_mine')}
                >
                  <X aria-hidden="true" />
                  {t('contacts.own.notMine')}
                </Button>
              </div>
            ) : null}
            {rowError ? (
              <p role="alert" className="text-xs leading-relaxed text-destructive-ink">
                {rowError}
              </p>
            ) : null}
            <p className="text-xs leading-relaxed text-muted">
              {t(ask.friend ? 'contacts.own.ask.friendUntil' : 'contacts.own.ask.until')}
            </p>
          </div>
        );
      })}

      {requests.map((request) => {
        const busy = isPending(request.id);
        const rel = formatRelativeTimestamp(request.at, t, now);
        const wantsLabel = request.wants
          ? resolvePartnerDisplayName(request.wants, request.wants_name, resolveBotName)
          : null;
        const cleanClaimedName = request.name ? sanitizeStrangerName(request.name).trim() : '';
        const cleanNote = sanitizeDisplayText(request.note).trim();
        const trustedMetaParts = [
          wantsLabel ? t('contacts.mailFriends.requests.wantsPartner', { partner: wantsLabel }) : null,
          rel,
        ].filter((part): part is string => Boolean(part));
        const trustedMetaLine = trustedMetaParts.reduce<string>(
          (acc, part) => (acc ? t('contacts.mailFriends.requests.metaJoin', { first: acc, second: part }) : part),
          '',
        );
        const hasKeyChanged = Boolean(request.key_changed_on);
        const rowError = itemError[request.id];
        const askingBlock = confirmBlockId === request.id;

        return (
          <div
            key={request.id}
            data-friend-request-id={request.id}
            className="flex flex-col gap-3 rounded-xl border border-edge bg-surface px-3.5 py-3.5 shadow-elevation-0"
          >
            <div className="flex items-center gap-3">
              <span
                aria-hidden="true"
                className="grid size-10 shrink-0 place-items-center rounded-full bg-field text-base font-semibold text-muted"
              >
                {monogramInitial(request.address)}
              </span>
              <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                <span
                  data-request-address=""
                  className="min-w-0 break-all font-mono text-sm font-semibold text-foreground"
                >
                  {request.address}
                </span>
                {cleanClaimedName || trustedMetaLine ? (
                  <span className="flex min-w-0 flex-wrap items-baseline gap-x-1.5 gap-y-0.5 text-xs text-muted">
                    {cleanClaimedName ? (
                      <bdi
                        data-stranger-name=""
                        className="inline-block max-w-[11rem] truncate align-bottom text-muted"
                      >
                        {t('contacts.mailFriends.requests.claimedName', { name: cleanClaimedName })}
                      </bdi>
                    ) : null}
                    {trustedMetaLine ? (
                      <span className="min-w-0 break-words">{trustedMetaLine}</span>
                    ) : null}
                  </span>
                ) : null}
              </span>
            </div>

            {request.same_owner_claim ? (
              <p className="text-xs leading-relaxed text-muted">
                {t('contacts.mailFriends.requests.sameOwnerClaim')}
              </p>
            ) : null}

            {request.warning ? (
              <p className="rounded-lg border border-gold/40 bg-field px-3 py-2 text-xs leading-relaxed text-gold-ink">
                {t(
                  request.warning.former
                    ? 'contacts.mailFriends.requests.warningFormerAvibe'
                    : 'contacts.mailFriends.requests.warningOtherAvibe',
                  { avibe: extractAvibeFromAddress(request.warning.friend) },
                )}
              </p>
            ) : null}

            {hasKeyChanged ? (
              <p className="text-xs leading-relaxed text-gold-ink">
                {t('contacts.mailFriends.requests.keyChangedOn')}
              </p>
            ) : null}

            {cleanNote ? (
              <div
                data-stranger-note=""
                className="rounded-lg border border-edge bg-field px-3 py-2.5 text-sm leading-relaxed text-foreground whitespace-pre-wrap break-words"
              >
                <bdi>{cleanNote}</bdi>
              </div>
            ) : null}

            {askingBlock ? (
              <div className="flex flex-col gap-2.5 rounded-lg border border-pink/40 bg-field px-3 py-2.5">
                <p className="text-xs leading-relaxed text-foreground">
                  {blockQuestion(t, i18n.language, request, friends)}
                </p>
                <div className="flex items-center gap-2">
                  <Button
                    type="button"
                    variant="destructive"
                    size="xs"
                    disabled={busy}
                    onClick={() => void handleBlockRequest(request.id)}
                  >
                    {t('contacts.mailFriends.requests.blockConfirmAction')}
                  </Button>
                  <Button
                    type="button"
                    variant="secondary"
                    size="xs"
                    disabled={busy}
                    onClick={() => setConfirmBlockId(null)}
                  >
                    {t('common.cancel')}
                  </Button>
                </div>
              </div>
            ) : (
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  type="button"
                  variant="brand"
                  size="sm"
                  className={CARD_BUTTON}
                  disabled={busy || cannotCheck}
                  onClick={() => void handleAgreeRequest(request.id)}
                >
                  <UserCheck aria-hidden="true" />
                  {t('contacts.mailFriends.requests.agree')}
                </Button>
                {cannotCheck ? (
                  <span className="text-xs text-muted">{t('contacts.mailFriends.requests.cannotCheck')}</span>
                ) : null}
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className={cn(CARD_BUTTON, 'ml-auto text-destructive-ink')}
                  disabled={busy}
                  onClick={() => setConfirmBlockId(request.id)}
                >
                  <Ban aria-hidden="true" className="size-4" />
                  {t('contacts.mailFriends.requests.block')}
                </Button>
              </div>
            )}

            {rowError ? (
              <p role="alert" className="text-xs leading-relaxed text-destructive-ink">
                {rowError}
              </p>
            ) : null}
          </div>
        );
      })}

      {requests.length > 0 ? (
        <p className="px-1 text-xs leading-relaxed text-muted">
          {t('contacts.mailFriends.requests.ignoreHint')}
        </p>
      ) : null}

      {proposals.map((proposal) => {
        const busy = isPending(proposal.id);
        const partnerName = resolvePartnerDisplayName(proposal.bot, proposal.bot_name, resolveBotName);
        const askingConfirm = confirmProposal[proposal.id];
        const rowError = itemError[proposal.id];

        return (
          <div
            key={proposal.id}
            data-friend-proposal-id={proposal.id}
            className="flex flex-col gap-3 rounded-xl border border-edge bg-surface px-3.5 py-3.5 shadow-elevation-0"
          >
            <span className="text-sm font-semibold leading-relaxed text-foreground">
              {t('contacts.mailFriends.requests.proposalTitle', {
                partner: partnerName,
                address: proposal.address,
              })}
            </span>

            {proposal.reason.trim() ? (
              <p className="rounded-lg border border-edge bg-field px-3 py-2.5 text-sm leading-relaxed text-foreground whitespace-pre-wrap break-words">
                {proposal.reason}
              </p>
            ) : null}

            {askingConfirm ? (
              <div className="flex flex-col gap-2.5 rounded-lg border border-gold/40 bg-field px-3 py-2.5">
                <p className="whitespace-pre-line text-xs leading-relaxed text-gold-ink">
                  {askingConfirm}
                </p>
                <div className="flex items-center gap-2">
                  <Button
                    type="button"
                    variant="brand"
                    size="xs"
                    disabled={busy}
                    onClick={() => void handleProposalAction(proposal.id, 'agree', true)}
                  >
                    {t('contacts.mailFriends.add.confirmSubmit')}
                  </Button>
                  <Button
                    type="button"
                    variant="secondary"
                    size="xs"
                    disabled={busy}
                    onClick={() => setConfirmProposal((prev) => ({ ...prev, [proposal.id]: null }))}
                  >
                    {t('common.cancel')}
                  </Button>
                </div>
              </div>
            ) : (
              <div className="flex items-center gap-2">
                <Button
                  type="button"
                  variant="brand"
                  size="sm"
                  className={CARD_BUTTON}
                  disabled={busy}
                  onClick={() => void handleProposalAction(proposal.id, 'agree')}
                >
                  <UserCheck aria-hidden="true" />
                  {t('contacts.mailFriends.requests.agree')}
                </Button>
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  className={CARD_BUTTON}
                  disabled={busy}
                  onClick={() => void handleProposalAction(proposal.id, 'decline')}
                >
                  <X aria-hidden="true" />
                  {t('contacts.mailFriends.requests.decline')}
                </Button>
              </div>
            )}

            {rowError ? (
              <p role="alert" className="text-xs leading-relaxed text-destructive-ink">
                {rowError}
              </p>
            ) : null}
          </div>
        );
      })}

      {!unreadFailure && error ? (
        <p role="status" className="px-1 text-xs leading-relaxed text-muted">
          {error}
        </p>
      ) : null}
    </div>
  );
}
