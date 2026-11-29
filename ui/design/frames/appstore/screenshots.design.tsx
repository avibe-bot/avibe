// App Store 1.0 screenshots (owner, 2026-11-30): the iOS App's own screens, as the shipped
// components draw them with clean fixture data, at the 6.9-inch size. Shot with
// `npm run design:shot -- appstore --scale 3`, so each is 1320×2868; the captions are added
// above each shot outside the frame. The Chinese set reuses shipped frames, only resized; the
// English set draws the same screens with English demo content.
import { HealthLandingView } from '@/components/health/HealthRequest';
import { InboxPage } from '@/components/workbench/InboxPage';

import dashboardPage from '../../assets/show-page-dashboard-phone.svg';
import dashboardPageZh from '../../assets/show-page-dashboard-phone-zh.svg';
import { frames, type FrameSpec } from '../../frame';
import { botConversationApi, inboxRow, IPHONE_17_PRO_MAX, message } from '../../shell/fixtures';
import { HeldComposer } from '../../shell/HeldComposer';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { agentsApi, mainRunningFixtures, team, teamFixtures } from '../../shell/teamFixtures';
import holdMobile from '../composer/hold-mobile.design';
import healthLanding from '../health/landing.design';
import inboxPage from '../inbox/inbox-page.design';
import switcher from '../mobile-app/switcher.design';
import botConversation from '../mobile/bot-conversation.design';
import showSharing from '../show-pages/ios-sharing.design';
import { showPages } from '../show-pages/fixtures';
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

// The same team in English.
const names: Record<string, [string, string]> = {
  cso: ['Security Lead', 'Dependency and permission audits, weekly report'],
  pm: ['Product Manager', 'Backlog and priorities'],
  research: ['Market Researcher', 'Competitors and market news, every Friday'],
};
const teamEn = team.map((each) => (names[each.handle] ? { ...each, display_name: names[each.handle][0], role: names[each.handle][1] } : each));
const mainEn = teamEn.find((each) => each.handle === 'main')!;
const csoEn = teamEn.find((each) => each.handle === 'cso')!;
const inboxEn = [
  inboxRow('ses_main', null, '', 'The security review is the last step before Monday’s launch. Shall I book the Security Lead?', 4, 1),
  inboxRow('ses_cso', null, 'Security Lead', 'Found 2 high-severity issues in avault’s dependencies. **Upgrading to 0.7.0** fixes both. Open a PR?', 6, 2),
  inboxRow('ses_demo_cache', 'avibe', 'Fix the broken cache', 'The prefix broke where old tool results are cleaned up. PR #3141 is open for your review.', 12, 3),
  inboxRow('ses_pm', null, 'Product Manager', 'The backlog is sorted by priority. The top three need your call.', 25, 1),
  inboxRow('ses_research', null, 'Market Researcher', 'This week: two competitors shipped desktop agents.', 180),
];
const mainTranscriptEn = [
  message('ses_main', 'm1', 'user', 'Morning! What’s on today?', 9),
  message('ses_main', 'm2', 'agent', 'The new onboarding goes live on Monday. The Product Manager is updating the launch checklist, and the new trial sign-in still needs a security review. I’ve handed it to the Security Lead; the result is due today.', 8),
  message('ses_main', 'm3', 'agent', 'The security review is the last step before Monday’s launch. Shall I book the Security Lead?', 4),
];
const csoTranscriptEn = [
  message('ses_cso', 'c1', 'user', 'Please check the new trial sign-in and give me a verdict before Monday.', 40),
  message('ses_cso', 'c2', 'agent', 'Found 2 high-severity issues in avault’s dependencies. I’ve written up the fix and its impact: the token refresh path needs the upgrade first; sign-in itself is fine.', 12),
];
const teamEn_ = { ...teamFixtures, bots: teamEn, inboxSessions: inboxEn };

const designFrames = frames([
  // 1. A conversation with your AI partner.
  shot(botConversation, 'main-running', '1-conversation-zh', 'App Store 1 · Conversation · 中文'),
  own('1-conversation-en', 'App Store 1 · Conversation · English', {
    route: '/chat/ses_main',
    fixtures: { ...mainRunningFixtures, bots: teamEn, inboxSessions: inboxEn, api: { ...agentsApi, ...botConversationApi(mainEn, teamEn, mainTranscriptEn, true) } },
    render: () => <PhoneConversation />,
  }),
  // 2. Hold to talk.
  shot(holdMobile, 'd-recording', '2-hold-to-talk-zh', 'App Store 2 · Hold to talk · 中文'),
  own('2-hold-to-talk-en', 'App Store 2 · Hold to talk · English', {
    route: '/chat/ses_cso',
    fixtures: {
      ...teamEn_,
      unreadBySession: { ses_main: 1, ses_demo_cache: 3 },
      api: { ...agentsApi, ...botConversationApi(csoEn, teamEn, csoTranscriptEn), '/api/asr/status': { available: true }, '/api/cloud/token': { ok: false } },
    },
    render: () => (
      <PhoneConversation overlay={<HeldComposer pointer="touch" to={{ bot: 'cso' }} hold={{ phase: 'recording', text: 'Fix the token refresh first, then run the regression suite. ', stash: 'If anything breaks, check with the Product Manager', seconds: 6 }} />} />
    ),
  }),
  // 3. Inbox.
  shot(inboxPage, 'phone', '3-inbox-zh', 'App Store 3 · Inbox · 中文'),
  own('3-inbox-en', 'App Store 3 · Inbox · English', {
    route: '/inbox',
    fixtures: workbenchFixtures({ '/api/config': { ...settingsConfig, language: 'en' } }, { bots: teamEn, inboxSessions: inboxEn, unreadBySession: { ses_main: 1, ses_cso: 2, ses_demo_cache: 3, ses_pm: 1 } }),
    render: phoneShell('/inbox', <InboxPage onOpenSearch={() => {}} />),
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
  // 6. Connect Apple Health (the App's page for the Health notification), with every type it reads.
  shot(healthLanding, 'phone', '6-health', 'App Store 6 · Connect Apple Health', {
    render: phoneShell('/mobile/health/:requestId', <HealthLandingView state="authorize" metrics={healthMetrics} minimumHealthVersion={2} />),
  }),
]);

export default designFrames;
