// 定时和等待 (Timers & waits): unified list of scheduled Tasks and Watches, and one opened item.
// Renders the props-only views (WaitsPageView, WaitOpenView) with the official demo cast (demoBots)
// so both zh and en locales and both light and dark themes are verifiable in design:shot.
import type { HarnessWaitCounts } from '@/context/ApiContext';

import { frames } from '../../frame';
import { demoBots, researchBot } from '../../shell/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { consolePage, phoneShell, workbenchFixtures } from '../workbench/fixtures';
import { WaitOpenPhoneFrame, WaitsListFrame } from './waitsFixtures';

// No saved language, so DesignShell keeps the frame's --lang (zh or en).
const anyLanguage = { '/api/config': { ...settingsConfig, language: undefined } };
const frameFixtures = workbenchFixtures(anyLanguage, { bots: [...demoBots, researchBot] });

const DEFAULT_COUNTS: HarnessWaitCounts = { waiting: 7, problem: 3, paused: 2, finished: 18 };
const EMPTY_COUNTS: HarnessWaitCounts = { waiting: 0, problem: 0, paused: 0, finished: 0 };

const designFrames = frames([
  {
    name: 'waits-phone',
    title: '定时和等待 · 手机列表',
    width: 390,
    height: 980,
    status: 'shipped',
    route: '/harness',
    fixtures: frameFixtures,
    render: phoneShell(
      '/harness',
      <WaitsListFrame group="waiting" mode="waiting" counts={DEFAULT_COUNTS} />,
    ),
  },
  {
    name: 'waits-desktop-none',
    title: '定时和等待 · 桌面（未打开任何一项，右侧留空）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: '/harness',
    fixtures: frameFixtures,
    render: consolePage(
      <WaitsListFrame
        group="waiting"
        mode="waiting"
        counts={DEFAULT_COUNTS}
      />,
    ),
  },
  {
    name: 'waits-desktop',
    title: '定时和等待 · 桌面双栏（左列表，右打开一件）',
    width: 1192,
    height: 1240,
    status: 'shipped',
    route: '/harness?task=f174b7eac4e6',
    fixtures: frameFixtures,
    render: consolePage(
      <WaitsListFrame
        group="waiting"
        mode="waiting"
        counts={DEFAULT_COUNTS}
        selectedId="f174b7eac4e6"
        withDetail
      />,
    ),
  },
  {
    name: 'wait-open-phone',
    title: '定时和等待 · 手机打开一件',
    width: 390,
    height: 1400,
    status: 'shipped',
    route: '/harness?task=f174b7eac4e6',
    fixtures: frameFixtures,
    render: phoneShell('/harness', <WaitOpenPhoneFrame />),
  },
  {
    name: 'waits-empty-phone',
    title: '定时和等待 · 还没有约过什么',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/harness',
    fixtures: frameFixtures,
    render: phoneShell(
      '/harness',
      <WaitsListFrame group="waiting" mode="empty" counts={EMPTY_COUNTS} />,
    ),
  },
  {
    name: 'waits-problem-phone',
    title: '定时和等待 · 出了问题',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/harness',
    fixtures: frameFixtures,
    render: phoneShell(
      '/harness',
      <WaitsListFrame group="problem" mode="problem" counts={DEFAULT_COUNTS} />,
    ),
  },
]);

export default designFrames;
