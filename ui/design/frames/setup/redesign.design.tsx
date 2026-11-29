// Setup wizard redesign proposals (for 3.2.10 design review).
// Renders every step in desktop (1440×900) and phone (390×844), both themes (light & dark),
// and both languages (zh & en via `--lang`).
import type { ReactNode } from 'react';

import { frames, type FrameSpec } from '../../frame';
import {
  SetupAssistantsFoldedAlt,
  SetupAssistantsStacked,
  SetupConnectionDialogRedesign,
  SetupIntroRedesign,
  SetupProvidersRedesign,
  SetupRemoteAccessRedesign,
} from '../../kit/setup-redesign';
import { setupFixtures } from './fixtures';

const desktop = { width: 1440, height: 900 };
const phone = { width: 390, height: 844 };

const proposed = (
  name: string,
  title: string,
  render: () => ReactNode,
  size: { width: number; height: number } = desktop,
): FrameSpec => ({
  name,
  title,
  ...size,
  status: 'proposed',
  themes: ['light', 'dark'],
  route: '/setup',
  fixtures: setupFixtures({}),
  render,
});

const designFrames = frames([
  // Step 1: Intro
  proposed('intro', '重设计 · 1 介绍 · Vibey 锚点 + 常用后端叠放（桌面）', () => <SetupIntroRedesign />),
  proposed('intro-phone', '重设计 · 1 介绍 · 一屏收齐（手机 390）', () => <SetupIntroRedesign />, phone),

  // Step 2: Model Providers
  proposed('providers', '重设计 · 2 供应商 · 网关仅连实际受管的 4 个助手（桌面）', () => <SetupProvidersRedesign state="connected" />),
  proposed('providers-empty', '重设计 · 2 供应商 · 未添加供应商（桌面）', () => <SetupProvidersRedesign state="empty" />),
  proposed('providers-phone', '重设计 · 2 供应商 · 2×2 均衡排版，摘要不遮挡（手机 390）', () => <SetupProvidersRedesign state="connected" />, phone),
  proposed('providers-empty-phone', '重设计 · 2 供应商 · 未添加供应商（手机 390）', () => <SetupProvidersRedesign state="empty" />, phone),

  // Step 3: Assistants — Proposal A (Recommended: Stacked list, primary 3 + OpenCode folded)
  proposed('assistants-a-default', '重设计 · 3 助手 · 方案 A（推荐）：Vibey 顶部卡 + 前三助手竖排 + OpenCode 折叠（桌面）', () => <SetupAssistantsStacked variant="default" />),
  proposed('assistants-a-phone', '重设计 · 3 助手 · 方案 A（推荐）：默认态一屏收齐（手机 390）', () => <SetupAssistantsStacked variant="default" />, phone),
  proposed('assistants-a-more-open', '重设计 · 3 助手 · 方案 A：展开 OpenCode（桌面）', () => <SetupAssistantsStacked variant="more-open" />),
  proposed('assistants-a-mixed', '重设计 · 3 助手 · 方案 A：可升级 / 已启用 / 未安装混合态（桌面）', () => <SetupAssistantsStacked variant="mixed" />),
  proposed('assistants-a-mixed-phone', '重设计 · 3 助手 · 方案 A：混合态（手机 390）', () => <SetupAssistantsStacked variant="mixed" />, phone),
  proposed('assistants-a-vibey-no-model', '重设计 · 3 助手 · 方案 A：Vibey 尚未选模型，宽卡内直接选择（桌面）', () => <SetupAssistantsStacked variant="vibey-no-model" />),

  // Step 3: Assistants — Alternative B (Vibey-only default, all third-party folded → 2×2 grid)
  proposed('assistants-b-folded', '重设计 · 3 助手 · 备选方案 B：仅露 Vibey，其余全折进安静一行（桌面）', () => <SetupAssistantsFoldedAlt expanded={false} />),
  proposed('assistants-b-folded-phone', '重设计 · 3 助手 · 备选方案 B：折叠态（手机 390）', () => <SetupAssistantsFoldedAlt expanded={false} />, phone),
  proposed('assistants-b-expanded', '重设计 · 3 助手 · 备选方案 B：展开为宽松 2×2 卡片网格（桌面）', () => <SetupAssistantsFoldedAlt expanded />),
  proposed('assistants-b-expanded-phone', '重设计 · 3 助手 · 备选方案 B：展开态（手机 390）', () => <SetupAssistantsFoldedAlt expanded />, phone),

  // Step 4: Remote access (light polish)
  proposed('remote-access', '重设计 · 4 远程访问 · 保持简洁，柔化跳过按钮（桌面）', () => <SetupRemoteAccessRedesign />),
  proposed('remote-access-phone', '重设计 · 4 远程访问 · 修复标题孤字换行（手机 390）', () => <SetupRemoteAccessRedesign />, phone),

  // Step 5: Connection dialog (light polish)
  proposed('connection-dialog', '重设计 · 5 连接弹窗 · 去除重复副标题与双段琥珀色警告（桌面）', () => <SetupConnectionDialogRedesign />),
  proposed('connection-dialog-phone', '重设计 · 5 连接弹窗（手机 390）', () => <SetupConnectionDialogRedesign />, phone),
]);

export default designFrames;
