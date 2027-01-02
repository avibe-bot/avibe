// Shipped 1Password opened-entry dialog (ui/design: vault/onepassword/entry-open*).
// 1Password's own metadata (name, title, vault, fields) is read-only and loaded on demand via
// POST /api/vault/sources/item; Avibe's side edits allowed hosts, always_ask, and tags via PATCH.
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { AlertTriangle, Clock, Link2, Loader2, Lock } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { useApi, type VaultSecret } from '@/context/ApiContext';
import { useLatestRef } from '@/lib/useLatestRef';
import { cn } from '@/lib/utils';
import {
  extractOnePasswordError,
  normalizeVaultAllowedHost,
  onePasswordEntryErrorMessage,
} from '@/lib/vaultOnePassword';
import { normalizeTagOrSkillEntry, partitionTags, toSkillTag } from '@/lib/vaultTags';

import { AvaultAuthorizationNotice } from './avault-authorization-notice';
import { Badge } from './badge';
import { Button } from './button';
import { Dialog, DialogContent, DialogTitle } from './dialog';
import { InfoHint } from './info-hint';
import { Switch } from './switch';
import { TagInput } from './tag-input';
import { VaultFieldReferences } from './vault-field-list';

const FIELD_LABEL = 'text-[13px] font-medium text-foreground';

export type VaultOnePasswordEntryViewProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  secret: VaultSecret;
  vaultTitle: string;
  loadingFields?: boolean;
  loadError?: string | null;
  avaultAuthorizationNotice?: ReactNode;
  allowHosts: string[];
  onAllowHostsChange: (next: string[]) => void;
  alwaysAsk: boolean;
  onAlwaysAskChange: (next: boolean) => void;
  tags: string[];
  onTagsChange: (next: string[]) => void;
  tagSuggestions?: string[];
  /** True when the current user may edit Avibe-side settings; non-managers see read-only with Save hidden. */
  canManage: boolean;
  saving?: boolean;
  saveError?: string | null;
  onHostPendingChange?: (pending: boolean) => void;
  onTagPendingChange?: (pending: boolean) => void;
  saveDisabled?: boolean;
  onSave?: () => void;
  onCloseAutoFocus?: (event: Event) => void;
};

function ReadOnlyChips({ values, mono = false }: { values: string[]; mono?: boolean }) {
  const { t } = useTranslation();
  if (values.length === 0) {
    return <span className="text-xs text-muted">{t('vaults.envImport.emptyValueMask')}</span>;
  }
  return (
    <div className="flex flex-wrap items-center gap-1.5 rounded-lg bg-field px-2.5 py-2">
      {values.map((value) => (
        <span
          key={value}
          className={cn(
            'inline-flex items-center rounded-md bg-card px-2 py-0.5 text-xs text-foreground',
            mono && 'font-mono',
          )}
        >
          {value}
        </span>
      ))}
    </div>
  );
}

/** Pure props-only view shared by the shipped dialog and `ui/design: vault/onepassword/entry-open*`. */
export function VaultOnePasswordEntryView({
  open,
  onOpenChange,
  secret,
  vaultTitle,
  loadingFields = false,
  loadError = null,
  avaultAuthorizationNotice,
  allowHosts,
  onAllowHostsChange,
  alwaysAsk,
  onAlwaysAskChange,
  tags,
  onTagsChange,
  tagSuggestions,
  canManage,
  saving = false,
  saveError = null,
  onHostPendingChange,
  onTagPendingChange,
  saveDisabled = false,
  onSave,
  onCloseAutoFocus,
}: VaultOnePasswordEntryViewProps) {
  const { t } = useTranslation();
  const title = secret.onepassword?.title || secret.description || secret.name;
  const fields = secret.fields ?? [];
  const defaultField = secret.default_field ?? '';
  const fieldsKnown = Boolean(secret.onepassword?.fields_known) || fields.length > 0;
  const fieldTypes = secret.field_types ?? {};
  const askLabel = t('vaults.onepassword.askBeforeUse');

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        keepOnOutsideClick
        className="max-w-xl"
        closeLabel={t('common.close')}
        onCloseAutoFocus={onCloseAutoFocus}
      >
        <DialogTitle className="sr-only">{t('vaults.onepassword.entryTitle')}</DialogTitle>
        <div className="flex min-w-0 items-center gap-3 pr-6">
          <span className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-accent/15 text-accent-ink">
            <Link2 className="size-5" />
          </span>
          <div className="flex min-w-0 flex-1 flex-col gap-0.5">
            <span className="break-words text-sm font-semibold text-foreground">
              {t('vaults.onepassword.entryTitle')}
            </span>
          </div>
        </div>

        <div className="flex min-w-0 flex-col gap-4">
          <div className="flex items-center gap-3 rounded-xl border border-edge bg-surface-2 p-3.5 shadow-elevation-0">
            <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-muted/10 text-muted">
              <Lock className="size-4" />
            </span>
            <div className="flex min-w-0 flex-1 flex-col gap-1">
              <span className="break-words [overflow-wrap:anywhere] font-mono text-[15px] font-semibold text-foreground">
                {secret.name}
              </span>
              <div className="flex flex-wrap items-center gap-1.5">
                <Badge variant="secondary">{t('vaults.standard')}</Badge>
                <span className="min-w-0 break-words [overflow-wrap:anywhere] text-xs text-muted">
                  {t('vaults.onepassword.entryVaultMeta', { title, vault: vaultTitle })}
                </span>
              </div>
            </div>
          </div>

          <p className="flex items-start gap-1.5 text-[11px] leading-relaxed text-muted">
            <Lock className="mt-0.5 size-3 shrink-0" />
            {t('vaults.onepassword.readOnlyNote')}
          </p>

          {avaultAuthorizationNotice}

          <div className="flex flex-col gap-1.5">
            <div className="flex items-center gap-2">
              <span className={FIELD_LABEL}>{t('vaults.onepassword.fieldsLabel')}</span>
              {fieldsKnown ? <Badge variant="secondary">{fields.length}</Badge> : null}
              <InfoHint
                label={t('vaults.onepassword.fieldsHintLabel')}
                content={t('vaults.onepassword.fieldsHint')}
              />
            </div>

            {loadError ? (
              <div
                role="alert"
                className="flex items-start gap-2 rounded-xl border border-gold/40 bg-gold/10 px-3.5 py-2.5 text-xs text-foreground"
              >
                <AlertTriangle className="mt-0.5 size-3.5 shrink-0 text-gold-ink" />
                <span>{loadError}</span>
              </div>
            ) : null}

            {loadingFields && !fieldsKnown ? (
              <div className="flex items-center gap-2 rounded-xl border border-edge bg-card px-3.5 py-3 text-xs text-muted">
                <Loader2 className="size-3.5 animate-spin" />
                {t('vaults.onepassword.loadingFields')}
              </div>
            ) : fields.length > 0 ? (
              <ul className="divide-y divide-border rounded-xl border border-edge bg-card shadow-elevation-0">
                {fields.map((field) => (
                  <li key={field} className="flex items-center gap-2 px-3.5 py-2.5">
                    <span className="min-w-0 flex-1 truncate font-mono text-sm text-foreground">{field}</span>
                    {field === defaultField ? (
                      <Badge variant="success">{t('vaults.fields.default')}</Badge>
                    ) : null}
                    {fieldTypes[field] === 'totp' ? (
                      <Badge variant="info" className="gap-1">
                        <Clock className="size-3" />
                        {t('vaults.onepassword.totpBadge')}
                      </Badge>
                    ) : null}
                  </li>
                ))}
              </ul>
            ) : !loadError && !avaultAuthorizationNotice && fieldsKnown ? (
              <div className="rounded-xl border border-edge bg-card px-3.5 py-2.5 text-xs text-muted">
                {t('vaults.onepassword.noFields')}
              </div>
            ) : null}
          </div>

          {fields.length > 0 ? (
            <VaultFieldReferences secretName={secret.name} fields={fields} defaultField={defaultField} />
          ) : null}

          <div className="flex flex-col gap-3.5 border-t border-border pt-4">
            <span className="text-sm font-semibold text-foreground">{t('vaults.onepassword.avibeSideHeading')}</span>

            <div className="flex flex-col gap-1.5">
              <span className={FIELD_LABEL}>{t('vaults.dialog.allowHosts')}</span>
              {canManage ? (
                <TagInput
                  values={allowHosts}
                  onChange={onAllowHostsChange}
                  normalize={normalizeVaultAllowedHost}
                  placeholder={t('vaults.dialog.allowHostsPlaceholder')}
                  ariaLabel={t('vaults.dialog.allowHosts')}
                  removeLabel={(value) => t('vaults.onepassword.removeChip', { value })}
                  onPendingChange={onHostPendingChange}
                  inputClassName="font-mono text-xs"
                />
              ) : (
                <ReadOnlyChips values={allowHosts} mono />
              )}
              <span className="text-[11px] leading-relaxed text-muted">{t('vaults.dialog.allowHostsHelp')}</span>
            </div>

            <div className="flex items-center gap-3">
              <div className="flex min-w-0 flex-1 items-center gap-1.5">
                <span className={FIELD_LABEL}>{askLabel}</span>
                <InfoHint label={askLabel} content={t('vaults.dialog.alwaysAskSignHelp')} />
              </div>
              <Switch
                size="md"
                checked={alwaysAsk}
                onCheckedChange={onAlwaysAskChange}
                disabled={!canManage || saving}
                label={askLabel}
                className="shrink-0"
              />
            </div>

            <div className="flex flex-col gap-1.5">
              <span className={FIELD_LABEL}>{t('vaults.dialog.tags')}</span>
              {canManage ? (
                <TagInput
                  values={tags}
                  onChange={onTagsChange}
                  normalize={normalizeTagOrSkillEntry}
                  suggestions={tagSuggestions}
                  placeholder={t('vaults.onepassword.tagsPlaceholder')}
                  ariaLabel={t('vaults.dialog.tags')}
                  removeLabel={(value) => t('vaults.onepassword.removeChip', { value })}
                  onPendingChange={onTagPendingChange}
                />
              ) : (
                <ReadOnlyChips values={tags} />
              )}
            </div>
          </div>

          {saveError ? (
            <div
              role="alert"
              className="flex items-start gap-2 rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive-ink"
            >
              <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />
              <span>{saveError}</span>
            </div>
          ) : null}

          <div className="flex items-center justify-end gap-2 border-t border-border pt-3">
            {canManage ? (
              <>
                <Button
                  type="button"
                  variant="ghost"
                  disabled={saving}
                  onClick={() => onOpenChange(false)}
                >
                  {t('vaults.dialog.cancel')}
                </Button>
                <Button
                  type="button"
                  disabled={saving || saveDisabled}
                  onClick={onSave}
                >
                  {saving ? <Loader2 className="size-4 animate-spin" /> : null}
                  {t('vaults.dialog.save')}
                </Button>
              </>
            ) : (
              <Button type="button" variant="ghost" onClick={() => onOpenChange(false)}>
                {t('common.close')}
              </Button>
            )}
          </div>
        </div>
      </DialogContent>
    </Dialog>
  );
}

/** Stateful container: loads fields via POST /api/vault/sources/item and saves Avibe-side settings via PATCH. */
export function VaultOnePasswordEntryDialog({
  open,
  onOpenChange,
  secret,
  vaultTitle,
  existingSecrets,
  canManage,
  onSecretLoaded,
  onSaved,
  onCloseAutoFocus,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  secret: VaultSecret;
  vaultTitle: string;
  existingSecrets: VaultSecret[];
  canManage: boolean;
  onSecretLoaded?: (updated: VaultSecret) => void;
  onSaved: (name: string) => void;
  onCloseAutoFocus?: (event: Event) => void;
}) {
  const { t } = useTranslation();
  const tRef = useLatestRef(t);
  const api = useApi();
  const mountedRef = useRef(true);
  const onSecretLoadedRef = useLatestRef(onSecretLoaded);

  const [loadedSecret, setLoadedSecret] = useState<VaultSecret>(secret);
  const [loadingFields, setLoadingFields] = useState(() => Boolean(open && !secret.onepassword?.fields_known));
  const [loadError, setLoadError] = useState<string | null>(null);
  const [needsAvaultAuth, setNeedsAvaultAuth] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const [allowHosts, setAllowHosts] = useState<string[]>(() => {
    const hosts = (secret.policy as { allowed_hosts?: unknown } | undefined)?.allowed_hosts;
    return Array.isArray(hosts) ? hosts.filter((h): h is string => typeof h === 'string') : [];
  });
  const [alwaysAsk, setAlwaysAsk] = useState<boolean>(
    () => (secret.policy as { always_ask?: unknown } | undefined)?.always_ask === true,
  );
  const [tags, setTags] = useState<string[]>(() => secret.tags ?? []);
  const [skillTags, setSkillTags] = useState<string[]>([]);
  const [hostPending, setHostPending] = useState(false);
  const [tagPending, setTagPending] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    void Promise.resolve().then(async () => {
      if (cancelled || !mountedRef.current) return;
      setLoadingFields(true);
      setLoadError(null);
      setNeedsAvaultAuth(false);
      try {
        const res = await api.openVaultSourceItem({ name: secret.name });
        if (cancelled || !mountedRef.current) return;
        if (!res?.ok) {
          if (res?.code === 'avault_authorization_required') {
            setNeedsAvaultAuth(true);
            return;
          }
          setLoadError(onePasswordEntryErrorMessage(tRef.current, res));
          return;
        }
        if (res.secret) {
          setLoadedSecret(res.secret);
          onSecretLoadedRef.current?.(res.secret);
        }
      } catch (err: unknown) {
        if (cancelled || !mountedRef.current) return;
        const parsed = extractOnePasswordError(err);
        if (parsed.code === 'avault_authorization_required') {
          setNeedsAvaultAuth(true);
          return;
        }
        setLoadError(onePasswordEntryErrorMessage(tRef.current, parsed));
      } finally {
        if (!cancelled && mountedRef.current) setLoadingFields(false);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [api, loadAttempt, onSecretLoadedRef, open, secret.name, tRef]);

  useEffect(() => {
    if (!open || !canManage || typeof api.listSkills !== 'function') return;
    let cancelled = false;
    void api
      .listSkills({ scope: 'global' })
      .then((res) => {
        if (cancelled || !res?.ok) return;
        const next = (res.skills ?? [])
          .map((skill) => (typeof skill?.name === 'string' ? toSkillTag(skill.name) : ''))
          .filter(Boolean);
        setSkillTags(next);
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [api, canManage, open]);

  const tagSuggestions = useMemo(() => {
    const all = new Set<string>(skillTags);
    for (const item of existingSecrets) {
      const parts = partitionTags(item.tags);
      for (const tg of parts.tags) all.add(tg);
      for (const sk of parts.skills) all.add(toSkillTag(sk));
    }
    return [...all].sort((a, b) => a.localeCompare(b));
  }, [existingSecrets, skillTags]);

  const handleSave = useCallback(async () => {
    if (!canManage || saving || hostPending || tagPending) return;
    setSaving(true);
    setSaveError(null);
    try {
      const existingAuth = (loadedSecret.policy as { auth?: unknown } | undefined)?.auth;
      const policy: Record<string, unknown> = {
        ...(existingAuth ? { auth: existingAuth } : {}),
        ...(allowHosts.length > 0 ? { allowed_hosts: allowHosts } : {}),
      };
      const res = await api.updateVaultSecret(
        secret.name,
        {
          tags,
          policy,
          always_ask: alwaysAsk,
        },
        { handleError: false },
      );
      if (!mountedRef.current) return;
      if (!res?.ok) {
        setSaveError(t('vaults.request.saveFailed'));
        return;
      }
      onSaved(secret.name);
    } catch {
      if (!mountedRef.current) return;
      setSaveError(t('vaults.request.saveFailed'));
    } finally {
      if (mountedRef.current) setSaving(false);
    }
  }, [allowHosts, alwaysAsk, api, canManage, hostPending, loadedSecret.policy, onSaved, saving, secret.name, t, tagPending, tags]);

  return (
    <VaultOnePasswordEntryView
      open={open}
      onOpenChange={(next) => {
        if (!next && saving) return;
        onOpenChange(next);
      }}
      secret={loadedSecret}
      vaultTitle={vaultTitle}
      loadingFields={loadingFields}
      loadError={loadError}
      avaultAuthorizationNotice={
        needsAvaultAuth ? (
          <AvaultAuthorizationNotice
            forceVisible
            onAuthorized={() => {
              setNeedsAvaultAuth(false);
              setLoadAttempt((n) => n + 1);
            }}
          />
        ) : undefined
      }
      allowHosts={allowHosts}
      onAllowHostsChange={setAllowHosts}
      alwaysAsk={alwaysAsk}
      onAlwaysAskChange={setAlwaysAsk}
      tags={tags}
      onTagsChange={setTags}
      tagSuggestions={tagSuggestions}
      canManage={canManage}
      saving={saving}
      saveError={saveError}
      onHostPendingChange={setHostPending}
      onTagPendingChange={setTagPending}
      saveDisabled={hostPending || tagPending}
      onSave={() => {
        void handleSave();
      }}
      onCloseAutoFocus={onCloseAutoFocus}
    />
  );
}
