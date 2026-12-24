// The chat conversation: the header, the transcript, and the composer, rendered by the shipped ChatPage.
// ui/design: chat/conversation/* — the empty states, a Bot's conversation, a fork, an archived chat, the
// named senders of an Organization instance's shared transcript, a message the reader just sent (on
// screen at once as sending, then the server's row in its place), what waits for a Bot's Turn with
// "Hide details" on and off, and the phone app drawn edge to edge.
import type { WorkbenchMessage } from '@/context/ApiContext';
import en from '@/i18n/en.json';
import { MIGRATING_SERVICE_READINESS } from '@/lib/useServiceReadiness';
import { frames } from '../../frame';
import { IOS_APP_CAPABILITIES, IPHONE_17_PRO, botConversationApi, demoBots, viewer } from '../../shell/fixtures';
import { UNANSWERED } from '../../shell/network';
import { copyFor } from '../desktop/instances-fixtures';
import { settingsConfig } from '../settings/fixtures';
import { workbenchFixtures } from '../workbench/fixtures';
import { CHAT_ID, agentSays, at, chatDesktop, chatFixtures, chatPhone, chatRoute, chatSession, message, runningTurn, userSays } from './fixtures';

const messages = [
  userSays('帮我把 avibe 工作台适配移动端，交互可以和 PC 不一样，但功能要完备。', 62),
  agentSays(
    '已经读完现有 Web UI 代码。结论：Workbench 在手机上目前没有导航，只能靠返回键。方案是给它一套底部 Tab：\n\n- **收件箱**：有新回复的会话\n- **项目**：文件夹视图\n- **＋**：新建会话\n- **应用**：Dock 里的应用和更多\n\n聊天页和搜索页全屏，进入时隐藏 Tab。',
    55,
  ),
  userSays('底部这几个入口没问题，继续，先做项目页。', 30),
  agentSays(
    '项目页做好了：项目按最近活跃排序，点开是会话列表，长按可以置顶。底部 Tab 在 768 以下出现：\n\n```tsx\n<MobileTabBar items={workbenchTabs} center={newSession} />\n```\n\n改动在 `AppShell.tsx` 和新的 `ProjectsPage.tsx`，单测和 e2e 都过了。下一步做什么？',
    12,
    { content: { quick_replies: ['继续做收件箱', '先开 PR'] } },
  ),
];

// The reader answers the last message's quick reply. While the server has not answered, the message
// is drawn as sending; once it has, the server's row takes its place.
const answer = '继续做收件箱';
const sendAnswer = [`role=button[name="${answer}"]`];
const sendPath = `POST /api/sessions/${CHAT_ID}/messages`;
const sending = { [sendPath]: UNANSWERED };
const sent = { [sendPath]: { ...userSays(answer, 0), id: 'msg_sent_answer', session_id: CHAT_ID } };

const bot = chatSession({ id: 'ses_cso', project_id: null, scope_id: null, title: '首席安全官', agent_name: 'cso' });
// The main Bot, whose Agent description is written for Agents and never shows here.
const mainBot = chatSession({ id: 'ses_main', project_id: null, scope_id: null, title: null, agent_name: 'main' });

// While the Bot works, the user's next message and a Watch result wait for its Turn. "Hide details"
// (docs/plans/bots.md D5) keeps the Watch result out of sight; the user's message stays.
const botAsk = [userSays('看一下这周新增依赖有没有高危漏洞。', 4)];
const botQueue = [
  message('user', 'user', '顺便把 avault 的审计也带上。', 1, { state: 'queued' }),
  message('harness', 'harness', 'Watch「依赖审计」：npm audit 发现 1 个中危项。', 0, { state: 'queued', author_name: 'watch', author_id: 'watch_audit' }),
];
const botWaiting = (hideDetails: boolean) => chatFixtures({
  session: bot,
  messages: botAsk,
  queued: botQueue,
  turnState: { ...runningTurn, pending_input_count: botQueue.length },
  extra: { bots: demoBots.map((each) => ({ ...each, hide_details: hideDetails })) },
});
// A message from another Bot found no model to run on and is held. Its text stays hidden; the strip says
// what it waits for, alone or above the user's message waiting behind it.
const botHeldInput = message('harness', 'harness', '@<bot:product>：请确认依赖升级的时间。', 6, {
  state: 'queued', author_name: 'agent_run', requires_explicit_retry: true, retry_reason: 'model_supply_refusal',
});
const botHeld = (behind: WorkbenchMessage[]) => chatFixtures({
  session: bot,
  messages: botAsk,
  queued: [botHeldInput, ...behind],
  extra: { bots: demoBots.map((each) => ({ ...each, hide_details: true })) },
});

const csoBot = demoBots.find((each) => each.handle === 'cso')!;
const botReadOnlyTranscript = [
  userSays('检查一下这周新增的依赖里有没有高危漏洞，顺便同步给 @<bot:main>。', 35, {
    content: {
      text: '检查一下这周新增的依赖里有没有高危漏洞，顺便同步给 @<bot:main>。',
      references: [{ kind: 'bot', handle: 'main', display_name: '奶酪包' }],
    },
  }),
  agentSays(
    '已扫描本周新增的 14 个依赖：\n\n- **高危 0 项**\n- **中危 1 项**：`tar` 传参规范化告警，仅影响打包脚本，不影响运行时\n\n建议随下次例行升级一并处理。',
    30,
    { content: { quick_replies: ['继续发布', '先看详情'] } },
  ),
];
const botReadOnlyDesktopFixtures = workbenchFixtures(
  {
    ...botConversationApi(csoBot, demoBots, botReadOnlyTranscript, false, { canChat: false, owner: false }),
    '/api/session': { remote: true, authenticated: true, email: 'reader@acme.dev', instance_role: 'viewer', capabilities: viewer, authorization_state: 'current' },
  },
  {
    bots: demoBots,
    capabilities: viewer,
    instanceRole: 'viewer',
  },
);

const archived = [
  userSays('把 avault 升到 0.7.0，跑一遍依赖审计。', 60 * 26),
  agentSays('升级完成，`cargo audit` 和 `npm audit` 都没有高危项。PR #3088 已合并，这个会话可以归档了。', 60 * 25),
];

// An Organization instance: several people share the transcript, so each human bubble names its sender.
const shared = [
  userSays('这周的发版清单整理一下，先列阻塞项。', 50, { author_id: 'remote:u_lin', sender_label: 'lin@acme.dev' }),
  agentSays('阻塞项有 2 个：\n\n1. Composer 语音输入在 iOS 上丢第一段（#912）\n2. Show Page 分享弹层在手机上被裁切（#941）\n\n其余 6 项都已合并。', 46),
  userSays('#941 我来修，今天下班前提 PR。', 20, { author_id: 'remote:u_zhou', sender_label: 'zhou@acme.dev' }),
  userSays('好，#912 先标成发版后修复。', 8, { author_id: 'remote:u_me', sender_label: 'me@acme.dev' }),
];

const englishMigratingMessages = [
  userSays('Why does Avibe take a few minutes to start right after an upgrade?', 18),
  agentSays(
    'Two new SQLite indexes are built during startup. While that runs, Avibe shows this notice instead of Stopped and opens the chat again once ready.',
    12,
  ),
];

const designFrames = frames([
  {
    name: 'default',
    title: '会话 · 对话中',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ messages }),
    render: chatDesktop,
  },
  {
    name: 'session-menu',
    title: '会话 · 会话菜单',
    width: 1192,
    height: 640,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ messages: messages.slice(0, 2) }),
    click: ['role=button[name="{t:workbench.sessionActions}"]'],
    render: chatDesktop,
  },
  {
    name: 'empty',
    title: '会话 · 新会话还没有消息',
    width: 1192,
    height: 640,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: null } }),
    render: chatDesktop,
  },
  {
    name: 'bot',
    title: '会话 · 伙伴的对话还没有消息',
    width: 1192,
    height: 640,
    status: 'shipped',
    route: chatRoute(bot.id),
    fixtures: chatFixtures({ session: bot }),
    render: chatDesktop,
  },
  {
    name: 'bot-read-only-desktop',
    title: '会话 · 只读成员看伙伴对话 · 桌面（复用只读项目会话状态：无输入框、无管理菜单）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(bot.id),
    fixtures: botReadOnlyDesktopFixtures,
    render: chatDesktop,
  },
  {
    name: 'bot-queue',
    title: '会话 · 伙伴工作中 · 隐藏细节：只留用户自己待送达的消息',
    width: 1192,
    height: 640,
    status: 'shipped',
    route: chatRoute(bot.id),
    fixtures: botWaiting(true),
    render: chatDesktop,
  },
  {
    name: 'bot-queue-details',
    title: '会话 · 伙伴工作中 · 显示细节：Harness 输入也在队列里',
    width: 1192,
    height: 640,
    status: 'shipped',
    route: chatRoute(bot.id),
    fixtures: botWaiting(false),
    render: chatDesktop,
  },
  {
    name: 'bot-queue-held',
    title: '会话 · 隐藏细节 · 藏起来的输入卡住了：不显示内容，只说明在等什么',
    width: 1192,
    height: 640,
    status: 'shipped',
    route: chatRoute(bot.id),
    fixtures: botHeld([]),
    render: chatDesktop,
  },
  {
    name: 'bot-main',
    title: '会话 · 主伙伴的对话还没有消息',
    width: 1192,
    height: 640,
    status: 'shipped',
    route: chatRoute(mainBot.id),
    fixtures: chatFixtures({ session: mainBot }),
    render: chatDesktop,
  },
  {
    name: 'forked',
    title: '会话 · 从另一个会话分叉',
    width: 1192,
    height: 640,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({
      session: {
        title: '收件箱分类设计（分叉）',
        metadata: { created_via: 'session_fork', fork_source_session_id: 'sesq4n8c1wz0e', fork_source_session_title: '收件箱分类设计' },
      },
    }),
    render: chatDesktop,
  },
  {
    name: 'archived',
    title: '会话 · 已归档（只读）',
    width: 1192,
    height: 640,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: 'avault 依赖升级', status: 'archived', updated_at: at(60 * 25) }, messages: archived }),
    render: chatDesktop,
  },
  {
    name: 'organization',
    title: '会话 · 组织实例的共享会话（标出发送人）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({
      session: { title: '发版清单' },
      messages: shared,
      extra: { instanceKind: 'organization', readerPrincipal: 'remote:u_me' },
    }),
    render: chatDesktop,
  },
  {
    name: 'sending',
    title: '会话 · 刚发出的消息（服务器还没回应）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ messages, api: sending }),
    click: sendAnswer,
    render: chatDesktop,
  },
  {
    name: 'sent',
    title: '会话 · 消息已送达（服务器的那一行接替）',
    width: 1192,
    height: 900,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ messages, api: sent }),
    click: sendAnswer,
    render: chatDesktop,
  },
  {
    name: 'phone',
    title: '会话 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ messages }),
    render: chatPhone,
  },
  {
    name: 'phone-native',
    title: '会话 · iOS App（iPhone 17 Pro，安全区 62/34）：输入框贴近底部',
    ...IPHONE_17_PRO,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ messages, extra: { nativeShell: IOS_APP_CAPABILITIES } }),
    render: chatPhone,
  },
  {
    name: 'phone-sending',
    title: '会话 · 手机 · 刚发出的消息',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ messages, api: sending }),
    click: sendAnswer,
    render: chatPhone,
  },
  {
    name: 'phone-bot',
    title: '会话 · 伙伴的对话 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(bot.id),
    fixtures: chatFixtures({ session: bot }),
    render: chatPhone,
  },
  {
    name: 'phone-bot-queue',
    title: '会话 · 伙伴工作中 · 隐藏细节 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(bot.id),
    fixtures: botWaiting(true),
    render: chatPhone,
  },
  {
    name: 'phone-bot-queue-held',
    title: '会话 · 隐藏细节 · 用户的消息排在卡住的输入后面 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(bot.id),
    fixtures: botHeld([message('user', 'user', '顺便把 avault 的审计也带上。', 1, { state: 'queued' })]),
    render: chatPhone,
  },
  {
    name: 'phone-bot-queue-details',
    title: '会话 · 伙伴工作中 · 显示细节 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(bot.id),
    fixtures: botWaiting(false),
    render: chatPhone,
  },
  {
    name: 'database-migrating',
    title: '会话 · 正在更新数据库',
    width: 1200,
    height: 800,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({
      messages,
      extra: { status: { state: 'starting' }, readiness: MIGRATING_SERVICE_READINESS },
    }),
    render: chatDesktop,
  },
  {
    name: 'database-migrating-phone',
    title: '会话 · 正在更新数据库 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({
      messages: messages.slice(0, 2),
      extra: { status: { state: 'starting' }, readiness: MIGRATING_SERVICE_READINESS },
    }),
    render: chatPhone,
  },
  {
    name: 'database-migrating-phone-en',
    title: '会话 · 正在更新数据库 · 手机 · 英文',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({
      session: { title: 'Upgrade Startup Notes' },
      messages: englishMigratingMessages,
      api: { '/api/config': { ...settingsConfig, language: 'en' } },
      extra: {
        status: { state: 'starting' },
        readiness: MIGRATING_SERVICE_READINESS,
        copy: copyFor(en),
      },
    }),
    render: chatPhone,
  },
  {
    name: 'phone-bot-main',
    title: '会话 · 主伙伴的对话 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(mainBot.id),
    fixtures: chatFixtures({ session: mainBot }),
    render: chatPhone,
  },
]);

export default designFrames;
