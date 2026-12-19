// 现场, the decision card in its two densities. Something the reader has to decide is a small form that
// carries its own background.
// Compact: one row in a Bot's 「找你」 list (a popover on a desktop, a bottom sheet on a phone; it opens from
// 「N 件找你」 on the Bot's strip in the summary, on its lane head, and above the composer in its conversation).
// The shape that leads a row is the question type: a circle picks one, a square picks several, a line is
// written, a fingerprint is a Passkey approval. An answered one folds to one line, 「已定」.
// Full: two panes on a desktop (read: 现在 / 为什么要你定 / 不定会怎样, attachments, 问它一句; answer: one
// question open at a time, an answered one folds to a line); a bottom sheet on a phone that opens one part
// at a time. 「问它一句」 is the card's room with the asking Session: 已送达, then 它忙完这一步就答, then the
// answer stays on the card.
// The full card is approved by the owner. The list opening under 「N 件找你」 and the 「已定」 row after
// submitting are proposals he has not seen.
import reportPhone from '../../assets/show-page-dashboard-phone-zh.svg';
import reportDetail from '../../assets/show-page-funnel.svg';
import reportTrend from '../../assets/weekly-messages-chart.svg';
import { frames, type FrameSpec } from '../../frame';
import { askPresets, signingKey, notes, reindex, reviewRounds, weekly, weeklyAsk } from '../../kit/board/cases';
import { DecisionSheet, DecisionSheetPhone, type SheetView, type Shot } from '../../kit/board/decision';
import { Glance } from '../../kit/board/glance';
import { answered, lanes } from '../../kit/board/sessions';
import { AsksList, AsksPopover, AsksSheet } from '../../kit/board/stack';

import { D, desktopInbox, DRAFT, DRAFT_P, overDesktop, overPhone, P, phoneInbox } from './fixtures';

type Settled = Record<string, { text: string; at: string }>;

// 产品经理 has 9 asks, 4 of them things to do by hand. The list shows the five most pressing.
const mine = [signingKey, weekly, notes, reindex, reviewRounds];
const list = (settled?: Settled) => <AsksList items={mine} total={settled ? 8 : 9} byHand={4} settled={settled} />;

const desktop = (over?: React.ReactNode, all = lanes()) => desktopInbox(<Glance lanes={all} />, over);
const phone = (over?: React.ReactNode, all = lanes()) => phoneInbox(<Glance lanes={all} phone />, over);
const after = answered(lanes(), 'pm');
// The popover hangs under 「9 件找你」 at the right end of 产品经理's strip.
const popover = (settled?: Settled) => <AsksPopover className="absolute right-46 top-70 z-40">{list(settled)}</AsksPopover>;
// The 「12 张截图」 attachment: three thumbnails on a desktop, two on a phone, the rest as 「+N」. The images
// are sample pages already under design/assets, standing in for screenshots.
const shots: Shot[] = [
  { src: reportDetail, label: '报告首屏' },
  { src: reportTrend, label: '每周趋势', crop: 'middle' },
  { src: reportPhone, label: '手机上' },
];
const card = (view: SheetView) => overDesktop(<DecisionSheet decision={weekly} view={view} shots={shots} moreShots={9} presets={askPresets} />);
const sheet = (view: SheetView) => overPhone(<DecisionSheetPhone decision={weekly} view={view} shots={shots.slice(0, 2)} moreShots={10} presets={askPresets} />);

const asked = { q: weeklyAsk.q, a: weeklyAsk.a };
const sent = { q: weeklyAsk.q, busy: true };
const rewrite = { copy: { text: weekly.questions[1].options![1].quote!, added: '可随时在这里关闭。' } };
const all = { ship: 'in', copy: 'long', where: 'owner' };
const settled: Settled = { weekly: { text: '进 2.5、默认关闭 · 加长版（你加了一句）· 只有所有者', at: '刚刚' } };

const designFrames: FrameSpec[] = frames([
  { ...DRAFT, name: 'list-desktop', title: '决策卡 · 紧凑档 · 桌面 · 点「9 件找你」：这位伙伴的清单，一行一件，行首的形状是题型；两个短选项的题直接在行上答', render: desktop(popover()) },
  { ...DRAFT_P, name: 'list-phone', title: '决策卡 · 紧凑档 · 手机 · 同一张清单，底部弹层', render: phone(<AsksSheet>{list()}</AsksSheet>) },
  { ...D, name: 'desktop-1-brief', title: '决策卡 · 完整档 · 桌面 · ① 打开：左边是写给「没看过前文的人」的背景和附件，右边是三道题', render: desktop(card({ open: 'ship' })) },
  { ...D, name: 'desktop-2-ask', title: '决策卡 · 完整档 · 桌面 · ②「问它一句」：问题进它的会话，答案留在卡上', render: desktop(card({ open: 'ship', ask: asked })) },
  { ...D, name: 'desktop-3a-answer', title: '决策卡 · 完整档 · 桌面 · ③ 一题一题答：第一题收成一行，第二题选了加长版并改了一句', render: desktop(card({ open: 'copy', ask: asked, answers: { ship: 'in', copy: 'long' }, rewrite })) },
  { ...D, name: 'desktop-3b-review', title: '决策卡 · 完整档 · 桌面 · ③ 三题都答了：右边就是要交出去的三行，可以再改', render: desktop(card({ open: null, ask: asked, answers: all, rewrite })) },
  { ...DRAFT, name: 'desktop-4-settled', title: '决策卡 · 桌面 · ④ 提交后：清单里这一条收成一行「已定」，数字少一', render: desktop(popover(settled), after) },
  { ...P, name: 'phone-1-brief', title: '决策卡 · 完整档 · 手机 · ① 打开：先是背景，三道题收在下面', render: phone(sheet({ open: 'brief' })) },
  { ...P, name: 'phone-2a-sent', title: '决策卡 · 完整档 · 手机 · ②「问它一句」：发出后写「已送达」，它正忙就写「忙完这一步就答」', render: phone(sheet({ open: 'brief', ask: sent })), click: ['[data-ask-input]'] },
  { ...P, name: 'phone-2b-answered', title: '决策卡 · 完整档 · 手机 · ② 它答了：答案留在卡上', render: phone(sheet({ open: 'brief', ask: asked })), click: ['[data-ask-input]'] },
  { ...P, name: 'phone-3a-answer', title: '决策卡 · 完整档 · 手机 · ③ 一题一题答：答完的收成一行，下一题自己展开', render: phone(sheet({ open: 'copy', ask: asked, answers: { ship: 'in', copy: 'long' }, rewrite })) },
  { ...P, name: 'phone-3b-voice', title: '决策卡 · 完整档 · 手机 · ③ 第三题用自己的话（语音）答', render: phone(sheet({ open: 'where', ask: asked, answers: { ship: 'in', copy: 'long', where: { own: '先只给所有者，成员的以后再说。', voice: '0:04' } }, rewrite })) },
  { ...DRAFT_P, name: 'phone-4-settled', title: '决策卡 · 手机 · ④ 提交后：收成一行「已定」', render: phone(<AsksSheet>{list(settled)}</AsksSheet>, after) },
]);

export default designFrames;
