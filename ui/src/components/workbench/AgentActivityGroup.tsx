import type { TFunction } from 'i18next';
import type { TranslationKey } from '@/i18n/types';
import { lazy, memo, Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  Bot,
  Braces,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  CircleSlash,
  Copy,
  Eye,
  EyeOff,
  FileText,
  Globe,
  Loader2,
  Pencil,
  Sparkles,
  Terminal,
  Wrench,
  X,
} from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import clsx from 'clsx';

import { Markdown } from '../ui/markdown';
import { HostedToolRow } from './HostedToolRow';
import { ToolRewriteLink } from './ToolRewriteLink';
import { Dialog, DialogContent } from '../ui/dialog';
import { Skeleton, SkeletonShimmer } from '../ui/skeleton';
import { copyTextToClipboard } from '../../lib/utils';
import { bindCitations } from '../../lib/citations';
import { BeforeCommit, ITEM_FOR_ATTRIBUTE, ITEM_KEY_ATTRIBUTE, registerRevealNode, REVEAL_ATTRIBUTE, SUMMARY_FRAME_ATTRIBUTE, SUMMARY_HEAD_ATTRIBUTE, WORKING_ATTRIBUTE, type DepartureKind } from '../../lib/transcriptMotion';
import { useLatestRef } from '../../lib/useLatestRef';
import { canAnimate, motionTiming, useDisclosure } from '../../lib/motion';
import {
  filterActivityRows,
  formatActivityElapsedClock,
  genericChips,
  parseToolCall,
  parseToolName,
  toolIconKind,
  toolParams,
  toolRecipe,
  toolSummary,
  type ActivityGroup,
  type ActivityRow,
  type ActivityStatus,
  type FileOp,
  type LiveActivitySnapshot,
  type LiveActivityStore,
  type ParsedToolCall,
  type ToolIconKind,
} from '../../lib/agentActivity';

// The full-JSON viewer is the same lazy, syntax-highlighted tree FileViewer uses —
// loaded only when a JSON dialog opens (zero new deps; see file-preview.tsx).
const PreviewJson = lazy(() => import('../ui/preview-json'));

// Shared status → icon + tint. ``running`` and ``done`` are mint (success family),
// ``failed`` destructive, ``interrupted`` gold — mirrors the design states A–E.
const STATUS_TINT: Record<ActivityStatus, string> = {
  running: 'text-mint-ink',
  done: 'text-mint-ink',
  failed: 'text-destructive-ink',
  interrupted: 'text-gold-ink',
};

// Status → chip/header border+background tint (shared by the collapsed chip and the
// expanded panel header so a done panel reads mint, failed destructive, etc.).
const statusChipClasses = (status: ActivityStatus): string =>
  status === 'failed'
    ? 'border-destructive/30 bg-destructive/[0.06]'
    : status === 'interrupted'
      ? 'border-gold/30 bg-gold/[0.07]'
      : 'border-mint/25 bg-mint/[0.07]';

// Static tool-icon table (looked up by kind, never constructed during render).
const TOOL_ICON: Record<ToolIconKind, LucideIcon> = {
  terminal: Terminal,
  edit: Pencil,
  file: FileText,
  web: Globe,
  agent: Bot,
  wrench: Wrench,
};

// File operation → badge glyph + i18n key (the mint-soft "+ 新增" style chip in A).
const FILE_OP_META: Record<FileOp, { glyph: string; i18nKey: TranslationKey; className: string }> = {
  create: { glyph: '+', i18nKey: 'chat.agentActivity.opCreate', className: 'border-mint/30 bg-mint/[0.08] text-mint-ink' },
  modify: { glyph: '~', i18nKey: 'chat.agentActivity.opModify', className: 'border-cyan/30 bg-cyan/[0.08] text-cyan-ink' },
  delete: { glyph: '−', i18nKey: 'chat.agentActivity.opDelete', className: 'border-gold/30 bg-gold/[0.08] text-gold-ink' },
};

const stepLabel = (t: TFunction, count: number): string =>
  t(count === 1 ? 'chat.agentActivity.step' : 'chat.agentActivity.steps', { count });

// ----- B: tool-row visibility pill (eye / eye-off + "Tools"). Global, config-backed
// (``config.ui.show_tool_calls``); the label collapses to icon-only on narrow widths
// (tooltip keeps it). A plain button — never nested inside another button. -----
const ToolsEyePill: React.FC<{ shown: boolean; onToggle: () => void }> = ({ shown, onToggle }) => {
  const { t } = useTranslation();
  const label = t('chat.agentActivity.tools');
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-pressed={shown}
      title={shown ? t('chat.agentActivity.hideTools') : t('chat.agentActivity.showTools')}
      className={clsx(
        'inline-flex shrink-0 items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] transition-colors',
        shown
          ? 'border-edge text-foreground/80 hover:bg-foreground/[0.08] bg-field'
          : 'border-edge text-muted hover:bg-foreground/[0.05] bg-field',
      )}
    >
      {shown ? <Eye className="size-3.5" aria-hidden="true" /> : <EyeOff className="size-3.5" aria-hidden="true" />}
      <span className="hidden sm:inline">{label}</span>
    </button>
  );
};

// ----- D: full-JSON dialog. Reuses the shared Dialog + the lazy JSON viewer; a parse
// failure shows the raw text (still copyable). ESC/backdrop close via Radix. -----
const ToolJsonDialog: React.FC<{ open: boolean; onClose: () => void; parsed: ParsedToolCall }> = ({
  open,
  onClose,
  parsed,
}) => {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  const copyText = parsed.args ? JSON.stringify(parsed.args, null, 2) : parsed.raw;
  const copy = async () => {
    if (await copyTextToClipboard(copyText)) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    }
  };
  return (
    <Dialog open={open} onOpenChange={(next) => (!next ? onClose() : undefined)}>
      <DialogContent className="max-w-2xl gap-0 overflow-hidden p-0">
        {/* ``DialogContent`` renders its own absolute close X at right-4 top-4;
            reserve right padding so the Copy action never sits under it. */}
        <div className="flex items-center gap-2 border-b border-border py-2.5 pl-4 pr-12">
          <Terminal className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
          <span className="min-w-0 flex-1 truncate font-mono text-[12px] font-medium text-foreground">
            {parsed.name || '—'}
          </span>
          <button
            type="button"
            onClick={copy}
            className="inline-flex shrink-0 items-center gap-1 rounded-md border border-edge px-2 py-1 text-[11px] font-medium text-foreground/80 transition-colors bg-field hover:bg-field-hover"
          >
            {copied ? <Check className="size-3.5 text-mint-ink" /> : <Copy className="size-3.5" />}
            {copied ? t('chat.agentActivity.copied') : t('chat.agentActivity.copy')}
          </button>
        </div>
        <div className="max-h-[60vh] overflow-auto px-2 py-2">
          {parsed.args ? (
            <Suspense
              fallback={<div className="p-3 text-[12px] text-muted">{t('chat.agentActivity.jsonLoading')}</div>}
            >
              <PreviewJson value={parsed.args} />
            </Suspense>
          ) : (
            <pre className="whitespace-pre-wrap break-words px-2 font-mono text-[11px] leading-relaxed text-muted">
              {parsed.raw}
            </pre>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
};

// ----- A: one-line tool summary. Tier 1 known-tool recipe (command / path / file-op /
// query / description) → tier 2 generic kv chips → tier 3 raw text (today). -----
const ToolSummary: React.FC<{ parsed: ParsedToolCall }> = ({ parsed }) => {
  const { t } = useTranslation();
  const recipe = parsed.args ? toolRecipe(parsed.name, parsed.args) : null;

  if (recipe) {
    switch (recipe.kind) {
      case 'command':
        return (
          <span className="min-w-0 flex-1 truncate font-mono text-[12px] text-foreground/80">
            {recipe.command}
          </span>
        );
      case 'read':
        return (
          <span className="min-w-0 flex-1 truncate text-[12px]">
            {recipe.dir && <span className="text-muted">{recipe.dir}</span>}
            <span className="font-medium text-foreground">{recipe.base}</span>
          </span>
        );
      case 'fileop': {
        const op = FILE_OP_META[recipe.op];
        return (
          <span className="flex min-w-0 flex-1 items-center gap-1.5 truncate text-[12px]">
            <span className="min-w-0 truncate">
              {recipe.dir && <span className="text-muted">{recipe.dir}</span>}
              <span className="font-medium text-foreground">{recipe.base}</span>
            </span>
            <span
              className={clsx('shrink-0 rounded-full border px-1.5 py-px text-[10px] font-medium', op.className)}
            >
              {op.glyph} {t(op.i18nKey)}
            </span>
          </span>
        );
      }
      case 'query':
        return (
          <span className="min-w-0 flex-1 truncate text-[12px] text-foreground/80">「{recipe.text}」</span>
        );
      case 'text':
        return <span className="min-w-0 flex-1 truncate text-[12px] text-foreground/80">{recipe.text}</span>;
    }
  }

  if (parsed.args) {
    // Tier 2: unknown tool, JSON parsed → generic kv chips + overflow.
    const { chips, overflow } = genericChips(parsed.args);
    if (chips.length === 0 && overflow === 0) return <span className="min-w-0 flex-1" />;
    return (
      <span className="flex min-w-0 flex-1 items-center gap-1 overflow-hidden">
        {chips.map((chip) => (
          <span
            key={chip.key}
            className="inline-flex shrink-0 items-center gap-1 rounded-md border border-edge bg-foreground/[0.03] px-1.5 py-px text-[11px] shadow-elevation-0"
          >
            <span className="font-mono text-muted">{chip.key}</span>
            <span className="max-w-[16ch] truncate text-foreground/80">{chip.value}</span>
          </span>
        ))}
        {overflow > 0 && <span className="shrink-0 text-[11px] text-muted">+{overflow}</span>}
      </span>
    );
  }

  // Tier 3: parse failed / no params / oversized → today's raw one-liner.
  const summary = toolSummary(parsed.raw);
  return summary ? (
    <span className="min-w-0 flex-1 truncate text-[12px] text-muted">{summary}</span>
  ) : (
    <span className="min-w-0 flex-1" />
  );
};

// ----- D: expanded inline detail. Same parse as A → a kv table (long/multiline values
// as wrapping code blocks; ``timeout`` humanized); parse failure → raw text. A small
// "{ } JSON" button opens the full-JSON dialog. -----
const ToolDetail: React.FC<{ parsed: ParsedToolCall }> = ({ parsed }) => {
  const { t } = useTranslation();
  const [jsonOpen, setJsonOpen] = useState(false);
  const params = parsed.args ? toolParams(parsed.args) : null;
  return (
    <div className="mx-1.5 mb-1 mt-0.5 rounded-md border border-edge bg-foreground/[0.03] shadow-elevation-0">
      <div className="flex items-center gap-2 border-b border-border px-2.5 py-1.5">
        <span className="flex-1 text-[11px] font-medium uppercase tracking-wide text-muted">
          {t('chat.agentActivity.params')}
        </span>
        <button
          type="button"
          onClick={() => setJsonOpen(true)}
          className="inline-flex shrink-0 items-center gap-1 rounded-md border border-edge px-1.5 py-0.5 text-[11px] font-medium text-foreground/80 transition-colors bg-field hover:bg-field-hover"
        >
          <Braces className="size-3" aria-hidden="true" />
          {t('chat.agentActivity.viewJson')}
        </button>
      </div>
      {params && params.length > 0 ? (
        <div className="flex flex-col gap-1 px-2.5 py-2">
          {params.map((p) => (
            <div key={p.key} className={clsx('gap-2 text-[11px]', p.block ? 'flex flex-col' : 'flex items-baseline')}>
              <span className="shrink-0 font-mono text-muted">{p.key}</span>
              {p.block ? (
                <pre className="max-h-56 overflow-auto whitespace-pre-wrap break-words rounded bg-foreground/[0.04] px-2 py-1 font-mono text-[11px] leading-relaxed text-foreground/90">
                  {p.value}
                </pre>
              ) : (
                <span className="min-w-0 flex-1 break-words text-foreground/90">{p.value}</span>
              )}
            </div>
          ))}
        </div>
      ) : (
        // Tier 3 (or empty-args): the raw stored call text, unchanged.
        <pre className="max-h-56 overflow-auto whitespace-pre-wrap break-words px-2.5 py-2 font-mono text-[11px] leading-relaxed text-muted">
          {parsed.raw}
        </pre>
      )}
      <ToolJsonDialog open={jsonOpen} onClose={() => setJsonOpen(false)} parsed={parsed} />
    </div>
  );
};

// ----- One tool-call row: icon + tool name (mono) + A summary; click to reveal the D
// detail. The whole parse is wrapped so any unexpected shape degrades to tier 3, never
// blank. -----
const ActivityToolRow: React.FC<{ row: ActivityRow }> = ({ row }) => {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const parsed = useMemo<ParsedToolCall>(() => {
    try {
      return parseToolCall(row.text);
    } catch {
      return { name: parseToolName(row.text), args: null, raw: row.text || '' };
    }
  }, [row.text]);
  const Icon = TOOL_ICON[toolIconKind(parsed.name)];
  return (
    <div className="flex flex-col">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        title={open ? t('chat.agentActivity.hideCall') : t('chat.agentActivity.showCall')}
        className="group/act flex w-full items-center gap-2 rounded-md px-1.5 py-1 text-left transition-colors hover:bg-wash"
      >
        <Icon className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
        <span className="shrink-0 font-mono text-[11px] font-medium text-foreground">{parsed.name || '—'}</span>
        <ToolSummary parsed={parsed} />
        <ChevronRight
          className={clsx('size-3.5 shrink-0 text-muted transition-transform', open && 'rotate-90')}
          aria-hidden="true"
        />
      </button>
      <ToolRewriteLink
        tool={parsed.name}
        callRef={row.id}
        at={row.ended_at ?? row.started_at ?? row.created_at}
        skip={row.status === 'pending' || row.status === 'running'}
      />
      {open && <ToolDetail parsed={parsed} />}
    </div>
  );
};

// ----- One interim assistant row: sparkles + full text (owner decision), the
// existing Markdown renderer in a compact style. -----
const ActivityAssistantRow: React.FC<{ row: ActivityRow }> = ({ row }) => {
  // Narration rows are the agent's own words, so the same authorship gate the
  // transcript applies is satisfied here by construction: an assistant row may
  // draw a source badge. Unlike a transcript row this one is rendered verbatim,
  // so the body the sidecar was measured in IS the body handed to the renderer.
  // Without a sidecar — or with one that no longer describes this text — the
  // link stays the plain domain the backend wrote.
  const citations = useMemo(() => bindCitations(row.citations, row.text), [row.citations, row.text]);
  return (
    <div className="flex items-start gap-2 px-1.5 py-1">
      <Sparkles className="mt-0.5 size-3.5 shrink-0 text-mint-ink" aria-hidden="true" />
      <div className="min-w-0 flex-1 text-[12px] leading-relaxed text-foreground/90 [&_p]:my-0.5 [&_pre]:max-w-full [&_pre]:overflow-x-auto">
        {row.text ? (
          <Markdown
            content={row.text}
            className="vr-markdown--inherit-size"
            citations={citations}
            references={row.references}
            agentMentions
          />
        ) : (
          <span className="text-muted">—</span>
        )}
      </div>
    </div>
  );
};

const ActivityRowItem = memo(function ActivityRowItem({ row }: { row: ActivityRow }) {
  if (row.kind !== 'tool_call') return <ActivityAssistantRow row={row} />;
  // A hosted call's text is its IM line; the card renders it from the record instead.
  return row.hosted
    ? <HostedToolRow card={row.hosted} createdAt={row.ended_at ?? row.started_at ?? row.created_at} />
    : <ActivityToolRow row={row} />;
});

// ``variant`` picks the all-filtered placeholder: the compact LIVE card shows a single
// "hidden · running" line; expanded panels show a "N hidden" count row (and append that
// count as a trailing line when narration rows are also present).
type RowsVariant = 'compact-live' | 'panel';

// Compact running-card viewport is capped at 110px (~3–4 visible rows). Mounting
// only the trailing 12 visible rows always fills well past the 110px fade cap
// without mounting 100+ clipped tool/narration rows in the DOM during long turns.
const COMPACT_VISIBLE_ROWS_LIMIT = 12;

const ActivityRows = memo(function ActivityRows({
  rows,
  showToolCalls,
  variant,
}: {
  rows: ActivityRow[];
  showToolCalls: boolean;
  variant: RowsVariant;
}) {
  const { t } = useTranslation();
  const { visible, hiddenTools } = useMemo(
    () => filterActivityRows(rows, showToolCalls),
    [rows, showToolCalls],
  );
  const rendered = useMemo(
    () =>
      variant === 'compact-live' && visible.length > COMPACT_VISIBLE_ROWS_LIMIT
        ? visible.slice(-COMPACT_VISIBLE_ROWS_LIMIT)
        : visible,
    [variant, visible],
  );

  if (visible.length === 0) {
    // Everything filtered (all rows were tool calls, no narration).
    if (variant === 'compact-live') {
      return <div className="px-1.5 py-1 text-[12px] italic text-muted">{t('chat.agentActivity.toolsHiddenLive')}</div>;
    }
    return (
      <div className="px-1.5 py-1 text-[12px] italic text-muted">
        {t('chat.agentActivity.toolsHidden', { count: hiddenTools })}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-0.5">
      {rendered.map((row) => (
        <ActivityRowItem key={row.id} row={row} />
      ))}
      {variant === 'panel' && hiddenTools > 0 && (
        <div className="px-1.5 pt-0.5 text-[11px] italic text-muted">
          {t('chat.agentActivity.toolsHidden', { count: hiddenTools })}
        </div>
      )}
    </div>
  );
});

// Isolated 1s timer so elapsed ticks re-render only this <span> and never
// re-render ActivityCard or its mounted ActivityRows.
const ElapsedClock = memo(function ElapsedClock({ startedAtMs }: { startedAtMs: number | null }) {
  const { t } = useTranslation();
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [mountedAt] = useState(() => Date.now());

  useEffect(() => {
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, []);

  const elapsedMs = Math.max(0, nowMs - (startedAtMs ?? mountedAt));
  const clock = formatActivityElapsedClock(elapsedMs, t('chat.agentActivity.dayShort'));
  return <span className="ml-auto shrink-0 font-mono text-[11px] text-muted">{clock}</span>;
});

// ===== Running card (states A/B): compact fixed-height viewport that never grows,
// or an expanded ~40vh internal scroller that auto-follows the tail. =====
// Compact running-card viewport cap ≈ 3 rows. The body height is min(content, cap):
// it grows downward from a single row (no reserved blank space) and only becomes a
// constant-height, bottom-following, top-fading viewport once content reaches the cap.
const COMPACT_CAP_PX = 110;
// True alpha mask for the compact body top fade: fades clipped older rows smoothly
// into any background without an opaque gradient overlay (which wraps back to 0% at
// its bottom edge on high-DPI displays under default `background-repeat: repeat`).
const COMPACT_TOP_FADE_MASK = 'linear-gradient(to bottom, transparent 0px, black 28px)';

/** Turns Agent Activity off (the Settings switch), from a running card's or an opened group's header. */
function DisableActivityButton({ onClick }: { onClick: () => void }) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={t('chat.agentActivity.disable')}
      title={t('chat.agentActivity.disable')}
      className="inline-flex size-6 shrink-0 items-center justify-center rounded-full border border-edge text-foreground/80 transition-colors hover:bg-foreground/[0.08] bg-field"
    >
      <X className="size-3.5" aria-hidden="true" />
    </button>
  );
}

const EMPTY_ACTIVITY_ROWS: ActivityRow[] = [];
const NOOP_LIVE_SUBSCRIBE = () => () => {};
const EMPTY_LIVE_SNAPSHOT_FALLBACK: LiveActivitySnapshot = { rows: EMPTY_ACTIVITY_ROWS, startedAt: null };
const GET_EMPTY_LIVE_SNAPSHOT = () => EMPTY_LIVE_SNAPSHOT_FALLBACK;

export const ActivityCard = memo(function ActivityCard({
  liveStore,
  rows: rowsProp,
  startedAtMs: startedAtMsProp = null,
  expanded,
  onToggleExpanded,
  showToolCalls,
  onToggleTools,
  onDisableActivity,
  statusLabel,
  onDepart,
  onBeforeLiveRowsCommit,
  onAfterLiveRowsCommit,
}: {
  liveStore?: LiveActivityStore;
  rows?: ActivityRow[];
  startedAtMs?: number | null;
  expanded: boolean;
  onToggleExpanded: () => void;
  showToolCalls: boolean;
  onToggleTools: () => void;
  onDisableActivity?: () => void;
  statusLabel?: string | null;
  /** Told when the card leaves the transcript, while it is still in the document (lib/transcriptMotion). */
  onDepart?: (node: HTMLElement, kind: DepartureKind) => void;
  /** Optional M1 glide bridge: capture transcript row positions before a live-store row commit grows the card. */
  onBeforeLiveRowsCommit?: () => void;
  /** Optional M1 glide bridge: pin + glide transcript rows after a captured live-store row commit. */
  onAfterLiveRowsCommit?: () => void;
}) {
  const { t } = useTranslation();
  const storeSnapshot = useSyncExternalStore(
    liveStore ? liveStore.subscribe : NOOP_LIVE_SUBSCRIBE,
    liveStore ? liveStore.getSnapshot : GET_EMPTY_LIVE_SNAPSHOT,
    liveStore ? liveStore.getSnapshot : GET_EMPTY_LIVE_SNAPSHOT,
  );
  const rows = liveStore ? storeSnapshot.rows : (rowsProp ?? EMPTY_ACTIVITY_ROWS);
  const startedAtMs = liveStore ? storeSnapshot.startedAt : startedAtMsProp;
  // The full view while it is open, and for the moment it takes to leave once closed.
  const full = useDisclosure(expanded);
  // The turn at work, at the transcript's tail: it enters as the working bubble
  // gives way to it, and fades as what settles the turn comes in.
  const rootRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const node = rootRef.current;
    if (!node || !onDepart) return undefined;
    return () => onDepart(node, 'working');
  }, [onDepart]);
  const scrollRef = useRef<HTMLDivElement>(null);
  const [following, setFollowing] = useState(true);
  // Compact body clipped at its cap → apply the top alpha fade mask so older rows
  // fade smoothly at the top edge. Below the cap (or fitting without clipping) the
  // body stays unmasked and exactly content-tall.
  const compactBodyRef = useRef<HTMLDivElement>(null);
  const compactContentRef = useRef<HTMLDivElement>(null);
  const [compactAtCap, setCompactAtCap] = useState(false);
  const compactAtCapRef = useRef(false);
  const liveMotionPendingRef = useRef(false);
  const liveMotionBridgeRef = useLatestRef({
    fullPresent: full.present,
    onBefore: onBeforeLiveRowsCommit,
    onAfter: onAfterLiveRowsCommit,
  });
  const handleBeforeLiveRowsCommit = useCallback(() => {
    const { fullPresent, onBefore } = liveMotionBridgeRef.current;
    if (!onBefore) {
      liveMotionPendingRef.current = false;
      return;
    }
    const atCap = fullPresent
      ? Boolean(
          scrollRef.current
          && scrollRef.current.clientHeight > 0
          && scrollRef.current.scrollHeight > scrollRef.current.clientHeight + 1,
        )
      : compactAtCapRef.current;
    if (atCap) {
      liveMotionPendingRef.current = false;
      return;
    }
    liveMotionPendingRef.current = true;
    onBefore();
  }, [liveMotionBridgeRef]);
  useLayoutEffect(() => {
    if (!liveMotionPendingRef.current) return;
    liveMotionPendingRef.current = false;
    liveMotionBridgeRef.current.onAfter?.();
  }, [rows, liveMotionBridgeRef]);

  // Auto-follow the tail in the expanded scroller unless the reader scrolled up.
  useEffect(() => {
    if (expanded && following && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [rows.length, expanded, following, showToolCalls]);

  // Measure whether older rows are actually clipped above the compact viewport — drives
  // the top fade mask. Observing both the viewport and its inner content wrapper catches
  // growth that happens after the viewport is already clamped at `COMPACT_CAP_PX` (and
  // top-direction overflow in `flex-col justify-end`, where `scrollHeight` does not
  // always exceed `clientHeight` across engines) without recreating the observer per row.
  useLayoutEffect(() => {
    if (full.present) return;
    const el = compactBodyRef.current;
    const content = compactContentRef.current;
    if (!el) return;
    const measure = () => {
      if (el.clientHeight <= 0) {
        compactAtCapRef.current = false;
        setCompactAtCap(false);
        return;
      }
      const style = getComputedStyle(el);
      const padY = (parseFloat(style.paddingTop) || 0) + (parseFloat(style.paddingBottom) || 0);
      const contentClipped = content ? content.offsetHeight + padY > el.clientHeight + 1 : false;
      const clipped = el.scrollHeight > el.clientHeight + 1 || contentClipped;
      compactAtCapRef.current = clipped;
      setCompactAtCap(clipped);
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    if (content) observer.observe(content);
    return () => observer.disconnect();
  }, [full.present]);

  return (
    <div
      ref={rootRef}
      data-transcript-row=""
      {...{ [ITEM_KEY_ATTRIBUTE]: 'activity-live', [WORKING_ATTRIBUTE]: '' }}
      className="flex w-full justify-start"
    >
      {liveStore && onBeforeLiveRowsCommit && (
        <BeforeCommit onBefore={handleBeforeLiveRowsCommit} token={rows} />
      )}
      <div className="flex w-full max-w-[min(92%,860px)] flex-col overflow-hidden rounded-2xl rounded-tl-md border border-mint/25 bg-background">
        {/* Header — the label/clock region toggles compact ↔ expanded; the eye pill
            (B) is a sibling button (never nested) that flips tool-row visibility. */}
        <div className="flex items-center gap-2 border-b border-mint/20 bg-mint/[0.09] px-3 py-2">
          <button
            type="button"
            onClick={onToggleExpanded}
            aria-expanded={expanded}
            className="flex min-w-0 flex-1 items-center gap-2 text-left"
          >
            <Loader2 className="size-3.5 shrink-0 animate-spin text-mint-ink" aria-hidden="true" />
            <span className="text-[12px] font-medium text-mint-ink">{statusLabel || t('chat.agentActivity.running')}</span>
            {rows.length > 0 && <span className="text-[12px] text-muted">· {stepLabel(t, rows.length)}</span>}
            <ElapsedClock startedAtMs={startedAtMs} />
          </button>
          <ToolsEyePill shown={showToolCalls} onToggle={onToggleTools} />
          {onDisableActivity && <DisableActivityButton onClick={onDisableActivity} />}
          {/* A disclosure control like the label beside it, so opening by either is the same tap. */}
          <button type="button" onClick={onToggleExpanded} aria-expanded={expanded} aria-label={t('chat.agentActivity.collapse')}>
            <ChevronDown
              className={clsx('size-3.5 shrink-0 text-muted transition-transform', expanded && 'rotate-180')}
              aria-hidden="true"
            />
          </button>
        </div>
        {full.present ? (
          // What opening the card shows (lib/transcriptMotion reveals it), and leaves in place once closed.
          // Keyed apart from the compact view, so each opening is a view of its own to show.
          <div
            ref={registerRevealNode}
            className={clsx('relative', full.closing && 'motion-disclose-leaving')}
            aria-hidden={full.closing || undefined}
            {...{ [REVEAL_ATTRIBUTE]: '' }}
          >
            <div
              ref={scrollRef}
              onScroll={() => {
                const el = scrollRef.current;
                if (!el) return;
                setFollowing(el.scrollHeight - el.scrollTop - el.clientHeight < 40);
              }}
              className="max-h-[40vh] overflow-y-auto px-1.5 py-1.5 [overflow-anchor:none]"
            >
              <ActivityRows rows={rows} showToolCalls={showToolCalls} variant="panel" />
            </div>
            {!following && (
              <button
                type="button"
                onClick={() => {
                  const el = scrollRef.current;
                  if (el) el.scrollTop = el.scrollHeight;
                  setFollowing(true);
                }}
                className="absolute bottom-2 left-1/2 -translate-x-1/2 rounded-full border border-mint/40 bg-background/90 px-2.5 py-1 text-[11px] font-medium text-mint-ink shadow-elevation-1 backdrop-blur"
              >
                {t('chat.agentActivity.jumpToLatest')}
              </button>
            )}
          </div>
        ) : (
          // Compact: body height = min(content, cap). Below the cap it is exactly
          // content-tall and grows downward as rows arrive (natural, like any new
          // message at the transcript tail) — no reserved blank space. At the cap it
          // clamps to a constant viewport with the newest rows pinned to the bottom
          // (justify-end) and older rows clipped + faded up. ``overflow-hidden`` clips
          // the top overflow; the tail auto-follow lives in the Transcript scroller.
          <div
            key="compact"
            ref={compactBodyRef}
            className={clsx('relative flex flex-col justify-end overflow-hidden px-1.5 py-1.5', full.closed && 'motion-summary-in')}
            style={compactAtCap ? {
              maxHeight: COMPACT_CAP_PX,
              maskImage: COMPACT_TOP_FADE_MASK,
              maskRepeat: 'no-repeat',
              WebkitMaskImage: COMPACT_TOP_FADE_MASK,
              WebkitMaskRepeat: 'no-repeat',
            } : { maxHeight: COMPACT_CAP_PX }}
          >
            <div ref={compactContentRef} className="shrink-0">
              <ActivityRows rows={rows} showToolCalls={showToolCalls} variant="compact-live" />
            </div>
          </div>
        )}
      </div>
    </div>
  );
});

/** The most skeleton rows a panel opens to while its steps load: about its 60vh cap on a phone. */
const SKELETON_ROWS_MAX = 16;

// ===== Collapsed chip (states C/D/E): a one-line summary that hugs the reply from
// above; click to expand into a full panel (header + scrollable rows, capped ~60vh). =====
export const ActivityChip = memo(function ActivityChip({
  group,
  expanded,
  loading,
  error,
  onToggleGroup,
  onRetryGroup,
  showToolCalls,
  onToggleTools,
  itemKey,
  itemFor,
  onDisableActivity,
}: {
  group: ActivityGroup;
  expanded: boolean;
  loading: boolean;
  error?: boolean;
  onToggleGroup: (group: ActivityGroup) => void;
  onRetryGroup?: (group: ActivityGroup) => void;
  showToolCalls: boolean;
  onToggleTools: () => void;
  /** Primitive transcript-item attributes (avoids allocating inline objects in Transcript). */
  itemKey?: string;
  itemFor?: string;
  /** Turns Agent Activity off, from the opened panel's header (as the running card offers it). The
   *  closed pill stays one control: a second one beside it would change its shape. */
  onDisableActivity?: () => void;
}) {
  const { t } = useTranslation();
  const handleToggle = () => onToggleGroup(group);
  const handleRetry = onRetryGroup ? () => onRetryGroup(group) : undefined;
  const rootItemAttributes = itemKey
    ? {
        'data-transcript-row': '',
        [ITEM_KEY_ATTRIBUTE]: itemKey,
        ...(itemFor ? { [ITEM_FOR_ATTRIBUTE]: itemFor } : {}),
      }
    : undefined;
  const StatusIcon =
    group.status === 'failed' ? AlertTriangle : group.status === 'interrupted' ? CircleSlash : CheckCircle2;

  let label: string;
  if (group.status === 'failed') {
    label = t('chat.agentActivity.failed', { count: group.steps });
  } else if (group.status === 'interrupted') {
    label = t('chat.agentActivity.interrupted', { count: group.steps });
  } else {
    const duration = group.durationMs != null && Number.isFinite(group.durationMs) && group.durationMs >= 0
      ? formatActivityElapsedClock(group.durationMs, t('chat.agentActivity.dayShort'))
      : '';
    label = `${t('chat.agentActivity.label')} · ${stepLabel(t, group.steps)}${duration ? ` · ${duration}` : ''}`;
  }

  // Opened while its rows load, the panel opens straight to their skeleton. When they land they fade in
  // where it was, while it fades out under them from however far it had shown (it waits a moment before it
  // shows, so a quick read never flashes it), then it goes: no frame of the panel is empty.
  const [phase, setPhase] = useState({ loading, expanded, landed: false });
  const [skeletonGone, setSkeletonGone] = useState(false);
  // The panel while it is open, and for the moment it takes to leave once closed.
  const panel = useDisclosure(expanded);
  if (phase.loading !== loading || phase.expanded !== expanded) {
    setPhase({ loading, expanded, landed: expanded && phase.expanded && phase.loading && !loading });
    setSkeletonGone(false);
  }
  const handingOver = phase.landed && !loading && !skeletonGone;
  const skeletonRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const el = skeletonRef.current;
    if (!handingOver || !el) return undefined;
    if (!canAnimate(el)) {
      void Promise.resolve().then(() => setSkeletonGone(true));
      return undefined;
    }
    const fade = el.animate([{ opacity: 1 }, { opacity: 0 }], { ...motionTiming('fast', 'exit'), fill: 'forwards' });
    void fade.finished.then(() => setSkeletonGone(true), () => {});
    return () => fade.cancel();
  }, [handingOver]);
  const skeleton = (loading || handingOver) && (
    // The steps are counted before they are read: the panel opens straight to as many rows as there are
    // (to its height cap), the rows take their place when they land, and whatever height is left over
    // settles with the rows below on the same curve (lib/transcriptMotion), so the panel never grows twice.
    // Handing over, it lies under the rows, out of the layout, and is no longer busy; it fades by this box,
    // on top of its own reveal, so one that had not shown yet stays unseen.
    <div
      ref={skeletonRef}
      aria-hidden={loading ? undefined : true}
      className={clsx(!loading && 'pointer-events-none absolute inset-x-1.5 top-1.5 bottom-1.5 overflow-hidden')}
    >
      <SkeletonShimmer label={t('chat.agentActivity.loading')} aria-busy={loading ? 'true' : undefined} className="flex flex-col gap-0.5">
        {Array.from({ length: Math.max(1, Math.min(group.steps, SKELETON_ROWS_MAX)) }, (_, index) => (
          <div key={index} className="flex items-center gap-2 px-1.5 py-1 text-[11px]">
            <Skeleton className="size-3.5 rounded" />
            <Skeleton className="h-[1lh] w-12" />
            <Skeleton className={clsx('h-[1lh]', index % 3 === 0 ? 'w-1/2' : index % 3 === 1 ? 'w-2/3' : 'w-2/5')} />
          </div>
        ))}
      </SkeletonShimmer>
    </div>
  );
  const body = loading ? null : group.rows && group.rows.length > 0 ? (
    <ActivityRows rows={group.rows} showToolCalls={showToolCalls} variant="panel" />
  ) : error ? (
    // A transient detail-fetch failure — show a retry, not a misleading "no
    // activity", since the summary already counted steps.
    <div className="flex items-center justify-between gap-2 px-1.5 py-2 text-[12px] text-muted">
      <span>{t('chat.agentActivity.loadFailed')}</span>
      {handleRetry && (
        <button
          type="button"
          onClick={handleRetry}
          className="shrink-0 rounded-md border border-edge px-2 py-0.5 text-[11px] font-medium text-cyan-ink transition-colors bg-field hover:bg-field-hover active:bg-field-hover"
        >
          {t('chat.agentActivity.retry')}
        </button>
      )}
    </div>
  ) : (
    <div className="px-1.5 py-2 text-[12px] text-muted">{t('chat.agentActivity.empty')}</div>
  );

  // The pill: the chip closed. While the panel is open (and while it leaves) an inert copy of it waits,
  // unseen, where the pill will be, so closing cross-fades into it and opening out of it. Only its frame (its
  // fill, border and chevron) cross-fades; its icon and label are the panel head's, which move onto them and
  // then hand over in one frame, so the two are never drawn over each other (lib/transcriptMotion).
  const pillShape = 'inline-flex w-fit max-w-full items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px]';
  const pillTone = group.status === 'failed'
    ? 'border-destructive/30 bg-destructive/[0.06]'
    : group.status === 'interrupted'
      ? 'border-gold/30 bg-gold/[0.07]'
      : 'border-mint/25 bg-mint/[0.07]';
  const pillClassName = clsx(
    pillShape,
    pillTone,
    'transition-colors',
    group.status === 'failed' ? 'hover:bg-destructive/[0.1]' : group.status === 'interrupted' ? 'hover:bg-gold/[0.12]' : 'hover:bg-mint/[0.12]',
  );
  const pillContent = (copy = false) => {
    const frame = copy ? { [SUMMARY_FRAME_ATTRIBUTE]: '' } : {};
    return (
      <>
        {copy && <span {...frame} className={clsx('absolute -inset-px rounded-full border opacity-0', pillTone)} />}
        <StatusIcon data-transcript-shared="icon" className={clsx('relative size-3.5 shrink-0', STATUS_TINT[group.status], copy && 'opacity-0')} aria-hidden="true" />
        <span data-transcript-shared="label" className={clsx('relative min-w-0 truncate font-medium text-foreground/90', copy && 'opacity-0')}>{label}</span>
        <ChevronDown {...frame} className={clsx('relative size-3.5 shrink-0 text-muted', copy && 'opacity-0')} aria-hidden="true" />
      </>
    );
  };

  return (
    <div {...rootItemAttributes} className="flex w-full justify-start">
      <div className="relative flex w-full max-w-[min(92%,860px)] flex-col gap-1">
        {!panel.present ? (
          <button
            type="button"
            onClick={handleToggle}
            aria-expanded={false}
            title={t('chat.agentActivity.expand')}
            className={pillClassName}
          >
            {pillContent()}
          </button>
        ) : (
          // Expanded: a full panel card. Header bar carries the status/label (toggles
          // collapse), the B eye pill, and a collapse chevron; body is the ~60vh
          // capped, top-anchored scroller (C).
          // What opening the chip shows (lib/transcriptMotion reveals it).
          <div
            ref={registerRevealNode}
            {...{ [REVEAL_ATTRIBUTE]: '' }}
            aria-hidden={panel.closing || undefined}
            className={clsx('w-full overflow-hidden rounded-xl rounded-tl-md border border-edge bg-foreground/[0.02] shadow-elevation-0', panel.closing && 'motion-disclose-leaving')}
          >
            <div {...{ [SUMMARY_HEAD_ATTRIBUTE]: '' }} className={clsx('flex items-center gap-2 border-b px-3 py-2', statusChipClasses(group.status))}>
              <button
                type="button"
                onClick={handleToggle}
                aria-expanded={expanded}
                title={t('chat.agentActivity.collapse')}
                className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
              >
                <StatusIcon data-transcript-shared="icon" className={clsx('size-3.5 shrink-0', STATUS_TINT[group.status])} aria-hidden="true" />
                <span data-transcript-shared="label" className="min-w-0 truncate text-[12px] font-medium text-foreground/90">{label}</span>
              </button>
              <ToolsEyePill shown={showToolCalls} onToggle={onToggleTools} />
              {onDisableActivity && <DisableActivityButton onClick={onDisableActivity} />}
              <button type="button" onClick={handleToggle} aria-label={t('chat.agentActivity.collapse')}>
                <ChevronDown className="size-3.5 shrink-0 rotate-180 text-muted" aria-hidden="true" />
              </button>
            </div>
            <div className="relative max-h-[60vh] overflow-y-auto px-1.5 py-1.5">
              {skeleton}
              {body && <div className={clsx('relative', phase.landed && 'motion-appear')}>{body}</div>}
            </div>
          </div>
        )}
        {panel.present && (
          <span aria-hidden="true" inert data-transcript-summary="" className={clsx(pillShape, 'pointer-events-none absolute left-0 top-0 z-[1] border-transparent')}>
            {pillContent(true)}
          </span>
        )}
      </div>
    </div>
  );
});
