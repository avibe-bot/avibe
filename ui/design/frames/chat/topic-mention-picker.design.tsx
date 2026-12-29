// Open `#` mention picker with TopicFace in every row across desktop and phone, light and dark:
// - Vibey mascot partner (first row selected to check `inList` overhang clearance and highlight)
// - partner with an uploaded image avatar
// - partner without a picture (initial disc fallback) paired with a long truncated title
// - partner with an emoji avatar
// - ordinary chats (Claude and Codex quiet circular marks)
// - untitled topic showing the localized fallback label
import type { TopicRowData } from '@/lib/topicList/types';

import photoAvatarUrl from '../../assets/blog-header-night.jpg';
import { frames } from '../../frame';
import { bot, demoBots, demoProjects, session, type TopicListFixture } from '../../shell/fixtures';
import { settingsConfig } from '../settings/fixtures';
import {
  agentSays,
  at,
  chatDesktop,
  chatFixtures,
  chatPhone,
  chatRoute,
  userSays,
} from './fixtures';

const pickerBots = [
  ...demoBots,
  bot('photo', '视觉伙伴', '界面与切图审核', { kind: 'image', url: photoAvatarUrl }),
  bot('plain', '架构师', '系统边界与代码复核', null),
];

function pickerRow(
  id: string,
  title: string,
  minutesAgo: number,
  options: { partner?: string | null; backend?: string; pinned?: boolean },
): TopicRowData {
  const isTopic = Boolean(options.partner);
  const stamp = at(minutesAgo);
  return {
    ...session(id, 'proj_avibe', title, {
      agent_backend: isTopic ? 'topic' : (options.backend ?? 'vibey'),
      visibility: isTopic ? 'topic' : 'foreground',
      pinned: Boolean(options.pinned),
      partner: options.partner ?? null,
    }),
    partner: options.partner ?? null,
    sentence: null,
    sorted_at: stamp,
    capabilities: { can_chat: true, can_move: true, can_edit: true },
  };
}

const topicList: TopicListFixture = {
  root: [
    pickerRow('top2222222222', '发布前最后核对', 2, { partner: 'main', pinned: true }),
    pickerRow('top3333333333', '桌面端浅色图标检查', 6, { partner: 'photo' }),
    pickerRow(
      'top4444444444',
      '移动端输入框弱网切换与超长话题标题在弹层里单行截断不挤压头像核对清单',
      12,
      { partner: 'plain' },
    ),
    pickerRow('top5555555555', '权限边界复查', 18, { partner: 'cso' }),
    pickerRow('ses6666666666', '整理本周回归记录', 25, { backend: 'claude' }),
    pickerRow('ses7777777777', '修复列表搜索分页边界', 32, { backend: 'codex' }),
    pickerRow('top8888888888', '', 40, { partner: 'main' }),
  ],
  rootTotal: 7,
};

const conversation = [
  userSays('把刚才讨论的那几个话题在输入框里直接 # 出来，顺便对照一下头像。', 10),
  agentSays('好的，打开 `#` 列表后会按话题列表的头像与标识逐行显示，点选后输入框芯片保持原样。', 6),
];

const pickerFixtures = chatFixtures({
  session: { title: '输入框 # 引用话题' },
  messages: conversation,
  api: { '/api/config': { ...settingsConfig, language: 'zh' } },
  extra: {
    projects: demoProjects,
    bots: pickerBots,
    botStatus: {},
    topicList,
  },
});

const openHashPicker = [{ fill: '[contenteditable="true"]', text: '#' }];

const designFrames = frames([
  {
    name: 'desktop',
    title: '输入框 · # 提及列表带话题头像与标识 · 桌面',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: pickerFixtures,
    click: openHashPicker,
    wait: 300,
    render: chatDesktop,
  },
  {
    name: 'phone',
    title: '输入框 · # 提及列表带话题头像与标识 · 手机 390',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: pickerFixtures,
    click: openHashPicker,
    wait: 300,
    render: chatPhone,
  },
]);

export default designFrames;
