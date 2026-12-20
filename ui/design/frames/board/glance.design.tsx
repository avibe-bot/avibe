// 现场, the summary: one sheet of glass at the top of the Inbox, where the to-do rows were. The head is the
// name alone. Each Bot has one strip: its face and name, its one sentence, its Sessions as one row of wordless
// dots in the board's column order, and 「N 件找你」, the only number on the sheet. A Session that has stopped
// for the reader, or is stuck, gets one line of text under its Bot. The bottom strip is the handle: a tap
// opens the board, and on a phone a drag down does. A Session has no avatar; only a Bot does.
// How the summary grows into the board: docs/plans/2026-12-20-live-board.md §7.
// The owner picked this form on 2026-12-20 (fewer numbers than the first one, which showed the five column
// counts in the head), on phone stills of the busy day and the quiet day: those two frames are approved. The
// desktop frames, the normal day and English are drawn to the same rules and wait for his look; 「现场」 has
// no English name yet.
import { frames, type FrameSpec } from '../../frame';
import { Glance } from '../../kit/board/glance';
import { lanes, normalLanes, quietLanes } from '../../kit/board/sessions';

import { desktopInbox, DRAFT, DRAFT_P, P, phoneInbox } from './fixtures';

const alone = (width: string, node: React.ReactNode) => () => <div className={`page-glow-console h-full ${width}`}>{node}</div>;

const designFrames: FrameSpec[] = frames([
  { ...DRAFT, name: 'desktop', title: '摘要 · 桌面 · 忙的一天：每位伙伴一行（那一句话、一排点、几件找你），等你和卡住的各一行字，底下是把手；没有列数', render: desktopInbox(<Glance lanes={lanes()} />) },
  { ...P, name: 'phone', title: '摘要 · 手机 · 忙的一天：名字和几件找你一行，那一句话一行，一排点，一行字写成两行', render: phoneInbox(<Glance lanes={lanes()} phone />) },
  { ...DRAFT, name: 'desktop-normal', title: '摘要 · 桌面 · 平常的一天：一件等你，没有卡住的；第二位伙伴只剩它自己那一行', render: desktopInbox(<Glance lanes={normalLanes()} />) },
  { ...DRAFT_P, name: 'phone-normal', title: '摘要 · 手机 · 平常的一天', render: phoneInbox(<Glance lanes={normalLanes()} phone />) },
  { ...DRAFT, name: 'desktop-quiet', title: '摘要 · 桌面 · 没有事找你：顶上说一句，整张上没有一个数', render: desktopInbox(<Glance lanes={quietLanes()} />) },
  { ...P, name: 'phone-quiet', title: '摘要 · 手机 · 没有事找你', render: phoneInbox(<Glance lanes={quietLanes()} phone />) },
  { ...DRAFT, height: 440, name: 'desktop-en', title: '摘要 · 桌面 · 英文（只为看版式；「现场」的英文未定，Board 是占位）：那一句话放不下就在句尾省略', render: alone('px-12 py-10', <Glance lanes={lanes('en')} lang="en" className="mx-auto max-w-5xl" />) },
  { ...DRAFT_P, name: 'phone-en', title: '摘要 · 手机 · 英文：一行字折成两到三行', render: alone('px-3.5 py-4', <Glance lanes={lanes('en')} lang="en" phone />) },
]);

export default designFrames;
