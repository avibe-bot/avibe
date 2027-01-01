// 通讯录, and 「不提醒的信」 (kit/contacts).
// A page of its own for everybody a person's Avibe knows, as on a phone: his partners, his other Avibes,
// other people's. `vibe who` prints the same for an Agent, in the same order. One reaches it from the 伙伴
// title on the Workbench, so it needs no new main entry; the frames stand on the Workbench's route, which
// keeps that tab lit.
// The book says who someone is, never what he may do. It decides one thing: a letter from someone who is not
// in it follows the one choice at the page's end, 照常提醒 or 不提醒. What is not announced (a stranger's
// letter under 不提醒, a blocked sender's, a partner's own muted ones) waits 30 days in one box, each sender
// with why it lies there and its one way out. An answer to a letter a partner wrote always comes through.
// He adds an entry by hand, and a partner may add one too; the entry says who did.
//   first          the first opening: his partners, nobody outside yet, the two rows
//   off            letters are switched off: his partners and one sentence
//   cases          in use: partners, his other Avibe, other people (one blocked), the gate on 不提醒
//   way-in         how one gets there: 「通讯录 ›」 at the end of the 伙伴 title
//   gate           the one choice, with what holds under both answers
//   quiet          the box: three senders, three reasons
//   quiet-letter   one letter in it: nobody asked for it, so adding and blocking weigh the same
//   entry          someone outside: who it is, who of his writes with it, when; address, mail key, date
//   partner        a partner: what it is doing now (out of its closing slip) and what may interrupt it, in its
//                  own words, and whom outside it writes with. Where the second would come from is open: the
//                  command that wrote it, `vibe who set --when`, is gone since 2027-01-01
//   partner-first  a partner that has written nothing about itself yet
//   add            adding by hand
//   desktop        the list, with the opened entry beside it
// The same frames read in English with `--lang en`. The outside cases are those of mail/correspondent-check:
// this Avibe's release Bot writes with the QA Bot of `harbor`.
import type { ReactNode } from 'react';

import { ProjectsPage } from '@/components/workbench/ProjectsPage';

import { frames, type FrameSpec } from '../../frame';
import {
  AddAction,
  AddSheet,
  BookEntryAction,
  type Contact,
  ContactsBook,
  Entry,
  type Gate,
  GateSheet,
  PartnerEntry,
  QuietBox,
  QuietLetter,
  type QuietSender,
} from '../../kit/contacts';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { bot, type WorkbenchFixtures } from '../../shell/fixtures';
import { type Patch, PatchedScreen } from '../../shell/PatchedScreen';
import { teamFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

// ----- His partners -----

const main = bot('main', '', pick('你的第一联系人：商量、分派、跟进', 'Your first point of contact'), { kind: 'mascot' });
const release = bot('release', pick('发布负责人', 'Release lead'), pick('版本发布与验收', 'Releases and sign-off'), { kind: 'emoji', emoji: '🚀', hue: 262 });
const security = bot('cso', pick('首席安全官', 'Security lead'), pick('依赖与权限的安全审计，每周汇报', 'Security audits, a report every week'), { kind: 'emoji', emoji: '🛡️', hue: 200 });
const pm = bot('pm', pick('产品经理', 'Product manager'), pick('需求池整理与优先级', 'Keeps the backlog in order'), { kind: 'emoji', emoji: '🧭', hue: 42 });
const partners = [main, release, security, pm];
const OWN = 'alex';

// ----- The people outside -----

const HARBOR = pick('Harbor 的 QA', "Harbor's QA");
const BULK = pick('Bulk 推广', 'Bulk promotions');
const fiveMinutes = pick('5 分钟前', '5 min ago');

const harbor: Contact = { address: 'harbor', name: HARBOR, talks: { partner: release, when: fiveMinutes } };
const mini: Contact = { address: 'mini', name: pick('书房的 Mac mini', 'Mac mini in the study'), talks: { partner: main, when: pick('2 小时前', '2 h ago') } };
const bulk: Contact = { address: 'bulk', name: BULK, blocked: true };

const quiet: QuietSender[] = [
  { address: 'outreach@nimbus', to: release, count: 3, when: pick('9 小时前', '9 h ago'), why: 'stranger' },
  { address: 'deals@bulk', name: BULK, to: main, count: 20, when: pick('昨天', 'yesterday'), why: 'blocked' },
  { address: 'newsletter@harbor', to: release, count: 1, when: pick('2 天前', '2 days ago'), why: 'rule' },
];
const quietLetters = quiet.reduce((sum, sender) => sum + sender.count, 0);

type BookState = { mine?: Contact[]; others: Contact[]; gate: Gate; quiet: number };
const first: BookState = { others: [], gate: 'tell', quiet: 0 };
const cases: BookState = { mine: [mini], others: [harbor, bulk], gate: 'quiet', quiet: quietLetters };

// ----- The pages -----

const book = (state: BookState) => <ContactsBook partners={partners} ownAddress={OWN} {...state} />;

const harborEntry = (header: boolean) => (
  <Entry
    header={header}
    name={HARBOR}
    kind={pick('别人的 Avibe', "Someone else's Avibe")}
    note={pick('发布前帮我们验 Windows 安装包的团队。', 'The team that checks our Windows installer before a release.')}
    talks={[{ partner: release, with: 'qa@harbor', letters: 12, when: fiveMinutes }]}
    address="harbor"
    keyLine={pick('从 12 月 20 日第一次来往起没有变过', 'Unchanged since the first letter on Dec 20')}
    since={pick('12 月 20 日，你加的', 'Dec 20, by you')}
  />
);

const partnerEntry = (
  <PartnerEntry
    partner={release}
    doing={{
      line: pick('等 Harbor 的 QA 回信：候选版的 Windows 安装包验过就发。', "Waiting for Harbor's QA: the candidate ships once its Windows installer has passed."),
      when: fiveMinutes,
    }}
    interrupt={{
      line: pick('卡住了或者出了故障，马上找我；要我拿主意，等我做完手上这一步；别的晚点再说。', "Now if you're stuck or something broke, next if you need my decision, else later."),
      when: pick('12 月 24 日', 'Dec 24'),
    }}
    writes={[{ address: 'qa@harbor', name: HARBOR, letters: 12, when: fiveMinutes }]}
  />
);

const letter = (
  <QuietLetter
    from="outreach@nimbus"
    to={release}
    when={pick('9 小时前', '9 h ago')}
    facts={pick(
      '不在通讯录里，这是它的第一封信。地址经过验证；它的主人是谁，没有人担保。',
      'Not in your contacts, and this is its first letter. The address is verified; nobody vouches for who owns it.',
    )}
    subject={pick('合作机会', 'Working together')}
    body={pick(
      ['你好！我们帮助像你们这样的团队把发布流程自动化，想约个时间聊聊。', '方便的话回一封信，我把资料发过来。'],
      ['Hello! We help teams like yours automate their releases and would like to find a time to talk.', 'Write back if that suits you and I will send our material.'],
    )}
    count={3}
    daysLeft={29}
  />
);

// ----- Where the pages stand -----

const WORKBENCH = '/projects';
// No saved language, so the shell keeps the frame's (zh or en) rather than adopting zh.
const api = { ...(teamFixtures.api as Record<string, unknown>), '/api/config': { ...settingsConfig, language: undefined } };
const fixtures: WorkbenchFixtures = workbenchFixtures(api, {
  ...teamFixtures,
  bots: partners,
  botStatus: {},
  unreadBySession: {},
  inboxSessions: [],
});

const onPhone = (page: ReactNode, over?: ReactNode) => () => (
  <>
    {phoneShell(WORKBENCH, page)()}
    {over}
  </>
);

// The way in, at the end of the 伙伴 title: beside it on the phone's Workbench, and at the end of the small
// label in the desktop sidebar.
const strip = (root: HTMLElement) => root.querySelector('[data-bot-handle]')?.closest('section')?.firstElementChild ?? null;
const wayIn: Patch[] = [{ key: 'book', find: strip, place: 'append', node: <BookEntryAction /> }];
const sidebarWayIn: Patch[] = [{ key: 'book', find: strip, place: 'append', className: 'ml-auto flex', node: <BookEntryAction compact /> }];

const desktop = () => (
  <PatchedScreen patches={sidebarWayIn}>
    <DesktopScreen
      page={
        <div className="mx-auto flex h-full max-w-5xl flex-col gap-6">
          <div className="flex items-center justify-between gap-4">
            <h1 className="text-3xl font-bold leading-tight tracking-tight text-foreground">{pick('通讯录', 'Contacts')}</h1>
            <AddAction />
          </div>
          <div className="flex min-h-0 flex-1 gap-10">
            <div className="w-md shrink-0">
              <ContactsBook header={false} partners={partners} ownAddress={OWN} selected="harbor" {...cases} />
            </div>
            <div className="min-w-0 flex-1 rounded-2xl border border-edge bg-surface p-6 shadow-elevation-0">{harborEntry(false)}</div>
          </div>
        </div>
      }
    />
  </PatchedScreen>
);

const PHONE = { width: 390, height: 844 };
const phone = (name: string, title: string, status: FrameSpec['status'], render: () => ReactNode, height = PHONE.height): FrameSpec => ({
  name,
  title,
  width: PHONE.width,
  height,
  status,
  route: WORKBENCH,
  fixtures,
  render,
});

// `approved` are the four the owner said yes to on 2026-12-24; the rest wait for him.
const designFrames = frames([
  phone('first', '通讯录 · 第一次打开：你的伙伴，外面还没有人', 'proposed', onPhone(book(first))),
  phone('off', '通讯录 · 写信还没打开：伙伴，和一句话', 'proposed', onPhone(<ContactsBook partners={partners} ownAddress={OWN} lettersOff {...first} />)),
  phone('cases', '通讯录 · 伙伴、我的另一台、别人，最后两行', 'approved', onPhone(book(cases)), 1000),
  phone('way-in', '通讯录 · 从哪里进去：工作台「伙伴」标题右边', 'approved', () => (
    <PatchedScreen patches={wayIn}>{phoneShell(WORKBENCH, <ProjectsPage />)()}</PatchedScreen>
  )),
  phone('gate', '不在通讯录里的人来信 · 两个选择', 'approved', onPhone(book(first), <GateSheet gate="tell" />)),
  phone('quiet', '不提醒的信 · 每一行写着为什么在这里，和唯一的出路', 'approved', onPhone(<QuietBox senders={quiet} />)),
  phone('quiet-letter', '不提醒的信 · 其中一封：添加和拉黑一样轻', 'proposed', onPhone(letter)),
  phone('entry', '通讯录里的一位 · 是谁，谁在和它写信，什么时候', 'proposed', onPhone(harborEntry(true))),
  phone('partner', '通讯录里的伙伴 · 现在在做什么，什么事可以打断它，它自己写的', 'proposed', onPhone(partnerEntry), 900),
  phone('partner-first', '通讯录里的伙伴 · 它还什么都没写', 'proposed', onPhone(<PartnerEntry partner={main} writes={[]} />)),
  phone('add', '手动添加', 'proposed', onPhone(book(first), (
    <AddSheet address="harbor" name={HARBOR} found={pick('找到了：别人的 Avibe', "Found: someone else's Avibe")} ownAddress={OWN} />
  ))),
  { name: 'desktop', title: '通讯录 · 桌面：左边名单，右边打开的一位', width: 1440, height: 900, status: 'proposed', route: WORKBENCH, fixtures, render: desktop },
]);

export default designFrames;
