// App Store 1.0 screenshots (owner, 2026-11-30): the iOS App's own screens, as the shipped
// components draw them with clean fixture data, at the 6.9-inch size. Shot with
// `npm run design:shot -- appstore --scale 3`, so each is 1320×2868; the captions are added
// above each shot outside the frame. The Chinese set reuses shipped frames, only resized; the
// English set draws the same screens with English demo content.
import { HealthLandingView } from '@/components/health/HealthRequest';
import { InboxPage } from '@/components/workbench/InboxPage';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';

import dashboardPage from '../../assets/show-page-dashboard-phone.svg';
import dashboardPageZh from '../../assets/show-page-dashboard-phone-zh.svg';
import { frames, type FrameSpec } from '../../frame';
import { botConversationApi, inboxRow, IPHONE_17_PRO_MAX, message } from '../../shell/fixtures';
import { HeldComposer } from '../../shell/HeldComposer';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, mainRunningFixtures, team, teamFixtures } from '../../shell/teamFixtures';
import healthLanding from '../health/landing.design';
import switcher from '../mobile-app/switcher.design';
import showSharing from '../show-pages/ios-sharing.design';
import { showPages } from '../show-pages/fixtures';
import { copyFor } from '../desktop/instances-fixtures';
import { settingsConfig } from '../settings/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';

const shot = (from: FrameSpec[], source: string, name: string, title: string, change: Partial<FrameSpec> = {}): FrameSpec => {
  const spec = from.find((frame) => frame.name === source);
  if (!spec) throw new Error(`appstore/screenshots: no frame "${source}"`);
  return { ...spec, ...IPHONE_17_PRO_MAX, name, title, status: 'shipped', themes: ['light'], ...change };
};
const own = (name: string, title: string, spec: Pick<FrameSpec, 'fixtures' | 'route' | 'render'>): FrameSpec => ({
  ...IPHONE_17_PRO_MAX, name, title, status: 'shipped', themes: ['light'], ...spec,
});

/** Every type a Health connection reads since #4397 (a request names them; the view's default is the first four). */
const healthMetrics = ['steps', 'activity', 'workouts', 'sleep', 'heart_rate', 'resting_heart_rate', 'hrv'];

type Lang = 'zh' | 'en';
const byLang = <T,>(lang: Lang, zh: T, en: T) => (lang === 'en' ? en : zh);

// Store shots name no model (Product, 11-30): every Agent runs its backend's default, so the
// composer's trigger shows the real no-model state, 「模型」/"Model", and no effort.
const unset = { model: null, reasoning_effort: null };
const noModel = (api: Record<string, unknown>): Record<string, unknown> => Object.fromEntries(Object.entries(api).map(([key, value]) => {
  if (!value || typeof value !== 'object') return [key, value];
  const v = { ...(value as Record<string, unknown>) };
  // A Session's own route (GET /api/sessions/<id>, and the bootstrap's session).
  if ('model' in v) Object.assign(v, unset);
  if (v.session && typeof v.session === 'object') v.session = { ...(v.session as object), ...unset };
  if (Array.isArray(v.agents)) v.agents = (v.agents as Record<string, unknown>[]).map((agent) => ({ ...agent, ...unset }));
  return [key, v];
}));

// The team in each language. Neutral partner work only (Product, 11-30): a launch checklist, a PR
// ready for review, a weekly report, market news; no vulnerabilities, no real component names.
const names: Record<string, [string, string]> = {
  cso: ['Security Lead', 'Reviews sign-in and permissions, weekly report'],
  pm: ['Product Manager', 'Backlog and priorities'],
  research: ['Market Researcher', 'Competitors and market news, every Friday'],
};
const teamFor = (lang: Lang) => (lang === 'zh' ? team : team.map((each) => (names[each.handle] ? { ...each, display_name: names[each.handle][0], role: names[each.handle][1] } : each)));
const inboxFor = (lang: Lang) => [
  inboxRow('ses_pm', null, byLang(lang, '产品经理', 'Product Manager'), byLang(lang, '发布清单整理好了：12 项完成 9 项，**剩下三项**都有负责人和截止时间。', 'The launch checklist is ready: 9 of 12 done, and **the last three** each have an owner and a due date.'), 6, 2),
  inboxRow('ses_site', 'website', byLang(lang, '首页改版', 'Homepage redesign'), byLang(lang, '新首页做好了，PR #128 已就绪，等你 review。', 'The new homepage is built. PR #128 is ready for your review.'), 12, 3),
  inboxRow('ses_main', null, '', byLang(lang, '本周周报写好了，要现在发给团队吗？', 'This week’s report is written. Send it to the team now?'), 18, 1),
  inboxRow('ses_cso', null, byLang(lang, '首席安全官', 'Security Lead'), byLang(lang, '新登录流程的审查完成了，可以按计划周一上线。', 'The review of the new sign-in flow is done. It can go live on Monday as planned.'), 40, 1),
  inboxRow('ses_research', null, byLang(lang, '市场研究员', 'Market Researcher'), byLang(lang, '本周行业动态：两家公司发布了桌面 Agent。', 'This week: two companies shipped desktop agents.'), 180),
];
const mainTranscriptFor = (lang: Lang) => [
  message('ses_main', 'm1', 'user', byLang(lang, '早，今天有什么安排？', 'Morning! What’s on today?'), 9),
  message('ses_main', 'm2', 'agent', byLang(lang, '新版欢迎流程周一上线：产品经理在收尾发布清单，首页改版的 PR 也等你看一眼。本周周报我已经写好了。', 'The new onboarding goes live on Monday. The Product Manager is wrapping up the launch checklist, and the homepage PR is waiting for your look. I’ve written this week’s report.'), 8),
  message('ses_main', 'm3', 'agent', byLang(lang, '要我现在把周报发给团队吗？', 'Shall I send the report to the team now?'), 4),
];
const pmTranscriptFor = (lang: Lang) => [
  message('ses_pm', 'p1', 'user', byLang(lang, '帮我整理一下周一发布的清单，今天下班前给我。', 'Please put together Monday’s launch checklist by end of day.'), 40),
  message('ses_pm', 'p2', 'agent', byLang(lang, '发布清单整理好了：12 项完成 9 项。剩下的文案定稿、商店截图和发布公告，各有负责人和截止时间。', 'The launch checklist is ready: 9 of 12 are done. The final copy, the store screenshots and the announcement each have an owner and a due date.'), 12),
];
const spokenFor = (lang: Lang) => byLang(lang,
  { text: '文案定稿交给我，截图让设计周五前出，', stash: '公告等我看过再发' },
  { text: 'I’ll take the final copy. Ask design for the screenshots by Friday, ', stash: 'and hold the announcement until I’ve read it' });
// Shot 6b (an alternative for the owner): the main Bot answers from synced Health data. Synthetic
// numbers, a friendly tone, one gentle suggestion; no medical claims.
const healthChatFor = (lang: Lang) => [
  message('ses_main', 'h1', 'user', byLang(lang, '这周我睡得怎么样，走得够吗？', 'How did I sleep and move this week?'), 6),
  message('ses_main', 'h2', 'agent', byLang(lang,
    '看了你同步过来的健康数据：\n\n- 昨晚睡了 **7 小时 12 分**，比这周平均多 25 分钟。\n- 这周日均 **8,460 步**，周三最多，走了 11,200 步。\n\n周末可以找一天出去多走走，把这周的步数再往上提一点。',
    'Here’s what your synced Health data shows:\n\n- Last night you slept **7 h 12 min**, 25 minutes more than your average this week.\n- You averaged **8,460 steps** a day; Wednesday was your best at 11,200.\n\nMaybe plan a longer walk one day this weekend to round off the week?'), 5),
  // The follow-up: the Agent sets a reminder (a Harness Task), something it really does.
  message('ses_main', 'h3', 'user', byLang(lang, '好，周六上午帮我留一小时散步', 'OK, keep an hour free on Saturday morning for a walk'), 2),
  message('ses_main', 'h4', 'agent', byLang(lang, '已经记下：周六 9:00–10:00 散步。前一晚我会提醒你。', 'Done: Saturday 9:00–10:00, walk. I’ll remind you the evening before.'), 1),
];
const config = (lang: Lang) => ({ '/api/config': { ...settingsConfig, language: lang } });
// The UI's own words in the frame's language, whatever language the capture runs in (a conversation
// frame has no AppShell to adopt `/api/config`'s).
const copy = (lang: Lang) => copyFor(lang === 'en' ? en : zh);

const designFrames = frames([
  ...(['en', 'zh'] as const).flatMap((lang): FrameSpec[] => {
    const bots = teamFor(lang);
    const main = bots.find((each) => each.handle === 'main')!;
    const pm = bots.find((each) => each.handle === 'pm')!;
    const inbox = inboxFor(lang);
    return [
      // 1. A conversation with your AI partner, which is still working.
      own(`1-conversation-${lang}`, `App Store 1 · Conversation · ${lang}`, {
        route: '/chat/ses_main',
        fixtures: { ...mainRunningFixtures, bots, inboxSessions: inbox, copy: copy(lang), api: noModel({ ...agentsApi, ...botConversationApi(main, bots, mainTranscriptFor(lang), true), ...config(lang) }) },
        render: () => <PhoneConversation />,
      }),
      // 2. Hold to talk, to the Product Manager.
      own(`2-hold-to-talk-${lang}`, `App Store 2 · Hold to talk · ${lang}`, {
        route: '/chat/ses_pm',
        fixtures: {
          ...teamFixtures,
          bots,
          inboxSessions: inbox,
          copy: copy(lang),
          botStatus: {},
          unreadBySession: { ses_main: 1, ses_site: 3 },
          api: noModel({ ...agentsApi, ...botConversationApi(pm, bots, pmTranscriptFor(lang)), '/api/asr/status': { available: true }, '/api/cloud/token': { ok: false }, ...config(lang) }),
        },
        render: () => (
          <PhoneConversation overlay={<HeldComposer pointer="touch" to={{ bot: 'pm' }} hold={{ phase: 'recording', ...spokenFor(lang), seconds: 6 }} />} />
        ),
      }),
      // 3. Inbox.
      own(`3-inbox-${lang}`, `App Store 3 · Inbox · ${lang}`, {
        route: '/inbox',
        fixtures: workbenchFixtures(config(lang), { bots, inboxSessions: inbox, copy: copy(lang), unreadBySession: { ses_pm: 2, ses_site: 3, ses_main: 1, ses_cso: 1 } }),
        render: phoneShell('/inbox', <InboxPage onOpenSearch={() => {}} />),
      }),
    ];
  }),
  // 4. A Show Page open in the App (the sharing frame without its menu), a page an agent built for a phone.
  ...(['en', 'zh'] as const).map((lang) => {
    const spec = shot(showSharing, `menu-${lang}`, `4-show-page-${lang}`, `App Store 4 · A Show Page in the App · ${lang}`, { click: undefined });
    const fixtures = spec.fixtures ?? {};
    const sid = showPages[0].session_id;
    const title = lang === 'en' ? 'Weekly report' : '周报看板';
    const api = fixtures.api ?? {};
    return {
      ...spec,
      fixtures: {
        ...fixtures,
        api: {
          ...api,
          [`/show/${sid}/`]: lang === 'en' ? dashboardPage : dashboardPageZh,
          [`/api/sessions/${sid}`]: { ...(api[`/api/sessions/${sid}`] as object), title },
          [`/api/show-pages/${sid}`]: { ...showPages[0], title },
        },
      },
    };
  }),
  // 5. Instances.
  ...(['en', 'zh'] as const).map((lang) => {
    const spec = shot(switcher, `sheet-default-${lang}`, `5-instances-${lang}`, `App Store 5 · Instances · ${lang}`);
    const fixtures = spec.fixtures ?? {};
    return { ...spec, fixtures: { ...fixtures, api: { ...fixtures.api, '/api/config': { ...settingsConfig, language: lang } } } };
  }),
  // 6b. The main Bot answers from Health data (alternative to 6).
  ...(['en', 'zh'] as const).map((lang): FrameSpec => {
    const bots = teamFor(lang);
    const main = bots.find((each) => each.handle === 'main')!;
    return own(`6b-health-chat-${lang}`, `App Store 6b · Health in a conversation · ${lang}`, {
      route: '/chat/ses_main',
      fixtures: {
        ...teamFixtures,
        bots,
        inboxSessions: inboxFor(lang),
        copy: copy(lang),
        botStatus: {},
        unreadBySession: { ses_pm: 2, ses_site: 3 },
        api: noModel({ ...agentsApi, ...botConversationApi(main, bots, healthChatFor(lang)), ...config(lang) }),
      },
      render: () => <PhoneConversation />,
    });
  }),
  // 6. Connect Apple Health (the App's page for the Health notification), with every type it reads.
  shot(healthLanding, 'phone', '6-health', 'App Store 6 · Connect Apple Health', {
    render: phoneShell('/mobile/health/:requestId', <HealthLandingView state="authorize" metrics={healthMetrics} minimumHealthVersion={2} />),
  }),
]);

export default designFrames;
