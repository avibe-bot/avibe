// 现场, the 「找你」 list: what one Bot has for the reader, each row a message with an envelope. It opens from
// 「还有 N 件」 on the Bot's strip in the summary and from 「N 件找你」 on its lane head on the board: a popover
// on a desktop, a bottom sheet on a phone.
// The rows are grouped by how pressing their author said they are, each group named once: 停着等, 今天, 不急;
// then the ones only worth a look (看一眼); last, the ones the reader has replied to and the author has not
// closed (你回过). A row: the subject, who raised it and when, the message's own buttons, and × to clear it.
// A row has three looks: open; replied to (the subject steps back, 「你 … 回过」 is the fact, the row stays);
// only worth a look (lighter; it closes when opened). After × the list's foot says what was cleared and
// offers 撤销.
// On a desktop the buttons sit beside the words; more than two, or long labels, go under them (`desktop-many`).
// A tap, a clear or an undo that did not go through is one line at the foot (`phone-failed`).
// The owner picked this list on 2026-12-20 on the phone stills: `phone` is approved. The desktop popover,
// the states after a tap and a clear, and English wait for his look.
import { frames, type FrameSpec } from '../../frame';
import { type Ask, asks, cleared, listed, manyButtons, replied } from '../../kit/board/asks';
import { LivePage } from '../../kit/board/board';
import type { BotKey } from '../../kit/board/cases';
import type { Lang } from '../../kit/board/copy';
import { Glance } from '../../kit/board/glance';
import { lanes } from '../../kit/board/sessions';
import { AsksList, AsksPopover, AsksSheet } from '../../kit/board/stack';
import { DesktopScreen } from '../../shell/DesktopScreen';

import { desktopInbox, DRAFT, DRAFT_P, P, phoneInbox } from './fixtures';

const of = (bot: BotKey, lang: Lang = 'zh') => ({ bot, name: lanes(lang).find((lane) => lane.bot === bot)!.name });
const list = (all: Ask[], bot: BotKey, phone: boolean, lang: Lang = 'zh', gone?: string) => <AsksList asks={listed(all, bot)} of={of(bot, lang)} cleared={gone} lang={lang} phone={phone} />;

// The summary behind the list always shows the same asks as the list.
const desktop = (all: Ask[], popover: React.ReactNode, lang: Lang = 'zh') => desktopInbox(<Glance lanes={lanes(lang, all)} asks={all} lang={lang} />, popover);
const phone = (all: Ask[], sheet: React.ReactNode, lang: Lang = 'zh') => phoneInbox(<Glance lanes={lanes(lang, all)} asks={all} lang={lang} phone />, <AsksSheet>{sheet}</AsksSheet>);

// The second Bot's list after the reader tapped 「删除」 on one row and cleared another: all five groups in
// one view, and the foot that offers to undo.
const WIPED = '权限收尾：这次做哪几步';
const after = cleared(replied(asks(), 'panel', '删除', '刚刚'), 'wrapup');

const designFrames: FrameSpec[] = frames([
  { ...DRAFT, height: 1120, name: 'desktop', title: '清单 · 桌面 · 点「还有 7 件」：这位伙伴找你的事，按停着等、今天、不急分段，然后是看一眼的、你回过的；有按钮的直接点，右边 × 清掉', render: desktop(asks(), <AsksPopover className="absolute right-46 top-88 z-40">{list(asks(), 'pm', false)}</AsksPopover>) },
  { ...P, name: 'phone', title: '清单 · 手机 · 同一张清单，底部弹层；一段的名字写在它那几行上面', render: phone(asks(), list(asks(), 'pm', true)) },
  { ...DRAFT, height: 1160, name: 'desktop-cleared', title: '清单 · 桌面 · 点过一个按钮、清掉一件之后：点过的那一行到了「你回过」，写着你点的是什么；底下一行说清掉了哪一件，可以撤销', render: desktop(after, <AsksPopover className="absolute right-46 top-136 z-40">{list(after, 'cso', false, 'zh', WIPED)}</AsksPopover>) },
  { ...DRAFT_P, height: 1240, name: 'phone-cleared', title: '清单 · 手机 · 点过一个按钮、清掉一件之后（画得比手机高，为了一眼看全五段和底下那一行）', render: phone(after, list(after, 'cso', true, 'zh', WIPED)) },
  {
    ...DRAFT,
    height: 1000,
    name: 'desktop-board',
    title: '清单 · 桌面 · 在现场里点泳道头上的「9 件找你」：同一张清单',
    render: () => (
      <div className="relative h-full">
        <DesktopScreen page={<LivePage lanes={lanes()} />} />
        <AsksPopover className="absolute right-14 top-40 z-40">{list(asks(), 'pm', false)}</AsksPopover>
      </div>
    ),
  },
  { ...DRAFT, height: 1120, name: 'desktop-en', title: '清单 · 桌面 · 英文（只为看版式）', render: desktop(asks('en'), <AsksPopover className="absolute right-46 top-88 z-40">{list(asks('en'), 'pm', false, 'en')}</AsksPopover>, 'en') },
  { ...DRAFT_P, name: 'phone-en', title: '清单 · 手机 · 英文：按钮放不下一行就折行', render: phone(asks('en'), list(asks('en'), 'pm', true, 'en'), 'en') },
  { ...DRAFT, name: 'desktop-many', title: '清单 · 桌面 · 按钮多于两个，或者字长：按钮落到那句话下面，和手机上一样；放得下的仍在右边', render: desktop(manyButtons(), <AsksPopover className="absolute right-46 top-72 z-40">{list(manyButtons(), 'pm', false)}</AsksPopover>) },
  { ...DRAFT, name: 'desktop-many-en', title: '清单 · 桌面 · 按钮落到下面 · 英文', render: desktop(manyButtons('en'), <AsksPopover className="absolute right-46 top-72 z-40">{list(manyButtons('en'), 'pm', false, 'en')}</AsksPopover>, 'en') },
  { ...DRAFT_P, name: 'phone-failed', title: '清单 · 手机 · 点的那一下没发出去：那一行回到原样，清单底下一行说出来', render: phone(asks(), <AsksList asks={listed(asks(), 'pm')} of={of('pm')} failed="answer" phone />) },
]);

export default designFrames;
