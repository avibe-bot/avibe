// 迁移配置: the shipped MigrationDialog, listing the native logins and keys it found on this
// machine that the gateway can take over.
import { MigrationDialog } from '@/components/settings/models/MigrationDialog';
import type { MigrationItem } from '@/components/settings/models/types';

import { frames } from '../../frame';
import { baseApi, ok } from './fixtures';

const items: MigrationItem[] = [
  {
    id: 'mig_claude_oauth', backend: 'claude', kind: 'oauth_native', masked_detail: 'Claude 本机登录 · lin@chainbot.io', proposed_action: 'keep_native',
    selected: true, notes_key: null, vendor: 'anthropic', display_name: 'Anthropic', masked_credential: null, source_paths: ['~/.claude/.credentials.json'],
  },
  {
    id: 'mig_codex_key', backend: 'codex', kind: 'api_key', masked_detail: 'sk-proj…7Fq2 + 自定义 Base URL', proposed_action: 'import',
    selected: true, notes_key: null, vendor: 'openai', display_name: 'OpenAI', masked_credential: 'sk-proj…7Fq2', source_paths: ['~/.codex/config.toml'], may_hold_api_key: true,
  },
  {
    id: 'mig_opencode_deepseek', backend: 'opencode', kind: 'opencode_provider', masked_detail: 'deepseek · sk-4f1…a09c', proposed_action: 'import',
    selected: true, notes_key: null, vendor: 'deepseek', display_name: 'deepseek', masked_credential: 'sk-4f1…a09c', source_paths: ['~/.config/opencode/opencode.json'], may_hold_api_key: true,
  },
];

const silentItem: MigrationItem = {
  id: 'mig_claude_silent', backend: 'claude', kind: 'api_key', masked_detail: '/Volumes/Offline/Archive/.claude/settings.json', proposed_action: 'reauth',
  selected: false, config_blocker: false, notes_key: 'settings.models.migration.blocked.silent', source_paths: ['/Volumes/Offline/Archive/.claude/settings.json'],
};
const silentOne = ['Archive'];
const silentThree = ['Archive', 'Client Labs', 'Studio Backup'];

const migration = () => <MigrationDialog open onClose={() => {}} />;

const silentDialogFixtures = (silentProjects: string[]) => ({
  api: {
    ...baseApi,
    '/api/models/migration/scan': ok({ scan: { items: [...items, silentItem], silent_projects: silentProjects } }),
    '/api/models/migration/apply': ok({ applied: 2, sources: [], added_to: [], silent_projects: silentProjects }),
  },
});

const designFrames = frames([
  {
    name: 'found',
    title: '迁移配置 · 发现本机配置',
    width: 1000,
    height: 820,
    status: 'shipped',
    fixtures: { api: { ...baseApi, '/api/models/migration/scan': ok({ scan: { items } }) } },
    render: migration,
  },
  {
    name: 'phone',
    title: '迁移配置 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    fixtures: { api: { ...baseApi, '/api/models/migration/scan': ok({ scan: { items } }) } },
    render: migration,
  },
  {
    name: 'silent-before-one',
    title: '迁移配置 · 导入前，1 个项目未回应',
    width: 1000,
    height: 820,
    status: 'shipped',
    fixtures: silentDialogFixtures(silentOne),
    render: migration,
  },
  {
    name: 'silent-before-one-phone',
    title: '迁移配置 · 导入前，1 个项目未回应（手机）',
    width: 390,
    height: 844,
    status: 'shipped',
    fixtures: silentDialogFixtures(silentOne),
    render: migration,
  },
  {
    name: 'silent-before-three-open',
    title: '迁移配置 · 导入前，3 个项目未回应（展开）',
    width: 1000,
    height: 820,
    status: 'shipped',
    fixtures: silentDialogFixtures(silentThree),
    click: ['role=button[name="{t:settings.models.migration.silentProjects.show}"]'],
    render: migration,
  },
  {
    name: 'silent-only',
    title: '迁移配置 · 无可导入项，1 个项目未回应',
    width: 1000,
    height: 820,
    status: 'shipped',
    fixtures: {
      api: {
        ...baseApi,
        '/api/models/migration/scan': ok({ scan: { items: [silentItem], silent_projects: silentOne } }),
      },
    },
    render: migration,
  },
  {
    name: 'silent-only-phone',
    title: '迁移配置 · 无可导入项，1 个项目未回应（手机）',
    width: 390,
    height: 844,
    status: 'shipped',
    fixtures: {
      api: {
        ...baseApi,
        '/api/models/migration/scan': ok({ scan: { items: [silentItem], silent_projects: silentOne } }),
      },
    },
    render: migration,
  },
  {
    name: 'silent-one',
    title: '迁移配置 · 导入完成，1 个项目未回应',
    width: 1000,
    height: 820,
    status: 'shipped',
    fixtures: silentDialogFixtures(silentOne),
    click: ['role=button[name="{t:settings.models.migration.apply}"]'],
    render: migration,
  },
  {
    name: 'silent-one-phone',
    title: '迁移配置 · 导入完成，1 个项目未回应（手机）',
    width: 390,
    height: 844,
    status: 'shipped',
    fixtures: silentDialogFixtures(silentOne),
    click: ['role=button[name="{t:settings.models.migration.apply}"]'],
    render: migration,
  },
  {
    name: 'silent-one-shell',
    title: '迁移配置 · 导入完成，1 个项目未回应且保留终端启动文件里的 Key',
    width: 1000,
    height: 820,
    status: 'shipped',
    fixtures: {
      api: {
        ...baseApi,
        '/api/models/migration/scan': ok({ scan: { items: [...items, silentItem], silent_projects: silentOne } }),
        '/api/models/migration/apply': ok({ applied: 2, sources: [], added_to: [], silent_projects: silentOne, shell_kept: true }),
      },
    },
    click: [
      'role=checkbox[name="{t:settings.models.migration.cleanApiKeys}"]',
      'role=button[name="{t:settings.models.migration.apply}"]',
    ],
    render: migration,
  },
  {
    name: 'silent-three-closed',
    title: '迁移配置 · 导入完成，3 个项目未回应（收起）',
    width: 1000,
    height: 820,
    status: 'shipped',
    fixtures: silentDialogFixtures(silentThree),
    click: ['role=button[name="{t:settings.models.migration.apply}"]'],
    render: migration,
  },
  {
    name: 'silent-three-closed-phone',
    title: '迁移配置 · 导入完成，3 个项目未回应（收起，手机）',
    width: 390,
    height: 844,
    status: 'shipped',
    fixtures: silentDialogFixtures(silentThree),
    click: ['role=button[name="{t:settings.models.migration.apply}"]'],
    render: migration,
  },
  {
    name: 'silent-three-open',
    title: '迁移配置 · 导入完成，3 个项目未回应（展开）',
    width: 1000,
    height: 820,
    status: 'shipped',
    fixtures: silentDialogFixtures(silentThree),
    click: [
      'role=button[name="{t:settings.models.migration.apply}"]',
      'role=button[name="{t:settings.models.migration.silentProjects.show}"]',
    ],
    render: migration,
  },
  {
    name: 'silent-three-open-phone',
    title: '迁移配置 · 导入完成，3 个项目未回应（展开，手机）',
    width: 390,
    height: 844,
    status: 'shipped',
    fixtures: silentDialogFixtures(silentThree),
    click: [
      'role=button[name="{t:settings.models.migration.apply}"]',
      'role=button[name="{t:settings.models.migration.silentProjects.show}"]',
    ],
    render: migration,
  },
]);

export default designFrames;
