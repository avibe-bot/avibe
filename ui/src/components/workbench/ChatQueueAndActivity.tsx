import { memo, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate } from 'react-router-dom';
import { Activity, ArrowRight, Bot, ChevronDown, ChevronRight, Clock, Eye, Image as ImageIcon, Loader2, MapPin, MessageSquareQuote, Terminal, Undo2, X } from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import type { TFunction } from 'i18next';
import clsx from 'clsx';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import type { SessionActivityItemKind, SessionActivityState, SessionRuntimeState, WorkbenchMessage } from '../../context/ApiContext';
import { annotationStandIn, annotationTitleKey, readAnnotationView } from '../../lib/annotationView';
import { readMessageAttachments } from '../../lib/messageAttachments';
import { formatRelativeTime } from '../../lib/relativeTime';
import { activityItemKind, activityKindI18nKey, activityReturnI18nKey, harnessNavPath, isQueuedRun, resolveActivityLabel, sortBackgroundActivities } from '../../lib/backgroundActivity';
import { settingsOverlayContinuationState } from '../../lib/settingsOverlay';
import { MODEL_HUB_SETTINGS_PATH } from '../settings/models/modelHubRoutes';
import { transcriptRowKey } from './usePendingSends';
import { Button } from '../ui/button';
import { Popover, PopoverContent, PopoverTrigger } from '../ui/popover';
import { StatusPill } from '../visual';
import { QueuedAttachmentGroup, QueuedAttachmentSheet } from './QueuedAttachments';
import { RowSign } from './topics/RowSign';
import { backendDisplayLabel } from '@/lib/agentBackends';

const NO_PENDING_ROWS: ReadonlySet<string> = new Set();

// Pending send-while-busy messages, shown between the transcript and the
// composer. Queued work is visually grouped; editable Deliveries stay
// independently removable. Unconfirmed steers remain visible but read-only,
// and compatible rows merge only at claim time.
// One queued message. Its text is a single truncated line by default; clicking
// it expands to the full wrapped text (and clicking again collapses it) so a
// long queued prompt can be read without sending it.
const isQueueDeliveryFenced = (item: WorkbenchMessage) =>
  item.state === 'pending_steer' || item.state === 'steering' || item.state === 'reconciling_steer';

export const QueueRow: React.FC<{
  item: WorkbenchMessage;
  onRemove: (id: string) => void;
  onRecall: (item: WorkbenchMessage) => void;
  /** In a Bot's conversation removing a row means not sending it (no queue there). */
  inBotConversation?: boolean;
  /** A message the reader just sent that the server has not queued yet
   *  (usePendingSends): drawn as sending, with nothing to recall or remove. */
  pending?: boolean;
  /** The server has not answered it at all: pale. */
  sending?: boolean;
}> = ({ item, onRemove, onRecall, inBotConversation = false, pending = false, sending = pending }) => {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  // Sent from here: it rises into the queue as a sent message rises into the
  // conversation (docs/plans/web-ui-motion.md M1), and keeps that entrance when
  // the server's row takes its place.
  const [sentHere] = useState(pending);
  // The row's own focusable anchor. An attachment control that stops existing —
  // the disclosure once there is nothing left to disclose, or the third inline
  // preview once the window is too narrow for it — hands focus here rather than
  // letting the browser drop it to the document. It is the right destination
  // because it is the row's stable inspection control: still on the same row,
  // still about the same queued message, and harmless to activate by accident,
  // which Remove and Send are not.
  const textRef = useRef<HTMLDivElement>(null);
  // A plain selectable element (not a <button>) so desktop users can drag-select
  // the text; a click still toggles expand/collapse — unless the click ended a
  // text selection, in which case we leave the selection alone.
  const toggle = () => {
    if (window.getSelection()?.toString()) return;
    setExpanded((v) => !v);
  };
  // Offer recall only for the user's own text-only queued prompts:
  //  - harness/scheduled rows (source !== 'user') carry provenance flush_queue
  //    needs (suppress-delivery, native-id dedupe) that a plain recall would drop;
  //  - recall can't carry uploaded files (content.attachments), so an attachment
  //    row would silently lose them. Editable queued rows can still be deleted;
  //    unconfirmed steers cannot be recalled or removed.
  const att = (item.content as Record<string, unknown> | undefined)?.attachments;
  const hasAttachments = Array.isArray(att) && att.length > 0;
  const fenced = isQueueDeliveryFenced(item);
  const canRecall = item.source === 'user' && !hasAttachments && !fenced && !pending;
  // Rule 08: a queued annotation belongs to the strip and nowhere else, so the
  // strip is where it has to be identifiable. Same title as the card it will
  // become, so the row the user is looking at and the bubble that replaces it
  // read as one thing rather than two.
  //
  // Read straight from the content rather than through ``chatRowKind``: this
  // row's type is ``queued`` by definition — that is precisely why it is here
  // and not in the transcript — so the transcript's mapper would (correctly)
  // classify it as anything but an annotation. The display record is on the row
  // from the moment it is queued; only its type changes when the flush lands.
  const annotationView = readAnnotationView(item.content);
  // ``item.text`` is the annotator's authored words and nothing else, by
  // contract — so an annotation that is only a highlight or only a boxed region
  // has none, and would sit here as a title, a separator, and empty space.
  const standIn = annotationView && annotationStandIn(annotationView, item.text, hasAttachments);
  // The files waiting to be sent with this message, previewed on the row itself.
  // Held separately from ``hasAttachments`` above, which answers a different
  // question (can this row be recalled) and must keep answering it for an
  // attachment this renderer cannot draw.
  const attachments = readMessageAttachments(item.content);
  const [attachmentsOpen, setAttachmentsOpen] = useState(false);
  // A queued row whose author wrote no words: the files ARE the message, so the
  // first one names it. This is the same job the screenshot stand-in does, done
  // with the real thing — so the stand-in's generic word is only reached when
  // there is nothing renderable to name.
  //
  // "No words" is judged on trimmed text, the way empty text is judged everywhere
  // else: a lone newline or a space left over from a paste is not a message, and
  // a row carrying one would otherwise render a blank line where its filename
  // belongs. The stored text is untouched — this decides what to show, not what
  // was written.
  const showScreenshotStandIn = standIn?.kind === 'screenshot' && attachments.length === 0;
  const wordless = !item.text?.trim();
  const named = wordless && standIn?.kind !== 'quote' && attachments.length > 0 ? attachments[0] : null;
  const summary =
    named &&
    (attachments.length > 1
      ? t('chat.queue.attachments.summary', {
          name: named.name || t('chat.queue.attachments.untitled'),
          count: attachments.length - 1,
        })
      : named.name || t('chat.queue.attachments.untitled'));
  const hasExpandedContent = expanded || attachmentsOpen;
  return (
    <div
      data-queue-row="true"
      aria-busy={fenced || pending}
      className={clsx(
        sending && 'opacity-60',
        sentHere && 'motion-rise-in',
        'relative flex gap-2 px-2.5 py-1.5 transition-[background-color,box-shadow,border-radius,opacity] hover:z-10 hover:rounded-lg hover:bg-wash hover:ring-1 hover:ring-border focus-within:z-10 focus-within:rounded-lg focus-within:bg-wash focus-within:ring-1 focus-within:ring-border motion-reduce:transition-none',
        hasExpandedContent ? 'items-start' : 'items-center',
        // Wrapping is enabled only while the remainder is disclosed. A collapsed
        // row therefore cannot wrap at any width — the one thing that could make
        // it taller than a text-only row is off unless the reader asked for it.
        attachmentsOpen && 'flex-wrap',
      )}
    >
      <div
        ref={textRef}
        role="button"
        tabIndex={0}
        onClick={toggle}
        onKeyDown={(e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            setExpanded((v) => !v);
          }
        }}
        aria-expanded={expanded}
        className={clsx(
          'min-w-0 flex-1 cursor-pointer select-text text-left text-[12px] leading-6 text-foreground',
          expanded ? 'self-center whitespace-pre-wrap break-words' : 'truncate',
        )}
      >
        {annotationView && (
          <>
            <span className="mr-2 inline-flex items-center gap-[5px] align-middle text-[10.5px] font-medium text-cyan-ink">
              <MessageSquareQuote className="size-[11px] shrink-0" />
              {t(annotationTitleKey(annotationView.direction))}
            </span>
            {(!wordless || standIn?.kind === 'quote' || showScreenshotStandIn || summary) && (
              <span className="mr-2 text-[11px] text-muted">·</span>
            )}
          </>
        )}
        {/* Same trimmed judgement as ``wordless`` above, so a row whose text is
            only a stray newline neither draws a separator with nothing after it
            nor pushes its filename onto a second line once expanded. */}
        {wordless ? null : item.text}
        {standIn?.kind === 'quote' && (
          // The card's own quote treatment (pin + muted), flattened to the one
          // line the strip has room for.
          <span className="inline-flex items-center gap-[5px] align-middle text-muted">
            <MapPin className="size-[11px] shrink-0" />
            {standIn.quote}
          </span>
        )}
        {showScreenshotStandIn && (
          <span className="inline-flex items-center gap-[5px] align-middle text-muted">
            <ImageIcon className="size-[11px] shrink-0" />
            {t('chat.annotation.screenshot')}
          </span>
        )}
        {summary && <span className="text-muted">{summary}</span>}
      </div>
      <RowSign count={0} seen={Boolean(item.seen_at && !item.seen_over)} />
      {/* A sibling of the text, never a child of it: a preview or a disclosure
          click cannot reach the expand/collapse handler above, so inspecting an
          attachment never also rewrites the row it is on. */}
      <QueuedAttachmentGroup
        attachments={attachments}
        expanded={attachmentsOpen}
        onToggle={() => setAttachmentsOpen((v) => !v)}
        onFocusEscape={() => textRef.current?.focus()}
      />
      {attachmentsOpen && <QueuedAttachmentSheet attachments={attachments} />}
      {canRecall && (
        <Button
          type="button"
          variant="ghost"
          size="icon"
          onClick={() => onRecall(item)}
          aria-label={t('chat.queue.recall')}
          title={t('chat.queue.recall')}
          className="size-6 shrink-0 text-muted hover:text-foreground"
        >
          <Undo2 className="size-3.5" />
        </Button>
      )}
      <Button
        type="button"
        variant="ghost"
        size="icon"
        onClick={() => onRemove(item.id)}
        disabled={fenced || pending}
        aria-label={t(inBotConversation ? 'bots.conversation.cancelSend' : 'chat.queue.remove')}
        title={t(inBotConversation ? 'bots.conversation.cancelSend' : 'chat.queue.remove')}
        className="size-6 shrink-0 text-muted hover:text-destructive-ink"
      >
        <X className="size-3.5" />
      </Button>
    </div>
  );
};

// Kind glyph + color tint per unified banner item. Backend activities and the
// three harness sources each get a distinct icon and soft-tinted box (design:
// mint / cyan / gold / violet, via the established bg-<color>/15 pattern).
const ACTIVITY_ITEM_ICON: Record<SessionActivityItemKind, LucideIcon> = {
  backend_activity: Terminal,
  watch: Eye,
  task: Clock,
  agent_run: Bot,
};

const ACTIVITY_ITEM_TINT: Record<SessionActivityItemKind, string> = {
  backend_activity: 'bg-mint/15 text-mint-ink',
  watch: 'bg-cyan/15 text-cyan-ink',
  task: 'bg-gold/15 text-gold-ink',
  agent_run: 'bg-violet/15 text-violet-ink',
};

// One expanded popover row: colored kind icon box + two-line label / subtitle.
// Backend activities are display-only with a colored status word (no landing
// page); harness rows navigate to their Harness surface on click.
// A Bot's conversation never calls anything queued (docs/plans/bots.md D4): a
// delegated message that has not started yet is one waiting there.
const activityKindLabel = (
  t: TFunction,
  item: SessionActivityState,
  inBotConversation: boolean,
): string => {
  const key = activityKindI18nKey(item);
  return inBotConversation && key === 'agentRunQueued'
    ? t('bots.conversation.waitingMessage')
    : t(`chat.activities.kind.${key}`);
};

const ActivityRow: React.FC<{
  item: SessionActivityState;
  onNavigate: (item: SessionActivityState) => void;
  inBotConversation: boolean;
}> = ({ item, onNavigate, inBotConversation }) => {
  const { t } = useTranslation();
  const kind = activityItemKind(item);
  const Icon = ACTIVITY_ITEM_ICON[kind];
  const kindLabel = activityKindLabel(t, item, inBotConversation);
  const label = resolveActivityLabel(item, kindLabel);
  const relative = formatRelativeTime(item.since ?? item.started_at, t);
  const isHarness = kind !== 'backend_activity';
  // A queued delegated run is waiting, not executing — mute its icon box so it
  // cannot read as in-progress (its kind label already says "Queued message").
  const queued = isQueuedRun(item);
  const returnKey = activityReturnI18nKey(item);
  const subtitle =
    kind === 'backend_activity' && item.backend
      ? `${backendDisplayLabel(item.backend, null, t('common.removedAssistant'))} · ${relative}`
      : returnKey
        ? `${relative} · ${t(`chat.activities.return.${returnKey}`)}`
        : relative;
  const body = (
    <>
      <span
        className={clsx(
          'flex size-8 shrink-0 items-center justify-center rounded-lg',
          queued ? 'bg-surface-2 text-muted' : ACTIVITY_ITEM_TINT[kind],
        )}
      >
        <Icon className="size-4" aria-hidden="true" />
      </span>
      <span className="flex min-w-0 flex-1 flex-col text-left">
        <span className="truncate text-[13px] font-medium text-foreground">
          <span className="text-muted">{kindLabel} · </span>
          {label}
        </span>
        <span className="truncate text-[11px] text-muted">{subtitle}</span>
      </span>
      {isHarness ? (
        <ChevronRight className="size-4 shrink-0 self-center text-muted" aria-hidden="true" />
      ) : (
        <span className="shrink-0 self-center text-[11px] font-medium text-mint-ink">
          {t('chat.activities.status.running')}
        </span>
      )}
    </>
  );
  if (!isHarness) {
    return <div className="flex items-center gap-2.5 rounded-lg px-2 py-1.5">{body}</div>;
  }
  return (
    <button
      type="button"
      onClick={() => onNavigate(item)}
      title={t('chat.activities.openHarness', { kind: kindLabel })}
      aria-label={t('chat.activities.openHarness', { kind: kindLabel })}
      className="flex w-full items-center gap-2.5 rounded-lg px-2 py-1.5 transition-colors hover:bg-wash"
    >
      {body}
    </button>
  );
};

// The unified background-work banner: always ONE pill (count = union size); a
// click expands an UPWARD popover (req 1) of per-kind rows sorted running-first
// (req 5), max-height ~340 with internal scroll (req 3). Hidden entirely when
// the global toggle is off (req 2) or the union is empty (current behavior).
export const ActivityStrip = memo(function ActivityStrip({ state, sessionId, enabled, inBotConversation }: {
  state: SessionRuntimeState;
  sessionId: string;
  enabled: boolean;
  inBotConversation: boolean;
}) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const active = useMemo(
    () => sortBackgroundActivities(state.background_activities),
    [state.background_activities],
  );
  const pendingOutputs = state.pending_activity_output_count;
  if (!enabled) return null;
  if (active.length === 0 && pendingOutputs === 0) return null;

  const first = active[0];
  const firstLabel = first
    ? resolveActivityLabel(first, activityKindLabel(t, first, inBotConversation))
    : '';
  // Mute the pill only when the banner consists SOLELY of queued delegated
  // runs — a waiting message must not glow like live work. Any running item,
  // watch, or task in the union keeps today's active treatment (pending items
  // tie on rank and order by time, so checking only the headline row would
  // mute a banner that still contains an enabled watch or scheduled task).
  const queuedOnly = active.length > 0 && active.every(isQueuedRun);
  const expandable = active.length > 0;
  const navigateTo = (path: string) => {
    setOpen(false);
    navigate(path);
  };

  const pill = (
    <StatusPill
      tone={queuedOnly ? 'idle' : 'running'}
      role="status"
      aria-live="polite"
      className={clsx(
        'min-h-7 min-w-0 max-w-full gap-2 px-3 py-1 text-[11px] font-normal',
        expandable && 'cursor-pointer select-none',
      )}
      indicator={
        active.length > 0 ? (
          <Activity
            className={clsx('size-3.5 shrink-0', queuedOnly ? 'text-muted' : 'text-mint-ink')}
            aria-hidden="true"
          />
        ) : (
          <Loader2 className="size-3.5 shrink-0 animate-spin text-mint-ink" aria-hidden="true" />
        )
      }
      label={
        <>
          <span className="min-w-0 truncate text-muted" title={firstLabel || undefined}>
            {active.length > 0
              ? t('chat.activities.running', { count: active.length })
              : t('chat.activities.delivering', { count: pendingOutputs })}
            {firstLabel ? ` · ${firstLabel}` : ''}
          </span>
          {expandable ? (
            <ChevronDown
              className={clsx('size-3.5 shrink-0 text-muted transition-transform', open && 'rotate-180')}
              aria-hidden="true"
            />
          ) : null}
        </>
      }
    />
  );

  return (
    <div className="shrink-0 px-4 py-2 md:px-8">
      <div className="mx-auto w-full max-w-[1080px]">
        {expandable ? (
          <Popover open={open} onOpenChange={setOpen}>
            <PopoverTrigger asChild>
              <button
                type="button"
                aria-label={t('chat.activities.toggle')}
                className="block w-fit max-w-[min(420px,100%)] rounded-full outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                {pill}
              </button>
            </PopoverTrigger>
            <PopoverContent
              side="top"
              align="start"
              sideOffset={8}
              // Spec req 1: anchor to the pill's top edge and never open downward
              // (a downward flip would cover the composer). Disable Radix
              // collision flipping so the popover stays above even when zoomed.
              avoidCollisions={false}
              className="flex max-h-[340px] w-[420px] max-w-[calc(100vw-2rem)] flex-col overflow-hidden rounded-lg p-0"
            >
              <div className="flex max-h-[300px] flex-col gap-0.5 overflow-y-auto p-1">
                {active.map((item) => (
                  <ActivityRow
                    key={item.id}
                    item={item}
                    onNavigate={(it) => navigateTo(harnessNavPath(it, sessionId))}
                    inBotConversation={inBotConversation}
                  />
                ))}
              </div>
              <button
                type="button"
                onClick={() => navigateTo('/harness')}
                className="flex shrink-0 items-center justify-center gap-1 border-t border-border/60 px-2 py-2 text-[12px] font-medium text-cyan-ink transition-colors hover:bg-wash"
              >
                {t('chat.activities.manageInHarness')}
                <ArrowRight className="size-3.5" aria-hidden="true" />
              </button>
            </PopoverContent>
          </Popover>
        ) : (
          pill
        )}
      </div>
    </div>
  );
});

/** Opens Models from the queue strip, for those who manage the instance; nothing for anyone else,
 *  whose failure notice already says who can fix it. */
const QueueOpenModels: React.FC = () => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  const { capabilities } = useInstanceAuthorization();
  if (!capabilities.can_manage_instance) return null;
  return (
    <Button
      type="button"
      variant="ghost"
      size="sm"
      onClick={() => navigate(MODEL_HUB_SETTINGS_PATH, { state: settingsOverlayContinuationState(location) })}
      className="h-6 justify-center px-2 text-[11px] text-cyan-ink"
    >
      {t('chat.queue.openModels')}
      <ArrowRight className="size-3" aria-hidden="true" />
    </Button>
  );
};

/** Sends the server has not placed yet (usePendingSends' "undecided"): a quiet line by the composer,
 *  so the message is visibly on its way without being drawn in a place it may not end up in. */
export const PendingSendLine = memo(function PendingSendLine({ rows }: { rows: WorkbenchMessage[] }) {
  const { t } = useTranslation();
  if (rows.length === 0) return null;
  return (
    <div className="shrink-0 px-4 md:px-8" role="status">
      <div className="mx-auto flex w-full max-w-[1080px] flex-col gap-0.5 px-3 pb-1.5">
        {rows.map((row) => (
          <span key={transcriptRowKey(row)} className="flex min-w-0 items-center gap-1.5 text-[11.5px] text-muted">
            <Loader2 className="size-3 shrink-0 animate-spin" aria-hidden="true" />
            <span className="shrink-0">{t('chat.pendingSend.sending')}</span>
            <span className="min-w-0 truncate text-foreground/70">{row.text}</span>
          </span>
        ))}
      </div>
    </div>
  );
});

/** Hold reasons that mean "no model to run on" (modules/agents/model_hub.py), not a failed start. */
const NO_MODEL_RETRY_REASONS: ReadonlySet<string> = new Set(['model_supply_refusal', 'model_hub_disabled']);

const LEFTOVER_HINT_DELAY_MS = 40_000;

/** True once 40 s have passed since `leftoverSince` (clamped to 40 s from first observation if the device clock lags),
 *  and false immediately when `leftoverSince` clears. */
function useLeftoverHoldReady(leftoverSince: string | null | undefined): boolean {
  const [readySince, setReadySince] = useState<string | null>(null);
  const seenRef = useRef<{ since: string; at: number } | null>(null);

  useEffect(() => {
    if (!leftoverSince) {
      seenRef.current = null;
      return;
    }
    const now = Date.now();
    if (seenRef.current?.since !== leftoverSince) {
      seenRef.current = { since: leftoverSince, at: now };
    }
    const parsed = Date.parse(leftoverSince);
    const start = Number.isFinite(parsed) ? Math.min(parsed, seenRef.current.at) : seenRef.current.at;
    const showAt = start + LEFTOVER_HINT_DELAY_MS;
    const markReady = () => setReadySince(leftoverSince);
    const timer = window.setTimeout(markReady, Math.max(0, showAt - now));
    const onVisible = () => {
      if (document.visibilityState === 'visible' && Date.now() >= showAt) markReady();
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [leftoverSince]);

  return Boolean(leftoverSince && readySince === leftoverSince);
}

const isWaitingForModel = (item: WorkbenchMessage) => item.waits_for_model === true;
// Words whose model has just come wait for another chat that goes first, with no retry of their own.
const isHeld = (item: WorkbenchMessage) => item.requires_explicit_retry === true || isWaitingForModel(item);

export const QueueStrip = memo(function QueueStrip({ queue, onRemove, onRecall, onSendNow, sendingNow = false, botName = null, pendingIds = NO_PENDING_ROWS, sendingIds = pendingIds, rows = queue, leftoverSince = null, hasWaitingUser = false }: {
  queue: WorkbenchMessage[];
  onRemove: (id: string) => void;
  onRecall: (item: WorkbenchMessage) => void;
  onSendNow: () => void;
  sendingNow?: boolean;
  /** A Bot's conversation, by the Bot's name. The user's messages there are P1
   *  (docs/plans/bots.md D4): a row here is one still being steered in, or one
   *  the Bot's Turn refused, which reaches the Bot when that Turn ends. The strip
   *  says so, as waiting for the Bot, and never calls it a queue. */
  botName?: string | null;
  /** Rows the reader just sent that the server has not queued yet. */
  pendingIds?: ReadonlySet<string>;
  /** Those of them it has not answered yet. */
  sendingIds?: ReadonlySet<string>;
  /** The rows drawn, when some of `queue` is hidden (a Bot's queued Harness input
   *  with "Hide details" on, docs/plans/bots.md D5). Send now keeps reading the
   *  whole `queue`: it promotes the real head, which may be a hidden row. A hidden
   *  row that is held is never drawn, but the strip still says why it is stuck. */
  rows?: WorkbenchMessage[];
  /** UTC ISO time while pre-restart work still holds the Session; absent once released. */
  leftoverSince?: string | null;
  hasWaitingUser?: boolean;
}) {
  const { t } = useTranslation();
  const leftoverReady = useLeftoverHoldReady(leftoverSince);
  if (queue.length === 0 && !hasWaitingUser) return null;
  // The holds that explain what is drawn: the drawn rows' own, or that of a hidden head they all
  // wait behind. A hidden hold further back explains nothing drawn. With no row drawn, every hold counts.
  const head = queue[0];
  const behindHiddenHold = head !== undefined && isHeld(head) && !rows.includes(head);
  const held = (rows.length === 0 ? queue : behindHiddenHold ? [head] : rows).filter(isHeld);
  const retryRequired = held.length > 0;
  const userWaiting = hasWaitingUser || rows.some((item) => (item.source ?? item.author) === 'user')
    || queue.some((item) => (item.source ?? item.author) === 'user' && (item.next_turn === true || item.state === 'reserved' || item.state === 'pending_steer' || item.state === 'steering'));
  const showLeftoverHint = !retryRequired && leftoverReady && userWaiting;
  if (rows.length === 0 && !retryRequired) {
    return showLeftoverHint
      ? <div className="shrink-0 px-4 md:px-8"><p className="mx-auto w-full max-w-[1080px] px-3 pb-1.5 text-[11px] text-muted">{t('chat.queue.leftoverHint')}</p></div>
      : null;
  }
  // An input held because its Agent cannot run, whose notice offers Continue on Vibey
  // (``agent_unavailable``), is continued there rather than by fixing a startup error.
  // Any other hold keeps the general guidance, so the special copy needs every hold to
  // share the reason.
  const agentUnavailable = retryRequired && held.every((item) => item.retry_reason === 'agent_unavailable');
  // An input held because there is no model to run it on (``model_supply_refusal``, or the
  // operator switched the Model Hub off) did not crash: it waits for a model. Rows carrying
  // ``waits_for_model`` go by themselves once their chat has a model, so when every hold
  // explaining the strip carries it there is no Send now—only Models for a reader who can open it.
  const waitsForModel = retryRequired && held.every(isWaitingForModel);
  const noModel = retryRequired && held.every((item) => isWaitingForModel(item) || NO_MODEL_RETRY_REASONS.has(String(item.retry_reason)));
  const offerModels = noModel && held.every((item) => isWaitingForModel(item) || item.retry_reason === 'model_supply_refusal');
  const headFenced = head !== undefined && isQueueDeliveryFenced(head);
  const busy = sendingNow || headFenced;
  // Rows still being sent are not the server's yet: with nothing else there,
  // there is nothing to send now.
  const nothingQueued = queue.every((item) => pendingIds.has(item.id));
  const buttonBusy = sendingNow || headFenced;
  const waiting = rows.some((item) => !isQueueDeliveryFenced(item));
  const hideSendNow = waitsForModel || (Boolean(leftoverSince) && !retryRequired);
  const title = retryRequired
    ? t(noModel ? 'chat.queue.waitingForModel' : 'chat.queue.retryRequired', { count: rows.length || held.length })
    : botName
      ? t(waiting ? 'bots.conversation.notDelivered' : 'bots.conversation.delivering', { name: botName, count: rows.length })
      : t('chat.queue.title', { count: rows.length });
  return (
    <div className="motion-appear shrink-0 px-4 md:px-8">
      <div className="mx-auto w-full max-w-[1080px] rounded-xl border border-cyan/25 bg-cyan/[0.04] p-2">
        <div className="flex items-center justify-between px-1 pb-1.5">
          <span className="inline-flex items-center gap-1.5 font-mono text-[10px] font-bold uppercase tracking-[0.1em] text-cyan-ink">
            <Clock className="size-3" />
            {title}
          </span>
          {(offerModels || !hideSendNow) && (
            <span className="inline-flex items-center gap-1">
              {offerModels && <QueueOpenModels />}
              {!hideSendNow && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={onSendNow}
                  disabled={busy || nothingQueued}
                  aria-busy={buttonBusy}
                  className="h-6 min-w-[60px] justify-center px-2 text-[11px] text-cyan-ink"
                >
                  {busy ? (
                    <>
                      <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
                      {t('chat.queue.sendingNow')}
                    </>
                  ) : (
                    t('chat.queue.sendNow')
                  )}
                </Button>
              )}
            </span>
          )}
        </div>
        {retryRequired && (
          <p className="px-1 pb-1.5 text-[11px] text-muted">
            {t(waitsForModel
              ? 'chat.queue.waitsForModelHint'
              : agentUnavailable
                ? 'chat.queue.retryHintAgentUnavailable'
                : noModel
                  ? 'chat.queue.retryHintNoModel'
                  : 'chat.queue.retryHint')}
          </p>
        )}
        {showLeftoverHint && (
          <p className="px-1 pb-1.5 text-[11px] text-muted">{t('chat.queue.leftoverHint')}</p>
        )}
        {/* Why the user's own message is still here: the Bot's Turn refused it. A
            message from another Bot or Agent waits behind the user's by design. */}
        {botName && !retryRequired && !showLeftoverHint && rows.some((item) => item.source === 'user' && !isQueueDeliveryFenced(item)) && (
          <p className="px-1 pb-1.5 text-[11px] text-muted">{t('bots.conversation.notDeliveredHint', { name: botName })}</p>
        )}
        {rows.length > 0 && (
          <div
            data-queue-batch="true"
            className="flex max-h-32 flex-col overflow-y-auto rounded-lg bg-surface-2"
          >
            {/* Keyed so a row sent from here keeps its element from pending to the
                server's queue row. */}
            {rows.map((item) => (
              <QueueRow
                key={transcriptRowKey(item)}
                item={item}
                onRemove={onRemove}
                onRecall={onRecall}
                inBotConversation={botName !== null}
                pending={pendingIds.has(item.id)}
                sending={sendingIds.has(item.id)}
              />
            ))}
          </div>
        )}
      </div>
    </div>
  );
});
