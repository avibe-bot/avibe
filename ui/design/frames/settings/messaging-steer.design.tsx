// Settings · Messages: the switch that gives a message to a working Session the delivery a Bot's chat
// has (`ui.steer_session_messages`), in its own 「发送」 panel between 「工作反馈」 and 「回复体验」.
//
// Off (default): a message sent while a Session works waits in the queue, as today. On: it reaches the
// Session at once. A role that manages the instance (Owner, Member) turns it on or off; a Viewer sees it
// as it is, greyed. The
// words are proposed in two wordings, each a label and one line of what the person gets:
//   A  「立即送达」 / Deliver right away: 「Agent 工作时，你的消息马上送到，不用排队。」
//   B  「随时插话」 / Talk anytime:      「Agent 工作时发的消息会直接送到它那里。」
// A is what the code reads today (`dashboard.steerSessionMessages`); B is drawn through the frame's
// `copy`, and moves to `src/i18n` in its place if it is the one chosen.
import { SettingsMessagingPage } from '@/components/settings/SettingsMessagingPage';
import en from '@/i18n/en.json';

import { frames, type FrameSpec } from '../../frame';
import { copyFor } from '../desktop/instances-fixtures';
import { settingsConfig, settingsFixtures, settingsPage } from './fixtures';

type Lang = 'zh' | 'en';
type Wording = 'a' | 'b';

const page = settingsPage('messages', <SettingsMessagingPage />);
const route = '/settings/messages';

// Wording B, by locale key. Each frame draws one language, so both sides carry that language's text.
const wordingB: Record<Lang, Record<string, { zh: string; en: string }>> = {
  zh: {
    'dashboard.steerSessionMessages': { zh: '随时插话', en: '随时插话' },
    'dashboard.steerSessionMessagesHint': { zh: 'Agent 工作时发的消息会直接送到它那里。', en: 'Agent 工作时发的消息会直接送到它那里。' },
  },
  en: {
    'dashboard.steerSessionMessages': { zh: 'Talk anytime', en: 'Talk anytime' },
    'dashboard.steerSessionMessagesHint': { zh: 'Messages you send while an Agent is working go straight to it.', en: 'Messages you send while an Agent is working go straight to it.' },
  },
};

const fixtures = (lang: Lang, wording: Wording, on: boolean) => settingsFixtures(
  on ? { '/api/config': { ...settingsConfig, ui: { ...settingsConfig.ui, steer_session_messages: true } } } : {},
  { copy: { ...(lang === 'en' ? copyFor(en) : {}), ...(wording === 'b' ? wordingB[lang] : {}) } },
);

const frame = (wording: Wording, lang: Lang, device: 'desktop' | 'phone', on = false): FrameSpec => ({
  name: `${wording}-${lang}-${device}${on ? '-on' : ''}`,
  title: `设置 · 消息 · 「发送」开关 · 措辞 ${wording.toUpperCase()} · ${lang === 'zh' ? '中文' : 'English'} · ${device === 'desktop' ? '桌面' : '手机'}${on ? ' · 已开启' : ''}`,
  width: device === 'desktop' ? 1440 : 390,
  height: device === 'desktop' ? 1600 : 1700,
  status: 'proposed',
  route,
  fixtures: fixtures(lang, wording, on),
  render: page,
});

const designFrames = frames([
  ...(['a', 'b'] as const).flatMap((wording) => (['zh', 'en'] as const).flatMap((lang) => [
    frame(wording, lang, 'desktop'),
    frame(wording, lang, 'phone'),
  ])),
  frame('a', 'zh', 'desktop', true),
  frame('a', 'en', 'phone', true),
]);

export default designFrames;
