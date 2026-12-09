// Proposed UI for Vault `.env` import into ONE multi-field Vault secret (ui/design: vault/env-import/*).
// Owner decision (2026-12-10): one `.env` maps to one Vault secret with multiple fields (create new
// or incrementally update an existing secret), avoiding flat-list clutter and cross-project name
// collisions (e.g. every project having DATABASE_URL). Built exclusively from product tokens and
// src/components/ui primitives; copy uses useDraft().
import type { ReactNode } from 'react';
import {
  AlertTriangle,
  ArrowRight,
  Check,
  CheckCircle2,
  ChevronDown,
  Copy,
  FileCode2,
  FileUp,
  History,
  KeyRound,
  Lock,
  Plus,
  RefreshCw,
  Settings,
  ShieldCheck,
  Sparkles,
  Tag,
  Terminal,
  Upload,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { SegmentedRadio } from '@/components/ui/segmented';
import { VaultLockIndicator } from '@/components/ui/vault-lock-indicator';
import { CapabilityTabs } from '@/components/workbench/CapabilityTabs';
import { WorkbenchPageHeader } from '@/components/workbench/WorkbenchPageHeader';
import { cn } from '@/lib/utils';

import { useDraft } from './draft';
import { CommandLine, DialogHeading, Notice, TierCards } from './vault-mnemonic/parts';

const noop = () => {};

/** 3-step stepper matching the seed-phrase wallet's Stepper geometry. */
export function EnvImportStepper({ step }: { step: 1 | 2 | 3 }) {
  const d = useDraft();
  const labels = [
    d('选择或粘贴', 'Choose or paste'),
    d('核对字段与目标', 'Review fields'),
    d('完成', 'Done'),
  ];
  return (
    <ol className="flex items-center gap-2" aria-label={d('导入步骤', 'Import steps')}>
      {labels.map((label, index) => {
        const n = index + 1;
        const done = n < step;
        const current = n === step;
        return (
          <li key={label} className="flex min-w-0 flex-1 items-center gap-2">
            <span
              className={cn(
                'flex size-5 shrink-0 items-center justify-center rounded-full text-[11px] font-semibold',
                done
                  ? 'bg-mint text-primary-foreground'
                  : current
                    ? 'border-[1.5px] border-mint text-mint-ink'
                    : 'border border-border-strong text-muted',
              )}
            >
              {done ? <Check className="size-3" strokeWidth={3} /> : n}
            </span>
            <span className={cn('truncate text-xs', current ? 'font-semibold text-foreground' : 'text-muted')}>
              {label}
            </span>
            {n < 3 ? <span className="h-px min-w-3 flex-1 bg-border" /> : null}
          </li>
        );
      })}
    </ol>
  );
}

/** Proposed Vaults page entry showing the secondary "Import" button in the header and empty state. */
export function VaultsHeaderWithImport({ empty = false }: { empty?: boolean }) {
  const { t } = useTranslation();
  const d = useDraft();
  return (
    <div className="mx-auto flex w-full max-w-[1200px] flex-col gap-5 py-2">
      <CapabilityTabs />
      <WorkbenchPageHeader
        icon={<KeyRound className="size-6" />}
        title={t('vaults.title')}
        subtitle={t('vaults.subtitle')}
        stackActionsOnMobile
        actions={
          <>
            <VaultLockIndicator className="max-sm:order-last max-sm:w-full max-sm:justify-between" />
            <Button variant="ghost" size="icon" className="max-sm:border max-sm:border-border max-sm:bg-surface" aria-label={t('vaults.history')}>
              <History className="size-4" />
            </Button>
            <Button variant="ghost" size="icon" className="max-sm:border max-sm:border-border max-sm:bg-surface" aria-label={t('vaults.settings.title')}>
              <Settings className="size-4" />
            </Button>
            <Button variant="ghost" size="icon" className="max-sm:border max-sm:border-border max-sm:bg-surface" aria-label={t('vaults.refresh')}>
              <RefreshCw className="size-4" />
            </Button>
            <Button variant="secondary" className="max-sm:flex-1">
              <Upload className="size-4" />
              {d('导入', 'Import')}
            </Button>
            <Button className="max-sm:flex-1">
              <Plus className="size-4" />
              {t('vaults.add')}
            </Button>
          </>
        }
      />
      {empty ? (
        <div className="flex flex-col items-center gap-4 rounded-2xl border border-edge bg-surface px-6 py-12 text-center shadow-elevation-0">
          <span className="flex size-12 items-center justify-center rounded-2xl bg-accent/10 text-accent-ink">
            <KeyRound className="size-6" />
          </span>
          <div className="flex max-w-md flex-col gap-1">
            <span className="text-[15px] font-semibold text-foreground">
              {d('保险库还没有密钥', 'Your Vault is empty')}
            </span>
            <span className="text-xs leading-relaxed text-muted">
              {d(
                '可逐条添加密钥或钱包，也可以将项目里的 .env 整合导入为一个多字段密钥，告别散落的明文配置。',
                'Add secrets one by one, or import a project .env file as one multi-field secret.',
              )}
            </span>
          </div>
          <div className="flex flex-wrap items-center justify-center gap-2.5">
            <Button>
              <Plus className="size-4" />
              {t('vaults.add')}
            </Button>
            <Button variant="secondary">
              <FileUp className="size-4" />
              {d('导入 .env 文件', 'Import .env file')}
            </Button>
          </div>
        </div>
      ) : (
        <ul className="flex flex-col gap-2">
          <li className="flex flex-wrap items-center gap-3.5 rounded-xl border border-edge bg-surface px-4 py-3 shadow-elevation-0 md:flex-nowrap">
            <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-accent/10 text-accent-ink">
              <KeyRound className="size-4" />
            </div>
            <div className="flex min-w-0 flex-1 flex-col gap-1">
              <div className="flex items-center gap-2">
                <span className="truncate font-mono text-sm font-semibold text-foreground">MY_APP_ENV</span>
                <Badge variant="secondary">{t('vaults.standard')}</Badge>
              </div>
              <span className="truncate text-xs text-muted">
                {d('导入自 .env.local · 从未使用', 'Imported from .env.local · Never used')}
              </span>
              <div className="flex flex-wrap gap-1">
                <Badge variant="outline" className="font-mono">database_url · {t('vaults.fields.default')}</Badge>
                <Badge variant="outline" className="font-mono">openai_api_key</Badge>
                <Badge variant="outline" className="font-mono">stripe_webhook_secret</Badge>
                <Badge variant="outline" className="font-mono">next_public_api</Badge>
                <Badge variant="outline" className="font-mono">redis_url</Badge>
              </div>
            </div>
            <Badge variant="outline">my-app</Badge>
          </li>
          <li className="flex flex-wrap items-center gap-3.5 rounded-xl border border-edge bg-surface px-4 py-3 shadow-elevation-0 md:flex-nowrap">
            <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-accent/10 text-accent-ink">
              <KeyRound className="size-4" />
            </div>
            <div className="flex min-w-0 flex-1 flex-col gap-1">
              <div className="flex items-center gap-2">
                <span className="truncate font-mono text-sm font-semibold text-foreground">STRIPE_LIVE_KEY</span>
                <Badge variant="warning">{t('vaults.protected')}</Badge>
              </div>
              <span className="truncate text-xs text-muted">
                {d('线上收款账号，每次使用都要批准 · 从未使用', 'Live payments account, ask on every use · Never used')}
              </span>
            </div>
            <div className="flex flex-wrap gap-1.5">
              <Badge variant="outline">payments</Badge>
              <Badge variant="outline">prod</Badge>
            </div>
          </li>
        </ul>
      )}
    </div>
  );
}

/** Dialog shell matching VaultSecretDialog's branded header and mobile bottom sheet behavior. */
export function EnvImportDialogFrame({
  step,
  wide = false,
  children,
}: {
  step: 1 | 2 | 3;
  wide?: boolean;
  children: ReactNode;
}) {
  const d = useDraft();
  const title = d('导入 .env 为多字段密钥', 'Import .env into one secret');
  const subtitle = d(
    '整份 .env 收纳在同一个 Vault 项下的多个字段，明文仅在浏览器本地解析加密。',
    'Stored as fields under one Vault secret. Parsed and encrypted locally in your browser.',
  );
  return (
    <Dialog open onOpenChange={noop}>
      <DialogContent keepOnOutsideClick className={cn(wide ? 'max-w-2xl' : 'max-w-xl')}>
        <DialogTitle className="sr-only">{title}</DialogTitle>
        <DialogHeading icon={FileUp} title={title} subtitle={subtitle} />
        <EnvImportStepper step={step} />
        {children}
      </DialogContent>
    </Dialog>
  );
}

const SAMPLE_ENV = `# my-app local config
DATABASE_URL=postgres://dev:demo_pass@localhost:5432/myapp
OPENAI_API_KEY=sk-demo-0000000000000000000000009f3a
STRIPE_WEBHOOK_SECRET=whsec_demo_0000000000000000004c1b
next-public-api=pk_demo_0000000000000000008d2e
REDIS_URL=redis://127.0.0.1:6379/0
DEBUG_TOKEN=`;

/** Step 1: Drop a `.env` file or paste directly. */
export function EnvImportPasteStep({ filled = true }: { filled?: boolean }) {
  const d = useDraft();
  return (
    <div className="flex min-w-0 flex-col gap-4">
      <div className="flex flex-col items-center justify-center gap-2 rounded-xl border border-dashed border-border-strong bg-field px-4 py-5 text-center transition-colors hover:border-mint hover:bg-mint-soft/40">
        <span className="flex size-10 items-center justify-center rounded-xl bg-surface text-muted shadow-elevation-0">
          <FileCode2 className="size-5" />
        </span>
        <div className="flex flex-col gap-0.5">
          <span className="text-[13px] font-medium text-foreground">
            {filled
              ? d('已载入 .env.local（也可继续编辑下方内容）', 'Loaded .env.local (you can also edit below)')
              : d('拖拽 .env 文件到这里，或点击选择文件', 'Drop a .env file here, or browse')}
          </span>
          <span className="text-xs text-muted">
            {d('支持 .env、.env.local、.env.production · 单项最多 128 个字段', 'Supports .env, .env.local, .env.production · Up to 128 fields')}
          </span>
        </div>
        <Button type="button" variant="secondary" size="sm" className="mt-1">
          <Upload className="size-3.5" />
          {filled ? d('重新选择文件', 'Choose another file') : d('选择文件', 'Choose file')}
        </Button>
      </div>

      <div className="flex flex-col gap-1.5">
        <div className="flex items-center justify-between gap-2">
          <span className="text-[13px] font-medium text-foreground">
            {d('或直接粘贴 KEY=VALUE 内容', 'Or paste KEY=VALUE lines')}
          </span>
          {filled ? (
            <span className="font-mono text-[11px] text-mint-ink">
              {d('已识别 6 个字段 · 忽略 1 行注释', '6 fields found · 1 comment ignored')}
            </span>
          ) : null}
        </div>
        <div className="rounded-xl border border-edge bg-field p-3 font-mono text-[12px] leading-relaxed text-foreground shadow-elevation-0">
          {filled ? (
            <pre className="m-0 overflow-x-auto whitespace-pre-wrap break-all font-mono text-[11.5px] leading-5 text-foreground">
              {SAMPLE_ENV}
            </pre>
          ) : (
            <div className="py-6 text-muted">
              {d('DATABASE_URL=postgres://...\nREDIS_URL=redis://...', 'DATABASE_URL=postgres://...\nREDIS_URL=redis://...')}
            </div>
          )}
        </div>
      </div>

      <Notice tone="neutral" icon={ShieldCheck}>
        {d(
          '解析完全在浏览器本地完成，明文不会离开你的设备。',
          'Parsed entirely in your browser. Plaintext never leaves your device.',
        )}
      </Notice>

      <div className="flex items-center justify-end gap-2 border-t border-border pt-3">
        <Button type="button" variant="ghost">{d('取消', 'Cancel')}</Button>
        <Button type="button" disabled={!filled}>
          {d('下一步：核对 6 个字段', 'Next: review 6 fields')}
          <ArrowRight className="size-4" />
        </Button>
      </div>
    </div>
  );
}

type FieldRow = {
  id: string;
  fieldName: string;
  envKey: string;
  maskedValue: string;
  selected: boolean;
  isDefault?: boolean;
  normalizedNote?: string;
  diff?: 'add' | 'overwrite' | 'keep' | 'empty';
};

const CREATE_FIELDS: FieldRow[] = [
  { id: '1', fieldName: 'database_url', envKey: 'DATABASE_URL', maskedValue: 'post••••yapp', selected: true, isDefault: true },
  { id: '2', fieldName: 'openai_api_key', envKey: 'OPENAI_API_KEY', maskedValue: 'sk-d••••9f3a', selected: true },
  { id: '3', fieldName: 'stripe_webhook_secret', envKey: 'STRIPE_WEBHOOK_SECRET', maskedValue: 'whse••••4c1b', selected: true },
  { id: '4', fieldName: 'next_public_api', envKey: 'next-public-api', maskedValue: 'pk_d••••8d2e', selected: true, normalizedNote: 'next-public-api' },
  { id: '5', fieldName: 'redis_url', envKey: 'REDIS_URL', maskedValue: 'redi••••79/0', selected: true },
  { id: '6', fieldName: 'debug_token', envKey: 'DEBUG_TOKEN', maskedValue: '', selected: false, diff: 'empty' },
];

const UPDATE_FIELDS: FieldRow[] = [
  { id: '1', fieldName: 'database_url', envKey: 'DATABASE_URL', maskedValue: 'post••••yapp', selected: true, diff: 'overwrite' },
  { id: '2', fieldName: 'openai_api_key', envKey: 'OPENAI_API_KEY', maskedValue: 'sk-d••••9f3a', selected: false, diff: 'keep' },
  { id: '3', fieldName: 'stripe_webhook_secret', envKey: 'STRIPE_WEBHOOK_SECRET', maskedValue: 'whse••••4c1b', selected: true, diff: 'add' },
  { id: '4', fieldName: 'next_public_api', envKey: 'next-public-api', maskedValue: 'pk_d••••8d2e', selected: true, diff: 'add', normalizedNote: 'next-public-api' },
  { id: '5', fieldName: 'redis_url', envKey: 'REDIS_URL', maskedValue: 'redi••••79/0', selected: false, diff: 'keep' },
  { id: '6', fieldName: 'debug_token', envKey: 'DEBUG_TOKEN', maskedValue: '', selected: false, diff: 'empty' },
];

/** Step 2: Configure the single target Vault secret (create new OR update existing) and review fields. */
export function EnvImportReviewStep({
  mode = 'create',
  protection = 'standard',
}: {
  mode?: 'create' | 'update';
  protection?: 'standard' | 'protected';
}) {
  const { t } = useTranslation();
  const d = useDraft();
  const rows = mode === 'update' ? UPDATE_FIELDS : CREATE_FIELDS;
  const selectedCount = rows.filter((r) => r.selected).length;

  return (
    <div className="flex min-w-0 flex-col gap-4">
      {/* Target mode: create new secret vs merge into existing secret */}
      <div className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-[13px] font-medium text-foreground">{d('导入目标', 'Destination')}</span>
          <SegmentedRadio
            value={mode}
            ariaLabel={d('导入目标方式', 'Import destination mode')}
            onChange={noop}
            options={[
              { id: 'create', label: d('新建多字段密钥', 'New secret') },
              { id: 'update', label: d('更新到已有密钥', 'Update existing') },
            ]}
          />
        </div>

        {mode === 'create' ? (
          <>
            <div className="grid gap-3 sm:grid-cols-2">
              <div className="flex flex-col gap-1.5">
                <span className="text-[13px] font-medium text-foreground">{d('密钥名称', 'Secret name')}</span>
                <Input value="MY_APP_ENV" readOnly className="font-mono text-[13px]" />
              </div>
              <div className="flex flex-col gap-1.5">
                <span className="text-[13px] font-medium text-foreground">{d('标签（可选）', 'Tags (optional)')}</span>
                <div className="flex h-9 items-center gap-1.5 rounded-lg border border-input bg-field px-2.5">
                  <Badge variant="outline" className="gap-1 bg-surface">
                    <Tag className="size-3 text-muted" />
                    my-app
                  </Badge>
                  <span className="text-xs text-muted">{d('添加标签…', 'Add tag…')}</span>
                </div>
              </div>
            </div>
            <TierCards value={protection} />
          </>
        ) : (
          <div className="flex flex-col gap-2.5 rounded-xl border border-edge bg-field p-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-[13px] font-medium text-foreground">
                {d('选择要更新的已有密钥', 'Target existing secret')}
              </span>
              <Badge variant={protection === 'protected' ? 'warning' : 'secondary'}>
                {protection === 'protected' ? t('vaults.protected') : t('vaults.standard')}
              </Badge>
            </div>
            <button
              type="button"
              className="flex h-9 w-full items-center justify-between rounded-lg border border-input bg-surface px-3 text-left"
            >
              <span className="flex items-center gap-2">
                <KeyRound className="size-4 text-accent-ink" />
                <span className="font-mono text-[13px] font-semibold text-foreground">MY_APP_ENV</span>
                <span className="text-xs text-muted">{d('当前含 4 个字段', '4 existing fields')}</span>
              </span>
              <ChevronDown className="size-4 text-muted" />
            </button>
            <div className="flex flex-wrap items-center justify-between gap-2 pt-0.5 text-xs text-muted">
              <span>{d('未出现在本次 .env 中的已有字段会原样保留，不会被删除。', 'Existing fields not in this .env remain untouched.')}</span>
              <div className="flex items-center gap-2">
                <span>{d('已有同名字段', 'Existing fields')}</span>
                <SegmentedRadio
                  value="overwrite"
                  ariaLabel={d('已有同名字段处理', 'Existing field conflict policy')}
                  onChange={noop}
                  options={[
                    { id: 'keep', label: d('保留原值', 'Keep') },
                    { id: 'overwrite', label: d('覆盖', 'Overwrite') },
                  ]}
                />
              </div>
            </div>
          </div>
        )}

        {protection === 'protected' ? (
          <Notice tone="warning" icon={Lock}>
            {d(
              '所有字段归属同一条保护档记录，只需在安全窗口用 Passkey 解锁一次即可完成加密。',
              'All fields belong to one Protected secret—unlock once with your Passkey to encrypt them together.',
            )}
          </Notice>
        ) : null}
      </div>

      {/* Parsed fields list */}
      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <span className="text-[13px] font-medium text-foreground">
              {d(`字段清单（已选 ${selectedCount} / ${rows.length}）`, `Fields (${selectedCount} / ${rows.length} selected)`)}
            </span>
            {mode === 'update' ? (
              <Badge variant="info">{d('新增 2 · 覆盖 1', '2 new · 1 updated')}</Badge>
            ) : null}
          </div>
          <span className="text-[11.5px] text-muted">
            {d('注入时按大写字段名还原（如 DATABASE_URL）', 'Injected as uppercase env vars (e.g. DATABASE_URL)')}
          </span>
        </div>

        <div className="overflow-hidden rounded-xl border border-edge bg-card shadow-elevation-0">
          <ul className="divide-y divide-border">
            {rows.map((row) => (
              <li
                key={row.id}
                className={cn(
                  'flex flex-wrap items-center gap-x-3 gap-y-1.5 px-3 py-2.5 transition-colors',
                  row.diff === 'overwrite' && 'bg-gold/[0.06]',
                  row.diff === 'add' && 'bg-mint/[0.05]',
                  row.diff === 'empty' && 'bg-surface-2/60 opacity-65',
                )}
              >
                {/* Checkbox */}
                <span
                  aria-hidden
                  className={cn(
                    'flex size-4 shrink-0 items-center justify-center rounded-[5px] border',
                    row.selected
                      ? 'border-mint bg-mint text-primary-foreground'
                      : 'border-border-strong bg-field',
                  )}
                >
                  {row.selected ? <Check className="size-3" strokeWidth={3} /> : null}
                </span>

                {/* Field name + badges */}
                <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
                  <span className={cn('truncate font-mono text-[13px] font-semibold', row.selected ? 'text-foreground' : 'text-muted')}>
                    {row.fieldName}
                  </span>
                  {row.isDefault ? (
                    <Badge variant="success" className="px-2">{t('vaults.fields.default')}</Badge>
                  ) : null}
                  {row.normalizedNote ? (
                    <Badge variant="info">{d(`原 ${row.normalizedNote}`, `from ${row.normalizedNote}`)}</Badge>
                  ) : null}
                  {row.diff === 'add' ? (
                    <Badge variant="success">
                      <Sparkles className="size-3" />
                      {d('新增字段', 'New field')}
                    </Badge>
                  ) : null}
                  {row.diff === 'overwrite' ? (
                    <Badge variant="warning">
                      <AlertTriangle className="size-3" />
                      {d('将覆盖原值', 'Will overwrite')}
                    </Badge>
                  ) : null}
                  {row.diff === 'keep' ? (
                    <Badge variant="secondary">{d('已存在 · 保留原值', 'Unchanged')}</Badge>
                  ) : null}
                  {row.diff === 'empty' ? (
                    <Badge variant="secondary">{d('空值 · 已跳过', 'Empty · skipped')}</Badge>
                  ) : null}
                </div>

                {/* Masked preview */}
                <span className="shrink-0 font-mono text-[11.5px] text-muted tabular-nums">
                  {row.maskedValue || '—'}
                </span>
              </li>
            ))}
          </ul>
        </div>
      </div>

      {/* Footer */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border pt-3">
        <Button type="button" variant="ghost">{d('上一步', 'Back')}</Button>
        <div className="flex items-center gap-2">
          <Button type="button" variant="ghost">{d('取消', 'Cancel')}</Button>
          <Button type="button">
            {protection === 'protected' ? <ShieldCheck className="size-4" /> : null}
            {mode === 'update'
              ? protection === 'protected'
                ? d(`用 Passkey 更新 MY_APP_ENV（${selectedCount} 处）`, `Update MY_APP_ENV with Passkey (${selectedCount})`)
                : d(`更新 MY_APP_ENV（${selectedCount} 处）`, `Update MY_APP_ENV (${selectedCount})`)
              : protection === 'protected'
                ? d(`用 Passkey 创建 MY_APP_ENV（${selectedCount} 个字段）`, `Create MY_APP_ENV with Passkey (${selectedCount})`)
                : d(`创建 MY_APP_ENV（${selectedCount} 个字段）`, `Create MY_APP_ENV (${selectedCount} fields)`)}
          </Button>
        </div>
      </div>
    </div>
  );
}

/** Step 3: Done summary showing the single clean Vault secret, `--env-from` command, and delete reminder. */
export function EnvImportDoneStep() {
  const { t } = useTranslation();
  const d = useDraft();
  const fields = ['database_url', 'openai_api_key', 'stripe_webhook_secret', 'next_public_api', 'redis_url'];
  return (
    <div className="flex min-w-0 flex-col gap-4">
      <div className="flex items-start gap-3 rounded-xl border border-mint/30 bg-mint/[0.08] px-4 py-3.5">
        <CheckCircle2 className="mt-0.5 size-5 shrink-0 text-mint-ink" />
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="text-[14px] font-semibold text-foreground">
            {d('已创建 MY_APP_ENV（含 5 个字段）', 'Created MY_APP_ENV with 5 fields')}
          </span>
          <span className="text-xs text-muted">
            {d('跳过 1 个空值字段（debug_token）· 后续新增变量可再次导入增量更新', 'Skipped 1 empty field (debug_token) · Re-import anytime to merge updates')}
          </span>
        </div>
      </div>

      {/* Preview of the single Vault row created */}
      <div className="flex flex-col gap-2 rounded-xl border border-edge bg-card p-3.5 shadow-elevation-0">
        <div className="flex flex-wrap items-center gap-2">
          <span className="flex size-7 items-center justify-center rounded-lg bg-accent/10 text-accent-ink">
            <KeyRound className="size-3.5" />
          </span>
          <span className="font-mono text-sm font-semibold text-foreground">MY_APP_ENV</span>
          <Badge variant="secondary">{t('vaults.standard')}</Badge>
          <Badge variant="outline" className="ml-auto">my-app</Badge>
        </div>
        <div className="flex flex-wrap gap-1.5 pt-0.5">
          {fields.map((field, index) => (
            <Badge key={field} variant="outline" className="font-mono">
              {field}{index === 0 ? ` · ${t('vaults.fields.default')}` : ''}
            </Badge>
          ))}
        </div>
      </div>

      {/* Prefix-free expansion command handoff */}
      <div className="flex flex-col gap-2 rounded-xl border border-edge bg-field p-3.5">
        <div className="flex items-center justify-between gap-2">
          <span className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
            <Terminal className="size-3.5 text-mint-ink" />
            {d('用这行命令替代 .env 启动项目', 'Run your project without a .env file')}
          </span>
          <Button type="button" variant="ghost" size="xs">
            <Copy className="size-3.5" />
            {d('复制命令', 'Copy')}
          </Button>
        </div>
        <CommandLine>vibe vault run --env-from MY_APP_ENV -- npm run dev</CommandLine>
        <span className="text-[11.5px] text-muted">
          {d(
            '自动展开全部 5 个字段，按大写变量名注入子进程（DATABASE_URL、REDIS_URL…），无需加前缀。',
            'Expands all 5 fields directly as uppercase env vars (DATABASE_URL, REDIS_URL…) with no prefix.',
          )}
        </span>
      </div>

      <Notice tone="warning" icon={AlertTriangle}>
        {d(
          '这些环境变量已加密存入 MY_APP_ENV，建议现在删除本地明文 .env.local 文件。',
          'These values are now encrypted in MY_APP_ENV. Consider deleting the plaintext .env.local file.',
        )}
      </Notice>

      <div className="flex items-center justify-end gap-2 border-t border-border pt-3">
        <Button type="button">{d('完成并查看密钥', 'Done')}</Button>
      </div>
    </div>
  );
}
