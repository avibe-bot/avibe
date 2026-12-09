// Approved design frames for Vault `.env` import as ONE multi-field secret (owner decision 2026-12-10).
// Draws entry states directly through the shipped VaultsPage using inert proposal slots.
import { VaultsPage } from '@/components/workbench/VaultsPage';

import { frames } from '../../frame';
import {
  EnvImportDialogFrame,
  EnvImportDoneStep,
  EnvImportPasteStep,
  EnvImportReviewStep,
  VaultEmptyWithImport,
  VaultImportHeaderButton,
} from '../../kit/vault-env-import';
import { consolePage, phoneShell } from '../workbench/fixtures';
import { secret, vaultApi, vaultFixtures, vaultSecrets } from './fixtures';

const importedEnvSecret = secret('MY_APP_ENV', {
  description: '导入自 .env.local',
  tags: ['my-app'],
  default_field: 'database_url',
  fields: ['database_url', 'openai_api_key', 'stripe_webhook_secret', 'next_public_api', 'redis_url'],
});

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
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: entryFixtures,
    render: consolePage(<VaultsPage headerAction={<VaultImportHeaderButton />} />),
  },
  {
    name: 'entry-empty',
    title: '.env 导入 · 空保险库引导（添加密钥 / 导入 .env）',
    width: 1192,
    height: 640,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: emptyFixtures,
    render: consolePage(<VaultsPage headerAction={<VaultImportHeaderButton />} emptyState={<VaultEmptyWithImport />} />),
  },
  {
    name: 'paste',
    title: '.env 导入 · ① 选择或粘贴（本地解析为多个字段）',
    width: 820,
    height: 760,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: () => (
      <EnvImportDialogFrame step={1}>
        <EnvImportPasteStep filled />
      </EnvImportDialogFrame>
    ),
  },
  {
    name: 'paste-phone',
    title: '.env 导入 · ① 选择或粘贴 · 手机',
    width: 390,
    height: 844,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: overPhone(
      <EnvImportDialogFrame step={1}>
        <EnvImportPasteStep filled />
      </EnvImportDialogFrame>,
    ),
  },
  {
    name: 'review',
    title: '.env 导入 · ② 核对字段（新建 1 条多字段密钥 MY_APP_ENV · 标准档）',
    width: 900,
    height: 940,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: () => (
      <EnvImportDialogFrame step={2} wide>
        <EnvImportReviewStep mode="create" protection="standard" />
      </EnvImportDialogFrame>
    ),
  },
  {
    name: 'review-protected',
    title: '.env 导入 · ② 核对字段（增量更新已有保护档密钥 · 新增/覆盖 Diff + 一次 Passkey）',
    width: 900,
    height: 980,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: () => (
      <EnvImportDialogFrame step={2} wide>
        <EnvImportReviewStep mode="update" protection="protected" />
      </EnvImportDialogFrame>
    ),
  },
  {
    name: 'review-phone',
    title: '.env 导入 · ② 核对字段 · 手机',
    width: 390,
    height: 844,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: overPhone(
      <EnvImportDialogFrame step={2} wide>
        <EnvImportReviewStep mode="create" protection="standard" />
      </EnvImportDialogFrame>,
    ),
  },
  {
    name: 'done',
    title: '.env 导入 · ③ 完成（单条多字段预览 + --env-from 免前缀展开命令 + 清理提醒）',
    width: 820,
    height: 760,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: overPage(
      <EnvImportDialogFrame step={3}>
        <EnvImportDoneStep />
      </EnvImportDialogFrame>,
    ),
  },
  {
    name: 'done-phone',
    title: '.env 导入 · ③ 完成 · 手机',
    width: 390,
    height: 844,
    status: 'approved',
    themes: ['light', 'dark'],
    route: '/vaults',
    fixtures: quietFixtures,
    render: overPhone(
      <EnvImportDialogFrame step={3}>
        <EnvImportDoneStep />
      </EnvImportDialogFrame>,
    ),
  },
]);

export default designFrames;
