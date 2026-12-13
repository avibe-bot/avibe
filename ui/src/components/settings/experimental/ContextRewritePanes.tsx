// Right-hand (desktop) and full-screen (phone) detail/edit/locked/insert panes
// for Settings › Experimental › Context rewrite.
// Matches the nodded desktop frames (ui/design: settings/context-rewrite-desktop/*).
import React, { useState } from 'react';
import clsx from 'clsx';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  AlertCircle,
  ArrowLeft,
  Bot,
  Check,
  Copy,
  ExternalLink,
  FileText,
  Image as ImageIcon,
  Info,
  Link2,
  Loader2,
  Lock,
  Plug,
  Plus,
  RefreshCw,
  RotateCcw,
  Sparkles,
  Trash2,
} from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { SegmentedRadio } from '@/components/ui/segmented';
import { Textarea } from '@/components/ui/textarea';
import { copyTextToClipboard } from '@/lib/utils';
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
import { ContextChangeBadge } from './ContextRewriteMeter';
import { CTX_GLASS_CARD, CTX_ROLE_TONE } from './contextRewriteStyles';
import { SourceFilterDiffView } from './SourceFilterDiffView';

const NeighbourRow: React.FC<{ row: ProjectedRow | null; position: 'before' | 'after' }> = ({
  row,
  position,
}) => {
  const { t } = useTranslation();
  if (!row) return null;
  const kind = row.kind === 'insert' ? row.insert.role : row.block.kind;
  const tone = CTX_ROLE_TONE[kind];
  const toolName = row.kind === 'block' && row.block.kind === 'tool' ? row.block.tools?.[0] : undefined;
  return (
    <div
      className={clsx(
        'flex items-center gap-2.5 px-1 text-[12px] text-muted',
        position === 'before' ? 'pb-1' : 'pt-1',
      )}
    >
      <span
        aria-hidden="true"
        className={clsx('h-4 w-[3px] shrink-0 rounded-full opacity-50', tone.rail)}
      />
      <span className={clsx('shrink-0 font-semibold opacity-80', tone.text)}>
        {kind === 'tool' && toolName ? toolName : formatBlockRoleLabel(kind, t)}
      </span>
      <span className={clsx('truncate opacity-80', row.change === 'deleted' && 'line-through')}>
        {row.preview || t('settings.experimental.contextRewrite.emptyPreview')}
      </span>
      {row.change && (
        <span className="shrink-0 opacity-80">
          <ContextChangeBadge change={row.change} />
        </span>
      )}
    </div>
  );
};

const PaneHead: React.FC<{
  onBack?: () => void;
  left: React.ReactNode;
  right?: React.ReactNode;
}> = ({ onBack, left, right }) => {
  const { t } = useTranslation();
  return (
    <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-3 md:px-6">
      <div className="flex min-w-0 items-center gap-2">
        {onBack && (
          <Button
            type="button"
            variant="ghost"
            size="icon"
            aria-label={t('common.back')}
            className="size-7 shrink-0"
            onClick={onBack}
          >
            <ArrowLeft className="size-4" aria-hidden="true" />
          </Button>
        )}
        {left}
      </div>
      {right && <div className="flex shrink-0 items-center gap-1">{right}</div>}
    </div>
  );
};

const PaneFoot: React.FC<{ hint?: React.ReactNode; children?: React.ReactNode }> = ({
  hint,
  children,
}) => {
  if (!hint && !children) return null;
  return (
    <div className="mt-auto flex shrink-0 flex-wrap items-center justify-between gap-3 border-t border-border px-4 py-3 md:px-6">
      <span className="min-w-0 text-[12px] leading-relaxed text-muted">{hint}</span>
      {children && <div className="flex shrink-0 items-center gap-2">{children}</div>}
    </div>
  );
};

const SubLabel: React.FC<{
  tone?: 'mint' | 'muted' | 'violet';
  children: React.ReactNode;
  aside?: React.ReactNode;
}> = ({ tone = 'muted', children, aside }) => (
  <div className="flex items-center justify-between gap-3">
    <span
      className={clsx(
        'text-[12px] font-semibold',
        tone === 'mint' && 'text-mint-ink',
        tone === 'violet' && 'text-violet-ink',
        tone === 'muted' && 'text-foreground/70',
      )}
    >
      {children}
    </span>
    {aside}
  </div>
);

function formatCallArguments(args: unknown): string {
  if (typeof args === 'string') return args;
  try {
    return JSON.stringify(args ?? {}, null, 2);
  } catch {
    return String(args ?? '');
  }
}

export const ContextLoadingPane: React.FC<{ onBack?: () => void }> = ({ onBack }) => {
  const { t } = useTranslation();
  return (
    <section className={clsx(CTX_GLASS_CARD, 'flex min-h-[260px] flex-1 flex-col overflow-hidden')}>
      {onBack && <PaneHead onBack={onBack} left={<span className="text-[13px] text-muted">{t('settings.experimental.contextRewrite.loadingDetail')}</span>} />}
      <div className="flex flex-1 items-center justify-center gap-2 p-8 text-[13px] text-muted">
        <Loader2 className="size-4 animate-spin" aria-hidden="true" />
        <span>{t('settings.experimental.contextRewrite.loadingDetail')}</span>
      </div>
    </section>
  );
};

export const ContextErrorPane: React.FC<{
  message: string;
  onRetry: () => void;
  onBack?: () => void;
}> = ({ message, onRetry, onBack }) => {
  const { t } = useTranslation();
  return (
    <section className={clsx(CTX_GLASS_CARD, 'flex min-h-[260px] flex-1 flex-col overflow-hidden')}>
      {onBack && (
        <PaneHead
          onBack={onBack}
          left={
            <span className="text-[13px] text-muted">
              {t('common.back')}
            </span>
          }
        />
      )}
      <div className="flex flex-1 flex-col items-center justify-center gap-3 p-8 text-center">
        <AlertCircle className="size-5 text-destructive-ink" aria-hidden="true" />
        <p className="text-[13px] text-foreground">{message}</p>
        <Button type="button" variant="outline" size="xs" onClick={onRetry}>
          <RefreshCw className="size-3.5" aria-hidden="true" />
          {t('settings.experimental.contextRewrite.refresh')}
        </Button>
      </div>
    </section>
  );
};

export const ContextEmptyPane: React.FC = () => {
  const { t } = useTranslation();
  return (
    <section className={clsx(CTX_GLASS_CARD, 'flex min-h-[260px] flex-1 flex-col items-center justify-center p-8 text-center text-[13px] text-muted')}>
      {t('settings.experimental.contextRewrite.selectBlockHint')}
    </section>
  );
};

export interface ContextEditPaneProps {
  block: ContextRewriteBlock;
  parts: readonly ContextRewritePart[];
  partEdits: Readonly<Record<number, string>>;
  deleted: boolean;
  readOnly: boolean;
  prev: ProjectedRow | null;
  next: ProjectedRow | null;
  costHint: string;
  onEditPart: (partIndex: number, nextText: string, originalText: string) => void;
  onToggleDelete: () => void;
  onStartInsertAfter: () => void;
  onBack?: () => void;
}

export const ContextEditPane: React.FC<ContextEditPaneProps> = ({
  block,
  parts,
  partEdits,
  deleted,
  readOnly,
  prev,
  next,
  costHint,
  onEditPart,
  onToggleDelete,
  onStartInsertAfter,
  onBack,
}) => {
  const { t, i18n } = useTranslation();
  const edited = !deleted && Object.keys(partEdits).length > 0;
  const badgeVariant =
    block.kind === 'user' ? 'success' : block.kind === 'assistant' ? 'info' : 'warning';
  const tokensLabel = formatContextTokens(block.estimated_tokens, t, i18n.language);

  return (
    <section
      data-context-edit-pane={block.id}
      className={clsx(CTX_GLASS_CARD, 'flex min-h-0 flex-1 flex-col overflow-hidden')}
    >
      <PaneHead
        onBack={onBack}
        left={(
          <>
            <Badge variant={badgeVariant}>{formatBlockHeadingLabel(block.kind, t)}</Badge>
            {deleted ? (
              <ContextChangeBadge change="deleted" />
            ) : edited ? (
              <ContextChangeBadge change="edited" />
            ) : null}
            <span className="text-[12px] tabular-nums text-muted">{tokensLabel}</span>
          </>
        )}
        right={!readOnly ? (
          <>
            <Button
              type="button"
              variant="ghost"
              size="xs"
              data-context-insert-after=""
              className="text-muted hover:text-foreground"
              onClick={onStartInsertAfter}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              {t('settings.experimental.contextRewrite.insertAfterAction')}
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="xs"
              data-context-delete-block=""
              className={deleted ? 'text-mint-ink hover:bg-mint-soft/70' : 'text-destructive-ink hover:bg-destructive/10'}
              onClick={onToggleDelete}
            >
              {deleted ? (
                <>
                  <RotateCcw className="size-3.5" aria-hidden="true" />
                  {t('settings.experimental.contextRewrite.undoDeleteBlock')}
                </>
              ) : (
                <>
                  <Trash2 className="size-3.5" aria-hidden="true" />
                  {t('settings.experimental.contextRewrite.deleteBlock')}
                </>
              )}
            </Button>
          </>
        ) : undefined}
      />

      <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-4 py-4 md:px-6">
        <div className="flex flex-col">
          <NeighbourRow row={prev} position="before" />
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
              const attachmentSuffix = part.edit_text !== undefined
                ? part.text.slice(part.edit_text.length).trim()
                : '';
              const currentText = partEdits[index] ?? originalText;
              const canEdit = !readOnly && !deleted && part.editable;

              return (
                <div
                  key={index}
                  className={clsx(
                    'flex flex-col gap-1.5 rounded-xl border p-1',
                    canEdit
                      ? 'border-mint/50 bg-surface shadow-decor-sm-mint'
                      : 'border-edge bg-surface/70',
                    deleted && 'opacity-60',
                  )}
                >
                  <div className="px-3 pt-2">
                    <SubLabel
                      tone={canEdit ? 'mint' : 'muted'}
                      aside={(
                        <span className="font-mono text-[11px] text-muted">
                          {t('settings.experimental.contextRewrite.charCount', {
                            count: currentText.length,
                          })}
                        </span>
                      )}
                    >
                      {canEdit
                        ? t('settings.experimental.contextRewrite.editFieldLabel')
                        : t('settings.experimental.contextRewrite.readOnlyFieldLabel')}
                    </SubLabel>
                  </div>
                  <Textarea
                    value={currentText}
                    readOnly={!canEdit}
                    aria-label={t('settings.experimental.contextRewrite.editFieldAriaLabel')}
                    onChange={(event) => onEditPart(index, event.target.value, originalText)}
                    className="min-h-[132px] resize-y border-0 bg-transparent px-3 py-1.5 text-[14px] leading-[1.75] shadow-none focus-visible:ring-0"
                  />
                  {attachmentSuffix && (
                    <div className="border-t border-border bg-surface-wash/60 px-3 py-2 font-mono text-[11.5px] text-muted">
                      {t('settings.experimental.contextRewrite.attachmentSuffixProtected')}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
          <NeighbourRow row={next} position="after" />
        </div>

        {!deleted && parts.map((part, index) => {
          if (part.type !== 'text') return null;
          const originalText = part.edit_text ?? part.text;
          const currentText = partEdits[index] ?? originalText;
          if (currentText === originalText) return null;
          return (
            <div key={`diff-${index}`} className="flex flex-col gap-2">
              <SubLabel
                aside={(
                  <span className="font-mono text-[11px] text-muted">
                    {t('settings.experimental.contextRewrite.charDelta', {
                      before: originalText.length,
                      after: currentText.length,
                    })}
                  </span>
                )}
              >
                {t('settings.experimental.contextRewrite.diffHeading')}
              </SubLabel>
              <SourceFilterDiffView
                beforeText={originalText}
                afterText={currentText}
                mode="unified"
                compact
              />
            </div>
          );
        })}

        {block.kind === 'assistant' && (
          <p className="flex items-start gap-2 text-[12px] leading-relaxed text-muted">
            <Info className="mt-0.5 size-3.5 shrink-0 text-cyan-ink" aria-hidden="true" />
            <span>{t('settings.experimental.contextRewrite.assistantReasoningNote')}</span>
          </p>
        )}
      </div>

      <PaneFoot hint={costHint} />
    </section>
  );
};

export interface ContextInsertEditPaneProps {
  insert: PendingInsert;
  readOnly: boolean;
  prev: ProjectedRow | null;
  next: ProjectedRow | null;
  costHint: string;
  onChangeText: (text: string) => void;
  onRemove: () => void;
  onStartInsertAfter: () => void;
  onBack?: () => void;
}

export const ContextInsertEditPane: React.FC<ContextInsertEditPaneProps> = ({
  insert,
  readOnly,
  prev,
  next,
  costHint,
  onChangeText,
  onRemove,
  onStartInsertAfter,
  onBack,
}) => {
  const { t } = useTranslation();
  return (
    <section
      data-context-insert-edit-pane={insert.tempId}
      className={clsx(CTX_GLASS_CARD, 'flex min-h-0 flex-1 flex-col overflow-hidden')}
    >
      <PaneHead
        onBack={onBack}
        left={(
          <>
            <Badge variant={insert.role === 'user' ? 'success' : 'info'}>
              {formatBlockHeadingLabel(insert.role, t)}
            </Badge>
            <ContextChangeBadge change="inserted" />
          </>
        )}
        right={!readOnly ? (
          <>
            <Button
              type="button"
              variant="ghost"
              size="xs"
              className="text-muted hover:text-foreground"
              onClick={onStartInsertAfter}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              {t('settings.experimental.contextRewrite.insertAfterAction')}
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="xs"
              className="text-destructive-ink hover:bg-destructive/10"
              onClick={onRemove}
            >
              <Trash2 className="size-3.5" aria-hidden="true" />
              {t('settings.experimental.contextRewrite.removeInserted')}
            </Button>
          </>
        ) : undefined}
      />

      <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-4 py-4 md:px-6">
        <div className="flex flex-col">
          <NeighbourRow row={prev} position="before" />
          <div className="flex flex-col gap-1.5 rounded-xl border border-dashed border-mint/70 bg-mint-soft/30 p-1 shadow-decor-sm-mint">
            <div className="px-3 pt-2">
              <SubLabel
                tone="mint"
                aside={(
                  <span className="font-mono text-[11px] text-muted">
                    {t('settings.experimental.contextRewrite.charCount', {
                      count: insert.text.length,
                    })}
                  </span>
                )}
              >
                {t('settings.experimental.contextRewrite.insertBodyLabel')}
              </SubLabel>
            </div>
            <Textarea
              value={insert.text}
              readOnly={readOnly}
              aria-label={t('settings.experimental.contextRewrite.insertBodyAriaLabel')}
              onChange={(event) => onChangeText(event.target.value)}
              className="min-h-[150px] resize-y border-0 bg-transparent px-3 py-1.5 text-[14px] leading-[1.75] shadow-none focus-visible:ring-0"
            />
          </div>
          <NeighbourRow row={next} position="after" />
        </div>
      </div>

      <PaneFoot hint={costHint} />
    </section>
  );
};

export interface ContextToolPairPaneProps {
  block: ContextRewriteBlock;
  parts: readonly ContextRewritePart[];
  partEdits: Readonly<Record<number, string>>;
  deleted: boolean;
  readOnly: boolean;
  costHint: string;
  onEditPart: (partIndex: number, nextText: string, originalText: string) => void;
  onToggleDelete: () => void;
  onStartInsertAfter: () => void;
  onBack?: () => void;
}

export const ContextToolPairPane: React.FC<ContextToolPairPaneProps> = ({
  block,
  parts,
  partEdits,
  deleted,
  readOnly,
  costHint,
  onEditPart,
  onToggleDelete,
  onStartInsertAfter,
  onBack,
}) => {
  const { t, i18n } = useTranslation();
  const toolName = block.tools?.[0] || t('settings.experimental.contextRewrite.roleToolPair');
  const tokensLabel = formatContextTokens(block.estimated_tokens, t, i18n.language);
  const edited = !deleted && Object.keys(partEdits).length > 0;
  const callParts = parts.filter((part) => part.type === 'call' || part.type === 'hosted');

  return (
    <section
      data-context-tool-pane={block.id}
      className={clsx(CTX_GLASS_CARD, 'flex min-h-0 flex-1 flex-col overflow-hidden')}
    >
      <PaneHead
        onBack={onBack}
        left={(
          <>
            <span className="grid size-8 shrink-0 place-items-center rounded-lg bg-violet-soft text-violet-ink shadow-decor-sm-violet">
              <Link2 className="size-4" aria-hidden="true" />
            </span>
            <span className="text-[12px] font-semibold text-violet-ink">
              {t('settings.experimental.contextRewrite.roleToolPair')}
            </span>
            <span className="font-mono text-[14px] font-semibold text-foreground">{toolName}</span>
            {deleted ? (
              <ContextChangeBadge change="deleted" />
            ) : edited ? (
              <ContextChangeBadge change="edited" />
            ) : null}
            <span className="text-[12px] tabular-nums text-muted">{tokensLabel}</span>
          </>
        )}
        right={!readOnly ? (
          <>
            <Button
              type="button"
              variant="ghost"
              size="xs"
              data-context-insert-after=""
              className="text-muted hover:text-foreground"
              onClick={onStartInsertAfter}
            >
              <Plus className="size-3.5" aria-hidden="true" />
              {t('settings.experimental.contextRewrite.insertAfterAction')}
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="xs"
              data-context-delete-block=""
              className={deleted ? 'text-mint-ink hover:bg-mint-soft/70' : 'text-destructive-ink hover:bg-destructive/10'}
              onClick={onToggleDelete}
            >
              {deleted ? (
                <>
                  <RotateCcw className="size-3.5" aria-hidden="true" />
                  {t('settings.experimental.contextRewrite.undoDeleteBlock')}
                </>
              ) : (
                <>
                  <Trash2 className="size-3.5" aria-hidden="true" />
                  {t('settings.experimental.contextRewrite.deleteToolPair')}
                </>
              )}
            </Button>
          </>
        ) : undefined}
      />

      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto px-4 py-4 md:px-6">
        <p className="mb-3 flex items-center gap-2 text-[12px] text-violet-ink">
          <Link2 className="size-3.5 shrink-0" aria-hidden="true" />
          <span>{t('settings.experimental.contextRewrite.toolPairBindNote')}</span>
        </p>

        <div className={clsx('relative flex flex-col', deleted && 'opacity-60')}>
          <div className="overflow-hidden rounded-xl border border-violet/25 bg-violet-soft/40">
            <div className="flex items-center justify-between px-4 pt-2.5">
              <SubLabel tone="violet">
                {t('settings.experimental.contextRewrite.toolCallReadOnlyTitle')}
              </SubLabel>
              <span className="inline-flex items-center gap-1 text-[11px] text-muted">
                <Lock className="size-3" aria-hidden="true" />
                {t('settings.experimental.contextRewrite.notEditable')}
              </span>
            </div>
            <div className="flex flex-col gap-2 px-4 pb-3 pt-2">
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
                  {part.type === 'call' && (
                    <pre className="overflow-x-auto whitespace-pre-wrap break-words font-mono text-[11.5px] leading-relaxed text-muted">
                      {formatCallArguments(part.arguments)}
                    </pre>
                  )}
                </div>
              ))}
            </div>
          </div>

          <span
            aria-hidden="true"
            className="ml-8 h-4 w-px border-l-2 border-dashed border-violet/40"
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
                    <div className="px-3 pt-2">
                      <SubLabel tone={canEdit ? 'mint' : 'muted'}>
                        {isResult
                          ? t('settings.experimental.contextRewrite.toolResultEditableTitle')
                          : t('settings.experimental.contextRewrite.toolAssistantTextTitle')}
                      </SubLabel>
                    </div>
                    <Textarea
                      value={currentText}
                      readOnly={!canEdit}
                      aria-label={t('settings.experimental.contextRewrite.toolResultAriaLabel')}
                      onChange={(event) => onEditPart(index, event.target.value, originalText)}
                      className="min-h-[150px] resize-y border-0 bg-transparent px-3 py-1.5 text-[13.5px] leading-[1.7] shadow-none focus-visible:ring-0"
                    />
                  </div>
                  {partChanged && !deleted && (
                    <div className="flex flex-col gap-2">
                      <SubLabel
                        aside={(
                          <span className="font-mono text-[11px] text-muted">
                            {t('settings.experimental.contextRewrite.charDelta', {
                              before: originalText.length,
                              after: currentText.length,
                            })}
                          </span>
                        )}
                      >
                        {t('settings.experimental.contextRewrite.diffHeading')}
                      </SubLabel>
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
      </div>

      <PaneFoot hint={costHint} />
    </section>
  );
};

const OWNED_SOURCE_ICON: Record<Exclude<SystemGroupKey, 'builtin'>, React.ComponentType<{ className?: string }>> = {
  agents_md: FileText,
  skills: Sparkles,
  mcp: Plug,
  custom: Bot,
};

function fileBasename(filePath: string): string {
  const normalized = filePath.replace(/\\/g, '/');
  const last = normalized.split('/').pop();
  return last || filePath;
}

export interface ContextLockedPaneProps {
  block: ContextRewriteBlock;
  text: string;
  canOpenFile?: boolean;
  onOpenFile?: (path: string) => void;
  openFileError?: string | null;
  onBack?: () => void;
}

export const ContextLockedPane: React.FC<ContextLockedPaneProps> = ({
  block,
  text,
  canOpenFile = false,
  onOpenFile,
  openFileError = null,
  onBack,
}) => {
  const { t, i18n } = useTranslation();
  const [copiedPath, setCopiedPath] = useState(false);
  const groupKey = classifySystemBlock(block);
  const isBuiltin = groupKey === 'builtin';
  const tokensLabel = formatContextTokens(block.estimated_tokens, t, i18n.language);

  const handleCopyPath = async () => {
    if (!block.source_path) return;
    if (await copyTextToClipboard(block.source_path)) {
      setCopiedPath(true);
      window.setTimeout(() => setCopiedPath(false), 1800);
    }
  };

  if (isBuiltin) {
    const title = block.label || formatSystemGroupLabel(groupKey, t);
    // Built-in blocks never expose internal repository file paths.
    return (
      <section
        data-context-locked-pane={block.id}
        className={clsx(CTX_GLASS_CARD, 'flex min-h-0 flex-1 flex-col overflow-hidden')}
      >
        <PaneHead
          onBack={onBack}
          left={(
            <>
              <span className="grid size-8 shrink-0 place-items-center rounded-lg bg-mint-soft text-mint-ink shadow-decor-sm-mint">
                <Lock className="size-4" aria-hidden="true" />
              </span>
              <span className="flex min-w-0 flex-col">
                <span className="flex items-center gap-2">
                  <span className="truncate text-[15px] font-semibold text-foreground">{title}</span>
                  <Badge variant="info" className="py-0">
                    {t('settings.experimental.contextRewrite.badgeReadOnly')}
                  </Badge>
                </span>
                <span className="truncate font-mono text-[11px] text-muted">
                  {t('settings.experimental.contextRewrite.sourceBuiltin')}
                </span>
              </span>
            </>
          )}
          right={<span className="text-[12px] tabular-nums text-muted">{tokensLabel}</span>}
        />

        <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-4 py-5 md:px-6">
          <p className="flex items-start gap-2.5 rounded-lg border border-cyan/25 bg-cyan-soft/60 px-4 py-2.5 text-[12.5px] leading-relaxed text-foreground/80">
            <Info className="mt-0.5 size-4 shrink-0 text-cyan-ink" aria-hidden="true" />
            <span>{t('settings.experimental.contextRewrite.builtinLockedBanner')}</span>
          </p>

          <div className="relative overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
            <span
              aria-hidden="true"
              className="absolute inset-y-0 left-0 w-1 bg-gradient-to-b from-mint/70 to-cyan/60"
            />
            <pre className="overflow-x-auto whitespace-pre-wrap break-words py-4 pl-6 pr-5 font-mono text-[13px] leading-[1.75] text-foreground">
              {text}
            </pre>
          </div>
        </div>
      </section>
    );
  }

  // Owned system block: matches settings/context-rewrite-desktop/system-owned (CtxOwnedPane).
  const Icon = OWNED_SOURCE_ICON[groupKey];
  const groupTitle = formatSystemGroupLabel(groupKey, t);
  const pointerName =
    groupKey === 'agents_md' && block.source_path
      ? fileBasename(block.source_path)
      : block.label || groupTitle;
  const pointerSentence =
    groupKey === 'agents_md'
      ? block.global_file
        ? t('settings.experimental.contextRewrite.ownedPointerGlobalFile')
        : t('settings.experimental.contextRewrite.ownedPointerFile')
      : groupKey === 'skills'
        ? t('settings.experimental.contextRewrite.ownedPointerSkills')
        : groupKey === 'mcp'
          ? t('settings.experimental.contextRewrite.ownedPointerMcp')
          : t('settings.experimental.contextRewrite.ownedPointerAgent');

  return (
    <section
      data-context-locked-pane={block.id}
      data-context-owned-pane={groupKey}
      className={clsx(CTX_GLASS_CARD, 'flex min-h-0 flex-1 flex-col overflow-hidden')}
    >
      <PaneHead
        onBack={onBack}
        left={(
          <>
            <span className="grid size-8 shrink-0 place-items-center rounded-lg bg-cyan-soft text-cyan-ink shadow-decor-sm-cyan">
              <Icon className="size-4" aria-hidden="true" />
            </span>
            <span className="truncate text-[15px] font-semibold text-foreground">{groupTitle}</span>
            <Badge variant="info" className="py-0">
              <Lock className="size-2.5" aria-hidden="true" />
              {t('settings.experimental.contextRewrite.badgeReadOnly')}
            </Badge>
          </>
        )}
        right={<span className="text-[12px] tabular-nums text-muted">{tokensLabel}</span>}
      />

      <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-4 py-5 md:px-6">
        <div
          data-context-owned-pointer={groupKey}
          className="flex flex-col gap-3 rounded-xl border border-cyan/30 bg-cyan-soft/50 px-4 py-3.5"
        >
          <div className="flex flex-wrap items-center gap-3">
            <span className="grid size-9 shrink-0 place-items-center rounded-lg border border-cyan/30 bg-surface text-cyan-ink shadow-elevation-0">
              <Icon className="size-4" aria-hidden="true" />
            </span>
            <span className="flex min-w-0 flex-1 flex-col">
              <span className="truncate font-mono text-[13.5px] font-semibold text-foreground">
                {pointerName}
              </span>
              {groupKey === 'agents_md' && block.source_path && (
                <span className="truncate font-mono text-[11.5px] text-muted">
                  {block.source_path}
                </span>
              )}
            </span>
            <span className="flex shrink-0 items-center gap-1.5">
              {groupKey === 'agents_md' && block.source_path && (
                <>
                  <Button
                    type="button"
                    variant="outline"
                    size="xs"
                    data-context-copy-path=""
                    onClick={() => void handleCopyPath()}
                  >
                    {copiedPath ? (
                      <Check className="size-3.5 text-mint-ink" aria-hidden="true" />
                    ) : (
                      <Copy className="size-3.5" aria-hidden="true" />
                    )}
                    {copiedPath
                      ? t('settings.experimental.contextRewrite.pathCopied')
                      : t('settings.experimental.contextRewrite.copyPath')}
                  </Button>
                  {canOpenFile && onOpenFile && (
                    <Button
                      type="button"
                      variant="accent"
                      size="xs"
                      data-context-open-file=""
                      onClick={() => onOpenFile(block.source_path!)}
                    >
                      <ExternalLink className="size-3.5" aria-hidden="true" />
                      {t('settings.experimental.contextRewrite.openFile')}
                    </Button>
                  )}
                </>
              )}
              {groupKey === 'skills' && (
                <Button asChild variant="accent" size="xs">
                  <Link to="/skills">
                    <ExternalLink className="size-3.5" aria-hidden="true" />
                    {t('settings.experimental.contextRewrite.openSkillsPage')}
                  </Link>
                </Button>
              )}
              {groupKey === 'mcp' && (
                <Button asChild variant="accent" size="xs">
                  <Link to="/skills?tab=mcp">
                    <ExternalLink className="size-3.5" aria-hidden="true" />
                    {t('settings.experimental.contextRewrite.openMcpPage')}
                  </Link>
                </Button>
              )}
              {groupKey === 'custom' && (
                <Button asChild variant="accent" size="xs">
                  <Link to="/agents">
                    <ExternalLink className="size-3.5" aria-hidden="true" />
                    {t('settings.experimental.contextRewrite.openAgentsPage')}
                  </Link>
                </Button>
              )}
            </span>
          </div>
          <p className="text-[12.5px] leading-relaxed text-foreground/80">{pointerSentence}</p>
          {openFileError && (
            <p role="alert" className="text-[12px] text-destructive-ink">
              {openFileError}
            </p>
          )}
        </div>

        <div className="relative overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
          <span
            aria-hidden="true"
            className="absolute inset-y-0 left-0 w-1 bg-gradient-to-b from-cyan/70 to-mint/60"
          />
          <div className="whitespace-pre-wrap break-words py-4 pl-6 pr-5 text-[14px] leading-[1.8] text-foreground">
            {text}
          </div>
        </div>
      </div>
    </section>
  );
};

export interface ContextInsertPaneProps {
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
  onBack?: () => void;
}

export const ContextInsertPane: React.FC<ContextInsertPaneProps> = ({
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
  onBack,
}) => {
  const { t } = useTranslation();
  const effectiveRole: 'user' | 'assistant' = firstPosition ? 'user' : role;
  return (
    <section
      data-context-insert-pane=""
      className={clsx(CTX_GLASS_CARD, 'flex min-h-0 flex-1 flex-col overflow-hidden')}
    >
      <PaneHead
        onBack={onBack}
        left={(
          <>
            <Badge variant="success">
              <Plus className="size-3" aria-hidden="true" />
              {t('settings.experimental.contextRewrite.insertTitle')}
            </Badge>
            <span className="truncate text-[14px] font-semibold text-foreground">
              {t('settings.experimental.contextRewrite.insertAfterHeading', { label: afterLabel })}
            </span>
          </>
        )}
      />

      <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-4 py-4 md:px-6">
        <div className="flex flex-wrap items-center gap-3">
          <span className="text-[12px] font-semibold text-foreground/70">
            {t('settings.experimental.contextRewrite.insertRoleLabel')}
          </span>
          <SegmentedRadio<'user' | 'assistant'>
            value={effectiveRole}
            onChange={onRoleChange}
            ariaLabel={t('settings.experimental.contextRewrite.insertRoleLabel')}
            className="w-56"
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
            <span className="text-[12px] text-muted">
              {t('settings.experimental.contextRewrite.firstMustBeUserHint')}
            </span>
          )}
        </div>

        <div className="flex flex-col">
          <NeighbourRow row={prev} position="before" />
          <div className="flex flex-col gap-1 rounded-xl border border-dashed border-mint/70 bg-mint-soft/30 p-1 shadow-decor-sm-mint">
            <div className="px-3 pt-2">
              <SubLabel tone="mint">
                {t('settings.experimental.contextRewrite.insertBodyLabel')}
              </SubLabel>
            </div>
            <Textarea
              value={text}
              placeholder={t('settings.experimental.contextRewrite.insertBodyPlaceholder')}
              aria-label={t('settings.experimental.contextRewrite.insertBodyAriaLabel')}
              onChange={(event) => onTextChange(event.target.value)}
              className="min-h-[150px] resize-y border-0 bg-transparent px-3 py-1.5 text-[14px] leading-[1.75] shadow-none focus-visible:ring-0"
            />
          </div>
          <NeighbourRow row={next} position="after" />
        </div>
      </div>

      <PaneFoot>
        <Button type="button" variant="ghost" size="sm" onClick={onCancel}>
          {t('common.cancel')}
        </Button>
        <Button
          type="button"
          variant="default"
          size="sm"
          data-context-insert-submit=""
          disabled={!text.trim()}
          onClick={onAdd}
        >
          {t('settings.experimental.contextRewrite.insertConfirm')}
        </Button>
      </PaneFoot>
    </section>
  );
};
