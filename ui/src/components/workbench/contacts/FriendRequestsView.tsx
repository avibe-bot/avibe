// 好友申请 (Friend requests): incoming requests from other Avibes (agree or block with confirmation)
// and proposals from this Avibe's own partners (`spec-mailbox.md`: request-in 1-9, including #6 拉黑).
// Stranger-authored text (claimed name, note) is rendered strictly as plain text inside a
// framed block—never Markdown, never clickable links.
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronLeft } from 'lucide-react';

import { Button } from '@/components/ui/button';
import type {
  FriendsRefusal,
  LetterFriendProposal,
  LetterIncomingRequest,
} from '@/components/workbench/letters/friendsApi';
import type { FriendsActionResult } from '@/components/workbench/letters/useFriends';

import { formatRelativeTimestamp } from './contactsModel';
import {
  extractAvibeFromAddress,
  formatFriendsRefusal,
  monogramInitial,
  resolvePartnerDisplayName,
} from './friendsModel';

export interface FriendRequestsViewProps {
  requests: readonly LetterIncomingRequest[];
  proposals: readonly LetterFriendProposal[];
  cannotCheck: boolean;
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
}

export function FriendRequestsView({
  requests,
  proposals,
  cannotCheck,
  loading = false,
  error = null,
  now,
  resolveBotName,
  isPending,
  onAgreeRequest,
  onBlockRequest,
  onAnswerProposal,
  onBack,
}: FriendRequestsViewProps) {
  const { t, i18n } = useTranslation();
  const [itemError, setItemError] = useState<Record<string, string | null>>({});
  const [confirmProposal, setConfirmProposal] = useState<Record<string, boolean>>({});
  const [confirmBlockId, setConfirmBlockId] = useState<string | null>(null);

  const total = requests.length + proposals.length;
  const subtitle =
    total === 0
      ? t('contacts.mailFriends.requests.empty')
      : requests.length > 0 && proposals.length > 0
        ? t('contacts.mailFriends.requests.subtitleBoth', {
            total,
            incoming: requests.length,
            proposals: proposals.length,
          })
        : requests.length > 0
          ? t('contacts.mailFriends.requests.subtitleIncomingOnly', { count: requests.length })
          : t('contacts.mailFriends.requests.subtitleProposalsOnly', { count: proposals.length });

  const handleAgreeRequest = async (id: string) => {
    setItemError((prev) => (prev[id] ? { ...prev, [id]: null } : prev));
    if (confirmBlockId === id) setConfirmBlockId(null);
    const res = await onAgreeRequest(id);
    if (!res.ok) {
      setItemError((prev) => ({
        ...prev,
        [id]: formatFriendsRefusal(res.refusal, t, i18n.language),
      }));
    }
  };

  const handleBlockRequest = async (id: string) => {
    setItemError((prev) => (prev[id] ? { ...prev, [id]: null } : prev));
    const res = await onBlockRequest(id);
    if (res.ok) {
      setConfirmBlockId((cur) => (cur === id ? null : cur));
      return;
    }
    setItemError((prev) => ({
      ...prev,
      [id]: formatFriendsRefusal(res.refusal, t, i18n.language),
    }));
  };

  const handleProposalAction = async (
    id: string,
    answer: 'agree' | 'decline',
    confirmed = false,
  ) => {
    setItemError((prev) => (prev[id] ? { ...prev, [id]: null } : prev));
    const res = await onAnswerProposal({ id, answer, ...(confirmed ? { confirmed: true } : {}) });
    if (res.ok) {
      setConfirmProposal((prev) => (prev[id] ? { ...prev, [id]: false } : prev));
      return;
    }
    const refusal: FriendsRefusal = res.refusal;
    if (refusal.error === 'confirm' && answer === 'agree') {
      setConfirmProposal((prev) => ({ ...prev, [id]: true }));
      return;
    }
    setItemError((prev) => ({
      ...prev,
      [id]: formatFriendsRefusal(refusal, t, i18n.language),
    }));
  };

  return (
    <div className="flex w-full flex-col gap-4">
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
        <h2 className="text-xl font-bold leading-tight text-foreground">
          {t('contacts.mailFriends.requests.title')}
        </h2>
        {!loading ? (
          <p className="text-xs leading-relaxed text-muted">{subtitle}</p>
        ) : null}
      </div>

      {requests.map((request) => {
        const busy = isPending(request.id);
        const rel = formatRelativeTimestamp(request.at, t, now);
        const wantsLabel = request.wants
          ? resolvePartnerDisplayName(request.wants, request.wants_name, resolveBotName)
          : null;
        const metaParts = [
          request.name ? t('contacts.mailFriends.requests.claimedName', { name: request.name }) : null,
          wantsLabel ? t('contacts.mailFriends.requests.wantsPartner', { partner: wantsLabel }) : null,
          rel,
        ].filter((part): part is string => Boolean(part));
        const metaLine = metaParts.reduce<string>(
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
                <span className="min-w-0 truncate font-mono text-sm font-semibold text-foreground">
                  {request.address}
                </span>
                {metaLine ? (
                  <span className="truncate text-xs text-muted">{metaLine}</span>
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
                {t('contacts.mailFriends.requests.warningOtherAvibe', {
                  avibe: extractAvibeFromAddress(request.warning.friend),
                })}
              </p>
            ) : null}

            {hasKeyChanged ? (
              <p className="text-xs leading-relaxed text-gold-ink">
                {t('contacts.mailFriends.requests.keyChangedOn')}
              </p>
            ) : null}

            {request.note.trim() ? (
              <div
                data-stranger-note=""
                className="rounded-lg border border-edge bg-field px-3 py-2.5 text-sm leading-relaxed text-foreground whitespace-pre-wrap break-words"
              >
                {request.note}
              </div>
            ) : null}

            {askingBlock ? (
              <div className="flex flex-col gap-2.5 rounded-lg border border-pink/40 bg-field px-3 py-2.5">
                <p className="text-xs leading-relaxed text-foreground">
                  {t('contacts.mailFriends.requests.blockConfirmPrompt', { address: request.address })}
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
                  disabled={busy || cannotCheck}
                  onClick={() => void handleAgreeRequest(request.id)}
                >
                  {t('contacts.mailFriends.requests.agree')}
                </Button>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="text-destructive-ink"
                  disabled={busy}
                  onClick={() => setConfirmBlockId(request.id)}
                >
                  {t('contacts.mailFriends.requests.block')}
                </Button>
                {cannotCheck ? (
                  <span className="text-xs text-muted">{t('contacts.mailFriends.requests.cannotCheck')}</span>
                ) : null}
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
        const askingConfirm = Boolean(confirmProposal[proposal.id]);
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
                <p className="text-xs leading-relaxed text-gold-ink">
                  {t('contacts.mailFriends.requests.confirmKeyChanged')}
                </p>
                <div className="flex items-center gap-2">
                  <Button
                    type="button"
                    variant="brand"
                    size="xs"
                    disabled={busy}
                    onClick={() => void handleProposalAction(proposal.id, 'agree', true)}
                  >
                    {t('contacts.mailFriends.requests.confirmSend')}
                  </Button>
                  <Button
                    type="button"
                    variant="secondary"
                    size="xs"
                    disabled={busy}
                    onClick={() => setConfirmProposal((prev) => ({ ...prev, [proposal.id]: false }))}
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
                  disabled={busy}
                  onClick={() => void handleProposalAction(proposal.id, 'agree')}
                >
                  {t('contacts.mailFriends.requests.agree')}
                </Button>
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  disabled={busy}
                  onClick={() => void handleProposalAction(proposal.id, 'decline')}
                >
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

      {error ? (
        <p role="status" className="px-1 text-xs leading-relaxed text-muted">
          {error}
        </p>
      ) : null}
    </div>
  );
}
