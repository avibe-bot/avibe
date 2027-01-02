// Proposed: every member of an Avibe connects his own iPhone's Apple Health to it. What differs from the
// frames of mobile-app/disclosures: the sheet before he connects, one for the owner and every member, says
// where it goes, which kinds, and one sentence on who can read it (the rest behind the details button);
// the account row then says which Avibe it is synced to. The sheet is native: kit/ios-consent-sheets.tsx draws the stand-in; the account page is
// the shipped one. Both languages: `npm run design:shot -- mobile-app/members-health --lang en`.
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';

import { AccountPage, AccountSheetPage } from '@/mobile/MobileOnboarding';
import type { MobileInstance } from '@/mobile/bridge';

import { frames } from '../../frame';
import { AppleHealthDetails, AppleHealthSheet, SystemQuestion } from '../../kit/ios-consent-sheets';
import { NativeSheet } from '../../kit/mobile-instance-sheet';
import { IOS_APP_CAPABILITIES, IPHONE_17_PRO } from '../../shell/fixtures';
import { agentsApi, mainRunningFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { homeFactsApi, workbenchFixtures } from '../workbench/fixtures';
import { account, noop, personal, signedInSession } from './fixtures';

// A family's Avibe, and a member of it with his iPhone.
const family: MobileInstance = {
  ...personal,
  id: 'family',
  name: 'Zhou Family',
  host: 'zhou-family-app.avibe.bot',
  url: 'https://zhou-family-app.avibe.bot',
  relationship: 'shared',
  owner_email: 'Zhou Min',
};
const session = signedInSession([family], family.id);

const pageFixtures = { bots: [], api: { '/api/session': { remote: true, authenticated: true, email: account.email } } };
const homeFixtures = workbenchFixtures({
  ...agentsApi,
  ...homeFactsApi({ model: true, push: false, computerUse: true, chatApps: true, paired: true }),
  '/api/session': { remote: true, authenticated: true, email: account.email },
  '/api/config': { ...settingsConfig, language: undefined },
}, { ...mainRunningFixtures, nativeShell: { ...IOS_APP_CAPABILITIES, instancePresentation: 1 }, nativeInstanceName: family.name });

type Health = Parameters<typeof AccountPage>[0]['health'];
const accountPage = (health: Health) => (
  <AccountPage
    session={session}
    busy={false}
    locked={false}
    errorKey={null}
    licenses={false}
    showCurrent
    onBack={noop}
    onSwitch={noop}
    onLogout={noop}
    onLicenses={noop}
    onAccountData={noop}
    health={health}
  />
);
const accountSheet = (health: Health) => () => (
  <NativeSheet>
    <AccountSheetPage
      session={session}
      busy={false}
      locked={false}
      errorKey={null}
      licenses
      onClose={noop}
      onBack={noop}
      onSwitch={noop}
      onLogout={noop}
      onLicenses={noop}
      onAccountData={noop}
      onSwitchInstance={noop}
      health={health}
    />
  </NativeSheet>
);

/** The one short sheet, for the owner and for every member who may connect: its sentence is true for both. */
function Sheet() {
  const en = useTranslation().i18n.language.startsWith('en');
  const told = en
    ? 'The owner and members of this Avibe can read this through its partners, and it may go to the AI services it uses.'
    // Each phrase stays whole when the sentence breaks.
    : ['这些数据，', '这台 Avibe 的所有者和成员', '都能通过伙伴读到，', '也可能交给它用的 AI 服务。'].map((phrase) => (
      <span key={phrase} className="inline-block">{phrase}</span>
    ));
  return <AppleHealthSheet instance={family.name} origin={family.url} told={told} underneath={accountPage({ syncedTo: null, onOpen: noop })} />;
}

const off: Health = { syncedTo: null, onOpen: noop };
const synced: Health = { syncedTo: family.name, onOpen: noop };
const tText = (zh: string, en: string) => (typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en' ? en : zh);
/** The sheet the account row opens once he is connected; `ask` puts the system's question over it. */
const connected = (ask = false) => () => (
  <div className="relative h-full">
    <AppleHealthSheet instance={family.name} origin={family.url} connected={{ last: tText('今天 06:47', 'Today, 06:47') }} underneath={accountPage(synced)} />
    {ask && (
      <SystemQuestion
        title={tText(`清空你在「${family.name}」上的健康数据？`, `Clear your Health data on ${family.name}?`)}
        message={tText('iPhone 里「健康」的记录不受影响。', 'Records in the Health app on this iPhone stay.')}
        answer={tText('清空', 'Clear')}
        cancel={tText('取消', 'Cancel')}
      />
    )}
  </div>
);
/** Before he connects, on an iPhone that syncs to another Avibe now: the sheet names what it replaces. */
function ReplacingSheet() {
  const en = useTranslation().i18n.language.startsWith('en');
  const told = en
    ? 'The owner and members of this Avibe can read this through its partners, and it may go to the AI services it uses.'
    : ['这些数据，', '这台 Avibe 的所有者和成员', '都能通过伙伴读到，', '也可能交给它用的 AI 服务。'].map((phrase) => (
      <span key={phrase} className="inline-block">{phrase}</span>
    ));
  return <AppleHealthSheet instance={family.name} origin={family.url} told={told} replaces={personal.name} underneath={accountPage({ syncedTo: personal.name, onOpen: noop })} />;
}

const frame = (name: string, title: string, render: () => ReactNode, home = false) => ({
  name,
  title,
  ...IPHONE_17_PRO,
  status: 'proposed' as const,
  ...(home ? { route: '/', fixtures: homeFixtures } : { fixtures: pageFixtures }),
  render,
});

const designFrames = frames([
  frame('sheet', 'App · 连接之前，所有者和成员同一页：同步到哪一台、哪几类数据、一句话说谁能读到；其余在 ⓘ 后面', () => <Sheet />),
  frame('row-on', 'App · 账号页 ·「Apple 健康」一行：已同步到哪一台', accountSheet({ syncedTo: family.name, onOpen: noop }), true),
  frame('row-off', 'App · 账号页 ·「Apple 健康」一行：未连接', accountSheet({ syncedTo: null, onOpen: noop }), true),
  frame('connected', 'App · 连接以后点那一行：同步到哪一台、上次同步、哪几类数据；按钮的位置是「停止同步」和红字的「停止并清空」', connected()),
  frame('clear-ask', 'App · 点「停止并清空」：系统的提问，只清这台 Avibe 上他自己的；停止不问', connected(true)),
  frame('details', 'App · ⓘ 后面：同步到哪一台，四行短句在同一块底上', () => (
    <AppleHealthDetails instance={family.name} origin={family.url} underneath={accountPage(off)} />
  )),
  frame('details-replaces', 'App · ⓘ 后面 · 这台 iPhone 现在同步到另一台：第四行写出它的名字', () => (
    <AppleHealthDetails instance={family.name} origin={family.url} replaces={personal.name} underneath={accountPage({ syncedTo: personal.name, onOpen: noop })} />
  )),
  frame('sheet-replaces', 'App · 连接之前 · 这台 iPhone 现在同步到另一台：多一行「替换」，不藏在 ⓘ 后面', () => <ReplacingSheet />),
]);

export default designFrames;
