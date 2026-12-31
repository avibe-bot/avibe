// Pure scene fixtures for the Friends slice of 通讯录 (Contacts), public cast only.
// Kept separate from `contacts-friends.design.tsx` so react-refresh stays clean.
import { useTranslation } from 'react-i18next';
import { AddFriendDialog } from '@/components/workbench/contacts/AddFriendDialog';
import { EditFriendDialog } from '@/components/workbench/contacts/EditFriendDialog';
import { useFriends } from '@/components/workbench/letters/useFriends';
import { Plus } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { CapabilityTabs } from '@/components/workbench/CapabilityTabs';
import {
  BlockedCardView,
  buildBlockedRows,
  buildFriendRows,
  buildPartnerListRows,
  ContactsPageView,
  FriendCardView,
  PartnerAddressesReadOnly,
  PartnerCardView,
  ProposedContact,
  resolveContactsHeaderState,
  resolvePartnerCardModel,
  resolveWaitsRowSummary,
} from '@/components/workbench/contacts';
import type {
  LetterFriend,
  LetterFriendProposal,
} from '@/components/workbench/letters/friendsApi';

import { buildBlockedEntries, buildFriends, buildPublicBots } from './contactsCast';

const NOW = Date.parse('2026-12-24T15:00:00Z');
const noopAsync = async () => ({ ok: true as const, data: undefined as never });

const buildProposal = (en: boolean): LetterFriendProposal => ({
  id: 'prop_1',
  bot: 'pm',
  bot_name: en ? 'Product manager' : '产品经理',
  address: 'desk@atlas',
  reason: en ? 'Atlas support handles our after-sales tickets directly.' : 'Atlas 客服那边直接跟进我们的售后单。',
  at: '2026-12-24T14:15:00Z',
  session: 'ses_pm',
});

type Draft = (zh: string, en: string) => string;
export function FriendsBookScene({ desktop = false, proposed = false }: { desktop?: boolean; proposed?: boolean }) {
  const { t, i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const bots = buildPublicBots(en);
  const friends = buildFriends(en);
  const proposal = buildProposal(en);
  const resolveBotName = (h: string) => bots.find((b) => b.handle === h)?.display_name || (h === 'main' ? t('bots.mainDefaultName') : '');
  const botForHandle = (h: string) => bots.find((b) => b.handle === h);

  const partners = buildPartnerListRows(bots, t, NOW, { includeRole: true });
  const outsideFriends = buildFriendRows(friends, t, NOW, resolveBotName);
  const blocked = buildBlockedRows(buildBlockedEntries(en), t);
  const headerState = resolveContactsHeaderState(proposed ? 1 : 0, true, t);
  const waitsRow = resolveWaitsRowSummary({ waiting: 8, problem: 2 }, true, t);

  const detail = desktop ? (
    <FriendCardView
      friend={friends[0]}
      now={NOW}
      resolveBotName={resolveBotName}
      botForHandle={botForHandle}
      onEditFriend={noopAsync}
      onRemoveFriend={noopAsync}
      onBlockFriend={noopAsync}
    />
  ) : undefined;

  return (
    <div className={desktop ? 'min-h-screen bg-background px-6 py-4' : 'px-4 py-2'}>
      <ContactsPageView
        topStrip={desktop ? undefined : <CapabilityTabs />}
        headerState={headerState}
        headerActions={
          <Button type="button" variant="secondary" size="xs">
            <Plus aria-hidden="true" className="size-3.5" />
            {t('contacts.mailFriends.addButton')}
          </Button>
        }
        partners={partners}
        outsideFriends={outsideFriends}
        proposals={proposed ? <ProposedContact proposal={proposal} partnerName={resolveBotName('pm')} avatar={botForHandle('pm')?.avatar} pending={false} onAnswer={noopAsync} /> : null}
        blocked={blocked}
        waitsRow={waitsRow}
        mailRow={{ onOpen: () => {} }}
        selectedHandle={null}
        selectedOutsideKey={desktop ? 'friend:fr_harbor' : null}
        detailOpen={false}
        detail={detail}
      />
    </div>
  );
}

export function FriendCardScene({ variant }: { variant: 'outside' | 'own' | 'stopped' | 'late' }) {
  const { t, i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const bots = buildPublicBots(en);
  const friends = buildFriends(en);
  const baseFriend =
    variant === 'own' ? friends[1] : variant === 'stopped' ? friends[2] : friends[0];
  const friend =
    variant === 'late' && baseFriend.with
      ? {
          ...baseFriend,
          with: baseFriend.with.map((dealing, index) => (index === 0 ? { ...dealing, late: 1 } : dealing)),
        }
      : baseFriend;
  const resolveBotName = (h: string) =>
    bots.find((b) => b.handle === h)?.display_name || (h === 'main' ? t('bots.mainDefaultName') : '');
  return (
    <div className="px-4 py-3">
      <FriendCardView
        friend={friend}
        now={NOW}
        resolveBotName={resolveBotName}
        botForHandle={(h) => bots.find((b) => b.handle === h)}
        onOpenLetters={() => {}}
        onOpenAllLetters={() => {}}
        onEditFriend={noopAsync}
        onRemoveFriend={noopAsync}
        onAddAgain={() => {}}
        onBlockFriend={noopAsync}
        onBack={() => {}}
      />
    </div>
  );
}

/** `whole`: blocked by its one address, and its whole Avibe is blocked too. */
export function BlockedCardScene({ variant = 'friend' }: { variant?: 'friend' | 'request' | 'whole' }) {
  const { i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const entries = buildBlockedEntries(en);
  const entry = variant === 'friend' ? entries[1] : variant === 'whole' ? { ...entries[0], whole: true } : entries[0];
  return (
    <div className="px-4 py-3">
      <BlockedCardView
        entry={entry}
        now={NOW}
        onOpenQuietBox={variant === 'friend' ? () => {} : undefined}
        onUnblock={noopAsync}
        onBack={() => {}}
      />
    </div>
  );
}

const useDraftWords = () => {
  const { t, i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const bots = buildPublicBots(en);
  return {
    d: ((zh, english) => (en ? english : zh)) as Draft,
    called: (h: string) => bots.find((b) => b.handle === h)?.display_name || (h === 'main' ? t('bots.mainDefaultName') : ''),
    botFor: (h: string) => bots.find((b) => b.handle === h),
  };
};

export function OutsidePersonScene({ proof = 'domain' }: { proof?: 'domain' | 'no_rule' }) {
  const { d, called, botFor } = useDraftWords();
  const person: LetterFriend = {
    id: 'pe_li', avibe: 'acme.example', address: 'li@acme.example', name: d('李工', 'Lee'), named: true,
    remark: d('Acme 那边对接发版的人', 'Handles releases at Acme'), since: '2026-12-20T09:00:00Z', added_by: { kind: 'owner', bot: null },
    state: 'friend', key_changed: null, same_owner: null, same_owner_claim: false, outside: { proof },
    with: [{ bot: 'release', name: d('发布负责人', 'Release lead'), letters: 3, last: '2026-12-23T11:00:00Z' }], last: '2026-12-23T11:00:00Z',
  };
  return (
    <div className="px-4 py-3">
      <FriendCardView
        friend={person}
        now={NOW}
        resolveBotName={called}
        botForHandle={botFor}
        onOpenLetters={() => {}}
        onEditFriend={noopAsync}
        onRemoveFriend={noopAsync}
        onBlockFriend={noopAsync}
        onBack={() => {}}
      />
    </div>
  );
}

/** The one dialog for addresses, with an ordinary one typed in. What the look-up says comes from `fixtures.api`. */
export function AddOutsideScene() {
  const { findFriend, addFriend } = useFriends();
  return (
    <AddFriendDialog
      open
      initialAddress="li@acme.example"
      onOpenChange={() => {}}
      onFindFriend={findFriend}
      onAddFriend={addFriend}
      ordinary
    />
  );
}

/** 添加 with an Avibe's address typed in. What the look-up says comes from `fixtures.api`, as for an ordinary one. */
export function AddAvibeScene() {
  const { findFriend, addFriend } = useFriends();
  return (
    <AddFriendDialog
      open
      initialAddress="qa@harbor"
      onOpenChange={() => {}}
      onFindFriend={findFriend}
      onAddFriend={addFriend}
    />
  );
}

export function EditFriendScene() {
  const { i18n } = useTranslation();
  const friend = buildFriends(i18n.language.startsWith('en'))[0];
  return <EditFriendDialog open onOpenChange={() => {}} friend={friend} onSave={noopAsync} />;
}

export function PartnerReadOnlyAddressesScene() {
  const { t, i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const bots = buildPublicBots(en);
  const releaseBot = bots[1];
  const model = resolvePartnerCardModel({
    partner: releaseBot,
    cardEntry: null,
    rosterReadOrder: 1,
    canEditSettings: false,
    canReadRole: false,
    canReadWaits: false,
    canReadRunning: false,
    t,
    now: NOW,
  });
  return (
    <div className="px-4 py-3">
      <PartnerCardView
        model={model}
        onBack={() => {}}
        emailSlot={
          <PartnerAddressesReadOnly
            addresses={[
              { address: 'release@studio', writes_from: true },
              { address: 'qa@studio', writes_from: false },
            ]}
          />
        }
      />
    </div>
  );
}
