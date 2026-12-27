// Scenes for `mail.design.tsx`: 「邮件」, the list of letters behind 通讯录, on made-up letters that look like a
// working week: friends' Avibes beside ordinary mail, what our partners sent, a stranger, a code mail, an advert.
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { LetterPaper } from '@/components/workbench/contacts/LetterPaper';
import { LettersListView, type LetterRow, type LettersListViewProps, type LettersTab } from '@/components/workbench/contacts/LettersListView';
import type { BotAvatar } from '@/lib/bots';

import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';

const MIN = 60_000;
const HOUR = 60 * MIN;
const DAY = 24 * HOUR;
const ago = (ms: number) => new Date(DESIGN_NOW - ms).toISOString();

type Who = LetterRow['who'];
const MAIN = { bot: 'main', name: '歪比', avatar: { kind: 'mascot' } as BotAvatar };
const PM = { bot: 'pm', name: '产品经理', avatar: { kind: 'emoji', emoji: '🧭', hue: 42 } as BotAvatar };
const CSO = { bot: 'cso', name: '首席安全官', avatar: { kind: 'emoji', emoji: '🛡️', hue: 200 } as BotAvatar };
const MIA: Who = { kind: 'friend', id: 'frd_mia', name: 'Mia', address: 'mia@studio-mia' };
const HANG: Who = { kind: 'friend', id: 'frd_hang', name: '周航', address: 'hang@zhou-home' };
const CHEN: Who = { kind: 'person', id: 'frd_chen', name: '陈律师', address: 'chen@hengxin-law.example' };
const LIN: Who = { kind: 'person', id: 'frd_lin', name: '林晓', address: 'linxiao@northwind-studio.example' };
const GIT: Who = { kind: 'person', id: 'frd_git', name: 'GitHub', address: 'notifications@github.example' };
const SHU: Who = { kind: 'stranger', id: null, name: '阿树', address: 'shu@tree-lab' };
const NOTION: Who = { kind: 'address', id: null, name: 'Notion', address: 'no-reply@mail.notion.example' };
const SHOP: Who = { kind: 'address', id: null, name: '悦购商城', address: 'promo@yuegou-deals.example' };
const PRIZE: Who = { kind: 'address', id: null, name: null, address: 'winner-notice@lucky-draw.example' };

let count = 0;
const letter = (who: Who, partner: LetterRow['partner'], mine: boolean, age: number, title: string, first: string, extra: Partial<LetterRow> = {}): LetterRow => ({
  id: `ltr_${(count += 1)}`,
  at: ago(age),
  mine,
  who,
  partner,
  title,
  first,
  files: 0,
  read: true,
  state: mine ? 'taken' : null,
  reason: null,
  ...extra,
});

const ALL: LetterRow[] = [
  letter(MIA, MAIN, false, 2 * MIN, '', '周五的演示我这边准备好了。你们那台要不要提前连一下？我下午三点以后都在。', { read: false }),
  letter(MIA, MAIN, true, 58 * MIN, '', '好，周五两点先连一次。我把议程发你，一共三项。'),
  letter(CHEN, PM, false, 3 * HOUR, '服务协议修订稿（第三版）', '附件是修订稿和批注对照表，第 4.2 条的责任上限按上次电话里说的改了。', { files: 2 }),
  letter(HANG, MAIN, true, 4 * HOUR, '', '上次说的那份报价单我整理好了，一共三档。', { state: 'noMailbox' }),
  letter(SHU, MAIN, false, 5 * HOUR, '', '你好，我是做语音输入法的。看到你们的更新说明，想问问延迟是怎么测的。', { reason: 'avibe', read: false }),
  letter(NOTION, PM, false, 6 * HOUR, '你的登录验证码是 482 913', '这个验证码 10 分钟内有效。如果不是你本人在登录，请忽略这封邮件。', { reason: 'outside' }),
  letter(CHEN, PM, true, 20 * HOUR, 'Re: 服务协议修订稿（第二版）', '收到。7.1 条的通知期限想从 30 天改成 15 天，理由写在批注里。', { state: null }),
  letter(LIN, PM, false, DAY + 2 * HOUR, '关于下个季度合作范围、排期、验收标准以及付款节点的几点想法（请在周三例会前看完）', '先说结论：范围不变，排期顺延两周。'),
  letter(GIT, CSO, false, DAY + 5 * HOUR, '[avibe] Run failed: lint (master)', 'The run of lint on master failed. View the results in the Actions tab.'),
  letter(HANG, CSO, true, 2 * DAY, '', '权限表我核过了，只有两处要收。明天把清单发你。', { state: 'waiting' }),
  letter(HANG, MAIN, false, 3 * DAY, '', '报价单的事不急，下周再看也行。'),
  letter(MIA, MAIN, false, 16 * DAY, '', '第一次连上了！以后有事就这样写信。'),
];
const STRANGERS: LetterRow[] = [
  ALL[4],
  ALL[5],
  letter({ kind: 'stranger', id: null, name: '周航', address: 'hang@zhou-home' }, MAIN, false, 2 * DAY, '', '我换了一台电脑，之前的信还在吗？', { reason: 'new_key' }),
];
const JUNK: LetterRow[] = [
  letter(SHOP, MAIN, false, 40 * MIN, '年终最后 6 小时！全场 3 折起，满 300 再减 50', '点击领取你的专属优惠券，仅限今天。', { reason: 'advertising' }),
  letter(PRIZE, PM, false, 9 * HOUR, '恭喜！您的账户已中奖，请在 24 小时内确认', '为保证奖金安全到账，请回复您的姓名、身份证号和银行卡号。', { reason: 'scam', files: 1 }),
  letter({ kind: 'address', id: null, name: '老唐', address: 'tang@old-partner.example' }, MAIN, false, 4 * DAY, '还在吗', '上次的事想再跟你聊聊。', { reason: 'blocked' }),
];

const noop = () => undefined;

export type MailCase = 'all' | 'strangers' | 'junk' | 'friend' | 'partner' | 'one' | 'empty' | 'many' | 'loading' | 'failed' | 'stale';

function useList(which: MailCase, open: boolean): { props: LettersListViewProps; opened: LetterRow | null } {
  const tab: LettersTab = which === 'strangers' || which === 'junk' ? which : 'all';
  const rows =
    which === 'strangers' ? STRANGERS
    : which === 'junk' ? JUNK
    : which === 'friend' ? ALL.filter((each) => each.who === MIA)
    : which === 'partner' ? ALL.filter((each) => each.partner === MAIN && each.who.kind !== 'stranger')
    : which === 'one' ? ALL.slice(0, 1)
    : which === 'empty' || which === 'loading' || which === 'failed' ? []
    : ALL;
  const opened = open ? rows[2] ?? rows[0] ?? null : null;
  return {
    opened,
    props: {
      tab,
      counts: { strangers: STRANGERS.length, junk: JUNK.length },
      onTab: noop,
      narrowed: which === 'friend' ? { kind: 'friend', name: 'Mia' } : which === 'partner' ? { kind: 'partner', name: '歪比' } : null,
      onClearNarrowed: noop,
      rows,
      hasMore: which === 'many',
      loadingMore: false,
      onMore: noop,
      loading: which === 'loading',
      error: which === 'failed' ? '暂时读不到邮件，稍后再试。' : null,
      refreshError: which === 'stale' ? '没有读到更新的，下面是刚才的。' : null,
      onRetry: noop,
      now: DESIGN_NOW,
      onOpen: noop,
      selectedId: opened?.id ?? null,
      backTo: '/contacts',
      backLabel: which === 'friend' ? 'Mia' : which === 'partner' ? '歪比' : null,
    },
  };
}

/** The open letter as the page shows it today, on the same made-up letter the row stands for. */
function Opened({ row }: { row: LetterRow }) {
  const { t } = useTranslation();
  const other = row.who.name ?? row.who.address;
  const paper: ReactNode = (
    <LetterPaper
      address={row.mine ? `${row.partner.bot}@my-avibe` : row.who.address}
      time="3 小时前"
      to={row.mine ? other : row.partner.name}
      facts={row.who.kind === 'person' ? t('contacts.mailFriends.exchanged.fromOutside', { domain: row.who.address.split('@').pop() ?? '' }) : t('contacts.mailFriends.exchanged.fromFriend')}
      subject={row.title}
      text={`${row.first}\n\n另外两处小改动我也标出来了，都在批注里。你看完以后回我一句就行，不用逐条答。`}
      attachments={row.files > 0 ? { files: [{ name: '服务协议-修订稿-v3.docx', size: 482_113 }, { name: '批注对照表.pdf', size: 1_204_877 }], missing: [], moreMissing: 0, cut: false } : undefined}
      more={0}
    />
  );
  return <div className="flex w-full flex-col gap-4">{paper}</div>;
}

/** 「邮件」 on a phone: the list, or the letter that was opened from it. */
export function MailPhoneScene({ which, open = false }: { which: MailCase; open?: boolean }) {
  const { props, opened } = useList(which, open);
  return <LettersListView {...props} detail={opened ? <Opened row={opened} /> : null} />;
}

/** 「邮件」 in the window: the list on the left and the open letter on the right. */
export function MailDeskScene({ which, open = true }: { which: MailCase; open?: boolean }) {
  const { props, opened } = useList(which, open);
  return <DesktopScreen page={<LettersListView {...props} detail={opened ? <Opened row={opened} /> : null} />} />;
}
