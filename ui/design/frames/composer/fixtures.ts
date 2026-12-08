// The conversations the hold-to-talk frames draw: the security lead's (a Bot) and the cache-fix
// Session in avibe (an ordinary Session). Speech is available, so the composer shows its mic.
import type { WorkbenchMessage } from '@/context/ApiContext';
import { VOICE_MESSAGE_METADATA } from '@/lib/voiceMessage';

import { botConversationApi, message, session, type WorkbenchFixtures } from '../../shell/fixtures';
import { agentsApi, csoTranscript, team, teamFixtures } from '../../shell/teamFixtures';

const cso = team.find((each) => each.handle === 'cso')!;

/** Where a hold would not record (the keyboard is up, a take waits for a decision), the placeholder
 *  is the plain one. A static frame has no focus and no live take, so it says so through the copy. */
const noHint = {
  'voice.composer.placeholder': { zh: '输入消息…', en: 'Type a message…' },
  'voice.composer.botPlaceholder': { zh: '给{{name}}发消息…', en: 'Message {{name}}…' },
};

/** A file staged in the composer with no text: a hold still records, and it goes with the message. */
export const staged = 'avault-依赖扫描.png';

// No Cloud token is minted in a frame: the composer only prewarms it.
const speech = { '/api/asr/status': { available: true }, '/api/cloud/token': { ok: false } };

/** What the user says to the security lead, as the recognizer streams it. */
export const said = {
  text: '令牌刷新那条先修吧，修完跑一遍回归，',
  stash: '有问题直接找产品经理',
  final: '令牌刷新那条先修吧，修完跑一遍回归，有问题直接找产品经理。',
};

/** A take that runs on: the transcript outgrows the card and scrolls. */
export const saidLong = {
  text:
    '令牌刷新那条先修吧，修完跑一遍回归，有问题直接找产品经理。另外登录页那个第三方脚本也看一下，' +
    '能不能换成我们自己托管的版本，换之前先把影响范围列给我。还有 avault 的依赖升级，' +
    '如果要动到签名那部分，先别合，等我周一看过再说。依赖扫描也加进每晚的任务里，扫出高危直接告诉我，' +
    '不用等周报。最后把这周的审计结论整理成一页，',
  stash: '发到产品经理那边一份',
};

/** What the user says in the cache-fix Session. */
export const saidSession = {
  text: '把清理旧工具结果那段加个回归测试，',
  stash: '然后跑一下全量',
};

/** What is typed when a press must stay the system's. */
export const typed = '帮我看一下令牌刷新的修复方案';

/** The security lead's conversation, with the composer as the frame needs it. */
export function csoFixtures({
  messages = csoTranscript,
  running = false,
  draft = '',
  hint = true,
}: { messages?: WorkbenchMessage[]; running?: boolean; draft?: string; hint?: boolean } = {}): WorkbenchFixtures {
  const api = botConversationApi(cso, team, messages, running);
  const bootstrap = api[`/api/sessions/${cso.session_id}/bootstrap`] as Record<string, unknown>;
  return {
    ...teamFixtures,
    botStatus: { ...teamFixtures.botStatus, ...(running ? { [cso.session_id]: 'running' as const } : {}) },
    unreadBySession: { ses_main: 1, ses_demo_cache: 3 },
    api: {
      ...agentsApi,
      ...api,
      [`/api/sessions/${cso.session_id}/bootstrap`]: { ...bootstrap, draft: { text: draft, updated_at: null } },
      ...speech,
    },
    copy: hint ? undefined : noHint,
  };
}

/** The conversation once the spoken message is in: the security lead is on it. */
export const csoSentMessages = [...csoTranscript, { ...message('ses_cso', 'c3', 'user', said.final, 0), metadata: { ...VOICE_MESSAGE_METADATA } }];

/** Dense multi-turn conversation filling the scroll area behind the arc discs for glass legibility checks. */
export const csoDenseMessages: WorkbenchMessage[] = [
  ...csoTranscript,
  message('ses_cso', 'c3', 'user', '令牌刷新的边界情况顺便核对一下：多设备同时刷新、旧 token 延迟到达、以及离线重连后的回退逻辑都要测到。', 14),
  message(
    'ses_cso',
    'c4',
    'agent',
    '已经逐项列出回归清单：1) 并发刷新只允许一次签发，其余复用新票据；2) 过期的旧 token 返回 401 且不覆盖已写入的新凭证；3) 离线恢复时先探测 /api/session 再决定重登还是续期。',
    11,
  ),
  message('ses_cso', 'c5', 'user', '第三方脚本自托管的方案也一起整理进这份审计里，周一下午评审前发出。', 8),
  message(
    'ses_cso',
    'c6',
    'agent',
    '好的，自托管清单包含静态资源哈希校验、CSP 白名单收紧、以及构建产物离线打包四项改动；目前已在本地回归环境验证通过，预计今天傍晚前整理成一页摘要同步给产品经理。',
    5,
  ),
  message('ses_cso', 'c7', 'user', '收到，记得把 avault 签名链路涉及的 PR 链接单独标出来，方便我逐条过目。', 2),
  message(
    'ses_cso',
    'c8',
    'agent',
    '明白，已把 avault 签名与密钥边界相关的提交单独分组，并在每一条后面附上本地回归记录与影响范围说明，方便你直接对照检查。',
    1,
  ),
];

const turnState = { in_flight: false, foreground: 'idle', native_turn_started: false, pending_input_count: 0, background_activities: [], pending_activity_output_count: 0, connection: 'connected' };

/** An ordinary Session in a project: the cache fix in avibe. */
export function sessionFixtures(): WorkbenchFixtures {
  const id = 'ses_demo_cache';
  const row = session(id, 'proj_avibe', '修复中途断缓存', { workdir: '/Users/demo/avibe' });
  const messages = [
    message(id, 's1', 'user', '中途断缓存的问题定位一下，先别改代码。', 40),
    message(id, 's2', 'agent', '定位到了：清理旧工具结果时把消息前缀截断了，下一轮请求就命中不了缓存。修复只需要保留前缀，PR 已开。', 21),
  ];
  return {
    ...teamFixtures,
    unreadBySession: { ses_main: 1, ses_cso: 2 },
    api: {
      ...agentsApi,
      [`/api/sessions/${id}`]: row,
      [`/api/sessions/${id}/bootstrap`]: {
        session: row,
        capabilities: { can_chat: true },
        agents: (agentsApi['/api/agents'] as { agents: unknown[] }).agents,
        default_agent_name: 'vibey',
        config: { ui: {} },
        messages,
        queued: [],
        next_after_id: null,
        next_before_id: null,
        draft: { text: '', updated_at: null },
        turn_state: turnState,
      },
      [`/api/sessions/${id}/turn-state`]: turnState,
      [`/api/show-pages/${id}/access`]: {
        ok: true, mode: 'unmanaged', ownership_status: 'unmanaged', access_level: 'private',
        can_use: true, can_manage: false, can_publish_public: false, group_ids: [],
      },
      '/api/vault/requests': { ok: true, requests: [] },
      ...speech,
    },
  };
}
