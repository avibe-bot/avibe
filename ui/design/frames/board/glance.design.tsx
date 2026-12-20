// 现场, the summary: one sheet of glass at the top of the Inbox, where the to-do rows were. The head is the
// name alone. Each Bot has one strip: its face and name, its one sentence, its Sessions as one row of wordless
// dots in the board's column order; under them its asks, the two most pressing, one line each, and then
// 「还有 N 件」, which opens that Bot's list (board/list). The bottom strip is the handle: a tap opens the
// board, and on a phone a drag down does. A Session has no avatar; only a Bot does.
// One concept, 找你: a line of words is an ask and nothing else; the dots say work only; a Session that has
// stopped for the reader is a waiting one whose dot is warm.
// How the summary grows into the board: docs/plans/2026-12-20-live-board.md §7.
// The owner picked this form on 2026-12-20 (新 1) on the phone still of the busy day: that frame is approved.
// So is the phone on a day with nothing for him, which he approved the same day in the form before and which
// draws the same in this one, and so are the three desktop days, which he approved that evening on these
// frames. The phone on a normal day and English wait for his look; 「现场」 has no English name yet.
import { frames, type FrameSpec } from '../../frame';
import { asks, normalAsks } from '../../kit/board/asks';
import { Glance } from '../../kit/board/glance';
import { lanes, normalLanes, quietLanes } from '../../kit/board/sessions';

import { D, desktopInbox, DRAFT, DRAFT_P, P, phoneInbox } from './fixtures';

const alone = (width: string, node: React.ReactNode) => () => <div className={`page-glow-console h-full ${width}`}>{node}</div>;

const designFrames: FrameSpec[] = frames([
  { ...D, name: 'desktop', title: '摘要 · 桌面 · 忙的一天：每位伙伴一行（那一句话、一排点），下面是它找你的事，最急的两件，然后「还有 N 件」；底下是把手', render: desktopInbox(<Glance lanes={lanes()} asks={asks()} />) },
  { ...P, name: 'phone', title: '摘要 · 手机 · 忙的一天：名字、那一句话、一排点，然后它找你的两件和「还有 N 件」', render: phoneInbox(<Glance lanes={lanes()} asks={asks()} phone />) },
  { ...D, name: 'desktop-normal', title: '摘要 · 桌面 · 平常的一天：一位伙伴三件（一件停着等），另一位只有一件不急的和一条看一眼', render: desktopInbox(<Glance lanes={normalLanes()} asks={normalAsks()} />) },
  { ...DRAFT_P, name: 'phone-normal', title: '摘要 · 手机 · 平常的一天', render: phoneInbox(<Glance lanes={normalLanes()} asks={normalAsks()} phone />) },
  { ...D, name: 'desktop-quiet', title: '摘要 · 桌面 · 没有事找你：顶上说一句，一行字都没有', render: desktopInbox(<Glance lanes={quietLanes()} asks={[]} />) },
  { ...P, name: 'phone-quiet', title: '摘要 · 手机 · 没有事找你', render: phoneInbox(<Glance lanes={quietLanes()} asks={[]} phone />) },
  { ...DRAFT, height: 620, name: 'desktop-en', title: '摘要 · 桌面 · 英文（只为看版式；「现场」的英文未定，Board 是占位）', render: alone('px-12 py-10', <Glance lanes={lanes('en')} asks={asks('en')} lang="en" className="mx-auto max-w-5xl" />) },
  { ...DRAFT_P, name: 'phone-en', title: '摘要 · 手机 · 英文：一行字最多折成两行', render: alone('px-3.5 py-4', <Glance lanes={lanes('en')} asks={asks('en')} lang="en" phone />) },
]);

export default designFrames;
