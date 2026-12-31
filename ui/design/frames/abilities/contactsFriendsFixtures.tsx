// Pure scene fixtures for the Friends slice of 通讯录 (Contacts), public cast only.
// Kept separate from `contacts-friends.design.tsx` so react-refresh stays clean.
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AddFriendDialog } from '@/components/workbench/contacts/AddFriendDialog';
import { EditFriendDialog } from '@/components/workbench/contacts/EditFriendDialog';
import { useFriends } from '@/components/workbench/letters/useFriends';
import { LabelsDialog } from '@/components/workbench/contacts/ContactLabels';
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
  LetterBlockedEntry,
  LetterFriend,
  LetterFriendProposal,
} from '@/components/workbench/letters/friendsApi';
import type { Bot } from '@/lib/bots';

import { bot } from '../../shell/fixtures';

const NOW = Date.parse('2026-12-24T15:00:00Z');
const noopAsync = async () => ({ ok: true as const, data: undefined as never });

function buildPublicBots(en: boolean): Bot[] {
  return [
    {
      ...bot('main', '', en ? 'Your main partner' : '你的第一联系人', { kind: 'mascot' }),
      line: en ? 'Tracking the release checklist' : '在跟进发版清单',
      line_set_at: '2026-12-24T14:52:00Z',
    },
    {
      ...bot('release', en ? 'Release lead' : '发布负责人', en ? 'Releases and sign-off' : '版本发布与验收', { kind: 'emoji', emoji: '🚀', hue: 262 }),
      line: en ? 'Waiting for CI on master' : '在等主干流水线',
      line_set_at: '2026-12-24T14:40:00Z',
    },
    {
      ...bot('pm', en ? 'Product manager' : '产品经理', en ? 'Backlog and priorities' : '需求池整理与优先级', { kind: 'emoji', emoji: '🧭', hue: 42 }),
      line: en ? 'Reviewing contacts copy' : '在看通讯录文案',
      line_set_at: '2026-12-24T14:30:00Z',
    },
  ];
}

function buildFriends(en: boolean): LetterFriend[] {
  return [
    {
      id: 'fr_harbor',
      avibe: 'harbor',
      address: 'qa@harbor',
      name: en ? 'Harbor QA' : 'Harbor 的 QA',
      named: true,
      remark: en ? 'Release sign-off contact for Harbor' : '负责 Harbor 这边的发版核对',
      since: '2026-12-08T09:00:00Z',
      key_since: '2026-11-28T09:00:00Z',
      added_by: { kind: 'them', bot: null },
      state: 'friend',
      key_changed: null,
      same_owner: false,
      same_owner_claim: false,
      with: [
        { bot: 'release', name: en ? 'Release lead' : '发布负责人', letters: 5, last: '2026-12-24T14:55:00Z' },
        { bot: 'pm', name: en ? 'Product manager' : '产品经理', letters: 2, last: '2026-12-23T11:00:00Z' },
      ],
      last: '2026-12-24T14:55:00Z',
    },
    {
      id: 'fr_own',
      avibe: 'lab-mini',
      address: 'main@lab-mini',
      name: en ? 'Lab Helper' : '实验室伙伴',
      named: false,
      remark: null,
      since: '2026-12-01T08:00:00Z',
      key_since: '2026-12-01T08:00:00Z',
      added_by: { kind: 'owner', bot: null },
      state: 'friend',
      key_changed: null,
      same_owner: true,
      same_owner_claim: true,
      with: [
        { bot: 'main', name: en ? 'Avibe' : '歪比', letters: 3, last: '2026-12-24T12:15:00Z' },
      ],
      last: '2026-12-24T12:15:00Z',
    },
    {
      id: 'fr_chen',
      avibe: 'harbor-studio.example',
      address: 'chenmin@harbor-studio.example',
      name: en ? 'Min Chen' : '陈敏',
      named: true,
      remark: null,
      since: '2026-12-10T09:00:00Z',
      key_since: null,
      added_by: { kind: 'owner', bot: null },
      state: 'friend',
      key_changed: null,
      same_owner: false,
      same_owner_claim: false,
      outside: { proof: 'domain' },
      with: [
        { bot: 'main', name: en ? 'Avibe' : '歪比', letters: 3, last: '2026-12-24T11:30:00Z' },
      ],
      last: '2026-12-24T11:30:00Z',
    },
    {
      id: 'fr_lin',
      avibe: 'northwind.example',
      address: 'linxiao@northwind.example',
      name: en ? 'Xiao Lin' : '林晓',
      named: true,
      remark: null,
      since: '2026-12-05T09:00:00Z',
      key_since: null,
      added_by: { kind: 'owner', bot: null },
      state: 'friend',
      key_changed: null,
      same_owner: false,
      same_owner_claim: false,
      outside: { proof: 'domain' },
      with: [
        { bot: 'pm', name: en ? 'Product manager' : '产品经理', letters: 8, last: '2026-12-24T10:40:00Z' },
      ],
      last: '2026-12-24T10:40:00Z',
    },
    {
      id: 'fr_zhou',
      avibe: 'night-studio.example',
      address: 'zhouqi@night-studio.example',
      name: en ? 'Qi Zhou' : '周琪',
      named: true,
      remark: null,
      since: '2026-12-03T09:00:00Z',
      key_since: null,
      added_by: { kind: 'owner', bot: null },
      state: 'friend',
      key_changed: null,
      same_owner: false,
      same_owner_claim: false,
      outside: { proof: 'domain' },
      with: [
        { bot: 'main', name: en ? 'Avibe' : '歪比', letters: 2, last: '2026-12-24T09:20:00Z' },
      ],
      last: '2026-12-24T09:20:00Z',
    },
    {
      id: 'fr_stopped',
      avibe: 'nimbus',
      address: 'books@nimbus',
      name: en ? 'Nimbus Billing' : 'Nimbus 账单',
      named: true,
      remark: null,
      since: '2026-11-18T09:00:00Z',
      key_since: '2026-11-18T09:00:00Z',
      added_by: { kind: 'bot', bot: 'pm', name: en ? 'Product manager' : '产品经理' },
      state: 'stopped',
      key_changed: { on: '2026-12-24T09:00:00Z', ask_at: null },
      same_owner: false,
      same_owner_claim: false,
      with: [],
      last: null,
    },
  ];
}

const buildProposal = (en: boolean): LetterFriendProposal => ({
  id: 'prop_1',
  bot: 'pm',
  bot_name: en ? 'Product manager' : '产品经理',
  address: 'desk@atlas',
  reason: en ? 'Atlas support handles our after-sales tickets directly.' : 'Atlas 客服那边直接跟进我们的售后单。',
  at: '2026-12-24T14:15:00Z',
  session: 'ses_pm',
});

function buildBlockedEntries(en: boolean): LetterBlockedEntry[] {
  return [
    {
      id: 'blk_bulk',
      avibe: 'bulk',
      address: 'deals@bulk',
      name: null,
      at: '2026-12-20T10:00:00Z',
      was: 'request',
      quiet: 0,
    },
    {
      id: 'fr_blocked_cedar',
      avibe: 'cedar',
      address: 'ops@cedar',
      name: en ? 'Cedar Ops' : 'Cedar 运维',
      at: '2026-12-22T10:00:00Z',
      was: 'friend',
      quiet: 2,
    },
  ];
}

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

export function FriendCardScene({ variant }: { variant: 'outside' | 'own' | 'stopped' }) {
  const { t, i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const bots = buildPublicBots(en);
  const friends = buildFriends(en);
  const friend =
    variant === 'own' ? friends[1] : variant === 'stopped' ? friends[2] : friends[0];
  const resolveBotName = (h: string) =>
    bots.find((b) => b.handle === h)?.display_name || (h === 'main' ? t('bots.mainDefaultName') : '');
  return (
    <div className="px-4 py-3">
      <FriendCardView
        friend={friend}
        now={NOW}
        resolveBotName={resolveBotName}
        botForHandle={(h) => bots.find((b) => b.handle === h)}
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

// ----- SCRATCH (labels on contacts), a proposal: never merged as it is -----
// His own words for people and partners alike. Three are in use here; a tap in the pictures really gives,
// takes and narrows, on a state the scene keeps for itself.

/** `by`: the list narrowed by that label. `open`: whose card is open (beside the list on a desktop, in its
 *  place on a phone). `sheet`: the labels' sheet of that card is open. */
export function LabelsBookScene({ desktop = false, by = null, open = null, sheet = false }: {
  desktop?: boolean;
  by?: 'release' | 'customers' | null;
  open?: 'friend' | 'partner' | null;
  sheet?: boolean;
}) {
  const { t, i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const bots = buildPublicBots(en);
  const friends = buildFriends(en);
  const words = { release: en ? 'Release' : '发版', customers: en ? 'Customers' : '客户', friends: en ? 'Friends' : '朋友' };
  const [made, setMade] = useState<string[]>([words.release, words.customers, words.friends]);
  const [of, setOf] = useState<Record<string, string[]>>({
    release: [words.release],
    'friend:fr_harbor': [words.release, words.customers],
    'friend:fr_chen': [words.customers],
    'friend:fr_lin': [words.customers],
    'friend:fr_zhou': [words.friends],
  });
  const [selected, setSelected] = useState<string | null>(by ? words[by] : null);
  const [sheetOpen, setSheetOpen] = useState(sheet);
  // A label is only a word on somebody: one that nobody carries is not there any more.
  const all = made.filter((word) => Object.values(of).some((list) => list.includes(word)));
  const narrowedBy = selected && all.includes(selected) ? selected : null;

  const resolveBotName = (h: string) => bots.find((b) => b.handle === h)?.display_name || (h === 'main' ? t('bots.mainDefaultName') : '');
  const botForHandle = (h: string) => bots.find((b) => b.handle === h);
  const friend = friends[0];
  // The partner whose card is drawn has no label yet: the card of somebody new to them.
  const partner = bots[2];
  const openKey = open === 'friend' ? `friend:${friend.id}` : open === 'partner' ? partner.handle : null;
  const given = openKey ? of[openKey] ?? [] : [];
  const give = (label: string, on: boolean) => {
    if (!openKey) return;
    setOf((had) => ({ ...had, [openKey]: on ? [...(had[openKey] ?? []), label] : (had[openKey] ?? []).filter((each) => each !== label) }));
  };

  const card = open === 'friend' ? (
    <FriendCardView
      friend={friend}
      now={NOW}
      labels={given}
      onEditLabels={() => setSheetOpen(true)}
      resolveBotName={resolveBotName}
      botForHandle={botForHandle}
      onOpenAllLetters={() => {}}
      onEditFriend={noopAsync}
      onRemoveFriend={noopAsync}
      onBlockFriend={noopAsync}
      onBack={desktop ? undefined : () => {}}
    />
  ) : open === 'partner' ? (
    <PartnerCardView
      model={resolvePartnerCardModel({ partner, cardEntry: null, rosterReadOrder: 1, canEditSettings: true, canReadRole: true, canReadWaits: false, canReadRunning: false, t, now: NOW })}
      labels={given}
      onEditLabels={() => setSheetOpen(true)}
      newTopicHref="/chat"
      onOpenAllLetters={() => {}}
      onBack={desktop ? undefined : () => {}}
    />
  ) : undefined;
  const sheetOfCard = openKey ? (
    <LabelsDialog
      open={sheetOpen}
      onOpenChange={setSheetOpen}
      name={open === 'friend' ? friend.name ?? friend.address : partner.display_name}
      all={all}
      given={given}
      note={open === 'friend' ? t('contacts.mailFriends.edit.footnote') : undefined}
      onToggle={give}
      onAdd={(label) => {
        setMade((had) => (had.includes(label) ? had : [...had, label]));
        if (!given.includes(label)) give(label, true);
      }}
    />
  ) : null;

  if (!desktop && card) {
    return (
      <div className="px-4 py-3">
        {card}
        {sheetOfCard}
      </div>
    );
  }
  return (
    <div className={desktop ? 'min-h-screen bg-background px-6 py-4' : 'px-4 py-2'}>
      <ContactsPageView
        topStrip={desktop ? undefined : <CapabilityTabs />}
        headerState={resolveContactsHeaderState(0, true, t)}
        headerActions={
          <Button type="button" variant="secondary" size="xs">
            <Plus aria-hidden="true" className="size-3.5" />
            {t('contacts.mailFriends.addButton')}
          </Button>
        }
        labels={{ of, all, selected: narrowedBy, onSelect: setSelected }}
        partners={buildPartnerListRows(bots, t, NOW, { includeRole: true })}
        outsideFriends={buildFriendRows(friends, t, NOW, resolveBotName)}
        blocked={buildBlockedRows(buildBlockedEntries(en), t)}
        waitsRow={resolveWaitsRowSummary({ waiting: 8, problem: 2 }, true, t)}
        mailRow={{ onOpen: () => {} }}
        selectedHandle={desktop && open === 'partner' ? partner.handle : null}
        selectedOutsideKey={desktop && open === 'friend' ? `friend:${friend.id}` : null}
        detailOpen={false}
        detail={card}
      />
      {sheetOfCard}
    </div>
  );
}
