// The security window (sandbox.avibe.bot) for two passkeys (proposal; scope approved by the owner 2026-12-28).
// A desktop opens it as a 520 × 760 popup over the page (`openVaultAuthorizationWindow`), a phone as a full
// screen; the page behind it is in vault/two-passkeys. vault-sandbox owns and builds these.
//   add-*        添加第二把: confirm, create elsewhere (and what is refused), try it once
//   replace-*    更换, confirmed by the other one: create, or end the old one now; then try, then re-encrypt
//   other-key    one has changed: finish the same approval with the other; none-open when that fails too
import type { ReactNode } from 'react';

import { frames, type FrameSpec } from '../../frame';
import {
  AddConfirmWindow,
  AddCreateWindow,
  AddTryWindow,
  ApproveWindow,
  NothingOpensWindow,
  OpenWithOtherWindow,
  PreparingWindow,
  ReencryptingWindow,
  ReplaceConfirmWindow,
  ReplaceCreateWindow,
  ReplaceTryWindow,
  RevokeWindow,
} from '../../kit/vault-key-window';
import {
  COMMAND,
  first,
  firstSameDay,
  firstToday,
  PROTECTED_COUNT as N,
  second,
  SECRET_NAME,
  secondUnplaced,
  SESSION_TITLE,
} from './two-passkeys-fixtures';

/** One step in the desktop's popup and on a phone. */
const both = (name: string, title: string, render: (phone: boolean) => ReactNode): FrameSpec[] => [
  { name, title, width: 520, height: 760, status: 'proposed', render: () => render(false) },
  { name: `phone-${name}`, title: `手机 · ${title}`, width: 390, height: 844, status: 'proposed', render: () => render(true) },
];

const designFrames = frames([
  // 添加第二把
  ...both('add-1', '添加第二把 · 第 1 步：用现有的确认', () => <AddConfirmWindow first={first} protectedCount={N} />),
  ...both('add-1-places', '添加第二把 · 没有 1Password，还能存到哪里', () => <AddConfirmWindow first={first} protectedCount={N} placesOpen />),
  ...both('add-1-first-in-1password', '添加第二把 · 第一把在 1Password：第 1 步', () => <AddConfirmWindow first={second} protectedCount={N} />),
  ...both('add-2', '添加第二把 · 第 2 步：在另一个位置创建', (phone) => <AddCreateWindow first={first} phone={phone} />),
  ...both('add-2-same-place', '添加第二把 · 又存进了苹果「密码」：不收', (phone) => <AddCreateWindow first={first} phone={phone} refused="same-place" />),
  ...both('add-2-same-place-same-day', '添加第二把 · 又存进同一个位置，而第一把也是今天建的：不叫他删', (phone) => (
    <AddCreateWindow first={firstToday} phone={phone} refused="same-place" />
  )),
  ...both('add-2-unsupported', '添加第二把 · 这个位置不支持：不收', (phone) => <AddCreateWindow first={first} phone={phone} refused="unsupported" />),
  ...both('add-2-first-in-1password', '添加第二把 · 第一把在 1Password：第 2 步', (phone) => <AddCreateWindow first={second} phone={phone} />),
  ...both('add-3-preparing', '第 2 步和第 3 步之间：窗口自己刷新', () => <PreparingWindow />),
  ...both('add-3', '添加第二把 · 第 3 步：试开', () => <AddTryWindow place="1Password" />),
  ...both('add-3-unplaced', '添加第二把 · 第 3 步：试开（浏览器没说存在哪里）', () => <AddTryWindow place={null} />),
  ...both('add-3-failed', '添加第二把 · 试开没成功', () => <AddTryWindow place="1Password" failed />),

  // 一把变了
  ...both('approve', '批准（今天的样子）', () => <ApproveWindow secretName={SECRET_NAME} session={SESSION_TITLE} command={COMMAND} />),
  ...both('other-key', '一把变了 · 当场改用另一把', () => (
    <OpenWithOtherWindow failed={first} other={second} secretName={SECRET_NAME} protectedCount={N} />
  )),
  ...both('none-open', '两把都打不开', () => <NothingOpensWindow secretName={SECRET_NAME} protectedCount={N} />),
  ...both('none-open-only', '只有一把，也打不开', () => <NothingOpensWindow only secretName={SECRET_NAME} protectedCount={N} />),

  // 更换
  ...both('replace-1', '更换 · 第 1 步：用另一把确认', () => <ReplaceConfirmWindow old={first} other={second} protectedCount={N} />),
  ...both('replace-1-swapped', '更换 · 第 1 步：换掉 1Password 里的那把', () => <ReplaceConfirmWindow old={second} other={first} protectedCount={N} />),
  ...both('replace-1-same-day', '更换 · 第 1 步：两把是同一天建的', () => (
    <ReplaceConfirmWindow old={firstSameDay} other={secondUnplaced} protectedCount={N} />
  )),
  ...both('replace-1-only', '更换 · 第 1 步：只有一把', () => <ReplaceConfirmWindow old={first} other={null} protectedCount={N} />),
  ...both('replace-2', '更换 · 第 2 步：创建新的，或先让旧的作废', (phone) => <ReplaceCreateWindow other={second} phone={phone} />),
  ...both('replace-2-same-place', '更换 · 又存进了 1Password：不收', (phone) => <ReplaceCreateWindow other={second} phone={phone} refused />),
  ...both('replace-2-only', '更换 · 第 2 步：只有一把', (phone) => <ReplaceCreateWindow other={null} phone={phone} />),
  ...both('replace-2-revoke', '更换 · 先让旧的作废', () => <RevokeWindow old={first} other={second} protectedCount={N} />),
  ...both('replace-3', '更换 · 第 3 步：试开', () => <ReplaceTryWindow protectedCount={N} />),
  ...both('replace-working', '更换 · 正在重新加密', () => <ReencryptingWindow protectedCount={N} />),
]);

export default designFrames;
