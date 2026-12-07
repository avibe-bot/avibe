// Proposed temporary-secret UI pieces for the Vault (design frames only; no shipped product behavior).
// Every shipped surface (`InboxPage`, `VaultsPage`, `VaultSecretDialog` / `VaultSecretForm`) renders
// unmodified; this kit supplies ONLY the unshipped temporary-secret affordances (request chip,
// lifetime notice line, secret countdown badges, and delete-only row menu) via portals. Delete this
// kit file when the temporary-secret components ship in `src/`.
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { Clock, MoreHorizontal, Trash2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { VaultRequest } from '@/context/ApiContext';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { VaultSecretDialog } from '@/components/ui/vault-secret-dialog';

import { useDraft } from './draft';

const noop = () => {};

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

type TempDialogSlots = {
  badge: HTMLSpanElement | null;
  lifetime: HTMLDivElement | null;
};

/**
 * Renders the REAL shipped `VaultSecretDialog` (and `VaultSecretForm`) for a temporary provision
 * request, applying ONLY the proposed temporary-secret changes via portals/DOM visibility:
 * hides the Standard/Protected tier chooser and the Tags field, replaces the 「尚未设置」 badge with
 * 「临时密钥」, and adds the single-line 「填写后 N 分钟自动删除」 footer inside the top name card.
 * The dialog title (`vaults.request.title`) comes from the frame's `copy` fixture.
 */
export function TempSecretDialog({
  request,
  minutes = 15,
}: {
  request: VaultRequest;
  minutes?: number;
}) {
  const { t } = useTranslation();
  const d = useDraft();
  const [slots, setSlots] = useState<TempDialogSlots>({ badge: null, lifetime: null });

  useEffect(() => {
    const hiddenElements = new Set<HTMLElement>();
    const wrappedCards = new Set<HTMLElement>();
    const createdSlots = new Set<HTMLElement>();

    const hide = (el: HTMLElement | null) => {
      if (!el || hiddenElements.has(el)) return;
      el.style.display = 'none';
      hiddenElements.add(el);
    };

    const sync = () => {
      let badge: HTMLSpanElement | null = null;
      let lifetime: HTMLDivElement | null = null;

      const form = document.querySelector<HTMLFormElement>('[role="dialog"] form');
      if (form) {
        // 1. Name highlight card (first child of the provision form): swap the trailing badge for
        // 「临时密钥」 and append the hairline-separated lifetime line.
        const nameCard = form.firstElementChild as HTMLElement | null;
        if (nameCard) {
          if (!wrappedCards.has(nameCard)) {
            nameCard.style.flexWrap = 'wrap';
            wrappedCards.add(nameCard);
          }
          const shippedBadge = nameCard.querySelector<HTMLElement>(':scope > span:not([data-design-temp-slot])');
          hide(shippedBadge);

          let badgeSlot = nameCard.querySelector<HTMLSpanElement>(':scope > span[data-design-temp-slot="badge"]');
          if (!badgeSlot) {
            badgeSlot = document.createElement('span');
            badgeSlot.className = 'contents';
            badgeSlot.dataset.designTempSlot = 'badge';
            nameCard.appendChild(badgeSlot);
            createdSlots.add(badgeSlot);
          }
          badge = badgeSlot;

          let lifetimeSlot = nameCard.querySelector<HTMLDivElement>(':scope > div[data-design-temp-slot="lifetime"]');
          if (!lifetimeSlot) {
            lifetimeSlot = document.createElement('div');
            lifetimeSlot.className = 'w-full';
            lifetimeSlot.dataset.designTempSlot = 'lifetime';
            nameCard.appendChild(lifetimeSlot);
            createdSlots.add(lifetimeSlot);
          }
          lifetime = lifetimeSlot;
        }

        // 2. Hide the Tags field and the Protection tier chooser (temporary secrets have neither).
        for (const child of Array.from(form.children)) {
          if (!(child instanceof HTMLElement)) continue;
          if (child.querySelector('button[aria-pressed]')) {
            hide(child);
          } else if (!child.querySelector('button[aria-expanded]') && child.querySelector('[role="combobox"]')) {
            hide(child);
          }
        }
      }

      setSlots((prev) => (prev.badge === badge && prev.lifetime === lifetime ? prev : { badge, lifetime }));
    };

    sync();
    const observer = new MutationObserver(sync);
    observer.observe(document.body, { childList: true, subtree: true });

    return () => {
      observer.disconnect();
      for (const el of hiddenElements) el.style.display = '';
      for (const card of wrappedCards) card.style.flexWrap = '';
      for (const slot of createdSlots) slot.remove();
    };
  }, [request.id]);

  return (
    <>
      <VaultSecretDialog
        open
        onOpenChange={noop}
        request={request}
        onCancel={noop}
        cancelLabel={t('vaults.approval.close')}
        onDeny={noop}
        onCreated={noop}
      />
      {slots.badge ? createPortal(<Badge variant="success">{d('临时密钥', 'Temporary')}</Badge>, slots.badge) : null}
      {slots.lifetime
        ? createPortal(
            <div className="flex items-center gap-1.5 border-t border-accent/20 pt-2.5 text-xs font-medium text-mint-ink">
              <Clock className="size-3.5 shrink-0" />
              <span>{d(`填写后 ${minutes} 分钟自动删除`, `Deletes automatically ${minutes} min after saving`)}</span>
            </div>,
            slots.lifetime,
          )
        : null}
    </>
  );
}
