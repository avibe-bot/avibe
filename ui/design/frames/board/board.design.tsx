// 现场, opened: columns are states (等你 | 卡住 | 推进中 | 等待中 | 今天完成), lanes are Bots, a card is a
// Session. A card changes column when its Session's own self-description changes; nothing is dragged and
// nothing is created. Opened, it takes over the page, and the glass handle at the bottom centre closes it.
// On a phone the strip at the top is the whole board in small, with one column at a time under it and the
// next one showing its edge.
// The swipe, the expansion's numbers and where glass may blur: docs/plans/2026-12-20-live-board.md.
// The English frames are proposals the owner has not seen.
import { frames, type FrameSpec } from '../../frame';
import { BoardPhone, LivePage } from '../../kit/board/board';
import { signingKey } from '../../kit/board/cases';
import type { Lang } from '../../kit/board/copy';
import { DecisionRow } from '../../kit/board/decision';
import { SessionPanel } from '../../kit/board/panel';
import { digests, lanes } from '../../kit/board/sessions';
import { DesktopScreen } from '../../shell/DesktopScreen';

import { D, DRAFT, DRAFT_P, P } from './fixtures';

const open = (lang: Lang, form: 'side' | 'sheet', className: string) => {
  const lane = lanes(lang)[0];
  const session = lane.sessions.find((s) => s.id === 'signing')!;
  return (
    <SessionPanel session={session} lane={lane} digest={digests.signing[lang]} lang={lang} form={form} className={className}>
      {lang === 'zh' && <DecisionRow decision={signingKey} grouped stacked />}
    </SessionPanel>
  );
};

const desktop = (selected?: string) => () => <DesktopScreen page={<LivePage lanes={lanes()} selected={selected} panel={selected && open('zh', 'side', 'w-full')} />} />;
// On a phone the opened board is the whole screen: it covers the brand header and the tab bar.
const phone = (node: React.ReactNode, overlay?: React.ReactNode) => () => (
  <div className="page-glow-console relative h-full overflow-hidden text-foreground">
    {node}
    {overlay}
  </div>
);
// The sheet moves, so it does not blur; the still layer behind it does.
const sheet = <div className="absolute inset-0 z-50 flex items-end bg-background/45 backdrop-blur-lg backdrop-saturate-150">{open('zh', 'sheet', 'max-h-5/6 w-full')}</div>;

const B = { ...D, height: 1000 };

const designFrames: FrameSpec[] = frames([
  { ...B, name: 'desktop', title: '现场 · 桌面 · 列头是浮着的一条玻璃，泳道从它底下滚过；退后的两列每条泳道最多 5 张，其余收成「还有 N」', render: desktop() },
  { ...B, name: 'desktop-open', title: '现场 · 桌面 · 点开等你的那张：右边一块玻璃面板，它停在哪、它问你的那一条、问它一句、去它的对话；卡上一圈薄荷色的线', render: desktop('signing') },
  { ...DRAFT, height: 1000, name: 'desktop-en', title: '现场 · 桌面 · 英文：大卡的标题最多两行，时间让位', render: () => <div className="page-glow-console h-full overflow-hidden px-10 py-8 text-foreground"><LivePage lanes={lanes('en')} lang="en" /></div> },
  { ...P, name: 'phone', title: '现场 · 手机 · 顶上一条是整块板（五个数和点），下面是「等你」这一列，右边露出下一列', render: phone(<BoardPhone lanes={lanes()} picked="you" />) },
  { ...P, name: 'phone-wait', title: '现场 · 手机 · 滑到「等待中」：每张卡两行，写它在等谁', render: phone(<BoardPhone lanes={lanes()} picked="wait" />) },
  { ...P, name: 'phone-open', title: '现场 · 手机 · 点开一张卡：底部弹层里是同一块面板；弹层不带模糊，模糊在它后面那一屏', render: phone(<BoardPhone lanes={lanes()} picked="you" selected="signing" />, sheet) },
  { ...DRAFT_P, name: 'phone-en', title: '现场 · 手机 · 英文：列名每格约 54 px，8 个字母舒服，9 到 10 个贴边', render: phone(<BoardPhone lanes={lanes('en')} lang="en" picked="you" />) },
]);

export default designFrames;
