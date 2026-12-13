// Phone presentation for Settings › Experimental › Context rewrite.
// Matches the designer's phone frames (ui/design: settings/context-rewrite-phone/*):
// sticky header + slim meter, calm read-only system group rows, conversation rows with ⋯ sheet,
// bottom sheets (shipped Dialog) for edit/tool-pair/insert/system-read-only, and pinned bottom SaveBar.
import React, { useEffect, useRef, useState } from 'react';
import clsx from 'clsx';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  AlertCircle,
  Bot,
  Check,
  ChevronLeft,
  ChevronRight,
  Copy,
  ExternalLink,
  FileText,
  Image as ImageIcon,
  Info,
  Link2,
  Loader2,
  Lock,
  MoreHorizontal,
  Pencil,
  Plug,
  Plus,
  RefreshCw,
  RotateCcw,
  Sparkles,
  Trash2,
  TriangleAlert,
} from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { SegmentedRadio } from '@/components/ui/segmented';
import { Textarea } from '@/components/ui/textarea';
import { isTextField } from '@/lib/softKeyboard';
import { copyTextToClipboard } from '@/lib/utils';
import { usePhoneKeyboardViewport } from './usePhoneKeyboardViewport';
import type { ContextRewriteBlock, ContextRewritePart } from './contextRewriteApi';
import {
  formatBlockHeadingLabel,
  formatBlockRoleLabel,
  formatContextTokens,
  formatSystemGroupLabel,
} from './contextRewriteFormat';
import {
  classifySystemBlock,
  type PendingInsert,
  type ProjectedRow,
  type SystemGroupKey,
} from './contextRewritePlan';
import type { SystemBlockGroup } from './ContextRewriteList';
import { ContextChangeBadge, type ContextMeterSegment } from './ContextRewriteMeter';
import { CTX_GLASS_CARD, CTX_ROLE_TONE } from './contextRewriteStyles';
import { SourceFilterDiffView } from './SourceFilterDiffView';

const SYSTEM_GROUP_ICONS: Record<SystemGroupKey, React.ComponentType<{ className?: string }>> = {
  builtin: Lock,
  agents_md: FileText,
  skills: Sparkles,
  mcp: Plug,
  custom: Bot,
};

function formatCallArguments(args: unknown): string {
  if (typeof args === 'string') return args;
  try {
    return JSON.stringify(args ?? {}, null, 2);
  } catch {
    return String(args ?? '');
  }
}

// ── Sticky Phone Header + Slim Meter ─────────────────────────────────────────

export interface PhoneContextHeadProps {
  title: string;
  meta: string;
  segments: readonly ContextMeterSegment[];
  changeAt: number | null;
}

export const PhoneContextHead: React.FC<PhoneContextHeadProps> = ({
  title,
  meta,
  segments,
  changeAt,
}) => {
  const { t } = useTranslation();
  return (
    <header className="sticky top-0 z-20 flex shrink-0 flex-col gap-2 border-b border-border bg-surface/90 px-2 pb-2.5 pt-[calc(0.5rem+env(safe-area-inset-top))] backdrop-blur-xl">
      <div className="flex items-center gap-1">
        <Link
          to="/settings/experimental/source-filter/context"
          aria-label={t('settings.experimental.sourceFilter.title')}
          className="inline-flex size-11 shrink-0 items-center justify-center rounded-lg text-muted transition-colors hover:bg-wash hover:text-foreground"
        >
          <ChevronLeft className="size-5" aria-hidden="true" />
        </Link>
        <span className="flex min-w-0 flex-col">
          <span className="truncate text-[17px] font-bold leading-tight text-foreground">
            {title}
          </span>
          <span className="text-[12px] tabular-nums text-muted">{meta}</span>
        </span>
      </div>
      <div className="relative mx-3" data-context-phone-meter="">
        <div className="flex h-2 overflow-hidden rounded-full bg-field">
          {segments.map((segment) => (
            <span
              key={segment.id}
              style={{ flexGrow: Math.max(1, segment.tokens) }}
              className={clsx(
                'h-full border-r border-surface last:border-r-0',
                segment.tone === 'locked' && 'bg-mint/30',
                segment.tone === 'system' && 'bg-mint/70',
                segment.tone === 'conversation' && 'bg-cyan/55',
              )}
            />
          ))}
        </div>
        {changeAt !== null && (
          <>
            <span
              aria-hidden="true"
              className="absolute inset-y-0 right-0 overflow-hidden rounded-r-full bg-surface"
              style={{ left: `${changeAt * 100}%` }}
            >
              <span className="block h-full w-full bg-gold/55" />
            </span>
            <span
              aria-hidden="true"
              className="absolute -bottom-1 -top-1 w-[3px] -translate-x-1/2 rounded-full bg-gold shadow-glow-dot-gold"
              style={{ left: `${changeAt * 100}%` }}
            />
          </>
        )}
      </div>
    </header>
  );
};

// ── Phone List Body (System Groups + Conversation Rows) ──────────────────────

const PhoneSectionHead: React.FC<{ label: string; aside?: string }> = ({ label, aside }) => (
  <div className="flex items-center justify-between px-5 pb-1.5 pt-4 text-[12px]">
    <span className="font-semibold tracking-wide text-foreground/70">{label}</span>
    {aside && <span className="text-muted">{aside}</span>}
  </div>
);

export interface PhoneContextListProps {
  systemGroups: readonly SystemBlockGroup[];
  conversationRows: readonly ProjectedRow[];
  activeId: string | null;
  activeSystemGroupKey: SystemGroupKey | null;
  readOnly: boolean;
  hasMore: boolean;
  loadingMore: boolean;
  onSelectSystemGroup: (group: SystemBlockGroup) => void;
  onSelectRow: (id: string) => void;
  onOpenRowMenu: (row: ProjectedRow) => void;
  onLoadMore: () => void;
}

export const PhoneContextList: React.FC<PhoneContextListProps> = ({
  systemGroups,
  conversationRows,
  activeId,
  activeSystemGroupKey,
  readOnly,
  hasMore,
  loadingMore,
  onSelectSystemGroup,
  onSelectRow,
  onOpenRowMenu,
  onLoadMore,
}) => {
  const { t, i18n } = useTranslation();

  return (
    <div data-context-list="" className="flex flex-col pb-4">
      {systemGroups.length > 0 && (
        <>
          <PhoneSectionHead label={t('settings.experimental.contextRewrite.sectionSystem')} />
          <ul className={clsx(CTX_GLASS_CARD, 'mx-3 overflow-hidden')}>
            {systemGroups.map((group) => {
              const Icon = SYSTEM_GROUP_ICONS[group.key];
              const builtin = group.key === 'builtin';
              const selected = activeSystemGroupKey === group.key;
              const tokensLabel = formatContextTokens(group.totalTokens, t, i18n.language);
              return (
                <li key={group.key}>
                  <button
                    type="button"
                    data-context-system-group={group.key}
                    onClick={() => onSelectSystemGroup(group)}
                    className={clsx(
                      'flex min-h-[52px] w-full items-center gap-3 px-4 text-left transition-colors',
                      selected ? 'bg-cyan-soft/60' : 'active:bg-surface-wash',
                    )}
                  >
                    <span
                      className={clsx(
                        'grid size-8 shrink-0 place-items-center rounded-lg',
                        builtin
                          ? 'bg-mint-soft text-mint-ink shadow-decor-sm-mint'
                          : 'bg-cyan-soft text-cyan-ink',
                      )}
                    >
                      <Icon className="size-4" aria-hidden="true" />
                    </span>
                    <span className="flex min-w-0 flex-1 flex-col py-2">
                      <span className="truncate text-[14.5px] font-semibold text-foreground">
                        {formatSystemGroupLabel(group.key, t)}
                      </span>
                      <span className="flex items-center gap-1.5 text-[12px] tabular-nums text-muted">
                        {!builtin && (
                          <Lock
                            aria-label={t('settings.experimental.contextRewrite.readOnlyBadge')}
                            className="size-3 shrink-0"
                          />
                        )}
                        {t('settings.experimental.contextRewrite.phoneGroupMeta', {
                          count: group.blocks.length,
                          tokens: tokensLabel,
                        })}
                      </span>
                    </span>
                    <ChevronRight className="size-4 shrink-0 text-muted" aria-hidden="true" />
                  </button>
                </li>
              );
            })}
          </ul>
        </>
      )}

      <PhoneSectionHead
        label={t('settings.experimental.contextRewrite.sectionConversation')}
        aside={t('settings.experimental.contextRewrite.sectionConversationAside')}
      />
      {conversationRows.length === 0 ? (
        <div className={clsx(CTX_GLASS_CARD, 'mx-3 px-4 py-8 text-center text-[13px] text-muted')}>
          {t('settings.experimental.contextRewrite.emptyConversation')}
        </div>
      ) : (
        <ul className={clsx(CTX_GLASS_CARD, 'mx-3 divide-y divide-border overflow-hidden')}>
          {conversationRows.map((row) => {
            const kind = row.kind === 'insert' ? row.insert.role : row.block.kind;
            const tone = CTX_ROLE_TONE[kind];
            const gone = row.change === 'deleted';
            const selected = activeId === row.id;
            const toolName = row.kind === 'block' ? row.block.tools?.[0] : undefined;
            const roleLabel = formatBlockRoleLabel(kind, t);
            const tokensLabel = formatContextTokens(row.estimatedTokens, t, i18n.language);

            return (
              <li
                key={row.id}
                data-ctx-row={row.id}
                className={clsx(
                  'relative flex items-stretch gap-3 py-2.5 pl-4 pr-1.5',
                  selected
                    ? 'bg-mint-soft/70'
                    : row.change === 'inserted'
                      ? 'bg-mint/[0.06]'
                      : row.change === 'edited'
                        ? 'bg-gold/[0.06]'
                        : '',
                )}
              >
                {selected && (
                  <span
                    aria-hidden="true"
                    className="absolute inset-y-1 left-0 w-[3px] rounded-r-full bg-mint shadow-glow-dot-mint"
                  />
                )}
                <span
                  aria-hidden="true"
                  className={clsx('w-[3px] shrink-0 rounded-full', tone.rail, gone && 'opacity-30')}
                />
                <button
                  type="button"
                  onClick={() => onSelectRow(row.id)}
                  className="flex min-w-0 flex-1 flex-col gap-1 text-left"
                >
                  <span className="flex w-full items-center gap-1.5">
                    <span
                      className={clsx(
                        'inline-flex items-center gap-1 text-[12px] font-semibold',
                        tone.text,
                        gone && 'opacity-60',
                      )}
                    >
                      {kind === 'tool' && <Link2 className="size-3" aria-hidden="true" />}
                      {kind === 'tool' && toolName ? (
                        <span className="font-mono">{toolName}</span>
                      ) : (
                        roleLabel
                      )}
                    </span>
                    {row.change && <ContextChangeBadge change={row.change} />}
                    <span className="ml-auto shrink-0 text-[11px] tabular-nums text-muted">
                      {tokensLabel}
                    </span>
                  </span>
                  <span
                    className={clsx(
                      'line-clamp-2 text-[14px] leading-snug',
                      gone
                        ? 'text-muted line-through decoration-destructive/60'
                        : 'text-foreground/90',
                    )}
                  >
                    {row.preview || t('settings.experimental.contextRewrite.emptyPreview')}
                  </span>
                </button>
                {readOnly ? (
                  <span className="w-2 shrink-0" />
                ) : (
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    data-context-row-menu={row.id}
                    aria-label={t('settings.experimental.contextRewrite.moreActions')}
                    className="size-10 shrink-0 self-center text-muted"
                    onClick={() => onOpenRowMenu(row)}
                  >
                    <MoreHorizontal className="size-4.5" aria-hidden="true" />
                  </Button>
                )}
              </li>
            );
          })}
        </ul>
      )}

      {hasMore && (
        <div className="mx-3 mt-3">
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="w-full"
            disabled={loadingMore}
            onClick={onLoadMore}
          >
            {loadingMore && <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />}
            {t('settings.experimental.contextRewrite.loadMore')}
          </Button>
        </div>
      )}
    </div>
  );
};

// ── Pinned Phone Bottom SaveBar ──────────────────────────────────────────────

export interface PhoneSaveBarProps {
  pendingCount: number;
  counts: { deleted: number; edited: number; inserted: number };
  costLine: string;
  stale: boolean;
  canSave: boolean;
  restorePointsEnabled: boolean;
  saveEnabled: boolean;
  onDiscard: () => void;
  onRefresh: () => void;
  onOpenSave: () => void;
}

export const PhoneSaveBar: React.FC<PhoneSaveBarProps> = ({
  pendingCount,
  counts,
  costLine,
  stale,
  canSave,
  restorePointsEnabled,
  saveEnabled,
  onDiscard,
  onRefresh,
  onOpenSave,
}) => {
  const { t } = useTranslation();
  return (
    <div
      data-context-phone-save-bar=""
      className="shrink-0 border-t border-border bg-surface/90 px-4 pb-[calc(0.75rem+env(safe-area-inset-bottom))] pt-3 backdrop-blur-xl"
    >
      {stale && (
        <div
          role="alert"
          data-context-stale-strip=""
          className="mb-3 flex items-start gap-2 rounded-xl border border-destructive/35 bg-destructive/10 px-3.5 py-2.5 text-[13px] leading-relaxed text-destructive-ink"
        >
          <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
          <span className="flex flex-col gap-0.5">
            <span className="font-medium">
              {t('settings.experimental.contextRewrite.staleBannerTitle')}
            </span>
            {pendingCount > 0 && (
              <span className="text-[12px] text-muted">
                {t('settings.experimental.contextRewrite.staleBannerKeepEdits', {
                  count: pendingCount,
                })}
              </span>
            )}
          </span>
        </div>
      )}
      <div className="flex flex-wrap items-center gap-1.5 text-[13px]">
        <span className="inline-flex items-center gap-1.5 font-semibold text-foreground">
          <span aria-hidden="true" className="size-2 rounded-full bg-gold shadow-glow-dot-gold" />
          {t('settings.experimental.contextRewrite.pendingCount', { count: pendingCount })}
        </span>
        {counts.deleted > 0 && (
          <Badge variant="destructive" className="px-1.5 py-0">
            <Trash2 className="size-3" aria-hidden="true" />
            {t('settings.experimental.contextRewrite.countDeleted', { count: counts.deleted })}
          </Badge>
        )}
        {counts.edited > 0 && (
          <Badge variant="warning" className="px-1.5 py-0">
            <Pencil className="size-3" aria-hidden="true" />
            {t('settings.experimental.contextRewrite.countEdited', { count: counts.edited })}
          </Badge>
        )}
        {counts.inserted > 0 && (
          <Badge variant="success" className="px-1.5 py-0">
            <Plus className="size-3" aria-hidden="true" />
            {t('settings.experimental.contextRewrite.countInserted', { count: counts.inserted })}
          </Badge>
        )}
      </div>
      <p
        data-context-cost-line=""
        className={clsx(
          'mt-1.5 text-[12.5px] leading-snug',
          stale ? 'text-muted' : 'font-medium text-gold-ink',
        )}
      >
        {costLine}
      </p>
      {!restorePointsEnabled ? (
        <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11.5px] leading-snug text-gold-ink">
          <span>{t('settings.experimental.contextRewrite.errors.needsRestorePoints')}</span>
          <Link to="/settings/experimental" className="font-medium text-cyan-ink hover:underline">
            {t('settings.experimental.contextRewrite.openExperimentalSettings')}
          </Link>
        </p>
      ) : !saveEnabled ? (
        <p className="mt-1 text-[11.5px] leading-snug text-muted">
          {t('settings.experimental.contextRewrite.saveDormantNote')}
        </p>
      ) : null}
      <div className="mt-3 flex gap-2.5">
        <Button
          type="button"
          variant="outline"
          data-context-discard=""
          disabled={pendingCount === 0}
          className="h-11 flex-1"
          onClick={onDiscard}
        >
          {t('settings.experimental.contextRewrite.discard')}
        </Button>
        {stale ? (
          <Button
            type="button"
            variant="destructive"
            data-context-stale-refresh=""
            className="h-11 flex-1"
            onClick={onRefresh}
          >
            <RefreshCw className="size-4" aria-hidden="true" />
            {t('settings.experimental.contextRewrite.refresh')}
          </Button>
        ) : (
          <Button
            type="button"
            variant="brand"
            data-context-save-trigger=""
            disabled={!canSave}
            className="h-11 flex-1"
            onClick={onOpenSave}
          >
            {t('settings.experimental.contextRewrite.saveAndApply')}
          </Button>
        )}
      </div>
    </div>
  );
};

// ── Shared Bottom Sheet Wrapper ──────────────────────────────────────────────

const PhoneSheet: React.FC<{
  title: React.ReactNode;
  description?: string;
  tall?: boolean;
  onClose: () => void;
  children: React.ReactNode;
}> = ({ title, description, tall, onClose, children }) => {
  const { t } = useTranslation();
  const contentRef = useRef<HTMLDivElement | null>(null);
  const keyboard = usePhoneKeyboardViewport();

  // Keep a focused textarea/input scrolled into sight inside the sheet when the keyboard rises.
  useEffect(() => {
    if (keyboard.visibleHeight === null) return;
    const el = contentRef.current;
    const focused = document.activeElement;
    if (
      el
      && focused instanceof HTMLElement
      && isTextField(focused)
      && el.contains(focused)
      && typeof focused.scrollIntoView === 'function'
    ) {
      focused.scrollIntoView({ block: 'nearest' });
    }
  }, [keyboard.bottomOffset, keyboard.visibleHeight]);

  const sheetStyle: React.CSSProperties | undefined =
    keyboard.visibleHeight !== null
      ? {
          bottom: `${keyboard.bottomOffset}px`,
          maxHeight: `${Math.max(220, keyboard.visibleHeight - 16)}px`,
          ...(keyboard.bottomOffset > 0 ? { paddingBottom: '1rem' } : {}),
        }
      : undefined;

  return (
    <Dialog open onOpenChange={(next) => { if (!next) onClose(); }}>
      <DialogContent
        ref={contentRef}
        closeLabel={t('common.close')}
        mobileSheetHeight={tall ? 'tall' : 'content'}
        data-context-phone-sheet=""
        style={sheetStyle}
        className="content-start gap-3 max-md:max-h-[min(90dvh,calc(var(--app-vvh,100dvh)-1rem))]"
      >
        <DialogHeader className="text-left">
          <DialogTitle asChild>
            <div className="flex flex-wrap items-center gap-2 pr-8 text-[15px]">{title}</div>
          </DialogTitle>
          {description && <DialogDescription>{description}</DialogDescription>}
        </DialogHeader>
        {children}
      </DialogContent>
    </Dialog>
  );
};

const SheetHint: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <p className="text-[12.5px] leading-relaxed text-muted">{children}</p>
);

const PhoneNeighbourRow: React.FC<{ row: ProjectedRow | null }> = ({ row }) => {
  const { t } = useTranslation();
  if (!row) return null;
  const kind = row.kind === 'insert' ? row.insert.role : row.block.kind;
  const tone = CTX_ROLE_TONE[kind];
  return (
    <div className="flex items-center gap-2.5 px-1 py-1 text-[12.5px] text-muted">
      <span
        aria-hidden="true"
        className={clsx('h-4 w-[3px] shrink-0 rounded-full opacity-50', tone.rail)}
      />
      <span className={clsx('shrink-0 font-semibold opacity-80', tone.text)}>
        {formatBlockRoleLabel(kind, t)}
      </span>
      <span className="truncate opacity-80">
        {row.preview || t('settings.experimental.contextRewrite.emptyPreview')}
      </span>
    </div>
  );
};

// ── Row ⋯ Menu Sheet ─────────────────────────────────────────────────────────

export interface PhoneRowMenuSheetProps {
  row: ProjectedRow;
  onInsertAfter: () => void;
  onToggleDeleteOrRemove: () => void;
  onClose: () => void;
}

export const PhoneRowMenuSheet: React.FC<PhoneRowMenuSheetProps> = ({
  row,
  onInsertAfter,
  onToggleDeleteOrRemove,
  onClose,
}) => {
  const { t } = useTranslation();
  const kind = row.kind === 'insert' ? row.insert.role : row.block.kind;
  const deleted = row.change === 'deleted';
  const isInsert = row.kind === 'insert';

  return (
    <PhoneSheet
      onClose={onClose}
      title={(
        <>
          <span className={clsx('text-[13px] font-semibold', CTX_ROLE_TONE[kind].text)}>
            {formatBlockRoleLabel(kind, t)}
          </span>
          <span className="min-w-0 flex-1 truncate text-[13px] font-normal text-muted">
            {row.preview || t('settings.experimental.contextRewrite.emptyPreview')}
          </span>
        </>
      )}
    >
      <div className="flex flex-col overflow-hidden rounded-xl border border-edge bg-surface">
        <button
          type="button"
          data-context-insert-after=""
          onClick={() => {
            onClose();
            onInsertAfter();
          }}
          className="flex min-h-12 items-center gap-3 border-b border-border px-4 text-left text-[15px] text-foreground active:bg-surface-wash"
        >
          <Plus className="size-4.5 text-mint-ink" aria-hidden="true" />
          {t('settings.experimental.contextRewrite.insertAfterAction')}
        </button>
        <button
          type="button"
          data-context-delete-block=""
          onClick={() => {
            onToggleDeleteOrRemove();
            onClose();
          }}
          className={clsx(
            'flex min-h-12 items-center gap-3 px-4 text-left text-[15px] active:bg-surface-wash',
            deleted ? 'text-mint-ink' : 'text-destructive-ink',
          )}
        >
          {deleted ? (
            <>
              <RotateCcw className="size-4.5" aria-hidden="true" />
              {t('settings.experimental.contextRewrite.undoDeleteBlock')}
            </>
          ) : (
            <>
              <Trash2 className="size-4.5" aria-hidden="true" />
              {isInsert
                ? t('settings.experimental.contextRewrite.removeInserted')
                : t('settings.experimental.contextRewrite.deleteBlock')}
            </>
          )}
        </button>
      </div>
    </PhoneSheet>
  );
};

// ── Ordinary Conversation Edit Sheet ─────────────────────────────────────────

export interface PhoneEditSheetProps {
  block: ContextRewriteBlock;
  parts: readonly ContextRewritePart[];
  partEdits: Readonly<Record<number, string>>;
  deleted: boolean;
  readOnly: boolean;
  restorePointsEnabled: boolean;
  saveEnabled: boolean;
  onEditPart: (partIndex: number, nextText: string, originalText: string) => void;
  onClose: () => void;
}

export const PhoneEditSheet: React.FC<PhoneEditSheetProps> = ({
  block,
  parts,
  partEdits,
  deleted,
  readOnly,
  restorePointsEnabled,
  saveEnabled,
  onEditPart,
  onClose,
}) => {
  const { t, i18n } = useTranslation();
  const edited = !deleted && Object.keys(partEdits).length > 0;
  const badgeVariant =
    block.kind === 'user' ? 'success' : block.kind === 'assistant' ? 'info' : 'warning';
  const tokensLabel = formatContextTokens(block.estimated_tokens, t, i18n.language);

  return (
    <PhoneSheet
      onClose={onClose}
      title={(
        <>
          <Badge variant={badgeVariant}>{formatBlockHeadingLabel(block.kind, t)}</Badge>
          {deleted ? (
            <ContextChangeBadge change="deleted" />
          ) : edited ? (
            <ContextChangeBadge change="edited" />
          ) : null}
          <span className="text-[12px] font-normal tabular-nums text-muted">{tokensLabel}</span>
        </>
      )}
    >
      <div className="flex flex-col gap-3">
        {parts.map((part, index) => {
          if (part.type === 'image') {
            return (
              <div
                key={index}
                className="flex items-center gap-2 rounded-xl border border-edge bg-surface-wash/70 px-3.5 py-2.5 text-[12px] text-muted"
              >
                <ImageIcon className="size-4 shrink-0" aria-hidden="true" />
                <span>{t('settings.experimental.contextRewrite.imagePartReadOnly')}</span>
              </div>
            );
          }
          if (part.type !== 'text') return null;

          const originalText = part.edit_text ?? part.text;
          const attachmentSuffix =
            part.edit_text !== undefined ? part.text.slice(part.edit_text.length).trim() : '';
          const currentText = partEdits[index] ?? originalText;
          const partChanged = currentText !== originalText;
          const canEdit = !readOnly && !deleted && part.editable;

          return (
            <React.Fragment key={index}>
              <div
                className={clsx(
                  'flex flex-col gap-1 rounded-xl border p-1',
                  canEdit
                    ? 'border-mint/50 bg-surface shadow-decor-sm-mint'
                    : 'border-edge bg-surface/70',
                  deleted && 'opacity-60',
                )}
              >
                <div className="flex items-center justify-between px-3 pt-2 text-[12px] font-semibold">
                  <span className={canEdit ? 'text-mint-ink' : 'text-foreground/70'}>
                    {canEdit
                      ? t('settings.experimental.contextRewrite.editFieldLabel')
                      : t('settings.experimental.contextRewrite.readOnlyFieldLabel')}
                  </span>
                  <span className="font-mono font-normal text-muted">
                    {t('settings.experimental.contextRewrite.charCount', {
                      count: currentText.length,
                    })}
                  </span>
                </div>
                <Textarea
                  value={currentText}
                  readOnly={!canEdit}
                  aria-label={t('settings.experimental.contextRewrite.editFieldAriaLabel')}
                  onChange={(event) => onEditPart(index, event.target.value, originalText)}
                  className={clsx(
                    'min-h-[128px] resize-none border-0 bg-transparent px-3 py-1.5 text-[15px] leading-[1.7] shadow-none focus-visible:ring-0',
                    deleted && 'line-through decoration-destructive/60',
                  )}
                />
                {attachmentSuffix && (
                  <div className="border-t border-border/60 px-3 py-2 text-[11.5px] text-muted">
                    {t('settings.experimental.contextRewrite.attachmentSuffixProtected')}
                  </div>
                )}
              </div>
              {partChanged && !deleted && (
                <div className="flex flex-col gap-1.5">
                  <span className="text-[12px] font-semibold text-foreground/70">
                    {t('settings.experimental.contextRewrite.diffHeading')}
                  </span>
                  <SourceFilterDiffView
                    beforeText={originalText}
                    afterText={currentText}
                    mode="unified"
                    compact
                  />
                </div>
              )}
            </React.Fragment>
          );
        })}

        {block.kind === 'assistant' && !deleted && (
          <p className="flex items-start gap-2 text-[12.5px] leading-relaxed text-muted">
            <Info className="mt-0.5 size-3.5 shrink-0 text-cyan-ink" aria-hidden="true" />
            <span>{t('settings.experimental.contextRewrite.assistantReasoningNote')}</span>
          </p>
        )}
        <SheetHint>
          {!restorePointsEnabled
            ? t('settings.experimental.contextRewrite.paneCostHintNeedsRestorePoints')
            : saveEnabled
              ? t('settings.experimental.contextRewrite.phoneEditHint')
              : t('settings.experimental.contextRewrite.paneCostHintDormant')}
        </SheetHint>
      </div>
    </PhoneSheet>
  );
};

// ── Tool-Pair Sheet ──────────────────────────────────────────────────────────

export interface PhoneToolPairSheetProps {
  block: ContextRewriteBlock;
  parts: readonly ContextRewritePart[];
  partEdits: Readonly<Record<number, string>>;
  deleted: boolean;
  readOnly: boolean;
  onEditPart: (partIndex: number, nextText: string, originalText: string) => void;
  onToggleDelete: () => void;
  onStartInsertAfter: () => void;
  onClose: () => void;
}

export const PhoneToolPairSheet: React.FC<PhoneToolPairSheetProps> = ({
  block,
  parts,
  partEdits,
  deleted,
  readOnly,
  onEditPart,
  onToggleDelete,
  onStartInsertAfter,
  onClose,
}) => {
  const { t, i18n } = useTranslation();
  const callParts = parts.filter((part) => part.type === 'call' || part.type === 'hosted');
  const toolName = block.tools?.[0] ?? callParts[0]?.name ?? null;
  const tokensLabel = formatContextTokens(block.estimated_tokens, t, i18n.language);

  return (
    <PhoneSheet
      onClose={onClose}
      title={(
        <>
          <span className="inline-flex items-center gap-1 text-[12px] font-semibold text-violet-ink">
            <Link2 className="size-3.5" aria-hidden="true" />
            {t('settings.experimental.contextRewrite.roleToolPair')}
          </span>
          {toolName && <span className="font-mono text-[14px]">{toolName}</span>}
          {deleted && <ContextChangeBadge change="deleted" />}
          <span className="text-[12px] font-normal tabular-nums text-muted">{tokensLabel}</span>
        </>
      )}
    >
      <p className="text-[12.5px] leading-relaxed text-violet-ink">
        {t('settings.experimental.contextRewrite.toolPairBindNote')}
      </p>

      <div className={clsx('flex flex-col', deleted && 'opacity-60')}>
        <div className="overflow-hidden rounded-xl border border-violet/25 bg-violet-soft/40 px-3 py-2">
          <div className="flex items-center justify-between pb-1.5 text-[12px] font-semibold text-violet-ink">
            <span>{t('settings.experimental.contextRewrite.toolCallReadOnlyTitle')}</span>
            <span className="inline-flex items-center gap-1 font-normal text-muted">
              <Lock className="size-3" aria-hidden="true" />
              {t('settings.experimental.contextRewrite.notEditable')}
            </span>
          </div>
          <div className="flex flex-col gap-1.5">
            {callParts.map((part, idx) => (
              <div key={idx} className="flex flex-col gap-1">
                <div className="inline-flex w-fit items-center gap-1.5 rounded-md border border-violet/25 bg-surface/80 px-2 py-0.5 font-mono text-[11.5px] font-medium text-foreground">
                  <span>{part.name}</span>
                  {part.type === 'hosted' && (
                    <span className="font-sans text-[10.5px] text-muted">
                      {t('settings.experimental.contextRewrite.hostedToolLabel')}
                    </span>
                  )}
                </div>
                {part.type === 'call' && part.arguments !== undefined && (
                  <pre className="max-h-[120px] overflow-auto rounded-lg bg-surface/75 px-2.5 py-1.5 font-mono text-[11px] leading-relaxed text-muted">
                    {formatCallArguments(part.arguments)}
                  </pre>
                )}
              </div>
            ))}
          </div>
        </div>

        <span
          aria-hidden="true"
          className="ml-7 h-3.5 w-px border-l-2 border-dashed border-violet/40"
        />

        <div className="flex flex-col gap-3">
          {parts.map((part, index) => {
            if (part.type === 'image') {
              return (
                <div
                  key={index}
                  className="flex items-center gap-2 rounded-xl border border-edge bg-surface-wash/70 px-3.5 py-2.5 text-[12px] text-muted"
                >
                  <ImageIcon className="size-4 shrink-0" aria-hidden="true" />
                  <span>{t('settings.experimental.contextRewrite.imagePartReadOnly')}</span>
                </div>
              );
            }
            if (part.type !== 'text') return null;

            const originalText = part.edit_text ?? part.text;
            const currentText = partEdits[index] ?? originalText;
            const partChanged = currentText !== originalText;
            const canEdit = !readOnly && !deleted && part.editable;
            const isResult = part.role === 'tool_result';

            return (
              <React.Fragment key={index}>
                <div
                  className={clsx(
                    'flex flex-col gap-1 rounded-xl border p-1',
                    canEdit
                      ? 'border-mint/50 bg-surface shadow-decor-sm-mint'
                      : 'border-edge bg-surface/70',
                  )}
                >
                  <div
                    className={clsx(
                      'px-3 pt-2 text-[12px] font-semibold',
                      canEdit ? 'text-mint-ink' : 'text-foreground/70',
                    )}
                  >
                    {isResult
                      ? t('settings.experimental.contextRewrite.toolResultEditableTitle')
                      : t('settings.experimental.contextRewrite.toolAssistantTextTitle')}
                  </div>
                  <Textarea
                    value={currentText}
                    readOnly={!canEdit}
                    aria-label={t('settings.experimental.contextRewrite.toolResultAriaLabel')}
                    onChange={(event) => onEditPart(index, event.target.value, originalText)}
                    className="min-h-[180px] resize-none border-0 bg-transparent px-3 py-1.5 text-[14px] leading-[1.7] shadow-none focus-visible:ring-0"
                  />
                </div>
                {partChanged && !deleted && (
                  <div className="flex flex-col gap-1.5">
                    <span className="text-[12px] font-semibold text-foreground/70">
                      {t('settings.experimental.contextRewrite.diffHeading')}
                    </span>
                    <SourceFilterDiffView
                      beforeText={originalText}
                      afterText={currentText}
                      mode="unified"
                      compact
                    />
                  </div>
                )}
              </React.Fragment>
            );
          })}
        </div>
      </div>

      {!readOnly && (
        <div className="flex gap-2.5">
          <Button
            type="button"
            variant="outline"
            data-context-insert-after=""
            className="h-11 flex-1"
            onClick={() => {
              onClose();
              onStartInsertAfter();
            }}
          >
            <Plus className="size-4" aria-hidden="true" />
            {t('settings.experimental.contextRewrite.insertAfterAction')}
          </Button>
          <Button
            type="button"
            variant={deleted ? 'outline' : 'destructive-soft'}
            data-context-delete-block=""
            className="h-11 flex-1"
            onClick={onToggleDelete}
          >
            {deleted ? (
              <>
                <RotateCcw className="size-4" aria-hidden="true" />
                {t('settings.experimental.contextRewrite.undoDeleteBlock')}
              </>
            ) : (
              <>
                <Trash2 className="size-4" aria-hidden="true" />
                {t('settings.experimental.contextRewrite.deleteShort')}
              </>
            )}
          </Button>
        </div>
      )}
      <SheetHint>{t('settings.experimental.contextRewrite.phoneToolDeleteHint')}</SheetHint>
    </PhoneSheet>
  );
};

// ── Insert Sheet ─────────────────────────────────────────────────────────────

export interface PhoneInsertSheetProps {
  afterLabel: string;
  role: 'user' | 'assistant';
  firstPosition: boolean;
  text: string;
  prev: ProjectedRow | null;
  next: ProjectedRow | null;
  onRoleChange: (role: 'user' | 'assistant') => void;
  onTextChange: (text: string) => void;
  onCancel: () => void;
  onAdd: () => void;
}

export const PhoneInsertSheet: React.FC<PhoneInsertSheetProps> = ({
  afterLabel,
  role,
  firstPosition,
  text,
  prev,
  next,
  onRoleChange,
  onTextChange,
  onCancel,
  onAdd,
}) => {
  const { t } = useTranslation();
  return (
    <PhoneSheet
      onClose={onCancel}
      title={(
        <>
          <Badge variant="success">
            <Plus className="size-3" aria-hidden="true" />
            {t('settings.experimental.contextRewrite.insertTitle')}
          </Badge>
          <span className="truncate">
            {t('settings.experimental.contextRewrite.insertAfterHeading', { label: afterLabel })}
          </span>
        </>
      )}
    >
      <div className="flex flex-wrap items-center gap-3">
        <SegmentedRadio<'user' | 'assistant'>
          value={firstPosition ? 'user' : role}
          onChange={onRoleChange}
          ariaLabel={t('settings.experimental.contextRewrite.insertRoleLabel')}
          className="h-10 w-48"
          options={[
            { id: 'user', label: t('settings.experimental.contextRewrite.roleUser') },
            {
              id: 'assistant',
              label: t('settings.experimental.contextRewrite.roleAssistant'),
              disabled: firstPosition,
            },
          ]}
        />
        {firstPosition && (
          <span className="text-[12.5px] text-muted">
            {t('settings.experimental.contextRewrite.firstMustBeUserHint')}
          </span>
        )}
      </div>

      <div className="flex flex-col">
        <PhoneNeighbourRow row={prev} />
        <div className="my-1 flex flex-col gap-1 rounded-xl border border-dashed border-mint/70 bg-mint-soft/30 p-1 shadow-decor-sm-mint">
          <div className="px-3 pt-2 text-[12px] font-semibold text-mint-ink">
            {t('settings.experimental.contextRewrite.insertBodyLabel')}
          </div>
          <Textarea
            value={text}
            placeholder={t('settings.experimental.contextRewrite.insertBodyPlaceholder')}
            aria-label={t('settings.experimental.contextRewrite.insertBodyAriaLabel')}
            onChange={(event) => onTextChange(event.target.value)}
            className="min-h-[140px] resize-none border-0 bg-transparent px-3 py-1.5 text-[15px] leading-[1.7] shadow-none focus-visible:ring-0"
          />
        </div>
        <PhoneNeighbourRow row={next} />
      </div>

      <div className="flex gap-2.5">
        <Button type="button" variant="outline" className="h-11 flex-1" onClick={onCancel}>
          {t('common.cancel')}
        </Button>
        <Button
          type="button"
          variant="default"
          data-context-insert-submit=""
          disabled={!text.trim()}
          className="h-11 flex-1"
          onClick={onAdd}
        >
          {t('settings.experimental.contextRewrite.insertConfirm')}
        </Button>
      </div>
    </PhoneSheet>
  );
};

// ── Edit Pending Insert Sheet ────────────────────────────────────────────────

export interface PhoneInsertEditSheetProps {
  insert: PendingInsert;
  readOnly: boolean;
  restorePointsEnabled: boolean;
  saveEnabled: boolean;
  onChangeText: (text: string) => void;
  onRemove: () => void;
  onStartInsertAfter: () => void;
  onClose: () => void;
}

export const PhoneInsertEditSheet: React.FC<PhoneInsertEditSheetProps> = ({
  insert,
  readOnly,
  restorePointsEnabled,
  saveEnabled,
  onChangeText,
  onRemove,
  onStartInsertAfter,
  onClose,
}) => {
  const { t } = useTranslation();
  return (
    <PhoneSheet
      onClose={onClose}
      title={(
        <>
          <Badge variant={insert.role === 'user' ? 'success' : 'info'}>
            {formatBlockHeadingLabel(insert.role, t)}
          </Badge>
          <ContextChangeBadge change="inserted" />
        </>
      )}
    >
      <div className="flex flex-col gap-1 rounded-xl border border-dashed border-mint/70 bg-mint-soft/30 p-1 shadow-decor-sm-mint">
        <div className="flex items-center justify-between px-3 pt-2 text-[12px] font-semibold text-mint-ink">
          <span>{t('settings.experimental.contextRewrite.insertBodyLabel')}</span>
          <span className="font-mono font-normal text-muted">
            {t('settings.experimental.contextRewrite.charCount', { count: insert.text.length })}
          </span>
        </div>
        <Textarea
          value={insert.text}
          readOnly={readOnly}
          aria-label={t('settings.experimental.contextRewrite.insertBodyAriaLabel')}
          onChange={(event) => onChangeText(event.target.value)}
          className="min-h-[140px] resize-none border-0 bg-transparent px-3 py-1.5 text-[15px] leading-[1.7] shadow-none focus-visible:ring-0"
        />
      </div>
      {!readOnly && (
        <div className="flex gap-2.5">
          <Button
            type="button"
            variant="outline"
            className="h-11 flex-1"
            onClick={() => {
              onClose();
              onStartInsertAfter();
            }}
          >
            <Plus className="size-4" aria-hidden="true" />
            {t('settings.experimental.contextRewrite.insertAfterAction')}
          </Button>
          <Button
            type="button"
            variant="destructive-soft"
            className="h-11 flex-1"
            onClick={() => {
              onRemove();
              onClose();
            }}
          >
            <Trash2 className="size-4" aria-hidden="true" />
            {t('settings.experimental.contextRewrite.removeInserted')}
          </Button>
        </div>
      )}
      <SheetHint>
        {!restorePointsEnabled
          ? t('settings.experimental.contextRewrite.paneCostHintNeedsRestorePoints')
          : saveEnabled
            ? t('settings.experimental.contextRewrite.phoneEditHint')
            : t('settings.experimental.contextRewrite.paneCostHintDormant')}
      </SheetHint>
    </PhoneSheet>
  );
};

// ── Read-Only System Block Sheet (Built-in & Owned) ──────────────────────────

export interface PhoneSystemSheetProps {
  block: ContextRewriteBlock;
  groupBlocks: readonly ContextRewriteBlock[];
  text: string;
  loading: boolean;
  errorMessage: string | null;
  canOpenFile: boolean;
  openFileError: string | null;
  onSelectBlock: (id: string) => void;
  onOpenFile: (path: string) => void;
  onRetry: () => void;
  onClose: () => void;
}

export const PhoneSystemSheet: React.FC<PhoneSystemSheetProps> = ({
  block,
  groupBlocks,
  text,
  loading,
  errorMessage,
  canOpenFile,
  openFileError,
  onSelectBlock,
  onOpenFile,
  onRetry,
  onClose,
}) => {
  const { t, i18n } = useTranslation();
  const [copied, setCopied] = useState(false);

  const groupKey = classifySystemBlock(block);
  const builtin = groupKey === 'builtin';
  const Icon = SYSTEM_GROUP_ICONS[groupKey];
  const tokensLabel = formatContextTokens(block.estimated_tokens, t, i18n.language);
  const title = builtin
    ? block.label || formatSystemGroupLabel(groupKey, t)
    : formatSystemGroupLabel(groupKey, t);
  const primaryName = block.label || formatSystemGroupLabel(groupKey, t);
  const sourcePath = !builtin && block.source_kind === 'instruction_file' ? block.source_path : null;

  const ownedSentence =
    groupKey === 'agents_md'
      ? block.global_file
        ? t('settings.experimental.contextRewrite.ownedPointerGlobalFile')
        : t('settings.experimental.contextRewrite.ownedPointerFile')
      : groupKey === 'skills'
        ? t('settings.experimental.contextRewrite.ownedPointerSkills')
        : groupKey === 'mcp'
          ? t('settings.experimental.contextRewrite.ownedPointerMcp')
          : t('settings.experimental.contextRewrite.ownedPointerAgent');

  const handleCopyPath = async () => {
    if (!sourcePath) return;
    try {
      await copyTextToClipboard(sourcePath);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // Ignore clipboard failures in restricted environments.
    }
  };

  return (
    <PhoneSheet
      onClose={onClose}
      title={(
        <>
          <span
            className={clsx(
              'grid size-7 shrink-0 place-items-center rounded-lg',
              builtin
                ? 'bg-mint-soft text-mint-ink shadow-decor-sm-mint'
                : 'bg-cyan-soft text-cyan-ink shadow-decor-sm-cyan',
            )}
          >
            <Icon className="size-3.5" aria-hidden="true" />
          </span>
          <span className="truncate">{title}</span>
          <Badge variant="info" className="py-0">
            <Lock className="size-2.5" aria-hidden="true" />
            {builtin
              ? t('settings.experimental.contextRewrite.sourceBuiltin')
              : t('settings.experimental.contextRewrite.readOnlyBadge')}
          </Badge>
          <span className="text-[12px] font-normal tabular-nums text-muted">{tokensLabel}</span>
        </>
      )}
    >
      {groupBlocks.length > 1 && (
        <div className="flex gap-1.5 overflow-x-auto pb-1">
          {groupBlocks.map((item) => {
            const active = item.id === block.id;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => onSelectBlock(item.id)}
                className={clsx(
                  'shrink-0 rounded-full border px-2.5 py-1 text-[12px] transition-colors',
                  active
                    ? 'border-cyan/40 bg-cyan-soft font-medium text-cyan-ink'
                    : 'border-border bg-surface text-muted',
                )}
              >
                {item.label || formatSystemGroupLabel(groupKey, t)}
              </button>
            );
          })}
        </div>
      )}

      {builtin ? (
        <div className="rounded-xl border border-mint/25 bg-mint-soft/45 px-4 py-3 text-[13px] leading-relaxed text-foreground/80">
          {t('settings.experimental.contextRewrite.builtinLockedBanner')}
        </div>
      ) : (
        <div
          data-context-owned-pointer={groupKey}
          className="flex flex-col gap-3 rounded-xl border border-cyan/30 bg-cyan-soft/50 px-4 py-3.5"
        >
          <span className="flex min-w-0 flex-col">
            <span className="truncate font-mono text-[14px] font-semibold text-foreground">
              {primaryName}
            </span>
            {sourcePath && (
              <span className="truncate font-mono text-[12px] text-muted">{sourcePath}</span>
            )}
          </span>
          <p className="text-[13px] leading-relaxed text-foreground/80">{ownedSentence}</p>
          <div className="flex gap-2">
            {groupKey === 'agents_md' && sourcePath && (
              <>
                <Button
                  type="button"
                  variant="outline"
                  data-context-copy-path=""
                  className="h-10 flex-1"
                  onClick={() => void handleCopyPath()}
                >
                  {copied ? (
                    <Check className="size-4 text-mint-ink" aria-hidden="true" />
                  ) : (
                    <Copy className="size-4" aria-hidden="true" />
                  )}
                  {copied
                    ? t('settings.experimental.contextRewrite.pathCopied')
                    : t('settings.experimental.contextRewrite.copyPath')}
                </Button>
                {canOpenFile && (
                  <Button
                    type="button"
                    variant="accent"
                    data-context-open-file=""
                    className="h-10 flex-1"
                    onClick={() => onOpenFile(sourcePath)}
                  >
                    <ExternalLink className="size-4" aria-hidden="true" />
                    {t('settings.experimental.contextRewrite.openFile')}
                  </Button>
                )}
              </>
            )}
            {groupKey === 'skills' && (
              <Button asChild variant="accent" className="h-10 flex-1">
                <Link to="/skills" onClick={onClose}>
                  <ExternalLink className="size-4" aria-hidden="true" />
                  {t('settings.experimental.contextRewrite.openSkillsPage')}
                </Link>
              </Button>
            )}
            {groupKey === 'mcp' && (
              <Button asChild variant="accent" className="h-10 flex-1">
                <Link to="/skills?tab=mcp" onClick={onClose}>
                  <ExternalLink className="size-4" aria-hidden="true" />
                  {t('settings.experimental.contextRewrite.openMcpPage')}
                </Link>
              </Button>
            )}
            {groupKey === 'custom' && (
              <Button asChild variant="accent" className="h-10 flex-1">
                <Link to="/agents" onClick={onClose}>
                  <ExternalLink className="size-4" aria-hidden="true" />
                  {t('settings.experimental.contextRewrite.openAgentsPage')}
                </Link>
              </Button>
            )}
          </div>
          {openFileError && (
            <p role="alert" className="text-[12px] text-destructive-ink">
              {openFileError}
            </p>
          )}
        </div>
      )}

      {loading ? (
        <div className="flex items-center justify-center gap-2 py-8 text-[13px] text-muted">
          <Loader2 className="size-4 animate-spin" aria-hidden="true" />
          <span>{t('settings.experimental.contextRewrite.loadingDetail')}</span>
        </div>
      ) : errorMessage ? (
        <div className="flex flex-col items-center gap-2.5 rounded-xl border border-edge bg-surface p-6 text-center">
          <AlertCircle className="size-5 text-destructive-ink" aria-hidden="true" />
          <p className="text-[13px] text-foreground">{errorMessage}</p>
          <Button type="button" variant="outline" size="xs" onClick={onRetry}>
            <RefreshCw className="size-3.5" aria-hidden="true" />
            {t('settings.experimental.contextRewrite.refresh')}
          </Button>
        </div>
      ) : (
        <div className="relative overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
          <span
            aria-hidden="true"
            className="absolute inset-y-0 left-0 w-1 bg-gradient-to-b from-cyan/70 to-mint/60"
          />
          <div className="whitespace-pre-wrap break-words py-3.5 pl-5 pr-4 text-[14.5px] leading-[1.8] text-foreground">
            {text}
          </div>
        </div>
      )}
    </PhoneSheet>
  );
};

// ── Detail Loading & Error Sheets (Mobile) ───────────────────────────────────

export const PhoneDetailLoadingSheet: React.FC<{ onClose: () => void }> = ({ onClose }) => {
  const { t } = useTranslation();
  return (
    <PhoneSheet
      onClose={onClose}
      title={
        <span className="text-[14px] text-muted">
          {t('settings.experimental.contextRewrite.loadingDetail')}
        </span>
      }
    >
      <div className="flex items-center justify-center gap-2 py-10 text-[13px] text-muted">
        <Loader2 className="size-4 animate-spin" aria-hidden="true" />
        <span>{t('settings.experimental.contextRewrite.loadingDetail')}</span>
      </div>
    </PhoneSheet>
  );
};

export const PhoneDetailErrorSheet: React.FC<{
  message: string;
  onRetry: () => void;
  onClose: () => void;
}> = ({ message, onRetry, onClose }) => {
  const { t } = useTranslation();
  return (
    <PhoneSheet
      onClose={onClose}
      title={
        <span className="text-[14px] text-muted">{t('common.back')}</span>
      }
    >
      <div className="flex flex-col items-center justify-center gap-3 py-8 text-center">
        <AlertCircle className="size-5 text-destructive-ink" aria-hidden="true" />
        <p className="text-[13px] text-foreground">{message}</p>
        <Button type="button" variant="outline" size="sm" onClick={onRetry}>
          <RefreshCw className="size-3.5" aria-hidden="true" />
          {t('settings.experimental.contextRewrite.refresh')}
        </Button>
      </div>
    </PhoneSheet>
  );
};
