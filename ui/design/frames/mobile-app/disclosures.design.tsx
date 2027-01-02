// Proposed: two things the App says. Before an Avibe is opened: one native sheet says in one sentence
// what the Avibe uses the services below for and what goes to them, lists them by name with who does
// what (the service that turns speech into text among them), and asks for his yes once for all of it
// (it comes only when a name stands there to which he has not said yes on this phone). On the account page: one row 「Apple 健康」 with its
// state; it opens the Apple Health sheet that ships, and a member of an Avibe, who cannot connect,
// meets a sheet that says where the data would go, which kinds, and that one sentence. The sheets are native: kit/ios-consent-sheets.tsx
// draws stand-ins; the pages under them and the account page are the shipped ones.
// Both languages: `npm run design:shot -- mobile-app/disclosures --lang en`.
import type { ReactNode } from 'react';

import { AccountPage, AccountSheetPage, InstancesPage } from '@/mobile/MobileOnboarding';
import type { MobileInstance } from '@/mobile/bridge';

import { frames } from '../../frame';
import { AiServicesQuestion, ANY_SERVICE, AppleHealthSheet } from '../../kit/ios-consent-sheets';
import { NativeSheet } from '../../kit/mobile-instance-sheet';
import { IOS_APP_CAPABILITIES, IPHONE_17_PRO } from '../../shell/fixtures';
import { agentsApi, mainRunningFixtures } from '../../shell/teamFixtures';
import { settingsConfig } from '../settings/fixtures';
import { homeFactsApi, workbenchFixtures } from '../workbench/fixtures';
import { account, noop, personal, signedInSession } from './fixtures';

const other = (id: string, name: string, host: string, extra: Partial<MobileInstance> = {}): MobileInstance => ({
  ...personal, id, name, host, url: `https://${host}`, ...extra,
});
const team = other('team', 'Product team', 'team-app.avibe.bot', { relationship: 'shared', owner_email: 'Zhou Min' });
const instances = [personal, other('lab', 'Lab', 'lab-app.avibe.bot'), team];

// The App's own pages read nothing but the session.
const pageFixtures = { bots: [], api: { '/api/session': { remote: true, authenticated: true, email: account.email } } };
// The Home under the account sheet; the frame's --lang stays active.
const homeFixtures = workbenchFixtures({
  ...agentsApi,
  ...homeFactsApi({ model: true, push: false, computerUse: true, chatApps: true, paired: true }),
  '/api/session': { remote: true, authenticated: true, email: account.email },
  '/api/config': { ...settingsConfig, language: undefined },
}, { ...mainRunningFixtures, nativeShell: { ...IOS_APP_CAPABILITIES, instancePresentation: 1 }, nativeInstanceName: personal.name });

/** The list he is on when the question comes: nothing is open yet. */
const list = (
  <InstancesPage
    session={signedInSession(instances, null)}
    busy={null}
    locked={false}
    errorKey={null}
    rows={{ openingId: null, failure: null, expandedId: null, onOpen: noop }}
    onRefresh={noop}
    onAccount={noop}
    onAdd={noop}
    onReopen={noop}
  />
);

type Health = Parameters<typeof AccountPage>[0]['health'];
const accountPage = (health: Health) => (
  <AccountPage
    session={signedInSession(instances)}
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
/** The account page as the App opens it over an instance: the sheet's root. */
const accountSheet = (health: Health) => () => (
  <NativeSheet>
    <AccountSheetPage
      session={signedInSession(instances)}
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

const named = [{ name: 'OpenAI', vendor: 'openai' }, { name: 'Anthropic', vendor: 'anthropic' }];

const off: Health = { syncedTo: null, onOpen: noop };
const on: Health = { syncedTo: personal.name, onOpen: noop };
// The state at the row's end, where a long one is cut.
const atEnd = (health: NonNullable<Health>): Health => ({ ...health, atEnd: true });

const frame = (name: string, title: string, render: () => ReactNode, home = false) => ({
  name,
  title,
  ...IPHONE_17_PRO,
  status: 'proposed' as const,
  ...(home ? { route: '/', fixtures: homeFixtures } : { fixtures: pageFixtures }),
  render,
});

const designFrames = frames([
  frame('ai-named', 'App · 打开一台 Avibe 之前只问这一次：一句话，名字一行一家，行尾小字说谁做什么', () => (
    <AiServicesQuestion instance={personal.name} services={named} underneath={list} />
  )),
  frame('ai-unnamed', 'App · 这台 Avibe 说不出用了哪几家：三家的名字，和「或这台 Avibe 上接好的其他服务」', () => (
    <AiServicesQuestion instance={personal.name} services={ANY_SERVICE} others underneath={list} />
  )),
  frame('ai-no-speech', 'App · 这台 Avibe 没有语音：那句话不提语音，名单里没有那一行', () => (
    <AiServicesQuestion instance={personal.name} services={named} speech={false} underneath={list} />
  )),
  frame('health-row-off', 'App · 账号页 ·「Apple 健康」一行，名字下面是状态：未连接', accountSheet(off), true),
  frame('health-row-on', 'App · 账号页 ·「Apple 健康」一行，名字下面是状态：已同步到哪一台（整句，行高不变）', accountSheet(on), true),
  frame('health-row-off-end', 'App · 账号页 · 状态在行尾：未连接', accountSheet(atEnd(off)), true),
  frame('health-row-on-end', 'App · 账号页 · 状态在行尾：已同步到哪一台（名字长了会被截断）', accountSheet(atEnd(on)), true),
  frame('health-owner', 'App · 点那一行：现有的 Apple 健康页（主人，未连接）', () => (
    <AppleHealthSheet instance={personal.name} origin={personal.url} underneath={accountPage(off)} />
  )),
  frame('health-member', 'App · 点那一行 · 成员：同步到哪一台、哪几类数据、一句话、「好」', () => (
    <AppleHealthSheet instance={team.name} origin={team.url} member underneath={accountPage(off)} />
  )),
  frame('health-member-full', 'App · 点那一行 · 成员：同样的内容，整页高，那句话在页面中间', () => (
    <AppleHealthSheet instance={team.name} origin={team.url} member full underneath={accountPage(off)} />
  )),
]);

export default designFrames;
