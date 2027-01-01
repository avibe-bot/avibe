// A partner's proposal to add somebody to Contacts, shown in that partner's own chat.
// Reuses `ProposedContact` (no duplicate proposal logic) inside the `SendLetterCard` frame,
// reads live state from `useFriends` (synced via `mail.friends.updated`), and turns into one
// quiet line once answered.
import { useContext, useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ChevronRight } from 'lucide-react';

import { useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';

import { ProposedContact } from '../contacts/ContactQuestions';
import { resolvePartnerDisplayName, sanitizeDisplayText } from '../contacts/friendsModel';
import { ChatMailFriendsContext } from './chatMailFriendsContext';
import type { LetterFriend, LetterFriendProposal, OwnAvibe } from './friendsApi';
import { AVIBE_MAIL_SUFFIX } from './partnerMailboxApi';
import { useFriends } from './useFriends';

function normalizeAddress(raw: string): string {
  const lower = raw.trim().toLowerCase();
  return lower.endsWith(AVIBE_MAIL_SUFFIX) ? lower.slice(0, -AVIBE_MAIL_SUFFIX.length) : lower;
}

function findContactCardHref(
  address: string,
  friends: readonly LetterFriend[],
  own: readonly OwnAvibe[],
): string | null {
  const target = normalizeAddress(address);
  if (!target) return null;
  const direct = friends.find((entry) => normalizeAddress(entry.address) === target);
  if (direct) return `/contacts?friend=${encodeURIComponent(direct.id)}`;
  for (const avibe of own) {
    for (const partner of avibe.names) {
      if (normalizeAddress(`${partner.name}@${avibe.avibe}`) === target) {
        return `/contacts?friend=${encodeURIComponent(avibe.id)}&name=${encodeURIComponent(partner.name)}`;
      }
    }
  }
  return null;
}

export interface MailProposalSettledLineProps {
  address: string;
  cardHref: string | null;
}

export function MailProposalSettledLine({ address, cardHref }: MailProposalSettledLineProps) {
  const { t } = useTranslation();
  const cleanAddress = sanitizeDisplayText(address).trim();
  if (cardHref) {
    return (
      <Link
        to={cardHref}
        data-mail-proposal-settled="in"
        className="inline-flex max-w-full items-center gap-0.5 self-start px-1 text-sm leading-relaxed text-muted underline-offset-4 transition-colors hover:text-foreground hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <bdi className="break-all">{t('contacts.mailFriends.proposal.inContacts', { address: cleanAddress })}</bdi>
        <ChevronRight aria-hidden="true" className="size-3.5 shrink-0" />
      </Link>
    );
  }
  return (
    <p data-mail-proposal-settled="out" className="px-1 text-sm leading-relaxed text-muted">
      <bdi className="break-all">{t('contacts.mailFriends.proposal.notInContacts', { address: cleanAddress })}</bdi>
    </p>
  );
}

export function MailProposalCardFrame({
  proposal,
  partnerName,
  avatar,
  pending,
  onAnswer,
}: {
  proposal: LetterFriendProposal;
  partnerName: string;
  avatar?: Parameters<typeof ProposedContact>[0]['avatar'];
  pending: boolean;
  onAnswer: Parameters<typeof ProposedContact>[0]['onAnswer'];
}) {
  return (
    <div
      data-mail-proposal={proposal.id}
      className="w-full max-w-xl rounded-xl border border-edge bg-surface shadow-elevation-0"
    >
      <ProposedContact
        proposal={proposal}
        partnerName={partnerName}
        avatar={avatar}
        pending={pending}
        onAnswer={onAnswer}
      />
    </div>
  );
}

function MailProposalLive({
  proposalId,
  address,
  line,
}: {
  proposalId: string;
  address: string;
  line: string;
}) {
  const { botForHandle, displayName } = useBots();
  const sharedFriends = useContext(ChatMailFriendsContext);
  const localFriends = useFriends({ enabled: sharedFriends === null });
  const friends = sharedFriends ?? localFriends;
  const [mountedAtVersion] = useState(() => friends.snapshotVersion);
  const [sawProposal, setSawProposal] = useState(false);
  const requestedRef = useRef(false);

  const listReady = friends.enabled && friends.loaded && friends.available && !friends.loadError;
  const proposal = listReady ? friends.proposals.find((item) => item.id === proposalId) : undefined;
  if (proposal && !sawProposal) setSawProposal(true);
  const cardHref = listReady && !proposal ? findContactCardHref(address, friends.friends, friends.own) : null;
  const answeredAfterMount = friends.snapshotVersion > mountedAtVersion;
  const needsFreshRead = listReady && !proposal && !cardHref && !sawProposal && !answeredAfterMount;

  useEffect(() => {
    if (needsFreshRead && !requestedRef.current) {
      requestedRef.current = true;
      friends.requestFreshAfter(mountedAtVersion);
    }
  }, [friends, mountedAtVersion, needsFreshRead]);

  // Contacts list not yet loaded/readable, or only an older shared snapshot exists
  // that predates this card: keep the message's plain line, no buttons, and never
  // claim "not in your Contacts" until an answer arrives after the card appeared.
  if (!listReady || needsFreshRead) {
    return <p className="px-1 text-sm leading-relaxed text-foreground">{line}</p>;
  }

  if (proposal) {
    const bot = proposal.bot ? botForHandle(proposal.bot) : undefined;
    const partnerName = resolvePartnerDisplayName(
      proposal.bot,
      proposal.bot_name,
      () => (bot ? displayName(bot) : ''),
    );
    return (
      <MailProposalCardFrame
        proposal={proposal}
        partnerName={partnerName}
        avatar={bot?.avatar ?? null}
        pending={friends.isPending(proposal.id)}
        onAnswer={friends.answerProposal}
      />
    );
  }

  return <MailProposalSettledLine address={address} cardHref={cardHref} />;
}

export default function MailProposalInChat({
  proposalId,
  address,
  line,
  readOnly = false,
}: {
  proposalId: string;
  address: string;
  line: string;
  readOnly?: boolean;
}) {
  const { capabilities, letters } = useInstanceAuthorization();
  if (readOnly || !letters || !capabilities.can_manage_instance) {
    return <p className="px-1 text-sm leading-relaxed text-foreground">{line}</p>;
  }
  return <MailProposalLive key={proposalId} proposalId={proposalId} address={address} line={line} />;
}
