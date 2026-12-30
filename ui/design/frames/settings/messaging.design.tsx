// Settings · Messages: input enhancement, Agent context, and work feedback defaults.
import { SettingsMessagingPage } from '@/components/settings/SettingsMessagingPage';

import { frames } from '../../frame';
import { settingsConfig, settingsFixtures, settingsPage } from './fixtures';

const page = settingsPage('messages', <SettingsMessagingPage />);
const route = '/settings/messages';

const designFrames = frames([
  {
    name: 'default',
    title: '设置 · 消息',
    width: 1440,
    height: 1520,
    status: 'shipped',
    route,
    fixtures: settingsFixtures(),
    render: page,
  },
  {
    name: 'phone',
    title: '设置 · 消息 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route,
    fixtures: settingsFixtures(),
    render: page,
  },
  {
    name: 'read-aloud',
    title: '设置 · 消息 · 消息能念出来的 Avibe：这个开关也管念',
    width: 390,
    height: 844,
    status: 'shipped',
    route,
    fixtures: settingsFixtures({
      '/api/config': { ...settingsConfig, remote_access: { ...settingsConfig.remote_access, vibe_cloud: { ...settingsConfig.remote_access.vibe_cloud, paired: true } } },
      '/api/asr/status': { available: true, max_file_bytes: null, consent: 'granted', read_aloud: { consent: 'granted' } },
    }),
    render: page,
  },
]);

export default designFrames;
