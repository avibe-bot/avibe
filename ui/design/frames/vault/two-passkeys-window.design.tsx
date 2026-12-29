// The security window (sandbox.avibe.bot) for two passkeys. Approved by the owner 2026-12-29 (「照这页做」),
// with what Product settled the same night: a first passkey without a recorded place, and no word about deleting.
// Added the same day with her yes, since Apple Passwords can name itself in a way Avibe does not know: the
// `*-unrecognised*` and `*-same-unnamed` states, and `avibe-vault` as the word to search for.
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
  TimeOverWindow,
} from '../../kit/vault-key-window';
import { APPLE_PASSWORDS } from '../../kit/vault-keys';
import {
  COMMAND,
  first,
  firstInApple,
  firstSameDay,
  firstUnplaced,
  second,
  SECRET_NAME,
  secondUnplaced,
  SESSION_TITLE,
} from './two-passkeys-keys';

/** One step in the desktop's popup and on a phone. */
const both = (name: string, title: string, render: (phone: boolean) => ReactNode): FrameSpec[] => [
  { name, title, width: 520, height: 760, status: 'approved', render: () => render(false) },
  { name: `phone-${name}`, title: `手机 · ${title}`, width: 390, height: 844, status: 'approved', render: () => render(true) },
];

const designFrames = frames([
  // 添加第二把
  ...both('add-1', '添加第二把 · 第 1 步：用现有的确认', () => <AddConfirmWindow first={first} />),
  ...both('add-1-places', '添加第二把 · 没有 1Password，还能存到哪里', () => <AddConfirmWindow first={first} placesOpen />),
  ...both('add-1-first-in-1password', '添加第二把 · 第一把在 1Password：第 1 步', () => <AddConfirmWindow first={second} />),
  ...both('add-2', '添加第二把 · 第 2 步：在另一个位置创建', (phone) => <AddCreateWindow first={first} phone={phone} />),
  ...both('add-2-same-place', '添加第二把 · 第一把记录在苹果「密码」里，又存进那里：不收', (phone) => <AddCreateWindow first={firstInApple} phone={phone} refused="same-place" />),
  ...both('add-2-unrecorded', '添加第二把 · 第一把没有记录存在哪里，这把存进了苹果「密码」：停下，确认后可以继续', (phone) => (
    <AddCreateWindow first={first} phone={phone} refused="unrecorded" />
  )),
  ...both('add-2-unrecognised', '添加第二把 · 认不出这把存在哪里：停下，确认后可以继续', (phone) => (
    <AddCreateWindow first={first} phone={phone} refused="unrecognised" />
  )),
  ...both('add-2-same-unnamed', '添加第二把 · 两把在同一个位置，但认不出是哪里：不收', (phone) => (
    <AddCreateWindow first={firstUnplaced} phone={phone} refused="same-place" />
  )),
  ...both('add-2-has-first', '添加第二把 · 那个位置自己不肯再建：那里已经有一把', (phone) => (
    <AddCreateWindow first={first} phone={phone} refused="held" />
  )),
  ...both('add-2-unsupported', '添加第二把 · 这个位置不支持：不收', (phone) => <AddCreateWindow first={first} phone={phone} refused="unsupported" />),
  ...both('add-2-first-in-1password', '添加第二把 · 第一把在 1Password：第 2 步', (phone) => <AddCreateWindow first={second} phone={phone} />),
  ...both('time-over', '超过 5 分钟 · 还没有建过：没有改动，从头再来', () => <TimeOverWindow outcome="unchanged" flow="添加" />),
  ...both('time-over-made', '超过 5 分钟 · 这一次建过一把', () => <TimeOverWindow outcome="unchanged-made" flow="添加" />),
  ...both('time-over-unknown', '超过 5 分钟 · 没收到 Avibe 的回答：不说有没有改动', () => <TimeOverWindow outcome="unknown" flow="添加" />),
  ...both('add-3-preparing', '第 2 步和第 3 步之间：窗口自己刷新', () => <PreparingWindow />),
  ...both('add-3', '添加第二把 · 第 3 步：试开', () => <AddTryWindow place="1Password" />),
  ...both('add-3-unplaced', '添加第二把 · 第 3 步：试开（浏览器没说存在哪里）', () => <AddTryWindow place={null} />),
  ...both('add-3-unrecorded', '添加第二把 · 他说第一把不在苹果「密码」里 · 第 3 步：试开', () => <AddTryWindow place={APPLE_PASSWORDS} />),
  ...both('add-3-failed', '添加第二把 · 试开没成功', () => <AddTryWindow place="1Password" failed />),

  // 一把变了
  ...both('approve', '批准（今天的样子）', () => <ApproveWindow secretName={SECRET_NAME} session={SESSION_TITLE} command={COMMAND} />),
  ...both('other-key', '一把变了 · 当场改用另一把', () => (
    <OpenWithOtherWindow failed={first} other={second} secretName={SECRET_NAME} />
  )),
  ...both('none-open', '两把都打不开', () => <NothingOpensWindow secretName={SECRET_NAME} />),
  ...both('none-open-only', '只有一把，也打不开', () => <NothingOpensWindow only secretName={SECRET_NAME} />),

  // 更换
  ...both('replace-1', '更换 · 第 1 步：用另一把确认', () => <ReplaceConfirmWindow old={first} other={second} />),
  ...both('replace-1-swapped', '更换 · 第 1 步：换掉 1Password 里的那把', () => <ReplaceConfirmWindow old={second} other={first} />),
  ...both('replace-1-same-day', '更换 · 第 1 步：两把是同一天建的', () => (
    <ReplaceConfirmWindow old={firstSameDay} other={secondUnplaced} />
  )),
  ...both('replace-1-only', '更换 · 第 1 步：只有一把', () => <ReplaceConfirmWindow old={first} other={null} />),
  ...both('replace-2', '更换 · 第 2 步：创建新的，或先让旧的作废', (phone) => <ReplaceCreateWindow other={second} phone={phone} />),
  ...both('replace-2-same-place', '更换 · 又存进了 1Password：不收', (phone) => <ReplaceCreateWindow other={second} phone={phone} refused="same-place" />),
  ...both('replace-2-unrecorded', '更换 · 另一把没有记录存在哪里，新的存进了苹果「密码」：停下，确认后可以继续', (phone) => (
    <ReplaceCreateWindow other={first} phone={phone} refused="unrecorded" />
  )),
  ...both('replace-2-unrecognised', '更换 · 认不出新的存在哪里：停下，确认后可以继续', (phone) => (
    <ReplaceCreateWindow other={first} phone={phone} refused="unrecognised" />
  )),
  ...both('replace-2-unrecognised-elsewhere', '更换 · 认不出新的存在哪里，另一把在 1Password：不提苹果「密码」', (phone) => (
    <ReplaceCreateWindow other={second} phone={phone} refused="unrecognised" />
  )),
  ...both('replace-2-has-other', '更换 · 那个位置自己不肯再建：那里已经有一把', (phone) => (
    <ReplaceCreateWindow other={second} phone={phone} refused="held" />
  )),
  ...both('replace-2-only', '更换 · 第 2 步：只有一把', (phone) => <ReplaceCreateWindow other={null} phone={phone} />),
  ...both('replace-2-revoke', '更换 · 先让旧的作废', () => <RevokeWindow old={first} other={second} />),
  ...both('replace-3', '更换 · 第 3 步：试开', () => <ReplaceTryWindow />),
  ...both('replace-working', '更换 · 正在重新加密', () => <ReencryptingWindow />),

]);

export default designFrames;
