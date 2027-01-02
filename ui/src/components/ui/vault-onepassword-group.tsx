// Shipped 1Password account wrapper & vault groups for the Vaults page
// (ui/design: vault/onepassword/groups*, not-reachable, limit-reached-phone, refused, vault-gone, moved-home).
import { memo, useCallback, useMemo, useRef, useState, type ReactNode } from 'react';
import {
  AlertTriangle,
  Ban,
  CloudOff,
  Hourglass,
  KeyRound,
  Link2,
  Lock,
  MoreHorizontal,
  Pencil,
  RefreshCw,
  Unlink,
} from 'lucide-react';
import { Trans, useTranslation } from 'react-i18next';

import type { VaultSecret } from '@/context/ApiContext';
import { formatRelativeTime } from '@/lib/relativeTime';
import { cn } from '@/lib/utils';
import type { OnePasswordAccountState } from '@/lib/vaultOnePassword';
import { VaultRowTags } from '@/components/workbench/VaultListTags';
import { useIncrementalList } from '@/components/workbench/useIncrementalList';

import { Badge } from './badge';
import { Button } from './button';
import { Popover, PopoverContent, PopoverTrigger } from './popover';

const SearchHighlight = memo(function SearchHighlight({ text, terms }: { text: string; terms: readonly string[] }) {
  const regex = useMemo(() => {
    if (!terms.length) return null;
    const escaped = [...terms]
      .sort((a, b) => b.length - a.length)
      .map((term) => term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
    return new RegExp(`(${escaped.join('|')})`, 'ig');
  }, [terms]);
  if (!regex) return <>{text}</>;
  return (
    <>
      {text.split(regex).map((part, index) =>
        index % 2 ? (
          <mark key={index} className="rounded-sm bg-gold/20 text-inherit">
            {part}
          </mark>
        ) : (
          part
        ),
      )}
    </>
  );
});

function proxyHosts(secret: VaultSecret): string[] {
  const hosts = (secret.policy as { allowed_hosts?: unknown } | undefined)?.allowed_hosts;
  return Array.isArray(hosts) ? hosts.filter((h): h is string => typeof h === 'string') : [];
}

export type VaultOnePasswordAccountProps = {
  state: OnePasswordAccountState;
  /** Formatted recovery time for `limit` (e.g. `明天 08:13`), or null if unknown. */
  until?: string | null;
  /** Plain message from the backend when `state === 'error'`. */
  errorMessage?: string | null;
  /** Optional `ⓘ` hint shown inline beside the account notice when `state === 'error'`. */
  errorHint?: ReactNode;
  /** Shown on `refused` and `cannot-open` when the current user may replace the token. */
  canReplace?: boolean;
  onReplace?: () => void;
  children: ReactNode;
};

/**
 * Wraps every vault group belonging to one connected 1Password token.
 * Account-level trouble is shown ONCE above its first group, while each group's rows stay listed and dimmed.
 */
export function VaultOnePasswordAccount({
  state,
  until,
  errorMessage,
  errorHint,
  canReplace = false,
  onReplace,
  children,
}: VaultOnePasswordAccountProps) {
  const { t } = useTranslation();

  const notice = (() => {
    switch (state) {
      case 'ok':
        return null;
      case 'unreachable':
        return {
          icon: CloudOff,
          line: t('vaults.onepassword.noticeUnreachable'),
          action: false,
          role: 'status' as const,
        };
      case 'limit':
        return {
          icon: Hourglass,
          line: until
            ? t('vaults.onepassword.noticeLimit', { until })
            : t('vaults.onepassword.noticeLimitSoon'),
          action: false,
          role: 'status' as const,
        };
      case 'refused':
        return {
          icon: Ban,
          line: t('vaults.onepassword.noticeRefused'),
          action: true,
          role: 'alert' as const,
        };
      case 'cannot-open':
        return {
          icon: Lock,
          line: t('vaults.onepassword.noticeCannotOpen'),
          action: true,
          role: 'status' as const,
        };
      case 'error':
        return {
          icon: AlertTriangle,
          line: errorMessage || t('vaults.onepassword.noticeUnreachable'),
          hint: errorHint ?? null,
          action: false,
          role: 'status' as const,
        };
    }
  })();

  const NoticeIcon = notice?.icon;

  return (
    <div className="flex flex-col gap-3">
      {notice && NoticeIcon ? (
        <div
          role={notice.role}
          className="flex flex-wrap items-center gap-x-3 gap-y-2 rounded-xl border border-gold/40 bg-gold/10 px-4 py-3"
        >
          <NoticeIcon className="size-4 shrink-0 text-gold-ink" />
          <span className="inline-flex min-w-0 flex-1 basis-60 flex-wrap items-center gap-1.5 text-sm font-medium text-foreground">
            <span>{notice.line}</span>
            {'hint' in notice && notice.hint ? notice.hint : null}
          </span>
          {notice.action && canReplace && onReplace ? (
            <Button type="button" variant="secondary" size="sm" onClick={onReplace}>
              {t('vaults.onepassword.menuNewToken')}
            </Button>
          ) : null}
        </div>
      ) : null}
      {children}
    </div>
  );
}

const OnePasswordEntryRow = memo(function OnePasswordEntryRow({
  entry,
  dim,
  terms,
  now,
  selectedTags,
  canEdit,
  onToggleTag,
  onOpenEntry,
}: {
  entry: VaultSecret;
  dim: boolean;
  terms: readonly string[];
  now: number;
  selectedTags: string[];
  canEdit: boolean;
  onToggleTag: (tag: string) => void;
  onOpenEntry: (entry: VaultSecret, trigger?: HTMLButtonElement | null) => void;
}) {
  const { t, i18n } = useTranslation();
  const [menuOpen, setMenuOpen] = useState(false);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const hosts = proxyHosts(entry);
  const title = entry.onepassword?.title || entry.description || '';
  const usageText = entry.last_used_at
    ? t('vaults.onepassword.rowUsedAt', {
        used: t('vaults.used', { count: entry.use_count }),
        at: formatRelativeTime(entry.last_used_at, t, now, { alwaysRelative: true }),
      })
    : t('vaults.neverUsed');
  const hostsTitle = useMemo(() => {
    if (hosts.length <= 1) return hosts[0];
    return new Intl.ListFormat(i18n.resolvedLanguage || i18n.language || 'en', {
      style: 'short',
      type: 'unit',
    }).format(hosts);
  }, [hosts, i18n]);

  return (
    <li
      aria-disabled={dim || undefined}
      className={cn(
        'flex flex-wrap items-center gap-x-3.5 gap-y-2 rounded-xl border border-edge bg-surface px-4 py-3 shadow-elevation-0 md:flex-nowrap',
        dim && 'opacity-60',
      )}
    >
      <div className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-accent/10 text-accent-ink">
        <KeyRound className="size-4" />
      </div>
      <div className="flex min-w-0 flex-1 flex-col gap-1">
        <div className="flex flex-wrap items-center gap-2">
          <span className="truncate font-mono text-sm font-semibold">
            <SearchHighlight text={entry.name} terms={terms} />
          </span>
          <Badge variant="secondary">{t('vaults.standard')}</Badge>
        </div>
        <span className="truncate text-xs text-muted">
          {title ? (
            <Trans
              i18nKey="vaults.onepassword.rowSubtitle"
              values={{ usage: usageText }}
              components={{ title: <SearchHighlight text={title} terms={terms} /> }}
            />
          ) : (
            usageText
          )}
        </span>
      </div>
      <div className="order-last flex w-full min-w-0 flex-wrap items-center gap-1.5 md:order-none md:w-auto md:max-w-sm md:flex-col md:items-end">
        <VaultRowTags secret={entry} selected={selectedTags} onToggle={onToggleTag} />
        {hosts.length > 0 ? (
          <Badge variant="info" className="max-w-full gap-1" title={hostsTitle}>
            <span className="truncate">{t('vaults.proxyHost', { host: hosts[0] })}</span>
            {hosts.length > 1 ? <span>{t('vaults.onepassword.moreHosts', { count: hosts.length - 1 })}</span> : null}
          </Badge>
        ) : null}
      </div>
      {canEdit ? (
        <div className="shrink-0">
          <Popover open={menuOpen} onOpenChange={setMenuOpen}>
            <PopoverTrigger asChild>
              <Button
                ref={triggerRef}
                variant="ghost"
                size="icon"
                aria-label={t('vaults.rowActions')}
                aria-haspopup="menu"
              >
                <MoreHorizontal className="size-4" />
              </Button>
            </PopoverTrigger>
            <PopoverContent align="end" className="w-44 p-1" role="menu">
              <button
                type="button"
                role="menuitem"
                onClick={() => {
                  setMenuOpen(false);
                  onOpenEntry(entry, triggerRef.current);
                }}
                className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm text-foreground transition-colors hover:bg-wash"
              >
                <Pencil className="size-4 text-muted" />
                {t('vaults.editSecret')}
              </button>
            </PopoverContent>
          </Popover>
        </div>
      ) : null}
    </li>
  );
});

export type VaultOnePasswordGroupProps = {
  /** Vault label shown after `1Password · ` (disambiguated as `Avibe · 2` across accounts). */
  vaultLabel: string;
  /** Number shown in the group header badge (omitted when `state` is `gone` or `too_large`). */
  count: number;
  state: 'active' | 'gone' | 'too_large';
  /** True when the parent account is in trouble; dims entries without deleting them. */
  dim?: boolean;
  entries: VaultSecret[];
  /** Filter/sort key resetting the 60-row progressive rendering slice. */
  listResetKey?: string;
  /** Secret name that must remain included in the rendered slice. */
  pinnedEntryName?: string | null;
  terms: readonly string[];
  now: number;
  selectedTags: string[];
  /** Whether the current user may edit Vault entries (shows row 「⋯」 -> Edit). */
  canEdit: boolean;
  onToggleTag: (tag: string) => void;
  onOpenEntry: (entry: VaultSecret, trigger?: HTMLButtonElement | null) => void;
  /** Whether the current user may manage this connection (shows the group 「⋯」 menu). */
  canManage: boolean;
  /** Whether replacing the token is currently available (helper supported + owner). */
  canReplace: boolean;
  onReplace: (trigger?: HTMLButtonElement | null) => void;
  onDisconnect: (trigger?: HTMLButtonElement | null) => void;
};

/** One 1Password vault group rendered below Avibe's own secret list. */
export const VaultOnePasswordGroup = memo(function VaultOnePasswordGroup({
  vaultLabel,
  count,
  state,
  dim = false,
  entries,
  listResetKey = '',
  pinnedEntryName = null,
  terms,
  now,
  selectedTags,
  canEdit,
  onToggleTag,
  onOpenEntry,
  canManage,
  canReplace,
  onReplace,
  onDisconnect,
}: VaultOnePasswordGroupProps) {
  const { t } = useTranslation();
  const [groupMenuOpen, setGroupMenuOpen] = useState(false);
  const groupMenuTriggerRef = useRef<HTMLButtonElement | null>(null);
  const heading = t('vaults.onepassword.groupHeading', { vault: vaultLabel });

  const minVisibleCount = useMemo(() => {
    if (!pinnedEntryName) return 0;
    const idx = entries.findIndex((entry) => entry.name === pinnedEntryName);
    return idx >= 0 ? idx + 1 : 0;
  }, [entries, pinnedEntryName]);

  const {
    visibleCount,
    hasMore,
    loadMore,
    sentinelRef,
  } = useIncrementalList(entries.length, listResetKey, { minVisibleCount });

  const renderedEntries = useMemo(
    () => entries.slice(0, visibleCount),
    [entries, visibleCount],
  );

  const handleReplace = useCallback(() => {
    setGroupMenuOpen(false);
    onReplace(groupMenuTriggerRef.current);
  }, [onReplace]);

  const handleDisconnect = useCallback(() => {
    setGroupMenuOpen(false);
    onDisconnect(groupMenuTriggerRef.current);
  }, [onDisconnect]);

  return (
    <section aria-label={heading} className="flex w-full flex-col gap-2 pb-2">
      <div className="flex items-center gap-2 px-1">
        <Link2 className="size-4 shrink-0 text-accent-ink" />
        <span className="truncate text-sm font-semibold">{heading}</span>
        {state === 'active' ? <Badge variant="secondary">{count}</Badge> : null}
        <span className="flex-1" />
        {canManage ? (
          <Popover open={groupMenuOpen} onOpenChange={setGroupMenuOpen}>
            <PopoverTrigger asChild>
              <Button
                ref={groupMenuTriggerRef}
                variant="ghost"
                size="icon"
                aria-label={t('vaults.onepassword.groupActionsLabel')}
                aria-haspopup="menu"
              >
                <MoreHorizontal className="size-4" />
              </Button>
            </PopoverTrigger>
            <PopoverContent align="end" className="w-44 p-1" role="menu">
              {canReplace ? (
                <button
                  type="button"
                  role="menuitem"
                  onClick={handleReplace}
                  className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm text-foreground transition-colors hover:bg-wash"
                >
                  <RefreshCw className="size-4 text-muted" />
                  {t('vaults.onepassword.menuNewToken')}
                </button>
              ) : null}
              <button
                type="button"
                role="menuitem"
                onClick={handleDisconnect}
                className="flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-left text-sm text-destructive-ink transition-colors hover:bg-destructive/10"
              >
                <Unlink className="size-4" />
                {t('vaults.onepassword.menuDisconnect')}
              </button>
            </PopoverContent>
          </Popover>
        ) : null}
      </div>

      {state === 'gone' ? (
        <p role="status" className="rounded-xl border border-edge bg-surface px-4 py-3 text-sm text-muted">
          {t('vaults.onepassword.vaultGone')}
        </p>
      ) : state === 'too_large' ? (
        <p role="status" className="rounded-xl border border-edge bg-surface px-4 py-3 text-sm text-muted">
          {t('vaults.onepassword.errors.list_too_large')}
        </p>
      ) : renderedEntries.length > 0 ? (
        <>
          <ul aria-label={heading} className="flex flex-col gap-2">
            {renderedEntries.map((entry) => (
              <OnePasswordEntryRow
                key={entry.name}
                entry={entry}
                dim={dim}
                terms={terms}
                now={now}
                selectedTags={selectedTags}
                canEdit={canEdit}
                onToggleTag={onToggleTag}
                onOpenEntry={onOpenEntry}
              />
            ))}
          </ul>
          {hasMore ? (
            <div ref={sentinelRef} className="flex justify-center py-2">
              <Button type="button" variant="outline" size="xs" onClick={loadMore}>
                {t('workbench.inbox.loadMore')}
              </Button>
            </div>
          ) : null}
        </>
      ) : null}
    </section>
  );
});
