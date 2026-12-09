// Inside a Bot's conversation, on a phone: the shipped chat page, whose header's Bot
// is a switch. Tapping the avatar and name opens every Bot; the cyan count on the
// chevron says other Bots have unread replies. With every place for a custom Bot taken (D12)
// the sheet has no Add, as on the Workbench strip.
import { frames } from '../../frame';
import { botConversationApi, viewer } from '../../shell/fixtures';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, csoTranscript, fullFixtures, fullTeam, mainRunningFixtures, mainTranscript, team, teamFixtures } from '../../shell/teamFixtures';

const [main, cso] = team;
// Its own conversation is open, so the security lead's replies are read; the main Bot's one is not.
const inCso = {
  ...teamFixtures,
  unreadBySession: { ses_main: 1, ses_demo_cache: 3 },
  api: { ...agentsApi, ...botConversationApi(cso, team, csoTranscript) },
};
const inMainRunning = { ...mainRunningFixtures, api: { ...agentsApi, ...botConversationApi(main, team, mainTranscript, true) } };
const inCsoFull = {
  ...fullFixtures,
  unreadBySession: { ses_main: 1, ses_demo_cache: 3 },
  api: { ...agentsApi, ...botConversationApi(cso, fullTeam, csoTranscript) },
};
const inCsoReadOnly = {
  ...teamFixtures,
  capabilities: viewer,
  instanceRole: 'viewer' as const,
  unreadBySession: { ses_main: 1, ses_demo_cache: 3 },
  api: {
    ...botConversationApi(cso, team, csoTranscript, false, { canChat: false, owner: false }),
    '/api/session': { remote: true, authenticated: true, email: 'reader@acme.dev', instance_role: 'viewer', capabilities: viewer, authorization_state: 'current' },
  },
};
const openSwitch = ['[data-chat-header] button[aria-haspopup="dialog"]'];

const designFrames = frames([
  { name: 'header', title: '伙伴对话 · 页头的伙伴可切换，其他伙伴有未读', width: 390, height: 844, status: 'shipped', fixtures: inCso, route: '/chat/ses_cso', render: () => <PhoneConversation /> },
  { name: 'read-only', title: '伙伴对话 · 只读成员：与只读项目会话一致（无输入框、无管理菜单），页头仍可切换伙伴', width: 390, height: 844, status: 'shipped', fixtures: inCsoReadOnly, route: '/chat/ses_cso', render: () => <PhoneConversation /> },
  { name: 'read-only-switch', title: '伙伴对话 · 只读成员切换伙伴：列出可见伙伴，没有「添加」', width: 390, height: 844, status: 'shipped', fixtures: inCsoReadOnly, route: '/chat/ses_cso', click: openSwitch, render: () => <PhoneConversation /> },
  { name: 'switch', title: '伙伴对话 · 点名字：切到另一位伙伴', width: 390, height: 844, status: 'shipped', fixtures: inCso, route: '/chat/ses_cso', click: openSwitch, render: () => <PhoneConversation /> },
  { name: 'switch-at-limit', title: '伙伴对话 · 切换 · 刚好 8 位伙伴：没有「添加」', width: 390, height: 844, status: 'shipped', fixtures: inCsoFull, route: '/chat/ses_cso', click: openSwitch, render: () => <PhoneConversation /> },
  { name: 'main-running', title: '伙伴对话 · 歪比正在工作', width: 390, height: 844, status: 'shipped', fixtures: inMainRunning, route: '/chat/ses_main', render: () => <PhoneConversation /> },
  { name: 'switch-main', title: '伙伴对话 · 在歪比的对话里切换：歪比选中，细圈画在它的圆周上', width: 390, height: 844, status: 'shipped', fixtures: inMainRunning, route: '/chat/ses_main', click: openSwitch, render: () => <PhoneConversation /> },
  { name: 'switch-small', title: '伙伴对话 · 切换 · 小屏 375×667', width: 375, height: 667, status: 'shipped', fixtures: inCso, route: '/chat/ses_cso', click: openSwitch, render: () => <PhoneConversation /> },
]);

export default designFrames;
