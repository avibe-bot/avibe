// Shipped design frames for Vault `.env` import as ONE multi-field secret (owner decision 2026-12-10).
// Renders directly from the shipped VaultsPage and VaultEnvImportDialogView components.
import {
  VaultEnvImportDialogView,
  type EnvImportDoneSummary,
  type EnvImportMode,
  type EnvImportStep,
  type EnvImportTier,
  type VaultEnvImportViewProps,
} from '@/components/ui/vault-env-import-dialog';
import { VaultsPage } from '@/components/workbench/VaultsPage';
import { parseEnvContent } from '@/lib/vaultEnvImport';

import { frames } from '../../frame';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { secret, vaultApi, vaultFixtures, vaultSecrets } from './fixtures';

const noop = () => {};

const SAMPLE_ENV_TEXT = [
  '# Production database & billing',
  'DATABASE_URL=postgres://user:pass@db.example.com:5432/app',
  'OPENAI_API_KEY=sk-proj-EXAMPLE_NOT_A_REAL_KEY_9f8a7b',
  'STRIPE_WEBHOOK_SECRET=whsec_EXAMPLE_NOT_A_REAL_SECRET_123',
  'NEXT_PUBLIC_API=https://api.example.com',
  'REDIS_URL=redis://127.0.0.1:6379/0',
  'OPTIONAL_FLAG=',
].join('\n');

const SAMPLE_PARSED = parseEnvContent(SAMPLE_ENV_TEXT);

const importedEnvSecret = secret('MY_APP_ENV', {
  description: 'Imported from .env.local',
  tags: ['my-app'],
  default_field: 'database_url',
  fields: ['database_url', 'openai_api_key', 'stripe_webhook_secret', 'next_public_api', 'redis_url'],
});

const existingProtectedTarget = secret('PROD_BACKEND_ENV', {
  description: 'Production backend variables',
  protection: 'protected',
  tags: ['prod'],
  default_field: 'database_url',
  fields: ['database_url', 'openai_api_key', 'stripe_webhook_secret', 'sentry_dsn'],
});

const DONE_SUMMARY: EnvImportDoneSummary = {
  mode: 'create',
  secretName: 'MY_APP_ENV',
  protection: 'standard',
  tags: ['my-app'],
  defaultField: 'database_url',
  fields: ['database_url', 'openai_api_key', 'stripe_webhook_secret', 'next_public_api', 'redis_url'],
  savedCount: 5,
  skippedCount: 1,
  sourceFilename: '.env.local',
};

function dialogProps(overrides: Partial<VaultEnvImportViewProps> & { step: EnvImportStep }): VaultEnvImportViewProps {
  const mode: EnvImportMode = overrides.mode ?? 'create';
  const protection: EnvImportTier = overrides.protection ?? 'standard';
  const selectedIds =
    overrides.selectedIds ??
    new Set(SAMPLE_PARSED.entries.filter((entry) => !entry.isEmpty).map((entry) => entry.id));

  return {
    open: true,
    onOpenChange: noop,
    rawText: SAMPLE_ENV_TEXT,
    fileName: '.env.local',
    entries: SAMPLE_PARSED.entries,
    commentLines: SAMPLE_PARSED.commentLines,
    mode,
    secretName: 'MY_APP_ENV',
    protection,
    tags: ['my-app'],
    targetSecretName: existingProtectedTarget.name,
    updatableSecrets: [existingProtectedTarget, importedEnvSecret],
    conflictPolicy: 'overwrite',
    selectedIds,
    submitting: false,
    error: null,
    done: overrides.step === 3 ? DONE_SUMMARY : null,
    copiedCommand: false,
    onRawTextChange: noop,
    onFileSelected: noop,
    onStepChange: noop,
    onModeChange: noop,
    onSecretNameChange: noop,
    onProtectionChange: noop,
    onTagsChange: noop,
    onTargetSecretChange: noop,
    onConflictPolicyChange: noop,
    onToggleEntry: noop,
    onSubmit: noop,
    onCopyCommand: noop,
    onFinish: noop,
    ...overrides,
  };
}

const entryFixtures = vaultFixtures(vaultApi({ secrets: [importedEnvSecret, ...vaultSecrets.slice(3, 4)], grants: [], requests: [] }));
const quietFixtures = vaultFixtures(vaultApi({ grants: [], requests: [] }));
const emptyFixtures = vaultFixtures(vaultApi({ secrets: [], grants: [], requests: [] }));
const overPage = (dialog: React.ReactNode) => consolePage(<><VaultsPage />{dialog}</>);
const overPhone = (dialog: React.ReactNode) => phoneShell('/vaults', <><VaultsPage />{dialog}</>);

const designFrames = frames([
  {
    name: 'entry',
    title: '.env 导入 · 入口（顶栏「导入」按钮 + 导入后只占 1 行多字段密钥）',
    width: 1192,
    height: 620,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: entryFixtures,
    render: consolePage(<VaultsPage />),
  },
  {
    name: 'entry-empty',
    title: '.env 导入 · 空保险库引导（添加密钥 / 导入 .env）',
    width: 1192,
    height: 640,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: emptyFixtures,
    render: consolePage(<VaultsPage />),
  },
  {
    name: 'paste',
    title: '.env 导入 · ① 选择或粘贴（本地解析为多个字段）',
    width: 820,
    height: 760,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: () => <VaultEnvImportDialogView {...dialogProps({ step: 1 })} />,
  },
  {
    name: 'paste-phone',
    title: '.env 导入 · ① 选择或粘贴 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: overPhone(<VaultEnvImportDialogView {...dialogProps({ step: 1 })} />),
  },
  {
    name: 'review',
    title: '.env 导入 · ② 核对字段（新建 1 条多字段密钥 MY_APP_ENV · 标准档）',
    width: 900,
    height: 940,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: () => <VaultEnvImportDialogView {...dialogProps({ step: 2, mode: 'create', protection: 'standard' })} />,
  },
  {
    name: 'review-protected',
    title: '.env 导入 · ② 核对字段（增量更新已有保护档密钥 · 新增/覆盖 Diff + 一次 Passkey）',
    width: 900,
    height: 980,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: () => <VaultEnvImportDialogView {...dialogProps({ step: 2, mode: 'update', protection: 'protected' })} />,
  },
  {
    name: 'review-phone',
    title: '.env 导入 · ② 核对字段 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: overPhone(<VaultEnvImportDialogView {...dialogProps({ step: 2, mode: 'create', protection: 'standard' })} />),
  },
  {
    name: 'done',
    title: '.env 导入 · ③ 完成（单条多字段预览 + --env-from 免前缀展开命令 + 清理提醒）',
    width: 820,
    height: 760,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: overPage(<VaultEnvImportDialogView {...dialogProps({ step: 3 })} />),
  },
  {
    name: 'done-phone',
    title: '.env 导入 · ③ 完成 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: overPhone(<VaultEnvImportDialogView {...dialogProps({ step: 3 })} />),
  },
]);

export default designFrames;
