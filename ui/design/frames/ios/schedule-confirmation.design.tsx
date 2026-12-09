// Approved 2026-12-07 (owner): compact native iOS bottom confirmation sheet for system schedules
// (implemented in ios/Avibe/RootView.swift; native SwiftUI stand-in lives in kit/ios-schedule-confirmation.tsx).
import zh from '@/i18n/zh.json';
import { frames } from '../../frame';
import { botConversationApi, IOS_APP_CAPABILITIES, IPHONE_17_PRO } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, mainTranscript, team, teamFixtures } from '../../shell/teamFixtures';
import { copyFor } from '../desktop/instances-fixtures';
import { ScheduleConfirmSheet } from '../../kit/ios-schedule-confirmation';

const [main] = team;
const B_SHELL = { ...IOS_APP_CAPABILITIES, instancePresentation: 1, deviceOpenRequest: 1 };

const chatFixtures = {
  ...teamFixtures,
  nativeShell: B_SHELL,
  nativeInstanceName: 'alex',
  copy: copyFor(zh),
  api: {
    ...agentsApi,
    ...botConversationApi(main, team, mainTranscript),
  },
};

const designFrames = frames([
  {
    name: 'sheet-alarm',
    title: '新版原生底部 Sheet · 闹钟',
    ...IPHONE_17_PRO,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/chat/ses_main',
    fixtures: chatFixtures,
    render: () => (
      <ScheduleConfirmSheet
        kind="alarm"
        title="Avibe 闹钟测试"
        time="12:40"
        dateLabel="今天 · 12月7日 周一"
        instanceName="alex"
        underneath={<PhoneConversation />}
      />
    ),
  },
  {
    name: 'sheet-reminder',
    title: '新版原生底部 Sheet · 提醒事项',
    ...IPHONE_17_PRO,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/chat/ses_main',
    fixtures: chatFixtures,
    render: () => (
      <ScheduleConfirmSheet
        kind="reminder"
        title="Avibe 提醒测试"
        time="12:35"
        dateLabel="今天 · 12月7日 周一"
        instanceName="alex"
        underneath={<PhoneConversation />}
      />
    ),
  },
  {
    name: 'sheet-cross-tz',
    title: '新版原生底部 Sheet · 跨时区高亮提示',
    ...IPHONE_17_PRO,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/chat/ses_main',
    fixtures: chatFixtures,
    render: () => (
      <ScheduleConfirmSheet
        kind="alarm"
        title="和纽约团队同步发布"
        time="23:40"
        dateLabel="12月6日 周日"
        instanceName="alex"
        crossTimezoneLabel="纽约 · UTC-5"
        underneath={<PhoneConversation />}
      />
    ),
  },
]);

export default designFrames;
