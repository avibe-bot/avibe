// 现场, the summary: one sheet of glass at the top of the Inbox, where the to-do rows were. It is the board
// shrunk: the five counts are the five columns; each Bot has a strip (avatar, its one sentence, its Sessions
// as wordless dots under the counts); a Session that has stopped for the reader, or is stuck, gets one line
// of text. The bottom strip is the handle: a tap opens the board, and on a phone a drag down does. A Session
// has no avatar; only a Bot does.
// How the summary grows into the board: docs/plans/2026-12-20-live-board.md §7.
// The two Chinese frames are approved by the owner; the quiet state and English are drawn to the same rules
// and he has not seen them.
import { frames, type FrameSpec } from '../../frame';
import { Glance } from '../../kit/board/glance';
import { lanes, quietLanes } from '../../kit/board/sessions';

import { D, desktopInbox, DRAFT, DRAFT_P, P, phoneInbox } from './fixtures';

const alone = (width: string, node: React.ReactNode) => () => <div className={`page-glow-console h-full ${width}`}>{node}</div>;

const designFrames: FrameSpec[] = frames([
  { ...D, name: 'desktop', title: '摘要 · 桌面 · 收件箱顶上：五个数、每位伙伴一条、等你和卡住的各一行字、底下是把手', render: desktopInbox(<Glance lanes={lanes()} />) },
  { ...P, name: 'phone', title: '摘要 · 手机 · 同一张：数字一排，点阵对着数字，一行字写成两行', render: phoneInbox(<Glance lanes={lanes()} phone />) },
  { ...DRAFT, name: 'desktop-quiet', title: '摘要 · 桌面 · 没有人等你、没有卡住的：两个 0 退成灰，不多写一个字', render: desktopInbox(<Glance lanes={quietLanes()} />) },
  { ...DRAFT_P, name: 'phone-quiet', title: '摘要 · 手机 · 没有人等你', render: phoneInbox(<Glance lanes={quietLanes()} phone />) },
  { ...DRAFT, height: 640, name: 'desktop-en', title: '摘要 · 桌面 · 英文（只为看版式；「现场」的英文未定，Board 是占位）', render: alone('px-12 py-10', <Glance lanes={lanes('en')} lang="en" className="mx-auto max-w-5xl" />) },
  { ...DRAFT_P, name: 'phone-en', title: '摘要 · 手机 · 英文：一行字折成两到三行', render: alone('px-3.5 py-4', <Glance lanes={lanes('en')} lang="en" phone />) },
]);

export default designFrames;
