// Proposed temporary-secret UI pieces for the Vault (design frames only; no shipped product behavior).
// Drawn strictly from shipped UI primitives and design tokens (`src/index.css`), and paired with the
// real `InboxPage` and `VaultsPage` surfaces via `TempVaultPreview`. Delete this kit file when the
// temporary-secret components ship in `src/`.
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import {
  Asterisk,
  Check,
  Clock,
  Eye,
  KeyRound,
  MoreHorizontal,
  Plus,
  SlidersHorizontal,
  Trash2,
  X,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { InfoHint } from '@/components/ui/info-hint';
import { Input } from '@/components/ui/input';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { SegmentedRadio } from '@/components/ui/segmented';
import { TagInput } from '@/components/ui/tag-input';
import { VaultFieldTemplateMenu } from '@/components/ui/vault-field-list';
import { VaultGenerateControl } from '@/components/ui/vault-generate';
import { DEFAULT_PASSWORD_RECIPE } from '@/lib/vaultGenerate';
import { normalizeTagOrSkillEntry } from '@/lib/vaultTags';

import { useDraft } from './draft';

const noop = () => {};
const FIELD_LABEL = 'text-[13px] font-medium text-foreground';

/** Request-row temporary marker chip, placed beside 「填写密钥」 in Inbox and Vaults pending lists. */
export function TempRequestChip({ minutes }: { minutes: number }) {
  const d = useDraft();
  return (
    <Badge variant="success">
      {d(`临时 · ${minutes} 分钟`, `Temp · ${minutes} min`)}
    </Badge>
  );
}

/**
 * Secret-row badges for a filled temporary secret in the Vault list: replaces the Standard/Protected
 * tier chip with the 「临时密钥」 label and a live countdown chip styled after the 活跃授权 GrantChip.
 */
export function TempSecretBadges({ countdown }: { countdown: string }) {
  const { i18n } = useTranslation();
  const d = useDraft();
  const isEn = i18n.language.startsWith('en');
  return (
    <>
      <Badge variant="secondary">{d('临时密钥', 'Temporary')}</Badge>
      <span className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-full border border-mint/40 bg-mint-soft px-2.5 py-0.5 text-[11px] font-medium text-mint-ink">
        <Clock className="size-3 shrink-0" />
        {isEn ? (
          <span>
            Deletes in <span className="font-mono font-semibold tabular-nums">{countdown}</span>
          </span>
        ) : (
          <span>
            <span className="font-mono font-semibold tabular-nums">{countdown}</span> 后删除
          </span>
        )}
      </span>
    </>
  );
}

/**
 * Row action menu for a temporary secret: offers only immediate deletion (no Edit, rename,
 * tier change, or add-field entry).
 */
export function TempSecretRowMenu() {
  const { t } = useTranslation();
  const d = useDraft();
  const [open, setOpen] = useState(false);
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button variant="ghost" size="icon" aria-label={t('vaults.rowActions')} aria-haspopup="menu">
          <MoreHorizontal className="size-4" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="end"
        className="max-h-[var(--radix-popover-content-available-height)] w-52 overflow-y-auto p-1"
        role="menu"
      >
        <button
          type="button"
          role="menuitem"
          onClick={() => setOpen(false)}
          className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm text-destructive-ink transition-colors hover:bg-destructive/10"
        >
          <Trash2 className="size-4" />
          {d('立即删除', 'Delete now')}
        </button>
      </PopoverContent>
    </Popover>
  );
}

type TempVaultSlots = {
  requestBadge: HTMLSpanElement | null;
  secretBadges: HTMLSpanElement | null;
  secretMenu: HTMLSpanElement | null;
};

/**
 * Renders the real shipped `InboxPage` or `VaultsPage` and portals ONLY the unshipped temporary-secret
 * visual markers (request chip, secret countdown badges, and delete-only row menu) into the matching
 * fixture row, without changing product code.
 */
export function TempVaultPreview({
  tempRequestName,
  tempRequestMinutes = 15,
  tempSecretName,
  tempSecretCountdown = '14:32',
  children,
}: {
  tempRequestName?: string;
  tempRequestMinutes?: number;
  tempSecretName?: string;
  tempSecretCountdown?: string;
  children: ReactNode;
}) {
  const rootRef = useRef<HTMLDivElement>(null);
  const [slots, setSlots] = useState<TempVaultSlots>({
    requestBadge: null,
    secretBadges: null,
    secretMenu: null,
  });

  useEffect(() => {
    const root = rootRef.current;
    if (!root) return undefined;

    const hiddenElements = new Set<HTMLElement>();
    const createdSlots = new Set<HTMLSpanElement>();

    const hide = (el: HTMLElement | null) => {
      if (!el || hiddenElements.has(el)) return;
      el.style.display = 'none';
      hiddenElements.add(el);
    };

    const ensureSlot = (parent: HTMLElement, key: string): HTMLSpanElement => {
      const existing = parent.querySelector<HTMLSpanElement>(`:scope > span[data-design-temp-slot="${key}"]`);
      if (existing) return existing;
      const slot = document.createElement('span');
      slot.className = 'contents';
      slot.dataset.designTempSlot = key;
      parent.appendChild(slot);
      createdSlots.add(slot);
      return slot;
    };

    const sync = () => {
      let requestBadge: HTMLSpanElement | null = null;
      let secretBadges: HTMLSpanElement | null = null;
      let secretMenu: HTMLSpanElement | null = null;

      if (tempRequestName) {
        const spans = root.querySelectorAll<HTMLSpanElement>('span.font-mono');
        for (const span of spans) {
          if (span.textContent?.trim() !== tempRequestName) continue;
          if (span.closest('li')) continue;
          const badgeRow = span.parentElement;
          if (badgeRow) {
            requestBadge = ensureSlot(badgeRow, 'request');
            break;
          }
        }
      }

      if (tempSecretName) {
        const items = root.querySelectorAll<HTMLLIElement>('ul[aria-label] > li');
        for (const item of items) {
          const nameSpan = item.querySelector<HTMLSpanElement>('span.font-mono');
          if (nameSpan?.textContent?.trim() !== tempSecretName) continue;
          const badgeRow = nameSpan.parentElement;
          if (badgeRow) {
            const tierBadge = nameSpan.nextElementSibling as HTMLElement | null;
            if (tierBadge && !tierBadge.dataset.designTempSlot) hide(tierBadge);
            secretBadges = ensureSlot(badgeRow, 'badges');
          }
          const menuWrap = item.lastElementChild as HTMLElement | null;
          if (menuWrap) {
            const shippedTrigger = menuWrap.querySelector<HTMLElement>(':scope > button');
            hide(shippedTrigger);
            secretMenu = ensureSlot(menuWrap, 'menu');
          }
          break;
        }
      }

      setSlots((prev) =>
        prev.requestBadge === requestBadge
        && prev.secretBadges === secretBadges
        && prev.secretMenu === secretMenu
          ? prev
          : { requestBadge, secretBadges, secretMenu },
      );
    };

    sync();
    const observer = new MutationObserver(sync);
    observer.observe(root, { childList: true, subtree: true });

    return () => {
      observer.disconnect();
      for (const el of hiddenElements) el.style.display = '';
      for (const slot of createdSlots) slot.remove();
    };
  }, [tempRequestName, tempSecretName]);

  return (
    <div ref={rootRef} className="contents">
      {children}
      {slots.requestBadge ? createPortal(<TempRequestChip minutes={tempRequestMinutes} />, slots.requestBadge) : null}
      {slots.secretBadges ? createPortal(<TempSecretBadges countdown={tempSecretCountdown} />, slots.secretBadges) : null}
      {slots.secretMenu ? createPortal(<TempSecretRowMenu />, slots.secretMenu) : null}
    </div>
  );
}

/**
 * Proposed temporary-secret request dialog: mirrors the shipped `VaultSecretDialog` + `VaultSecretForm`
 * provision layout, removing the Standard/Protected tier chooser and adding the single auto-delete line.
 */
export function TempSecretDialog({
  secretName,
  minutes = 15,
  description = '',
  tags = [],
  hasPrefilledAdvanced = false,
}: {
  secretName: string;
  minutes?: number;
  description?: string;
  tags?: string[];
  hasPrefilledAdvanced?: boolean;
}) {
  const { t } = useTranslation();
  const d = useDraft();
  const title = d('Agent 需要一个临时密钥', 'An agent needs a temporary secret');

  return (
    <Dialog open onOpenChange={noop}>
      <DialogContent keepOnOutsideClick>
        <DialogTitle className="sr-only">{title}</DialogTitle>
        <div className="flex min-w-0 items-start gap-3 pr-6">
          <span className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-accent/15 text-accent-ink">
            <KeyRound className="size-5" />
          </span>
          <div className="flex min-w-0 flex-1 flex-col gap-0.5">
            <span className="break-words text-[15px] font-semibold text-foreground [overflow-wrap:anywhere]">{title}</span>
            <span className="break-words text-xs text-muted [overflow-wrap:anywhere]">{t('vaults.request.help')}</span>
          </div>
        </div>

        <form className="flex min-w-0 flex-col gap-4" onSubmit={(event) => event.preventDefault()}>
          {/* Name highlight + single-line temporary lifetime notice — one cohesive header card above the value input. */}
          <div className="flex flex-col gap-2.5 rounded-xl bg-accent/15 p-3.5">
            <div className="flex items-center gap-3">
              <Asterisk className="size-[18px] shrink-0 text-accent-ink" />
              <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                <span className="text-[10px] font-semibold uppercase tracking-wide text-muted">{t('vaults.dialog.nameUpper')}</span>
                <span className="whitespace-normal break-all font-mono text-[15px] font-semibold text-foreground">{secretName}</span>
              </div>
              <Badge variant="success">{d('临时密钥', 'Temporary')}</Badge>
            </div>
            <div className="flex items-center gap-1.5 border-t border-accent/20 pt-2.5 text-xs font-medium text-mint-ink">
              <Clock className="size-3.5 shrink-0" />
              <span>{d(`填写后 ${minutes} 分钟自动删除`, `Deletes automatically ${minutes} min after saving`)}</span>
            </div>
          </div>

          {/* Value — identical to shipped provision mode. */}
          <div className="flex flex-col gap-1.5">
            <div className="flex flex-col gap-1.5">
              <span className={FIELD_LABEL}>{t('vaults.dialog.value')}</span>
              <div className="flex flex-col gap-2">
                <div className="self-start">
                  <SegmentedRadio<'text' | 'file'>
                    value="text"
                    onChange={noop}
                    ariaLabel={t('vaults.dialog.valueSource')}
                    options={[
                      { id: 'text', label: t('vaults.dialog.valueSourceText') },
                      { id: 'file', label: t('vaults.dialog.valueSourceFile') },
                    ]}
                  />
                </div>
                <div className="flex items-start gap-2">
                  <VaultGenerateControl
                    recipe={DEFAULT_PASSWORD_RECIPE}
                    onRecipeChange={noop}
                    onValue={noop}
                    open={false}
                    onOpenChange={noop}
                    labelled
                    showLabel
                  >
                    <Input
                      type="password"
                      value=""
                      onChange={noop}
                      placeholder={t('vaults.dialog.valuePlaceholder')}
                      spellCheck={false}
                      autoComplete="off"
                      aria-label={t('vaults.dialog.value')}
                      className="min-w-0 flex-1 font-mono text-xs"
                    />
                  </VaultGenerateControl>
                  <Button type="button" variant="ghost" size="icon" aria-label={t('vaults.dialog.showValue')}>
                    <Eye className="size-4" />
                  </Button>
                </div>
              </div>
              <div className="-ml-2.5 flex flex-wrap items-center gap-0.5">
                <span className="mr-1.5 flex items-center">
                  <Button type="button" variant="ghost" size="xs" className="px-2.5 text-[13px] text-muted hover:text-foreground">
                    <Plus />
                    {t('vaults.fields.add')}
                  </Button>
                  <InfoHint hover content={t('vaults.fields.multiHint')} label={t('vaults.dialog.moreInfo')} />
                </span>
                <VaultFieldTemplateMenu onApply={noop} />
              </div>
            </div>
            <span className="text-[11px] text-muted">{t('vaults.dialog.provisionValueHelp')}</span>
          </div>

          <label className="flex flex-col gap-1.5">
            <span className={FIELD_LABEL}>{t('vaults.dialog.description')}</span>
            <Input
              value={description}
              onChange={noop}
              placeholder={t('vaults.dialog.descriptionPlaceholder')}
            />
          </label>

          <div className="flex flex-col gap-1.5">
            <span className={FIELD_LABEL}>{t('vaults.dialog.tags')}</span>
            <TagInput
              values={tags}
              onChange={noop}
              normalize={normalizeTagOrSkillEntry}
              suggestions={[]}
              placeholder={t('vaults.dialog.tagsPlaceholder')}
              ariaLabel={t('vaults.dialog.tags')}
              removeLabel={(value) => t('vaults.dialog.removeChip', { value })}
            />
            <span className="text-[11px] text-muted">{t('vaults.dialog.tagsHelp')}</span>
          </div>

          {/* No protection tier chooser: temporary secrets are always Standard tier. */}

          {/* Advanced — collapsed proxy policy, identical to shipped provision mode. */}
          <div className="flex flex-col overflow-hidden rounded-[10px] bg-surface-2">
            <button type="button" aria-expanded={false} className="flex items-center gap-1.5 px-3 py-2.5 text-left">
              <SlidersHorizontal className="size-3.5 text-muted" />
              <span className="flex-1 text-xs font-semibold text-foreground">{t('vaults.dialog.advanced')}</span>
              {hasPrefilledAdvanced ? <span className="size-1.5 rounded-full bg-mint" aria-hidden /> : null}
            </button>
          </div>

          <div className="mt-1 flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-end">
            <Button type="button" variant="destructive-soft" className="w-full sm:mr-auto sm:w-auto">
              <X className="size-3.5" />
              {t('vaults.approval.deny')}
            </Button>
            <Button type="button" variant="ghost" className="w-full sm:w-auto">
              {t('vaults.approval.close')}
            </Button>
            <Button type="submit" className="w-full sm:w-auto" disabled>
              <Check className="size-4" />
              {t('vaults.request.saveAndWake')}
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}
