// 现场, the decision card's other question types: the same card, the same shapes.
// Pick several (squares) and write (a line, may be left empty): which items an announcement lists.
// Approve with Passkey (fingerprint): a Vault change asked by a dispatched Session. The head says which Bot
// dispatched whom; the Passkey signs one thing, written as from -> to; 批准 and 不改 stay at the bottom.
// All proposals: the owner has not seen this set, and the card has no way in at present (see
// decision.design.tsx). Do not build from them.
import { frames, type FrameSpec } from '../../frame';
import { asks } from '../../kit/board/asks';
import { askPresets, type Decision, notes, signingKey } from '../../kit/board/cases';
import { DecisionSheet, DecisionSheetPhone, type SheetView } from '../../kit/board/decision';
import { Glance } from '../../kit/board/glance';
import { lanes } from '../../kit/board/sessions';

import { desktopInbox, DRAFT, DRAFT_P, overDesktop, overPhone, phoneInbox } from './fixtures';

const desktop = (decision: Decision, view: SheetView) => desktopInbox(<Glance lanes={lanes()} asks={asks()} />, overDesktop(<DecisionSheet decision={decision} view={view} presets={askPresets} />));
const phone = (decision: Decision, view: SheetView) => phoneInbox(<Glance lanes={lanes()} asks={asks()} phone />, overPhone(<DecisionSheetPhone decision={decision} view={view} presets={askPresets} />));

const four = ['export', 'search', 'themes', 'share'];

const designFrames: FrameSpec[] = frames([
  { ...DRAFT, name: 'desktop-many', title: '题型 · 桌面 · 多选：七项里勾几项，方框就是多选', render: desktop(notes, { open: 'items', answers: { items: four } }) },
  { ...DRAFT, name: 'desktop-text', title: '题型 · 桌面 · 填空：一句自己的话，可以说、可以不填；多选那题收成一行', render: desktop(notes, { open: 'more', answers: { items: four } }) },
  { ...DRAFT_P, name: 'phone-many', title: '题型 · 手机 · 多选', render: phone(notes, { open: 'items', answers: { items: four } }) },
  { ...DRAFT_P, name: 'phone-text', title: '题型 · 手机 · 填空，可以不填', render: phone(notes, { open: 'more', answers: { items: four } }) },
  { ...DRAFT, name: 'desktop-approve', title: '题型 · 桌面 · 下级会话提的保险库批准：卡头写清是谁派出的谁提的，批准要 Passkey', render: desktop(signingKey, { open: 'approve' }) },
  { ...DRAFT, name: 'desktop-passkey', title: '题型 · 桌面 · 点了批准：等 Passkey', render: desktop(signingKey, { open: 'approve', passkey: 'pending' }) },
  { ...DRAFT_P, name: 'phone-approve-brief', title: '题型 · 手机 · 打开先是背景三行；批准和不改一直在底下', render: phone(signingKey, { open: 'brief' }) },
  { ...DRAFT_P, name: 'phone-approve', title: '题型 · 手机 · 点开那一题：Passkey 签的是哪一件事、两种结果', render: phone(signingKey, { open: 'approve' }) },
]);

export default designFrames;
