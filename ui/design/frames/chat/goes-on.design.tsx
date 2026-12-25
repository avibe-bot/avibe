// An earlier run broke off with an error and the Session goes on by itself: one quiet centred line says so
// where the new run begins, then the answer follows as usual. The row is the input Avibe itself admits
// (`failure_continuation`); its own text is for the Agent and is not drawn. Every sentence is made up.
import type { WorkbenchMessage } from '@/context/ApiContext';

import { frames } from '../../frame';
import { settingsConfig } from '../settings/fixtures';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, message, userSays } from './fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = (zh: string, en: string) => (isEn ? en : zh);

const goesOn: WorkbenchMessage = {
  ...message('harness', 'harness', '[An earlier Turn failed. Continue.]', 2),
  author_name: 'failure_continuation',
};

const fixtures = chatFixtures({
  session: { title: pick('发布清单', 'Release checklist') },
  messages: [
    userSays(pick('把这周的发布清单发一下。', 'Share this week’s release checklist.'), 4),
    goesOn,
    agentSays(pick('这周要发的有三项：试用登录、新的发布清单模板、桌面端的签名。', 'Three things ship this week: trial sign-in, the new checklist template and the Desktop signature.'), 1),
  ],
  api: { '/api/config': { ...settingsConfig, language: undefined } },
});

const base = { status: 'shipped' as const, route: chatRoute(), fixtures };

const designFrames = frames([
  { ...base, width: 1192, height: 720, name: 'desktop', title: '桌面 · 前面有一轮出错中断了，自己接着做', render: chatDesktop },
  { ...base, width: 390, height: 844, name: 'phone', title: '手机 · 前面有一轮出错中断了，自己接着做', render: chatPhone },
]);

export default designFrames;
