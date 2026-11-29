// New models you can add, offered only where the user already chooses a model (owner, 2026-11-27; frames
// approved 2026-11-27 22:21: one new model named in the row with 「添加」, and 「添加」 also switches the Session).
//
// A model is offered when the user's own Source lists it, it is that vendor's own chat model, and the
// Vibey menu does not hold it yet. Vibey's Session model menu then ends its list with one quiet row:
// one model is named in the row with 「添加」; more are counted, and the row opens to name them. 「添加」
// puts the model in the menu and picks it, as the menu's 添加模型 already does, so the next message in this
// Session uses it; the row shrinks to what is left, and goes with the last. × (「不再提示」) ends it for
// those models; so does showing in three opened menus without an add. Settings › 模型 › add lists the same
// models first, under 「新模型」, for as long as the menu row would offer them; once added, closed, or seen
// three times, a model goes back to its provider's fold there, still addable. Nothing else marks them: no
// badge, no dot, no notification, so whoever never opens the menu sees nothing.
//
// Model names here are fixtures; the row's own copy names none.
import { BackendModelPickerDialog } from '@/components/settings/models/BackendModelPickerDialog';
import type { BackendModel, ModelCandidate } from '@/components/settings/models/types';
import { DEFAULT_HOME_PREFERENCES } from '@/lib/homePreferences';

import { frames, type FrameSpec } from '../../frame';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, userSays } from '../chat/fixtures';
import { agent, backendModel, chatgptPro, ok, relayClaude, relayGpt } from './fixtures';

const gptEfforts = ['low', 'medium', 'high', 'xhigh'];
const claudeEfforts = ['low', 'medium', 'high', 'max'];

const messages = [
  userSays('Inbox 的未读数和侧边栏对不上，帮我查一下。', 26),
  agentSays('找到了：侧边栏只数了项目会话，伙伴的未读没算进去。改成从同一个 `unreadByCategory` 读，两边就一致了。要我直接改吗？', 22),
];

// The menu as the chat frames have it: three models, GPT-6 Astra picked at 高.
const astra = backendModel('gpt-6-astra', { display_name: 'GPT-6 Astra', supports_reasoning: true, reasoning_efforts: gptEfforts });
const sol = backendModel('gpt-5.6-sol', { display_name: 'GPT-5.6 Sol', supports_reasoning: true, reasoning_efforts: gptEfforts });
const opus5 = backendModel('claude-opus-5', { display_name: 'Claude Opus 5', supports_reasoning: true, reasoning_efforts: claudeEfforts });
const menu: BackendModel[] = [astra, sol, opus5];

// What a vendor release brought: one model from each of two Sources.
const opus55Model = backendModel('claude-opus-5-5', { display_name: 'Claude Opus 5.5', supports_reasoning: true, reasoning_efforts: claudeEfforts });
const terraModel = backendModel('gpt-6.1-terra', { display_name: 'GPT-6.1 Terra', supports_reasoning: true, reasoning_efforts: gptEfforts });

const candidate = (
  id: string,
  display_name: string,
  efforts: string[],
  source: { id: string; name: string },
): ModelCandidate => ({
  id,
  display_name,
  reasoning_efforts: efforts,
  suppliers: [{ source_id: source.id, source_name: source.name, model_id: id }],
  origin: 'provider',
});

const claudeApi = { id: 'src_claude_api', name: 'Claude API' };
const chatgpt = { id: 'src_chatgpt_pro', name: 'ChatGPT Pro' };

const opus55Candidate = candidate('claude-opus-5-5', 'Claude Opus 5.5', claudeEfforts, claudeApi);
const terraCandidate = candidate('gpt-6.1-terra', 'GPT-6.1 Terra', gptEfforts, chatgpt);

// A longer menu, for where the opened hint goes: count line and names together at the end of the list,
// scrolling with it.
const longMenu: BackendModel[] = [
  ...menu,
  backendModel('gpt-5.6-terra', { display_name: 'GPT-5.6 Terra', supports_reasoning: true, reasoning_efforts: gptEfforts }),
  backendModel('gpt-5.6-luna', { display_name: 'GPT-5.6 Luna', supports_reasoning: true, reasoning_efforts: gptEfforts }),
  backendModel('gpt-5.5', { display_name: 'GPT-5.5', supports_reasoning: true, reasoning_efforts: gptEfforts }),
  backendModel('claude-sonnet-5', { display_name: 'Claude Sonnet 5', supports_reasoning: true, reasoning_efforts: claudeEfforts }),
  backendModel('claude-haiku-5', { display_name: 'Claude Haiku 5', supports_reasoning: true, reasoning_efforts: claudeEfforts }),
];

const openTrigger = 'button:has([data-route-trigger-parts])';
const openCountLine = '[data-new-models] button[aria-expanded]';

type MenuState = {
  title: string;
  models: BackendModel[];
  current: string;
  hints: ModelCandidate[];
  hover?: string;
  extraClicks?: string[];
};

const states: Record<string, MenuState> = {
  one: {
    title: '一个新模型：行里直接写名字和「添加」',
    models: menu,
    current: astra.id,
    hints: [opus55Candidate],
  },
  two: {
    title: '两个新模型：「有 2 个新模型可以添加」',
    models: menu,
    current: astra.id,
    hints: [opus55Candidate, terraCandidate],
  },
  'two-open': {
    title: '两个新模型 · 点开：逐个写名字，各带「添加」',
    models: menu,
    current: astra.id,
    hints: [opus55Candidate, terraCandidate],
    extraClicks: [openCountLine],
  },
  'long-open': {
    title: '八个模型时点开：计数行和名字一起接在列表末尾，随列表滚动',
    models: longMenu,
    current: astra.id,
    hints: [opus55Candidate, terraCandidate],
    extraClicks: [openCountLine],
  },
  'two-added': {
    title: '点「添加」也切换了这个会话的模型：下一条消息起用 Claude Opus 5.5，思考强度跟着它；提示行缩成剩下的一个',
    models: [...menu, opus55Model],
    current: opus55Model.id,
    hints: [terraCandidate],
  },
  'all-added': {
    title: '最后一个也添加了：提示行消失',
    models: [...menu, opus55Model, terraModel],
    current: terraModel.id,
    hints: [],
  },
  close: {
    title: '关闭：× 悬停写「不再提示」',
    models: menu,
    current: astra.id,
    hints: [opus55Candidate, terraCandidate],
    hover: '[data-hint-close]',
  },
  closed: {
    title: '点了 × 之后：菜单回到原样（模型仍可在 设置 › 模型 添加）',
    models: menu,
    current: astra.id,
    hints: [opus55Candidate, terraCandidate],
    extraClicks: ['[data-hint-close]'],
  },
};

function menuFixtures(state: MenuState) {
  const vibey = agent({
    backend: 'vibey',
    cliPresent: false,
    order: [chatgptPro, relayGpt, relayClaude],
    catalog: state.models,
  });
  return chatFixtures({
    session: { title: 'Inbox 未读数', model: state.current, reasoning_effort: 'high' },
    messages,
    api: {
      '/api/models/agents/vibey/models': ok({ agent: vibey }),
      '/api/models/agents/vibey/models/candidates': ok({
        candidates: {
          builtin: [],
          providers: state.hints,
          in_list: [],
          new_model_ids: state.hints.map((item) => item.id),
        },
      }),
      'PUT /api/home/preferences': ok({ preferences: DEFAULT_HOME_PREFERENCES }),
    },
  });
}

const menuFrames: FrameSpec[] = Object.entries(states).flatMap(([name, state]) => {
  const click = [openTrigger, ...(state.extraClicks ?? [])];
  const fixtures = menuFixtures(state);
  return [
    {
      name,
      title: `Vibey 模型菜单 · ${state.title}`,
      width: 1192,
      height: 760,
      status: 'shipped' as const,
      route: chatRoute(),
      fixtures,
      click,
      hover: state.hover,
      render: chatDesktop,
    },
    // A phone has no hover: × is a plain control there, so the close state is the row as drawn.
    ...(state.hover
      ? []
      : [
          {
            name: `${name}-phone`,
            title: `Vibey 模型菜单 · ${state.title} · 手机`,
            width: 390,
            height: 844,
            status: 'shipped' as const,
            route: chatRoute(),
            fixtures,
            click,
            render: chatPhone,
          },
        ]),
  ];
});

// Settings › 模型 › 添加模型 for Vibey: the new models first, with who lists them; the Sources' folds
// below hold the rest, so a model is offered once.
const settingsCandidates = ok({
  candidates: {
    builtin: [],
    providers: [
      opus55Candidate,
      terraCandidate,
      candidate('gpt-5.6-terra', 'GPT-5.6 Terra', [], chatgpt),
      candidate('gpt-5.5', 'GPT-5.5', [], chatgpt),
      candidate('claude-sonnet-5', 'Claude Sonnet 5', [], claudeApi),
      candidate('claude-haiku-5', 'Claude Haiku 5', [], claudeApi),
    ],
    in_list: [],
    new_model_ids: [opus55Candidate.id, terraCandidate.id],
  },
});

const none = new Set<string>();
const settingsRender = () => (
  <BackendModelPickerDialog
    open
    backend="vibey"
    listedIds={none}
    onCancel={() => {}}
    onAdd={() => {}}
    onCustom={() => {}}
  />
);
const settingsFixtures = { api: { '/api/models/agents/vibey/models/candidates': settingsCandidates } };

const designFrames = frames([
  ...menuFrames,
  {
    name: 'settings-add',
    title: '设置 › 模型 › 添加 Vibey 模型：新模型排在最前',
    width: 1000,
    height: 820,
    status: 'shipped',
    fixtures: settingsFixtures,
    render: settingsRender,
  },
  {
    name: 'settings-add-phone',
    title: '设置 › 模型 › 添加 Vibey 模型：新模型排在最前 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    fixtures: settingsFixtures,
    render: settingsRender,
  },
]);

export default designFrames;
