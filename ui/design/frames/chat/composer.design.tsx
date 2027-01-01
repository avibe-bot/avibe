// The composer and the queue strip above it, rendered by the shipped ChatPage: a saved draft with voice
// input offered, messages queued behind a running turn (one carrying a screenshot), and a queue held for an
// explicit retry after the turn before it failed. The shipped QueueStrip alone draws a message sent while
// the turn runs, which goes straight into the queue and is drawn as sending until the server queues it.
import regionUrl from '../../assets/annotation-region.svg';
import type { PickerCatalogModel } from '@/components/settings/models/types';
import { QueueStrip } from '@/components/workbench/ChatPage';
import { frames } from '../../frame';
import { backendModel, ok } from '../models/fixtures';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, failureApi, failureNotice, message, runningTurn, userSays } from './fixtures';

const messages = [
  userSays('Inbox 的未读数和侧边栏对不上，帮我查一下。', 26),
  agentSays('找到了：侧边栏只数了项目会话，伙伴的未读没算进去。改成从同一个 `unreadByCategory` 读，两边就一致了。要我直接改吗？', 22),
];

const draft = '改吧，顺便把手机上的 Tab 角标也一起对齐。\n改完跑一下 InboxPage 和 WorkbenchSidebar 的单测。';

const queued = (text: string, minutesAgo: number, extra = {}) => message('user', 'queued', text, minutesAgo, { state: 'queued', ...extra });

const waiting = [
  queued('顺便把手机上的 Tab 角标也一起对齐。', 3),
  queued('这是现在手机上的样子', 1, {
    content: { attachments: [{ url: '/api/media/tok_region', name: 'inbox-badge.png', mime: 'image/png', kind: 'image', width: 640, height: 300 }] },
  }),
];

const held = [
  queued('先别动 Tab 角标，等设计确认。', 4, { requires_explicit_retry: true, retry_reason: 'backend_failure' }),
];

const waitsForModelApi = { '/api/sessions/sesm0b1ux7d2q/browser-handovers': { ok: true, handovers: [] } };

const waitsForModelOne = [
  queued('先别动 Tab 角标，等设计确认。', 4, {
    requires_explicit_retry: true,
    retry_reason: 'model_supply_refusal',
    waits_for_model: true,
  }),
];

const waitsForModelStack = [
  ...waitsForModelOne,
  queued('顺便把手机上的 Tab 角标也一起对齐。', 2),
  message('harness', 'queued', '每日晨报：汇总昨天合并的 PR、CI 失败和未读会话。', 1, {
    state: 'queued',
    author_name: 'scheduled',
    author_id: 'task_daily_digest',
  }),
];

const waitsForModelLegacy = [
  queued('先别动 Tab 角标，等设计确认。', 4, {
    requires_explicit_retry: true,
    retry_reason: 'model_supply_refusal',
  }),
];

const api = { '/api/media/tok_region': regionUrl };

/** A Codex route on an Agent with its own effort, at 极高. */
const codexRoute = {
  title: 'Inbox 未读数',
  agent_id: null,
  agent_name: 'codex',
  agent_backend: 'codex',
  agent_variant: 'codex',
  model: 'gpt-5.6-sol',
  reasoning_effort: 'xhigh',
};

// A Gemini 4 subscription family whose upstream catalogue declared members strongest-first
// (xhigh, high, medium, low). Model Hub sorts catalogue-derived effort lists weakest-to-strongest
// before they leave Hub, so the picker renders Hub's post-fix `family_efforts` verbatim with the
// exact registered member (`gemini-4-hydrogen-high`) and separate saved `xhigh` active at the end.
const geminiFamilyRoute = {
  title: 'Inbox 未读数',
  agent_id: null,
  agent_name: 'vibey',
  agent_backend: 'vibey',
  agent_variant: 'vibey',
  model: 'gemini-4-hydrogen-high',
  reasoning_effort: 'xhigh',
};

const geminiFamilyCatalog: PickerCatalogModel[] = [
  {
    ...backendModel('gemini-4-hydrogen-high', {
      display_name: 'Gemini 4 Hydrogen',
      origin: 'provider',
      supports_reasoning: true,
      reasoning_efforts: ['high'],
      family_id: 'gemini-4-hydrogen',
      family_efforts: ['low', 'medium', 'high', 'xhigh'],
      family_default: true,
    }),
    effort_menu: { omitted: [], not_on: {} },
  },
  {
    ...backendModel('claude-opus-5', {
      display_name: 'Claude Opus 5',
      origin: 'provider',
      supports_reasoning: true,
      reasoning_efforts: ['low', 'medium', 'high', 'max'],
    }),
    effort_menu: { omitted: [], not_on: {} },
  },
];

const geminiFamilyApi = {
  '/api/models/agents/vibey/models': ok({
    agent: {
      backend: 'vibey',
      mode: 'hub',
      catalog_models: geminiFamilyCatalog,
    },
  }),
};

// Sent while the turn runs, not yet answered: the reader's own row, keyed by its client id.
const sending = queued('改完顺便跑一下 InboxPage 的单测。', 0, {
  id: 'client-sending',
  state: undefined,
  metadata: { client_message_id: 'client-sending' },
});
const sendingStrip = (width: string) => () => (
  <div className={`${width} py-4`}>
    <QueueStrip
      queue={[waiting[0], sending]}
      pendingIds={new Set([sending.id])}
      onRemove={() => {}}
      onRecall={() => {}}
      onSendNow={() => {}}
    />
  </div>
);

const designFrames = frames([
  {
    name: 'draft',
    title: '输入框 · 有草稿，可语音输入',
    width: 1192,
    height: 640,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: 'Inbox 未读数' }, messages, draft, voice: true }),
    render: chatDesktop,
  },
  {
    name: 'route-picker',
    title: '输入框 · Agent 与模型',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: 'Inbox 未读数' }, messages }),
    click: ['button:has([data-route-trigger-parts])'],
    render: chatDesktop,
  },
  {
    name: 'queued',
    title: '输入框 · Agent 运行中，两条消息在排队',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: 'Inbox 未读数' }, messages, queued: waiting, turnState: runningTurn, api }),
    render: chatDesktop,
  },
  {
    name: 'queued-hover',
    title: '排队区 · 指针停在一条排队消息上',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: 'Inbox 未读数' }, messages, queued: waiting, turnState: runningTurn, api }),
    hover: '[data-queue-row="true"]',
    render: chatDesktop,
  },
  {
    name: 'queued-sending',
    title: '排队区 · Agent 运行中发出的消息直接进排队（发送中）',
    width: 1192,
    height: 200,
    status: 'shipped',
    fixtures: chatFixtures({ api }),
    render: sendingStrip('w-[1192px]'),
  },
  {
    name: 'retry-required',
    title: '输入框 · 上一轮失败，排队的消息等你重试',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({
      session: { title: 'Inbox 未读数' },
      messages: [
        ...messages,
        failureNotice('turn_q1', 5),
      ],
      queued: held,
      api: failureApi('turn_q1'),
    }),
    render: chatDesktop,
  },
  {
    name: 'waits-for-model',
    title: '排队区 · 尚未接上模型，一条消息等待自动发送',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: 'Inbox 未读数' }, messages, queued: waitsForModelOne, api: waitsForModelApi }),
    render: chatDesktop,
  },
  {
    name: 'waits-for-model-stack',
    title: '排队区 · 尚未接上模型，两条消息与一个定时任务在等待',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: 'Inbox 未读数' }, messages, queued: waitsForModelStack, api: waitsForModelApi }),
    render: chatDesktop,
  },
  {
    name: 'waits-for-model-legacy',
    title: '排队区 · 旧版本遗留的无模型挂起项（保留立即发送，作对比）',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: 'Inbox 未读数' }, messages, queued: waitsForModelLegacy, api: waitsForModelApi }),
    render: chatDesktop,
  },
  {
    name: 'phone-draft',
    title: '输入框 · 有草稿，可语音输入 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: 'Inbox 未读数' }, messages, draft, voice: true }),
    render: chatPhone,
  },
  {
    name: 'phone-route-picker',
    title: '输入框 · Agent 与模型 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: 'Inbox 未读数' }, messages }),
    click: ['button:has([data-route-trigger-parts])'],
    render: chatPhone,
  },
  {
    // A long effort row: an Agent with its own effort names it in 默认（高）, and the model offers 极高;
    // every label stays inside its segment at the menu's narrowest width, wrapping when the row is full.
    name: 'route-picker-long-efforts',
    title: '输入框 · Agent 与模型 · 思考强度标签较长时（Codex：默认带 Agent 的强度，另有极高）',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: codexRoute, messages }),
    click: ['button:has([data-route-trigger-parts])'],
    render: chatDesktop,
  },
  {
    name: 'phone-route-picker-long-efforts',
    title: '输入框 · Agent 与模型 · 思考强度标签较长时 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: codexRoute, messages }),
    click: ['button:has([data-route-trigger-parts])'],
    render: chatPhone,
  },
  {
    name: 'phone-route-picker-gemini-effort-order',
    title: '输入框 · Agent 与模型 · Gemini 4 订阅系列思考强度顺序 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: geminiFamilyRoute, messages, api: geminiFamilyApi }),
    click: ['button:has([data-route-trigger-parts])'],
    render: chatPhone,
  },
  {
    name: 'phone-queued',
    title: '输入框 · Agent 运行中，消息在排队 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: 'Inbox 未读数' }, messages, queued: waiting, turnState: runningTurn, api }),
    render: chatPhone,
  },
  {
    name: 'phone-waits-for-model',
    title: '排队区 · 尚未接上模型，等待自动发送 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({ session: { title: 'Inbox 未读数' }, messages, queued: waitsForModelStack, api: waitsForModelApi }),
    render: chatPhone,
  },
  {
    name: 'phone-queued-sending',
    title: '排队区 · Agent 运行中发出的消息直接进排队（发送中） · 手机',
    width: 390,
    height: 200,
    status: 'shipped',
    fixtures: chatFixtures({ api }),
    render: sendingStrip('w-[390px]'),
  },
]);

export default designFrames;
