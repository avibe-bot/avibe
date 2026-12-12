// Proposed UI kit for Information cocoon Part 3 (上下文改写) and Part 4 (存档点).
// Draft Chinese copy inline; pure props-driven views (no handlers, effects, or fetching).
// Built strictly from product tokens (`src/index.css`) and shipped primitives.
import React from 'react';
import {
  ArrowLeft,
  Bot,
  CheckCircle2,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  CircleSlash,
  FileText,
  History,
  Link2,
  Loader2,
  Lock,
  MessageSquare,
  MoreHorizontal,
  Pencil,
  Plus,
  RotateCcw,
  Trash2,
  TriangleAlert,
  X,
} from 'lucide-react';
import clsx from 'clsx';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { SearchBox } from '@/components/ui/search-box';
import { SegmentedRadio } from '@/components/ui/segmented';
import { Textarea } from '@/components/ui/textarea';
import { SettingsPanel } from '@/components/settings/SettingsPrimitives';
import { HostedToolRow } from '@/components/workbench/HostedToolRow';
import type { HostedActivity } from '@/lib/hostedActivity';

const noop = () => {};

/* ============================================================================
 * Part 3 — Context Rewrite (上下文改写)
 * ========================================================================== */

export type ContextSessionCandidate = {
  id: string;
  title: string;
  scopeLabel: string;
  lastActive: string;
  kind: 'project' | 'bot';
  running?: boolean;
  edited?: boolean;
};

export type ContextSessionPickerProps = {
  query: string;
  sessions: readonly ContextSessionCandidate[];
};

/** 1. Choose a Vibey Session to rewrite context (reuses SessionWhitelistPickerDialog look). */
export const ContextSessionPickerPage: React.FC<ContextSessionPickerProps> = ({
  query,
  sessions,
}) => (
  <div className="flex flex-col gap-4">
    <div className="flex items-center justify-between gap-2">
      <button
        type="button"
        onClick={noop}
        className="inline-flex min-h-11 items-center gap-1.5 rounded-lg pr-2 text-[13px] font-medium text-muted hover:text-foreground"
      >
        <ArrowLeft className="size-4" />
        返回
      </button>
      <h1 className="truncate text-[16px] font-bold text-foreground">改写会话上下文</h1>
      <span className="w-12 shrink-0" aria-hidden />
    </div>

    <p className="text-[12.5px] leading-relaxed text-muted">
      选择一个 Vibey 会话查看并修改模型看到的上下文；运行中的会话需等本轮结束。
    </p>

    <SearchBox
      value={query}
      onValueChange={noop}
      placeholder="搜索会话标题或会话 ID…"
      aria-label="搜索会话"
      className="min-h-11"
    />

    <SettingsPanel title="最近活跃的 Vibey 会话">
      <div className="flex flex-col">
        {sessions.map((item) => {
          const disabled = Boolean(item.running);
          return (
            <button
              key={item.id}
              type="button"
              disabled={disabled}
              onClick={noop}
              className={clsx(
                'flex min-h-[68px] w-full items-center gap-3 border-b border-border px-4 py-3 text-left transition-colors last:border-b-0',
                disabled
                  ? 'cursor-not-allowed bg-surface-wash/50 opacity-70'
                  : 'hover:bg-surface-wash',
              )}
            >
              <span className="grid size-8 shrink-0 place-items-center rounded-md border border-edge bg-field text-muted">
                {item.kind === 'bot' ? (
                  <Bot className="size-4 text-cyan-ink" />
                ) : (
                  <MessageSquare className="size-4" />
                )}
              </span>

              <span className="flex min-w-0 flex-1 flex-col gap-1">
                <span className="flex flex-wrap items-center gap-1.5">
                  <span className={clsx('truncate text-[13.5px] font-medium', disabled ? 'text-muted' : 'text-foreground')}>
                    {item.title}
                  </span>
                  {item.kind === 'bot' && (
                    <Badge variant="info" className="px-1.5 py-0 text-[10px]">
                      伙伴
                    </Badge>
                  )}
                  {item.edited && (
                    <Badge variant="warning" className="px-1.5 py-0 text-[10px]">
                      <Pencil className="size-2.5" aria-hidden />
                      上下文已改写
                    </Badge>
                  )}
                  {item.running && (
                    <Badge variant="secondary" className="px-1.5 py-0 text-[10px]">
                      <Loader2 className="size-2.5" aria-hidden />
                      运行中，暂不能改
                    </Badge>
                  )}
                </span>
                <span className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11.5px] text-muted">
                  <span>{item.scopeLabel} · {item.lastActive}</span>
                  <span className="font-mono text-[11px] opacity-85">{item.id}</span>
                </span>
              </span>

              {!disabled && <ChevronRight className="size-4 shrink-0 text-muted" />}
            </button>
          );
        })}
      </div>
    </SettingsPanel>
  </div>
);

export type SystemBlockGroup = {
  id: string;
  label: string;
  count: number;
  locked?: boolean;
  lockedHint?: string;
  collapsed?: boolean;
  blocks?: readonly ContextBlock[];
};

export type ContextBlockKind =
  | 'system'
  | 'summary'
  | 'user'
  | 'assistant'
  | 'tool_pair';

export type ContextPendingState = 'none' | 'edited' | 'deleted' | 'inserted';

export type ContextBlock = {
  id: string;
  kind: ContextBlockKind;
  kindLabel: string;
  preview: string;
  /** For tool_pair: the result preview paired with the call. */
  toolName?: string;
  toolResultPreview?: string;
  tokensLabel: string;
  locked?: boolean;
  /** System block replaced only for this session. */
  sessionReplaced?: boolean;
  /** System block removed for this session (already saved). */
  removed?: boolean;
  /** Pending unsaved state in current edit batch. */
  pending?: ContextPendingState;
  /** Optional expanded before/after snippet on a pending edited row. */
  beforePreview?: string;
  showDiffPreview?: boolean;
};

export type ContextRewritePageProps = {
  sessionTitle: string;
  summaryMeta: string;
  showNotice?: boolean;
  runningBanner?: boolean;
  systemGroups: readonly SystemBlockGroup[];
  conversationBlocks: readonly ContextBlock[];
  /** Pending changes bar at bottom. */
  pendingCount?: number;
  costLine?: string;
  /** Highlight a specific block (e.g., when action sheet is open over it). */
  activeBlockId?: string;
};

const InsertSlot: React.FC<{ disabled?: boolean }> = ({ disabled }) => {
  if (disabled) return null;
  return (
    <button
      type="button"
      onClick={noop}
      aria-label="在此处添加消息"
      className="group flex min-h-11 w-full items-center gap-2 px-1 py-1 text-muted transition-colors hover:text-foreground"
    >
      <span className="h-px flex-1 bg-border/80 transition-colors group-hover:bg-border-strong" />
      <span className="inline-flex items-center gap-1 rounded-full border border-edge bg-surface px-2.5 py-0.5 text-[11px] font-medium text-muted shadow-elevation-0 transition-colors group-hover:border-mint/40 group-hover:text-mint-ink">
        <Plus className="size-3" aria-hidden />
        添加
      </span>
      <span className="h-px flex-1 bg-border/80 transition-colors group-hover:bg-border-strong" />
    </button>
  );
};

const BlockRowCard: React.FC<{
  block: ContextBlock;
  readOnly?: boolean;
  highlighted?: boolean;
}> = ({ block, readOnly = false, highlighted = false }) => {
  const isDeleted = block.pending === 'deleted' || block.removed;
  const isEdited = block.pending === 'edited';
  const isInserted = block.pending === 'inserted';
  const isToolPair = block.kind === 'tool_pair';
  const isSummary = block.kind === 'summary';

  return (
    <div
      className={clsx(
        'flex flex-col rounded-xl border bg-surface px-3.5 py-3 shadow-elevation-0 transition-colors',
        highlighted
          ? 'border-cyan/50 ring-1 ring-cyan/30'
          : isDeleted
            ? 'border-destructive/30 bg-destructive/[0.04] opacity-75'
            : isInserted
              ? 'border-mint/40 bg-mint/[0.05]'
              : isEdited
                ? 'border-gold/40 bg-gold/[0.05]'
                : 'border-edge',
      )}
    >
      <div className="flex items-start gap-2">
        <div className="flex min-w-0 flex-1 flex-col gap-1.5">
          {/* Top metadata row: kind chip + status badges + token size */}
          <div className="flex flex-wrap items-center gap-1.5">
            <span
              className={clsx(
                'inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[11px] font-medium',
                block.kind === 'user'
                  ? 'border-mint/30 bg-mint-soft text-mint-ink'
                  : block.kind === 'assistant'
                    ? 'border-cyan/30 bg-cyan-soft text-cyan-ink'
                    : isToolPair
                      ? 'border-violet/35 bg-violet-soft text-violet-ink'
                      : isSummary
                        ? 'border-gold/35 bg-gold/10 text-gold-ink'
                        : 'border-edge bg-field text-foreground',
              )}
            >
              {isToolPair && <Link2 className="size-3" aria-hidden />}
              {block.locked && <Lock className="size-3" aria-hidden />}
              {block.kindLabel}
            </span>

            {block.sessionReplaced && !isDeleted && (
              <Badge variant="info" className="px-1.5 py-0 text-[10px]">
                <Pencil className="size-2.5" aria-hidden />
                仅此会话替换
              </Badge>
            )}
            {block.removed && (
              <Badge variant="secondary" className="px-1.5 py-0 text-[10px]">
                <CircleSlash className="size-2.5" aria-hidden />
                已移除
              </Badge>
            )}
            {block.pending === 'deleted' && (
              <Badge variant="destructive" className="px-1.5 py-0 text-[10px]">
                <Trash2 className="size-2.5" aria-hidden />
                待删除
              </Badge>
            )}
            {isEdited && (
              <Badge variant="warning" className="px-1.5 py-0 text-[10px]">
                <Pencil className="size-2.5" aria-hidden />
                已改写
              </Badge>
            )}
            {isInserted && (
              <Badge variant="success" className="px-1.5 py-0 text-[10px]">
                <Plus className="size-2.5" aria-hidden />
                新增
              </Badge>
            )}

            <span className="ml-auto shrink-0 text-[11px] tabular-nums text-muted">
              {block.tokensLabel}
            </span>
          </div>

          {/* Body preview */}
          {isToolPair ? (
            <div className="mt-0.5 flex flex-col gap-1.5 border-l-2 border-violet/40 pl-2.5">
              <div className={clsx('flex items-baseline gap-1.5 text-[12px]', isDeleted && 'line-through text-muted')}>
                <span className="shrink-0 font-mono text-[11px] font-semibold text-foreground">
                  {block.toolName}
                </span>
                <span className="min-w-0 truncate text-muted">{block.preview}</span>
              </div>
              {block.toolResultPreview && (
                <p
                  className={clsx(
                    'line-clamp-2 text-[12px] leading-relaxed',
                    isDeleted ? 'line-through text-muted' : 'text-foreground/90',
                  )}
                >
                  {block.toolResultPreview}
                </p>
              )}
              <span className="text-[11px] text-muted">调用与结果绑定 · 删除会同时移除</span>
            </div>
          ) : (
            <p
              className={clsx(
                'line-clamp-2 text-[13px] leading-relaxed',
                isDeleted ? 'line-through text-muted' : 'text-foreground',
              )}
            >
              {block.preview}
            </p>
          )}

          {/* Edited before/after inline toggle */}
          {isEdited && (
            <div className="flex flex-col gap-1.5 pt-0.5">
              {block.showDiffPreview && block.beforePreview && (
                <div className="rounded-lg border border-border bg-field px-2.5 py-2 text-[12px] leading-relaxed">
                  <div className="flex items-start gap-1.5 text-destructive-ink">
                    <span className="font-mono font-bold">−</span>
                    <span className="min-w-0 flex-1 text-muted line-through">{block.beforePreview}</span>
                  </div>
                  <div className="mt-1 flex items-start gap-1.5 text-mint-ink">
                    <span className="font-mono font-bold">+</span>
                    <span className="min-w-0 flex-1 text-foreground">{block.preview}</span>
                  </div>
                </div>
              )}
              <button
                type="button"
                onClick={noop}
                className="inline-flex min-h-11 w-fit items-center gap-1 rounded-md px-1 text-[12px] font-medium text-cyan-ink hover:underline"
              >
                <ChevronDown
                  className={clsx('size-3.5 transition-transform', block.showDiffPreview && 'rotate-180')}
                  aria-hidden
                />
                {block.showDiffPreview ? '收起改前对照' : '查看改前对照'}
              </button>
            </div>
          )}
        </div>

        {/* ⋯ action button (≥44×44) */}
        <button
          type="button"
          disabled={readOnly}
          aria-label="更多操作"
          onClick={noop}
          className={clsx(
            '-mr-1.5 -mt-1 grid size-11 shrink-0 place-items-center rounded-lg text-muted transition-colors',
            readOnly ? 'cursor-not-allowed opacity-40' : 'hover:bg-wash hover:text-foreground',
          )}
        >
          <MoreHorizontal className="size-4" />
        </button>
      </div>
    </div>
  );
};

/** 2 & 7. Context Rewrite main list page (and cost-line / running variants). */
export const ContextRewritePage: React.FC<ContextRewritePageProps> = ({
  sessionTitle,
  summaryMeta,
  showNotice = true,
  runningBanner = false,
  systemGroups,
  conversationBlocks,
  pendingCount = 0,
  costLine,
  activeBlockId,
}) => {
  const hasPending = pendingCount > 0 && !runningBanner;

  return (
    <div className="flex min-h-full flex-col bg-background">
      {/* Sticky page header */}
      <header className="sticky top-0 z-20 flex min-h-[calc(3.5rem+env(safe-area-inset-top))] shrink-0 items-center gap-2 border-b border-border bg-surface px-2.5 pb-2 pt-[calc(0.5rem+env(safe-area-inset-top))]">
        <button
          type="button"
          aria-label="返回"
          onClick={noop}
          className="grid size-11 shrink-0 place-items-center rounded-lg text-muted hover:bg-wash hover:text-foreground"
        >
          <ChevronLeft className="size-5" />
        </button>
        <div className="flex min-w-0 flex-1 flex-col">
          <h1 className="truncate text-[15px] font-bold leading-tight text-foreground">
            {sessionTitle}
          </h1>
          <span className="truncate text-[11.5px] tabular-nums text-muted">{summaryMeta}</span>
        </div>
      </header>

      <main className={clsx('flex flex-1 flex-col gap-3 px-3.5 pt-3', hasPending ? 'pb-44' : 'pb-[calc(1.5rem+env(safe-area-inset-bottom))]')}>
        {/* Running session banner */}
        {runningBanner && (
          <div
            role="alert"
            className="flex items-start gap-2.5 rounded-xl border border-gold/40 bg-gold/10 px-3.5 py-3 text-[12.5px] leading-relaxed text-gold-ink"
          >
            <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
            <span className="flex-1">这个会话正在运行。等这一轮结束再改，或先停止它。</span>
          </div>
        )}

        {/* Top dismissible notice */}
        {showNotice && !runningBanner && (
          <div className="flex items-center gap-2 rounded-xl border border-edge bg-surface pl-3.5 pr-1 py-1 text-[12px] leading-snug text-muted shadow-elevation-0">
            <span className="min-w-0 flex-1 py-2">
              修改后从下一轮起生效，不能撤销；保存时会自动存一个存档点。
            </span>
            <button
              type="button"
              aria-label="关闭提示"
              onClick={noop}
              className="grid size-11 shrink-0 place-items-center rounded-lg text-muted hover:bg-wash hover:text-foreground"
            >
              <X className="size-4" />
            </button>
          </div>
        )}

        {/* Group A: 系统提示词 */}
        <section className="flex flex-col gap-2">
          <div className="sticky top-0 z-10 flex items-center justify-between bg-background/95 py-1 text-[11.5px] font-semibold text-muted backdrop-blur-sm">
            <span>系统提示词</span>
            <span className="font-normal">只影响当前会话</span>
          </div>

          <div className="flex flex-col gap-2">
            {systemGroups.map((group) => {
              if (group.collapsed) {
                return (
                  <button
                    key={group.id}
                    type="button"
                    onClick={noop}
                    className={clsx(
                      'flex min-h-14 w-full items-center gap-3 rounded-xl border border-edge bg-surface px-3.5 py-2.5 text-left shadow-elevation-0 transition-colors hover:bg-surface-wash',
                      group.locked && 'bg-surface/70',
                    )}
                  >
                    <span className="grid size-8 shrink-0 place-items-center rounded-lg border border-edge bg-field text-muted">
                      {group.locked ? <Lock className="size-3.5" /> : <FileText className="size-3.5" />}
                    </span>
                    <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                      <span className="flex items-center gap-2">
                        <span className={clsx('truncate text-[13px] font-medium', group.locked ? 'text-muted' : 'text-foreground')}>
                          {group.label}
                        </span>
                        <span className="shrink-0 text-[11px] tabular-nums text-muted">
                          {group.count} 块
                        </span>
                      </span>
                      {group.lockedHint && (
                        <span className="text-[11.5px] leading-snug text-muted">{group.lockedHint}</span>
                      )}
                    </span>
                    <ChevronRight className="size-4 shrink-0 text-muted" />
                  </button>
                );
              }

              return (
                <div key={group.id} className="flex flex-col gap-2">
                  <div className="flex items-center justify-between px-1 pt-0.5 text-[11.5px] font-medium text-muted">
                    <span>{group.label}</span>
                    <span className="tabular-nums">{group.count} 块</span>
                  </div>
                  {(group.blocks ?? []).map((block) => (
                    <BlockRowCard
                      key={block.id}
                      block={block}
                      readOnly={runningBanner}
                      highlighted={block.id === activeBlockId}
                    />
                  ))}
                </div>
              );
            })}
          </div>
        </section>

        {/* Group B: 对话 */}
        <section className="mt-1 flex flex-col">
          <div className="sticky top-0 z-10 flex items-center justify-between bg-background/95 py-1.5 text-[11.5px] font-semibold text-muted backdrop-blur-sm">
            <span>对话</span>
            <span className="font-normal">按时间顺序</span>
          </div>

          <div className={clsx('flex flex-col', runningBanner && 'gap-2')}>
            {conversationBlocks.map((block, index) => (
              <React.Fragment key={block.id}>
                <BlockRowCard
                  block={block}
                  readOnly={runningBanner}
                  highlighted={block.id === activeBlockId}
                />
                {index < conversationBlocks.length - 1 ? (
                  <InsertSlot disabled={runningBanner} />
                ) : (
                  <InsertSlot disabled={runningBanner} />
                )}
              </React.Fragment>
            ))}
          </div>
        </section>
      </main>

      {/* Sticky bottom bar when pending changes exist */}
      {hasPending && (
        <footer className="fixed inset-x-0 bottom-0 z-30 flex flex-col gap-2.5 border-t border-border bg-card px-4 pb-[calc(0.875rem+env(safe-area-inset-bottom))] pt-3 shadow-elevation-3-up">
          <div className="flex flex-col gap-0.5">
            <div className="flex items-center gap-2 text-[13px] font-semibold text-foreground">
              <span className="size-2 shrink-0 rounded-full bg-gold" aria-hidden />
              <span>{pendingCount} 处修改</span>
            </div>
            {costLine && (
              <p className="text-[12px] leading-snug text-muted">{costLine}</p>
            )}
          </div>
          <div className="flex items-center gap-2.5">
            <Button type="button" variant="outline" className="min-h-11 flex-1 text-[13.5px]">
              放弃
            </Button>
            <Button type="button" variant="brand" className="min-h-11 flex-[1.5] text-[13.5px]">
              保存并生效
            </Button>
          </div>
        </footer>
      )}
    </div>
  );
};

/* ---------- Shared Bottom Sheet Wrapper matching ResponsiveMenu ---------- */
const PhoneBottomSheet: React.FC<{
  title: string;
  subtitle?: string;
  background: React.ReactNode;
  children: React.ReactNode;
}> = ({ title, subtitle, background, children }) => (
  <div className="relative h-full overflow-hidden">
    <div aria-hidden className="pointer-events-none select-none">
      {background}
    </div>
    <div className="fixed inset-0 z-50 bg-background/70 backdrop-blur-sm" />
    <div
      role="dialog"
      aria-label={title}
      className="fixed inset-x-0 bottom-0 z-50 flex max-h-[88dvh] flex-col rounded-t-2xl border-t border-edge bg-card pb-[env(safe-area-inset-bottom)] shadow-elevation-3-up"
    >
      <div className="mx-auto mt-2.5 h-1.5 w-10 shrink-0 rounded-full bg-border-strong" aria-hidden />
      <div className="flex flex-col gap-1 px-4 pb-3 pt-3">
        <h2 className="text-[16px] font-bold leading-snug text-foreground">{title}</h2>
        {subtitle && <p className="text-[12px] leading-relaxed text-muted">{subtitle}</p>}
      </div>
      <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto border-t border-border px-4 py-3.5">
        {children}
      </div>
    </div>
  </div>
);

export type ContextEditMessageSheetProps = {
  background: React.ReactNode;
  role: 'user' | 'assistant';
  text: string;
};

/** 3. Bottom sheet for editing a user or assistant message. */
export const ContextEditMessageSheet: React.FC<ContextEditMessageSheetProps> = ({
  background,
  role,
  text,
}) => (
  <PhoneBottomSheet
    title={role === 'user' ? '编辑用户消息' : '编辑助手回复'}
    background={background}
  >
    <div className="flex flex-col gap-1.5">
      <Textarea
        value={text}
        readOnly
        rows={7}
        aria-label="消息内容"
        className="min-h-[168px] resize-none text-[13.5px] leading-relaxed"
      />
      <div className="flex items-center justify-between text-[11.5px] text-muted">
        <span>这块之后的内容下一轮要重新读。</span>
        <span className="shrink-0 font-mono tabular-nums">{text.length} 字</span>
      </div>
    </div>

    {role === 'assistant' && (
      <div className="rounded-lg border border-edge bg-field px-3 py-2.5 text-[12px] leading-relaxed text-muted">
        改助手回复会同时去掉它的推理记录（模型的思考），这是正常的。
      </div>
    )}

    <div className="mt-1 flex items-center gap-2.5 pb-1">
      <Button type="button" variant="outline" className="min-h-12 flex-1 text-[14px]">
        取消
      </Button>
      <Button type="button" variant="brand" className="min-h-12 flex-1 text-[14px]">
        完成
      </Button>
    </div>
  </PhoneBottomSheet>
);

export type ContextEditSystemSheetProps = {
  background: React.ReactNode;
  blockTitle: string;
  sourcePath?: string;
  text: string;
  locked?: boolean;
  hasReplacement?: boolean;
};

/** 4. Bottom sheet for editing a file-backed system block OR inspecting a locked built-in block. */
export const ContextEditSystemSheet: React.FC<ContextEditSystemSheetProps> = ({
  background,
  blockTitle,
  sourcePath,
  text,
  locked = false,
  hasReplacement = false,
}) => (
  <PhoneBottomSheet
    title={blockTitle}
    subtitle={sourcePath}
    background={background}
  >
    {locked ? (
      <>
        <div className="flex items-start gap-2.5 rounded-xl border border-edge bg-field px-3.5 py-3 text-[12.5px] leading-relaxed text-muted">
          <Lock className="mt-0.5 size-4 shrink-0 text-muted" aria-hidden />
          <span>这块决定 Agent 怎么读系统通知，改了会让通知失效，所以不能改。</span>
        </div>
        <pre className="max-h-[260px] overflow-y-auto whitespace-pre-wrap break-words rounded-lg border border-edge bg-field px-3.5 py-3 font-mono text-[12px] leading-relaxed text-muted">
          {text}
        </pre>
        <div className="mt-1 pb-1">
          <Button type="button" variant="outline" className="min-h-12 w-full text-[14px]">
            关闭
          </Button>
        </div>
      </>
    ) : (
      <>
        <Textarea
          value={text}
          readOnly
          rows={7}
          aria-label="系统提示词内容"
          className="min-h-[168px] resize-none font-mono text-[12.5px] leading-relaxed"
        />
        <div className="rounded-lg border border-edge bg-field px-3 py-2.5 text-[12px] leading-relaxed text-muted">
          只改这个会话；以后这个文件再改，这个会话也不会跟着变。
        </div>
        {hasReplacement && (
          <button
            type="button"
            onClick={noop}
            className="inline-flex min-h-11 w-fit items-center gap-1.5 rounded-lg px-1 text-[13px] font-medium text-destructive-ink hover:underline"
          >
            <RotateCcw className="size-3.5" aria-hidden />
            移除这个会话的替换
          </button>
        )}
        <div className="mt-1 flex items-center gap-2.5 pb-1">
          <Button type="button" variant="outline" className="min-h-12 flex-1 text-[14px]">
            取消
          </Button>
          <Button type="button" variant="brand" className="min-h-12 flex-1 text-[14px]">
            完成
          </Button>
        </div>
      </>
    )}
  </PhoneBottomSheet>
);

export type ContextInsertSheetProps = {
  background: React.ReactNode;
  afterPreview: string;
  role: 'user' | 'assistant';
  isFirstPosition?: boolean;
  text: string;
};

/** 5. Bottom sheet to insert a new message after a given block. */
export const ContextInsertSheet: React.FC<ContextInsertSheetProps> = ({
  background,
  afterPreview,
  role,
  isFirstPosition = false,
  text,
}) => (
  <PhoneBottomSheet
    title={`在「${afterPreview}」后面添加消息`}
    background={background}
  >
    <div className="flex flex-col gap-2">
      <SegmentedRadio<'user' | 'assistant'>
        value={role}
        onChange={noop}
        ariaLabel="消息角色"
        className="min-h-11 w-full"
        options={[
          { id: 'user', label: '用户' },
          { id: 'assistant', label: '助手', disabled: isFirstPosition },
        ]}
      />
      {isFirstPosition && (
        <p className="text-[12px] text-muted">第一条必须是用户消息。</p>
      )}
    </div>

    <Textarea
      value={text}
      readOnly
      rows={5}
      placeholder="输入要插入的消息文字…"
      aria-label="新增消息内容"
      className="min-h-[132px] resize-none text-[13.5px] leading-relaxed"
    />

    <div className="mt-1 flex items-center gap-2.5 pb-1">
      <Button type="button" variant="outline" className="min-h-12 flex-1 text-[14px]">
        取消
      </Button>
      <Button type="button" variant="brand" className="min-h-12 flex-1 text-[14px]">
        添加
      </Button>
    </div>
  </PhoneBottomSheet>
);

export type ContextToolPairSheetProps = {
  background: React.ReactNode;
  toolName: string;
  toolSubject: string;
};

/** 6. Action sheet for a joined 「工具调用 + 结果」 row. */
export const ContextToolPairSheet: React.FC<ContextToolPairSheetProps> = ({
  background,
  toolName,
  toolSubject,
}) => (
  <PhoneBottomSheet
    title={`${toolName} · 调用与结果`}
    subtitle={toolSubject}
    background={background}
  >
    <div className="flex flex-col overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
      <button
        type="button"
        onClick={noop}
        className="flex min-h-13 w-full items-center gap-3 border-b border-border px-4 py-3 text-left text-[14px] font-medium text-foreground transition-colors hover:bg-surface-wash"
      >
        <Pencil className="size-4 shrink-0 text-muted" aria-hidden />
        <span>编辑结果文字</span>
      </button>
      <button
        type="button"
        onClick={noop}
        className="flex min-h-13 w-full items-center gap-3 px-4 py-3 text-left text-[14px] font-medium text-destructive-ink transition-colors hover:bg-destructive/[0.06]"
      >
        <Trash2 className="size-4 shrink-0" aria-hidden />
        <span>删除（会同时删除调用和结果）</span>
      </button>
    </div>

    <p className="px-1 text-[12px] text-muted">
      工具调用参数本身不可编辑；删除会一并移除成对的调用记录和返回结果。
    </p>

    <div className="pb-1">
      <Button type="button" variant="outline" className="min-h-12 w-full text-[14px]">
        取消
      </Button>
    </div>
  </PhoneBottomSheet>
);

export type ConversationMessageItem = {
  id: string;
  role: 'user' | 'assistant';
  text: string;
  edited?: boolean;
  toolCard?: HostedActivity;
};

export type PhoneConversationViewProps = {
  sessionTitle: string;
  contextEditedHeader?: boolean;
  messages: readonly ConversationMessageItem[];
  toastMessage?: string;
};

/** 8 & 13. Phone conversation view (WYSIWYG edited session OR post-restore with transient toast). */
export const PhoneConversationView: React.FC<PhoneConversationViewProps> = ({
  sessionTitle,
  contextEditedHeader = false,
  messages,
  toastMessage,
}) => (
  <div className="relative flex h-full min-h-0 flex-col bg-background">
    <header className="flex h-[calc(3.5rem+env(safe-area-inset-top))] shrink-0 items-center justify-between gap-2 border-b border-border bg-surface px-2.5 pt-[env(safe-area-inset-top)]">
      <div className="flex min-w-0 flex-1 items-center gap-1.5">
        <button
          type="button"
          aria-label="返回"
          onClick={noop}
          className="grid size-11 shrink-0 place-items-center rounded-lg text-muted hover:bg-wash hover:text-foreground"
        >
          <ChevronLeft className="size-5" />
        </button>
        <span className="truncate text-[14px] font-semibold text-foreground">{sessionTitle}</span>
        {contextEditedHeader && (
          <Badge variant="warning" className="shrink-0 px-2 py-0.5 text-[10.5px]">
            <Pencil className="size-2.5" aria-hidden />
            上下文已改写
          </Badge>
        )}
      </div>
      <button
        type="button"
        aria-label="会话菜单"
        onClick={noop}
        className="grid size-11 shrink-0 place-items-center rounded-lg text-muted hover:bg-wash hover:text-foreground"
      >
        <MoreHorizontal className="size-5" />
      </button>
    </header>

    <main className="flex min-h-0 flex-1 flex-col gap-3.5 overflow-y-auto px-3.5 py-4">
      {messages.map((msg) => (
        <div key={msg.id} className="flex flex-col gap-1.5">
          {msg.toolCard && (
            <div className="overflow-hidden rounded-xl border border-mint/25 bg-surface p-1.5 shadow-elevation-0">
              <HostedToolRow card={msg.toolCard} />
            </div>
          )}
          {msg.role === 'user' ? (
            <div className="ml-auto flex max-w-[86%] flex-col items-end gap-1">
              <div className="rounded-2xl rounded-tr-sm border border-mint/25 bg-mint-soft px-3.5 py-2.5 text-[13.5px] leading-relaxed text-foreground">
                {msg.text}
              </div>
              {msg.edited && (
                <span className="inline-flex items-center gap-1 px-1 text-[11px] font-medium text-gold-ink">
                  <Pencil className="size-2.5" aria-hidden />
                  已改写
                </span>
              )}
            </div>
          ) : (
            <div className="flex max-w-[92%] flex-col items-start gap-1">
              <div className="whitespace-pre-wrap rounded-2xl border border-edge bg-surface px-3.5 py-3 text-[13.5px] leading-relaxed text-foreground shadow-elevation-0">
                {msg.text}
              </div>
              {msg.edited && (
                <span className="inline-flex items-center gap-1 px-1 text-[11px] font-medium text-gold-ink">
                  <Pencil className="size-2.5" aria-hidden />
                  已改写
                </span>
              )}
            </div>
          )}
        </div>
      ))}
    </main>

    {/* Transient toast floating above composer (matching ToastProvider card styling) */}
    {toastMessage && (
      <div className="pointer-events-none fixed inset-x-3.5 bottom-[calc(4.75rem+env(safe-area-inset-bottom))] z-40 flex justify-center">
        <div
          role="status"
          className="pointer-events-auto flex w-full items-start gap-2.5 rounded-xl border border-mint/35 bg-card px-3.5 py-3 text-[12.5px] leading-snug text-foreground shadow-elevation-2"
        >
          <CheckCircle2 className="mt-0.5 size-4 shrink-0 text-mint-ink" aria-hidden />
          <span className="min-w-0 flex-1 font-medium">{toastMessage}</span>
          <button
            type="button"
            aria-label="关闭通知"
            onClick={noop}
            className="-mr-2 -my-1.5 grid size-11 shrink-0 place-items-center rounded-lg text-muted hover:text-foreground"
          >
            <X className="size-4" />
          </button>
        </div>
      </div>
    )}

    <footer className="shrink-0 border-t border-border bg-surface px-3.5 pb-[calc(0.75rem+env(safe-area-inset-bottom))] pt-2.5">
      <div className="flex h-11 items-center rounded-xl border border-edge bg-field px-3.5 text-[13px] text-muted">
        发送消息…
      </div>
    </footer>
  </div>
);

export type SidebarSessionRowItem = {
  id: string;
  title: string;
  project: string;
  snippet: string;
  time: string;
  edited?: boolean;
  active?: boolean;
};

/** 8b. Phone session list showing the small 「已改写」 chip on an edited Session row. */
export const PhoneSidebarBadgeView: React.FC<{
  sessions: readonly SidebarSessionRowItem[];
}> = ({ sessions }) => (
  <div className="flex h-full min-h-0 flex-col bg-background">
    <header className="flex h-[calc(3.5rem+env(safe-area-inset-top))] shrink-0 items-center justify-between border-b border-border bg-surface px-4 pt-[env(safe-area-inset-top)]">
      <h1 className="text-[16px] font-bold text-foreground">会话</h1>
      <span className="text-[12px] text-muted">市场研究</span>
    </header>

    <main className="flex flex-1 flex-col gap-2 px-3 py-3">
      {sessions.map((row) => (
        <button
          key={row.id}
          type="button"
          onClick={noop}
          className={clsx(
            'flex min-h-[68px] w-full flex-col gap-1 rounded-xl border px-3.5 py-3 text-left transition-colors',
            row.active
              ? 'border-mint/35 bg-mint-soft/70 shadow-elevation-0'
              : 'border-edge bg-surface shadow-elevation-0 hover:bg-surface-wash',
          )}
        >
          <div className="flex items-center justify-between gap-2">
            <div className="flex min-w-0 items-center gap-1.5">
              <span className="truncate text-[14px] font-semibold text-foreground">{row.title}</span>
              {row.edited && (
                <Badge variant="warning" className="shrink-0 px-1.5 py-0 text-[10px]">
                  <Pencil className="size-2.5" aria-hidden />
                  已改写
                </Badge>
              )}
            </div>
            <span className="shrink-0 text-[11px] tabular-nums text-muted">{row.time}</span>
          </div>
          <p className="truncate text-[12px] text-muted">{row.snippet}</p>
        </button>
      ))}
    </main>
  </div>
);

/* ============================================================================
 * Part 4 — Restore Points (存档点)
 * ========================================================================== */

export type RestorePointItem = {
  id: string;
  name: string;
  time: string;
  tokensLabel: string;
  kind: 'manual' | 'auto';
  isCurrent?: boolean;
};

export type RestorePointsPageProps = {
  sessionTitle: string;
  isBot?: boolean;
  runningBanner?: boolean;
  points: readonly RestorePointItem[];
};

/** 9, 12, 14. 「存档点」 page (ordinary Session, running Session, or Bot permanent Session). */
export const RestorePointsPage: React.FC<RestorePointsPageProps> = ({
  sessionTitle,
  isBot = false,
  runningBanner = false,
  points,
}) => (
  <div className="flex min-h-full flex-col bg-background">
    <header className="sticky top-0 z-20 flex min-h-[calc(3.5rem+env(safe-area-inset-top))] shrink-0 items-center gap-2 border-b border-border bg-surface px-2.5 pb-2 pt-[calc(0.5rem+env(safe-area-inset-top))]">
      <button
        type="button"
        aria-label="返回"
        onClick={noop}
        className="grid size-11 shrink-0 place-items-center rounded-lg text-muted hover:bg-wash hover:text-foreground"
      >
        <ChevronLeft className="size-5" />
      </button>
      <div className="flex min-w-0 flex-1 flex-col">
        <div className="flex items-center gap-1.5">
          <h1 className="truncate text-[15px] font-bold leading-tight text-foreground">存档点</h1>
          <span className="text-[12px] text-muted">·</span>
          <span className="truncate text-[13px] font-medium text-foreground">{sessionTitle}</span>
          {isBot && (
            <Badge variant="info" className="shrink-0 px-1.5 py-0 text-[10px]">
              <Bot className="size-2.5" aria-hidden />
              伙伴
            </Badge>
          )}
        </div>
        <span className="text-[11px] text-muted">实验性功能</span>
      </div>
    </header>

    <main className="flex flex-1 flex-col gap-3.5 px-3.5 pb-[calc(1.5rem+env(safe-area-inset-bottom))] pt-3">
      {/* Always-visible one-line scope note */}
      <p className="rounded-xl border border-edge bg-surface px-3.5 py-3 text-[12px] leading-relaxed text-muted shadow-elevation-0">
        存档点只保存对话上下文，不包括文件、工作目录、Show Page 和命令做过的事。
      </p>

      {/* Running Session banner */}
      {runningBanner && (
        <div
          role="alert"
          className="flex items-start gap-2.5 rounded-xl border border-gold/40 bg-gold/10 px-3.5 py-3 text-[12.5px] leading-relaxed text-gold-ink"
        >
          <TriangleAlert className="mt-0.5 size-4 shrink-0" aria-hidden />
          <span>这个会话正在运行。等这一轮结束再回到存档点。</span>
        </div>
      )}

      {/* Primary create action */}
      <Button
        type="button"
        variant="brand"
        disabled={runningBanner}
        className="min-h-12 w-full text-[14px]"
      >
        <History className="size-4" aria-hidden />
        现在存一个
      </Button>

      {/* Save points list, newest first */}
      <div className="flex flex-col gap-2.5">
        {points.map((pt) => (
          <section
            key={pt.id}
            className={clsx(
              'flex flex-col gap-2.5 rounded-xl border bg-surface p-3.5 shadow-elevation-0',
              pt.isCurrent ? 'border-mint/40' : 'border-edge',
            )}
          >
            <div className="flex flex-col gap-1">
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="min-w-0 text-[14px] font-semibold text-foreground">{pt.name}</span>
                <Badge variant={pt.kind === 'manual' ? 'info' : 'secondary'} className="px-2 py-0 text-[10.5px]">
                  {pt.kind === 'manual' ? '手动' : '自动'}
                </Badge>
                {pt.isCurrent && (
                  <Badge variant="success" className="px-2 py-0 text-[10.5px]">
                    <CheckCircle2 className="size-3" aria-hidden />
                    当前
                  </Badge>
                )}
              </div>
              <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[12px] text-muted">
                <span>{pt.time}</span>
                <span aria-hidden>·</span>
                <span className="tabular-nums">{pt.tokensLabel}</span>
              </div>
            </div>

            <div
              className={clsx(
                'flex flex-wrap items-center gap-2 border-t border-border pt-2.5',
                pt.isCurrent && 'justify-end',
              )}
            >
              {!pt.isCurrent && (
                <Button
                  type="button"
                  variant="outline"
                  disabled={runningBanner}
                  className="min-h-11 flex-1 px-3 text-[13px]"
                >
                  <RotateCcw className="size-3.5" aria-hidden />
                  回到这里
                </Button>
              )}
              <Button type="button" variant="ghost" className="min-h-11 px-3 text-[13px] text-muted hover:text-foreground">
                重命名
              </Button>
              <Button type="button" variant="destructive-soft" className="min-h-11 px-3 text-[13px]">
                删除
              </Button>
            </div>
          </section>
        ))}
      </div>

      {/* Footer retention rule */}
      <p className="px-1 text-[12px] leading-relaxed text-muted">
        最多保留 20 个，满了先删最旧的自动存档点；手动存的不会被自动删。
      </p>
    </main>
  </div>
);

export type RestorePointConfirmSheetProps = {
  background: React.ReactNode;
  targetName: string;
  lostMessageCount: number;
  costLine: string;
  /** 'ticked' (default), 'unticked' (destructive warning), 'present_saved' (no checkbox needed). */
  mode: 'ticked' | 'unticked' | 'present_saved';
};

/** 10 & 11. Confirmation bottom sheet before returning to a save point. */
export const RestorePointConfirmSheet: React.FC<RestorePointConfirmSheetProps> = ({
  background,
  targetName,
  lostMessageCount,
  costLine,
  mode,
}) => {
  const isUnticked = mode === 'unticked';
  const isPresentSaved = mode === 'present_saved';

  return (
    <PhoneBottomSheet
      title={`回到「${targetName}」？`}
      background={background}
    >
      <div className="flex flex-col gap-2 text-[13px] leading-relaxed text-foreground">
        <p>这之后的 {lostMessageCount} 条消息会从对话里消失，模型从这里继续。</p>
        <p className="text-[12.5px] text-muted">
          定时任务、Watch、模型和工作目录不变。文件和命令做过的事不会还原。
        </p>
        <p className="rounded-lg border border-edge bg-field px-3 py-2 text-[12px] text-muted">
          {costLine}
        </p>
      </div>

      {isPresentSaved ? (
        <div className="flex items-start gap-2 rounded-xl border border-mint/35 bg-mint/[0.08] px-3.5 py-3 text-[12.5px] leading-snug text-mint-ink">
          <CheckCircle2 className="mt-0.5 size-4 shrink-0" aria-hidden />
          <span>当前状态已经保存过，不会丢失。</span>
        </div>
      ) : (
        <div className="flex flex-col gap-2">
          <button
            type="button"
            role="checkbox"
            aria-checked={!isUnticked}
            onClick={noop}
            className={clsx(
              'flex min-h-12 w-full items-start gap-3 rounded-xl border px-3.5 py-3 text-left transition-colors',
              isUnticked
                ? 'border-destructive/40 bg-destructive/[0.06]'
                : 'border-edge bg-surface hover:bg-surface-wash',
            )}
          >
            <Checkbox presentational checked={!isUnticked} className="mt-0.5" />
            <span className="flex min-w-0 flex-1 flex-col gap-1">
              <span className="text-[13.5px] font-medium text-foreground">自动保存当前存档</span>
              <span
                className={clsx(
                  'inline-flex items-start gap-1.5 text-[12px] leading-snug',
                  isUnticked ? 'font-medium text-destructive-ink' : 'text-muted',
                )}
              >
                {isUnticked && <TriangleAlert className="mt-0.5 size-3.5 shrink-0" aria-hidden />}
                <span>不勾：这之后的对话会永久消失，找不回来。</span>
              </span>
            </span>
          </button>
        </div>
      )}

      <div className="mt-1 flex items-center gap-2.5 pb-1">
        <Button type="button" variant="outline" className="min-h-12 flex-1 text-[14px]">
          取消
        </Button>
        <Button
          type="button"
          variant={isUnticked ? 'destructive' : 'brand'}
          className="min-h-12 flex-1 text-[14px]"
        >
          回到这里
        </Button>
      </div>
    </PhoneBottomSheet>
  );
};
