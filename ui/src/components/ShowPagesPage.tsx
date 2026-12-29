import { memo, useCallback, useDeferredValue, useEffect, useMemo, useRef, useState } from 'react';
import {
  ArrowUpRight,
  Check,
  ChevronDown,
  ChevronUp,
  Copy,
  ExternalLink,
  ImageUp,
  Link2,
  Loader2,
  Minus,
  Pencil,
  Plus,
  RefreshCw,
  TriangleAlert,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import clsx from 'clsx';

import { useDock } from '../context/DockContext';
import { useInstanceAuthorization } from '../context/InstanceAuthorizationContext';
import { useWindowManager } from '../context/WindowManagerContext';
import { copyTextToClipboard } from '../lib/utils';
import { useLatestRef } from '../lib/useLatestRef';
import { startVisibleTicker } from '../lib/useVisibleNow';
import { isConfiguredAssistantId } from '../lib/agentBackends';
import { internalPwaLinkTarget, openLinkInNewContext } from '../lib/pwaNavigation';
import { copyHref, displayLink } from '../lib/showPageLinks';
import { type ShowPage, type ShowPagesController, type Visibility } from './useShowPages';
import { appTabHref, isAppleContextClick, tabModifierLabel, type LaunchModifiers } from '../apps/appLaunch';
import { filterShowPages, type ShowPageFilter } from '../apps/appLibrary';
import { SHARED_ACTION_ZONE } from '../apps/rowLayout';
import { ShowPageAvatarTile } from '../apps/showPageAvatarTile';
import { ShowPageSharingSettings } from './workbench/ShowPageSharingSettings';
import { useIncrementalList } from './workbench/useIncrementalList';
import { Button } from './ui/button';
import { Badge } from './ui/badge';
import { Input } from './ui/input';
import { SearchBox } from './ui/search-box';
import { SegmentedRadio } from './ui/segmented';
import { Switch } from './ui/switch';

const LABEL = 'font-mono text-[10px] font-bold uppercase tracking-[0.12em] text-muted';

// Visibility → badge variant, active segmented tone, and status dot. The row
// tile is now a letter avatar (hashed by session), so visibility reads from the
// badge rather than a per-state icon.
const STATUS: Record<Visibility, { badge: 'warning' | 'info' | 'secondary'; dot: string }> = {
  public: { badge: 'warning', dot: 'bg-gold' },
  limited: { badge: 'info', dot: 'bg-mint' },
  private: { badge: 'info', dot: 'bg-cyan' },
  offline: { badge: 'secondary', dot: 'bg-muted' },
};

const rtfCache = new Map<string, Intl.RelativeTimeFormat>();
function getRelativeTimeFormatter(language: string): Intl.RelativeTimeFormat {
  let formatter = rtfCache.get(language);
  if (!formatter) {
    formatter = new Intl.RelativeTimeFormat(language, { numeric: 'auto' });
    rtfCache.set(language, formatter);
  }
  return formatter;
}

interface RowProps {
  page: ShowPage;
  now: number;
  expanded: boolean;
  busy: boolean;
  copied: boolean;
  installed: boolean;
  canPinToDock: boolean;
  canConnectCloud: boolean;
  /** Receives the opening event so a ⌘/Ctrl-click can open a browser tab (§7.1m). */
  onOpen: (sessionId: string, title?: string, launch?: LaunchModifiers) => void;
  onToggleExpand: (sessionId: string) => void;
  onToggleInstall: (sessionId: string, next: boolean) => void;
  onRename: (page: ShowPage, title: string | null) => Promise<void>;
  onUploadIcon: (page: ShowPage, file: File) => Promise<void>;
  onSetOffline: (page: ShowPage, offline: boolean) => void;
  onCopy: (page: ShowPage) => void;
  onReload: () => void;
}

const ShowPageRow = memo(function ShowPageRow({
  page,
  now,
  expanded,
  busy,
  copied,
  installed,
  canPinToDock,
  canConnectCloud,
  onOpen,
  onToggleExpand,
  onToggleInstall,
  onRename,
  onUploadIcon,
  onSetOffline,
  onCopy,
  onReload,
}: RowProps) {
  const { t, i18n } = useTranslation();
  const handleRename = useCallback((title: string | null) => onRename(page, title), [onRename, page]);
  const handleUploadIcon = useCallback((file: File) => onUploadIcon(page, file), [onUploadIcon, page]);
  const handleCopy = useCallback(() => onCopy(page), [onCopy, page]);
  const status = STATUS[page.visibility];
  const label = page.title || page.session_id;
  const agentLabel =
    page.agent && !isConfiguredAssistantId(page.agent)
      ? page.agent
      : page.agent_display_state === 'removed' || isConfiguredAssistantId(page.agent)
        ? t('common.removedAssistant')
        : null;
  const sub = [page.platform ? t(`platform.${page.platform}.title`, { defaultValue: page.platform }) : null, agentLabel]
    .filter(Boolean)
    .join(' · ');

  const relative = (iso: string): string => {
    const then = new Date(iso).getTime();
    if (Number.isNaN(then)) return '';
    const seconds = Math.round((then - now) / 1000);
    const rtf = getRelativeTimeFormatter(i18n.language);
    const abs = Math.abs(seconds);
    if (abs < 60) return rtf.format(Math.round(seconds), 'second');
    if (abs < 3600) return rtf.format(Math.round(seconds / 60), 'minute');
    if (abs < 86400) return rtf.format(Math.round(seconds / 3600), 'hour');
    if (abs < 7 * 86400) return rtf.format(Math.round(seconds / 86400), 'day');
    return new Date(iso).toLocaleDateString(i18n.language, { month: 'short', day: 'numeric' });
  };
  const absolute = (iso: string): string => {
    const date = new Date(iso);
    return Number.isNaN(date.getTime()) ? iso : date.toLocaleString(i18n.language, { dateStyle: 'medium', timeStyle: 'short' });
  };

  const href = copyHref(page);
  const shown = displayLink(page);
  const tabHref = appTabHref({ appId: 'showpage', sessionId: page.session_id });
  const canManage = canPinToDock && page.can_manage === true;

  return (
    <div className={clsx('border-b border-border last:border-b-0', expanded && 'border-y border-mint/30')}>
      {/* Open-click is limited to the title+icon cluster (§7.1e item 5): the row
          owns the expand panel, so a whole-row click would fight the chevron. The
          rest of the row is inert except its explicit controls. */}
      <div
        className={clsx(
          'flex w-full items-center gap-3 px-4 py-3 sm:gap-4 sm:px-5',
          expanded && 'bg-surface-2',
        )}
      >
        {/* flex-1 lives on this inert wrapper; the open button sizes to its
            content (avatar+title+icon cluster) so the blank space to its right
            does NOT open the app — only the cluster does (§7.1e item 5). The
            cluster carries a hover affordance so openability stays discoverable. */}
        <div className="flex min-w-0 flex-1">
          <button
            type="button"
            // A macOS Ctrl-click is the right-click gesture: leave it to the context menu.
            onClick={(e) => !isAppleContextClick(e) && onOpen(page.session_id, page.title ?? undefined, e)}
            // …plus the modifier gesture, which has no other tell here — appended only
            // when this page really resolves to a tab surface (§7.1m).
            title={[
              t('showPages.openApp'),
              tabHref
                ? t('apps.dock.newTabChord', { key: tabModifierLabel() })
                : null,
            ]
              .filter(Boolean)
              .join(' · ')}
            className="group flex min-w-0 cursor-pointer items-center gap-3 rounded-lg text-left transition-colors hover:bg-wash"
          >
            <ShowPageAvatarTile sessionId={page.session_id} title={page.title || ''} iconVersion={page.icon_version} />
            <span className="min-w-0">
              <span className="flex items-center gap-1.5">
                <span
                  className={clsx(
                    'truncate text-[13px] font-semibold text-foreground transition-colors group-hover:text-cyan-ink',
                    !page.title && 'font-mono',
                  )}
                >
                  {label}
                </span>
                {/* Open affordance beside the title — a diagonal ↗ (§7.1h item 2). */}
                <ArrowUpRight
                  size={13}
                  aria-hidden
                  className="shrink-0 text-muted/60 transition-colors group-hover:text-cyan-ink"
                />
              </span>
              {sub ? <span className="block truncate text-[11px] text-muted">{sub}</span> : null}
            </span>
          </button>
        </div>

        {/* Status badge — immediately left of the fixed-width action zone, so its
            right-edge column matches the Apps view exactly (§7.1h item 1). */}
        <Badge variant={status.badge} className="hidden sm:inline-flex">
          <span className={clsx('size-1.5 rounded-full', status.dot)} />
          {t(`showPages.status.${page.visibility}`)}
        </Badge>

        {/* Fixed-width, right-justified action zone (shared with the Apps view) so
            the badge column above never shifts with the toggle label width. */}
        <div className={SHARED_ACTION_ZONE}>
          {/* Install toggle — adds the page to the Apps list (and docks it) or
              removes it from both. Hidden when the caller cannot edit the Dock. */}
          {canPinToDock && (
            <Button
              type="button"
              variant={installed ? 'secondary' : 'accent'}
              size="xs"
              onClick={() => onToggleInstall(page.session_id, !installed)}
            >
              {installed ? <Minus /> : <Plus />}
              <span className="hidden sm:inline">{installed ? t('library.apps.remove') : t('library.ai.add')}</span>
            </Button>
          )}

          {/* Explicit expand affordance for the management/details panel. */}
          <button
            type="button"
            aria-label={t('showPages.details')}
            aria-expanded={expanded}
            onClick={() => onToggleExpand(page.session_id)}
            className="grid size-8 shrink-0 place-items-center rounded-lg text-muted transition-colors hover:bg-wash hover:text-foreground"
          >
            {expanded ? <ChevronUp size={18} className="text-foreground" /> : <ChevronDown size={18} />}
          </button>
        </div>
      </div>

      {expanded ? (
        <div className="bg-surface-2 px-5 pb-6 pt-2">
          <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_300px]">
            <div className="flex flex-col gap-5">
              {canManage ? (
                <>
                  {/* Name + app-icon editor side by side (§7.1j): the name field is
                      intentionally narrow now, leaving room for the icon preview + upload. */}
                  <div className="flex flex-wrap items-start gap-x-6 gap-y-4">
                    <InlineTitleRename page={page} disabled={busy} onRename={handleRename} />
                    <IconEditor page={page} disabled={busy} onUploadIcon={handleUploadIcon} />
                  </div>

                  <div className="flex max-w-[420px] items-center justify-between gap-3">
                    <div>
                      <span className={LABEL}>{t('chat.showPage.availability')}</span>
                      <p className="mt-1 text-[11px] text-muted">
                        {t(page.offline ? 'chat.showPage.availabilityOffline' : 'chat.showPage.availabilityOnline')}
                      </p>
                    </div>
                    <Switch
                      checked={!page.offline}
                      disabled={busy || (page.offline ? !page.can_publish_public : !page.can_manage)}
                      onCheckedChange={(online) => onSetOffline(page, !online)}
                      label={t('chat.showPage.availability')}
                    />
                  </div>
                </>
              ) : null}

              {page.can_publish_public ? (
                <div className="max-w-[420px] border-t border-border pt-4">
                  <ShowPageSharingSettings
                    active={expanded}
                    canManage
                    sessionId={page.session_id}
                    onApplied={onReload}
                  />
                </div>
              ) : null}

              {page.visibility === 'offline' ? (
                <p className="text-[12px] text-muted">{t('showPages.offlineNoLink')}</p>
              ) : (
                <div className="flex flex-col gap-2">
                  <span className={LABEL}>{t('showPages.liveLink')}</span>
                  <div className="flex flex-wrap items-center gap-2">
                    <div className="flex min-w-0 flex-1 items-center gap-2 rounded-lg border border-edge bg-foreground/[0.03] px-3 py-2 shadow-elevation-0">
                      <Link2 size={14} className={page.visibility === 'public' ? 'text-gold-ink' : 'text-cyan-ink'} />
                      <span className="truncate font-mono text-[12px] text-foreground">{shown}</span>
                    </div>
                    <Button type="button" variant="secondary" size="sm" onClick={handleCopy} disabled={!href}>
                      {copied ? <Check size={14} /> : <Copy size={14} />}
                      {copied ? t('showPages.copied') : t('showPages.copy')}
                    </Button>
                    <Button
                      type="button"
                      variant="secondary"
                      size="sm"
                      disabled={!href}
                      onClick={() => {
                        if (!href) return;
                        const internalTarget = internalPwaLinkTarget(href, window.location.href);
                        if (tabHref || !internalTarget) {
                          openLinkInNewContext(href, 'noopener');
                        } else if (internalTarget.navigation === 'spa') {
                          onOpen(page.session_id, page.title ?? undefined);
                        } else {
                          window.location.assign(internalTarget.path);
                        }
                      }}
                    >
                      <ExternalLink size={14} />
                      {t('showPages.open')}
                    </Button>
                  </div>
                  {page.visibility === 'public' && !page.url_available ? (
                    <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
                      <TriangleAlert size={13} className="text-gold-ink" />
                      <span className="text-muted">{t('showPages.cloudOff')}</span>
                      {canConnectCloud ? (
                        <Link to="/settings/remote-access" className="font-semibold text-gold-ink hover:underline">
                          {t('showPages.connectCloud')} →
                        </Link>
                      ) : null}
                    </div>
                  ) : null}
                </div>
              )}

            </div>

            <div className="flex flex-col gap-3 rounded-md border border-edge bg-foreground/[0.02] p-4 shadow-elevation-0">
              <span className={LABEL}>{t('showPages.details')}</span>
              {([
                { k: t('showPages.detail.session'), v: page.session_id, mono: true, to: `/chat/${page.session_id}` },
                { k: t('showPages.detail.workspace'), v: page.path, mono: true },
                { k: t('showPages.detail.created'), v: absolute(page.created_at), mono: false },
                { k: t('showPages.detail.updated'), v: relative(page.updated_at), mono: false },
              ] as Array<{ k: string; v: string; mono: boolean; to?: string }>).map((row) => (
                <div key={row.k} className="flex flex-col gap-1">
                  <span className={LABEL}>{row.k}</span>
                  {row.to ? (
                    <Link
                      to={row.to}
                      className={clsx('break-all text-[12px] text-cyan-ink transition-colors hover:text-foreground hover:underline', row.mono && 'font-mono')}
                    >
                      {row.v}
                    </Link>
                  ) : (
                    <span className={clsx('break-all text-[12px] text-foreground', row.mono && 'font-mono')}>{row.v}</span>
                  )}
                </div>
              ))}
            </div>
          </div>
        </div>
      ) : null}
    </div>
  );
});

const InlineTitleRename: React.FC<{
  page: ShowPage;
  disabled: boolean;
  onRename: (title: string | null) => Promise<void>;
}> = memo(function InlineTitleRename({ page, disabled, onRename }) {
  const { t } = useTranslation();
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(page.title ?? '');
  const [saving, setSaving] = useState(false);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const editingRef = useRef(false);

  useEffect(() => {
    if (!editing) return;
    inputRef.current?.focus();
    inputRef.current?.select();
  }, [editing]);

  const start = () => {
    if (disabled || saving) return;
    setDraft(page.title ?? '');
    editingRef.current = true;
    setEditing(true);
  };

  const cancel = () => {
    editingRef.current = false;
    setDraft(page.title ?? '');
    setEditing(false);
  };

  const commit = () => {
    if (!editingRef.current) return;
    editingRef.current = false;
    setEditing(false);
    const next = draft.trim() || null;
    if (next === page.title) return;
    setSaving(true);
    void onRename(next)
      .catch(() => undefined)
      .finally(() => setSaving(false));
  };

  return (
    <div className="flex flex-col gap-2">
      <span className={LABEL}>{t('showPages.nameLabel')}</span>
      {editing ? (
        <Input
          ref={inputRef}
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          onBlur={commit}
          onKeyDown={(event) => {
            if (event.key === 'Enter') {
              event.preventDefault();
              commit();
            } else if (event.key === 'Escape') {
              event.preventDefault();
              event.stopPropagation();
              cancel();
            }
          }}
          placeholder={t('chat.titlePlaceholder')}
          aria-label={t('showPages.nameLabel')}
          className="h-9 w-[240px] max-w-full px-3 text-[13px]"
        />
      ) : (
        <div className="flex w-[240px] max-w-full items-center gap-2 rounded-lg border border-edge bg-foreground/[0.03] px-3 py-2 shadow-elevation-0">
          <span className="min-w-0 flex-1 truncate text-[13px] text-foreground">
            {page.title?.trim() || t('chat.untitled')}
          </span>
          <button
            type="button"
            onClick={start}
            disabled={disabled || saving}
            title={t('showPages.rename')}
            aria-label={t('showPages.rename')}
            className="grid size-6 shrink-0 place-items-center rounded-md text-muted transition-colors hover:bg-wash hover:text-foreground disabled:opacity-50"
          >
            {saving ? <Loader2 className="size-3.5 animate-spin" /> : <Pencil className="size-3.5" />}
          </button>
        </div>
      )}
    </div>
  );
});

// Image types the picker accepts, aligned with the server's upload whitelist (§7.1j).
// The server derives the on-disk name from the type/extension; the client only sends
// the bytes + filename, so no path is ever composed here.
const ICON_UPLOAD_ACCEPT = 'image/svg+xml,image/png,image/x-icon,image/vnd.microsoft.icon,image/jpeg,image/webp,.svg,.png,.ico,.jpg,.jpeg,.webp';

// The app-icon preview + upload/replace control, sitting beside the name field in the
// expanded panel (§7.1j). The preview reuses the shared avatar tile (icon-or-letter,
// content-versioned), so on a successful upload the returned icon_version flows through
// the inventory and the preview refetches with no extra wiring.
const IconEditor: React.FC<{
  page: ShowPage;
  disabled: boolean;
  onUploadIcon: (file: File) => Promise<void>;
}> = memo(function IconEditor({ page, disabled, onUploadIcon }) {
  const { t } = useTranslation();
  const [uploading, setUploading] = useState(false);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const hasIcon = Boolean(page.icon_version);

  const pick = () => {
    if (disabled || uploading) return;
    inputRef.current?.click();
  };
  const onChange = (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = ''; // let the same file be re-picked after a failed attempt
    if (!file) return;
    setUploading(true);
    void onUploadIcon(file)
      .catch(() => undefined)
      .finally(() => setUploading(false));
  };

  return (
    <div className="flex flex-col gap-2">
      <span className={LABEL}>{t('showPages.iconLabel')}</span>
      <div className="flex items-center gap-2">
        <ShowPageAvatarTile sessionId={page.session_id} title={page.title || ''} iconVersion={page.icon_version} />
        <Button type="button" variant="secondary" size="sm" onClick={pick} disabled={disabled || uploading}>
          {uploading ? <Loader2 className="size-3.5 animate-spin" /> : <ImageUp className="size-3.5" />}
          {hasIcon ? t('showPages.icon.replace') : t('showPages.icon.upload')}
        </Button>
        <input
          ref={inputRef}
          type="file"
          accept={ICON_UPLOAD_ACCEPT}
          className="hidden"
          onChange={onChange}
          aria-hidden
          tabIndex={-1}
        />
      </div>
      <span className="max-w-[240px] text-[11px] text-muted">{t('showPages.icon.hint')}</span>
    </div>
  );
});

// The full Show Pages inventory view (the "AI" tab): search + visibility filter +
// rows that OPEN the page as an app window on click, each with a state-aware
// install toggle (添加到 App ↔ 移出) and an explicit chevron for the share-link
// management panel. Shared by the App Library window and the mobile full-screen
// route; the caller owns the pages state via useShowPages so both projections stay
// consistent, and passes `onOpenApp` so opening reuses the showpage window.
export function ShowPagesView({
  pages,
  loading,
  loaded,
  error = false,
  busyId,
  setOffline,
  rename,
  uploadIcon,
  reload,
  onOpenApp,
}: Omit<ShowPagesController, 'error'> & {
  error?: boolean;
  onOpenApp?: (sessionId: string, title?: string, launch?: LaunchModifiers) => void;
}) {
  const { t } = useTranslation();
  const { isPinned, pin, unpin, canEdit: dockCanEdit } = useDock();
  const { capabilities } = useInstanceAuthorization();
  const canPinToDock = dockCanEdit !== false;
  const canConnectCloud = capabilities.is_instance_owner;
  const { windows, setParams, setTitle } = useWindowManager();
  const [search, setSearch] = useState('');
  const deferredSearch = useDeferredValue(search);
  const [filter, setFilter] = useState<ShowPageFilter>('all');
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const scrollContainerRef = useRef<HTMLDivElement | null>(null);
  const copyTimerRef = useRef<number | undefined>(undefined);

  useEffect(() => () => window.clearTimeout(copyTimerRef.current), []);

  // Only tick relative timestamps while a details panel is expanded and the tab is visible.
  useEffect(() => {
    if (!expandedId) return;
    let skipInitial = true;
    const stop = startVisibleTicker(() => {
      if (skipInitial) return;
      setNow(Date.now());
    }, 60_000);
    skipInitial = false;
    return stop;
  }, [expandedId]);

  const callbacksRef = useLatestRef({ onOpenApp, rename, uploadIcon, setOffline, reload });

  const handleOpen = useCallback(
    (sessionId: string, title?: string, launch?: LaunchModifiers) => {
      callbacksRef.current.onOpenApp?.(sessionId, title, launch);
    },
    [callbacksRef],
  );

  const handleRename = useCallback(
    (page: ShowPage, title: string | null) => callbacksRef.current.rename(page, title),
    [callbacksRef],
  );

  const handleUploadIcon = useCallback(
    (page: ShowPage, file: File) => callbacksRef.current.uploadIcon(page, file),
    [callbacksRef],
  );

  const handleSetOffline = useCallback(
    (page: ShowPage, offline: boolean) => callbacksRef.current.setOffline(page, offline),
    [callbacksRef],
  );

  const handleReload = useCallback(() => callbacksRef.current.reload(), [callbacksRef]);

  const handleToggleExpand = useCallback((sessionId: string) => {
    setNow(Date.now());
    setExpandedId((id) => (id === sessionId ? null : sessionId));
  }, []);

  const handleToggleInstall = useCallback(
    (sessionId: string, next: boolean) => {
      if (next) pin(sessionId);
      else unpin(sessionId);
    },
    [pin, unpin],
  );

  const copy = useCallback(async (page: ShowPage) => {
    const href = copyHref(page);
    if (!href) return;
    await copyTextToClipboard(href);
    setCopiedId(page.session_id);
    window.clearTimeout(copyTimerRef.current);
    copyTimerRef.current = window.setTimeout(
      () => setCopiedId((id) => (id === page.session_id ? null : id)),
      1600,
    );
  }, []);

  const visible = useMemo(() => filterShowPages(pages, filter, deferredSearch), [pages, filter, deferredSearch]);
  const expandedIndex = useMemo(
    () => (expandedId ? visible.findIndex((page) => page.session_id === expandedId) : -1),
    [expandedId, visible],
  );
  const { visibleCount, hasMore, loadMore, sentinelRef } = useIncrementalList(
    visible.length,
    `${filter}\0${deferredSearch}`,
    {
      rootRef: scrollContainerRef,
      minVisibleCount: expandedIndex >= 0 ? expandedIndex + 1 : 0,
    },
  );
  const renderedPages = useMemo(() => visible.slice(0, visibleCount), [visible, visibleCount]);

  const pagesById = useMemo(() => {
    const map = new Map<string, ShowPage>();
    for (const page of pages) map.set(page.session_id, page);
    return map;
  }, [pages]);

  // The inventory is the title source for this view. Project it into matching
  // windows so optimistic edits, rollbacks, and newer session.activity events
  // all take the same ordered path instead of racing independent callbacks.
  useEffect(() => {
    for (const win of windows) {
      if (win.appId !== 'showpage') continue;
      const sessionId = typeof win.params?.sessionId === 'string' ? win.params.sessionId : null;
      if (!sessionId) continue;
      const page = pagesById.get(sessionId);
      if (!page) continue;
      const title = page.title?.trim() || t('chat.untitled');
      if (win.title !== title) setTitle(win.id, title);
      if (win.params?.title !== title) setParams(win.id, { title });
    }
  }, [pagesById, setParams, setTitle, t, windows]);

  const filterOptions = useMemo(
    () => [
      { id: 'all' as const, label: t('showPages.filter.all') },
      { id: 'public' as const, label: t('showPages.filter.public') },
      { id: 'limited' as const, label: t('showPages.filter.limited') },
      { id: 'private' as const, label: t('showPages.filter.private') },
      { id: 'offline' as const, label: t('showPages.filter.offline') },
    ],
    [t],
  );

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-4 py-3 sm:px-5">
        <div className="flex w-full items-center gap-2 sm:w-auto">
          <SearchBox
            value={search}
            onValueChange={setSearch}
            placeholder={t('library.searchPages')}
            className="min-w-0 flex-1 shrink sm:w-[240px] sm:flex-none"
          />
          <Button
            type="button"
            variant="secondary"
            size="sm"
            onClick={handleReload}
            title={t('common.refresh')}
            className="shrink-0 px-2.5"
          >
            <RefreshCw size={14} />
          </Button>
        </div>
        <SegmentedRadio<ShowPageFilter>
          value={filter}
          onChange={setFilter}
          ariaLabel={t('showPages.filterAria')}
          options={filterOptions}
        />
      </div>

      <div ref={scrollContainerRef} className="min-h-0 flex-1 overflow-y-auto">
        {loaded && error ? (
          <div
            role="alert"
            className="mx-4 mt-4 flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink"
          >
            <span>{t('waits.loadError')}</span>
            <Button type="button" variant="outline" size="xs" onClick={handleReload} disabled={loading}>
              {t('common.retry')}
            </Button>
          </div>
        ) : null}
        {!loaded && error && !loading ? (
          <div
            role="alert"
            className="m-4 flex flex-col items-center gap-3 rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-[13px] text-muted"
          >
            <span>{t('waits.loadErrorInitial')}</span>
            <Button type="button" variant="outline" size="xs" onClick={handleReload}>
              {t('common.retry')}
            </Button>
          </div>
        ) : !loaded ? (
          <div className="m-4 flex items-center justify-center gap-2 rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-[13px] text-muted">
            <Loader2 className="size-4 animate-spin" />
            <span>{t('common.loading')}</span>
          </div>
        ) : visible.length === 0 ? (
          <div className="m-4 rounded-xl border border-dashed border-border bg-surface-3/60 p-8 text-center text-[13px] text-muted">
            {pages.length === 0 ? t('showPages.empty') : t('showPages.emptyFiltered')}
          </div>
        ) : (
          <>
            {renderedPages.map((page) => {
              const isExpanded = expandedId === page.session_id;
              return (
                <ShowPageRow
                  key={page.session_id}
                  page={page}
                  now={isExpanded ? now : 0}
                  expanded={isExpanded}
                  busy={busyId === page.session_id}
                  copied={copiedId === page.session_id}
                  installed={isPinned(page.session_id)}
                  canPinToDock={canPinToDock}
                  canConnectCloud={canConnectCloud}
                  onOpen={handleOpen}
                  onToggleExpand={handleToggleExpand}
                  onToggleInstall={handleToggleInstall}
                  onRename={handleRename}
                  onUploadIcon={handleUploadIcon}
                  onSetOffline={handleSetOffline}
                  onCopy={copy}
                  onReload={handleReload}
                />
              );
            })}
            {hasMore ? (
              <div ref={sentinelRef} className="flex justify-center py-3">
                <Button type="button" variant="outline" size="xs" onClick={loadMore}>
                  {t('workbench.inbox.loadMore')}
                </Button>
              </div>
            ) : null}
          </>
        )}
      </div>
    </div>
  );
}
