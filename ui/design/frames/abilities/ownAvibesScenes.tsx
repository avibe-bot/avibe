// Scenes of 「我的实例」: the partners on his other Avibes in 通讯录, the one question about an Avibe that appeared
// in his account, such a partner's card, and what stands after 「不是我的」. Public cast only; kept apart from the
// frame file so that it exports only frames.
import { useTranslation } from 'react-i18next';
import { Plus } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { CapabilityTabs } from '@/components/workbench/CapabilityTabs';
import { BlockedCardView } from '@/components/workbench/contacts/BlockedCardView';
import { ContactsPageView, type OwnListRowModel } from '@/components/workbench/contacts/ContactsPageView';
import { FriendCardView } from '@/components/workbench/contacts/FriendCardView';
import { FriendRequestsView, type OwnAsk } from '@/components/workbench/contacts/FriendRequestsView';
import { buildPartnerListRows } from '@/components/workbench/contacts/contactsModel';
import type { FriendListRowModel } from '@/components/workbench/contacts/friendsModel';
import type { LetterBlockedEntry, LetterFriend } from '@/components/workbench/letters/friendsApi';
import type { Bot } from '@/lib/bots';

import { bot } from '../../shell/fixtures';

const NOW = Date.parse('2026-12-24T15:00:00Z');
const noopAsync = async () => ({ ok: true as const, data: undefined as never });

function useWords() {
  const { t, i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const pick = <T,>(zh: T, english: T): T => (en ? english : zh);
  const bots: Bot[] = [
    bot('main', '', pick('你的第一联系人：商量、分派、跟进', 'Your first point of contact'), { kind: 'mascot' }),
    bot('release', pick('发布负责人', 'Release lead'), pick('版本发布与验收', 'Releases and sign-off'), { kind: 'emoji', emoji: '🚀', hue: 265 }),
    bot('pm', pick('产品经理', 'Product manager'), pick('需求池整理与优先级', 'Keeps the backlog in order'), { kind: 'emoji', emoji: '🧭', hue: 42 }),
  ];
  return { t, pick, bots };
}

/** 通讯录 with all three kinds: this Avibe's partners, the ones on his other Avibes, the friends outside. */
export function OwnBookScene() {
  const { t, pick, bots } = useWords();
  const own: OwnListRowModel[] = [
    { key: 'own:ow_mini:main', title: pick('实验室伙伴', 'Lab Helper'), avibe: 'harbor-mini', line: pick('和歪比来往 · 3 小时前', 'Writes with Vibey · 3 hours ago') },
    { key: 'own:ow_mini:qa', title: 'qa', avibe: 'harbor-mini', line: pick('还没有来往', 'No letters yet') },
    { key: 'own:ow_air:main', title: pick('随身伙伴', 'Pocket Helper'), avibe: 'studio-air', line: pick('它换了钥匙，信停了', 'It has another key, letters stopped'), tone: 'warning' },
  ];
  const friends: FriendListRowModel[] = [
    { kind: 'friend', id: 'fr_harbor', title: pick('Harbor 的 QA', 'Harbor QA'), mono: false, aside: 'harbor', line: pick('和发布负责人来往 · 5 分钟前', 'Writes with Release lead · 5 minutes ago'), tone: 'default' },
    { kind: 'sent', id: 'se_atlas', title: pick('Atlas 的客服', 'Atlas Support'), mono: false, aside: 'atlas', line: pick('等对方同意', 'Waiting for the other side'), tone: 'default' },
  ];
  return (
    <div className="px-4 py-2">
      <ContactsPageView
        topStrip={<CapabilityTabs />}
        headerState={pick('1 件等你决定。', '1 thing waits for your decision.')}
        headerActions={
          <Button type="button" variant="secondary" size="xs">
            <Plus aria-hidden="true" className="size-3.5" />
            {t('contacts.mailFriends.addButton')}
          </Button>
        }
        requestsRow={{ count: 1, onOpen: () => {} }}
        mailRow={{ onOpen: () => {} }}
        partners={buildPartnerListRows(bots, t, NOW, { includeRole: true })}
        ownPartners={own}
        outsideFriends={friends}
        waitsRow={null}
        selectedHandle={null}
        detailOpen={false}
      />
    </div>
  );
}

/** The question on the page of requests: plain, after 「不是我的」 on another Avibe of his, and for one that is back with another key. */
export function OwnQuestionScene({ kind = 'plain' }: { kind?: 'plain' | 'said' | 'new-key' | 'kept' | 'friend' }) {
  const { bots } = useWords();
  const ask: OwnAsk = {
    id: 'oa_mini',
    avibe: kind === 'friend' ? 'harbor' : 'harbor-mini',
    friend: kind === 'friend',
    at: '2026-12-24T14:50:00Z',
    said_by: kind === 'said' ? 'studio' : null,
    new_key: kind === 'new-key',
  };
  return (
    <div className="px-4 py-3">
      <FriendRequestsView
        ownAsks={kind === 'kept' ? [] : [ask]}
        keptAsFriends={kind === 'kept' ? [{ id: 'oa_harbor', avibe: 'harbor', accountHref: 'https://avibe.bot/' }] : []}
        onAnswerOwn={noopAsync}
        requests={[]}
        proposals={[]}
        cannotCheck={false}
        now={NOW}
        resolveBotName={(h) => bots.find((b) => b.handle === h)?.display_name || ''}
        isPending={() => false}
        onAgreeRequest={noopAsync}
        onBlockRequest={noopAsync}
        onAnswerProposal={noopAsync}
        onBack={() => {}}
      />
    </div>
  );
}

/** A partner on another Avibe of his: no 「不再是好友」, no 「拉黑」, one way out that is about the whole Avibe. */
export function OwnCardScene({ stopped = false }: { stopped?: boolean }) {
  const { t, pick, bots } = useWords();
  const friend: LetterFriend = {
    id: 'ow_mini',
    avibe: 'harbor-mini',
    address: 'main@harbor-mini',
    name: pick('实验室伙伴', 'Lab Helper'),
    named: false,
    remark: null,
    since: '2026-12-24T01:12:00Z',
    key_since: '2026-12-24T01:12:00Z',
    added_by: { kind: 'them', bot: null },
    state: stopped ? 'stopped' : 'friend',
    key_changed: stopped ? { on: '2026-12-24', ask_at: null } : null,
    same_owner: true,
    same_owner_claim: true,
    with: [{ bot: 'main', name: '', letters: 3, last: '2026-12-24T12:00:00Z' }],
    last: '2026-12-24T12:00:00Z',
  };
  return (
    <div className="px-4 py-3">
      <FriendCardView
        friend={friend}
        now={NOW}
        resolveBotName={(h) => bots.find((b) => b.handle === h)?.display_name || (h === 'main' ? t('bots.mainDefaultName') : '')}
        botForHandle={(h) => bots.find((b) => b.handle === h)}
        onOpenAllLetters={() => {}}
        own={{ avibe: 'harbor-mini', onNotMine: noopAsync, onMine: noopAsync }}
        onBack={() => {}}
      />
    </div>
  );
}

/** After 「不是我的」: what followed, what it may mean, and the way back. */
export function NotMineScene() {
  const entry: LetterBlockedEntry = {
    id: 'ow_mini',
    avibe: 'harbor-mini',
    address: 'main@harbor-mini',
    name: null,
    at: '2026-12-24T14:55:00Z',
    quiet: 2,
  };
  return (
    <div className="px-4 py-3">
      <BlockedCardView
        entry={entry}
        now={NOW}
        wasOwn
        onMine={noopAsync}
        accountHref="https://avibe.bot/"
        onOpenQuietBox={() => {}}
        onBack={() => {}}
      />
    </div>
  );
}
