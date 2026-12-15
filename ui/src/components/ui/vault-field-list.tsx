import { useId, useRef, useState, type ReactNode } from 'react';
import { ChevronDown, Clock, Eye, EyeOff, LayoutTemplate, MoreHorizontal, Plus, QrCode, X } from 'lucide-react';
import { Trans, useTranslation } from 'react-i18next';

import { cn } from '@/lib/utils';
import type { VaultFieldNameIssue } from '@/lib/vaultFields';
import { decodeQrImageToTotpText } from '@/lib/vaultTotp';
import { Badge } from './badge';
import { badgeVariants } from './badge-variants';
import { Button } from './button';
import { Input } from './input';
import { Popover, PopoverContent, PopoverTrigger } from './popover';
import { ResponsiveMenu } from './responsive-menu';

// The field list shared by secret creation and editing. Rows lay out by the list's own width
// (`@container/fields`), not the viewport, so a narrow dialog stacks them the same way a phone
// does. Tailwind needs whole class names, so the 25rem breakpoint is spelled out in each one.

/** Field names whose values are identifiers rather than secrets, so they start revealed. */
const REVEALED_BY_DEFAULT = new Set(['username', 'email']);

const MENU_ITEM = 'flex w-full flex-col items-start gap-0.5 rounded-md px-3 py-2 text-left transition-colors hover:bg-wash disabled:cursor-not-allowed disabled:opacity-50 disabled:hover:bg-transparent';

export function VaultFieldsHeader({ count, note }: { count: number; note?: ReactNode }) {
  const { t } = useTranslation();
  return (
    <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
      <span className="flex items-center gap-2 text-[13px] font-medium text-foreground">
        {t('vaults.fields.title')}
        <span className="rounded-md bg-surface-3 px-1.5 text-[11px] font-semibold tabular-nums text-muted">{count}</span>
      </span>
      {note ? <span className="text-xs text-muted">{note}</span> : null}
    </div>
  );
}

/** One bordered list with hairline dividers; adding a field is its last row. */
export function VaultFieldList({ children, onAdd, addDisabled }: {
  children: ReactNode;
  onAdd: () => void;
  addDisabled?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <div className="@container/fields overflow-hidden rounded-xl border border-edge bg-card shadow-elevation-0">
      <div className="divide-y divide-border">{children}</div>
      <button
        type="button"
        onClick={onAdd}
        disabled={addDisabled}
        className="flex w-full items-center gap-1.5 border-t border-dashed border-border-strong px-4 py-2.5 text-[13px] font-medium text-mint-ink transition-colors hover:bg-mint-soft focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50 disabled:hover:bg-transparent"
      >
        <Plus className="size-4" />
        {t('vaults.fields.add')}
      </button>
    </div>
  );
}

type FieldNameSpec =
  | {
      editable: true;
      value: string;
      label: string;
      onChange: (value: string) => void;
      onFocus?: () => void;
      onBlur?: () => void;
      autoFocus?: boolean;
    }
  | { editable: false; title: string };

type FieldValueSpec = {
  value: string;
  /** Show the value in clear regardless of the eye (the generator's popup is open). */
  forceReveal?: boolean;
  /** The value was generated in this dialog and not saved yet: the mint tint. */
  generated?: boolean;
  label: string;
  placeholder: string;
  onChange: (value: string) => void;
  onBlur?: () => void;
  autoFocus?: boolean;
};

type FieldRemoveSpec = {
  label: string;
  /** Removing waits for this inline confirmation; omit it for a row that holds nothing saved. */
  confirm?: ReactNode;
  onRemove: () => unknown;
  /** Keeps the remove control in place but inert, and says why. */
  blockedReason?: string;
};

export function VaultTotpQrButton({
  disabled,
  onDecoded,
  onError,
}: {
  disabled?: boolean;
  onDecoded: (value: string) => void;
  onError: (message: string) => void;
}) {
  const { t } = useTranslation();
  const inputRef = useRef<HTMLInputElement | null>(null);
  const [decoding, setDecoding] = useState(false);

  const handleFile = async (file: File | null | undefined) => {
    if (!file) return;
    setDecoding(true);
    try {
      const decoded = await decodeQrImageToTotpText(file);
      onDecoded(decoded);
    } catch (err: unknown) {
      const code = err instanceof Error ? err.message : '';
      if (code === 'qr_scanner_unsupported') onError(t('vaults.totp.qrUnsupported'));
      else if (code === 'qr_not_found') onError(t('vaults.totp.qrNotFound'));
      else onError(t('vaults.totp.qrReadFailed'));
    } finally {
      setDecoding(false);
      if (inputRef.current) inputRef.current.value = '';
    }
  };

  return (
    <>
      <input
        ref={inputRef}
        type="file"
        accept="image/*"
        className="hidden"
        aria-label={t('vaults.totp.scanQrAria')}
        onChange={(event) => {
          void handleFile(event.target.files?.[0]);
        }}
      />
      <Button
        type="button"
        variant="secondary"
        size="sm"
        disabled={disabled || decoding}
        onClick={() => inputRef.current?.click()}
        className="h-8 shrink-0 px-2.5"
        aria-label={t('vaults.totp.scanQrAria')}
      >
        <QrCode className="size-3.5" />
        <span className="hidden sm:inline">{t('vaults.totp.scanQr')}</span>
      </Button>
    </>
  );
}

/** The 2FA mark beside a lone value: one tap puts it back to a regular value, or marks it. */
export function VaultTotpToggle({ isTotp, onToggle, disabled }: { isTotp: boolean; onToggle: () => void; disabled?: boolean }) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      disabled={disabled}
      aria-pressed={isTotp}
      aria-label={t('vaults.totp.toggleAria')}
      title={isTotp ? t('vaults.totp.toggleUnmark') : t('vaults.totp.toggleMark')}
      onClick={onToggle}
      className={cn(
        'inline-flex h-6 shrink-0 items-center gap-1 rounded-full border px-2 text-[11px] font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50',
        isTotp
          ? 'border-mint/40 bg-mint-soft text-mint-ink hover:bg-mint-soft/70'
          : 'border-border text-muted hover:border-mint hover:text-mint-ink',
      )}
    >
      <Clock className="size-3" />
      {t('vaults.totp.fieldBadge')}
    </button>
  );
}

export function VaultFieldRow({
  field, name, isDefault, isTotp, onToggleTotp, value, action, note, wrapValue, onSetDefault, remove, issue, disabled,
}: {
  /** The row's current name, used in labels and the phone menu's title. */
  field: string;
  name: FieldNameSpec;
  isDefault: boolean;
  /** Marks this row as a 2FA (TOTP) seed field. */
  isTotp?: boolean;
  /** Optional toggle to mark/unmark this row as a 2FA (TOTP) field. */
  onToggleTotp?: () => void;
  value: FieldValueSpec;
  /** Trailing control beside the value, such as a row's Save button. */
  action?: ReactNode;
  /** A line under the row, e.g. the generated mark. */
  note?: ReactNode;
  /** Wraps the value input, e.g. to anchor the generator's popup to it. */
  wrapValue?: (input: ReactNode) => ReactNode;
  onSetDefault?: () => void;
  remove?: FieldRemoveSpec;
  /** What keeps this row from saving; the parent decides when a blank one is worth showing. */
  issue?: VaultFieldNameIssue | 'valueRequired' | null;
  disabled?: boolean;
}) {
  const { t } = useTranslation();
  // A name issue concerns the name as typed (a pending rename may differ from `field`), and
  // each issue marks only the input it is about.
  const typedName = name.editable ? name.value : field;
  const error = issue === 'nameRequired' ? t('vaults.fields.nameRequired')
    : issue === 'nameInvalid' ? t('vaults.fields.nameInvalid')
      : issue === 'nameTaken' ? t('vaults.fields.nameTaken', { field: typedName })
        : issue === 'valueRequired' ? t('vaults.fields.valueRequired')
          : null;
  const errorId = useId();
  const [confirming, setConfirming] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const nameInvalid = Boolean(issue) && issue !== 'valueRequired';
  const valueInvalid = issue === 'valueRequired';
  const canSetDefault = !isDefault && Boolean(onSetDefault);

  const requestRemove = () => {
    if (!remove || remove.blockedReason) return;
    if (remove.confirm) setConfirming(true);
    else void remove.onRemove();
  };
  const confirmRemove = async () => {
    if (!remove) return;
    setRemoving(true);
    try {
      await remove.onRemove();
    } finally {
      setRemoving(false);
      setConfirming(false);
    }
  };

  if (confirming && remove?.confirm) {
    return (
      <div className="flex flex-wrap items-center gap-2 bg-destructive/[0.06] px-3 py-2.5">
        <span className="min-w-0 text-[13px] text-destructive-ink wrap-anywhere">{remove.confirm}</span>
        <span className="ml-auto flex gap-1">
          <Button type="button" variant="ghost" size="xs" autoFocus disabled={removing} onClick={() => setConfirming(false)}>
            {t('vaults.dialog.cancel')}
          </Button>
          <Button type="button" variant="destructive" size="xs" disabled={removing || disabled} onClick={() => void confirmRemove()}>
            {t('vaults.fields.confirmRemove')}
          </Button>
        </span>
      </div>
    );
  }

  return (
    <div className={cn('group/field px-2.5 py-2 transition-colors', isTotp && 'bg-mint-soft/40', error && 'bg-destructive/[0.04]')}>
      <div className="flex flex-col gap-1.5 @[25rem]/fields:flex-row @[25rem]/fields:items-center @[25rem]/fields:gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5 @[25rem]/fields:w-[38%] @[25rem]/fields:shrink-0">
          {name.editable ? (
            <Input
              variant="bare"
              value={name.value}
              onChange={(event) => name.onChange(event.target.value)}
              onFocus={name.onFocus}
              onBlur={name.onBlur}
              autoFocus={name.autoFocus}
              aria-label={name.label}
              aria-invalid={nameInvalid || undefined}
              aria-describedby={nameInvalid ? errorId : undefined}
              placeholder={t('vaults.fields.namePlaceholder')}
              maxLength={64}
              spellCheck={false}
              autoComplete="off"
              disabled={disabled}
              className={cn(
                'h-8 min-w-[5.5rem] flex-1 rounded-md border border-transparent px-2 font-mono text-[13px] transition-colors hover:border-input focus:bg-background focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring',
                nameInvalid && 'border-destructive/50 hover:border-destructive/50',
              )}
            />
          ) : (
            <span title={name.title} className="min-w-0 flex-1 truncate px-2 font-mono text-[13px] leading-8 text-foreground">{field}</span>
          )}
          {isDefault ? (
            <Badge variant="success" className="shrink-0 px-2">{t('vaults.fields.default')}</Badge>
          ) : canSetDefault ? (
            <button
              type="button"
              onClick={onSetDefault}
              disabled={disabled}
              aria-label={t('vaults.fields.setDefaultNamed', { field })}
              className={cn(
                badgeVariants({ variant: 'outline' }),
                'hidden shrink-0 border-dashed px-2 font-medium tracking-normal text-muted opacity-0 hover:border-mint hover:text-mint-ink focus-visible:opacity-100 focus-visible:ring-2 focus-visible:ring-ring group-focus-within/field:opacity-100 group-hover/field:opacity-100 disabled:opacity-0 @[25rem]/fields:inline-flex',
              )}
            >
              {t('vaults.fields.setDefault')}
            </button>
          ) : null}
          {isTotp ? (
            <Badge variant="info" className="shrink-0 gap-1 px-2">
              <Clock className="size-3" />
              {t('vaults.totp.fieldBadge')}
            </Badge>
          ) : null}
          {canSetDefault || onToggleTotp || remove ? (
            <div className="ml-auto shrink-0 @[25rem]/fields:hidden">
              <ResponsiveMenu
                open={menuOpen}
                onOpenChange={setMenuOpen}
                sheetTitle={field}
                className="w-56"
                trigger={(
                  <Button type="button" variant="ghost" size="icon" disabled={disabled}
                    aria-label={t('vaults.fields.rowActions', { field })}
                    className="size-8 text-muted hover:text-foreground">
                    <MoreHorizontal className="size-4" />
                  </Button>
                )}
              >
                {canSetDefault ? (
                  <button type="button" role="menuitem" className={MENU_ITEM}
                    onClick={() => { setMenuOpen(false); onSetDefault?.(); }}>
                    <span className="text-[13px] text-foreground">{t('vaults.fields.setDefault')}</span>
                  </button>
                ) : null}
                {onToggleTotp ? (
                  <button type="button" role="menuitem" className={MENU_ITEM}
                    onClick={() => { setMenuOpen(false); onToggleTotp(); }}>
                    <span className="text-[13px] text-foreground">
                      {isTotp ? t('vaults.totp.toggleUnmark') : t('vaults.totp.toggleMark')}
                    </span>
                  </button>
                ) : null}
                {remove ? (
                  <button type="button" role="menuitem" className={MENU_ITEM} disabled={Boolean(remove.blockedReason)}
                    onClick={() => { setMenuOpen(false); requestRemove(); }}>
                    <span className="text-[13px] text-destructive-ink">{t('vaults.fields.removeField')}</span>
                    {remove.blockedReason ? <span className="text-[11px] text-muted">{remove.blockedReason}</span> : null}
                  </button>
                ) : null}
              </ResponsiveMenu>
            </div>
          ) : null}
        </div>
        <div className="flex min-w-0 flex-1 items-center gap-1.5">
          {(wrapValue ?? ((input: ReactNode) => input))(
            <VaultFieldValueInput field={field} {...value} disabled={disabled} invalid={valueInvalid}
              describedBy={valueInvalid ? errorId : undefined} />,
          )}
          {action}
          {onToggleTotp ? (
            <Button
              type="button"
              variant="ghost"
              size="icon"
              disabled={disabled}
              aria-pressed={Boolean(isTotp)}
              aria-label={t('vaults.totp.toggleAria')}
              title={isTotp ? t('vaults.totp.toggleUnmark') : t('vaults.totp.toggleMark')}
              onClick={onToggleTotp}
              className={cn(
                'hidden size-7 shrink-0 focus-visible:opacity-100 @[25rem]/fields:inline-flex',
                isTotp
                  ? 'bg-cyan-soft text-cyan-ink hover:bg-cyan/20'
                  : 'text-muted opacity-60 hover:bg-cyan-soft hover:text-cyan-ink hover:opacity-100 group-focus-within/field:opacity-100 group-hover/field:opacity-100',
              )}
            >
              <Clock className="size-3.5" />
            </Button>
          ) : null}
          {remove ? (
            <Button
              type="button"
              variant="ghost"
              size="icon"
              disabled={disabled}
              aria-label={remove.label}
              aria-disabled={remove.blockedReason ? true : undefined}
              title={remove.blockedReason}
              onClick={requestRemove}
              className={cn(
                'hidden size-7 shrink-0 text-muted opacity-0 focus-visible:opacity-100 @[25rem]/fields:inline-flex',
                remove.blockedReason
                  ? 'cursor-not-allowed hover:bg-transparent group-focus-within/field:opacity-40 group-hover/field:opacity-40'
                  : 'hover:bg-destructive/10 hover:text-destructive-ink group-focus-within/field:opacity-100 group-hover/field:opacity-100',
              )}
            >
              <X className="size-4" />
            </Button>
          ) : (
            <span aria-hidden className="hidden size-7 shrink-0 @[25rem]/fields:block" />
          )}
        </div>
      </div>
      {error ? <p id={errorId} className="mt-1 px-2 text-xs text-destructive-ink wrap-anywhere">{error}</p> : null}
      {note ? <div className="mt-1.5 px-2">{note}</div> : null}
    </div>
  );
}

function VaultFieldValueInput({
  field, value, label, placeholder, onChange, onBlur, autoFocus, disabled, invalid, describedBy, forceReveal, generated,
}: FieldValueSpec & { field: string; disabled?: boolean; invalid?: boolean; describedBy?: string }) {
  const { t } = useTranslation();
  // Unset until the user toggles, so a row renamed to `username` follows its new name. A row that
  // mounts holding a generated value (Undo of a staged removal) starts masked, even a username row,
  // and stays masked if the value is then edited; only the eye reveals it.
  const [reveal, setReveal] = useState<boolean | null>(() => (generated ? false : null));
  // When the generator's settings close, the value is masked again, whatever the eye showed before
  // (a username row is shown by default; a generated value there is a secret). The eye still works.
  const [wasForced, setWasForced] = useState(Boolean(forceReveal));
  if (wasForced !== Boolean(forceReveal)) {
    setWasForced(Boolean(forceReveal));
    if (!forceReveal) setReveal(false);
  }
  const revealed = forceReveal || (reveal ?? REVEALED_BY_DEFAULT.has(field));
  return (
    <div className="relative min-w-0 flex-1">
      <Input
        type={revealed ? 'text' : 'password'}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        onBlur={onBlur}
        autoFocus={autoFocus}
        aria-label={label}
        aria-invalid={invalid || undefined}
        aria-describedby={describedBy}
        placeholder={placeholder}
        autoComplete="off"
        spellCheck={false}
        disabled={disabled}
        className={cn('pr-9', generated && 'border-mint/40 bg-mint-soft/40 font-mono text-xs', invalid && 'border-destructive/50')}
      />
      <Button
        type="button"
        variant="ghost"
        size="icon"
        disabled={disabled}
        onClick={() => setReveal(!revealed)}
        aria-label={revealed ? t('vaults.fields.hideNamed', { field }) : t('vaults.fields.showNamed', { field })}
        className="absolute right-1 top-1/2 size-7 -translate-y-1/2 text-muted hover:text-foreground"
      >
        {revealed ? <EyeOff className="size-4" /> : <Eye className="size-4" />}
      </Button>
    </div>
  );
}

/**
 * The field-name rule under a field list, shown while a field name has focus. It keeps its place
 * when hidden (invisible, so not announced either): unmounting it as focus left a name moved
 * everything below it, the dialog's Save included, up by its height in the middle of a click, so a
 * press that started on Save could end beside it and the click was lost.
 */
export function VaultFieldNameRule({ shown }: { shown: boolean }) {
  const { t } = useTranslation();
  return (
    <span aria-hidden={shown ? undefined : true} className={cn('text-[11px] text-muted', !shown && 'invisible')}>
      {t('vaults.fields.nameRule')}
    </span>
  );
}

/** How an agent names each field, so the default field's bare-name shorthand is visible. */
export function VaultFieldReferences({ secretName, fields, defaultField }: {
  secretName: string;
  fields: string[];
  defaultField: string;
}) {
  const { t } = useTranslation();
  if (fields.length === 0) return null;
  const name = secretName || t('vaults.fields.referenceName');
  return (
    <div className="flex flex-col gap-1.5 rounded-lg bg-background px-3 py-2.5 text-xs text-muted">
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="mr-0.5">{t('vaults.fields.references')}</span>
        {fields.map((field) => (
          <code
            key={field}
            className={cn(
              'min-w-0 rounded-md px-1.5 py-0.5 font-mono text-[11px] ring-1 wrap-anywhere',
              field === defaultField ? 'bg-mint-soft text-mint-ink ring-mint/30' : 'bg-card text-foreground ring-border',
            )}
          >
            {name}.{field}
          </code>
        ))}
      </div>
      {fields.includes(defaultField) ? (
        <span className="wrap-anywhere">
          <Trans
            i18nKey="vaults.fields.referenceDefault"
            components={{
              name: <code className="font-mono text-[11px] text-foreground">{name}</code>,
              field: <code className="font-mono text-[11px] text-mint-ink">{defaultField}</code>,
            }}
          />
        </span>
      ) : null}
    </div>
  );
}

/** Inline removal copy with the field name set in mono. */
export function VaultFieldRemoveConfirm({ field, revokesGrants }: { field: string; revokesGrants: boolean }) {
  const code = <code className="font-mono">{field}</code>;
  return revokesGrants
    ? <Trans i18nKey="vaults.fields.removeConfirmSaved" components={{ field: code }} />
    : <Trans i18nKey="vaults.fields.removeConfirm" components={{ field: code }} />;
}

/** Field presets for a single value; the value already typed moves into the default field. */
export function VaultFieldTemplateMenu({ disabled, onApply }: {
  disabled?: boolean;
  onApply: (fields: string[], defaultField: string) => void;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const menuId = useId();
  // The trigger unmounts once a template applies, so focus goes to the new rows instead.
  const appliedRef = useRef(false);
  const templates = [
    { label: t('vaults.fields.templateLogin'), fields: ['username', 'password'] },
    { label: t('vaults.fields.templateLogin2fa'), fields: ['username', 'password', 'totp'] },
  ];
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button type="button" variant="ghost" size="xs" disabled={disabled} aria-haspopup="menu"
          className="px-2.5 text-[13px] text-muted hover:text-foreground">
          <LayoutTemplate />
          {t('vaults.fields.useTemplate')}
          <ChevronDown className="opacity-60" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="w-64 p-1"
        role="menu"
        onCloseAutoFocus={(event) => {
          if (appliedRef.current) event.preventDefault();
          appliedRef.current = false;
        }}
      >
        {templates.map((template, index) => (
          <button
            key={template.fields.join('.')}
            type="button"
            role="menuitem"
            aria-label={template.label}
            aria-describedby={`${menuId}-${index}`}
            className={MENU_ITEM}
            onClick={() => {
              appliedRef.current = true;
              setOpen(false);
              onApply(template.fields, 'password');
            }}
          >
            <span className="text-sm font-medium text-foreground">{template.label}</span>
            <span id={`${menuId}-${index}`} className="font-mono text-[11px] text-muted">{template.fields.join(' · ')}</span>
          </button>
        ))}
      </PopoverContent>
    </Popover>
  );
}
