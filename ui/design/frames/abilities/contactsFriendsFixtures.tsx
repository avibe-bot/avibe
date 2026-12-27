// Pure scene fixtures for the Friends slice of 通讯录 (Contacts), public cast only.
// Kept separate from `contacts-friends.design.tsx` so react-refresh stays clean.
import { DESIGN_NOW } from '../../shell/clock';
import { useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { AddFriendDialog } from '@/components/workbench/contacts/AddFriendDialog';
import { useFriends } from '@/components/workbench/letters/useFriends';
import { Plus } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { CapabilityTabs } from '@/components/workbench/CapabilityTabs';
import {
  BlockedCardView,
  buildBlockedRows,
  buildFriendAndSentRows,
  buildPartnerListRows,
  ContactsPageView,
  ExchangedLetterView,
  FriendCardView,
  FriendRequestsView,
  PartnerAddressesReadOnly,
  PartnerCardView,
  QuietBoxView,
  QuietLetterView,
  resolveContactsHeaderState,
  resolvePartnerCardModel,
  resolveWaitsRowSummary,
  SentRequestCardView,
} from '@/components/workbench/contacts';
import type {
  LetterBlockedEntry,
  LetterFriend,
  LetterFriendProposal,
  LetterIncomingRequest,
  LetterSentRequest,
} from '@/components/workbench/letters/friendsApi';
import type { QuietLetter, QuietSender } from '@/components/workbench/letters/quietMailApi';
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

function buildSent(en: boolean): LetterSentRequest[] {
  return [
    {
      id: 'sent_atlas',
      avibe: 'atlas',
      address: 'desk@atlas',
      name: en ? 'Atlas Support' : 'Atlas 的客服',
      named: true,
      note: en ? 'Follow-up on shared customer tickets' : '对接售后工单进展',
      at: '2026-12-24T14:20:00Z',
      by: { kind: 'bot', bot: 'pm', name: en ? 'Product manager' : '产品经理' },
      state: 'waiting',
    },
  ];
}

function buildRequests(en: boolean): { requests: LetterIncomingRequest[]; proposals: LetterFriendProposal[] } {
  return {
    requests: [
      {
        id: 'req_1',
        avibe: 'nimbus',
        address: 'books@nimbus',
        name: en ? 'Nimbus Billing' : 'Nimbus 账单',
        wants: 'main',
        wants_name: en ? 'Avibe' : '歪比',
        note: en
          ? 'We want to send monthly billing summaries directly to your main partner.'
          : '我们是 Nimbus，想把每月的对账单直接发给你的主伙伴。',
        at: '2026-12-24T13:30:00Z',
        same_owner_claim: false,
        warning: null,
        key_changed_on: null,
      },
      {
        id: 'req_2',
        avibe: 'north',
        address: 'ops@north',
        name: 'Harbor Ops',
        wants: 'release',
        wants_name: en ? 'Release lead' : '发布负责人',
        note: en ? 'Moved to a new computer.' : '换了台新电脑，重新加一下。',
        at: '2026-12-24T10:00:00Z',
        same_owner_claim: true,
        warning: { kind: 'other_avibe', friend: 'qa@harbor' },
        key_changed_on: '2026-12-23T12:00:00Z',
      },
    ],
    proposals: [
      {
        id: 'prop_1',
        bot: 'pm',
        bot_name: en ? 'Product manager' : '产品经理',
        address: 'desk@atlas',
        reason: en
          ? 'Atlas support handles our after-sales tickets directly.'
          : 'Atlas 客服那边直接跟进我们的售后单。',
        at: '2026-12-24T14:15:00Z',
        session: 'ses_pm',
      },
    ],
  };
}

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

function buildQuietSenders(en: boolean): QuietSender[] {
  return [
    {
      id: 'fr_blocked_cedar',
      avibe: 'cedar',
      address: 'ops@cedar',
      name: en ? 'Cedar Ops' : 'Cedar 运维',
      to: [{ bot: 'release', name: en ? 'Release lead' : '发布负责人' }],
      letters: 2,
      last: '2026-12-24T14:40:00Z',
      reason: 'blocked',
      newest: 'ql_1',
    },
    {
      id: 'ql_hr',
      avibe: 'nimbus',
      address: 'zhao@nimbus',
      name: null,
      to: [{ bot: '', name: 'hr@studio' }],
      letters: 1,
      last: '2026-12-23T15:00:00Z',
      reason: 'no_name',
      newest: 'ql_hr',
    },
  ];
}

function buildStrangers(en: boolean): QuietSender[] {
  const row = (id: string, avibe: string, name: string, bot: string, called: string, letters: number, last: string,
    reason: QuietSender['reason']): QuietSender => ({
    id, avibe, address: `${name}@${avibe}`, name: null, to: [{ bot, name: called }], letters, last, reason, newest: id,
  });
  return [
    row('st_1', 'nimbus', 'outreach', 'main', '', 1, '2026-12-24T14:30:00Z', 'avibe'),
    row('st_2', 'harbor', 'wang', 'pm', en ? 'Product manager' : '产品经理', 2, '2026-12-24T14:00:00Z', 'avibe'),
    row('st_3', 'acme', 'li', 'release', en ? 'Release lead' : '发布负责人', 1, '2026-12-24T13:00:00Z', 'new_key'),
  ];
}

type Draft = (zh: string, en: string) => string;
const outsideTo = (d: Draft, who: 'main' | 'release' | 'pm') => ({
  bot: who,
  name: who === 'main' ? '' : who === 'release' ? d('发布负责人', 'Release lead') : d('产品经理', 'Product manager'),
});

/** Ordinary mail beside a stranger from another Avibe, and what was judged junk. */
function buildOutsideSenders(box: 'quiet' | 'strangers', d: Draft): QuietSender[] {
  const row = (address: string, name: string | null, who: 'main' | 'release' | 'pm', letters: number, last: string,
    reason: QuietSender['reason'], outside?: QuietSender['outside']): QuietSender => ({
    id: address, newest: address, avibe: address.split('@')[1], address, name, to: [outsideTo(d, who)], letters, last, reason, outside,
  });
  const proven = { proven: true, known: false };
  if (box === 'strangers') {
    return [
      row('no-reply@atlas.example', 'Atlas', 'release', 1, '2026-12-24T15:00:00Z', 'outside', proven),
      row('outreach@nimbus', null, 'main', 1, '2026-12-24T14:30:00Z', 'avibe'),
      row('wang@harbor.example', null, 'pm', 2, '2026-12-24T14:00:00Z', 'outside', proven),
      row('li@acme.example', d('李工', 'Lee'), 'release', 1, '2026-12-24T13:00:00Z', 'outside_posing', { proven: false, known: true }),
    ];
  }
  return [
    row('deals@bulk.example', 'Mega Deals', 'main', 6, '2026-12-24T12:00:00Z', 'advertising', proven),
    row('help@avibe-login.example', d('Avibe 安全中心', 'Avibe Security'), 'release', 1, '2026-12-24T10:00:00Z', 'scam', proven),
    { ...row('zhao@nimbus.example', null, 'main', 1, '2026-12-23T15:00:00Z', 'no_name', proven), to: [{ bot: '', name: 'hr@studio' }] },
    { ...row('ops@cedar', d('Cedar 运维', 'Cedar Ops'), 'release', 2, '2026-12-22T14:40:00Z', 'blocked') },
  ];
}

export type OutsideLetterKind = 'stranger' | 'unproven' | 'junk' | 'long';

function buildOutsideLetter(kind: OutsideLetterKind, d: Draft): QuietLetter {
  const none = { cut: false, files: [], later: [], laterUntil: null, missing: [], moreMissing: 0 };
  const base = {
    name: null, friend: false, verified: true, first: false, more: 0, older: null, gone_at: '2027-01-23T14:00:00Z', gone_on: '2027-01-23',
    to: outsideTo(d, 'release'), outside: { proven: true, known: false, ...none },
  };
  if (kind === 'unproven') {
    return {
      ...base, id: 'ol_li', address: 'li@acme.example', name: d('李工', 'Lee'), at: '2026-12-24T13:00:00Z', reason: 'outside_posing',
      outside: { proven: false, known: true, ...none }, subject: d('付款账号换了', 'Our bank account has changed'),
      text: d('这个月起请打到新账号，明细见：\n账号说明 (https://acme-pay.example/new)',
        'From this month please pay into the new account. Details:\nAccount notice (https://acme-pay.example/new)'),
    };
  }
  if (kind === 'junk') {
    return {
      ...base, id: 'ol_login', address: 'help@avibe-login.example', at: '2026-12-24T10:00:00Z', reason: 'scam',
      // A picture in the junk box is not drawn: it stands as a row, and he opens it when he asks for it.
      outside: {
        proven: true, known: false, cut: false, missing: [], moreMissing: 0,
        later: [], laterUntil: null,
        files: [{ name: d('登录页.png', 'sign-in-page.png'), size: 86_412, id: 'letter_00000000000000000000000002_0', picture: { width: 960, height: 540 } }],
      },
      subject: d('你的账号将在今天停用', 'Your account will be closed today'),
      text: d('请立即登录确认：\navibe.bot/login (≠ https://avibe-login.example/a7)', 'Sign in now to confirm:\navibe.bot/login (≠ https://avibe-login.example/a7)'),
    };
  }
  const long = kind === 'long';
  return {
    ...base, id: 'ol_wang', address: 'wang@harbor.example', to: outsideTo(d, 'pm'), at: '2026-12-24T14:00:00Z', reason: 'outside',
    more: 1, older: 'ol_older', subject: d('想对一下周五的验收', 'About Friday\u2019s sign-off'),
    outside: {
      proven: true, known: false, cut: long, files: [{ name: d('验收清单.pdf', 'sign-off.pdf'), size: 188416, id: 'letter_00000000000000000000000001_0', picture: null }],
      later: [{ n: 0, name: d('现场照片.jpg', 'site.jpg'), size: 6_291_456, state: 'waits' as const }], laterUntil: new Date(DESIGN_NOW + 5 * 86_400_000).toISOString(),
      missing: long ? [{ name: d('现场照片.zip', 'site-photos.zip'), size: 9437184 }] : [], moreMissing: 0,
    },
    text: d('你好，我是 Harbor 的王工。周五的验收我来对接，清单在这里：\n验收清单 (https://harbor.example/list/12)\n\n看完回我一声就行。',
      'Hello, I am Wang from Harbor. I will handle Friday\u2019s sign-off. The list is here:\nSign-off list (https://harbor.example/list/12)\n\nA short answer is enough.'),
  };
}

function buildStrangerLetter(en: boolean, reason: 'avibe' | 'new_key'): QuietLetter {
  return {
    ...buildQuietLetter(en),
    id: 'st_2',
    address: reason === 'avibe' ? 'wang@harbor' : 'li@acme',
    name: null,
    to: { bot: 'pm', name: en ? 'Product manager' : '产品经理' },
    at: '2026-12-24T14:00:00Z',
    reason,
    friend: false,
    subject: '',
    text: en
      ? 'Hello, this is the Bot of Wang at Harbor. I will handle Friday’s sign-off. A short answer is enough.'
      : '你好，我是 Harbor 王工的伙伴。周五的验收我来对接，看完回我一声就行。',
    older: 'st_1',
    more: 1,
  };
}

function buildQuietLetter(en: boolean, withSubject = true): QuietLetter {
  return {
    id: withSubject ? 'ql_1' : 'ql_2',
    address: 'ops@cedar',
    name: en ? 'Cedar Ops' : 'Cedar 运维',
    to: { bot: 'release', name: en ? 'Release lead' : '发布负责人' },
    at: '2026-12-24T14:40:00Z',
    reason: 'blocked',
    friend: true,
    verified: true,
    first: false,
    subject: withSubject ? (en ? 'Build verification notes for Friday' : '周五发版核对记录') : '',
    text: en
      ? 'Here is the plain-text note from Cedar Ops. Links such as https://example.com stay plain text and are not clickable.'
      : '这里是 Cedar 运维发来的纯文本说明。像 https://example.com 这样的网址不会变成可点的链接。',
    more: withSubject ? 1 : 0,
    older: withSubject ? 'ql_0' : null,
    gone_at: '2027-01-23T14:40:00Z',
    gone_on: '2027-01-23',
  };
}

export function FriendsBookScene({ desktop = false }: { desktop?: boolean }) {
  const { t, i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const bots = buildPublicBots(en);
  const friends = buildFriends(en);
  const sent = buildSent(en);
  const resolveBotName = (h: string) => bots.find((b) => b.handle === h)?.display_name || (h === 'main' ? t('bots.mainDefaultName') : '');
  const botForHandle = (h: string) => bots.find((b) => b.handle === h);

  const partners = buildPartnerListRows(bots, t, NOW, { includeRole: true });
  const outsideFriends = buildFriendAndSentRows(friends, sent, t, NOW, resolveBotName);
  const blocked = buildBlockedRows(buildBlockedEntries(en), t);
  const headerState = resolveContactsHeaderState(3, true, t);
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
        requestsRow={{ count: 3, onOpen: () => {} }}
        partners={partners}
        outsideFriends={outsideFriends}
        blocked={blocked}
        waitsRow={waitsRow}
        strangersRow={{ value: '4', onOpen: () => {} }}
        quietRow={{ value: '3', onOpen: () => {} }}
        selectedHandle={null}
        selectedOutsideKey={desktop ? 'friend:fr_harbor' : null}
        detailOpen={false}
        detail={detail}
      />
    </div>
  );
}

export function FriendsRequestsScene() {
  const { i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const bots = buildPublicBots(en);
  const { requests, proposals } = buildRequests(en);
  const resolveBotName = (h: string) => bots.find((b) => b.handle === h)?.display_name || '';
  return (
    <div className="px-4 py-3">
      <FriendRequestsView
        requests={requests}
        proposals={proposals}
        cannotCheck={false}
        now={NOW}
        resolveBotName={resolveBotName}
        isPending={() => false}
        onAgreeRequest={noopAsync}
        onBlockRequest={noopAsync}
        onAnswerProposal={noopAsync}
        onBack={() => {}}
      />
    </div>
  );
}

export function FriendCardScene({ variant, menu = false }: { variant: 'outside' | 'own' | 'stopped'; menu?: boolean }) {
  const { t, i18n } = useTranslation();
  // The frame of the open menu presses the card's own ⋯ once, so what it shows is the shipped menu.
  const root = useRef<HTMLDivElement | null>(null);
  const pressed = useRef(false);
  useEffect(() => {
    if (!menu || pressed.current) return;
    pressed.current = true;
    root.current?.querySelector<HTMLButtonElement>('[data-friend-menu]')?.click();
  }, [menu]);
  const en = i18n.language.startsWith('en');
  const bots = buildPublicBots(en);
  const friends = buildFriends(en);
  const friend =
    variant === 'own' ? friends[1] : variant === 'stopped' ? friends[2] : friends[0];
  const resolveBotName = (h: string) =>
    bots.find((b) => b.handle === h)?.display_name || (h === 'main' ? t('bots.mainDefaultName') : '');
  return (
    <div ref={root} className="px-4 py-3">
      <FriendCardView
        friend={friend}
        now={NOW}
        resolveBotName={resolveBotName}
        botForHandle={(h) => bots.find((b) => b.handle === h)}
        onOpenAllLetters={() => {}}
        onEditFriend={noopAsync}
        onRemoveFriend={noopAsync}
        onBlockFriend={noopAsync}
        onBack={() => {}}
      />
    </div>
  );
}

export function SentRequestCardScene() {
  const { i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const bots = buildPublicBots(en);
  const sent = buildSent(en)[0];
  return (
    <div className="px-4 py-3">
      <SentRequestCardView
        sent={sent}
        now={NOW}
        resolveBotName={(h) => bots.find((b) => b.handle === h)?.display_name || ''}
        onWithdraw={noopAsync}
        onSendAgain={noopAsync}
        onBack={() => {}}
      />
    </div>
  );
}

export function BlockedCardScene({ variant = 'friend' }: { variant?: 'friend' | 'request' }) {
  const { i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const entries = buildBlockedEntries(en);
  const entry = variant === 'friend' ? entries[1] : entries[0];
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

export function QuietBoxScene({ box = 'quiet' }: { box?: 'quiet' | 'strangers' }) {
  const { t, i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const bots = buildPublicBots(en);
  const senders = box === 'quiet' ? buildQuietSenders(en) : buildStrangers(en);
  return (
    <div className="px-4 py-3">
      <QuietBoxView
        box={box}
        senders={senders}
        loaded
        now={NOW}
        resolveBotName={(h) => bots.find((b) => b.handle === h)?.display_name || (h === 'main' ? t('bots.mainDefaultName') : '')}
        onSelectLetter={() => {}}
        onUnblockSender={noopAsync}
        onAddFriend={() => {}}
        onBack={() => {}}
      />
    </div>
  );
}

export function QuietLetterScene({ withSubject = true }: { withSubject?: boolean }) {
  const { t, i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const bots = buildPublicBots(en);
  const letter = buildQuietLetter(en, withSubject);
  return (
    <div className="px-4 py-3">
      <QuietLetterView
        letterId={letter.id}
        initialLetter={letter}
        now={NOW}
        botsListed
        isPartnerActive={(h) => bots.some((b) => b.handle === h)}
        resolveBotName={(h) => bots.find((b) => b.handle === h)?.display_name || (h === 'main' ? t('bots.mainDefaultName') : '')}
        onHandOver={noopAsync}
        onOpenSender={() => {}}
        onOpenQuietBox={() => {}}
        onBack={() => {}}
      />
    </div>
  );
}

export function StrangerLetterScene({ reason }: { reason: 'avibe' | 'new_key' }) {
  const { t, i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const bots = buildPublicBots(en);
  const letter = buildStrangerLetter(en, reason);
  return (
    <div className="px-4 py-3">
      <QuietLetterView
        box="strangers"
        letterId={letter.id}
        initialLetter={letter}
        now={NOW}
        botsListed
        isPartnerActive={(h) => bots.some((b) => b.handle === h)}
        resolveBotName={(h) => bots.find((b) => b.handle === h)?.display_name || (h === 'main' ? t('bots.mainDefaultName') : '')}
        onAddFriend={() => {}}
        onBlockStranger={noopAsync}
        onOpenQuietBox={() => {}}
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

export function OutsideBoxScene({ box }: { box: 'quiet' | 'strangers' }) {
  const { d, called } = useDraftWords();
  return (
    <div className="px-4 py-3">
      <QuietBoxView
        box={box}
        senders={buildOutsideSenders(box, d)}
        loaded
        now={NOW}
        resolveBotName={called}
        onSelectLetter={() => {}}
        onUnblockSender={noopAsync}
        onAddFriend={() => {}}
        onAddPerson={noopAsync}
        onNotJunk={noopAsync}
        onBack={() => {}}
      />
    </div>
  );
}

export function OutsideLetterScene({ kind }: { kind: OutsideLetterKind }) {
  const { d, called } = useDraftWords();
  const letter = buildOutsideLetter(kind, d);
  return (
    <div className="px-4 py-3">
      <QuietLetterView
        box={kind === 'junk' ? 'quiet' : 'strangers'}
        letterId={letter.id}
        initialLetter={letter}
        now={NOW}
        botsListed
        isPartnerActive={() => true}
        resolveBotName={called}
        onHandOver={noopAsync}
        onAddPerson={noopAsync}
        onBlockStranger={noopAsync}
        onOpenOlderLetter={() => {}}
        onOpenQuietBox={() => {}}
        onBack={() => {}}
      />
    </div>
  );
}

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
  const { findFriend, addFriend, addPerson } = useFriends();
  return (
    <AddFriendDialog
      open
      initialAddress="li@acme.example"
      onOpenChange={() => {}}
      onFindFriend={findFriend}
      onAddFriend={addFriend}
      onAddPerson={addPerson}
    />
  );
}

export function ExchangedLetterScene({ at }: { at?: string }) {
  const { t, i18n } = useTranslation();
  const bots = buildPublicBots(i18n.language.startsWith('en'));
  return (
    <div className="px-4 py-3">
      <ExchangedLetterView
        friendId="fr_cedar"
        bot="release"
        at={at}
        now={NOW}
        resolveBotName={(h) => bots.find((b) => b.handle === h)?.display_name || (h === 'main' ? t('bots.mainDefaultName') : '')}
        onOpenFriend={() => {}}
        onOpenPartner={() => {}}
        onOpenOlder={() => {}}
        onBack={() => {}}
      />
    </div>
  );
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
