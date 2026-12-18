// Settings · Platform connected-account identity: one quiet sub-line per connected platform on
// Settings › 平台接入 showing the connected workspace / bot name (Owner-only runtime fact), and
// the Slack Step 4 validation pill appending workspace · bot from `/api/slack/auth_test`.
import { PlatformConfigEmbed } from '@/components/settings/PlatformConfigEmbed';
import {
  PlatformCard,
  PlatformCardHeader,
  SettingsPlatformsPage,
} from '@/components/settings/SettingsPlatformsPage';
import type { PlatformConnectedAccountsResponse } from '@/context/ApiContext';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

import { frames, type FrameSpec } from '../../frame';
import { settingsConfig, settingsFixtures, settingsPage } from './fixtures';

const route = '/settings/platforms';
const page = settingsPage('platforms', <SettingsPlatformsPage />);
const verifiedAt = '2026-12-18T07:43:00+00:00';

/** All five platforms enabled and configured: Lark by app id and secret, WeChat once paired. */
const allConnected = {
  ...settingsConfig,
  platforms: { ...settingsConfig.platforms, enabled: ['slack', 'discord', 'telegram', 'lark', 'wechat'] },
  lark: { has_app_id: true, has_app_secret: true },
  wechat: { has_bot_token: true },
};

const allAccountsPayload: PlatformConnectedAccountsResponse = {
  platforms: {
    slack: {
      connected_account: {
        platform: 'slack',
        workspace_name: 'Acme Labs',
        workspace_id: 'T1',
        bot_name: 'Avibe',
        bot_id: 'B1',
        verified_at: verifiedAt,
      },
    },
    discord: {
      connected_account: {
        platform: 'discord',
        bot_username: 'Avibe',
        bot_id: 'D1',
        verified_at: verifiedAt,
      },
    },
    telegram: {
      connected_account: {
        platform: 'telegram',
        bot_username: 'avibe_demo_bot',
        bot_name: 'Avibe',
        bot_id: 'TG1',
        verified_at: verifiedAt,
      },
    },
    lark: {
      connected_account: {
        platform: 'lark',
        workspace_name: 'Acme 飞书应用',
        bot_name: 'Avibe',
        verified_at: verifiedAt,
      },
    },
    wechat: {
      connected_account: {
        platform: 'wechat',
        bot_name: 'Alex Liu',
        verified_at: verifiedAt,
      },
    },
  },
};

const partialAccountsPayload: PlatformConnectedAccountsResponse = {
  platforms: {
    slack: allAccountsPayload.platforms!.slack,
    telegram: allAccountsPayload.platforms!.telegram,
  },
};

const memberCapabilities = {
  ...OWNER_INSTANCE_CAPABILITIES,
  is_instance_owner: false,
  can_manage_instance: false,
};

const D = {
  route,
  width: 1440,
  height: 900,
  status: 'shipped' as const,
  themes: ['light'] as ('light' | 'dark')[],
  render: page,
};
const P = { ...D, width: 390, height: 1100 };

const cardSpecimen = ({
  width,
  platform,
  label,
  first,
  second,
}: {
  width: number;
  platform: string;
  label: string;
  first: string;
  second?: string;
}) => (
  <div style={{ width }}>
    <PlatformCard
      expanded={false}
      onToggle={() => {}}
      header={
        <PlatformCardHeader
          platform={platform}
          label={label}
          description=""
          identity={{ first, second }}
          runnable
          enabled
        />
      }
    />
  </div>
);

const designFrames: FrameSpec[] = frames([
  // 1. Every platform connected, owner: the connected account replaces each card's quiet sub-line.
  {
    ...D,
    themes: ['light', 'dark'],
    height: 1040,
    name: 'connected-all',
    title: '平台接入 · 五个平台都已连接：每张卡片的一行小字写明连到了哪里',
    fixtures: settingsFixtures({
      '/api/config': allConnected,
      '/api/platforms/connected-accounts': allAccountsPayload,
    }),
  },
  // 2. Still looking up, lookup failed, or platform gives no name: Discord keeps its static description.
  {
    ...D,
    name: 'no-name-yet',
    title: '平台接入 · 还没有名字（查询中、查询失败、平台没给）：这一张保持原来的说明，什么都不多写',
    fixtures: settingsFixtures({
      '/api/config': settingsConfig,
      '/api/platforms/connected-accounts': partialAccountsPayload,
    }),
  },
  // 3. Disconnected / credentials need re-entry: Discord keeps its badge and description, never a stale name.
  {
    ...D,
    name: 'disconnected',
    title: '平台接入 · 凭据需重填（已断开）：不写名字，不留旧名字',
    fixtures: settingsFixtures({
      '/api/config': settingsConfig,
      '/api/platforms/connected-accounts': allAccountsPayload,
      '/api/health': { ok: true, system_credentials: { state: 'needs_reentry', affected_platforms: ['discord'] } },
    }),
  },
  // 4. Not configured yet (just clicked Lark): no name line, setup form opens.
  {
    ...D,
    height: 1100,
    name: 'not-configured',
    title: '平台接入 · 还没配置的平台（刚勾选飞书）：不写名字',
    fixtures: settingsFixtures({
      '/api/config': settingsConfig,
      '/api/platforms/connected-accounts': {
        platforms: {
          slack: allAccountsPayload.platforms!.slack,
          discord: allAccountsPayload.platforms!.discord,
          telegram: allAccountsPayload.platforms!.telegram,
        },
      },
      '/api/lark/temp_ws/stop': { ok: true },
    }),
    click: ['role=button[name="{t:platform.lark.title}"]'],
  },
  // 5. Member (non-Owner): never fetches or displays connected-account names; cards read as shipped.
  {
    ...D,
    name: 'member',
    title: '平台接入 · 成员（非所有者）：不显示这一行，卡片保持现在的样子',
    fixtures: settingsFixtures(
      {
        '/api/config': allConnected,
        '/api/platforms/connected-accounts': allAccountsPayload,
      },
      { capabilities: memberCapabilities, instanceRole: 'member' },
    ),
  },
  // 6. Long workspace/handle names: first segment shrinks first with no trailing gap; both keep ~6rem when both are long.
  {
    ...D,
    width: 1100,
    height: 540,
    name: 'long-names',
    title: '平台接入 · 名字很长：前一段先让位，两段都不会被截到只剩一个字',
    fixtures: settingsFixtures(),
    render: () => (
      <div className="flex min-h-full flex-col items-start gap-5 bg-background px-12 py-10">
        {cardSpecimen({
          width: 920,
          platform: 'slack',
          label: 'Slack',
          first: 'Acme Labs 产品与增长团队（北美、欧洲与亚太联合工作区）',
          second: 'Avibe 助手',
        })}
        {cardSpecimen({
          width: 520,
          platform: 'slack',
          label: 'Slack',
          first: 'Acme Labs 产品与增长团队（北美、欧洲与亚太联合工作区）',
          second: 'Avibe 助手',
        })}
        {cardSpecimen({
          width: 420,
          platform: 'telegram',
          label: 'Telegram',
          first: '@avibe_demo_assistant_for_the_whole_company_bot',
          second: 'Avibe 助手',
        })}
        {cardSpecimen({
          width: 420,
          platform: 'slack',
          label: 'Slack',
          first: 'Acme Labs 产品与增长团队（北美、欧洲与亚太联合工作区）',
          second: 'Avibe 运维与值班响应机器人助手',
        })}
      </div>
    ),
  },
  // 7. Phone: badges stay single-line (`whitespace-nowrap`) and wrap cleanly as a row if needed.
  {
    ...P,
    name: 'phone-connected',
    title: '手机 · 平台接入 · 已连接：同一行小字与不折断的徽章',
    fixtures: settingsFixtures({
      '/api/config': allConnected,
      '/api/platforms/connected-accounts': allAccountsPayload,
    }),
  },
  {
    ...P,
    width: 390,
    height: 400,
    name: 'phone-long-names',
    title: '手机 · 名字很长：前一段先让位',
    fixtures: settingsFixtures(),
    render: () => (
      <div className="flex min-h-full flex-col items-start gap-4 bg-background px-3 py-6">
        {cardSpecimen({
          width: 366,
          platform: 'slack',
          label: 'Slack',
          first: 'Acme Labs 产品与增长团队（北美、欧洲与亚太联合工作区）',
          second: 'Avibe 助手',
        })}
        {cardSpecimen({
          width: 366,
          platform: 'telegram',
          label: 'Telegram',
          first: '@avibe_demo_assistant_for_the_whole_company_bot',
          second: 'Avibe 助手',
        })}
        {cardSpecimen({
          width: 366,
          platform: 'slack',
          label: 'Slack',
          first: 'Acme Labs 产品与增长团队（北美、欧洲与亚太联合工作区）',
          second: 'Avibe 运维与值班响应机器人助手',
        })}
      </div>
    ),
  },
  // 8. Slack setup step 4 after token test passes: workspace and bot join the existing pill.
  {
    ...D,
    width: 880,
    height: 900,
    name: 'wizard-slack-validated',
    title: '设置向导 · Slack 令牌验证成功：名字接在同一个标记后面',
    route: undefined,
    fixtures: settingsFixtures({
      '/api/config': settingsConfig,
      '/api/slack/manifest': { ok: true, manifest: '{}', manifest_compact: '{}' },
      '/api/slack/auth_test': { ok: true, response: { ok: true, team: 'Acme Labs', user: 'Avibe' } },
    }),
    click: ['role=button[name="{t:slackConfig.validateTokens}"]'],
    render: () => (
      <div className="h-full overflow-hidden bg-background px-5 py-4">
        <PlatformConfigEmbed platform="slack" config={settingsConfig} onApply={async () => {}} onCancel={() => {}} />
      </div>
    ),
  },
]);

export default designFrames;
