// 现场, the full decision card: something the reader has to decide, as a small form that carries its own
// background. Two panes on a desktop (read: 现在 / 为什么要你定 / 不定会怎样, attachments, 问它一句; answer: one
// question open at a time, an answered one folds to a line); a bottom sheet on a phone that opens one part
// at a time. 「问它一句」 is the card's room with the asking Session: 已送达, then 它忙完这一步就答, then the
// answer stays on the card.
// NOT IN THE FLOW NOW. The owner approved this card on 2026-12-19. On 2026-12-20 an ask became a message with
// an envelope, and a row of the 找你 list opens the message itself (board/list), so nothing opens this card;
// he accepted that. The frames are kept as drawn, as proposals, for when a message carries several
// questions. Do not build from them.
import reportPhone from '../../assets/show-page-dashboard-phone-zh.svg';
import reportDetail from '../../assets/show-page-funnel.svg';
import reportTrend from '../../assets/weekly-messages-chart.svg';
import { frames, type FrameSpec } from '../../frame';
import { asks } from '../../kit/board/asks';
import { askPresets, weekly, weeklyAsk } from '../../kit/board/cases';
import { DecisionSheet, DecisionSheetPhone, type SheetView, type Shot } from '../../kit/board/decision';
import { Glance } from '../../kit/board/glance';
import { lanes } from '../../kit/board/sessions';

import { desktopInbox, DRAFT, DRAFT_P, overDesktop, overPhone, phoneInbox } from './fixtures';

const desktop = (over?: React.ReactNode) => desktopInbox(<Glance lanes={lanes()} asks={asks()} />, over);
const phone = (over?: React.ReactNode) => phoneInbox(<Glance lanes={lanes()} asks={asks()} phone />, over);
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

const designFrames: FrameSpec[] = frames([
  { ...DRAFT, name: 'desktop-1-brief', title: '决策卡 · 完整档 · 桌面 · ① 打开：左边是写给「没看过前文的人」的背景和附件，右边是三道题', render: desktop(card({ open: 'ship' })) },
  { ...DRAFT, name: 'desktop-2-ask', title: '决策卡 · 完整档 · 桌面 · ②「问它一句」：问题进它的会话，答案留在卡上', render: desktop(card({ open: 'ship', ask: asked })) },
  { ...DRAFT, name: 'desktop-3a-answer', title: '决策卡 · 完整档 · 桌面 · ③ 一题一题答：第一题收成一行，第二题选了加长版并改了一句', render: desktop(card({ open: 'copy', ask: asked, answers: { ship: 'in', copy: 'long' }, rewrite })) },
  { ...DRAFT, name: 'desktop-3b-review', title: '决策卡 · 完整档 · 桌面 · ③ 三题都答了：右边就是要交出去的三行，可以再改', render: desktop(card({ open: null, ask: asked, answers: all, rewrite })) },
  { ...DRAFT_P, name: 'phone-1-brief', title: '决策卡 · 完整档 · 手机 · ① 打开：先是背景，三道题收在下面', render: phone(sheet({ open: 'brief' })) },
  { ...DRAFT_P, name: 'phone-2a-sent', title: '决策卡 · 完整档 · 手机 · ②「问它一句」：发出后写「已送达」，它正忙就写「忙完这一步就答」', render: phone(sheet({ open: 'brief', ask: sent })), click: ['[data-ask-input]'] },
  { ...DRAFT_P, name: 'phone-2b-answered', title: '决策卡 · 完整档 · 手机 · ② 它答了：答案留在卡上', render: phone(sheet({ open: 'brief', ask: asked })), click: ['[data-ask-input]'] },
  { ...DRAFT_P, name: 'phone-3a-answer', title: '决策卡 · 完整档 · 手机 · ③ 一题一题答：答完的收成一行，下一题自己展开', render: phone(sheet({ open: 'copy', ask: asked, answers: { ship: 'in', copy: 'long' }, rewrite })) },
  { ...DRAFT_P, name: 'phone-3b-voice', title: '决策卡 · 完整档 · 手机 · ③ 第三题用自己的话（语音）答', render: phone(sheet({ open: 'where', ask: asked, answers: { ship: 'in', copy: 'long', where: { own: '先只给所有者，成员的以后再说。', voice: '0:04' } }, rewrite })) },
]);

export default designFrames;
