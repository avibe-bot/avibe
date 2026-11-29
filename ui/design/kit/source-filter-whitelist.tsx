// Design proposal kit for Settings › Experimental › Information cocoon session whitelist
// (docs/plans/vibey-source-filter-session-whitelist.md).
//
// Uses only shipped Settings/UI primitives and product tokens (`src/index.css`), plus existing
// `settings.experimental.sourceFilter.*` i18n keys for unchanged shipped copy and `useDraft()`
// for proposed whitelist copy. Deleted once the shipped components replace it.
import React from 'react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  ArrowLeft,
  BookOpen,
  Bot,
  Check,
  ChevronRight,
  Copy,
  Filter,
  ListChecks,
  MessageSquare,
  Search,
  Sparkles,
  TriangleAlert,
  X,
} from 'lucide-react';
import clsx from 'clsx';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { SegmentedRadio } from '@/components/ui/segmented';
import { Switch } from '@/components/ui/switch';
import {
  SOURCE_FILTER_HOOKS,
  sourceFilterGuideUrl,
  type SourceFilterHook,
  type SourceFilterStatus,
} from '@/components/settings/experimental/sourceFilterApi';
import { formatDayTime } from '@/components/settings/models/format';
import { SearchField, SettingsPanel, ToggleSwitch } from '@/components/settings/SettingsPrimitives';
import { SettingsPageShell } from '@/components/settings/SettingsPageShell';

import { useDraft } from './draft';

export type CocoonScope = 'selected' | 'all';

export type CocoonSessionKind = 'project' | 'bot' | 'im' | 'background';

export type CocoonSessionItem = {
  id: string;
  titleZh: string | null;
  titleEn: string | null;
  contextZh: string;
  contextEn: string;
  activeAtZh: string;
  activeAtEn: string;
  kind: CocoonSessionKind;
  /** Only Vibey sessions run information cocoon hooks. */
  backend: 'vibey' | 'claude' | 'antigravity' | 'codex' | 'opencode';
  backendLabel: string;
  archived?: boolean;
};

export type LocalizedText = string | { zh: string; en: string };

export type SourceFilterWhitelistState = {
  status: SourceFilterStatus;
  scope: CocoonScope;
  /** Bound strictly to immutable `session_id` values, never mutable titles. */
  selectedIds: string[];
  sessions: CocoonSessionItem[];
  pickerOpen?: boolean;
  pickerQuery?: LocalizedText;
  includeBackground?: boolean;
};

const noop = () => undefined;

function useSessionLabel(item: CocoonSessionItem) {
  const d = useDraft();
  const title = item.titleZh || item.titleEn
    ? d(item.titleZh ?? item.titleEn ?? '', item.titleEn ?? item.titleZh ?? '')
    : d('未命名会话', 'Untitled session');
  const context = d(item.contextZh, item.contextEn);
  const activeAt = d(item.activeAtZh, item.activeAtEn);
  return { title, context, activeAt };
}

const SessionKindBadge: React.FC<{ item: CocoonSessionItem }> = ({ item }) => {
  const d = useDraft();
  if (item.archived) {
    return <Badge variant="secondary" className="px-1.5 py-0 text-[10px]">{d('已归档', 'Archived')}</Badge>;
  }
  if (item.kind === 'bot') {
    return (
      <Badge variant="info" className="px-1.5 py-0 text-[10px]">
        <Bot className="size-2.5" aria-hidden />
        {d('伙伴', 'Bot')}
      </Badge>
    );
  }
  if (item.kind === 'background') {
    return <Badge variant="secondary" className="px-1.5 py-0 text-[10px]">{d('后台', 'Background')}</Badge>;
  }
  return null;
};

const ExperimentalScopeBadge: React.FC<{
  enabled: boolean;
  scope: CocoonScope;
  selectedCount: number;
}> = ({ enabled, scope, selectedCount }) => {
  const { t } = useTranslation();
  const d = useDraft();
  if (!enabled) {
    return <Badge variant="secondary" className="shrink-0">{t('settings.general.appLock.off')}</Badge>;
  }
  if (scope === 'all') {
    return (
      <Badge variant="success" className="shrink-0">
        {d('已开启 · 所有会话', 'On · All sessions')}
      </Badge>
    );
  }
  if (selectedCount === 0) {
    return (
      <Badge variant="warning" className="shrink-0">
        {d('已开启 · 未选会话', 'On · No sessions')}
      </Badge>
    );
  }
  return (
    <Badge variant="success" className="shrink-0">
      {d(`已开启 · ${selectedCount} 个会话`, `On · ${selectedCount} ${selectedCount === 1 ? 'session' : 'sessions'}`)}
    </Badge>
  );
};

/** Proposed update to Settings › Experimental list row: scope-aware status badge. */
export const ProposedSettingsExperimentalListPage: React.FC<{
  enabled: boolean;
  scope: CocoonScope;
  selectedCount: number;
}> = ({ enabled, scope, selectedCount }) => {
  const { t } = useTranslation();
  return (
    <SettingsPageShell
      activeTab="experimental"
      title={t('settings.sections.experimental')}
      subtitle={t('settings.experimental.subtitle')}
    >
      <div className="overflow-hidden rounded-lg border border-border bg-surface shadow-elevation-0">
        <Link
          to="/settings/experimental/source-filter"
          data-experiment="source-filter"
          className="flex min-h-16 items-center gap-3 px-4 py-3.5 hover:bg-surface-wash md:px-5"
        >
          <span className="grid size-9 shrink-0 place-items-center rounded-lg border border-edge bg-field">
            <Filter className="size-4 text-mint-ink" />
          </span>
          <span className="flex min-w-0 flex-1 flex-col gap-1">
            <span className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-[14px] font-semibold text-foreground">{t('settings.experimental.sourceFilter.title')}</span>
              <ExperimentalScopeBadge enabled={enabled} scope={scope} selectedCount={selectedCount} />
            </span>
            <span className="text-[12px] leading-relaxed text-muted">{t('settings.experimental.sourceFilter.summary')}</span>
          </span>
          <ChevronRight className="size-4 shrink-0 text-muted" />
        </Link>
      </div>
    </SettingsPageShell>
  );
};

const SelectedSessionSummaryRow: React.FC<{ item: CocoonSessionItem }> = ({ item }) => {
  const d = useDraft();
  const { title, context, activeAt } = useSessionLabel(item);
  const nonVibey = item.backend !== 'vibey';
  return (
    <div
      data-whitelisted-session={item.id}
      className="flex items-center justify-between gap-3 border-t border-border px-4 py-3 md:px-5"
    >
      <div className="flex min-w-0 flex-1 items-start gap-2.5">
        <span className="mt-0.5 grid size-7 shrink-0 place-items-center rounded-md border border-edge bg-field text-muted">
          {item.kind === 'bot' ? <Bot className="size-3.5 text-cyan-ink" /> : <MessageSquare className="size-3.5" />}
        </span>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className={clsx('min-w-0 truncate text-[13px] font-medium', item.archived || nonVibey ? 'text-muted' : 'text-foreground')}>
              {title}
            </span>
            <SessionKindBadge item={item} />
            {nonVibey && (
              <Badge variant="warning" className="px-1.5 py-0 text-[10px]">
                {d(`${item.backendLabel} · 不生效`, `${item.backendLabel} · inactive`)}
              </Badge>
            )}
          </div>
          <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[11.5px] leading-snug text-muted">
            <span>{context}</span>
            <span aria-hidden>·</span>
            <span>{activeAt}</span>
            <span aria-hidden>·</span>
            <span className="font-mono text-[11px]">{item.id}</span>
          </div>
        </div>
      </div>
      <Button
        type="button"
        variant="ghost"
        size="icon"
        aria-label={d(`从白名单移除 ${title}`, `Remove ${title} from whitelist`)}
        className="size-8 shrink-0 text-muted hover:text-foreground"
        onClick={noop}
      >
        <X className="size-3.5" />
      </Button>
    </div>
  );
};

const PickerSessionRow: React.FC<{
  item: CocoonSessionItem;
  checked: boolean;
}> = ({ item, checked }) => {
  const d = useDraft();
  const { title, context, activeAt } = useSessionLabel(item);
  const unsupported = item.backend !== 'vibey';
  return (
    <button
      type="button"
      role="checkbox"
      aria-checked={checked}
      disabled={unsupported}
      onClick={noop}
      data-picker-session={item.id}
      className={clsx(
        'flex min-h-[52px] w-full items-start gap-3 rounded-lg border px-3 py-2.5 text-left transition-colors',
        unsupported
          ? 'cursor-not-allowed border-transparent bg-surface-wash/40 opacity-65'
          : checked
            ? 'border-mint/35 bg-mint-soft/70'
            : 'border-transparent hover:bg-surface-wash',
      )}
    >
      <Checkbox presentational checked={checked} disabled={unsupported} className="mt-0.5" />
      <div className="flex min-w-0 flex-1 flex-col gap-0.5">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className={clsx('min-w-0 truncate text-[13px] font-medium', unsupported ? 'text-muted' : 'text-foreground')}>
            {title}
          </span>
          <SessionKindBadge item={item} />
          {unsupported && (
            <Badge variant="secondary" className="px-1.5 py-0 text-[10px]">
              {d(`${item.backendLabel} · 仅支持 Vibey`, `${item.backendLabel} · Vibey only`)}
            </Badge>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[11.5px] leading-snug text-muted">
          <span>{context}</span>
          <span aria-hidden>·</span>
          <span>{activeAt}</span>
          <span aria-hidden>·</span>
          <span className="font-mono text-[11px]">{item.id}</span>
        </div>
      </div>
    </button>
  );
};

const SessionWhitelistPickerDialog: React.FC<{
  open: boolean;
  query: string;
  includeBackground: boolean;
  selectedIds: string[];
  sessions: CocoonSessionItem[];
}> = ({ open, query, includeBackground, selectedIds, sessions }) => {
  const d = useDraft();
  const { i18n } = useTranslation();
  const selectedSet = new Set(selectedIds);
  const needle = query.trim().toLowerCase();
  const searching = needle.length > 0;

  const matches = (item: CocoonSessionItem) => {
    if (!searching) return true;
    const title = (i18n.language.startsWith('en') ? item.titleEn : item.titleZh) ?? '';
    const altTitle = (i18n.language.startsWith('en') ? item.titleZh : item.titleEn) ?? '';
    return (
      title.toLowerCase().includes(needle)
      || altTitle.toLowerCase().includes(needle)
      || item.id.toLowerCase().includes(needle)
    );
  };

  const visible = sessions.filter((item) => {
    if (item.archived && !selectedSet.has(item.id)) return false;
    if (item.kind === 'background' && !includeBackground && !selectedSet.has(item.id)) {
      // Exact/prefix ID search can still locate a background Vibey session directly.
      if (!(searching && item.id.toLowerCase().includes(needle))) return false;
    }
    return matches(item);
  });

  const supported = visible.filter((item) => item.backend === 'vibey');
  const unsupported = searching ? visible.filter((item) => item.backend !== 'vibey') : [];

  const pinnedSelected = !searching ? supported.filter((item) => selectedSet.has(item.id)) : [];
  const remainingSupported = !searching
    ? supported.filter((item) => !selectedSet.has(item.id))
    : supported;

  const noResults = searching && supported.length === 0 && unsupported.length === 0;

  return (
    <Dialog open={open} onOpenChange={noop}>
      <DialogContent
        keepOnOutsideClick
        mobileSheetHeight="tall"
        closeLabel={d('关闭', 'Close')}
        className="flex h-[min(640px,calc(100dvh-32px))] w-[min(580px,calc(100vw-32px))] max-w-[580px] flex-col gap-0 overflow-hidden rounded-xl p-0 max-md:h-[90dvh] max-md:w-full max-md:max-w-none max-md:rounded-t-2xl max-md:p-0 max-md:pt-2"
      >
        <DialogHeader className="shrink-0 space-y-1 border-b border-border px-5 pb-3.5 pt-4 text-left max-md:px-4 max-md:pt-2.5">
          <DialogTitle className="pr-8 text-[15px] font-semibold text-foreground">
            {d('选择启用信息茧房的会话', 'Choose sessions for information cocoon')}
          </DialogTitle>
          <DialogDescription className="text-[12px] leading-relaxed text-muted">
            {d(
              '按会话标题或会话 ID 搜索并勾选。仅 Vibey 会话生效；更改将在对应会话的下一轮生效。',
              'Search by session title or session ID and check target sessions. Vibey sessions only; changes take effect on the next turn.',
            )}
          </DialogDescription>
        </DialogHeader>

        {/* Sticky search field */}
        <div className="shrink-0 border-b border-border bg-surface px-4 py-3 md:px-5">
          <div className="relative">
            <SearchField
              readOnly
              value={query}
              placeholder={d('搜索会话标题或粘贴会话 ID…', 'Search session title or paste session ID…')}
              aria-label={d('搜索会话', 'Search sessions')}
              className={clsx(searching && 'pr-9')}
            />
            {searching && (
              <button
                type="button"
                aria-label={d('清空搜索', 'Clear search')}
                onClick={noop}
                className="absolute right-2.5 top-1/2 -translate-y-1/2 rounded p-1 text-muted hover:text-foreground"
              >
                <X className="size-3.5" />
              </button>
            )}
          </div>
        </div>

        {/* Scrollable results list */}
        <div className="min-h-0 flex-1 overflow-y-auto px-3 py-3 md:px-4">
          {noResults ? (
            <div className="flex flex-col items-center justify-center gap-2.5 px-4 py-12 text-center">
              <span className="grid size-10 place-items-center rounded-xl border border-edge bg-field text-muted">
                <Search className="size-4" />
              </span>
              <p className="text-[13.5px] font-medium text-foreground">
                {d(`没有找到匹配「${query}」的会话`, `No sessions match “${query}”`)}
              </p>
              <p className="max-w-sm text-[12px] leading-relaxed text-muted">
                {d(
                  '可尝试其他关键词、粘贴会话 ID，或开启下方「包含后台会话」。已勾选的会话不会受影响。',
                  'Try another keyword, paste a session ID, or turn on “Include background sessions” below. Already selected sessions stay checked.',
                )}
              </p>
              <Button type="button" variant="outline" size="sm" className="mt-1" onClick={noop}>
                {d('清空搜索', 'Clear search')}
              </Button>
            </div>
          ) : (
            <div className="flex flex-col gap-4">
              {pinnedSelected.length > 0 && (
                <section aria-label={d('已选会话', 'Selected sessions')} className="flex flex-col gap-1">
                  <div className="flex items-center justify-between px-2 py-1">
                    <span className="text-[11px] font-semibold tracking-wide text-muted">
                      {d(`已选（${pinnedSelected.length}）`, `Selected (${pinnedSelected.length})`)}
                    </span>
                    <button
                      type="button"
                      onClick={noop}
                      className="text-[11px] font-medium text-muted hover:text-foreground"
                    >
                      {d('全部取消', 'Clear all')}
                    </button>
                  </div>
                  <div className="flex flex-col gap-1">
                    {pinnedSelected.map((item) => (
                      <PickerSessionRow key={item.id} item={item} checked />
                    ))}
                  </div>
                </section>
              )}

              {remainingSupported.length > 0 && (
                <section aria-label={searching ? d('匹配的 Vibey 会话', 'Matching Vibey sessions') : d('最近活跃的 Vibey 会话', 'Recent Vibey sessions')} className="flex flex-col gap-1">
                  <div className="flex items-center justify-between px-2 py-1">
                    <span className="text-[11px] font-semibold tracking-wide text-muted">
                      {searching
                        ? d(`匹配的 Vibey 会话（${remainingSupported.length}）`, `Matching Vibey sessions (${remainingSupported.length})`)
                        : d('最近活跃的 Vibey 会话', 'Recent Vibey sessions')}
                    </span>
                  </div>
                  <div className="flex flex-col gap-1">
                    {remainingSupported.map((item) => (
                      <PickerSessionRow key={item.id} item={item} checked={selectedSet.has(item.id)} />
                    ))}
                  </div>
                </section>
              )}

              {unsupported.length > 0 && (
                <section aria-label={d('暂不支持（非 Vibey）', 'Not supported (non-Vibey)')} className="flex flex-col gap-1 border-t border-border pt-3">
                  <div className="flex items-center justify-between px-2 py-1">
                    <span className="text-[11px] font-semibold tracking-wide text-muted">
                      {d(`暂不支持 · 非 Vibey 后端（${unsupported.length}）`, `Not supported · non-Vibey (${unsupported.length})`)}
                    </span>
                  </div>
                  <div className="flex flex-col gap-1">
                    {unsupported.map((item) => (
                      <PickerSessionRow key={item.id} item={item} checked={false} />
                    ))}
                  </div>
                </section>
              )}
            </div>
          )}
        </div>

        {/* Footer: background opt-in + live selection summary + Cancel / Save */}
        <DialogFooter className="shrink-0 flex-col gap-3 border-t border-border bg-surface px-4 py-3 sm:flex-row sm:items-center sm:justify-between md:px-5 max-md:pb-[calc(1rem+env(safe-area-inset-bottom))]">
          <label className="flex cursor-pointer items-center gap-2 text-[12px] text-muted">
            <Switch
              checked={includeBackground}
              onCheckedChange={noop}
              label={d('包含后台会话', 'Include background sessions')}
              size="sm"
            />
            <span>{d('包含后台会话', 'Include background sessions')}</span>
          </label>
          <div className="flex w-full items-center justify-between gap-2 sm:w-auto sm:justify-end">
            <span className="text-[12px] text-muted sm:mr-1">
              {selectedIds.length === 0
                ? d('未选会话', '0 selected')
                : d(`已选 ${selectedIds.length} 个`, `${selectedIds.length} selected`)}
            </span>
            <div className="flex items-center gap-2">
              <Button type="button" variant="outline" size="sm" onClick={noop}>
                {d('取消', 'Cancel')}
              </Button>
              <Button type="button" variant="brand" size="sm" onClick={noop}>
                {d('保存', 'Save')}
              </Button>
            </div>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
};

const HookRow: React.FC<{ file: string; hook: SourceFilterHook }> = ({ file, hook }) => {
  const { t, i18n } = useTranslation();
  const failed = hook.found && hook.last_failure !== null;
  return (
    <div
      data-hook={file}
      className={clsx('flex flex-col gap-1 border-b border-border px-4 py-3 last:border-b-0 md:px-5', failed && 'bg-destructive/[0.04]')}
    >
      <div className="flex items-center justify-between gap-3">
        <Button
          type="button"
          variant="link"
          className="h-auto min-w-0 justify-start p-0 font-mono text-[13px] font-medium"
          onClick={noop}
        >
          <span className="truncate">{file}</span>
        </Button>
        {failed ? (
          <Badge variant="destructive"><TriangleAlert className="size-3" />{t('settings.experimental.sourceFilter.lastFailed')}</Badge>
        ) : hook.found ? (
          <Badge variant="success"><Check className="size-3" />{t('common.found')}</Badge>
        ) : (
          <Badge variant="secondary">{t('common.notFound')}</Badge>
        )}
      </div>
      {failed && hook.last_failure && (
        <span className="text-[11.5px] leading-relaxed text-muted" title={hook.last_failure.reason}>
          {t('settings.experimental.sourceFilter.failure', { time: formatDayTime(hook.last_failure.at, i18n.language) })}
        </span>
      )}
    </div>
  );
};

/** Proposed Settings › Experimental › Information cocoon detail page with session whitelist. */
export const ProposedSettingsSourceFilterPage: React.FC<{ state: SourceFilterWhitelistState }> = ({ state }) => {
  const { t, i18n } = useTranslation();
  const d = useDraft();
  const { status, scope, selectedIds, sessions, pickerOpen = false, pickerQuery = '', includeBackground = false } = state;
  const resolvedQuery = typeof pickerQuery === 'string' ? pickerQuery : d(pickerQuery.zh, pickerQuery.en);
  const selectedSessions = selectedIds
    .map((id) => sessions.find((item) => item.id === id))
    .filter((item): item is CocoonSessionItem => item !== undefined);

  return (
    <div className="flex flex-col gap-4">
      <Link
        to="/settings/experimental"
        className="inline-flex w-fit items-center gap-1.5 text-[12px] font-medium text-muted hover:text-foreground"
      >
        <ArrowLeft className="size-3.5" />
        {t('settings.sections.experimental')}
      </Link>
      <SettingsPageShell
        activeTab="experimental"
        title={t('settings.experimental.sourceFilter.title')}
        subtitle={t('settings.experimental.sourceFilter.summary')}
      >
        {/* Master switch card — retains existing usage note & guide link even when off. */}
        <SettingsPanel
          variant="preference"
          title={t('settings.experimental.sourceFilter.use')}
          description={(
            <>
              <span className="mb-2 block">{t('settings.experimental.sourceFilter.usageNote')}</span>
              <a
                href={sourceFilterGuideUrl(i18n.language)}
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-1 font-medium text-cyan-ink hover:underline"
              >
                <BookOpen className="size-3.5" />
                {t('settings.experimental.sourceFilter.guide')}
              </a>
            </>
          )}
          actions={(
            <ToggleSwitch
              enabled={status.enabled}
              onClick={noop}
              label={t('settings.experimental.sourceFilter.title')}
            />
          )}
        >
          {!status.enabled && scope === 'selected' && selectedSessions.length > 0 && (
            <div className="flex items-center gap-2 rounded-lg border border-border bg-field px-3.5 py-2.5 text-[12px] text-muted">
              <ListChecks className="size-3.5 shrink-0 text-mint-ink" />
              <span>
                {d(
                  `已记住 ${selectedSessions.length} 个白名单会话，重新开启后沿用；关闭期间不影响任何会话。`,
                  `${selectedSessions.length} whitelisted ${selectedSessions.length === 1 ? 'session is' : 'sessions are'} remembered for when you turn this back on. No sessions are affected while off.`,
                )}
              </span>
            </div>
          )}
        </SettingsPanel>

        {/* Scope & session whitelist panel — shown while master switch is on. */}
        {status.enabled && (
          <SettingsPanel
            title={d('适用范围', 'Scope')}
            description={d(
              '决定哪些 Vibey 会话经过下方脚本；修改从对应会话的下一轮开始生效。',
              'Choose which Vibey sessions run the scripts below. Changes apply on each session’s next turn.',
            )}
          >
            {/* Scope mode selector */}
            <div className="flex flex-col gap-3 px-4 py-3.5 sm:flex-row sm:items-center sm:justify-between md:px-5">
              <SegmentedRadio<CocoonScope>
                value={scope}
                onChange={noop}
                ariaLabel={d('信息茧房适用范围', 'Information cocoon scope')}
                options={[
                  { id: 'selected', label: d('指定会话', 'Selected sessions') },
                  { id: 'all', label: d('所有会话', 'All sessions') },
                ]}
              />
              {scope === 'selected' && (
                <div className="flex items-center justify-between gap-3 sm:justify-end">
                  <span className="text-[12px] text-muted">
                    {selectedSessions.length === 0
                      ? d('已选 0 个会话', '0 sessions selected')
                      : d(`已选 ${selectedSessions.length} 个会话`, `${selectedSessions.length} ${selectedSessions.length === 1 ? 'session' : 'sessions'} selected`)}
                  </span>
                  <Button type="button" variant="outline" size="sm" onClick={noop}>
                    <ListChecks className="size-3.5" />
                    {d('选择会话', 'Choose sessions')}
                  </Button>
                </div>
              )}
            </div>

            {/* Selected sessions summary or zero-selection state */}
            {scope === 'selected' ? (
              selectedSessions.length > 0 ? (
                <>
                  <div>
                    {selectedSessions.map((item) => (
                      <SelectedSessionSummaryRow key={item.id} item={item} />
                    ))}
                  </div>
                  <div className="border-t border-border bg-surface-wash/60 px-4 py-2.5 text-[11.5px] leading-relaxed text-muted md:px-5">
                    {d(
                      '仅上述 Vibey 会话从下一轮起启用信息茧房，其余会话维持正常行为；新建或派生的会话不会自动加入。',
                      'Only these Vibey sessions use the information cocoon starting on their next turn. Other sessions stay normal; new or forked sessions are not added automatically.',
                    )}
                  </div>
                </>
              ) : (
                <div className="flex flex-col items-start gap-3 border-t border-border bg-surface-wash/40 px-4 py-5 sm:flex-row sm:items-center sm:justify-between md:px-5">
                  <div className="flex flex-col gap-1">
                    <span className="text-[13px] font-medium text-foreground">
                      {d('尚未选择任何会话', 'No sessions selected yet')}
                    </span>
                    <span className="text-[12px] leading-relaxed text-muted">
                      {d(
                        '空白名单不会影响任何会话。从列表搜索并勾选需要启用信息茧房的 Vibey 会话。',
                        'An empty whitelist affects no sessions. Search and check the Vibey sessions you want to include.',
                      )}
                    </span>
                  </div>
                  <Button type="button" variant="brand" size="sm" className="shrink-0" onClick={noop}>
                    <Search className="size-3.5" />
                    {d('选择会话', 'Choose sessions')}
                  </Button>
                </div>
              )
            ) : (
              <div className="flex items-start gap-2.5 border-t border-border bg-gold/[0.06] px-4 py-3.5 text-[12px] leading-relaxed text-muted md:px-5">
                <Sparkles className="mt-0.5 size-3.5 shrink-0 text-gold-ink" />
                <span>
                  {d(
                    '当前所有 Vibey 会话（含新建会话）从下一轮起都会经过下方脚本，日常会话可能变慢。若只想针对特定任务启用，可切换为「指定会话」。',
                    'All Vibey sessions (including new ones) will run the scripts below starting on their next turn, which may slow everyday chats. Switch to “Selected sessions” to limit the scope.',
                  )}
                </span>
              </div>
            )}
          </SettingsPanel>
        )}

        {/* Unchanged Scripts panel — folder path copy + six clickable Editor script entries. */}
        {status.enabled && (
          <SettingsPanel
            title={t('settings.experimental.sourceFilter.scripts')}
            description={t('settings.experimental.sourceFilter.scriptsHint')}
          >
            <div className="flex items-center justify-between gap-2 border-b border-border px-4 py-2.5 md:px-5">
              <span className="min-w-0 break-all font-mono text-[12px] text-foreground">{status.dir}</span>
              <Button
                variant="ghost"
                size="icon"
                aria-label={t('settings.experimental.sourceFilter.copyFolder')}
                className="size-8 shrink-0 text-muted"
                onClick={noop}
              >
                <Copy className="size-3.5" />
              </Button>
            </div>
            {SOURCE_FILTER_HOOKS.map((name) => (
              <HookRow key={name} file={`${name}.py`} hook={status.hooks[name]} />
            ))}
          </SettingsPanel>
        )}
      </SettingsPageShell>

      <SessionWhitelistPickerDialog
        open={pickerOpen}
        query={resolvedQuery}
        includeBackground={includeBackground}
        selectedIds={selectedIds}
        sessions={sessions}
      />
    </div>
  );
};
