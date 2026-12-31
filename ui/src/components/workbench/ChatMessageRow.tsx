import { HealthRequestCard } from '../health/HealthRequest';
import { SendLetterRow } from './letters/SendLetterRow';
import { MailProposalRow } from './letters/MailProposalRow';
import { readHealthRequest } from '../../lib/healthRequests';
import { Fragment, memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type RefObject } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useNavigate } from 'react-router-dom';
import { ArrowLeft, ArrowUpRight, Bell, ChevronDown, ChevronRight, Clock, GitFork, Info } from 'lucide-react';
import clsx from 'clsx';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { useBots } from '../../context/BotsContext';
import type { BotAvatar as BotAvatarSpec } from '../../lib/bots';
import { BotAvatar } from '../ui/bot-avatar';
import { VoiceMark } from '../voice/VoiceMark';
import { isVoiceMessage } from '../../lib/voiceMessage';
import type { QuotedSentence, VaultRequest, WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { normalizeChatMessageFontSize } from '../../lib/chatDisplay';
import { isBotProfileChangedNotice, isContextReturnedNotice, isConversationResetNotice, isTopicLifecycleNotice, offersContinueOnVibey, pendingQuotaContinuationId } from '../../lib/chatMessageTypes';
import { isBrokeOffNotice, stripBrokeOffLeadingCross } from '../../lib/brokeOffNotice';
import { TopicOpenedLine } from './TopicOpenedLine';
import { chatRowKind, drawsEmptyBodyPlaceholder, isAgentAuthored } from '../../lib/chatRowKind';
import { readMessageAttachments } from '../../lib/messageAttachments';
import type { LocalFileLinkTarget } from '../../lib/localFileLinks';
import { formatLocalClockTime, formatLocalDateTime } from '../../lib/relativeTime';
import { formatRestorePointTime } from './restorePointsFormat';
import { formatQuotaNoticeBody } from '../../lib/quotaNotice';
import { resultFooterParts } from '../../lib/resultFooter';
import { chatTriggerLink, harnessChipLabelKey, isVaultCallback, turnCarryLabelKey, vaultCallbackStatusKey } from '../../lib/chatTrigger';
import { AnnotationMessage } from './AnnotationMessage';
import { FailureDetails } from './FailureDetails';
import { FailureRetry, type FailureRetryOptions } from './FailureRetry';
import { QuotaContinuationCancel } from './QuotaContinuationCancel';
import { FailureResetConversation } from './FailureResetConversation';
import { WorkspaceNoticeActions } from './WorkspaceNoticeActions';
import { workspaceNoticeSource } from '../../lib/workspaceNoticeSource';
import { FailureNextStep } from './FailureNextStep';
import { AGENT_BUBBLE, SYSTEM_BUBBLE, USER_BUBBLE } from './chatBubble';
import { RoleAvatar } from './RoleAvatar';
import type { MessageDeeds } from './MessageActions';
import { MessageMarks } from './MessageMarks';
import { WordMarks } from './WordMarks';
import { HARNESS_GROUP_RAIL, HarnessGroup, HarnessGroupCollapse } from './HarnessGroup';
import { SenderHead } from './SenderHead';
import { HEAD_ATTRIBUTE, ITEM_KEY_ATTRIBUTE, registerRevealNode, REVEAL_ATTRIBUTE, REVISION_ATTRIBUTE, SIDE_ATTRIBUTE, WORKING_ATTRIBUTE, type DepartureKind } from '../../lib/transcriptMotion';
import { useDisclosure } from '../../lib/motion';
import { CHAT_FIND_ACTIVE_MARK_CLASS, CHAT_FIND_PASSIVE_MARK_CLASS, splitTextForFind } from '../../lib/chatFind';
import { Button } from '../ui/button';
import { ChatImage } from '../ui/chat-image';
import { FileCard } from '../ui/file-card';
import { Markdown } from '../ui/markdown';
import { SessionMentionChip } from '../ui/session-mention-chip';
import { VaultRequestCard } from '../ui/vault-request-card';
import { BackendAvatar } from '../visual';
import { formatMentionsPlainText, type MentionReference } from '../../lib/mentions';
import { bindCitations, remapCitations } from '../../lib/citations';
import { MessageQuote } from './MessageQuote';
import type { Passage } from '../../lib/letters';
import { markedPassages, type MarkedPassage } from '../../lib/passages';
import { QuickReplies } from './QuickReplies';
import { BubbleRevisionFooter, ChangedMark, HeadStamp, RewrittenMark } from './RewrittenParts';
import { EndTopicCard } from './todo/EndTopicCard';
import { parseEndTopicContent } from './todo/endTopic';
import { TodoMarks, WithTodoMarks } from './todo/TodoMarks';
import {
  createVisitRevisionTracker,
  formatWithdrawnStamp,
  isRewritten,
  revisionOf,
  type VisitRevisionTracker,
} from '../../lib/messageRevision';
import { useReviseLatestEnabled } from '../../lib/useReviseLatestEnabled';
import { isConfiguredAssistantId } from '@/lib/agentBackends';

/**
 * A Harness group in the transcript: its head, and while it is open its members on the rail and the bar
 * that closes it, each a transcript item of its own. Closed, the members fold back while the head still
 * draws as open, then the layout lets go of them in one commit (lib/motion useDisclosure).
 */
export function HarnessGroupItem({
  groupKey,
  members,
  open,
  onToggle,
  renderRow,
}: {
  groupKey: string;
  members: { message: WorkbenchMessage; index: number }[];
  open: boolean;
  onToggle: () => void;
  renderRow: (message: WorkbenchMessage, index: number) => React.ReactNode;
}) {
  const { present, closing } = useDisclosure(open);
  return (
    <>
      <HarnessGroup
        groupKey={groupKey}
        members={members.map(({ message }) => message)}
        expanded={open}
        closing={closing}
        onToggle={onToggle}
      />
      {present && members.map(({ message, index }) => (
        <div
          key={message.id}
          ref={registerRevealNode}
          data-transcript-row=""
          {...{ [ITEM_KEY_ATTRIBUTE]: `harness-member:${message.id}`, [REVEAL_ATTRIBUTE]: '' }}
          aria-hidden={closing || undefined}
          className={clsx(HARNESS_GROUP_RAIL, 'flex flex-col gap-3', closing && 'motion-disclose-leaving')}
        >
          {renderRow(message, index)}
        </div>
      ))}
      {present && <HarnessGroupCollapse groupKey={groupKey} count={members.length} onCollapse={onToggle} closing={closing} />}
    </>
  );
}

const formatForkSourceLabel = (sourceSessionId: string, sourceTitle: string | null): string => {
  if (sourceTitle) return sourceTitle;
  if (sourceSessionId.length <= 14) return sourceSessionId;
  return `${sourceSessionId.slice(0, 8)}...${sourceSessionId.slice(-4)}`;
};

export const ForkSourceBanner: React.FC<{ sourceSessionId: string; sourceTitle: string | null }> = ({
  sourceSessionId,
  sourceTitle,
}) => {
  const { t } = useTranslation();
  const sourceLabel = formatForkSourceLabel(sourceSessionId, sourceTitle);
  return (
    <div className="flex w-full justify-center">
      <Link
        to={`/chat/${encodeURIComponent(sourceSessionId)}`}
        className="inline-flex max-w-full items-center gap-2 rounded-full border border-cyan/30 bg-cyan/[0.08] px-3 py-1.5 text-[12px] text-cyan-ink transition-colors hover:border-cyan/50 hover:bg-cyan/[0.12]"
      >
        <GitFork className="size-3.5 shrink-0" />
        <span className="shrink-0">{t('chat.forkedFromPrefix')}</span>
        <span className="min-w-0 truncate font-semibold text-foreground">{sourceLabel}</span>
      </Link>
    </div>
  );
};

// Shown while a turn is in flight but the reply hasn't landed yet — a left
// agent bubble with three dots that fade in sequence (``.vr-typing-dot``
// keyframes in index.css), so the user gets immediate feedback a reply is
// coming (feedback #1).
export const ThinkingBubble: React.FC<{
  session: WorkbenchSession;
  agentDisplayName: string | null;
  agentBackend?: string | null;
  onShowActivity?: () => void;
  statusLabel?: string | null;
  /** Told as the bubble goes, while it is still on screen, so it can fade where a reply grows. */
  onDepart?: (node: HTMLElement, kind: DepartureKind) => void;
}> = ({ session, agentDisplayName, agentBackend = null, onShowActivity, statusLabel, onDepart }) => {
  const { t } = useTranslation();
  const rootRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const node = rootRef.current;
    if (!node || !onDepart) return undefined;
    return () => onDepart(node, 'working');
  }, [onDepart]);
  const { botForSession, displayName: botDisplayName } = useBots();
  const replyBot = botForSession(session.id);
  const dots = (
    <div className="flex items-center gap-1 py-0.5">
      <span className="vr-typing-dot size-1.5 rounded-full bg-mint" />
      <span className="vr-typing-dot size-1.5 rounded-full bg-mint [animation-delay:0.2s]" />
      <span className="vr-typing-dot size-1.5 rounded-full bg-mint [animation-delay:0.4s]" />
    </div>
  );
  return (
    <div ref={rootRef} {...{ [WORKING_ATTRIBUTE]: '' }} className="flex w-full justify-start">
      <div className="group/message flex max-w-[min(92%,860px)] flex-col items-start gap-1">
        <div {...{ [HEAD_ATTRIBUTE]: '' }} className="flex items-center gap-2 px-0.5">
          {replyBot ? (
            <BotAvatar avatar={replyBot.avatar} name={botDisplayName(replyBot)} size={24} />
          ) : (
            <RoleAvatar tone="mint"><BackendAvatar backend={agentBackend ?? session.agent_backend ?? ''} /></RoleAvatar>
          )}
          <span className="text-[11px] font-medium text-muted">
            {statusLabel
              || (replyBot ? botDisplayName(replyBot) : null)
              || agentDisplayName
              || (session.agent_display_name && !isConfiguredAssistantId(session.agent_display_name)
                ? session.agent_display_name
                : null)
              || (session.agent_name && !isConfiguredAssistantId(session.agent_name)
                ? session.agent_name
                : isConfiguredAssistantId(session.agent_name)
                  ? t('common.removedAssistant')
                  : null)
              || t('chat.thinking')}
          </span>
        </div>
        {onShowActivity ? (
          <button
            type="button"
            onClick={onShowActivity}
            aria-label={t('chat.agentActivity.enable')}
            title={t('chat.agentActivity.enable')}
            className="w-fit cursor-pointer rounded-2xl rounded-tl-md border border-mint/25 bg-mint/[0.09] px-3.5 py-2.5 transition-colors hover:border-mint/45 hover:bg-mint/[0.14]"
          >
            {dots}
          </button>
        ) : (
          <div className="w-fit rounded-2xl rounded-tl-md border border-mint/25 bg-mint/[0.09] px-3.5 py-2.5">
            {dots}
          </div>
        )}
      </div>
    </div>
  );
};

export type MessageRowProps = {
  message: WorkbenchMessage;
  sessionWorkdir?: string | null;
  sessionAgentDisplayName?: string | null;
  sessionAgentName?: string | null;
  sessionAgentBackend?: string | null;
  replyBotName?: string | null;
  replyBotAvatar?: BotAvatarSpec | null;
  sourceBotName?: string | null;
  agentDisplayName?: string | null;
  /** The backend the replies come from, resolved through an inherited default. */
  agentBackend?: string | null;
  messageFontSize?: number;
  onQuickReply?: (
    messageId: string,
    choice: string,
    drawnRevision?: number | null,
  ) => boolean | void | Promise<boolean | void>;
  onFailureRetry?: (messageId: string, options?: FailureRetryOptions) => Promise<boolean>;
  /** His message in a partner's topic that never went out: send it again, or take it away. */
  /** Reads a notice again once its quota continuation was canceled; resolves when the row shows it. */
  onQuotaContinuationSettled?: (messageId: string) => Promise<void>;
  onResetConversation?: () => void;
  retryDisabled?: boolean;
  vaultRequests?: VaultRequest[];
  onVaultRequestResolved?: () => void;
  onRefreshMessages?: () => void | Promise<void>;
  onOpenLocalFile?: (target: LocalFileLinkTarget) => void | Promise<void>;
  // Archived session: the row still renders in full — including the quick-reply
  // group and which option was chosen, which is part of the transcript — but the
  // group is frozen, so an old quick reply can no longer POST a doomed message.
  readOnly?: boolean;
  /** True when the room itself is archived/system (even if composer stays open to restore an ended topic). */
  endTopicReadOnly?: boolean;
  // When true, this row was the deep-link jump target — wrap it in a brief mint
  // fade (``msg-highlight``). Drives the only visual difference for the matched
  // message; included in the memo's shallow compare so the highlight on/off
  // re-renders just this row.
  highlighted?: boolean;
  /** Active in-conversation Find query highlighted inside this row's rendered text. */
  findQuery?: string;
  /** Zero-based occurrence index inside this row that is the active match. */
  findActiveOccurrence?: number | null;
  // A Harness row's prompt is open. Held by the Transcript rather than the row,
  // because whether the reader is reading it decides whether a group may fold it.
  harnessOpen?: boolean;
  onHarnessOpenChange?: (messageId: string, open: boolean) => void;
  // A message the reader sent that the server has not answered yet: the bubble
  // is drawn as sending until the server's row takes its place.
  pending?: boolean;
  /** What it points at stands at the top of its bubble. */
  quoteShown?: boolean;
  /** He taps an emoji that stands on the message. */
  onReact?: MessageDeeds['onReact'];
  /** Go from this message to the one it quotes, and to the words there. */
  onOpenQuote?: (messageId: string, quotedId: string, words?: string, exact?: Passage) => void;
  /** The eyes on the reader's last message, once the instance has it; `live`: they have just been put there. */
  seen?: 'live' | 'still';
  /** Somebody is at work in this chat, as far as the page can tell. Told only to the row with the eyes. */
  seenAtWork?: boolean;
  /** Nobody has answered it, for the work on it failed: the card that says why. */
  unanswered?: WorkbenchMessage['unanswered'];
  // How the row enters: the handover fade when it replaces a skeleton.
  enterClassName?: string;
  // Told as a sending row goes without the server's row taking its place (the
  // send failed), while it is still on screen, so it can sink back the way it came.
  onDepart?: (node: HTMLElement, kind: DepartureKind) => void;
  /** Exact previously measured height (px) while this far-off-screen settled row's
   *  inner body is offloaded; null/undefined renders the full row body. */
  offloadedHeight?: number | null;
  /** Per-visit revision tracker (latches since-line decisions and records shown revisions). */
  visitRevisions?: VisitRevisionTracker;
  /** Invoked once a rewritten bubble's last line has been on screen (stub in PR 1). */
  onRevisionShown?: (messageId: string, revision: number) => void;
  /** Transcript scroll container ref used as IntersectionObserver root for shown-revision tracking. */
  transcriptScrollRef?: RefObject<HTMLDivElement | null>;
  /** True once the authoritative bootstrap for this session has hydrated (gates since-line latch). */
  transcriptHydrated?: boolean;
  /** True while this chat surface is actively presented and unobstructed to the reader. */
  surfaceVisible?: boolean;
  /** True when a user message (kind `'user'`) stands below this row in the loaded transcript; suppresses the since-line while still reporting shown revisions. */
  answeredByLaterUser?: boolean;
  /** Stable ref indicating whether the transcript is pinned to the live tail (gates post-hold button fade-in). */
  followingTailRef?: RefObject<boolean>;
};

/** How long a message may be on its way to the instance before the row says so. */
const UNDELIVERED_AFTER_MS = 5_000;

/** Under a message the instance has not answered yet. Every send waits for a moment, so it is said only when it lasts. What
 *  the instance has wears the eyes, however long the partner takes to get to it. */
function UndeliveredMark() {
  const { t } = useTranslation();
  const [due, setDue] = useState(false);
  // Counted from when the row stands here: this device's clock is not the server's.
  useEffect(() => {
    const timer = setTimeout(() => setDue(true), UNDELIVERED_AFTER_MS);
    return () => clearTimeout(timer);
  }, []);
  return due ? <span data-undelivered="" role="status" className="px-0.5 text-[11px] text-muted">{t('bots.conversation.undelivered')}</span> : null;
}

/** Under a message an older version showed in a partner's topic before the partner had it, and that never went
 *  out. Since then such a message waits in the queue, where it can be sent again (ChatUnconfirmedRows). */
function UnsentMark() {
  const { t } = useTranslation();
  return (
    <span data-unsent="" role="status" className="flex items-center justify-end gap-1.5 text-[12.5px] text-gold-ink md:text-[11.5px]">
      <span aria-hidden className="size-1.5 shrink-0 rounded-full bg-gold shadow-glow-dot-gold" />
      {t('chat.queue.unconfirmed.unsent')}
    </span>
  );
}

/** Under his words in a topic when the work on them failed. The reason and "try again" stand once, in the main chat. */
function UnansweredMark({ card }: { card: NonNullable<WorkbenchMessage['unanswered']> }) {
  const { t } = useTranslation();
  return (
    <Link
      data-unanswered=""
      to={`/chat/${encodeURIComponent(card.session_id)}?msg=${encodeURIComponent(card.message_id)}`}
      className="flex items-center justify-end gap-1.5 rounded text-right text-[12.5px] text-gold-ink hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring max-md:-my-3 max-md:min-h-11 md:text-[11.5px]"
    >
      <span aria-hidden className="size-1.5 shrink-0 rounded-full bg-gold shadow-glow-dot-gold" />
      {t('chat.unanswered')}
      <ChevronRight aria-hidden className="-ml-1 size-3.5 shrink-0" />
    </Link>
  );
}

// Memoized row wrapper that keeps the outer `[data-message-id]` DOM node
// permanently mounted while allowing far-off-screen settled user/agent/system
// rows to offload their heavy Markdown/hook subtrees behind an exact-height
// placeholder (`data-offloaded-body`). Receives ONLY primitive session/bot
// fields and never subscribes directly to `useBots()`.
export const MessageRow = memo(function MessageRow(props: MessageRowProps) {
  const {
    message,
    highlighted,
    pending = false,
    enterClassName,
    onDepart,
    offloadedHeight = null,
  } = props;
  // A sending row that goes is a send withdrawn: it leaves the way it came. Told
  // whenever it stops sending; the transcript keeps only a row that left the page.
  const sendingRowRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const node = sendingRowRef.current;
    if (!pending || !node || !onDepart) return undefined;
    return () => onDepart(node, 'withdrawn');
  }, [pending, onDepart]);

  const row = chatRowKind(message);
  const reviseLatestEnabled = useReviseLatestEnabled();
  const rowRevisionAttr =
    reviseLatestEnabled && row.kind === 'agent' ? revisionOf(message) ?? undefined : undefined;
  const rowClass = (extra: string) => clsx('flex w-full', extra, highlighted && 'msg-highlight', enterClassName);

  if (row.kind === 'user') {
    return (
      <div
        ref={sendingRowRef}
        data-message-id={message.id}
        {...{ [SIDE_ATTRIBUTE]: 'end' }}
        className={rowClass('justify-end')}
        aria-busy={pending || undefined}
      >
        {offloadedHeight != null ? (
          <div
            data-offloaded-body=""
            aria-hidden="true"
            className="w-full shrink-0"
            style={{ height: offloadedHeight, minHeight: offloadedHeight }}
          />
        ) : (
          <MessageRowInner {...props} omitOuterWrapper />
        )}
      </div>
    );
  }

  if (row.kind !== 'annotation' && row.kind !== 'notify' && row.kind !== 'harness') {
    return (
      <div
        data-message-id={message.id}
        {...(rowRevisionAttr !== undefined ? { [REVISION_ATTRIBUTE]: rowRevisionAttr } : {})}
        className={rowClass('justify-start')}
      >
        {offloadedHeight != null ? (
          <div
            data-offloaded-body=""
            aria-hidden="true"
            className="w-full shrink-0"
            style={{ height: offloadedHeight, minHeight: offloadedHeight }}
          />
        ) : (
          <MessageRowInner {...props} omitOuterWrapper />
        )}
      </div>
    );
  }

  return <MessageRowInner {...props} omitOuterWrapper={false} />;
});

const MessageRowInner = memo(function MessageRowInner({
  message,
  sessionWorkdir,
  sessionAgentDisplayName,
  sessionAgentName,
  sessionAgentBackend,
  replyBotName = null,
  replyBotAvatar = null,
  sourceBotName = null,
  agentDisplayName,
  agentBackend = null,
  messageFontSize,
  onQuickReply,
  onFailureRetry,
  onQuotaContinuationSettled,
  onResetConversation,
  retryDisabled,
  vaultRequests,
  onVaultRequestResolved,
  onRefreshMessages,
  onOpenLocalFile,
  readOnly,
  endTopicReadOnly,
  highlighted,
  findQuery,
  findActiveOccurrence = null,
  harnessOpen = false,
  onHarnessOpenChange,
  pending = false,
  quoteShown = false,
  onOpenQuote,
  onReact,
  seen,
  seenAtWork,
  unanswered,
  enterClassName,
  visitRevisions,
  onRevisionShown,
  transcriptScrollRef,
  transcriptHydrated = true,
  surfaceVisible = true,
  answeredByLaterUser = false,
  followingTailRef,
  omitOuterWrapper,
}: MessageRowProps & { omitOuterWrapper: boolean }) {
  const { t, i18n } = useTranslation();
  const navigate = useNavigate();
  // Read here rather than threaded down as a prop: context reaches through the
  // row's memo, so a personal↔organization change repaints the transcript
  // without the page having to re-create every row's props.
  const { instanceKind } = useInstanceAuthorization();
  const reviseLatestEnabled = useReviseLatestEnabled();
  const fallbackVisitRevisions = useMemo(() => createVisitRevisionTracker(), []);
  const revisionTracker = visitRevisions ?? fallbackVisitRevisions;
  // Harness rows are collapsed by default; the Transcript holds which are open.
  const expanded = harnessOpen;
  // A Harness row's body while it is open, and for the moment it takes to leave once closed.
  const harnessBody = useDisclosure(expanded);

  // Deep-link jump target dressing applied to every row's outer wrapper:
  //  - ``data-message-id`` lets the transcript locate the row to scroll to.
  //  - ``msg-highlight`` paints the brief mint fade.
  // Each branch composes this onto its own ``justify-*`` so alignment is kept.
  const rowClass = (extra: string) => clsx('flex w-full', extra, highlighted && 'msg-highlight', enterClassName);

  // Which card family draws this row — one decision, made once, in a pure mapper
  // (``chatRowKind``) so the ordering between the families is testable without
  // mounting the page. Everything below reads the answer; nothing re-derives it.
  const row = chatRowKind(message);
  const isNotify = row.kind === 'notify';
  // A notice addressed to the owner draws the Agent's bubble; authorship below
  // still withholds the Agent-only Markdown affordances from it.
  const isAgent = row.kind === 'agent' || row.kind === 'agentNotice';
  const isBoundary = row.kind === 'boundary';
  // ...and, separately, who wrote it. Only the agent's own words may carry the
  // agent-authored Markdown affordances, and its reverse annotation is still its
  // own words even though a different card draws it.
  const agentAuthored = isAgentAuthored(message);
  const resultPresentation = useMemo(() => resultFooterParts(message), [message]);
  const messageAttachments = readMessageAttachments(message.content);
  const qr = agentAuthored
    ? (message.content as { quick_replies?: unknown; quick_reply_chosen?: unknown } | null)
    : null;
  const quickReplyOptions = Array.isArray(qr?.quick_replies)
    ? qr!.quick_replies.filter((x): x is string => typeof x === 'string' && x.length > 0)
    : [];
  const quickReplyChosen = typeof qr?.quick_reply_chosen === 'string' ? qr.quick_reply_chosen : null;

  // Track whether this mounted row's revision just rose so buttons appearing where
  // the previous revision had none (0 -> N) start held for the same ~530 ms window.
  const currentRev = reviseLatestEnabled && row.kind === 'agent' ? revisionOf(message) : null;
  const [seenRev, setSeenRev] = useState<{ id: string; rev: number | null; raised: boolean }>(() => ({
    id: message.id,
    rev: currentRev,
    raised: false,
  }));
  let revisionJustRaised = seenRev.raised;
  if (seenRev.id !== message.id) {
    setSeenRev({ id: message.id, rev: currentRev, raised: false });
    revisionJustRaised = false;
  } else if (seenRev.rev !== currentRev) {
    const raised =
      reviseLatestEnabled &&
      currentRev !== null &&
      currentRev > 1 &&
      (seenRev.rev === null || currentRev > seenRev.rev);
    setSeenRev({ id: message.id, rev: currentRev, raised });
    revisionJustRaised = raised;
  }

  const isAgentRevisionEligible = reviseLatestEnabled && row.kind === 'agent';
  const isSuccessor = row.kind === 'agent' && message.revision_successor === true;
  // With the switch off the server omits `withdrawn` and `revised_at` on a withdrawn
  // successor, leaving an empty successor (no text, no buttons, no attachments).
  const isEmptySuccessor =
    isSuccessor &&
    !resultPresentation.body.trim() &&
    !resultPresentation.footer &&
    quickReplyOptions.length === 0 &&
    messageAttachments.length === 0;
  const isWithdrawn =
    (isAgentRevisionEligible && message.withdrawn === true) ||
    (isSuccessor && (message.withdrawn === true || isEmptySuccessor));
  const hasRevisionHead = isAgentRevisionEligible || isWithdrawn;
  const canEvaluateSinceLine =
    isAgentRevisionEligible && !isWithdrawn && !answeredByLaterUser && transcriptHydrated;
  const showSinceLine = canEvaluateSinceLine && revisionTracker.peekSinceLine(message, true);
  useLayoutEffect(() => {
    if (canEvaluateSinceLine) {
      revisionTracker.latchSinceLine(message, true);
    }
  }, [canEvaluateSinceLine, revisionTracker, message]);
  const headStamp = isWithdrawn ? formatWithdrawnStamp(message, { t }) : null;
  const changedAt =
    hasRevisionHead && message.revised_at
      ? formatLocalDateTime(message.revised_at)
      : undefined;
  const isHarness = row.kind === 'harness';
  const isUser = row.kind === 'user';
  const isVaultNotification = isNotify && isVaultCallback(message);
  // Trigger-message provenance click-through (contract A9a/A9b): agent-callback
  // rows link to the source session's chat; task/watch rows to the Harness view.
  const triggerLink = isHarness ? chatTriggerLink(message, t('chat.source.agentFallback')) : null;
  const turnCarryKey = isHarness ? turnCarryLabelKey(message) : null;
  const vaultStatusKey = isVaultCallback(message) ? vaultCallbackStatusKey(message) : null;
  const messageFontStyle = { fontSize: `${normalizeChatMessageFontSize(messageFontSize)}px` };

  // A citation names the links the backend wrote, as ranges in the body it
  // stored — so it is verified against that stored body, `message.text`, and
  // only then carried onto the body this row actually renders. The footer strip
  // above is a real edit with real coordinates, which is what makes that
  // possible without guessing whether the rendered body is "a prefix of" the
  // stored one. Read here rather than inside the renderer: only the agent's own
  // reply may draw a badge, and only this row knows who wrote it.
  const citationBinding = useMemo(() => {
    if (!agentAuthored) return null;
    const stored = (message.content as { citations?: unknown[] } | null)?.citations;
    return remapCitations(bindCitations(stored, message.text), resultPresentation.edits);
  }, [agentAuthored, message.content, message.text, resultPresentation]);

  // User-uploaded attachments ride in ``content.attachments`` (agent-reply media
  // is rewritten inline into the text instead, handled by the Markdown renderer).
  // Read through the same boundary the queue strip uses, so an attachment that
  // was recognisable while queued is still the same file once delivered: an IM
  // inbound records a media token rather than a URL, and reading ``url`` directly
  // dropped those rows from the transcript entirely.
  const attachmentsNode = messageAttachments.length > 0 ? (
    <div data-message-attachments={isAgentRevisionEligible ? '' : undefined} data-not-words="" className="mt-2 flex flex-col gap-2">
      {messageAttachments.map((att, i) => {
        // Nothing to point at — no URL and no token to mint one from. Existing
        // behaviour: the transcript says nothing rather than offering a dead card.
        if (!att.url) return null;
        // ``att.image`` is already "an image AND served from our own media proxy";
        // anything else falls back to a click-through FileCard so the row can't
        // auto-fetch a remote host.
        // Server-supplied pixel size (added at upload time) reserves the box so a
        // freshly-loaded attachment never shifts the transcript.
        return att.image ? (
          <ChatImage key={i} src={att.url} alt={att.name} width={att.width} height={att.height} />
        ) : (
          <FileCard key={i} href={att.url}>
            {att.name || 'file'}
          </FileCard>
        );
      })}
    </div>
  ) : null;

  const endTopic = !isWithdrawn && isAgent ? parseEndTopicContent(message.content) : null;

  // Agent quick-reply buttons: the options AND the chosen answer both live on
  // THIS message's ``content`` (parsed server-side; the chosen answer recorded on
  // the same message is the single source of truth for the lock — no correlating
  // a separate user reply). IM channels render native buttons from the same parse.
  // Suppressed on `content.end_topic` cards, which render those two buttons themselves.
  const quickRepliesNode =
    !isWithdrawn && !endTopic && quickReplyOptions.length > 0 && onQuickReply ? (
      <QuickReplies
        messageId={message.id}
        revision={revisionOf(message)}
        options={quickReplyOptions}
        chosen={quickReplyChosen}
        // Archived: keep the record (which options were offered, which was
        // chosen) but lock the group so no click can start a rejected send.
        readOnly={readOnly}
        surfaceVisible={surfaceVisible}
        initialHold={revisionJustRaised}
        animateRevealRef={followingTailRef}
        onChoose={(choice) =>
          isAgentRevisionEligible
            ? onQuickReply(message.id, choice, revisionOf(message))
            : onQuickReply(message.id, choice)
        }
      />
    ) : null;
  // Unlike a `$<NAME>` marker in the reply text, attached requests are live
  // pending state, not authored transcript content. Archive expires that state,
  // so a stale tab must withdraw the card instead of preserving a false action.
  const vaultRequestsNode = !readOnly && !isWithdrawn && vaultRequests?.length && onVaultRequestResolved ? (
    <div className="flex w-full flex-col gap-2 pt-1">
      {vaultRequests.map((request) => (
        <VaultRequestCard key={request.id} request={request} onResolved={onVaultRequestResolved} />
      ))}
    </div>
  ) : null;

  // Agent / system replies AND the user's own messages render as markdown (users
  // routinely type lists / code / **emphasis** and expect it formatted). Only
  // Every message body renders as Markdown — including the expanded harness row
  // (scheduled task / watch / webhook prompt), which used to stay verbatim.
  // Harness prompts and the user's own messages keep soft breaks so their
  // original line breaks stay visible (a harness prompt often mixes authored
  // Markdown with line-oriented waiter output); agent/system replies are
  // authored Markdown and must not get stray hard breaks.
  // Where the answer itself quotes his words, these say what it answers, each at its place in the text.
  const sentences = agentAuthored && message.quote?.state === 'ok' && message.quote.sentences?.length ? message.quote.sentences : undefined;
  const quoted = quoteShown && !sentences ? message.quote : undefined;
  const quoteNode = quoted ? (
    <MessageQuote
      quote={quoted}
      onOpen={onOpenQuote ? () => onOpenQuote(message.id, quoted.message_id, quoted.picked ? quoted.shown ?? quoted.text : undefined) : undefined}
    />
  ) : null;
  const reactHere = onReact ? (emoji: string) => onReact(message, emoji) : undefined;
  const openSentence = useCallback(
    (sentence: QuotedSentence) => onOpenQuote?.(message.id, sentence.message_id, sentence.shown ?? sentence.text),
    [message.id, onOpenQuote],
  );
  const passages = useMemo(() => (isUser ? markedPassages(message.text ?? '', message.passages) : undefined), [isUser, message.text, message.passages]);
  const openPassage = useCallback(
    ({ message_id, words, source, nth }: MarkedPassage) => (
      onOpenQuote?.(message.id, message_id, words, nth === undefined ? undefined : { text: source ?? words, nth })
    ),
    [message.id, onOpenQuote],
  );
  const bodyNode = isWithdrawn ? null : resultPresentation.body ? (
    <Markdown
      content={resultPresentation.body}
      // An annotation the user typed is the user's own words (rule 05), so it
      // keeps their line breaks exactly as the ordinary user bubble does.
      softBreaks={isUser || isHarness || (row.kind === 'annotation' && row.annotation.direction === 'user')}
      references={(message.content as { references?: MentionReference[] } | null)?.references}
      agentMentions={agentAuthored || isHarness}
      // Only the agent's own words may render `$<NAME>` as an interactive secret-input card;
      // user/harness/system bubbles with the marker stay plain text (no false "agent asked"
      // card). Keyed to authorship, not to the card family, so the agent's reverse annotation
      // keeps the card it had before that row had its own type.
      secretRequests={agentAuthored}
      // A numbered source badge asserts that the ANSWER cited that page, so only
      // the agent's own reply may draw one — and only where the sidecar still
      // describes this exact text. Otherwise the link still renders, as the plain
      // domain the backend wrote.
      citations={citationBinding}
      localFileWorkdir={agentAuthored ? sessionWorkdir : undefined}
      onOpenLocalFile={agentAuthored ? onOpenLocalFile : undefined}
      // …and on an archived transcript the card is locked: archiving EXPIRED the
      // session's provision requests, so an enabled Provide button would tell the
      // reader an agent is waiting for this secret when none is.
      readOnly={readOnly}
      findQuery={findQuery}
      findActiveOccurrence={findActiveOccurrence}
      stableBlocks={isAgentRevisionEligible}
      sentences={sentences}
      onOpenSentence={openSentence}
      passages={passages}
      onOpenPassage={onOpenQuote ? openPassage : undefined}
      className="vr-markdown--inherit-size"
    />
  ) : !resultPresentation.footer && drawsEmptyBodyPlaceholder(row, messageAttachments.length > 0) ? (
    <div className="text-[13px] text-muted">—</div>
  ) : null;

  // Timestamp is metadata, not content: hidden by default, revealed while the
  // pointer is over the message OR focus moves into it (a keyboard user tabbing
  // to a link/button inside; doesn't add a tab stop on its own). The column
  // carries a NAMED group (``group/message``) so this reveal can't collide with
  // the unnamed ``group-hover`` ChatImage uses for its own overlay button.
  // Coarse pointers (touch) have no hover, so keep it always visible there.
  // Keep the reveal immediate: scrolling moves rows beneath a stationary pointer,
  // and an opacity transition would keep restyling and painting after each crossing.
  const time = (
    <span
      aria-hidden={isWithdrawn || undefined}
      className={clsx(
        'inline-flex max-w-full flex-wrap items-center gap-x-1.5 gap-y-0.5 px-1 font-mono text-[10px] text-muted',
        isWithdrawn
          ? 'invisible'
          : 'opacity-0 group-hover/message:opacity-100 group-focus-within/message:opacity-100 pointer-coarse:opacity-100',
      )}
    >
      {/* One that was changed and went to the end stands there since then. */}
      <span className="whitespace-nowrap">{formatLocalDateTime((agentAuthored && message.delivered_at) || message.created_at)}</span>
      {!isWithdrawn && resultPresentation.footer ? <span className="min-w-0 break-words">{resultPresentation.footer}</span> : null}
    </span>
  );

  // ----- Annotation: the Show Page card, sided by direction (ui/design: chat/annotation/default)
  if (row.kind === 'annotation') {
    return (
      <AnnotationMessage
        messageId={message.id}
        view={row.annotation}
        body={bodyNode}
        attachments={attachmentsNode}
        time={time}
        bodyStyle={messageFontStyle}
        rowClass={rowClass}
      />
    );
  }

  const healthRequest = isNotify && message.author === 'harness' ? readHealthRequest(message.metadata?.mobile_request) : null;
  if (healthRequest) {
    return <div data-message-id={message.id} className={rowClass('justify-start')}>
      <div className="group/message flex w-full flex-col gap-1">
        <HealthRequestCard key={healthRequest.id} request={healthRequest} readOnly={readOnly} />
        {time}
      </div>
    </div>;
  }

  // ----- A letter of the partner's that waits for 「发送」. The message only names it. -----
  const waitingLetter = agentAuthored && typeof message.metadata?.mail_send === 'string' ? message.metadata.mail_send : null;
  if (waitingLetter) {
    return <div data-message-id={message.id} className={rowClass('justify-start')}>
      <div className="group/message flex w-full flex-col gap-1">
        <SendLetterRow key={waitingLetter} letterId={waitingLetter} line={message.text ?? ''} readOnly={readOnly} />
        {time}
      </div>
    </div>;
  }

  // ----- A partner proposes adding somebody to Contacts, in its own chat. -----
  const mailProposalId = agentAuthored && typeof message.metadata?.mail_proposal === 'string' ? message.metadata.mail_proposal : null;
  if (mailProposalId) {
    const proposalAddress = typeof message.metadata?.address === 'string' ? message.metadata.address : '';
    return <div data-message-id={message.id} className={rowClass('justify-start')}>
      <div className="group/message flex w-full flex-col gap-1">
        <MailProposalRow key={mailProposalId} proposalId={mailProposalId} address={proposalAddress} line={message.text ?? ''} readOnly={readOnly} />
        {time}
      </div>
    </div>;
  }

  // ----- The partner went back to a restore point: one quiet sentence, in a topic -----
  if (isContextReturnedNotice(message)) {
    const pointAt = typeof message.metadata?.point_at === 'string' ? message.metadata.point_at : null;
    return (
      <div
        data-message-id={message.id}
        data-context-returned=""
        role="separator"
        className={rowClass('my-2 items-center gap-3')}
      >
        <span className="h-px min-w-4 flex-1 bg-border" aria-hidden="true" />
        <span className="max-w-[80%] text-center text-[11px] leading-relaxed text-muted">
          {agentDisplayName && pointAt
            ? t('bots.conversation.returnedDivider', { name: agentDisplayName, time: formatRestorePointTime(pointAt, i18n.language, t) })
            : message.text}
        </span>
        <span className="h-px min-w-4 flex-1 bg-border" aria-hidden="true" />
      </div>
    );
  }

  // ----- Conversation reset: quiet centered divider line in place -----
  if (isConversationResetNotice(message)) {
    const resetTime = formatLocalClockTime(message.created_at);
    return (
      <div
        data-message-id={message.id}
        data-conversation-reset=""
        role="separator"
        className={rowClass('my-2 items-center gap-3')}
      >
        <span className="h-px flex-1 bg-border" aria-hidden="true" />
        <span className="inline-flex shrink-0 items-center gap-2 text-[11px] text-muted">
          <span>{t('bots.conversation.resetDivider')}</span>
          {resetTime && (
            <time dateTime={message.created_at} className="tabular-nums">
              {resetTime}
            </time>
          )}
        </span>
        <span className="h-px flex-1 bg-border" aria-hidden="true" />
      </div>
    );
  }

  // ----- A topic was opened or ended in this partner's main chat: one quiet line -----
  if (isTopicLifecycleNotice(message)) {
    return <TopicOpenedLine message={message} className={rowClass('my-1 justify-center')} />;
  }

  // ----- Partner profile change: quiet centered line with server-supplied text -----
  if (isBotProfileChangedNotice(message)) {
    const body = (message.text || resultPresentation.body).trim();
    if (!body) return null;
    const changedTime = formatLocalClockTime(message.created_at);
    return (
      <div
        data-message-id={message.id}
        data-bot-profile-changed=""
        className={rowClass('my-1 justify-center')}
      >
        <span className="inline-flex max-w-[min(92%,640px)] flex-wrap items-center justify-center gap-x-2 text-center text-[11px] text-muted">
          <span className="break-words">
            {findQuery
              ? splitTextForFind(body, findQuery, findActiveOccurrence).map((part, idx) =>
                  part.kind === 'plain' ? (
                    <Fragment key={idx}>{part.text}</Fragment>
                  ) : (
                    <mark
                      key={idx}
                      data-chat-find-mark={part.kind}
                      className={
                        part.kind === 'active'
                          ? CHAT_FIND_ACTIVE_MARK_CLASS
                          : CHAT_FIND_PASSIVE_MARK_CLASS
                      }
                    >
                      {part.text}
                    </mark>
                  ),
                )
              : body}
          </span>
          {changedTime && (
            <time dateTime={message.created_at} className="shrink-0 tabular-nums">
              {changedTime}
            </time>
          )}
        </span>
      </div>
    );
  }

  // ----- Notify: compact gold pill, left-aligned (a status marker) -----
  if (isNotify) {
    // A notice in the workspace thread reports on another Session (ui/design: chat/workspace-notices/*).
    const failureSource = workspaceNoticeSource(message);
    const continuationPending = pendingQuotaContinuationId(message) !== null;
    const quotaBody = formatQuotaNoticeBody(message, t, i18n?.language ?? '');
    // This chat's own work, ended by an error. The others stay notices: a used-up quota may go on by
    // itself, a restart says in its own words what became of the work, a notice from another Session or
    // a task in the background is not about this work, and one that names no Turn is about a message
    // in a topic that never started.
    const brokeOff = isBrokeOffNotice(message);
    const rawNotifyBody = findQuery ? resultPresentation.body : (quotaBody ?? resultPresentation.body);
    const notifyBody = brokeOff ? stripBrokeOffLeadingCross(rawNotifyBody) : rawNotifyBody;
    return (
      <div data-message-id={message.id} className={rowClass('justify-start')}>
        <div className="group/message flex max-w-[min(92%,860px)] flex-col items-start gap-1">
          <div className="inline-flex w-fit max-w-full items-start gap-1.5 rounded-2xl rounded-tl-md border border-gold/30 bg-gold/[0.08] px-3 py-1.5 text-[12px] text-gold-ink">
            <Bell className="mt-px size-3 shrink-0" />
            <span className="flex min-w-0 flex-col">
              <span className="min-w-0 break-words">
                <span className="font-semibold">{t(isVaultNotification ? 'chat.source.vault' : brokeOff ? 'chat.brokeOffLabel' : 'chat.notifyLabel')}</span>
                {vaultStatusKey && (
                  <span className="font-normal text-gold-ink/80"> · {t(vaultStatusKey)}</span>
                )}
                {notifyBody && (
                  <span className="font-normal text-gold-ink/80">
                    {' · '}
                    {findQuery
                      ? splitTextForFind(notifyBody, findQuery, findActiveOccurrence).map((part, idx) =>
                          part.kind === 'plain' ? (
                            <Fragment key={idx}>{part.text}</Fragment>
                          ) : (
                            <mark
                              key={idx}
                              data-chat-find-mark={part.kind}
                              className={
                                part.kind === 'active'
                                  ? CHAT_FIND_ACTIVE_MARK_CLASS
                                  : CHAT_FIND_PASSIVE_MARK_CLASS
                              }
                            >
                              {part.text}
                            </mark>
                          ),
                        )
                      : notifyBody}
                  </span>
                )}
              </span>
              <FailureDetails message={message} />
            </span>
          </div>
          {failureSource ? (
            <div className="flex flex-wrap items-center gap-1.5">
              {/* The Models step a failure names (no retry from it here: Retry is the workspace action's). */}
              <FailureNextStep message={message} readOnly={readOnly} />
              <WorkspaceNoticeActions message={message} source={failureSource} />
            </div>
          ) : (
          <div data-notice-actions="" className="flex flex-wrap items-center gap-1.5 empty:hidden">
            <FailureNextStep
              message={message}
              readOnly={readOnly}
              disabled={retryDisabled}
              onRetry={continuationPending ? undefined : onFailureRetry}
            />
            {/* A Session that continues by itself once the quota is back needs no Retry:
                while that continuation is pending the notice offers to cancel it instead. */}
            {continuationPending && onQuotaContinuationSettled && !readOnly && (
              <QuotaContinuationCancel
                message={message}
                disabled={retryDisabled}
                onSettled={onQuotaContinuationSettled}
              />
            )}
            {onFailureRetry && !continuationPending && !offersContinueOnVibey(message) && (
              <FailureRetry
                message={message}
                readOnly={readOnly}
                disabled={retryDisabled}
                onRetry={onFailureRetry}
              />
            )}
            {onResetConversation && (
              <FailureResetConversation
                message={message}
                readOnly={readOnly}
                onReset={onResetConversation}
              />
            )}
          </div>
          )}
          {time}
        </div>
      </div>
    );
  }

  // ----- User: right-aligned neutral bubble (kept distinct from agent mint) ---
  if (isUser) {
    // On an Organization instance the bubble gets a head naming who wrote it
    // (ui/design: chat/conversation/organization) — which also carries the time, so the hover stamp
    // underneath would just repeat it. A personal instance keeps the row
    // exactly as it was: one owner, nothing to attribute.
    const senderHead =
      instanceKind === 'organization' ? (
        <SenderHead
          authorId={message.author_id}
          label={message.sender_label}
          createdAt={message.created_at}
        />
      ) : null;
    const userInner = (
      <div className="group/message relative flex max-w-[min(92%,860px)] flex-col items-end gap-1">
        {senderHead}
        <div
          data-own-bubble=""
          className={clsx(USER_BUBBLE, 'relative transition-opacity duration-200', pending && 'opacity-60')}
          style={messageFontStyle}
        >
          {quoteNode}
          {bodyNode}
          {attachmentsNode}
          <MessageMarks own reactions={message.reactions} seen={seen} taken={Boolean(message.seen_at) && !message.seen_waits} atWork={seenAtWork} onReact={reactHere} />
        </div>
        {/* A spoken or context-edited message says so under its bubble. */}
        {isVoiceMessage(message.metadata) || message.edited === true ? (
          <div className="flex items-center gap-1.5">
            <TodoMarks messageId={message.id} className="pr-1" />
            {senderHead ? null : time}
            {isVoiceMessage(message.metadata) && <VoiceMark />}
            {message.edited === true && <ChangedMark kind="edited" className="pr-1" />}
          </div>
        ) : <WithTodoMarks messageId={message.id}>{senderHead ? null : time}</WithTodoMarks>}
        {message.unsent ? <UnsentMark />
          : pending ? <UndeliveredMark />
            : unanswered ? <UnansweredMark card={unanswered} /> : null}
      </div>
    );
    if (omitOuterWrapper) return userInner;
    return (
      <div data-message-id={message.id} {...{ [SIDE_ATTRIBUTE]: 'end' }} className={rowClass('justify-end')} aria-busy={pending || undefined}>
        {userInner}
      </div>
    );
  }

  // ----- Harness: avatar+type header, then a narrow chip that expands -----
  if (isHarness) {
    const harnessRefs = (message.content as { references?: MentionReference[] } | null)?.references;
    const collapsedPreview = message.text?.trim()
      ? formatMentionsPlainText(message.text.trim(), harnessRefs, t('workbench.untitledSession'))
      : '—';
    const chipLabelKey = harnessChipLabelKey(message);
    if (!chipLabelKey) {
      // A Retry the person pressed: its text ("Retried") is the whole row, a plain small line.
      return (
        <div data-message-id={message.id} className={rowClass('justify-start')}>
          <div className="group/message flex max-w-[min(92%,860px)] flex-col items-start gap-1">
            <span className="px-0.5 text-[11px] text-muted">{message.text}</span>
            {time}
          </div>
        </div>
      );
    }
    return (
      <div data-message-id={message.id} className={rowClass('justify-start')}>
        <div className="group/message flex max-w-[min(92%,860px)] flex-col items-start gap-1">
          <div className="flex max-w-full min-w-0 items-center gap-2 px-0.5">
            <RoleAvatar tone="cyan"><Clock /></RoleAvatar>
            {/* Label and source title read as one phrase ("From · <title>"), so they
                sit in a tight cluster; the parent gap only spaces avatar ↔ cluster. */}
            <span className="flex min-w-0 items-center gap-1">
              {triggerLink?.kind === 'harness' ? (
                // A9b: task/watch label deep-links to the Harness filtered view.
                <button
                  type="button"
                  onClick={() => navigate(triggerLink.to)}
                  className="inline-flex items-center gap-1 text-[11px] font-medium text-cyan-ink hover:underline"
                >
                  {t(chipLabelKey)}
                  <ArrowUpRight className="size-3 shrink-0" />
                </button>
              ) : (
                <span className="shrink-0 text-[11px] font-medium text-cyan-ink">
                  {t(chipLabelKey)}
                </span>
              )}
              {vaultStatusKey && (
                <>
                  <span className="shrink-0 text-[11px] text-muted">·</span>
                  <span className="shrink-0 text-[11px] text-muted">{t(vaultStatusKey)}</span>
                </>
              )}
              {triggerLink?.kind === 'source' && message.source_session_id && (
                // A9a: agent-callback shows the SOURCE session using the shared Session chip
                // (live current title + one-click link to its chat, never a bare id suffix).
                <>
                  <span className="shrink-0 text-[11px] text-muted">·</span>
                  <SessionMentionChip
                    sessionId={message.source_session_id}
                    title={sourceBotName ?? (message.source_session_title ?? null)}
                    className="min-w-0"
                  />
                </>
              )}
            </span>
          </div>
          {turnCarryKey && (
            // A message carried over from a Turn that failed or was stopped says so, once.
            <span className="px-0.5 text-[11px] text-muted">{t(turnCarryKey)}</span>
          )}
          <Button
            type="button"
            variant="ghost"
            size="xs"
            onClick={() => onHarnessOpenChange?.(message.id, !expanded)}
            aria-expanded={expanded}
            className="h-auto max-w-[min(100%,360px)] justify-start gap-2 rounded-xl rounded-tl-md border border-dashed border-cyan/40 bg-cyan/[0.05] px-3 py-1.5 hover:bg-cyan/[0.10]"
          >
            <span className="min-w-0 truncate text-[12px] text-muted">
              {expanded ? t('chat.collapse') : collapsedPreview}
            </span>
            <ChevronDown className={clsx('size-3.5 shrink-0 text-muted transition-transform', expanded && 'rotate-180')} />
          </Button>
          {harnessBody.present && (
            // What opening the row shows (lib/transcriptMotion reveals it), and leaves in place once closed.
            <div
              ref={registerRevealNode}
              {...{ [REVEAL_ATTRIBUTE]: '' }}
              aria-hidden={harnessBody.closing || undefined}
              className={clsx('w-fit max-w-full rounded-2xl rounded-tl-md border border-cyan/25 bg-cyan/[0.08] px-3.5 py-2.5 text-[13px] leading-relaxed', harnessBody.closing && 'motion-disclose-leaving')}
            >
              {bodyNode}
              {attachmentsNode}
            </div>
          )}
          {time}
        </div>
      </div>
    );
  }

  // ----- Agent / boundary / system: left-aligned bubble with identity header -----
  const agentIdentity = isAgent || isBoundary;
  const isRemovedAuthor = message.author_display_state === 'removed';
  const safeSessionSnapshot =
    sessionAgentDisplayName && !isConfiguredAssistantId(sessionAgentDisplayName)
      ? sessionAgentDisplayName
      : null;
  const safeAuthorName =
    message.author_name && !isConfiguredAssistantId(message.author_name)
      ? message.author_name
      : null;
  const fallbackAgentLabel = isRemovedAuthor
    ? (safeAuthorName || t('common.removedAssistant'))
    : (
        safeSessionSnapshot
        || safeAuthorName
        || (sessionAgentName && !isConfiguredAssistantId(sessionAgentName)
          ? sessionAgentName
          : isConfiguredAssistantId(sessionAgentName) || isConfiguredAssistantId(agentBackend) || isConfiguredAssistantId(sessionAgentBackend)
            ? t('common.removedAssistant')
            : null)
      );
  const name = agentIdentity
    ? replyBotName
      || (isRemovedAuthor
        ? (safeAuthorName || agentDisplayName || t('common.removedAssistant'))
        : (agentDisplayName || fallbackAgentLabel))
    : safeAuthorName;
  const agentInner = (
    <div
      data-message-withdrawn={isWithdrawn ? '' : undefined}
      className={clsx(
        'group/message relative flex max-w-[min(92%,860px)] flex-col items-start gap-1',
        endTopic && 'w-full',
      )}
    >
      {/* The working bubble draws the same head: a reply that takes its place keeps it still. */}
      <div
        {...{ [HEAD_ATTRIBUTE]: '' }}
        className={clsx('flex items-center gap-2 px-0.5', hasRevisionHead && 'max-w-full')}
      >
        {agentIdentity && replyBotName ? (
          <BotAvatar avatar={replyBotAvatar} name={replyBotName} size={24} />
        ) : (
          <RoleAvatar tone={isAgent ? 'mint' : 'muted'}>{agentIdentity ? <BackendAvatar backend={agentBackend ?? sessionAgentBackend ?? ''} /> : <Info />}</RoleAvatar>
        )}
        {name && (
          <span
            className={clsx(
              'text-[11px] font-medium text-muted',
              hasRevisionHead && 'min-w-0 truncate',
            )}
          >
            {name}
          </span>
        )}
        {headStamp ? <HeadStamp title={changedAt}>{headStamp}</HeadStamp> : null}
      </div>
      {endTopic ? (
        <EndTopicCard
          message={message}
          endTopic={endTopic}
          readOnly={Boolean(endTopicReadOnly ?? readOnly)}
          onRefreshMessages={onRefreshMessages}
        />
      ) : !isWithdrawn && (bodyNode || attachmentsNode) ? (
        <div
          data-message-bubble=""
          className={clsx(isAgent ? AGENT_BUBBLE : SYSTEM_BUBBLE, 'relative')}
          style={messageFontStyle}
        >
          {quoteNode}
          {bodyNode}
          {attachmentsNode}
          {isAgentRevisionEligible && (
            <BubbleRevisionFooter
              messageId={message.id}
              revision={message.revision}
              surfaceVisible={surfaceVisible}
              transcriptHydrated={transcriptHydrated}
              transcriptScrollRef={transcriptScrollRef}
              onRevisionShown={onRevisionShown}
            />
          )}
          <MessageMarks own={false} messageId={message.id} reactions={message.reactions} onReact={reactHere} />
          {isAgent && <WordMarks message={message} canReact={Boolean(onReact)} />}
        </div>
      ) : null}
      {quickRepliesNode}
      {vaultRequestsNode}
      {/* A rewrite glides this line as one piece (`data-message-time`, lib/transcriptMotion). */}
      <div data-message-time={isAgentRevisionEligible ? '' : undefined} className="flex max-w-full flex-wrap items-center gap-0.5">
        {isAgentRevisionEligible && !isWithdrawn && isRewritten(message) && (
          <RewrittenMark
            sessionId={message.session_id ?? ''}
            messageId={message.id}
            revision={message.revision}
            news={showSinceLine}
            title={changedAt}
            fontSize={messageFontStyle.fontSize}
            belowButtons={Boolean(quickRepliesNode || vaultRequestsNode)}
          />
        )}
        {!isWithdrawn && message.edited === true && <ChangedMark kind="edited" className="pl-1" />}
        <TodoMarks messageId={message.id} className="pl-1" />
        {time}
      </div>
    </div>
  );
  if (omitOuterWrapper) return agentInner;
  return (
    <div data-message-id={message.id} className={rowClass('justify-start')}>
      {agentInner}
    </div>
  );
});

export const ChatMissing: React.FC<{ onBack: () => void }> = ({ onBack }) => {
  const { t } = useTranslation();
  return (
    <div className="mx-auto flex w-full max-w-3xl flex-col gap-4 py-8">
      <button
        type="button"
        onClick={onBack}
        className="inline-flex items-center gap-1.5 text-[12px] text-cyan-ink hover:underline"
      >
        <ArrowLeft className="size-3.5" />
        {t('chat.back')}
      </button>
      <div className="rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[12px] text-destructive-ink">
        {t('chat.missingSessionId')}
      </div>
    </div>
  );
};
