// Settings · Messages: the switch that gives a message to a working Session the delivery a Bot's chat
// has (`ui.steer_session_messages`), in its own 「发送」 panel between 「工作反馈」 and 「回复体验」.
//
// Approved 2026-12-15 (owner, wording A): 「立即送达」 / Deliver right away, with the line 「Agent 工作时，
// 你的消息马上送到，不用排队。」. Off (default): a message sent while a Session works waits in the queue,
// as today. On: it reaches the Session at once. A role that manages the instance (Owner, Member) turns it
// on or off; a Viewer sees it as it is, greyed.
import { SettingsMessagingPage } from '@/components/settings/SettingsMessagingPage';
import en from '@/i18n/en.json';

import { frames, type FrameSpec } from '../../frame';
import { copyFor } from '../desktop/instances-fixtures';
import { settingsConfig, settingsFixtures, settingsPage } from './fixtures';

type Lang = 'zh' | 'en';

const page = settingsPage('messages', <SettingsMessagingPage />);
const route = '/settings/messages';

const fixtures = (lang: Lang, on: boolean) => settingsFixtures(
  on ? { '/api/config': { ...settingsConfig, ui: { ...settingsConfig.ui, steer_session_messages: true } } } : {},
  lang === 'en' ? { copy: copyFor(en) } : {},
);

const frame = (lang: Lang, device: 'desktop' | 'phone', on = false): FrameSpec => ({
  name: `${lang}-${device}${on ? '-on' : ''}`,
  title: `设置 · 消息 · 「发送」开关 · ${lang === 'zh' ? '中文' : 'English'} · ${device === 'desktop' ? '桌面' : '手机'}${on ? ' · 已开启' : ''}`,
  width: device === 'desktop' ? 1440 : 390,
  height: device === 'desktop' ? 1600 : 1700,
  status: 'shipped',
  route,
  fixtures: fixtures(lang, on),
  render: page,
});

const designFrames = frames([
  ...(['zh', 'en'] as const).flatMap((lang) => [frame(lang, 'desktop'), frame(lang, 'phone')]),
  frame('zh', 'desktop', true),
  frame('en', 'phone', true),
]);

export default designFrames;
