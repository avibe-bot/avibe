// Shipped `.env` multi-field Vault import dialog (ui/design: vault/env-import/*).
// Parses `.env` files strictly in browser memory, seals every field client-side (blind box for
// Standard; single-Passkey sandbox session for Protected), and saves into ONE multi-field Vault
// secret (new or incrementally updated) so projects never collide on shared env names.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  ArrowRight,
  Check,
  CheckCircle2,
  Copy,
  FileCode2,
  FileUp,
  KeyRound,
  Loader2,
  Lock,
  Server,
  ShieldCheck,
  Sparkles,
  Terminal,
  Upload,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';

import {
  useApi,
  type VaultCreatePayload,
  type VaultFieldsBatchPayload,
  type VaultSecret,
} from '@/context/ApiContext';
import { useProtectedVault } from '@/lib/useProtectedVault';
import { cn, copyTextToClipboard } from '@/lib/utils';
import { openVaultsInBrowser } from '@/lib/vaultBrowserHandoff';
import { sealBlindBox, standardCreateBlindBoxContext } from '@/lib/vaultCrypto';
import { vaultEntryIssue } from '@/lib/vaultEntry';
import {
  classifyEnvUpdateField,
  parseEnvContent,
  suggestSecretNameFromFilename,
  type EnvFieldDiffKind,
  type ParsedEnvEntry,
} from '@/lib/vaultEnvImport';
import { vaultErrorMessage } from '@/lib/vaultErrors';
import {
  MAX_PROTECTED_VAULT_FIELDS,
  MAX_VAULT_FIELDS,
  vaultDefaultField,
  vaultFieldNames,
  vaultMaxFields,
  vaultRecordName,
} from '@/lib/vaultFields';
import { nameIssueAmong } from '@/lib/vaultNameCheck';
import { isTemporaryVaultSecret } from '@/lib/vaultTemporary';
import { isOnePasswordSecret } from '@/lib/vaultOnePassword';

import { AvaultAuthorizationNotice } from './avault-authorization-notice';
import {
  VaultOnePasswordConnectPanel,
  VaultOnePasswordSourceChoice,
  type VaultImportSource,
} from './vault-onepassword-connect';
import { Badge } from './badge';
import { Button } from './button';
import { Dialog, DialogContent, DialogTitle } from './dialog';
import { Input } from './input';
import { SegmentedRadio } from './segmented';
import { Select } from './select';
import { TagInput } from './tag-input';
import { Textarea } from './textarea';
import { VaultEntryNotice } from './vault-entry-notice';
import { VaultProtectedUnlock } from './vault-protected-unlock';

export type EnvImportStep = 1 | 2 | 3;
export type EnvImportMode = 'create' | 'update';
export type EnvImportConflictPolicy = 'keep' | 'overwrite';
export type EnvImportTier = 'standard' | 'protected';

export type EnvImportDoneSummary = {
  mode: EnvImportMode;
  secretName: string;
  protection: EnvImportTier;
  tags: string[];
  defaultField: string;
  fields: string[];
  savedCount: number;
  skippedCount: number;
  sourceFilename: string | null;
};

export type VaultEnvImportViewProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  step: EnvImportStep;
  rawText: string;
  fileName: string | null;
  entries: ParsedEnvEntry[];
  commentLines: number;
  ignoredLines?: number;
  unterminatedQuoteLine?: number | null;
  mode: EnvImportMode;
  secretName: string;
  protection: EnvImportTier;
  tags: string[];
  targetSecretName: string;
  updatableSecrets: VaultSecret[];
  conflictPolicy: EnvImportConflictPolicy;
  selectedIds: ReadonlySet<string>;
  submitting: boolean;
  error: string | null;
  done: EnvImportDoneSummary | null;
  copiedCommand: boolean;
  /** Whether Protected sealing is unlocked & ready (defaults to true in static design frames). */
  protectedReady?: boolean;
  /** Live Protected setup/unlock gate rendered inside Step 2 when the effective tier is Protected. */
  protectedGate?: React.ReactNode;
  /** Rendered inside the dialog when macOS avault needs its one-time Keychain authorization. */
  avaultAuthorizationNotice?: React.ReactNode;
  /** Optional `.env file | 1Password` source choice shown at the top of Step 1. */
  sourceChoice?: React.ReactNode;
  /** When set, replaces the dialog's inner content inside the SAME `<Dialog>` (for 1Password tab). */
  alternateContent?: React.ReactNode;
  onRawTextChange: (next: string) => void;
  onFileSelected: (file: File) => void;
  onStepChange: (step: EnvImportStep) => void;
  onModeChange: (mode: EnvImportMode) => void;
  onSecretNameChange: (name: string) => void;
  onProtectionChange: (tier: EnvImportTier) => void;
  onTagsChange: (tags: string[]) => void;
  onTargetSecretChange: (name: string) => void;
  onConflictPolicyChange: (policy: EnvImportConflictPolicy) => void;
  onToggleEntry: (id: string) => void;
  onSubmit: () => void;
  onCopyCommand: () => void;
  onFinish: () => void;
};

function formatEnvFromCommand(secretName: string): string {
  return ['vibe', 'vault', 'run', '--env-from', secretName, '--', 'npm', 'run', 'dev'].join(' ');
}

function EnvImportStepper({ step }: { step: EnvImportStep }) {
  const { t } = useTranslation();
  const labels = [
    t('vaults.envImport.stepPaste'),
    t('vaults.envImport.stepReview'),
    t('vaults.envImport.stepDone'),
  ];
  return (
    <ol className="flex items-center gap-2" aria-label={t('vaults.envImport.stepsLabel')}>
      {labels.map((label, index) => {
        const n = index + 1;
        const done = n < step;
        const current = n === step;
        return (
          <li key={label} aria-current={current ? 'step' : undefined} className="flex min-w-0 flex-1 items-center gap-2">
            <span
              className={cn(
                'flex size-5 shrink-0 items-center justify-center rounded-full text-2xs font-semibold',
                done
                  ? 'bg-mint text-primary-foreground'
                  : current
                    ? 'border-2 border-mint text-mint-ink'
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

/** Pure props-only view shared by the shipped dialog and its `ui/design: vault/env-import/*` frames. */
export function VaultEnvImportDialogView({
  open,
  onOpenChange,
  step,
  rawText,
  fileName,
  entries,
  commentLines,
  ignoredLines = 0,
  unterminatedQuoteLine = null,
  mode,
  secretName,
  protection,
  tags,
  targetSecretName,
  updatableSecrets,
  conflictPolicy,
  selectedIds,
  submitting,
  error,
  done,
  copiedCommand,
  protectedReady = true,
  protectedGate,
  avaultAuthorizationNotice,
  sourceChoice,
  alternateContent,
  onRawTextChange,
  onFileSelected,
  onStepChange,
  onModeChange,
  onSecretNameChange,
  onProtectionChange,
  onTagsChange,
  onTargetSecretChange,
  onConflictPolicyChange,
  onToggleEntry,
  onSubmit,
  onCopyCommand,
  onFinish,
}: VaultEnvImportViewProps) {
  const { t } = useTranslation();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);

  const targetSecret = useMemo(
    () => updatableSecrets.find((s) => s.name === targetSecretName) ?? updatableSecrets[0] ?? null,
    [updatableSecrets, targetSecretName],
  );
  const targetExistingFields = useMemo(
    () => new Set(targetSecret ? vaultFieldNames(targetSecret) : []),
    [targetSecret],
  );
  const effectiveProtection: EnvImportTier =
    mode === 'update' && targetSecret
      ? (targetSecret.protection === 'protected' ? 'protected' : 'standard')
      : protection;
  const protectedIssue = effectiveProtection === 'protected' ? vaultEntryIssue() : null;
  const selectedEntries = useMemo(
    () => entries.filter((entry) => !entry.isEmpty && selectedIds.has(entry.id)),
    [entries, selectedIds],
  );
  const maxFieldsForTier = vaultMaxFields(effectiveProtection);
  const projectedFieldCount = useMemo(
    () =>
      mode === 'update'
        ? new Set([...targetExistingFields, ...selectedEntries.map((entry) => entry.fieldName)]).size
        : selectedEntries.length,
    [mode, selectedEntries, targetExistingFields],
  );
  const overFieldLimit = projectedFieldCount > maxFieldsForTier;
  const diffCounts = useMemo(() => {
    if (mode !== 'update') return { added: 0, overwritten: 0 };
    let added = 0;
    let overwritten = 0;
    for (const entry of selectedEntries) {
      if (targetExistingFields.has(entry.fieldName)) overwritten += 1;
      else added += 1;
    }
    return { added, overwritten };
  }, [mode, selectedEntries, targetExistingFields]);

  const title = t('vaults.envImport.title');
  const subtitle = t('vaults.envImport.subtitle');
  const firstSelectedId = selectedEntries[0]?.id ?? null;
  const runCommand = done ? formatEnvFromCommand(done.secretName) : '';

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent keepOnOutsideClick className={cn(!alternateContent && step === 2 ? 'max-w-2xl' : 'max-w-xl')}>
        {alternateContent ?? (
          <>
            <DialogTitle className="sr-only">{title}</DialogTitle>

            {/* Branded header matching VaultSecretDialog */}
            <div className="flex min-w-0 items-start gap-3 pr-6">
              <span className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-accent/15 text-accent-ink">
                <FileUp className="size-5" />
              </span>
              <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                <span className="break-words text-sm font-semibold text-foreground">{title}</span>
                <span className="break-words text-xs text-muted">{subtitle}</span>
              </div>
            </div>

            <EnvImportStepper step={step} />

        {error ? (
          <div role="alert" className="flex items-start gap-2.5 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2.5 text-xs text-destructive-ink">
            <AlertTriangle className="mt-0.5 size-4 shrink-0" />
            <span className="min-w-0 flex-1">{error}</span>
          </div>
        ) : null}
        {avaultAuthorizationNotice}

        {step === 1 ? (
          <div className="flex min-w-0 flex-col gap-4">
            {sourceChoice}
            <input
              ref={fileInputRef}
              type="file"
              accept=".env,.env.*,text/plain"
              className="hidden"
              onChange={(event) => {
                const file = event.target.files?.[0];
                if (file) onFileSelected(file);
                event.target.value = '';
              }}
            />

            <div
              onDragOver={(event) => {
                event.preventDefault();
                setDragging(true);
              }}
              onDragLeave={() => setDragging(false)}
              onDrop={(event) => {
                event.preventDefault();
                setDragging(false);
                const file = event.dataTransfer.files?.[0];
                if (file) onFileSelected(file);
              }}
              className={cn(
                'flex flex-col items-center justify-center gap-2 rounded-xl border border-dashed px-4 py-5 text-center transition-colors',
                dragging
                  ? 'border-mint bg-mint-soft/50'
                  : 'border-border-strong bg-field hover:border-mint hover:bg-mint-soft/40',
              )}
            >
              <span className="flex size-10 items-center justify-center rounded-xl bg-surface text-muted shadow-elevation-0">
                <FileCode2 className="size-5" />
              </span>
              <div className="flex flex-col gap-0.5">
                <span className="text-sm font-medium text-foreground">
                  {fileName
                    ? t('vaults.envImport.dropLoaded', { filename: fileName })
                    : t('vaults.envImport.dropTitle')}
                </span>
                <span className="text-xs text-muted">
                  {t('vaults.envImport.dropHint', {
                    standardMax: MAX_VAULT_FIELDS,
                    protectedMax: MAX_PROTECTED_VAULT_FIELDS,
                  })}
                </span>
              </div>
              <Button
                type="button"
                variant="secondary"
                size="sm"
                className="mt-1"
                onClick={() => fileInputRef.current?.click()}
              >
                <Upload className="size-3.5" />
                {fileName ? t('vaults.envImport.chooseAnotherFile') : t('vaults.envImport.chooseFile')}
              </Button>
            </div>

            <div className="flex flex-col gap-1.5">
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm font-medium text-foreground">
                  {t('vaults.envImport.pasteLabel')}
                </span>
                {entries.length > 0 || ignoredLines > 0 ? (
                  <div className="flex flex-wrap items-center justify-end gap-2 font-mono text-2xs">
                    {entries.length > 0 ? (
                      <span className="text-mint-ink">
                        {commentLines > 0
                          ? t('vaults.envImport.parsedSummaryWithComments', { count: entries.length, comments: commentLines })
                          : t('vaults.envImport.parsedSummary', { count: entries.length })}
                      </span>
                    ) : null}
                    {ignoredLines > 0 ? (
                      <span className="text-gold-ink">
                        {t('vaults.envImport.parsedSummaryIgnored', { ignored: ignoredLines })}
                      </span>
                    ) : null}
                  </div>
                ) : null}
              </div>
              <Textarea
                aria-label={t('vaults.envImport.pasteLabel')}
                value={rawText}
                onChange={(event) => onRawTextChange(event.target.value)}
                rows={7}
                spellCheck={false}
                autoComplete="off"
                placeholder={t('vaults.envImport.pastePlaceholder')}
                className="font-mono text-xs leading-5"
              />
              {unterminatedQuoteLine !== null ? (
                <div role="alert" className="flex items-start gap-2 rounded-lg border border-gold/40 bg-gold/10 px-3 py-2 text-xs text-foreground">
                  <AlertTriangle className="mt-0.5 size-3.5 shrink-0 text-gold-ink" />
                  <span>{t('vaults.envImport.unterminatedQuoteWarning', { line: unterminatedQuoteLine })}</span>
                </div>
              ) : null}
            </div>

            <div role="note" className="flex items-start gap-2.5 rounded-lg border border-edge bg-surface-2 px-3 py-2.5 text-xs leading-snug text-muted">
              <ShieldCheck className="mt-0.5 size-4 shrink-0 text-muted" />
              <span>{t('vaults.envImport.localOnlyNotice')}</span>
            </div>

            <div className="flex items-center justify-end gap-2 border-t border-border pt-3">
              <Button type="button" variant="ghost" onClick={() => onOpenChange(false)}>
                {t('vaults.dialog.cancel')}
              </Button>
              <Button
                type="button"
                disabled={entries.length === 0}
                onClick={() => onStepChange(2)}
              >
                {t('vaults.envImport.nextReview', { count: entries.length })}
                <ArrowRight className="size-4" />
              </Button>
            </div>
          </div>
        ) : step === 2 ? (
          <div className="flex min-w-0 flex-col gap-4">
            <div className="flex flex-col gap-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="text-sm font-medium text-foreground">
                  {t('vaults.envImport.destination')}
                </span>
                <SegmentedRadio
                  value={mode}
                  ariaLabel={t('vaults.envImport.destinationModeLabel')}
                  onChange={(value) => onModeChange(value as EnvImportMode)}
                  options={[
                    { id: 'create', label: t('vaults.envImport.modeCreate') },
                    {
                      id: 'update',
                      label: t('vaults.envImport.modeUpdate'),
                      disabled: updatableSecrets.length === 0,
                    },
                  ]}
                />
              </div>

              {mode === 'create' ? (
                <>
                  <div className="grid gap-3 sm:grid-cols-2">
                    <div className="flex flex-col gap-1.5">
                      <span className="text-sm font-medium text-foreground">
                        {t('vaults.envImport.secretName')}
                      </span>
                      <Input
                        aria-label={t('vaults.envImport.secretName')}
                        value={secretName}
                        onChange={(event) => onSecretNameChange(event.target.value)}
                        spellCheck={false}
                        autoComplete="off"
                        disabled={submitting}
                        className="font-mono text-sm"
                      />
                    </div>
                    <div className="flex flex-col gap-1.5">
                      <span className="text-sm font-medium text-foreground">
                        {t('vaults.envImport.tagsOptional')}
                      </span>
                      <TagInput
                        values={tags}
                        onChange={onTagsChange}
                        ariaLabel={t('vaults.envImport.tagsOptional')}
                        placeholder={t('vaults.envImport.addTagPlaceholder')}
                      />
                    </div>
                  </div>

                  {/* Tier cards matching VaultSecretForm */}
                  <div className="flex flex-col gap-1.5">
                    <span className="text-sm font-medium text-foreground">
                      {t('vaults.dialog.protection')}
                    </span>
                    <div className="grid grid-cols-2 gap-2.5">
                      {([
                        {
                          key: 'standard' as const,
                          icon: Server,
                          title: t('vaults.dialog.standardProtection'),
                          desc: t('vaults.dialog.standardHelp'),
                        },
                        {
                          key: 'protected' as const,
                          icon: ShieldCheck,
                          title: t('vaults.dialog.protectedProtection'),
                          desc: t('vaults.dialog.protectedHelp'),
                        },
                      ]).map(({ key, icon: Icon, title: tierTitle, desc }) => {
                        const selected = protection === key;
                        return (
                          <button
                            key={key}
                            type="button"
                            aria-pressed={selected}
                            disabled={submitting}
                            onClick={() => onProtectionChange(key)}
                            className={cn(
                              'flex flex-col gap-1.5 rounded-lg border p-3 text-left transition-colors',
                              selected ? 'border-2 border-mint bg-mint-soft' : 'border-edge bg-field hover:bg-field-hover',
                            )}
                          >
                            <span className="flex items-center gap-2">
                              <Icon className={cn('size-4', selected ? 'text-mint-ink' : 'text-muted')} />
                              <span className="flex-1 text-sm font-semibold text-foreground">{tierTitle}</span>
                              {selected ? <Check className="size-4 text-mint-ink" /> : null}
                            </span>
                            <span className="text-xs leading-snug text-muted">{desc}</span>
                          </button>
                        );
                      })}
                    </div>
                  </div>
                </>
              ) : (
                <div className="flex flex-col gap-2.5 rounded-xl border border-edge bg-field p-3.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-sm font-medium text-foreground">
                      {t('vaults.envImport.targetSecret')}
                    </span>
                    {targetSecret ? (
                      <Badge variant={targetSecret.protection === 'protected' ? 'warning' : 'secondary'}>
                        {targetSecret.protection === 'protected' ? t('vaults.protected') : t('vaults.standard')}
                      </Badge>
                    ) : null}
                  </div>
                  <Select
                    aria-label={t('vaults.envImport.targetSecret')}
                    value={targetSecret?.name ?? ''}
                    disabled={submitting}
                    onChange={(event) => onTargetSecretChange(event.target.value)}
                    className="font-mono text-sm"
                  >
                    {updatableSecrets.map((s) => (
                      <option key={s.name} value={s.name}>
                        {t('vaults.envImport.targetSecretOption', { name: s.name, count: vaultFieldNames(s).length })}
                      </option>
                    ))}
                  </Select>
                  <div className="flex flex-wrap items-center justify-between gap-2 pt-0.5 text-xs text-muted">
                    <span>{t('vaults.envImport.untouchedFieldsHint')}</span>
                    <div className="flex items-center gap-2">
                      <span>{t('vaults.envImport.existingFieldsPolicyLabel')}</span>
                      <SegmentedRadio
                        value={conflictPolicy}
                        ariaLabel={t('vaults.envImport.existingFieldsPolicyLabel')}
                        onChange={(value) => onConflictPolicyChange(value as EnvImportConflictPolicy)}
                        options={[
                          { id: 'keep', label: t('vaults.envImport.policyKeep') },
                          { id: 'overwrite', label: t('vaults.envImport.policyOverwrite') },
                        ]}
                      />
                    </div>
                  </div>
                </div>
              )}

              {effectiveProtection === 'protected' ? (
                protectedGate ? (
                  <>
                    {protectedGate}
                    {protectedReady ? (
                      <div role="note" className="flex items-start gap-2.5 rounded-lg border border-gold/40 bg-gold/10 px-3 py-2.5 text-xs leading-snug text-foreground">
                        <Lock className="mt-0.5 size-4 shrink-0 text-gold-ink" />
                        <span>{t('vaults.envImport.protectedBatchNotice')}</span>
                      </div>
                    ) : null}
                  </>
                ) : protectedIssue ? (
                  <VaultEntryNotice issue={protectedIssue} />
                ) : (
                  <div role="note" className="flex items-start gap-2.5 rounded-lg border border-gold/40 bg-gold/10 px-3 py-2.5 text-xs leading-snug text-foreground">
                    <Lock className="mt-0.5 size-4 shrink-0 text-gold-ink" />
                    <span>{t('vaults.envImport.protectedBatchNotice')}</span>
                  </div>
                )
              ) : null}
              {overFieldLimit ? (
                <div role="alert" className="flex items-start gap-2.5 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2.5 text-xs text-destructive-ink">
                  <AlertTriangle className="mt-0.5 size-4 shrink-0" />
                  <span>
                    {t('vaults.envImport.errors.tooManyFields', {
                      tier: t(effectiveProtection === 'protected' ? 'vaults.protected' : 'vaults.standard'),
                      max: maxFieldsForTier,
                      total: projectedFieldCount,
                    })}
                  </span>
                </div>
              ) : null}
            </div>

            {/* Parsed fields checklist */}
            <div className="flex flex-col gap-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <span className="text-sm font-medium text-foreground">
                    {t('vaults.envImport.fieldsHeading', { selected: selectedEntries.length, total: entries.length })}
                  </span>
                  {mode === 'update' ? (
                    <Badge variant="info">
                      {t('vaults.envImport.diffSummary', diffCounts)}
                    </Badge>
                  ) : null}
                </div>
                <span className="text-xs text-muted">{t('vaults.envImport.uppercaseInjectHint')}</span>
              </div>

              <div className="max-h-72 overflow-y-auto rounded-xl border border-edge bg-card shadow-elevation-0">
                <ul className="divide-y divide-border">
                  {entries.map((entry) => {
                    const checked = !entry.isEmpty && selectedIds.has(entry.id);
                    const baseDiff: EnvFieldDiffKind | null =
                      mode === 'update'
                        ? classifyEnvUpdateField(entry, targetExistingFields, conflictPolicy)
                        : entry.isEmpty
                          ? 'empty'
                          : null;
                    // Reflect the actual submission outcome: an existing field re-checked under
                    // Keep will overwrite the stored value, so always show the overwrite warning.
                    const diff: EnvFieldDiffKind | null =
                      baseDiff === 'keep' && checked ? 'overwrite' : baseDiff;
                    const isDefault = mode === 'create' && entry.id === firstSelectedId;
                    const badgeId = `env-import-badges-${entry.id}`;
                    const hasBadges = Boolean(isDefault || entry.normalizedFrom || diff);
                    return (
                      <li
                        key={entry.id}
                        className={cn(
                          'flex flex-wrap items-center gap-x-3 gap-y-1.5 px-3 py-2.5 transition-colors',
                          diff === 'overwrite' && checked && 'bg-gold/10',
                          diff === 'add' && checked && 'bg-mint-soft/50',
                          entry.isEmpty && 'bg-surface-2/60 opacity-65',
                        )}
                      >
                        <button
                          type="button"
                          role="checkbox"
                          aria-checked={checked}
                          aria-label={entry.fieldName}
                          aria-describedby={hasBadges ? badgeId : undefined}
                          disabled={entry.isEmpty || submitting}
                          onClick={() => onToggleEntry(entry.id)}
                          className={cn(
                            'flex size-4 shrink-0 items-center justify-center rounded border transition-colors',
                            checked
                              ? 'border-mint bg-mint text-primary-foreground'
                              : 'border-border-strong bg-field',
                            entry.isEmpty && 'cursor-not-allowed',
                          )}
                        >
                          {checked ? <Check className="size-3" strokeWidth={3} /> : null}
                        </button>

                        <div id={hasBadges ? badgeId : undefined} className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
                          <span className={cn('truncate font-mono text-sm font-semibold', checked ? 'text-foreground' : 'text-muted')}>
                            {entry.fieldName}
                          </span>
                          {isDefault ? (
                            <Badge variant="success" className="px-2">{t('vaults.fields.default')}</Badge>
                          ) : null}
                          {entry.normalizedFrom ? (
                            <Badge variant="info">{t('vaults.envImport.fromOriginal', { name: entry.normalizedFrom })}</Badge>
                          ) : null}
                          {diff === 'add' ? (
                            <Badge variant="success">
                              <Sparkles className="size-3" />
                              {t('vaults.envImport.badgeNewField')}
                            </Badge>
                          ) : null}
                          {diff === 'overwrite' && checked ? (
                            <Badge variant="warning">
                              <AlertTriangle className="size-3" />
                              {t('vaults.envImport.badgeOverwrite')}
                            </Badge>
                          ) : null}
                          {diff === 'keep' || (diff === 'overwrite' && !checked) ? (
                            <Badge variant="secondary">{t('vaults.envImport.badgeUnchanged')}</Badge>
                          ) : null}
                          {diff === 'empty' ? (
                            <Badge variant="secondary">{t('vaults.envImport.badgeEmpty')}</Badge>
                          ) : null}
                        </div>

                        <span className="shrink-0 font-mono text-xs text-muted tabular-nums">
                          {entry.maskedValue || t('vaults.envImport.emptyValueMask')}
                        </span>
                      </li>
                    );
                  })}
                </ul>
              </div>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border pt-3">
              <Button type="button" variant="ghost" disabled={submitting} onClick={() => onStepChange(1)}>
                {t('vaults.envImport.back')}
              </Button>
              <div className="flex items-center gap-2">
                <Button type="button" variant="ghost" disabled={submitting} onClick={() => onOpenChange(false)}>
                  {t('vaults.dialog.cancel')}
                </Button>
                <Button
                  type="button"
                  disabled={
                    submitting ||
                    selectedEntries.length === 0 ||
                    overFieldLimit ||
                    Boolean(protectedIssue) ||
                    (effectiveProtection === 'protected' && !protectedReady)
                  }
                  onClick={onSubmit}
                >
                  {submitting ? (
                    <>
                      <Loader2 className="size-4 animate-spin" />
                      {t('vaults.envImport.saving')}
                    </>
                  ) : (
                    <>
                      {effectiveProtection === 'protected' ? <ShieldCheck className="size-4" /> : null}
                      {mode === 'update'
                        ? effectiveProtection === 'protected'
                          ? t('vaults.envImport.updateProtectedAction', { name: targetSecret?.name ?? '', count: selectedEntries.length })
                          : t('vaults.envImport.updateAction', { name: targetSecret?.name ?? '', count: selectedEntries.length })
                        : effectiveProtection === 'protected'
                          ? t('vaults.envImport.createProtectedAction', { name: secretName.trim() || 'APP_ENV', count: selectedEntries.length })
                          : t('vaults.envImport.createAction', { name: secretName.trim() || 'APP_ENV', count: selectedEntries.length })}
                    </>
                  )}
                </Button>
              </div>
            </div>
          </div>
        ) : done ? (
          <div className="flex min-w-0 flex-col gap-4">
            <div className="flex items-start gap-3 rounded-xl border border-mint/30 bg-mint-soft px-4 py-3.5">
              <CheckCircle2 className="mt-0.5 size-5 shrink-0 text-mint-ink" />
              <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                <span className="text-sm font-semibold text-foreground">
                  {done.mode === 'create'
                    ? t('vaults.envImport.createdTitle', { name: done.secretName, count: done.savedCount })
                    : t('vaults.envImport.updatedTitle', { name: done.secretName, count: done.savedCount })}
                </span>
                <span className="text-xs text-muted">
                  {done.skippedCount > 0
                    ? t('vaults.envImport.doneSubtitleSkipped', { skipped: done.skippedCount })
                    : t('vaults.envImport.doneSubtitle')}
                </span>
              </div>
            </div>

            <div className="flex flex-col gap-2 rounded-xl border border-edge bg-card p-3.5 shadow-elevation-0">
              <div className="flex flex-wrap items-center gap-2">
                <span className="flex size-7 items-center justify-center rounded-lg bg-accent/10 text-accent-ink">
                  <KeyRound className="size-3.5" />
                </span>
                <span className="font-mono text-sm font-semibold text-foreground">{done.secretName}</span>
                <Badge variant={done.protection === 'protected' ? 'warning' : 'secondary'}>
                  {done.protection === 'protected' ? t('vaults.protected') : t('vaults.standard')}
                </Badge>
                {done.tags.map((tg) => (
                  <Badge key={tg} variant="outline">{tg}</Badge>
                ))}
              </div>
              <div className="flex flex-wrap gap-1.5 pt-0.5">
                {done.fields.slice(0, 12).map((field) => (
                  <Badge key={field} variant="outline" className="font-mono">
                    {field === done.defaultField ? t('vaults.envImport.fieldWithDefault', { field }) : field}
                  </Badge>
                ))}
                {done.fields.length > 12 ? (
                  <Badge variant="secondary">{t('vaults.envImport.moreFieldsCount', { count: done.fields.length - 12 })}</Badge>
                ) : null}
              </div>
            </div>

            <div className="flex flex-col gap-2 rounded-xl border border-edge bg-field p-3.5">
              <div className="flex items-center justify-between gap-2">
                <span className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
                  <Terminal className="size-3.5 text-mint-ink" />
                  {t('vaults.envImport.runCommandTitle')}
                </span>
                <Button type="button" variant="ghost" size="xs" onClick={onCopyCommand}>
                  {copiedCommand ? <Check className="size-3.5 text-mint-ink" /> : <Copy className="size-3.5" />}
                  {copiedCommand ? t('vaults.envImport.copiedCommand') : t('vaults.envImport.copyCommand')}
                </Button>
              </div>
              <code className="block min-w-0 break-words rounded-md bg-surface px-2.5 py-1.5 font-mono text-xs text-foreground">
                {runCommand}
              </code>
              <span className="text-xs text-muted">
                {t('vaults.envImport.runCommandHint', { count: done.fields.length })}
              </span>
            </div>

            <div role="note" className="flex items-start gap-2.5 rounded-lg border border-gold/40 bg-gold/10 px-3 py-2.5 text-xs leading-snug text-foreground">
              <AlertTriangle className="mt-0.5 size-4 shrink-0 text-gold-ink" />
              <span>
                {t('vaults.envImport.deleteLocalReminder', {
                  name: done.secretName,
                  filename: done.sourceFilename || '.env',
                })}
              </span>
            </div>

            <div className="flex items-center justify-end gap-2 border-t border-border pt-3">
              <Button type="button" onClick={onFinish}>
                {t('vaults.envImport.doneAction')}
              </Button>
            </div>
          </div>
        ) : null}
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}

/** Stateful container wired to Avibe's Vault API and browser blind-box / Protected sandbox sealing. */
export function VaultEnvImportDialog({
  open,
  onOpenChange,
  existingSecrets,
  canUpdateExisting = true,
  startProtected = false,
  canConnectOnePassword = false,
  onImported,
  onOnePasswordConnected,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  existingSecrets: VaultSecret[];
  canUpdateExisting?: boolean;
  startProtected?: boolean;
  canConnectOnePassword?: boolean;
  onImported: (secretName: string) => void;
  onOnePasswordConnected?: () => void;
}) {
  const { t } = useTranslation();
  const api = useApi();
  const protectedVault = useProtectedVault();
  const [prevOpen, setPrevOpen] = useState(open);
  const [openSeq, setOpenSeq] = useState(0);
  const [importSource, setImportSource] = useState<VaultImportSource>('env');
  const [sourceSwitched, setSourceSwitched] = useState(false);
  const [onePasswordSubmitting, setOnePasswordSubmitting] = useState(false);

  const updatableSecrets = useMemo(
    () =>
      canUpdateExisting
        ? existingSecrets.filter(
            (s) =>
              s.kind !== 'keypair' &&
              !isTemporaryVaultSecret(s) &&
              !isOnePasswordSecret(s) &&
              s.fields_state !== 'corrupt',
          )
        : [],
    [canUpdateExisting, existingSecrets],
  );
  const existingNames = useMemo(() => existingSecrets.map((s) => s.name), [existingSecrets]);

  const [step, setStep] = useState<EnvImportStep>(1);
  const [rawText, setRawText] = useState('');
  // Redacted step-2 entry names kept only while closing so clearing raw secret text
  // immediately does not blank the visible variable list during the close fade.
  const [closingEntries, setClosingEntries] = useState<ParsedEnvEntry[] | null>(null);
  const [fileName, setFileName] = useState<string | null>(null);
  const [mode, setMode] = useState<EnvImportMode>('create');
  const [secretName, setSecretName] = useState('APP_ENV');
  const [nameEdited, setNameEdited] = useState(false);
  const [protectionOverride, setProtectionOverride] = useState<EnvImportTier | null>(null);
  const protection: EnvImportTier = protectionOverride ?? (startProtected ? 'protected' : 'standard');
  const [tags, setTags] = useState<string[]>([]);
  const [targetSecretName, setTargetSecretName] = useState('');
  const [conflictPolicy, setConflictPolicy] = useState<EnvImportConflictPolicy>('keep');
  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set());
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [needsAvaultAuthorization, setNeedsAvaultAuthorization] = useState(false);
  const [done, setDone] = useState<EnvImportDoneSummary | null>(null);
  const [copiedCommand, setCopiedCommand] = useState(false);

  // Reset form state only when reopening (false -> true) so closing keeps the active tab
  // and copy stable through the exit animation instead of snapping back to `.env`.
  if (open !== prevOpen) {
    setPrevOpen(open);
    if (open) {
      setOpenSeq((n) => n + 1);
      setImportSource('env');
      setSourceSwitched(false);
      setOnePasswordSubmitting(false);
      setStep(1);
      setRawText('');
      setClosingEntries(null);
      setFileName(null);
      setMode('create');
      setSecretName('APP_ENV');
      setNameEdited(false);
      setProtectionOverride(null);
      setTags([]);
      setTargetSecretName('');
      setConflictPolicy('keep');
      setSelectedIds(new Set());
      setSubmitting(false);
      setError(null);
      setNeedsAvaultAuthorization(false);
      setDone(null);
      setCopiedCommand(false);
    } else {
      // Snapshot non-secret names if closing on step 2, then drop plaintext draft immediately.
      if (step === 2 && !closingEntries && rawText) {
        const snapshot = parseEnvContent(rawText).entries.map((entry) => ({
          ...entry,
          value: '',
          maskedValue: entry.isEmpty ? '' : '••••',
        }));
        if (snapshot.length > 0) setClosingEntries(snapshot);
      }
      setRawText('');
    }
  }

  const parsed = useMemo(() => parseEnvContent(rawText), [rawText]);
  const targetSecret = useMemo(
    () => updatableSecrets.find((s) => s.name === targetSecretName) ?? updatableSecrets[0] ?? null,
    [updatableSecrets, targetSecretName],
  );
  const effectiveProtection: EnvImportTier =
    mode === 'update' && targetSecret
      ? (targetSecret.protection === 'protected' ? 'protected' : 'standard')
      : protection;
  const entryIssue = vaultEntryIssue();
  const protectedReady = !entryIssue && protectedVault.status === 'unlocked';
  const refreshProtectedVault = protectedVault.refresh;

  useEffect(() => {
    if (open && step === 2 && effectiveProtection === 'protected' && !entryIssue) {
      void refreshProtectedVault();
    }
  }, [open, step, effectiveProtection, entryIssue, refreshProtectedVault]);

  const handleOpenChange = useCallback(
    (next: boolean) => {
      if (!next && (submitting || onePasswordSubmitting)) return;
      if (!next) {
        if (step === 2 && parsed.entries.length > 0) {
          setClosingEntries(
            parsed.entries.map((entry) => ({
              ...entry,
              value: '',
              maskedValue: entry.isEmpty ? '' : '••••',
            })),
          );
        }
        setRawText('');
      }
      onOpenChange(next);
    },
    [onOpenChange, onePasswordSubmitting, parsed.entries, step, submitting],
  );

  const applySelectionForMode = useCallback(
    (
      nextMode: EnvImportMode,
      nextTargetName: string,
      nextPolicy: EnvImportConflictPolicy,
      entries: ParsedEnvEntry[],
    ) => {
      if (nextMode === 'create') {
        setSelectedIds(new Set(entries.filter((e) => !e.isEmpty).map((e) => e.id)));
        return;
      }
      const target = updatableSecrets.find((s) => s.name === nextTargetName) ?? updatableSecrets[0];
      const existing = new Set(target ? vaultFieldNames(target) : []);
      setSelectedIds(
        new Set(
          entries
            .filter((e) => {
              if (e.isEmpty) return false;
              return nextPolicy === 'overwrite' || !existing.has(e.fieldName);
            })
            .map((e) => e.id),
        ),
      );
    },
    [updatableSecrets],
  );

  const handleFileSelected = useCallback(
    (file: File) => {
      setError(null);
      file
        .text()
        .then((content) => {
          setFileName(file.name);
          setRawText(content);
          if (!nameEdited) setSecretName(suggestSecretNameFromFilename(file.name));
        })
        .catch(() => {
          setError(t('vaults.envImport.errors.fileReadFailed'));
        });
    },
    [nameEdited, t],
  );

  const handleStepChange = useCallback(
    (nextStep: EnvImportStep) => {
      setError(null);
      setClosingEntries(null);
      if (nextStep === 2) {
        if (parsed.entries.length === 0) {
          setError(t('vaults.envImport.errors.noEntries'));
          return;
        }
        const resolvedTarget = targetSecretName || updatableSecrets[0]?.name || '';
        setTargetSecretName(resolvedTarget);
        applySelectionForMode(mode, resolvedTarget, conflictPolicy, parsed.entries);
      }
      setStep(nextStep);
    },
    [applySelectionForMode, conflictPolicy, mode, parsed.entries, t, targetSecretName, updatableSecrets],
  );

  const handleModeChange = useCallback(
    (nextMode: EnvImportMode) => {
      if (nextMode === 'update' && updatableSecrets.length === 0) return;
      setError(null);
      setMode(nextMode);
      const resolvedTarget = targetSecretName || updatableSecrets[0]?.name || '';
      if (nextMode === 'update' && !targetSecretName && resolvedTarget) {
        setTargetSecretName(resolvedTarget);
      }
      applySelectionForMode(nextMode, resolvedTarget, conflictPolicy, parsed.entries);
    },
    [applySelectionForMode, conflictPolicy, parsed.entries, targetSecretName, updatableSecrets],
  );

  const handleTargetSecretChange = useCallback(
    (nextTarget: string) => {
      setError(null);
      setTargetSecretName(nextTarget);
      applySelectionForMode('update', nextTarget, conflictPolicy, parsed.entries);
    },
    [applySelectionForMode, conflictPolicy, parsed.entries],
  );

  const handleConflictPolicyChange = useCallback(
    (nextPolicy: EnvImportConflictPolicy) => {
      setError(null);
      setConflictPolicy(nextPolicy);
      applySelectionForMode('update', targetSecretName, nextPolicy, parsed.entries);
    },
    [applySelectionForMode, parsed.entries, targetSecretName],
  );

  const handleToggleEntry = useCallback((id: string) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const handleSubmit = useCallback(async () => {
    setError(null);
    setNeedsAvaultAuthorization(false);
    const totalParsedCount = parsed.entries.length;
    const selectedEntries = parsed.entries.filter((e) => !e.isEmpty && selectedIds.has(e.id));
    if (selectedEntries.length === 0) {
      setError(t('vaults.envImport.errors.noFieldsSelected'));
      return;
    }

    if (mode === 'create') {
      const trimmedName = secretName.trim();
      if (!trimmedName) {
        setError(t('vaults.envImport.errors.nameRequired'));
        return;
      }
      if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(trimmedName)) {
        setError(t('vaults.envImport.errors.nameInvalid'));
        return;
      }
      const nameIssue = nameIssueAmong(trimmedName, existingNames);
      if (nameIssue) {
        const conflict = nameIssue.kind === 'case' ? nameIssue.existing : trimmedName;
        setError(t('vaults.envImport.errors.nameTaken', { name: conflict }));
        return;
      }
      const maxFields = vaultMaxFields(protection);
      if (selectedEntries.length > maxFields) {
        setError(
          t('vaults.envImport.errors.tooManyFields', {
            tier: t(protection === 'protected' ? 'vaults.protected' : 'vaults.standard'),
            max: maxFields,
            total: selectedEntries.length,
          }),
        );
        return;
      }

      if (protection === 'protected' && !protectedReady) {
        return;
      }

      setSubmitting(true);
      try {
        const defaultEntry = selectedEntries[0];
        const defaultField = defaultEntry.fieldName;
        const pubkey = protection === 'standard' ? await api.getVaultPubkey() : null;
        let defaultCrypto: Pick<VaultCreatePayload, 'blind_box' | 'sealed'> | undefined;
        let establishingVmk = false;
        let authzFactorRegistration: Awaited<ReturnType<typeof protectedVault.sealValue>>['authzFactorRegistration'];
        const extraFields: NonNullable<VaultCreatePayload['fields']> = [];

        for (const [index, entry] of selectedEntries.entries()) {
          const record = vaultRecordName(trimmedName, entry.fieldName, defaultField);
          let fieldCrypto: Pick<VaultCreatePayload, 'blind_box' | 'sealed'>;
          if (protection === 'protected') {
            const valueRef = { current: entry.value };
            const sealed = await protectedVault.sealValue(record, 'static', {
              valueRef,
              clear: () => {
                valueRef.current = '';
                setRawText('');
              },
            });
            fieldCrypto = { sealed: sealed.envelope };
            establishingVmk ||= sealed.establishingVmk;
            authzFactorRegistration ??= sealed.authzFactorRegistration;
          } else {
            fieldCrypto = {
              blind_box: await sealBlindBox(entry.value, pubkey!, standardCreateBlindBoxContext(record)),
            };
          }
          if (index === 0) defaultCrypto = fieldCrypto;
          else extraFields.push({ name: entry.fieldName, record, ...fieldCrypto });
        }

        const res = await api.createVaultSecret(
          {
            name: trimmedName,
            kind: 'static',
            protection,
            description: fileName ? t('vaults.envImport.importedDescription', { filename: fileName }) : undefined,
            tags: tags.length ? tags : undefined,
            default_field: defaultField,
            ...(defaultCrypto ?? {}),
            ...(extraFields.length ? { fields: extraFields } : {}),
            ...(establishingVmk
              ? {
                  establishing_vmk: true,
                  ...(authzFactorRegistration ? { authz_factor_registration: authzFactorRegistration } : {}),
                }
              : {}),
          },
          { handleError: false },
        );
        if (!res?.ok) {
          if (protection === 'protected' && res?.code === 'vault_already_initialized') {
            const rawWrapMeta =
              defaultCrypto && 'sealed' in defaultCrypto ? defaultCrypto.sealed?.wrap_meta : undefined;
            await protectedVault.discardAndRefresh(typeof rawWrapMeta === 'string' ? rawWrapMeta : undefined);
            setError(t('vaults.protectedUnlock.errors.alreadyInitialized'));
            return;
          }
          if (res?.code === 'avault_authorization_required') {
            setNeedsAvaultAuthorization(true);
            return;
          }
          throw Object.assign(
            new Error(vaultErrorMessage(t, res, t('vaults.envImport.errors.failed'))),
            res?.code ? { code: res.code } : {},
          );
        }
        if (protection === 'protected') protectedVault.afterCreated();
        const savedFields = res.secret ? vaultFieldNames(res.secret) : selectedEntries.map((e) => e.fieldName);
        setDone({
          mode: 'create',
          secretName: trimmedName,
          protection,
          tags,
          defaultField,
          fields: savedFields,
          savedCount: selectedEntries.length,
          skippedCount: Math.max(0, totalParsedCount - selectedEntries.length),
          sourceFilename: fileName,
        });
        // Clear plaintext from browser state immediately after sealing & saving.
        setRawText('');
        setStep(3);
        onImported(trimmedName);
      } catch (err: unknown) {
        if (typeof err === 'object' && err !== null && 'code' in err && err.code === 'avault_authorization_required') {
          setNeedsAvaultAuthorization(true);
          return;
        }
        setError(vaultErrorMessage(t, err, err instanceof Error ? err.message : t('vaults.envImport.errors.failed')));
      } finally {
        setSubmitting(false);
      }
      return;
    }

    // Mode: incrementally update an existing static secret.
    const target = updatableSecrets.find((s) => s.name === targetSecretName) ?? updatableSecrets[0] ?? null;
    if (!target) {
      setError(t('vaults.envImport.errors.targetRequired'));
      return;
    }
    const targetTier: EnvImportTier = target.protection === 'protected' ? 'protected' : 'standard';
    if (targetTier === 'protected' && !protectedReady) {
      return;
    }
    const existingFieldSet = new Set(vaultFieldNames(target));
    const finalCount = new Set([...existingFieldSet, ...selectedEntries.map((e) => e.fieldName)]).size;
    const maxFields = vaultMaxFields(targetTier);
    if (finalCount > maxFields) {
      setError(
        t('vaults.envImport.errors.tooManyFields', {
          tier: t(targetTier === 'protected' ? 'vaults.protected' : 'vaults.standard'),
          max: maxFields,
          total: finalCount,
        }),
      );
      return;
    }

    setSubmitting(true);
    try {
      const defaultField = vaultDefaultField(target);
      const pubkey = targetTier === 'standard' ? await api.getVaultPubkey() : null;
      const values: NonNullable<VaultFieldsBatchPayload['values']> = [];
      for (const entry of selectedEntries) {
        const record = vaultRecordName(target.name, entry.fieldName, defaultField);
        if (targetTier === 'protected') {
          const valueRef = { current: entry.value };
          const sealed = await protectedVault.sealValue(record, 'static', {
            valueRef,
            clear: () => {
              valueRef.current = '';
              setRawText('');
            },
          });
          values.push({ field: entry.fieldName, record, sealed: sealed.envelope });
        } else {
          values.push({
            field: entry.fieldName,
            record,
            blind_box: await sealBlindBox(entry.value, pubkey!, standardCreateBlindBoxContext(record)),
          });
        }
      }
      const res = await api.updateVaultSecretFields(
        target.name,
        { expected_updated_at: target.updated_at, values },
        { handleError: false },
      );
      if (!res?.ok) {
        if (targetTier === 'protected' && res?.code === 'vault_already_initialized') {
          await protectedVault.discardAndRefresh();
          setError(t('vaults.protectedUnlock.errors.alreadyInitialized'));
          return;
        }
        if (res?.code === 'avault_authorization_required') {
          setNeedsAvaultAuthorization(true);
          return;
        }
        throw Object.assign(
          new Error(vaultErrorMessage(t, res, t('vaults.envImport.errors.failed'))),
          res?.code ? { code: res.code } : {},
        );
      }
      const updatedFields = res.secret
        ? vaultFieldNames(res.secret)
        : [...new Set([...existingFieldSet, ...selectedEntries.map((e) => e.fieldName)])];
      setDone({
        mode: 'update',
        secretName: target.name,
        protection: targetTier,
        tags: target.tags ?? [],
        defaultField,
        fields: updatedFields,
        savedCount: selectedEntries.length,
        skippedCount: Math.max(0, totalParsedCount - selectedEntries.length),
        sourceFilename: fileName,
      });
      setRawText('');
      setStep(3);
      onImported(target.name);
    } catch (err: unknown) {
      if (
        typeof err === 'object' &&
        err !== null &&
        'code' in err &&
        err.code === 'vault_already_initialized'
      ) {
        await protectedVault.discardAndRefresh();
        setError(t('vaults.protectedUnlock.errors.alreadyInitialized'));
        return;
      }
      if (typeof err === 'object' && err !== null && 'code' in err && err.code === 'avault_authorization_required') {
        setNeedsAvaultAuthorization(true);
        return;
      }
      setError(vaultErrorMessage(t, err, err instanceof Error ? err.message : t('vaults.envImport.errors.failed')));
    } finally {
      setSubmitting(false);
    }
  }, [
    api,
    existingNames,
    fileName,
    mode,
    onImported,
    parsed.entries,
    protectedVault,
    protection,
    secretName,
    selectedIds,
    t,
    tags,
    targetSecretName,
    updatableSecrets,
  ]);

  const handleCopyCommand = useCallback(() => {
    if (!done) return;
    const cmd = `vibe vault run --env-from ${done.secretName} -- npm run dev`;
    void copyTextToClipboard(cmd).then((ok) => {
      if (ok) setCopiedCommand(true);
    });
  }, [done]);

  const sourceChoice =
    canConnectOnePassword && !startProtected ? (
      <VaultOnePasswordSourceChoice
        value={importSource}
        disabled={submitting || onePasswordSubmitting}
        autoFocusSelected={sourceSwitched}
        onChange={(next) => {
          if (submitting || onePasswordSubmitting) return;
          setError(null);
          setSourceSwitched(true);
          setImportSource(next);
        }}
      />
    ) : null;

  const showOnePassword = canConnectOnePassword && !startProtected && importSource === 'onepassword';

  return (
    <VaultEnvImportDialogView
      open={open}
      onOpenChange={handleOpenChange}
      step={step}
      sourceChoice={sourceChoice}
      alternateContent={
        showOnePassword ? (
          <VaultOnePasswordConnectPanel
            key={openSeq}
            open={open}
            sourceChoice={sourceChoice}
            onSubmittingChange={setOnePasswordSubmitting}
            onClose={() => handleOpenChange(false)}
            onConnected={() => {
              onOnePasswordConnected?.();
            }}
          />
        ) : undefined
      }
      rawText={rawText}
      fileName={fileName}
      entries={closingEntries ?? parsed.entries}
      commentLines={parsed.commentLines}
      ignoredLines={parsed.ignoredLines}
      unterminatedQuoteLine={parsed.unterminatedQuoteLine}
      mode={mode}
      secretName={secretName}
      protection={protection}
      tags={tags}
      targetSecretName={targetSecretName}
      updatableSecrets={updatableSecrets}
      conflictPolicy={conflictPolicy}
      selectedIds={selectedIds}
      submitting={submitting}
      error={error}
      done={done}
      copiedCommand={copiedCommand}
      protectedReady={protectedReady}
      protectedGate={
        effectiveProtection === 'protected' ? (
          <VaultProtectedUnlock
            warnDraftDiscard
            vault={protectedVault}
            secretName={mode === 'update' ? targetSecret?.name : (secretName.trim() || undefined)}
            onContinueInBrowser={() => openVaultsInBrowser({ kind: 'import' })}
          />
        ) : null
      }
      avaultAuthorizationNotice={needsAvaultAuthorization ? <AvaultAuthorizationNotice forceVisible /> : null}
      onRawTextChange={(next) => {
        setClosingEntries(null);
        setRawText(next);
      }}
      onFileSelected={(file) => {
        setClosingEntries(null);
        handleFileSelected(file);
      }}
      onStepChange={handleStepChange}
      onModeChange={handleModeChange}
      onSecretNameChange={(next) => {
        setNameEdited(true);
        setSecretName(next);
      }}
      onProtectionChange={setProtectionOverride}
      onTagsChange={setTags}
      onTargetSecretChange={handleTargetSecretChange}
      onConflictPolicyChange={handleConflictPolicyChange}
      onToggleEntry={handleToggleEntry}
      onSubmit={() => void handleSubmit()}
      onCopyCommand={handleCopyCommand}
      onFinish={() => handleOpenChange(false)}
    />
  );
}
