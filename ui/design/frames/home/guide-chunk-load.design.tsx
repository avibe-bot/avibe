// Home guide chunk-load recovery (ui/design: home/guide-chunk-load/*): when the
// lazy HomeGuide chunk fails to load on an offline or stale tab, MainBotHome
// replaces that slot with HomeGuideChunkLoadFallback — a compact inline card
// with a single Reload action, keeping the greeting and composer intact.
import { Translation } from 'react-i18next';

import { HomeGreeting } from '@/components/home/HomeGreeting';
import { HomeLayout } from '@/components/home/HomeLayout';
import { HomeGuideChunkLoadFallback } from '@/components/home/MainBotHome';
import { Composer } from '@/components/workbench/Composer';
import { MAIN_BOT_SESSION_ID } from '@/lib/bots';

import { frames } from '../../frame';
import { demoBots, type WorkbenchFixtures } from '../../shell/fixtures';
import { agentsApi, mainRunningFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { homeFactsApi, phoneShell, workbenchFixtures } from '../workbench/fixtures';

const noopSend = async () => false;
const mainBot = demoBots[0];

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const langConfig = { ...settingsConfig, platforms: { ...settingsConfig.platforms, enabled: ['slack'] }, language: isEn ? 'en' : 'zh' };

const readyFacts = { model: true, push: false, computerUse: true, chatApps: true, paired: true };

const homeFixtures = (desktopShell: boolean): WorkbenchFixtures =>
  workbenchFixtures(
    { ...agentsApi, ...homeFactsApi(readyFacts), '/api/config': langConfig },
    { ...mainRunningFixtures, desktopShell },
  );

const renderHome = phoneShell(
  '/',
  <Translation>
    {(t) => {
      const name = mainBot.display_name || t('bots.mainDefaultName');
      return (
        <HomeLayout>
          <HomeGreeting bot={mainBot} name={name} introduce={false} />
          <HomeGuideChunkLoadFallback />
          <div className="flex flex-col gap-2">
            <Composer
              layout="stacked"
              sessionId={MAIN_BOT_SESSION_ID}
              onSend={noopSend}
              placeholder={t('workbench.home.placeholder', { name })}
              holdPlaceholder={t('voice.composer.botPlaceholder', { name })}
              voiceTarget={{ name, avatar: mainBot.avatar ?? null }}
            />
          </div>
        </HomeLayout>
      );
    }}
  </Translation>,
);

const designFrames = frames([
  {
    name: 'desktop',
    title: '首页 · 桌面 1440×900 · 引导模块加载失败：紧凑行内刷新卡片，不推走输入框',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/',
    fixtures: homeFixtures(true),
    render: renderHome,
  },
  {
    name: 'phone',
    title: '首页 · 手机 390×844 · 引导模块加载失败：紧凑行内刷新卡片，仅保留刷新主操作',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/',
    fixtures: homeFixtures(false),
    render: renderHome,
  },
]);

export default designFrames;
